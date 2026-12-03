"""Test package for ledgerline.

The library logs warnings on paths the suite deliberately exercises -- a rejected webhook, a
meter with no registered price, a lapsed credit grant -- so its logger is muted here to keep
test output to the results themselves.
"""

from __future__ import annotations

import logging

logging.getLogger("ledgerline").addHandler(logging.NullHandler())
logging.getLogger("ledgerline").propagate = False
