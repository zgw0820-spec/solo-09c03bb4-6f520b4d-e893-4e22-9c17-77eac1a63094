"""Durable operation-id ledger.

The receipt API acknowledges an operation by a bare integer ``op_id``.  After a
reset (or a process restart) the in-memory operation table no longer contains
the previous round's operations, so a delayed receipt can only be recognised as
stale if the service never issues the same number twice inside one data volume.

This module persists the smallest possible fact to guarantee that: the highest
op_id ever issued and the current drill session number.  It is intentionally
*not* a full state store -- channels, slots, packets and operations still live
in memory and the drill still starts empty; only the id high-water mark and the
session counter survive.

Failure policy is fail-closed:

* an unreadable/corrupt ledger refuses to start or allocate (it is never
  silently reset to zero, which would allow id reuse);
* a write failure raises :class:`PersistenceError` before the in-memory engine
  changes, so a failed reset keeps the current drill intact.
"""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Union

try:  # POSIX only; the container target is Linux
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from .engine import EngineError

LEDGER_FILE = "ledger.json"
LOCK_FILE = ".ledger.lock"
FORMAT_VERSION = 1


class PersistenceError(EngineError):
    """The durable ledger could not be read or written."""

    def __init__(self, message: str):
        super().__init__(message, status_code=500)


@dataclass(frozen=True)
class LedgerState:
    max_op_id: int = 0
    generation: int = 0


class OpIdLedger:
    """Monotonic op_id allocator backed by one JSON file in the data volume."""

    def __init__(self, state_dir: Union[str, os.PathLike[str]]):
        self._dir = Path(state_dir)
        self._path = self._dir / LEDGER_FILE
        self._lock = threading.Lock()
        # Read once at startup: a corrupt ledger is a hard error, not a reset.
        self._state = self._read_strict()

    # ------------------------------------------------------------- properties
    @property
    def state_dir(self) -> Path:
        return self._dir

    @property
    def max_op_id(self) -> int:
        return self._state.max_op_id

    @property
    def generation(self) -> int:
        return self._state.generation

    # --------------------------------------------------------------- ledger IO
    def _read_strict(self) -> LedgerState:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # First run in a fresh data volume.
            return LedgerState()
        except OSError as exc:
            raise PersistenceError(
                f"cannot read operation ledger {self._path}: {exc}"
            ) from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise PersistenceError(
                f"operation ledger {self._path} is corrupt: {exc}"
            ) from exc
        if not isinstance(data, dict) or data.get("version") != FORMAT_VERSION:
            raise PersistenceError(
                f"operation ledger {self._path} has an unsupported format"
            )
        max_op_id = data.get("max_op_id")
        generation = data.get("generation")
        if (
            not isinstance(max_op_id, int)
            or isinstance(max_op_id, bool)
            or max_op_id < 0
            or not isinstance(generation, int)
            or isinstance(generation, bool)
            or generation < 0
        ):
            raise PersistenceError(
                f"operation ledger {self._path} has invalid counters"
            )
        return LedgerState(max_op_id=max_op_id, generation=generation)

    def _write_strict(self, state: LedgerState) -> None:
        """Atomically replace the ledger (tmp file + fsync + rename + dir fsync)."""
        tmp: Optional[Path] = None
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._dir / (
                f".{LEDGER_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            payload = json.dumps(
                {
                    "version": FORMAT_VERSION,
                    "max_op_id": state.max_op_id,
                    "generation": state.generation,
                },
                sort_keys=True,
            ) + "\n"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
            tmp = None
            # Persist the rename itself; without this a crash could lose the
            # new high-water mark and allow id reuse.
            dir_fd = os.open(self._dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise PersistenceError(
                f"cannot write operation ledger {self._path}: {exc}"
            ) from exc

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Cross-process lock so two server processes cannot issue the same id."""
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._dir / LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as exc:
            raise PersistenceError(
                f"cannot open operation ledger lock in {self._dir}: {exc}"
            ) from exc
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:  # pragma: no cover - unlock best effort
                    pass
            os.close(fd)

    # ----------------------------------------------------------------- public
    def reserve_op_id(self) -> int:
        """Issue the next integer id, persisting the new high-water mark first."""
        with self._lock, self._exclusive():
            # Re-read under the lock: another process may have advanced it.
            current = self._read_strict()
            new_state = LedgerState(
                max_op_id=current.max_op_id + 1,
                generation=current.generation,
            )
            self._write_strict(new_state)
            self._state = new_state
            return new_state.max_op_id

    def begin_session(self) -> int:
        """Start a new drill round; returns the new session number.

        The op_id counter is deliberately *not* reset.  The write happens
        before the caller swaps engines, so a failure leaves the current drill
        fully usable.
        """
        with self._lock, self._exclusive():
            current = self._read_strict()
            new_state = LedgerState(
                max_op_id=current.max_op_id,
                generation=current.generation + 1,
            )
            self._write_strict(new_state)
            self._state = new_state
            return new_state.generation
