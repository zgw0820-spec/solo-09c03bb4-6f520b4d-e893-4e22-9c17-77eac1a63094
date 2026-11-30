"""Test bootstrap: keep the durable op-id ledger out of the repository.

Imported before ``app.main`` so the module-level runtime uses a throw-away
state directory.  The ledger persists across resets/restarts by design, which
is exactly what the stale-receipt tests exercise.
"""
import os
import tempfile

os.environ.setdefault(
    "DRILL_STATE_DIR", tempfile.mkdtemp(prefix="drill-test-state-")
)
