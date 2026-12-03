"""Signed webhook envelopes and the dispatcher that hands them to the job queue.

A header pins a payload to the instant it was signed: ``t=1771200000,v1=<hex>``. The signed
message is ``b"<t>.<payload>"``, recomputable without re-serialising anything, and a stamp
further from the receiver's clock than :data:`REPLAY_TOLERANCE_SECONDS` is refused.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Callable
from uuid import uuid4

from .errors import RetryableError, ValidationError
from .models import Job
from .ratelimit import RateLimiter
from .retry import RetryPolicy, retry_call
from .utils import Clock, deep_snapshot, require
from .worker import JobQueue

logger = logging.getLogger(__name__)

SIGNATURE_VERSION = "v1"
REPLAY_TOLERANCE_SECONDS = 300
WEBHOOK_JOB_KIND = "webhook.deliver"
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


def _digest(secret: str, payload: bytes, timestamp: int) -> str:
    """Return the hex SHA-256 HMAC of ``b"<timestamp>.<payload>"`` keyed by ``secret``."""
    # The stamp is folded into the signed message rather than sent alongside it, so a relay
    # cannot re-date a captured envelope without invalidating the digest.
    return hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + payload,
                    hashlib.sha256).hexdigest()


def sign_payload(secret: str, payload: bytes, timestamp: int) -> str:
    """Build the ``"t=<unix_seconds>,v1=<hex>"`` header signing ``payload`` at ``timestamp``.

    An empty ``secret`` or a negative ``timestamp`` raises ValidationError.
    """
    require(bool(secret), "webhook signing secret must not be empty")
    require(timestamp >= 0, "signature timestamp must not be negative", timestamp=timestamp)
    return f"t={timestamp},{SIGNATURE_VERSION}={_digest(secret, payload, timestamp)}"


def parse_signature_header(header: str) -> tuple[int, str]:
    """Split ``"t=<unix_seconds>,v1=<hex>"`` into its timestamp and its 64-char hex digest.

    Each field may appear exactly once; duplicate fields are rejected so intermediaries and
    this verifier cannot disagree about which signed value is authoritative.

    Raises:
        ValidationError: If a part is not ``key=value``, one is missing, the stamp is not an
            integer, or the digest is not 64 lowercase hex characters.
    """
    parts: dict[str, str] = {}
    for chunk in header.split(","):
        key, separator, value = chunk.partition("=")
        if not separator:
            raise ValidationError("signature part is not key=value", context={"part": chunk})
        # Check the field as it arrived, before normalising it: a relay that re-emits a
        # field cannot then hide the repeat behind the padding senders put around the comma.
        if key in parts:
            raise ValidationError("signature field appears more than once", context={"field": key})
        parts[key.strip()] = value.strip()
    try:
        timestamp = int(parts.get("t", ""))
    except ValueError as exc:
        raise ValidationError("signature timestamp is missing or not an integer",
                              context={"keys": sorted(parts)}) from exc
    digest = parts.get(SIGNATURE_VERSION, "")
    if _HEX_DIGEST.fullmatch(digest) is None:
        raise ValidationError("signature digest is missing or not a hex sha256 digest")
    return timestamp, digest


def verify_signature(secret: str, payload: bytes, header: str, now: int | None = None) -> bool:
    """Report whether ``header`` signs ``payload`` and was minted recently enough.

    A header whose stamp is further than :data:`REPLAY_TOLERANCE_SECONDS` from ``now`` (unix
    seconds, wall clock when omitted) in either direction is refused before any digest work
    happens; the digests are then compared without leaking how far they agreed.
    """
    timestamp, supplied = parse_signature_header(header)
    current = int(time.time()) if now is None else int(now)
    age_seconds = abs(current - timestamp)
    # Compared in both directions: a sender whose clock runs fast is as suspect as a replay.
    if age_seconds > REPLAY_TOLERANCE_SECONDS:
        logger.warning("webhook signature timestamp is outside the replay window")
        return False
    return hmac.compare_digest(_digest(secret, payload, timestamp), supplied)


class WebhookDispatcher:
    """Turns domain events into signed delivery jobs and pushes them over a transport.

    The non-empty ``secret`` is shared with the receiving endpoint, ``queue`` takes the
    delivery jobs, and ``clock`` stamps envelopes and signatures (wall-clock UTC by default).
    An optional ``limiter`` caps how fast one event type may be enqueued, and ``retry_policy``
    governs :meth:`deliver_with_retry`.
    """

    def __init__(self, secret: str, queue: JobQueue, clock: Clock | None = None,
                 limiter: RateLimiter | None = None,
                 retry_policy: RetryPolicy | None = None) -> None:
        require(bool(secret), "webhook signing secret must not be empty")
        self._secret = secret
        self._queue = queue
        self._clock = clock if clock is not None else Clock()
        self._limiter = limiter
        self._retry = retry_policy if retry_policy is not None else RetryPolicy()

    def enqueue(self, event_type: str, data: dict) -> Job:
        """Wrap ``data`` in an event envelope and submit it as a pending delivery job.

        ``data`` is recursively copied so later nested mutation cannot change what gets
        signed. A blank ``event_type`` raises ValidationError, and an event type over its
        budget raises :class:`~ledgerline.errors.RateLimitedError`.
        """
        require(bool(event_type and event_type.strip()), "event_type must be a non-empty string")
        if self._limiter is not None:
            self._limiter.check(event_type)
        payload = {"id": f"evt_{uuid4().hex[:12]}", "type": event_type,
                   "data": deep_snapshot(data),
                   "created_at": int(self._clock.now().timestamp())}
        job = Job(id=f"job_{uuid4().hex[:12]}", kind=WEBHOOK_JOB_KIND, payload=payload)
        self._queue.submit(job)
        logger.info("queued webhook %s (%s) as job %s", payload["id"], event_type, job.id)
        return job

    def deliver(self, job: Job, transport: Callable[[str, bytes, dict], int]) -> bool:
        """Sign the job's envelope and hand it to ``transport``.

        ``transport`` takes the event type, the compact key-sorted JSON body and the headers,
        and answers with a status code; a non-2xx status lands on ``job.last_error``, while a
        later successful retry clears that stale error. A transport that raises instead of
        answering propagates, and leaves whatever ``job.last_error`` already said untouched:
        the job learned nothing about this attempt.
        """
        # Key-sorted and space-free, so the receiver can recompute the digest over the exact
        # bytes it received without having to re-serialise anything.
        body = json.dumps(job.payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        event_type = str(job.payload.get("type", ""))
        signature = sign_payload(self._secret, body, int(self._clock.now().timestamp()))
        headers = {"Content-Type": "application/json", "X-Ledgerline-Event": event_type,
                   "X-Ledgerline-Signature": signature}
        # Cleared before the attempt: last_error describes this delivery, and a retry
        # that succeeds must not leave the previous failure showing on the job.
        job.last_error = None
        status = int(transport(event_type, body, headers))
        if 200 <= status < 300:
            return True
        job.last_error = f"transport returned status {status}"
        logger.warning("webhook job %s was rejected with status %d", job.id, status)
        return False

    def deliver_with_retry(self, job: Job, transport: Callable[[str, bytes, dict], int],
                           sleep: Callable[[float], None] = time.sleep) -> bool:
        """Deliver ``job``, retrying a rejected delivery per the dispatcher's retry policy.

        A non-2xx status is treated as transient and attempted again with exponential backoff;
        an exception raised by ``transport`` itself propagates. Returns whether the job was
        eventually accepted, leaving ``job.last_error`` describing the final attempt.
        """
        def attempt() -> bool:
            if not self.deliver(job, transport):
                raise RetryableError(job.last_error or "webhook delivery was rejected",
                                     context={"job_id": job.id})
            return True

        try:
            return retry_call(attempt, self._retry, sleep=sleep)
        except RetryableError:
            return False
