import json

from eskit.events.ai_tracer import AITracer
from eskit.events.bus import EventBus
from eskit.events.generated import AI_TOOL_CALL, EventEmitter


def test_tracer_writes_event(tmp_path):
    path = tmp_path / "trace.jsonl"

    bus = EventBus()
    tracer = AITracer(bus.flow_id, path=path)
    bus.subscribe(tracer)

    emitter = EventEmitter(bus)

    emitter.tool_call(
        tool="index_create",
        arguments={"index": "wait_test"},
    )

    lines = path.read_text(encoding="utf-8").splitlines()

    assert len(lines) == 1

    event = json.loads(lines[0])

    assert event["type_id"] == AI_TOOL_CALL
    assert event["sequence_id"] == 1
    assert event["flow_id"] == bus.flow_id

    assert event["data"]["tool"] == "index_create"
    assert event["data"]["arguments"] == {
        "index": "wait_test",
    }


def test_tracer_appends_events(tmp_path):
    path = tmp_path / "trace.jsonl"

    bus = EventBus()
    tracer = AITracer(bus.flow_id, path=path)
    bus.subscribe(tracer)

    emitter = EventEmitter(bus)

    emitter.tool_call(
        tool="index_create",
        arguments={"index": "wait_test"},
    )
    emitter.tool_call(
        tool="wait_tool",
        arguments={
            "duration": 5,
            "previous_tool": "index_create",
            "next_tool": "index_delete",
        },
    )

    lines = path.read_text(encoding="utf-8").splitlines()

    assert len(lines) == 2

    first = json.loads(lines[0])
    second = json.loads(lines[1])

    assert first["sequence_id"] == 1
    assert second["sequence_id"] == 2

    assert first["data"]["tool"] == "index_create"
    assert second["data"]["tool"] == "wait_tool"


def test_mcp_event_names_keep_their_existing_trace_ids(tmp_path):
    path = tmp_path / "trace.jsonl"
    bus = EventBus()
    bus.subscribe(AITracer(bus.flow_id, path=path))
    emitter = EventEmitter(bus)
    details = {"example": "preserved"}
    emitter.context_activation_started(details)
    emitter.context_activation_completed(details)
    emitter.context_activation_blocked(details)
    emitter.mcp_connection_started(transport="streamable_http", sdk_mode="auto", timeout_seconds=30.0)
    emitter.mcp_connection_completed(attempts=1, outcome="connected", is_connected=True, duration_ms=5,
                                     transport="streamable_http", sdk_mode="auto", timeout_seconds=30.0)
    emitter.mcp_tool_discovery_started(server_id="fixture", max_tools=12, transport="streamable_http", exclude=[])
    emitter.mcp_tool_discovery_completed(
        server_id="fixture", pages=1, received=2, evaluated=2, selected=1, exclusions=1, max_tools=12,
        missing_includes=["missing"], termination="catalog_exhausted", duration_ms=6,
    )
    emitter.mcp_session_ended(outcome="interrupted")
    emitter.mcp_cleanup_completed(outcome="closed", clients=1)

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(event["type_id"], event["type"]) for event in records] == list(enumerate((
        "ai.context_activation_started", "ai.context_activation_completed", "ai.context_activation_blocked",
        "mcp.connection_started", "mcp.connection_completed", "mcp.tool_discovery_started",
        "mcp.tool_discovery_completed", "mcp.session_ended", "mcp.cleanup_completed",
    ), start=1014))
    assert all(record["data"] == {"details": details} for record in records[:3])
    assert [record["data"] for record in records[3:]] == [
        {"server_id": None, "call_id": None, "server_origin": None, "server_url": None,
         "transport": "streamable_http", "sdk_mode": "auto", "timeout_seconds": 30.0, "connection_id": None},
        {"attempts": 1, "outcome": "connected", "reason": None, "is_connected": True,
         "duration_ms": 5, "server_id": None, "call_id": None, "server_origin": None, "server_url": None,
         "transport": "streamable_http", "sdk_mode": "auto", "timeout_seconds": 30.0,
         "protocol_version": None, "server_name": None, "server_version": None, "connection_id": None},
        {"server_id": "fixture", "call_id": None, "max_tools": 12, "server_origin": None, "server_url": None,
         "transport": "streamable_http", "include": None, "exclude": []},
        {"server_id": "fixture", "call_id": None, "pages": 1, "received": 2, "evaluated": 2,
         "selected": 1, "exclusions": 1, "max_tools": 12, "missing_includes": ["missing"],
         "termination": "catalog_exhausted", "duration_ms": 6, "selected_tools": None},
        {"outcome": "interrupted"},
        {"outcome": "closed", "clients": 1, "call_id": None},
    ]
