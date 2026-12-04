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
    expected = {
        1014: ("ai.context_activation_started", emitter.context_activation_started),
        1015: ("ai.context_activation_completed", emitter.context_activation_completed),
        1016: ("ai.context_activation_blocked", emitter.context_activation_blocked),
        1017: ("mcp.connection_started", emitter.mcp_connection_started),
        1018: ("mcp.connection_completed", emitter.mcp_connection_completed),
        1019: ("mcp.tool_discovery_started", emitter.mcp_tool_discovery_started),
        1020: ("mcp.tool_discovery_completed", emitter.mcp_tool_discovery_completed),
        1021: ("mcp.session_ended", emitter.mcp_session_ended),
        1022: ("mcp.cleanup_completed", emitter.mcp_cleanup_completed),
    }
    details = {"example": "preserved"}
    for _, emit in expected.values():
        emit(details)

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(event["type_id"], event["type"]) for event in records] == [
        (event_id, name) for event_id, (name, _) in expected.items()
    ]
    assert all(record["data"] == {"details": details} for record in records)
