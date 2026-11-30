"""Process runtime: the current drill engine plus the durable id ledger.

All HTTP handlers run their work under :attr:`Runtime.lock`.  That makes a
reset atomic with respect to receipts: an acknowledgement either completes
against the round it was issued in (and is valid), or it runs after the swap and
the old operation is unknown -> 404.  There is no window in which a handler
holds the previous engine while the new round is already visible.
"""
from __future__ import annotations

import os
import threading
from typing import Dict, List, Optional

from .engine import HARDWARE_SLOTS, MulticastEngine
from .store import OpIdLedger

DEFAULT_STATE_DIR = "state"


class Runtime:
    def __init__(
        self,
        provisioned: Dict[str, List[str]],
        slot_count: int = HARDWARE_SLOTS,
        state_dir: Optional[str] = None,
    ):
        self.lock = threading.RLock()
        self._provisioned = {ch: list(ports) for ch, ports in provisioned.items()}
        self._slot_count = slot_count
        directory = state_dir
        if directory is None:
            directory = os.environ.get("DRILL_STATE_DIR", DEFAULT_STATE_DIR)
        self.ledger = OpIdLedger(directory)
        self.engine = self._build_engine()

    def _build_engine(self, session: Optional[int] = None) -> MulticastEngine:
        return MulticastEngine(
            self._provisioned,
            slot_count=self._slot_count,
            op_id_source=self.ledger.reserve_op_id,
            session=self.ledger.generation if session is None else session,
        )

    def reset(self) -> Dict[str, object]:
        """Start a new empty drill round, keeping the op_id high-water mark.

        The ledger write (session bump) happens first.  If it fails the current
        engine is left untouched, so in-flight operations are still
        acknowledgeable and previously sent packets still queryable.
        """
        with self.lock:
            session = self.ledger.begin_session()
            candidate = self._build_engine(session=session)
            self.engine = candidate
            return {
                "reset": True,
                "session": session,
                "next_op_id": self.ledger.max_op_id + 1,
            }

    def status(self) -> Dict[str, object]:
        with self.lock:
            return {
                "session": self.engine.session,
                "next_op_id": self.ledger.max_op_id + 1,
                "state_dir": str(self.ledger.state_dir),
                "hardware_slots": self.engine.slot_count,
            }
