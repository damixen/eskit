import json
from inspect import Parameter, signature
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eskit.cli import build_parser
from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter
from eskit.events.registry import EventRegistry
from eskit.exit_code import ExitCode
from eskit.processing import PassAction, PassResult
from eskit.tests.test_cli_mcp import ErrorWire, config_path
from eskit.tests.test_mcp_controlled_invocation import ID, Wire
from eskit.tools.generate_events import generate, load_registry, method_name


CANARY = "submission-canary"


def cli(path, observer, *, server=ID, tool="echo", arguments='{"value":"requested value"}', policies=None):
    args = build_parser().parse_args([
        "mcp", "call", server, tool, "--args", arguments, "--config", str(path), "--json",
    ])
    if observer is not None and not isinstance(observer, EventBus):
        registry = EventRegistry()
        bus = EventBus()
        bus.subscribe(lambda event: observer(registry.get_type(event.type_id), event.data, event.sources))
    else:
        bus = observer
    return args.function(args, policy_registry=policies, bus=bus)


def test_registry_generation_preserves_existing_ids():
    registry = load_registry()
    assert registry["events"]["1001"]["type"] == "ai.run_started"
    assert registry["events"]["1017"]["type"] == "mcp.connection_started"
    assert registry["events"]["1018"]["type"] == "mcp.connection_completed"
    assert registry["events"]["1022"]["type"] == "mcp.cleanup_completed"
    assert "1024" not in registry["events"]
    assert {int(i): definition["type"] for i, definition in registry["events"].items() if int(i) >= 1023} == {
        1023: "tool.call_started",
        1025: "tool.confirmation_completed",
        1026: "tool.invocation_started",
        1027: "tool.invocation_completed",
        1028: "tool.call_completed",
        1029: "tool.confirmation_started",
        1030: "mcp.connection_retry",
        1031: "tool.processing_started",
        1032: "tool.processing_completed",
        1033: "mcp.progress_received",
        1034: "mcp.progress_dropped",
        1035: "mcp.log_received",
        1036: "mcp.log_dropped",
        1037: "mcp.protocol.request",
        1038: "mcp.protocol.response",
        1039: "mcp.protocol.notification",
        1040: "mcp.protocol.capture_omitted",
        1041: "mcp.network.request",
        1042: "mcp.network.response",
        1043: "mcp.network.error",
    }
    generated = Path(__file__).resolve().parents[1] / "events" / "generated.py"
    assert generated.read_text() == generate(registry)


def test_non_call_command_does_not_publish_tool_events(tmp_path, capsys):
    bus = EventBus()
    received = []
    bus.subscribe(received.append)
    config = config_path(tmp_path)
    args = build_parser().parse_args(["mcp", "list", "--config", str(config), "--json"])
    assert args.function(args, bus=bus) == ExitCode.SUCCESS
    assert json.loads(capsys.readouterr().out)["data"] == [{"server": ID, "enabled": True}]
    assert received == []


@pytest.mark.parametrize("event_id", [*range(1017, 1024), *range(1025, 1044)])
def test_generated_signatures_and_payloads_match_explicit_registry_fields(event_id):
    definition = load_registry()["events"][str(event_id)]
    fields = definition["parameters"]
    assert "details" not in fields
    method = getattr(EventEmitter, method_name(definition["type"]))
    parameters = signature(method).parameters
    assert list(parameters) == ["self", *fields, "sources"]
    bus = EventBus()
    received = []
    bus.subscribe(received.append)
    values = {
        "str": "fixture", "Any": {"fixture": True}, "dict": {"fixture": True}, "int": 1, "float": 1.0, "bool": False, "list[str]": ["fixture"],
        'Literal["mcp"]': "mcp", 'Literal["sync"]': "sync",
        'Literal["post_invocation", "pre_disclosure"]': "post_invocation",
        "list[dict[str, str]]": [{"operation": "redact", "reason": "privacy"}],
    }
    required = {}
    expected = {}
    for name, field_type in fields.items():
        assert parameters[name].kind is Parameter.KEYWORD_ONLY
        if field_type.endswith(" | None"):
            assert parameters[name].default is None
            expected[name] = None
        else:
            assert parameters[name].default is Parameter.empty
            required[name] = expected[name] = values[field_type]
    source = SourceRef(SourceKind.MCP_SERVER, "source")
    method(EventEmitter(bus), **required, sources=(source,))
    assert received[0].type_id == event_id
    assert received[0].data == expected and received[0].sources == (source,)


@pytest.mark.parametrize(("mode", "reason"), [
    ("arguments", "invalid_arguments_json"),
    ("config", "invalid_config"),
    ("server", "unknown_server"),
    ("disabled", "disabled_server"),
    ("tool", "tool_not_registered"),
    ("discovery", "missing_credential"),
])
def test_early_rejection_correlation_provenance_and_no_invocation(tmp_path, monkeypatch, capsys, mode, reason):
    path = config_path(tmp_path, enabled=mode != "disabled")
    if mode == "config":
        path.write_text(CANARY)
    kw = {
        "arguments": {"arguments": CANARY},
        "server": {"server": CANARY},
        "tool": {"tool": CANARY},
    }.get(mode, {})
    if mode == "discovery":
        from eskit.ai.context import ActivationStatus

        activation = SimpleNamespace(
            status=ActivationStatus.FAILED, reason=reason, message="Fixture discovery failure.",
        )
        monkeypatch.setattr("eskit.cli_mcp._registered", Mock(return_value=(None, activation)))
    wire = Wire()
    rows = []
    with wire.manager(monkeypatch):
        assert cli(path, lambda *event: rows.append(event), **kw) == ExitCode.FAILURE
    assert json.loads(capsys.readouterr().out)["reason"] == reason
    assert wire.calls == []
    assert not any(name.startswith("tool.") for name, _, _ in rows)
    if mode == "tool":
        discovery = [row for row in rows if row[0].startswith("mcp.tool_discovery_")]
        assert len(discovery) == 2
        assert all(sources == (SourceRef(SourceKind.MCP_SERVER, ID),) for _, _, sources in discovery)
    if rows:
        assert len({details["call_id"] for _, details, _ in rows}) == 1
    assert CANARY not in repr(rows)


def test_success_publishes_generated_events_in_owner_thread_and_keeps_command_output(tmp_path, monkeypatch, capsys):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    registry = EventRegistry()
    rows = []
    owner = get_ident()

    def receive(event):
        assert get_ident() == owner
        rows.append(event)

    bus = EventBus()
    bus.subscribe(receive)
    wire = Wire()
    with wire.manager(monkeypatch):
        assert cli(path, bus) == ExitCode.SUCCESS
        observed_output = capsys.readouterr()
        assert cli(path, None) == ExitCode.SUCCESS
        assert capsys.readouterr() == observed_output
        assert len(wire.calls) == 2 and wire.calls[0] == wire.calls[1]

    assert [event.sequence_id for event in rows] == list(range(1, len(rows) + 1))
    names = [registry.get_type(event.type_id) for event in rows]
    assert names == [
        "mcp.tool_discovery_started", "mcp.connection_started",
        "mcp.connection_completed", "mcp.tool_discovery_completed",
        "tool.invocation_started", "tool.invocation_completed",
        "tool.processing_started", "tool.processing_completed",
        "tool.processing_started", "tool.processing_completed", "mcp.cleanup_completed",
    ]
    details = [event.data for event in rows]
    assert len({info["call_id"] for info in details}) == 1
    assert all(data["implementation"] == "mcp" for name, data in zip(names, details) if name.startswith("tool."))
    completed = details[names.index("tool.invocation_completed")]
    assert details[names.index("tool.invocation_started")]["arguments"] == {"value": "requested value"}
    assert completed["arguments"] == {"value": "requested value"}
    assert details[names.index("tool.invocation_started")]["execution_mode"] == completed["execution_mode"] == "sync"
    assert completed["invocation_attempts"] == completed["permitted_requests"] == 1
    assert completed["status"] == "success"
    started = details[names.index("tool.invocation_started")]
    assert started["policy"] == completed["policy"] == "strict"
    assert started["data_policy"] == completed["data_policy"] == "passthrough"
    assert completed["confirmation_required"] is False and completed["confirmation_reason"] == "pre_confirmed"
    assert completed["failure_stage"] is None
    assert completed["duration_ms"] >= completed["client_duration_ms"] >= 0
    stages = [event for event, name in zip(rows, names) if name == "tool.processing_completed"]
    assert [(event.data["stage"], event.data["destination"]) for event in stages] == [
        ("post_invocation", None), ("pre_disclosure", "cli_result"),
    ]
    assert [stage.data["data_policy"] for stage in stages] == [None, "passthrough"]
    for stage in stages:
        assert stage.sources == (SourceRef(SourceKind.MCP_SERVER, ID),)
        assert stage.data["status"] == "accepted" and stage.data["reason"] is None
        assert stage.data["modified"] is False and stage.data["transformation_records"] == []
        assert stage.data["input_content_count"] == stage.data["output_content_count"] == 1
        assert stage.data["input_has_structured_content"] is stage.data["output_has_structured_content"]
    assert all(info["duration_ms"] >= 0 for info in details if "duration_ms" in info)
    assert rows[-1].sources == (SourceRef(SourceKind.MCP_SERVER, ID),)
    assert rows[0].sources == (SourceRef(SourceKind.MCP_SERVER, ID),)
    assert CANARY not in json.dumps(details)


@pytest.mark.parametrize(("answer", "exit_code", "disposition"), [
    ("yes", ExitCode.SUCCESS, "approved"), ("no", ExitCode.CANCELED, "denied"),
])
def test_confirmation_emits_disposition_once(tmp_path, monkeypatch, capsys, answer, exit_code, disposition):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    read = Mock(return_value=answer)
    monkeypatch.setattr("builtins.input", read)
    wire = Wire()
    rows = []
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path), lambda *event: rows.append(event)) == exit_code
    read.assert_called_once()
    assert "Proceed with execution?" in capsys.readouterr().err
    stages = [(name, data) for name, data, _ in rows if name.startswith(("tool.invocation_", "tool.confirmation_"))]
    assert [name for name, _ in stages] == [
        "tool.invocation_started", "tool.confirmation_started", "tool.confirmation_completed", "tool.invocation_completed",
    ]
    started, decision, invocation = (fields for _, fields in stages[1:])
    assert stages[0][1]["execution_mode"] == invocation["execution_mode"] == "sync"
    assert all(fields["implementation"] == "mcp" for _, fields in stages)
    assert started["reason"] == decision["reason"] == "strict_default"
    assert decision["outcome"] == disposition
    assert invocation["confirmation_required"] is True and invocation["confirmation_reason"] == "strict_default"
    assert len(wire.calls) == (disposition == "approved")
    if disposition == "denied":
        assert invocation["status"] == "canceled"
        assert invocation["reason"] == "confirmation_not_granted" and invocation["failure_stage"] == "confirmation"
        assert invocation["invocation_attempts"] == invocation["permitted_requests"] == 0
        assert invocation["client_duration_ms"] is None and invocation["arguments"] is None
        assert not any(name.startswith("tool.processing_") for name, _, _ in rows)
    assert CANARY not in repr(rows)


@pytest.mark.parametrize(("case", "execution", "processing", "reason"), [
    ("remote_error", "remote_error", "accepted", None),
    ("schema", "success", "blocked", "output_schema_mismatch"),
    ("timeout", "invocation_failed", None, None),
    ("protocol", "invocation_failed", None, None),
    ("disclosure", "success", "blocked", "disclosure_blocked"),
])
def test_invocation_and_final_status_are_distinct(tmp_path, monkeypatch, capsys, case, execution, processing, reason):
    wire = ErrorWire(400, CANARY) if case == "protocol" else Wire(case=case)
    policies = None
    settings = {"pre_confirmed": ["echo"]}
    if case == "disclosure":
        profile = PolicyProfile(
            "fixture_policy", (SimpleNamespace(process=lambda data: PassResult(
                PassAction.BLOCK, reason=CANARY, message=CANARY,
            )),), frozenset({DisclosureDestination.CLI_RESULT}),
        )
        policies = PolicyRegistry((profile,))
        settings["data_policy"] = profile.name
    rows = []
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, **settings), lambda *event: rows.append(event), policies=policies) == ExitCode.FAILURE
    outcome = [data for name, data, _ in rows if name == "tool.invocation_completed"][0]
    final = json.loads(capsys.readouterr().out)
    assert outcome["status"] == final["execution"]["status"] == execution
    if processing is None:
        assert final["processing"] is None
    else:
        assert final["processing"]["status"] == processing and final["processing"]["reason"] == reason
    assert outcome["invocation_attempts"] == outcome["permitted_requests"] == len(wire.calls) == 1
    assert outcome.get("protocol_error_code") == (-32021 if case == "protocol" else None)
    stages = [(data["stage"], data["status"], data["reason"]) for name, data, _ in rows
              if name == "tool.processing_completed"]
    assert stages == {
        "remote_error": [("post_invocation", "accepted", None), ("pre_disclosure", "accepted", None)],
        "schema": [("post_invocation", "blocked", "output_schema_mismatch")],
        "timeout": [],
        "protocol": [],
        "disclosure": [("post_invocation", "accepted", None), ("pre_disclosure", "blocked", "disclosure_blocked")],
    }[case]
    assert CANARY not in repr(rows)


def test_processing_metrics_records_and_trace_policy(monkeypatch):
    from dataclasses import replace

    from mcp.types import CallToolResult, TextContent

    from eskit.ai.mcp_invocation import execute_and_process_mcp_tool
    from eskit.clients.mcp_invocation import InvocationOutcome
    from eskit.events.disclosure import EventDisclosure
    from eskit.processing import TransformationOperation, TransformationReason, TransformationRecord
    from eskit.tests.test_mcp_execution import TOOL, registered

    context, servers, manager = registered()
    raw = CallToolResult(
        content=[TextContent(type="text", text=json.dumps({"private": CANARY}))],
        structured_content={"private": CANARY},
    )
    manager.get.return_value.invoke_authorized.return_value = InvocationOutcome(permitted_requests=1, raw_result=raw)
    source = SourceRef(SourceKind.MCP_SERVER, "a__b")
    record = TransformationRecord(TransformationOperation.OMIT, TransformationReason.PRIVACY)

    def omit(data):
        if type(data) is dict:
            return PassResult(PassAction.PASS)
        return PassResult(PassAction.MODIFY, replace(data, structured_content=None), records=(record,))

    def redact_metric(data):
        return PassResult(PassAction.MODIFY, {**data, "output_content_count": None})

    policies = PolicyRegistry((
        PolicyProfile("result_fixture", (SimpleNamespace(process=omit),),
                      frozenset({DisclosureDestination.CLI_RESULT, DisclosureDestination.CLI_TRANSCRIPT})),
        PolicyProfile("trace_fixture", (SimpleNamespace(process=redact_metric),), frozenset({DisclosureDestination.TRACE})),
    ))
    disclosure = EventDisclosure(registry=policies, selections={source: "trace_fixture"})
    registry = EventRegistry()
    bus = EventBus()
    processing, views, invocation = [], [], []

    def receive(event):
        name = registry.get_type(event.type_id)
        if name.startswith("tool.invocation_"):
            invocation.append(event.data)
        if name == "tool.processing_completed":
            processing.append(event)
            views.append(disclosure.disclose(event, name, DisclosureDestination.TRACE))

    bus.subscribe(receive)
    starts = iter([1, 4])
    monkeypatch.setattr("eskit.ai.mcp_invocation.monotonic", lambda: next(starts))

    def duration(start):
        return {1: 2000, 4: 1000}[start]

    monkeypatch.setattr("eskit.ai.mcp_invocation.elapsed_ms", duration)
    result = execute_and_process_mcp_tool(
        context, servers, manager, TOOL, {"data": {"count": 2}}, confirm=lambda _: True,
        disclosure_registry=policies, disclosure_selections={source: "result_fixture"}, events=EventEmitter(bus),
    )
    source_event, disclosed_event = processing
    started, completed = invocation
    assert started["policy"] is started["data_policy"] is None
    assert completed["policy"] == "strict" and completed["data_policy"] == "result_fixture"
    assert completed["confirmation_required"] is True and completed["confirmation_reason"] == "strict_default"
    assert len(views) == 2 and all(view.modified and view.data["output_content_count"] is None for view in views)
    assert source_event.sources == disclosed_event.sources == (source,)
    first, second = source_event.data, disclosed_event.data
    assert first["duration_ms"] == 2000 and second["duration_ms"] == 1000
    assert first["modified"] and first["transformation_records"] == []
    assert first["input_content_count"] == 1 and first["output_content_count"] == 0
    assert first["input_has_structured_content"] and first["output_has_structured_content"]
    assert first["data_policy"] is None and second["data_policy"] == "result_fixture"
    assert second["modified"] and second["transformation_records"] == [{"operation": "omit", "reason": "privacy"}]
    assert second["input_content_count"] == second["output_content_count"] == 0
    assert second["input_has_structured_content"] and second["output_has_structured_content"] is False
    assert second["schema_preserved"] is result.transformation.schema_preserved is None
    assert result.processing.data.structured_content is None and result.execution.raw_result is None
    assert CANARY not in repr([first, second])
    assert raw.structured_content == {"private": CANARY}


@pytest.mark.parametrize(("stage", "interrupt"), [
    ("post_invocation", False), ("pre_disclosure", False), ("post_invocation", True), ("pre_disclosure", True),
])
def test_processing_failure_or_interrupt(stage, interrupt, monkeypatch):
    from eskit.ai.mcp_execution import MCPExecutionResult, MCPExecutionStatus
    from eskit.ai.mcp_invocation import execute_and_process_mcp_tool
    from eskit.tests.test_mcp_execution import TOOL, registered

    context, servers, manager = registered()
    client = manager.get.return_value
    if stage == "post_invocation" and interrupt:
        monkeypatch.setattr("eskit.ai.mcp_invocation.process_mcp_execution_result", Mock(side_effect=KeyboardInterrupt))
    elif stage == "post_invocation":
        monkeypatch.setattr("eskit.ai.mcp_invocation.execute_mcp_tool", Mock(return_value=MCPExecutionResult(
            MCPExecutionStatus.SUCCESS, server_id="a__b", remote_tool_name="echo",
        )))

    def fail(data):
        if type(data) is dict:
            return PassResult(PassAction.PASS)
        if interrupt:
            raise KeyboardInterrupt
        raise RuntimeError(CANARY)

    profile = PolicyProfile(
        "fixture", (SimpleNamespace(process=fail),),
        frozenset({DisclosureDestination.CLI_RESULT, DisclosureDestination.CLI_TRANSCRIPT}),
    )
    bus = EventBus()
    rows = []
    bus.subscribe(rows.append)

    def run():
        return execute_and_process_mcp_tool(
            context, servers, manager, TOOL, {"data": {"count": 2}}, confirm=lambda _: True,
            disclosure_registry=PolicyRegistry((profile,)),
            disclosure_selections={SourceRef(SourceKind.MCP_SERVER, "a__b"): profile.name},
            events=EventEmitter(bus),
        )

    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            run()
    else:
        result = run()
        assert result.processing.reason == ("missing_sdk_result" if stage == "post_invocation" else "disclosure_failed")

    registry = EventRegistry()
    stages = [(registry.get_type(row.type_id), row.data) for row in rows if "stage" in row.data]
    expected = [("tool.processing_started", "post_invocation")]
    if stage == "pre_disclosure":
        expected += [("tool.processing_completed", "post_invocation"), ("tool.processing_started", "pre_disclosure")]
    if not interrupt:
        expected += [("tool.processing_completed", stage)]
        outcome = stages[-1][1]
        assert outcome["status"] == "failed" and outcome["reason"] == result.processing.reason
        assert outcome["output_content_count"] is outcome["output_has_structured_content"] is None
        if stage == "post_invocation":
            assert outcome["input_content_count"] is outcome["input_has_structured_content"] is None
    assert [(name, data["stage"]) for name, data in stages] == expected
    assert CANARY not in repr(stages)
    assert client.invoke_authorized.call_count == (stage == "pre_disclosure" or interrupt)


def test_guard_rejection_and_observer_failure_do_not_change_request_or_outcome(tmp_path, monkeypatch, capsys):
    async def mutate(request):
        if request.headers.get("Mcp-Method") == "tools/call":
            request.url = request.url.copy_with(host="different.invalid")

    wire = Wire()
    rows = []

    def fail(*event):
        rows.append(event)
        raise RuntimeError(CANARY)

    path = config_path(tmp_path, pre_confirmed=["echo"])
    with wire.manager(monkeypatch, mutate=mutate):
        assert cli(path, fail) == ExitCode.FAILURE
        observed = capsys.readouterr()
        assert cli(path, None) == ExitCode.FAILURE
        assert capsys.readouterr() == observed
    result = next(info for name, info, _ in rows if name == "tool.invocation_completed")
    assert result["guard_rejected"] is True and result["permitted_requests"] == 0
    assert result["arguments"] == {"value": "requested value"}
    assert wire.calls == []


def test_process_interrupt_propagates_without_a_fabricated_completion(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", Mock(side_effect=KeyboardInterrupt))
    wire = Wire()
    rows = []
    with wire.manager(monkeypatch), pytest.raises(KeyboardInterrupt):
        cli(config_path(tmp_path), lambda *event: rows.append(event))
    assert wire.calls == []
    assert [name for name, _, _ in rows if name.startswith("tool.")] == [
        "tool.invocation_started", "tool.confirmation_started",
    ]


@pytest.mark.parametrize("during_invalidation", [False, True])
def test_invocation_interrupt_leaves_started_without_completion(tmp_path, monkeypatch, during_invalidation):
    from eskit.clients.mcp_client import MCPClient
    from eskit.clients.mcp_client_manager import MCPClientManager

    async def reject_request(request):
        if request.headers.get("Mcp-Method") == "tools/call":
            request.url = request.url.copy_with(host="different.invalid")

    interrupt = Mock(side_effect=KeyboardInterrupt)
    if during_invalidation:
        monkeypatch.setattr(MCPClientManager, "invalidate", interrupt)
    else:
        monkeypatch.setattr(MCPClient, "invoke_authorized", interrupt)

    wire = Wire()
    rows = []
    path = config_path(tmp_path, pre_confirmed=["echo"])
    with wire.manager(monkeypatch, mutate=reject_request), pytest.raises(KeyboardInterrupt):
        cli(path, lambda *event: rows.append(event))

    interrupt.assert_called_once()
    assert wire.calls == []
    assert [name for name, _, _ in rows if name.startswith("tool.invocation_")] == ["tool.invocation_started"]
    assert not any(name.startswith("tool.processing_") for name, _, _ in rows)


def test_invocation_timing_and_result_include_guard_invalidation(monkeypatch):
    from eskit.ai.mcp_execution import execute_mcp_tool
    from eskit.clients.mcp_invocation import InvocationOutcome
    from eskit.tests.test_mcp_execution import TOOL, registered

    context, servers, manager = registered()
    clock = 0

    def now():
        return clock

    def after(seconds, value):
        def advance(*args):
            nonlocal clock
            clock += seconds
            return value

        return advance

    monkeypatch.setattr("eskit.ai.mcp_execution.monotonic", now)
    monkeypatch.setattr("eskit.tool_lifecycle.monotonic", now)
    client = manager.get.return_value
    manager.get.side_effect = after(3, client)
    client.invoke_authorized.side_effect = after(7, InvocationOutcome(
        "request_budget_exceeded", permitted_requests=1, guard_rejected=True,
    ))
    manager.invalidate.side_effect = after(11, "client_cleanup_failed")
    registry = EventRegistry()
    bus = EventBus()
    events = []
    bus.subscribe(events.append)

    result = execute_mcp_tool(
        context, servers, manager, TOOL, {"data": {"count": 2}},
        confirm=after(5, True), events=EventEmitter(bus),
    )

    assert [registry.get_type(event.type_id) for event in events] == [
        "tool.invocation_started", "tool.confirmation_started", "tool.confirmation_completed", "tool.invocation_completed",
    ]
    assert events[0].sources == () and events[0].data["tool_name"] is None
    assert events[-1].sources == (SourceRef(SourceKind.MCP_SERVER, result.server_id),)
    assert len({event.data["call_id"] for event in events}) == 1
    assert events[2].data["duration_ms"] == 5_000
    completed = events[-1].data
    assert completed["duration_ms"] == 26_000
    assert completed["client_duration_ms"] == result.client_duration_ms == 7_000
    assert completed["status"] == result.status.value == "invocation_failed"
    assert completed["reason"] == result.reason == "request_budget_exceeded"
    assert completed["invocation_attempts"] == result.invocation_attempts == 1
    assert completed["permitted_requests"] == result.permitted_requests == 1
    assert completed["guard_rejected"] is result.guard_rejected is True
    assert completed["cleanup_reason"] == result.cleanup_reason == "client_cleanup_failed"


def test_argument_snapshots_are_detached_and_subject_to_trace_policy():
    from eskit.ai.mcp_execution import execute_mcp_tool
    from eskit.events.disclosure import EventDisclosure
    from eskit.tests.test_mcp_execution import TOOL, registered
    from eskit.tool_lifecycle import ToolLifecycle

    context, servers, manager = registered()
    client = manager.get.return_value
    source = SourceRef(SourceKind.MCP_SERVER, "a__b")
    arguments = {"data": {"count": 2}}
    registry = EventRegistry()
    bus = EventBus()
    seen = {}

    def collect(event):
        seen[registry.get_type(event.type_id)] = event

    def confirm(request):
        arguments["data"]["count"] = 99
        return True

    bus.subscribe(collect)
    result = execute_mcp_tool(
        context, servers, manager, TOOL, arguments, confirm=confirm,
        lifecycle=ToolLifecycle(implementation="mcp", source=source, tool_name="echo"), events=EventEmitter(bus),
    )
    client.prepare_invocation.call_args.args[-1]["data"]["count"] = 100
    result.effective_arguments["data"]["count"] = 101

    def omit_arguments(data):
        assert data["arguments"] == {"data": {"count": 2}}
        return PassResult(PassAction.MODIFY, {key: value for key, value in data.items() if key != "arguments"})

    profile = PolicyProfile("omit_arguments", (SimpleNamespace(process=omit_arguments),),
                            frozenset({DisclosureDestination.TRACE}))
    disclosure = EventDisclosure(registry=PolicyRegistry((profile,)), selections={source: profile.name})
    for name in ("tool.invocation_started", "tool.invocation_completed"):
        event = seen[name]
        assert event.sources == (source,)
        assert event.data["arguments"] == {"data": {"count": 2}}
        view = disclosure.disclose(event, name, DisclosureDestination.TRACE)
        assert view.modified and "arguments" not in view.data
        assert view.data["tool_name"] == "echo"
        assert event.data["arguments"] == {"data": {"count": 2}}


@pytest.mark.parametrize("kind", ["non_object", "non_finite", "cycle", "object"])
def test_unrepresentable_requested_arguments_dont_change_rejection(kind):
    from eskit.ai.mcp_execution import execute_mcp_tool
    from eskit.tests.test_mcp_execution import TOOL, registered

    arguments = {
        "non_object": [],
        "non_finite": {"value": float("nan")},
        "object": {"value": object()},
        "cycle": {},
    }[kind]
    if kind == "cycle":
        arguments["value"] = arguments
    context, servers, manager = registered()
    bus = EventBus()
    events = []
    bus.subscribe(events.append)
    result = execute_mcp_tool(
        context, servers, manager, TOOL, arguments, confirm=Mock(), events=EventEmitter(bus),
    )
    assert result.reason == ("argument_object_required" if kind == "non_object" else "invalid_json_arguments")
    assert [event.data["arguments"] for event in events] == [None, None]
    assert result.invocation_attempts == result.permitted_requests == 0
    manager.get.assert_not_called()


@pytest.mark.parametrize(("phase", "schema", "expected_path"), [
    ("input", {"type": "object", "properties": {"value": {"type": "integer"}}}, ["value"]),
    ("input", {"type": "object", "additionalProperties": {"type": "integer"}}, ["*"]),
    ("authorization", None, None),
])
def test_invocation_rejection_retains_constraint_and_classified_authorization_only(
    tmp_path, monkeypatch, capsys, phase, schema, expected_path,
):
    from eskit.clients.mcp_invocation import AuthorizationError

    class SchemaWire(Wire):
        def definition(self):
            definition = super().definition()
            if schema is not None:
                definition["inputSchema"] = schema
            return definition

    if phase == "authorization":
        monkeypatch.setattr("eskit.clients.mcp_client.MCPClient.prepare_invocation", Mock(
            side_effect=AuthorizationError(CANARY),
        ))
    rows = []
    wire = SchemaWire()
    with wire.manager(monkeypatch):
        arguments = '{"' + CANARY + '":"value"}' if expected_path == ["*"] else '{"value":"value"}'
        assert cli(config_path(tmp_path), lambda *row: rows.append(row), arguments=arguments) == ExitCode.FAILURE
    assert [name for name, _, _ in rows if name.startswith("tool.")] == [
        "tool.invocation_started", "tool.invocation_completed",
    ]
    rejected = next(data for name, data, _ in rows if name == "tool.invocation_completed")
    execution = json.loads(capsys.readouterr().out)["execution"]
    assert rejected["failure_stage"] == phase and rejected["status"] == execution["status"]
    assert rejected["reason"] == execution["reason"]
    assert rejected["invocation_attempts"] == rejected["permitted_requests"] == 0
    assert rejected["client_duration_ms"] is None
    if expected_path is not None:
        assert rejected["constraint"] == "type" and rejected["field_path"] == expected_path
    else:
        assert rejected["reason"] == "authorization_rejected"
    requested = next(data for name, data, _ in rows if name == "tool.invocation_started")
    assert requested["arguments"] == json.loads(arguments)
    assert requested["execution_mode"] == rejected["execution_mode"] == "sync"
    assert rejected["arguments"] is None
    assert all(CANARY not in repr(row) for row in rows if row[0] != "tool.invocation_started")
    assert wire.calls == []
    assert not any(name == "tool.confirmation_completed" for name, _, _ in rows)


def test_cleanup_failure_follows_successful_tool_execution(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("eskit.clients.mcp_client._CLEANUP_SECONDS", 0.05)
    wire = Wire(modern=False, case="cleanup_timeout")
    rows = []
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), lambda *row: rows.append(row)) == ExitCode.FAILURE
    assert json.loads(capsys.readouterr().out)["cleanup_reason"] == "client_cleanup_failed"
    assert rows[-1][0] == "mcp.cleanup_completed" and rows[-1][1]["outcome"] == "failed"
    execution = next(data for name, data, _ in rows if name == "tool.invocation_completed")
    assert execution["status"] == "success"
    assert len(wire.calls) == 1


def test_observer_interrupt_is_not_swallowed(tmp_path, monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    wire = Wire()
    with wire.manager(monkeypatch), pytest.raises(KeyboardInterrupt):
        cli(config_path(tmp_path), interrupt)
    assert not wire.calls


def test_unobserved_cli_calls_track_one_lifecycle_across_layers(tmp_path, monkeypatch, capsys):
    from eskit.tool_lifecycle import ToolLifecycle

    seen = []
    lifecycles = []
    init = ToolLifecycle.__init__
    emit = EventEmitter._emit

    def initialize(self, *args, **kwargs):
        init(self, *args, **kwargs)
        lifecycles.append(self)

    def record(self, type_id, data, sources):
        seen.append(data)
        return emit(self, type_id, data, sources)

    monkeypatch.setattr(ToolLifecycle, "__init__", initialize)
    monkeypatch.setattr(EventEmitter, "_emit", record)
    path = config_path(tmp_path, pre_confirmed=["echo"])
    wire = Wire()
    with wire.manager(monkeypatch):
        assert cli(path, None) == ExitCode.SUCCESS
        assert cli(path, None) == ExitCode.SUCCESS
    assert len({lifecycle.call_id for lifecycle in lifecycles}) == len(lifecycles) == 2
    assert {data["call_id"] for data in seen} == {lifecycle.call_id for lifecycle in lifecycles}
    for lifecycle in lifecycles:
        call = [data for data in seen if data["call_id"] == lifecycle.call_id]
        invocation = next(fields for fields in call if "permitted_requests" in fields)
        assert invocation["server_id"] == ID and invocation["tool_name"] == "echo"
        assert invocation["implementation"] == lifecycle.implementation == "mcp"
        assert invocation["duration_ms"] >= 0
    assert len(wire.calls) == 2
    output = capsys.readouterr()
    assert output.err == ""
    assert all(json.loads(line)["status"] == "success" for line in output.out.splitlines())
    assert len(output.out.splitlines()) == 2
