"""Factory values that stay unique across pytest-xdist workers.

A ``factory.Sequence`` counts per process, so every xdist worker hands out
``user1``, ``TP01`` and ``test-project-1`` again. The workers share one
database, and a value under a unique index that another worker's open test
transaction holds makes the insert wait for that transaction to end. A wait
like that slows the test down; when the other test then waits for a lock this
one holds (a table lock taken to create vector storage, say), Postgres aborts
one of them with a deadlock error. The suffix below makes the values of each
worker its own; outside xdist it is empty.
"""

from __future__ import annotations

import os
import re

_WORKER = re.fullmatch(r"gw(\d+)", os.environ.get("PYTEST_XDIST_WORKER", ""))

#: ``w<n>`` on xdist worker ``gw<n>``, else empty: append it after the sequence number, so
#: ``user1`` + ``w11`` and ``user11`` + ``w1`` stay apart.
WORKER_SUFFIX = f"w{_WORKER.group(1)}" if _WORKER else ""
