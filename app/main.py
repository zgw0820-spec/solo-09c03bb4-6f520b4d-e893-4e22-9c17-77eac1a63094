"""FastAPI application: local drill of the IPTV two-slot multicast switch."""
from __future__ import annotations

from typing import Callable, List, Optional, TypeVar

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from .engine import EngineError, MulticastEngine
from .models import (
    AckRequest,
    ChannelView,
    OperationView,
    PacketReceipt,
    PacketView,
    SelectionRequest,
    SendPacketRequest,
    SlotView,
    SystemState,
)
from .runtime import Runtime

# --- provisioning -----------------------------------------------------------
# Three channels, each with its own subscriber ports.
PROVISIONED = {
    "ch-sports": ["port-1", "port-2", "port-3"],
    "ch-news": ["port-4", "port-5"],
    "ch-movies": ["port-6", "port-7", "port-8"],
}

runtime = Runtime(PROVISIONED)

T = TypeVar("T")


def _serve(fn: Callable[[MulticastEngine], T]) -> T:
    """Run one request against the current round, atomically with /reset.

    A receipt that arrives while a reset is in progress therefore either
    completes against its own round before the swap or sees the new round and
    is rejected as unknown; it can never hit a different channel's operation.
    """
    with runtime.lock:
        return fn(runtime.engine)


app = FastAPI(
    title="IPTV Multicast HW-Table Drill",
    version="1.1.0",
    description=(
        "Two hardware multicast table slots, three pre-provisioned channels. "
        "Installs occupy slots on acceptance; only failed installs or "
        "successful withdraws release them; free slots auto-backfill the "
        "current selection. Confirmed entries forward in hardware, the rest "
        "in software. Every numbered packet reaches each subscriber port once. "
        "Operation ids are never reused after a reset or restart, so a delayed "
        "receipt from a previous round is rejected with 404."
    ),
)


@app.exception_handler(EngineError)
async def engine_error_handler(_request, exc: EngineError):
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.get("/", tags=["meta"])
def root():
    status = runtime.status()
    return {
        "service": "iptv-multicast-drill",
        "docs": "/docs",
        "channels": PROVISIONED,
        **status,
    }


@app.post("/admin/reset", tags=["admin"])
def reset():
    """Start a new empty drill round.  Op ids keep counting upwards.

    On a persistence failure the current round is kept as-is (HTTP 500):
    pending operations stay acknowledgeable and recorded packets stay
    queryable.
    """
    return runtime.reset()


@app.get("/admin/status", tags=["admin"])
def admin_status():
    """Current session number and the next op_id that will be issued."""
    return runtime.status()


@app.get("/state", response_model=SystemState, tags=["state"])
def get_state():
    return _serve(lambda eng: eng.snapshot())


@app.get("/slots", response_model=List[SlotView], tags=["state"])
def get_slots():
    return _serve(lambda eng: eng.snapshot()["slots"])


@app.get("/channels", response_model=List[ChannelView], tags=["channels"])
def list_channels():
    return _serve(lambda eng: eng.snapshot()["channels"])


@app.get("/channels/{channel_id}", response_model=ChannelView, tags=["channels"])
def get_channel(channel_id: str):
    def lookup(eng: MulticastEngine):
        for view in eng.snapshot()["channels"]:
            if view["channel"] == channel_id:
                return view
        raise HTTPException(status_code=404, detail=f"unknown channel: {channel_id}")

    return _serve(lookup)


@app.put("/selection", tags=["selection"])
def update_selection(body: SelectionRequest):
    """Manager (re)selects up to two accelerated channels. No receipt needed."""
    return _serve(lambda eng: eng.select(body.channels))


@app.get("/selection", tags=["selection"])
def get_selection():
    return _serve(
        lambda eng: {"selected_channels": eng.snapshot()["selected_channels"]}
    )


@app.post("/channels/{channel_id}/withdraw", response_model=OperationView, tags=["table"])
def withdraw_channel(channel_id: str):
    """Withdraw a table entry. If the install is still pending, it is deferred."""
    return _serve(lambda eng: eng.withdraw(channel_id))  # type: ignore[return-value]


@app.post("/channels/{channel_id}/retry-install", tags=["table"])
def retry_install(channel_id: str):
    """Retry a failed install (channel must still be selected)."""
    return _serve(lambda eng: eng.retry_install(channel_id))


@app.post("/channels/{channel_id}/retry-withdraw", response_model=OperationView, tags=["table"])
def retry_withdraw(channel_id: str):
    """Re-issue a withdraw whose receipt was a failure."""
    return _serve(lambda eng: eng.retry_withdraw(channel_id))  # type: ignore[return-value]


@app.get("/operations", response_model=List[OperationView], tags=["operations"])
def list_operations(pending_only: bool = Query(False)):
    return _serve(
        lambda eng: eng.list_operations(include_finished=not pending_only)
    )


@app.post("/operations/{op_id}/ack", tags=["operations"])
def acknowledge(op_id: int, body: AckRequest):
    """Deliver a delayed receipt. success=false simulates a switch-side failure.

    Only operations of the current drill round exist here.  A receipt from a
    previous round (before /admin/reset or a restart) gets 404 and changes
    nothing: slots, backfill and packet forwarding stay exactly as they were.
    """
    return _serve(lambda eng: eng.acknowledge(op_id, body.success, body.note))


@app.post("/channels/{channel_id}/packets", response_model=PacketView, tags=["packets"])
def send_packet(channel_id: str, body: SendPacketRequest):
    """Inject a numbered packet; delivered once per subscriber port immediately."""
    return _serve(
        lambda eng: eng.send_packet(channel_id, body.seq, body.payload)
    )  # type: ignore[return-value]


@app.get("/channels/{channel_id}/packets/{seq}", response_model=PacketView, tags=["packets"])
def get_packet(channel_id: str, seq: int):
    return _serve(lambda eng: eng.get_packet(channel_id, seq))  # type: ignore[return-value]


@app.get("/packets", response_model=List[PacketView], tags=["packets"])
def list_packets(channel: Optional[str] = Query(None)):
    return _serve(lambda eng: eng.list_packets(channel))


@app.get("/events", tags=["observability"])
def list_events():
    return _serve(lambda eng: eng.list_events())
