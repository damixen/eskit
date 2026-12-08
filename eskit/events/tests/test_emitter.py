import pytest

from eskit.events.bus import EventBus
from eskit.events.generated import (
    EventEmitter,
    AI_TOOL_CALL,
    AI_TOOL_RESULT,
)


def test_emitter_uses_bus_sequence_ids():
    events = []

    bus = EventBus()
    bus.subscribe(events.append)

    emitter = EventEmitter(bus)

    emitter.tool_call(
        tool="index_status",
        arguments={"index": "logs-*"},
    )

    emitter.tool_result(
        tool="index_status",
        result={"status": "green"},
    )

    assert len(events) == 2

    assert events[0].type_id == AI_TOOL_CALL
    assert events[0].sequence_id == 1

    assert events[1].type_id == AI_TOOL_RESULT
    assert events[1].sequence_id == 2


def test_emitter_without_bus_skips_event_creation(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("No event should be created without a bus.")

    monkeypatch.setattr("eskit.events.generated.Event.create", unexpected)
    emitter = EventEmitter()
    emitter.tool_call_started(call_id="fixture", implementation="mcp")
    emitter.mcp_connection_completed(attempts=1, outcome="connected", is_connected=True, duration_ms=0,
                                     transport="streamable_http", sdk_mode="auto", timeout_seconds=30.0)
    emitter.tool_result("fixture", {"status": "success"})


def test_ai_emission_still_propagates_listener_errors():
    def fail(event):
        raise OSError("fixture listener failure")

    bus = EventBus()
    bus.subscribe(fail)
    emitter = EventEmitter(bus)
    with pytest.raises(OSError, match="fixture listener failure"):
        emitter.tool_result("fixture", {"status": "success"})
    with pytest.raises(OSError, match="fixture listener failure"):
        emitter.mcp_connection_started(transport="streamable_http", sdk_mode="auto", timeout_seconds=30.0)

    isolated = EventEmitter(bus, isolate_listener_errors=True)
    isolated.mcp_connection_started(transport="streamable_http", sdk_mode="auto", timeout_seconds=30.0)
