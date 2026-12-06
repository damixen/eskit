from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from eskit.ai.response import LLMResponse, ToolCall
from eskit.ai.tool import ToolDefinition
from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
from eskit.events.ai_cli_listener import AICLIListener
from eskit.events.ai_tracer import AITracer
from eskit.events.bus import EventBus
from eskit.events.disclosure import EventDisclosure, INDEPENDENT_SOURCES
from eskit.events.event import Event
from eskit.events.generated import AI_FUNCTION_CALL_COMPLETED, AI_LLM_PROMPT, AI_LLM_RESPONSE, AI_TOOL_CALL, AI_TOOL_RESULT, EventEmitter
from eskit.processing import PassAction, PassResult, TransformationOperation, TransformationReason, TransformationRecord


HOST = SourceRef(SourceKind.HOST, "host-fixture")
SERVER = SourceRef(SourceKind.MCP_SERVER, "server-fixture")
CANARY = "sensitive-fixture-value"
TRACE = DisclosureDestination.TRACE
CONSOLE = DisclosureDestination.CLI_TRANSCRIPT
REDACT = TransformationRecord(TransformationOperation.REDACT, TransformationReason.PRIVACY)
OMIT = TransformationRecord(TransformationOperation.OMIT, TransformationReason.PRIVACY)


def policy(*handlers, destinations=(TRACE, CONSOLE), sources=(HOST,)):
    profile = PolicyProfile(
        "fixture", tuple(SimpleNamespace(process=handler) for handler in handlers), frozenset(destinations),
    )
    return EventDisclosure(registry=PolicyRegistry((profile,)), selections={source: profile.name for source in sources})


def test_sinks_use_detached_dispatch_views_and_original_bus_payload(tmp_path, capsys):
    def redact(data):
        data["arguments"]["nested"]["message"] = "redacted\x1b"
        return PassResult(PassAction.MODIFY, data, records=(REDACT,))

    def omit(data):
        del data["arguments"]["remove"]
        return PassResult(PassAction.MODIFY, data, records=(OMIT,))

    bus = EventBus()
    disclosure = policy(redact, omit)
    path = tmp_path / "trace.jsonl"
    seen = []
    bus.subscribe(AICLIListener(verbose=True, disclosure=disclosure))
    bus.subscribe(AITracer(bus.flow_id, path, disclosure=disclosure))
    bus.subscribe(seen.append)
    arguments = {"nested": {"message": CANARY}, "remove": CANARY}
    EventEmitter(bus).tool_call("fixture", arguments, sources=(HOST,))

    record = json.loads(path.read_text())
    assert record["data"]["arguments"] == {"nested": {"message": "redacted\x1b"}}
    assert record["transformation"] == {
        "modified": True, "records": [
            {"operation": "redact", "reason": "privacy"}, {"operation": "omit", "reason": "privacy"},
        ],
    }
    assert (record["type_id"], record["type"], record["flow_id"], record["sequence_id"]) == (
        AI_TOOL_CALL, "ai.tool_call", bus.flow_id, 1,
    )
    assert seen[0].data["arguments"] is arguments
    assert seen[0].sources == (HOST,)
    assert arguments == {"nested": {"message": CANARY}, "remove": CANARY}
    console = capsys.readouterr()
    assert CANARY not in console.out + console.err + path.read_text()
    assert "\x1b" not in console.out and "redacted" in console.out
    assert "redact (privacy)" in console.out and "omit (privacy)" in console.out
    assert "sources" not in record and "host-fixture" not in path.read_text()


def test_direct_consumers_enforce_their_actual_destination(tmp_path, capsys):
    def redact(data):
        return PassResult(PassAction.MODIFY, {**data, "result": "redacted"})

    disclosure = policy(redact, destinations=(TRACE,))
    event = Event.create(AI_TOOL_RESULT, {"tool": "fixture", "result": CANARY}, sources=(HOST,))
    path = tmp_path / "trace.jsonl"
    AICLIListener(verbose=True, disclosure=disclosure)(event)
    AITracer("fixture", path, disclosure=disclosure)(event)

    assert capsys.readouterr() == ("", "")
    record = json.loads(path.read_text())
    assert record["data"]["result"] == "redacted"
    assert record["transformation"] == {"modified": True, "records": []}
    assert record["flow_id"] is None and record["sequence_id"] is None


@pytest.mark.parametrize(("sources", "reason"), [
    ((), "unresolved_source"),
    ((HOST, SERVER), "unsupported_mixed_sources"),
])
def test_unresolved_provenance_writes_safe_marker_and_preserves_sequence(tmp_path, capsys, monkeypatch, sources, reason):
    def unexpected(*args):
        pytest.fail("Blocked provenance reached payload normalization or policy execution.")

    monkeypatch.setattr("eskit.events.disclosure.normalize_payload", unexpected)
    disclosure = policy(unexpected)
    bus = EventBus()
    trace = tmp_path / "trace.jsonl"
    bus.subscribe(AICLIListener(verbose=True, disclosure=disclosure))
    bus.subscribe(AITracer(bus.flow_id, trace, disclosure=disclosure))
    events = EventEmitter(bus)
    events.tool_result("fixture", CANARY, sources=sources)
    events.tool_result("wait", "waited", sources=INDEPENDENT_SOURCES)
    first, second = map(json.loads, trace.read_text().splitlines())
    assert first["data"] == {}
    assert first["disclosure"] == {"status": "blocked", "reason": reason}
    assert first["type"] == "ai.tool_result" and first["flow_id"] == bus.flow_id
    assert (first["sequence_id"], second["sequence_id"]) == (1, 2)
    assert second["data"]["result"] == "waited" and "disclosure" not in second
    assert CANARY not in trace.read_text()
    capture = capsys.readouterr()
    assert CANARY not in capture.out + capture.err and "waited" in capture.out


@pytest.mark.parametrize(("mode", "status", "reason"), [
    ("blocked", "blocked", "policy_blocked"),
    ("exception", "failed", "processing_failed"),
    ("malformed", "failed", "invalid_event_disclosure"),
    ("identity", "failed", "invalid_event_disclosure"),
    ("object", "failed", "processing_failed"),
    ("number", "failed", "processing_failed"),
    ("unicode", "failed", "processing_failed"),
    ("records", "failed", "processing_failed"),
])
def test_policy_failure_hides_payload_and_intermediate_records(tmp_path, capsys, mode, status, reason):
    def redact(data):
        data["arguments"] = {"value": "redacted"}
        return PassResult(PassAction.MODIFY, data, records=(REDACT,))

    def fail(data):
        if mode == "blocked":
            return PassResult(PassAction.BLOCK, reason=CANARY, message=CANARY)
        if mode == "exception":
            raise RuntimeError(CANARY)
        if mode == "records":
            return PassResult(PassAction.MODIFY, data, records=(CANARY,))
        if mode == "identity":
            data["sequence_id"] = 999
        else:
            data["arguments"] = {
                "malformed": [CANARY], "object": {"value": SimpleNamespace(secret=CANARY)},
                "number": {"value": float("nan")}, "unicode": {"value": "\ud800"},
            }[mode]
        return PassResult(PassAction.MODIFY, data)

    disclosure = policy(redact, fail)
    bus = EventBus()
    trace = tmp_path / "trace.jsonl"
    seen = []
    bus.subscribe(AICLIListener(verbose=True, disclosure=disclosure))
    bus.subscribe(AITracer(bus.flow_id, trace, disclosure=disclosure))
    bus.subscribe(seen.append)
    EventEmitter(bus).tool_call("fixture", {"value": CANARY}, sources=(HOST,))

    record = json.loads(trace.read_text())
    assert record["data"] == {} and record["sequence_id"] == 1
    assert record["disclosure"] == {"status": status, "reason": reason}
    assert "transformation" not in record
    assert CANARY not in trace.read_text()
    assert capsys.readouterr() == ("", "")
    assert seen[0].data["arguments"]["value"] == CANARY


def test_pass_only_preserves_complete_supported_payloads(tmp_path, capsys, monkeypatch):
    from anthropic.types import TextBlock, ToolUseBlock
    from ollama import Message

    from eskit.cli import CommandContext, RenderOptions
    from eskit.resource_type import ResourceType
    from eskit.result import ResourceTarget, Result

    snapshots = []

    def keep(data):
        snapshots.append(data)
        return PassResult(PassAction.PASS)

    def unexpected(*args, **kwargs):
        pytest.fail("Normalization invoked an SDK serialization or copy hook.")

    monkeypatch.setattr(TextBlock, "model_dump", unexpected)
    monkeypatch.setattr(TextBlock, "__deepcopy__", unexpected)
    monkeypatch.setattr(Message, "model_dump", unexpected)

    disclosure = policy(keep)
    path = tmp_path / "trace.jsonl"
    tracer = AITracer("fixture", path, disclosure=disclosure)
    console = AICLIListener(verbose=True, disclosure=disclosure)
    sdk_text = TextBlock(type="text", text="SDK text", citations=None, extra_field={"nested": [CANARY]})
    sdk_call = ToolUseBlock(type="tool_use", id="sdk-id", name="fixture", input={"arg": CANARY})
    sdk_message = Message(role="assistant", content="Ollama text", thinking="Ollama thinking")
    prompt = Event.create(AI_LLM_PROMPT, {
        "system_prompt": CANARY,
        "messages": [{"role": "assistant", "content": [sdk_text, sdk_call], "unrelated": True}, sdk_message],
        "tool_def": [ToolDefinition("fixture", "Definition", {"type": "object"})],
        "active_contexts": ["fixture-context"],
        "input_token_counts": {"all": 10},
        "provider_options": {"nested": ["option"]},
        "additional": {"preserved": True},
    }, sources=(HOST,))
    response = Event.create(AI_LLM_RESPONSE, {
        "response": LLMResponse(text="OK", tool_calls=[ToolCall("call", "fixture", {"x": 1})], content=[sdk_text]),
        "usage": {"input_tokens": 10, "internal": CANARY},
        "stop_reason": "final_response",
    }, sources=(HOST,))
    command = Event.create(AI_FUNCTION_CALL_COMPLETED, {
        "function": "fixture",
        "result": Result.ok(
            {"entry": CANARY},
            context=ResourceTarget(ResourceType.INDEX, "index"),
            command_context=CommandContext(
                {"hosts": [], "placeholder": "${ESKIT_DISCLOSURE_CANARY}"}, "host-fixture",
                RenderOptions("json", ["value"], [], False, {"paths": [("nested", "field")]}),
                "fixture", False, True, None,
            ),
        ),
    }, sources=(HOST,))
    for event in (prompt, response, command):
        tracer(event)
        console(event)

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert all("transformation" not in item and "disclosure" not in item for item in records)
    prompt_data, response_data, command_data = [item["data"] for item in records]
    assert prompt_data == {
        **prompt.data,
        "messages": [
            {"role": "assistant", "content": [
                {"type": "text", "text": "SDK text", "citations": None, "extra_field": {"nested": [CANARY]}},
                vars(sdk_call),
            ], "unrelated": True},
            vars(sdk_message),
        ],
        "tool_def": [{"name": "fixture", "description": "Definition", "input_schema": {"type": "object"}}],
    }
    assert response_data == {
        "response": {"text": "OK", "tool_calls": [
            {"id": "call", "name": "fixture", "arguments": {"x": 1}, "output_mode": "raw"},
        ], "content": prompt_data["messages"][0]["content"][:1]},
        "usage": {"input_tokens": 10, "internal": CANARY},
        "stop_reason": "final_response",
    }
    assert command_data["result"] == {
        "code": "SUCCESS", "message": "", "value": {"entry": CANARY}, "projected": None,
        "context": {"resource": ResourceType.INDEX.value, "name": "index"},
        "command_context": {
            "config": {"hosts": [], "placeholder": "${ESKIT_DISCLOSURE_CANARY}"}, "host": "host-fixture",
            "render": {"output_format": "json", "fields": ["value"], "views": [], "flat": False,
                       "view_config": {"paths": [["nested", "field"]]}},
            "command": "fixture", "dry_run": False, "force": True, "confirmed": None,
        },
    }
    assert snapshots == [prompt_data, prompt_data, response_data, response_data, command_data, command_data]
    assert prompt.data["messages"][0]["content"][0] is sdk_text
    assert response.data["response"].content[0] is sdk_text
    assert command.data["result"].command_context.render.view_config == {"paths": [("nested", "field")]}
    assert "AI >>\nOK" in capsys.readouterr().out


def test_one_field_change_preserves_unrelated_prompt_payload(tmp_path):
    def change(data):
        data["system_prompt"] = "redacted"
        return PassResult(PassAction.MODIFY, data, records=(REDACT,))

    path = tmp_path / "trace.jsonl"
    original = {"system_prompt": CANARY, "messages": [{"role": "user", "content": "keep"}],
                "tool_def": [{"name": "keep"}], "extra": {"nested": [1, 2]}, "timestamp": "payload field"}
    AITracer("fixture", path, disclosure=policy(change))(
        Event.create(AI_LLM_PROMPT, original, sources=(HOST,)),
    )
    record = json.loads(path.read_text())
    assert record["data"] == {**original, "system_prompt": "redacted"}
    assert record["timestamp"] != original["timestamp"]
    assert original["system_prompt"] == CANARY


@pytest.mark.parametrize("stage", ["source", "replacement"])
def test_unsupported_payload_never_invokes_hooks_or_exposes_values(tmp_path, capsys, stage):
    class Unsupported:
        @property
        def secret(self):
            pytest.fail("Read arbitrary property.")

        def model_dump(self):
            pytest.fail("Invoked arbitrary model serializer.")

        def __deepcopy__(self, memo):
            pytest.fail("Invoked arbitrary object copier.")

        def __str__(self):
            pytest.fail("Stringified unsupported object.")

    value = Unsupported()

    def transform(data):
        if stage == "source":
            pytest.fail("Policy ran with unsupported source data.")
        data["result"]["unsupported"] = value
        return PassResult(PassAction.MODIFY, data)

    disclosure = policy(transform)
    path = tmp_path / "trace.jsonl"
    result = {"sensitive": CANARY}
    if stage == "source":
        result["unsupported"] = value
    event = Event.create(AI_TOOL_RESULT, {"tool": "fixture", "result": result}, sources=(HOST,))
    AITracer("fixture", path, disclosure=disclosure)(event)
    AICLIListener(verbose=True, disclosure=disclosure)(event)
    assert capsys.readouterr() == ("", "")
    trace = path.read_text()
    assert CANARY not in trace
    record = json.loads(trace)
    reason = "invalid_event_disclosure" if stage == "source" else "processing_failed"
    assert record["data"] == {} and record["disclosure"] == {"status": "failed", "reason": reason}
    assert "transformation" not in record


def test_serialization_failure_uses_safe_trace_marker(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError(CANARY)

    monkeypatch.setattr("eskit.events.disclosure.json", SimpleNamespace(dumps=fail))
    disclosure = policy(lambda data: PassResult(PassAction.PASS))
    path = tmp_path / "trace.jsonl"
    AITracer("fixture", path, disclosure=disclosure)(
        Event.create(AI_TOOL_RESULT, {"tool": "fixture", "result": CANARY}, sources=(HOST,)),
    )
    trace = path.read_text()
    assert CANARY not in trace
    assert json.loads(trace)["disclosure"] == {"status": "failed", "reason": "invalid_event_disclosure"}


@pytest.mark.parametrize("restrictive", [False, True])
def test_trace_io_errors_keep_existing_propagation(tmp_path, restrictive):
    disclosure = policy(lambda _: PassResult(PassAction.BLOCK, reason="blocked", message="Blocked.")) if restrictive else None
    bus = EventBus()
    bus.subscribe(AITracer(bus.flow_id, tmp_path, disclosure=disclosure))
    seen = []
    bus.subscribe(seen.append)
    with pytest.raises(IsADirectoryError):
        EventEmitter(bus).tool_call("fixture", {}, sources=(HOST,))
    assert seen == []


def test_malformed_envelope_is_omitted_instead_of_exposing_identity(tmp_path, capsys):
    disclosure = policy(lambda data: PassResult(PassAction.PASS))
    path = tmp_path / "trace.jsonl"
    event = replace(Event.create(AI_TOOL_CALL, {"tool": "fixture"}, sources=(HOST,)), flow_id="bad\x1b")
    AITracer("fixture", path, disclosure=disclosure)(event)
    AICLIListener(verbose=True, disclosure=disclosure)(event)
    assert not path.exists()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("restrictive", [False, True])
def test_direct_input_uses_fixed_prompt_when_disclosure_cannot_be_resolved(tmp_path, capsys, monkeypatch, restrictive):
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_command

    def read(prompt):
        print(prompt, end="")
        return "fixture answer"

    monkeypatch.setattr("builtins.input", read)
    disclosure = policy(lambda data: PassResult(PassAction.PASS)) if restrictive else EventDisclosure()
    bus = EventBus()
    trace = tmp_path / "trace.jsonl"
    bus.subscribe(AICLIListener(verbose=True, disclosure=disclosure))
    bus.subscribe(AITracer(bus.flow_id, trace, disclosure=disclosure))
    answer = execute_command(ToolCall("call", "ask_user", {"question": CANARY}),
                             [], EventEmitter(bus), None, {}, disclosure=disclosure)
    capture = capsys.readouterr()
    assert answer == "fixture answer" and capture.err == ""
    if restrictive:
        assert capture.out == "Input requested.\n> "
        assert CANARY not in trace.read_text()
        assert "fixture answer" not in trace.read_text()
    else:
        assert capture.out.count(CANARY) >= 2
        assert CANARY in trace.read_text()


def test_actual_native_host_provenance_survives_projection_and_serialization(tmp_path, capsys, monkeypatch):
    from unittest.mock import Mock

    from eskit.ai.response import ToolCall
    from eskit.cli import CommandContext, RenderOptions, cmd_cat2, execute_command
    from eskit.result import Result

    def hide_result(data):
        only_labels = {key: value for key, value in data.items() if key in ("function", "tool")}
        return PassResult(PassAction.MODIFY, only_labels, records=(OMIT,))

    disclosure = policy(hide_result)
    bus = EventBus()
    trace = tmp_path / "trace.jsonl"
    originals = []
    bus.subscribe(AICLIListener(verbose=True, disclosure=disclosure))
    bus.subscribe(AITracer(bus.flow_id, trace, disclosure=disclosure))
    bus.subscribe(originals.append)
    parsed = SimpleNamespace(kind="index", function=cmd_cat2, host=HOST.source_id)
    monkeypatch.setattr("eskit.cli.build_parser", lambda **_: SimpleNamespace(parse_args=lambda _: parsed))
    monkeypatch.setattr("eskit.cli.describe_parser", lambda _: {"commands": {}})
    monkeypatch.setattr("eskit.ai.tool.to_argparse", lambda *args: ["cat", "index"])
    monkeypatch.setattr("eskit.cli.load_command_context", lambda _: CommandContext(
        {}, HOST.source_id, RenderOptions("json", None, None, False, None), "cat_index", None, None, None,
    ))
    monkeypatch.setattr("eskit.cli.check_cache_version", lambda _: True)
    get_metadata = Mock(return_value=Result.ok([{"index": CANARY}]))
    monkeypatch.setattr("eskit.core.metadata.get_metadata", get_metadata)

    reply = execute_command(
        ToolCall("call", "cat", {"host": "untrusted-hint", "kind": "index"}),
        [], EventEmitter(bus), None,
        {"tool_call_projections": {"cat-index": [("index",)]}}, disclosure=disclosure,
        session_config={"hosts": [{"name": HOST.source_id}]},
    )
    get_metadata.assert_called_once_with(HOST.source_id, "index")
    assert CANARY in reply  # Provider admission is separate from event disclosure.
    assert [event.sources for event in originals] == [(), (), (HOST,), (HOST,), (HOST,)]
    capture = capsys.readouterr()
    assert "projection_stats:" not in capture.out
    assert CANARY not in capture.out + capture.err + trace.read_text()
    assert "untrusted-hint" not in trace.read_text()
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    assert all(record["disclosure"]["reason"] == "unresolved_source" for record in records[:2])
    assert all(record["transformation"]["modified"] for record in records[2:])
