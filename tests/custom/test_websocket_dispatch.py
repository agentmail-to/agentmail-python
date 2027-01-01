import datetime as dt
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentmail.core.events import EventType
from agentmail.websockets.socket_client import (
    AsyncWebsocketsSocketClient,
    Error,
    MessageDeliveredEvent,
    MessageReceivedEvent,
    Subscribed,
    WebsocketsSocketClient,
)

STAMP = "2026-01-02T03:04:05Z"
DELIVERED = {
    "type": "event",
    "event_type": "message.delivered",
    "event_id": "evt",
    "delivery": {
        "inbox_id": "i",
        "thread_id": "t",
        "message_id": "m",
        "timestamp": STAMP,
        "recipients": ["a@example.org"],
    },
}
UNKNOWN = {"type": "event", "event_type": "message.future", "event_id": "evt"}
ACK = {"type": "subscribed", "inbox_ids": ["i"]}
FRAMES = [
    json.dumps(ACK),
    json.dumps(UNKNOWN),
    json.dumps({"type": "heartbeat"}),
    b"binary",
    json.dumps(DELIVERED),
    json.dumps({"type": "error", "name": "bad", "message": "unknown inbox"}),
]


def check_messages(messages: list[Any]) -> None:
    assert [type(item) for item in messages] == [Subscribed, bytes, MessageDeliveredEvent, Error]
    assert messages[1] == b"binary"
    assert messages[2].delivery.timestamp == dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize("listen", [False, True])
def test_sync_skips_unknown_frames_and_keeps_listening(listen: bool) -> None:
    wire = MagicMock()
    wire.__iter__.return_value = FRAMES
    socket = WebsocketsSocketClient(websocket=wire)
    messages: list[Any] = []
    if listen:
        socket.on(EventType.MESSAGE, messages.append)
        socket.start_listening()
    else:
        messages = list(socket)
    check_messages(messages)


@pytest.mark.parametrize("listen", [False, True])
async def test_async_skips_unknown_frames_and_keeps_listening(listen: bool) -> None:
    wire = MagicMock()
    wire.__aiter__.return_value = FRAMES
    socket = AsyncWebsocketsSocketClient(websocket=wire)
    messages: list[Any] = []
    if listen:
        socket.on(EventType.MESSAGE, messages.append)
        await socket.start_listening()
    else:
        messages = [item async for item in socket]
    check_messages(messages)


@pytest.mark.parametrize(
    "payload", [UNKNOWN, {"type": "heartbeat"}, {"type": "event"}, {}, {"type": "event", "event_type": []}, None]
)
async def test_recv_preserves_unknown_json_without_inventing_a_model(payload: Any) -> None:
    wire = MagicMock()
    wire.recv.return_value = json.dumps(payload)
    assert WebsocketsSocketClient(websocket=wire).recv() == payload
    wire.recv = AsyncMock(return_value=json.dumps(payload))
    assert await AsyncWebsocketsSocketClient(websocket=wire).recv() == payload


@pytest.mark.parametrize("suffix", ["", ".spam", ".blocked", ".unauthenticated"])
def test_received_variants_preserve_wire_aliases_and_extra_fields(suffix: str) -> None:
    common: dict[str, Any] = dict(
        inbox_id="i", thread_id="t", labels=[], timestamp=STAMP, size=1, created_at=STAMP, updated_at=STAMP
    )
    payload = {
        "type": "event",
        "event_type": "message.received" + suffix,
        "event_id": "evt",
        "message": {**common, "message_id": "m", "from": "a@example.org", "to": ["b@example.org"]},
        "thread": {**common, "senders": [], "recipients": [], "last_message_id": "m", "message_count": 1},
        "extension": "extra",
    }
    wire = MagicMock()
    wire.recv.return_value = json.dumps(payload)
    event = WebsocketsSocketClient(websocket=wire).recv()
    assert isinstance(event, MessageReceivedEvent)
    assert event.message.from_ == "a@example.org"
    assert event.event_type == payload["event_type"]
    assert getattr(event, "extension") == "extra"
    # A future event can reuse the entire shape. Only its tag tells it apart.
    payload["event_type"] = "message.future"
    wire.recv.return_value = json.dumps(payload)
    assert WebsocketsSocketClient(websocket=wire).recv() == payload


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_invalid_json_reports_error_without_losing_the_next_event(asynchronous: bool) -> None:
    wire = MagicMock()
    frames = ["{", json.dumps(DELIVERED)]
    wire.__iter__.return_value = frames
    wire.__aiter__.return_value = frames
    socket = AsyncWebsocketsSocketClient(websocket=wire) if asynchronous else WebsocketsSocketClient(websocket=wire)
    events: list[Any] = []
    socket.on(EventType.OPEN, lambda _: events.append("open"))
    socket.on(EventType.ERROR, lambda exc: events.append(type(exc)))
    socket.on(EventType.MESSAGE, lambda event: events.append(type(event)))
    socket.on(EventType.CLOSE, lambda _: events.append("close"))
    if isinstance(socket, AsyncWebsocketsSocketClient):
        await socket.start_listening()
    else:
        socket.start_listening()
    assert events == ["open", json.JSONDecodeError, MessageDeliveredEvent, "close"]


def test_partial_delivery_stays_a_delivery_during_schema_drift() -> None:
    wire = MagicMock()
    wire.recv.return_value = json.dumps({**DELIVERED, "delivery": {"inbox_id": "i"}})
    event = WebsocketsSocketClient(websocket=wire).recv()
    assert isinstance(event, MessageDeliveredEvent)
    assert event.delivery.inbox_id == "i"
