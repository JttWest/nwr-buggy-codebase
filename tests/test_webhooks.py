"""Signing, verification, and dispatch tests for :mod:`ledgerline.webhooks`."""

from __future__ import annotations

import json
import unittest
from datetime import datetime

from ledgerline.errors import RateLimitedError, ValidationError
from ledgerline.models import Job
from ledgerline.ratelimit import RateLimiter
from ledgerline.retry import RetryPolicy
from ledgerline.timeutil import UTC
from ledgerline.utils import FixedClock
from ledgerline.webhooks import (
    REPLAY_TOLERANCE_SECONDS, WEBHOOK_JOB_KIND, WebhookDispatcher, parse_signature_header,
    sign_payload, verify_signature,
)
from ledgerline.worker import JobQueue

SECRET = "whsec_test"
PAYLOAD = b'{"id":"evt_1","type":"invoice.finalized"}'
STAMP = 1771200000
NOW = datetime(2026, 5, 20, 20, 0, tzinfo=UTC)


class SignatureTest(unittest.TestCase):
    def test_a_header_round_trips_through_parse_and_verify(self):
        header = sign_payload(SECRET, PAYLOAD, STAMP)
        self.assertTrue(header.startswith(f"t={STAMP},v1="))
        timestamp, digest = parse_signature_header(header)
        self.assertEqual(timestamp, STAMP)
        self.assertEqual(len(digest), 64)
        self.assertTrue(verify_signature(SECRET, PAYLOAD, header, now=STAMP))

    def test_signing_is_deterministic_and_keyed(self):
        self.assertEqual(sign_payload(SECRET, PAYLOAD, STAMP),
                         sign_payload(SECRET, PAYLOAD, STAMP))
        self.assertNotEqual(sign_payload(SECRET, PAYLOAD, STAMP),
                            sign_payload("whsec_other", PAYLOAD, STAMP))
        self.assertNotEqual(sign_payload(SECRET, PAYLOAD, STAMP),
                            sign_payload(SECRET, PAYLOAD + b" ", STAMP))

    def test_a_tampered_payload_or_secret_does_not_verify(self):
        header = sign_payload(SECRET, PAYLOAD, STAMP)
        self.assertFalse(verify_signature(SECRET, PAYLOAD + b"!", header, now=STAMP))
        self.assertFalse(verify_signature("whsec_other", PAYLOAD, header, now=STAMP))

    def test_a_stamp_outside_the_replay_window_is_refused_in_both_directions(self):
        header = sign_payload(SECRET, PAYLOAD, STAMP)
        inside = STAMP + REPLAY_TOLERANCE_SECONDS
        self.assertTrue(verify_signature(SECRET, PAYLOAD, header, now=inside))
        self.assertFalse(verify_signature(SECRET, PAYLOAD, header, now=inside + 1))
        self.assertFalse(verify_signature(SECRET, PAYLOAD, header,
                                          now=STAMP - REPLAY_TOLERANCE_SECONDS - 1))

    def test_a_malformed_header_is_refused(self):
        for header in ("", "nonsense", f"t={STAMP}", "v1=" + "a" * 64,
                       f"t=later,v1={'a' * 64}", f"t={STAMP},v1=tooshort",
                       f"t={STAMP},v1={'A' * 64}"):
            with self.assertRaises(ValidationError, msg=header):
                parse_signature_header(header)

    def test_an_empty_secret_or_negative_stamp_is_refused(self):
        with self.assertRaises(ValidationError):
            sign_payload("", PAYLOAD, STAMP)
        with self.assertRaises(ValidationError):
            sign_payload(SECRET, PAYLOAD, -1)


class WebhookDispatcherTest(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(NOW)
        self.queue = JobQueue()
        self.dispatcher = WebhookDispatcher(SECRET, self.queue, clock=self.clock)
        self.seen: list[tuple[str, bytes, dict]] = []

    def _accept(self, event_type: str, body: bytes, headers: dict) -> int:
        self.seen.append((event_type, body, headers))
        return 202

    def test_enqueue_wraps_the_event_and_queues_it(self):
        job = self.dispatcher.enqueue("invoice.finalized", {"invoice_id": "inv_1"})
        self.assertEqual(job.kind, WEBHOOK_JOB_KIND)
        self.assertEqual(job.payload["type"], "invoice.finalized")
        self.assertEqual(job.payload["data"], {"invoice_id": "inv_1"})
        self.assertEqual(job.payload["created_at"], int(NOW.timestamp()))
        self.assertEqual(self.queue.pending_count(), 1)
        with self.assertRaises(ValidationError):
            self.dispatcher.enqueue("  ", {})

    def test_the_signed_payload_is_a_snapshot_of_the_caller_s_data(self):
        data = {"invoice_id": "inv_1", "lines": [{"amount": 100}]}
        job = self.dispatcher.enqueue("invoice.finalized", data)
        data["invoice_id"] = "inv_tampered"
        data["lines"][0]["amount"] = 999
        self.assertEqual(job.payload["data"],
                         {"invoice_id": "inv_1", "lines": [{"amount": 100}]})

    def test_delivery_signs_a_body_the_receiver_can_verify(self):
        job = self.dispatcher.enqueue("invoice.finalized", {"invoice_id": "inv_1"})
        self.assertTrue(self.dispatcher.deliver(job, self._accept))
        event_type, body, headers = self.seen[0]
        self.assertEqual(event_type, "invoice.finalized")
        self.assertEqual(json.loads(body)["data"], {"invoice_id": "inv_1"})
        self.assertEqual(headers["X-Ledgerline-Event"], "invoice.finalized")
        self.assertTrue(verify_signature(SECRET, body, headers["X-Ledgerline-Signature"],
                                         now=int(NOW.timestamp())))
        self.assertIsNone(job.last_error)

    def test_a_rejected_delivery_records_the_status(self):
        job = self.dispatcher.enqueue("invoice.finalized", {})
        self.assertFalse(self.dispatcher.deliver(job, lambda *_: 503))
        self.assertEqual(job.last_error, "transport returned status 503")

    def test_deliver_with_retry_gives_up_after_the_configured_attempts(self):
        attempts, slept = [], []
        dispatcher = WebhookDispatcher(SECRET, self.queue, clock=self.clock,
                                       retry_policy=RetryPolicy(max_attempts=3))
        job = dispatcher.enqueue("invoice.finalized", {})

        def always_reject(event_type: str, body: bytes, headers: dict) -> int:
            attempts.append(event_type)
            return 500

        self.assertFalse(dispatcher.deliver_with_retry(job, always_reject,
                                                       sleep=slept.append))
        self.assertEqual(len(attempts), 3)
        self.assertEqual(job.last_error, "transport returned status 500")

    def test_an_event_type_over_its_budget_is_refused(self):
        limited = WebhookDispatcher(
            SECRET, self.queue, clock=self.clock,
            limiter=RateLimiter(rate_per_second=1.0, capacity=2, clock=self.clock))
        limited.enqueue("invoice.finalized", {})
        limited.enqueue("invoice.finalized", {})
        with self.assertRaises(RateLimitedError):
            limited.enqueue("invoice.finalized", {})
        limited.enqueue("invoice.voided", {})


if __name__ == "__main__":
    unittest.main()
