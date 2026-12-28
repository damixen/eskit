from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from eskit.ai.context import ActivationStatus, ContextToolBuilder, NativeContextLoader
from eskit.ai.mcp_confirmation import confirm_mcp_invocation
from eskit.ai.mcp_context import MCPContextLoader
from eskit.ai.mcp_execution import (
    MCPConfirmationRequest,
    MCPExecutionStatus as Status,
    execute_mcp_tool,
)
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_invocation import InvocationOutcome


TOOL = "mcp__a__b__echo"
SCHEMA = {
    "type": "object",
    "properties": {
        "data": {
            "type": "object", "properties": {"count": {"type": "integer", "minimum": 2}},
            "required": ["count"], "additionalProperties": False,
        },
        "optional": {"type": "string", "default": "do not insert"},
    },
    "required": ["data"],
    "additionalProperties": False,
}


def registered(*, hints=None, schema=SCHEMA, **settings):
    servers = {"a__b": {
        "context": "telemetry", "description": "Fixture.", "url": "https://example.invalid",
        "headers": {"Authorization": "fixture-secret"}, **settings,
    }}
    manager = Mock()
    original = Tool(name="echo", input_schema=schema, annotations=hints)
    manager.connect.return_value.list_tools.return_value = ListToolsResult(tools=[original])
    loader = MCPContextLoader(servers, manager)
    builder = ContextToolBuilder(
        NativeContextLoader({"commands": {}}), [loader],
        restricted_contexts=loader.available_contexts,
    )
    assert builder.add_context("telemetry").status is ActivationStatus.LOADED
    manager.reset_mock()
    client = manager.get.return_value
    client.prepare_invocation.side_effect = lambda token, definition, args: (
        definition.name, json.loads(json.dumps(args))
    )
    client.invoke_authorized.return_value = InvocationOutcome(
        permitted_requests=1, raw_result=CallToolResult(
            content=[TextContent(type="text", text="raw-private-response")],
        ),
    )
    return builder.get_context(), servers, manager


def execute(fixture, args=None, *, name=TOOL, confirm=None):
    snapshot, servers, manager = fixture
    return execute_mcp_tool(
        snapshot, servers, manager, name, {"data": {"count": 2}} if args is None else args,
        confirm=confirm if confirm is not None else Mock(return_value=True),
    )


def test_exact_binding_approval_snapshot_and_raw_result_isolation():
    fixture = registered()
    snapshot, _, manager = fixture
    args = {"data": {"count": 2}}
    definition = snapshot.mcp_definition(TOOL)
    definition.input_schema.clear()

    def approve(request):
        assert '"a__b"' in request.display
        assert '"echo"' in request.display
        assert "Policy: strict" in request.display
        assert "Reason: strict_default" in request.display
        assert "fixture-secret" not in request.display
        assert json.loads(request.display.split("Arguments:\n")[1]) == {"data": {"count": 2}}
        args["data"]["count"] = 99
        return True

    result = execute(fixture, args, confirm=approve)
    assert result.status is Status.SUCCESS
    assert result.invocation_attempts == 1
    assert result.raw_result is manager.get.return_value.invoke_authorized.return_value.raw_result
    assert "raw-private-response" not in repr(result)
    manager.get.assert_called_once_with("a__b")
    manager.get.return_value.invoke_authorized.assert_called_once_with(("echo", {"data": {"count": 2}}))
    manager.connect.assert_not_called()


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("unknown", "unregistered_tool"), ("unregistered", "unregistered_tool"),
        ("metadata", "invalid_binding"), ("mismatch", "invalid_binding"),
        ("disabled", "ineligible_server"), ("missing_server", "ineligible_server"),
    ],
)
def test_rejections_do_not_prompt_or_invoke(case, reason):
    snapshot, servers, manager = registered()
    name = TOOL
    if case in {"unknown", "unregistered"}:
        name = "missing" if case == "unknown" else "mcp__a__b__excluded"
    elif case == "metadata":
        snapshot = replace(snapshot, _mcp_definitions={})
    elif case == "mismatch":
        wrong = snapshot.mcp_definition(TOOL).model_copy(update={"name": "other"})
        snapshot = replace(snapshot, _mcp_definitions={TOOL: wrong})
    elif case == "disabled":
        servers["a__b"]["enabled"] = False
    else:
        servers.clear()
    confirm = Mock()
    result = execute((snapshot, servers, manager), name=name, confirm=confirm)
    assert (result.status, result.reason, result.invocation_attempts) == (Status.REJECTED, reason, 0)
    assert not manager.mock_calls
    confirm.assert_not_called()


@pytest.mark.parametrize(
    ("args", "reason", "detail"),
    [
        ([], "argument_object_required", "JSON object"),
        ({}, "schema_validation_failed", "required"),
        ({"data": {"count": "private-value"}}, "schema_validation_failed", "type"),
        ({"data": {"count": 1}}, "schema_validation_failed", "minimum"),
        ({"data": {"count": 2}, "extra": "private-value"}, "schema_validation_failed", "additionalProperties"),
        ({"data": {"count": float("nan")}}, "invalid_json_arguments", "finite"),
        ({"data": {1: 2}}, "invalid_json_arguments", "JSON values"),
    ],
)
def test_invalid_arguments_never_prompt_or_invoke(args, reason, detail):
    fixture = registered()
    confirm = Mock()
    result = execute(fixture, args, confirm=confirm)
    assert (result.status, result.reason) == (Status.INVALID_ARGUMENTS, reason)
    assert detail in result.message
    assert "private-value" not in result.message
    assert result.invocation_attempts == 0
    assert not fixture[2].mock_calls
    confirm.assert_not_called()


def test_local_schema_refs_and_default_additional_properties():
    schema = {
        "type": "object", "properties": {"number": {"$ref": "#/$defs/positive"}},
        "$defs": {"positive": {"type": "integer", "minimum": 1}},
    }
    fixture = registered(schema=schema, pre_confirmed=["echo"])
    args = {"number": 1, "extra": ["unchanged"]}
    assert execute(fixture, args).status is Status.SUCCESS
    fixture[2].get.return_value.invoke_authorized.assert_called_once_with(("echo", args))


def test_external_reference_fails_without_fetching():
    schema = {"type": "object", "$ref": "https://example.invalid/schema"}
    fixture = registered(schema=schema)
    confirm = Mock()
    result = execute(fixture, confirm=confirm)
    assert result.reason == "unresolved_schema_reference"
    assert "example.invalid" not in result.message
    assert not fixture[2].mock_calls
    confirm.assert_not_called()


@pytest.mark.parametrize(
    ("settings", "hints", "reason", "exact"),
    [
        ({}, None, "strict_default", None),
        ({"pre_confirmed": ["echo"]}, None, None, None),
        ({"policy": "trusted"}, {"readOnlyHint": True}, None, None),
        ({"policy": "trusted"}, {}, "unknown_operation", None),
        ({"policy": "trusted", "require_confirmation": ["echo"]}, {"readOnlyHint": True},
         "explicit_confirmation", None),
        ({"pre_confirmed": ["echo"]}, {"destructiveHint": True}, "destructive_hint", "echo"),
        ({"policy": "trusted"}, {"destructiveHint": True, "readOnlyHint": True},
         "destructive_hint", "echo"),
    ],
)
def test_policy_enforcement_and_fresh_approval(settings, hints, reason, exact):
    fixture = registered(hints=hints, **settings)
    confirm = Mock(side_effect=[False, True])
    first = execute(fixture, confirm=confirm)
    second = execute(fixture, confirm=confirm)
    assert second.status is Status.SUCCESS
    if reason is None:
        confirm.assert_not_called()
        assert first.status is Status.SUCCESS
    else:
        assert first.status is Status.CANCELED
        assert first.invocation_attempts == 0
        assert confirm.call_count == 2
        for call in confirm.call_args_list:
            request, = call.args
            assert f"Reason: {reason}" in request.display
            assert request.exact_response == exact


def test_invalid_policy_cannot_be_approved():
    fixture = registered(policy="invalid", pre_confirmed=["echo"])
    confirm = Mock(return_value=True)
    result = execute(fixture, confirm=confirm)
    assert (result.status, result.reason) == (Status.REJECTED, "invalid_policy")
    assert not fixture[2].mock_calls
    confirm.assert_not_called()


def test_confirmation_display_escapes_key_value_and_terminal_controls():
    fixture = registered(schema={"type": "object"})
    args = {"key\x1b": "value\x1b[31m\r\n\x7f\u009b"}
    confirm = Mock(return_value=True)
    assert execute(fixture, args, confirm=confirm).status is Status.SUCCESS
    display = confirm.call_args.args[0].display
    assert not any(char in display for char in "\x1b\r\x7f\u009b")
    assert json.loads(display.split("Arguments:\n")[1]) == args
    fixture[2].get.return_value.invoke_authorized.assert_called_once_with(("echo", args))


def test_unavailable_client_and_uncertain_invocation_failures_are_distinct():
    fixture = registered(pre_confirmed=["echo"])
    manager = fixture[2]
    manager.get.side_effect = MCPClientError("raw client detail")
    before = execute(fixture)
    assert (before.status, before.reason, before.invocation_attempts) == (
        Status.INVOCATION_FAILED, "client_unavailable", 0,
    )
    manager.get.return_value.invoke_authorized.assert_not_called()
    manager.get.side_effect = None
    manager.get.return_value.invoke_authorized.return_value = InvocationOutcome("request_timeout", permitted_requests=1)
    after = execute(fixture)
    assert (after.status, after.reason, after.invocation_attempts) == (
        Status.INVOCATION_FAILED, "request_timeout", 1,
    )
    assert "outcome is unknown" in after.message
    assert "raw" not in before.message + after.message
    manager.get.return_value.invoke_authorized.assert_called_once()
    manager.connect.assert_not_called()


def test_remote_error_response_is_internal_and_has_one_attempt():
    fixture = registered(pre_confirmed=["echo"])
    raw = CallToolResult(is_error=True, content=[TextContent(type="text", text="raw remote error")])
    fixture[2].get.return_value.invoke_authorized.return_value = InvocationOutcome(permitted_requests=1, raw_result=raw)
    result = execute(fixture)
    assert (result.status, result.invocation_attempts, result.raw_result) == (Status.REMOTE_ERROR, 1, raw)
    assert "raw remote error" not in repr(result)
    fixture[2].get.return_value.invoke_authorized.assert_called_once()


@pytest.mark.parametrize("error", [KeyboardInterrupt, AssertionError])
def test_unexpected_invocation_errors_propagate(error):
    fixture = registered(pre_confirmed=["echo"])
    fixture[2].get.return_value.invoke_authorized.side_effect = error
    with pytest.raises(error):
        execute(fixture)
    fixture[2].get.return_value.invoke_authorized.assert_called_once()


@pytest.mark.parametrize(
    ("entered", "exact", "expected"),
    [
        ("y", None, True), ("YES", None, True), ("", None, False),
        ("n", None, False), ("maybe", None, False), ("echo", "echo", True),
        ("Echo", "echo", False), ("echo ", "echo", False), ("*", "echo", False),
    ],
)
def test_terminal_confirmation_response(monkeypatch, capsys, entered, exact, expected):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", Mock(return_value=entered))
    assert confirm_mcp_invocation(MCPConfirmationRequest("fixture", exact)) is expected
    assert capsys.readouterr().out == "fixture\n"


def test_terminal_confirmation_declines_noninteractive_and_eof_but_propagates_interrupt(monkeypatch):
    read = Mock()
    monkeypatch.setattr("builtins.input", read)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    request = MCPConfirmationRequest("fixture")
    assert not confirm_mcp_invocation(request)
    read.assert_not_called()

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    for error in (EOFError, OSError):
        read.side_effect = error
        assert not confirm_mcp_invocation(request)
    read.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        confirm_mcp_invocation(request)


@pytest.mark.parametrize("mode", ["approve", "block", "invalid_binding", "absent", "interrupt"])
def test_canonical_route_keeps_results_internal_and_discloses_confirmation(monkeypatch, mode):
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool, execute_command
    from eskit.data_policy import DisclosureDestination, SourceKind, SourceRef
    from eskit.events.disclosure import EventView

    snapshot, servers, manager = registered(schema={
        "type": "object", "properties": {"config": {"type": "string"}}, "required": ["config"],
    })
    if mode == "invalid_binding":
        snapshot = replace(snapshot, _mcp_definitions={})
    if mode == "absent":
        snapshot = replace(snapshot, _tools=tuple(tool for tool in snapshot.tools if tool.name != TOOL))
    builder = Mock()
    builder.get_context.return_value = snapshot
    disclosure = Mock()
    disclosure.allows_passthrough.return_value = True
    disclosure.disclose_payload.return_value = (
        EventView(data={"arguments": {"config": "masked"}}, modified=True) if mode != "block" else EventView()
    )
    confirm = Mock(return_value=True, side_effect=KeyboardInterrupt if mode == "interrupt" else None)
    monkeypatch.setattr("eskit.ai.mcp_confirmation.confirm_mcp_invocation", confirm)
    events = Mock()
    source = (SourceRef(SourceKind.MCP_SERVER, "a__b"),)
    call = ToolCall("provider-association-id", TOOL, {"config": "original"})
    if mode == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            execute_canonical_tool(call, events, builder, {}, disclosure=disclosure,
                                   mcp_servers=servers, mcp_manager=manager)
        events.tool_call_completed.assert_not_called()
        events.tool_invocation_completed.assert_not_called()
        manager.get.return_value.invoke_authorized.assert_not_called()
        return

    response = json.loads(execute_canonical_tool(
        call, events, builder, {}, disclosure=disclosure, mcp_servers=servers, mcp_manager=manager,
    ))
    outcome = response["value"]
    events.tool_result.assert_not_called()
    if mode in {"invalid_binding", "absent"}:
        assert outcome["execution_status"] == Status.REJECTED
        assert outcome["execution_reason"] == ("invalid_binding" if mode == "invalid_binding" else "unregistered_tool")
        assert "source" not in outcome
        manager.get.assert_not_called()
        events.tool_call_started.assert_not_called()
        return

    disclosure.disclose_payload.assert_called_once_with(
        {"arguments": {"config": "original"}}, source, DisclosureDestination.CLI_TRANSCRIPT,
    )
    start = events.tool_call_started.call_args.kwargs
    assert start["sources"] == source and start["tool_name"] == "echo"
    assert start["call_id"] != call.id
    assert events.tool_invocation_started.call_args.kwargs["sources"] == source
    assert events.tool_call_completed.call_args.kwargs["call_id"] == start["call_id"]
    if mode == "block":
        assert outcome["execution_reason"] == "unsafe_confirmation_display"
        confirm.assert_not_called()
        manager.get.return_value.invoke_authorized.assert_not_called()
        return

    assert response["success"] and outcome["execution_status"] == Status.SUCCESS
    assert outcome["result"]["content"] == [{"type": "text", "text": "raw-private-response"}]
    preview = confirm.call_args.args[0].display
    assert "masked" in preview and '"config": "original"' not in preview
    manager.get.return_value.invoke_authorized.assert_called_once_with(("echo", {"config": "original"}))
    manager.connect.assert_not_called()

    callback = Mock(side_effect=AssertionError("provider response reached internal MCP execution"))
    forged = ToolCall(call.id, TOOL, {})
    reply = execute_command(forged, [], events, builder, {}, canonical_executor=callback)
    assert json.loads(reply)["code"] == "INVALID_ARGUMENT"
    callback.assert_not_called()
    assert "raw-private-response" not in reply


@pytest.mark.parametrize(("reason", "expected"), [
    ("stale_registration", Status.REJECTED),
    ("client_unavailable", Status.INVOCATION_FAILED),
    ("confirmation_not_granted", Status.CANCELED),
    ("request_timeout", Status.INVOCATION_FAILED),
    ("request_budget_exceeded", Status.INVOCATION_FAILED),
    ("remote_error", Status.REMOTE_ERROR),
])
def test_canonical_route_preserves_shared_execution_outcomes(monkeypatch, reason, expected):
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool
    from eskit.clients.mcp_invocation import AuthorizationError

    snapshot, servers, manager = registered()
    builder = Mock()
    builder.get_context.return_value = snapshot
    client = manager.get.return_value
    confirm = Mock(return_value=reason != "confirmation_not_granted")
    monkeypatch.setattr("eskit.ai.mcp_confirmation.confirm_mcp_invocation", confirm)
    sent = reason in {"request_timeout", "request_budget_exceeded", "remote_error"}
    if reason == "stale_registration":
        client.prepare_invocation.side_effect = AuthorizationError(reason)
    elif reason == "client_unavailable":
        manager.get.side_effect = MCPClientError("fixture disconnected")
    elif reason == "remote_error":
        client.invoke_authorized.return_value = InvocationOutcome(
            permitted_requests=1, raw_result=CallToolResult(isError=True, content=[]),
        )
    elif sent:
        client.invoke_authorized.return_value = InvocationOutcome(
            reason, permitted_requests=1, guard_rejected=reason == "request_budget_exceeded",
        )
    events = Mock()
    call = ToolCall("test", TOOL, {"data": {"count": 2}})
    response = json.loads(execute_canonical_tool(call, events, builder, {}, mcp_servers=servers, mcp_manager=manager))
    outcome = response["value"]

    assert outcome["execution_status"] == expected and outcome["permitted_requests"] == int(sent)
    assert outcome["execution_reason"] == (None if reason == "remote_error" else reason)
    assert outcome["remote_effects"] == ("reported" if reason == "remote_error" else "unknown" if sent else "not_sent")
    assert response["success"] is False
    assert client.invoke_authorized.call_count == int(sent)
    if reason == "request_budget_exceeded":
        manager.invalidate.assert_called_once_with("a__b", client)
    else:
        manager.invalidate.assert_not_called()
    manager.connect.assert_not_called()
    manager.close.assert_not_called()
    events.tool_result.assert_not_called()


@pytest.mark.parametrize("model", ["claude-sonnet-4-6", "qwen3:4b"])
def test_forged_provider_call_history_contains_only_local_rejection(monkeypatch, model):
    from functools import partial
    from eskit.ai import helper
    from eskit.ai.response import LLMResponse, ToolCall
    from eskit.cli import execute_canonical_tool, execute_command

    snapshot, servers, manager = registered()
    builder = Mock()
    builder.get_context.return_value = replace(
        snapshot, _tools=tuple(tool for tool in snapshot.tools if tool.name != TOOL),
    )
    call = ToolCall("forged", TOOL, {"data": {"count": 2}})
    first = LLMResponse("", [call], content=[{
        "type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments,
    }])
    turns = []

    def provider(**kwargs):
        assert all(tool.name != TOOL for tool in kwargs["tools"])
        turns.append(kwargs["messages"])
        if len(turns) == 1:
            return first
        return LLMResponse("done")

    monkeypatch.setattr(helper, "ask", provider)
    canonical = partial(execute_canonical_tool, mcp_servers=servers, mcp_manager=manager)
    events = Mock()
    assert helper.run_agent("fixture", builder, model, partial(execute_command, canonical_executor=canonical),
                            events, {}) == "done"
    manager.get.assert_not_called()
    history = json.dumps(turns[-1])
    assert "Tool was not offered for this turn." in history
    assert "raw-private-response" not in history
    events.tool_invocation_started.assert_not_called()


@pytest.mark.parametrize("policy_case", ["default", "passthrough", "sensitive", "custom", "conflict", "injected"])
@pytest.mark.parametrize("remote_error", [False, True])
def test_canonical_mcp_admission_preserves_status_and_detached_content(monkeypatch, policy_case, remote_error):
    from mcp.types import ResourceLink, ToolAnnotations
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool
    from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
    from eskit.events.disclosure import EventDisclosure

    source = SourceRef(SourceKind.MCP_SERVER, "a__b")
    configured = {"sensitive": "sensitive", "custom": "custom", "conflict": "sensitive",
                  "passthrough": "passthrough"}.get(policy_case)
    selections = {source: configured} if configured is not None else {}
    registry = PolicyRegistry([
        PolicyProfile("custom", (Mock(side_effect=AssertionError("provider policy pass executed")),),
                      frozenset({DisclosureDestination.PROVIDER})),
    ])
    snapshot, servers, manager = registered(
        hints=ToolAnnotations(read_only_hint=True), policy="trusted",
        **({"data_policy": configured} if configured is not None else {}),
    )
    if policy_case == "conflict":
        selections[source] = "passthrough"
    settings = {source: "sensitive"} if policy_case == "injected" else selections
    disclosure = EventDisclosure(registry=registry, selections=settings)
    payload = {"nested": [True, 7, "private-result-content", None]}
    text = json.dumps(payload)
    uris = ["custom+fixture://ref/item?k=v#fragment", "https://example.invalid/fixture?key=token#part"]
    wire_result = CallToolResult(
        is_error=remote_error, structured_content=payload,
        content=[TextContent(text=text), *[ResourceLink(uri=uri, name="fixture") for uri in uris],
                 TextContent(text="plain tail")],
    )
    manager.get.return_value.invoke_authorized.return_value = InvocationOutcome(
        permitted_requests=1, raw_result=wire_result,
    )
    builder = Mock()
    builder.get_context.return_value = snapshot
    events = Mock()
    confirm = Mock(side_effect=AssertionError("trusted fixture unexpectedly prompted"))
    monkeypatch.setattr("eskit.ai.mcp_confirmation.confirm_mcp_invocation", confirm)
    call = ToolCall("request", TOOL, {"data": {"count": 2}})
    serialized = execute_canonical_tool(
        call, events, builder, {}, mcp_servers=servers, mcp_manager=manager, disclosure=disclosure,
        policy_registry=registry, policy_selections=selections,
    )
    response = json.loads(serialized)
    result = response["value"]
    assert response["success"] is not remote_error
    assert result["execution_status"] == ("remote_error" if remote_error else "success")
    assert result["source"] == {"type": "mcp", "server_id": "a__b", "tool_name": "echo"}
    events.tool_result.assert_not_called()
    confirm.assert_not_called()
    if policy_case in {"default", "passthrough"}:
        assert result["admission_status"] == "admitted"
        assert result["result"]["structured_content"] == payload
        blocks = result["result"]["content"]
        assert [block["type"] for block in blocks] == ["text", "resource_link", "resource_link", "text"]
        assert blocks[0]["text"] == text and blocks[-1]["text"] == "plain tail"
        assert [block["uri"] for block in blocks[1:3]] == uris
        result["result"]["structured_content"]["nested"].clear()
        assert wire_result.structured_content == payload
    else:
        assert result["admission_status"] == "withheld" and result["admission_reason"] == "data_policy_restriction"
        assert {"result", "processing_reason", "unsupported_content"}.isdisjoint(result)
        assert "private-result-content" not in serialized and "key=token" not in serialized
        completion = events.tool_call_completed.call_args.kwargs
        assert completion["processing_status"] == "blocked" and completion["processing_reason"] == "data_policy_restriction"


@pytest.mark.parametrize("restrictive", [False, True])
def test_unsupported_result_records_only_safe_metadata(restrictive):
    from mcp.types import ImageContent
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool

    snapshot, servers, manager = registered(pre_confirmed=["echo"], **({"data_policy": "sensitive"} if restrictive else {}))
    builder = Mock()
    builder.get_context.return_value = snapshot
    manager.get.return_value.invoke_authorized.return_value = InvocationOutcome(
        permitted_requests=1,
        raw_result=CallToolResult(content=[
            TextContent(text="hidden-marker"), ImageContent(mime_type="image/png", data="AA=="),
        ]),
    )
    response = execute_canonical_tool(
        ToolCall("request", TOOL, {"data": {"count": 2}}), Mock(), builder, {},
        mcp_servers=servers, mcp_manager=manager,
    )
    assert "hidden-marker" not in response and "AA==" not in response
    payload = json.loads(response)
    assert payload["success"]
    value = payload["value"]
    assert value["admission_status"] == "withheld" and "result" not in value
    if restrictive:
        assert value["admission_reason"] == "data_policy_restriction"
        assert "unsupported_content" not in value
    else:
        assert value["admission_reason"] == "source_processing_failed"
        assert value["processing_reason"] == "unsupported_content_type"
        assert value["unsupported_content"] == {"type": "image", "index": 1}


@pytest.mark.parametrize(("case", "reason"), [
    ("size", "result_size_exceeded"), ("schema", "output_schema_mismatch"), ("invalid", "invalid_content"),
])
def test_canonical_mcp_reuses_source_validation_before_admission(case, reason):
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool

    snapshot, servers, manager = registered(pre_confirmed=["echo"])
    if case == "schema":
        definition = snapshot.mcp_definition(TOOL).model_copy(update={"output_schema": {
            "type": "object", "required": ["expected"],
        }})
        snapshot = replace(snapshot, _mcp_definitions={TOOL: definition})
    if case == "size":
        servers["a__b"]["max_result_bytes"] = 1
    raw = CallToolResult(content=[TextContent(text="blocked-source-payload")], structured_content={"present": 1})
    if case == "invalid":
        raw = CallToolResult.model_construct(content=[{"type": "unknown"}])
    manager.get.return_value.invoke_authorized.return_value = InvocationOutcome(permitted_requests=1, raw_result=raw)
    builder = Mock()
    builder.get_context.return_value = snapshot
    events = Mock()
    payload = json.loads(execute_canonical_tool(
        ToolCall("fixture", TOOL, {"data": {"count": 2}}), events, builder, {},
        mcp_servers=servers, mcp_manager=manager,
    ))
    assert payload["success"]
    assert payload["value"]["processing_reason"] == reason
    assert payload["value"]["admission_status"] == "withheld"
    assert "result" not in payload["value"]
    events.tool_processing_completed.assert_called_once()
    assert events.tool_processing_completed.call_args.kwargs["stage"] == "post_invocation"


def test_mcp_ai_failure_envelope_does_not_serialize_uncontrolled_diagnostics():
    from eskit.ai.mcp_ai_response import mcp_execution_to_ai_response
    from eskit.ai.mcp_execution import MCPExecutionResult

    serialized = mcp_execution_to_ai_response(MCPExecutionResult(
        Status.INVOCATION_FAILED, reason="fixture-secret", message="fixture-secret",
        effective_arguments={"secret": "fixture-secret"}, permitted_requests=1,
    ))
    assert "fixture-secret" not in serialized
    outcome = json.loads(serialized)["value"]
    assert outcome["execution_reason"] == "execution_failed"
    assert outcome["remote_effects"] == "unknown"
    assert outcome["admission_status"] == "not_applicable"


def test_mcp_ai_admission_fails_closed_for_mismatched_authoritative_source():
    from eskit.ai.mcp_ai_response import admit_mcp_ai_result, mcp_execution_to_ai_response
    from eskit.ai.mcp_execution import MCPExecutionResult
    from eskit.ai.mcp_result import process_mcp_execution_result
    from eskit.data_policy import SourceKind, SourceRef
    from eskit.tool_lifecycle import ToolLifecycle

    snapshot, servers, manager = registered()
    raw = manager.get.return_value.invoke_authorized.return_value.raw_result
    execution = MCPExecutionResult(Status.SUCCESS, server_id="a__b", remote_tool_name="echo", raw_result=raw)
    processing = process_mcp_execution_result(execution, snapshot, servers, TOOL)
    lifecycle = ToolLifecycle(
        implementation="mcp", source=SourceRef(SourceKind.MCP_SERVER, "wrong-server"), tool_name="echo",
    )
    view = admit_mcp_ai_result(processing, execution, servers["a__b"], lifecycle=lifecycle, events=Mock())
    response = mcp_execution_to_ai_response(execution, view)
    assert "raw-private-response" not in response
    payload = json.loads(response)
    assert payload["success"] and payload["value"]["admission_reason"] == "unresolved_source"
    assert "source" not in payload["value"]


@pytest.mark.parametrize("reason", ["request_not_sent", "stale_registration", "authorization_consumed"])
def test_mcp_ai_reports_known_non_dispatch_at_client_boundary(reason):
    from eskit.ai.mcp_ai_response import mcp_execution_to_ai_response
    from eskit.ai.mcp_execution import MCPExecutionResult

    result = json.loads(mcp_execution_to_ai_response(MCPExecutionResult(
        Status.REJECTED, reason=reason, failure_stage="client", invocation_attempts=1,
    )))
    assert result["value"]["execution_reason"] == reason
    assert result["value"]["remote_effects"] == "not_sent"


@pytest.mark.parametrize("model", ["claude-sonnet-4-6", "qwen3:4b"])
@pytest.mark.parametrize("preload", [False, True])
@pytest.mark.parametrize("restrictive", [False, True])
def test_provider_loop_executes_only_offered_mcp_calls(monkeypatch, model, preload, restrictive):
    from copy import deepcopy
    from functools import partial
    from anthropic.types import Message, ToolUseBlock
    from ollama import ChatResponse
    from eskit.ai import helper, helper_anthropic, helper_ollama
    from eskit.cli import execute_canonical_tool, execute_command

    snapshot, servers, manager = registered(
        schema={"type": "object", "required": ["config"], "properties": {"config": {
            "const": {"description": None},
        }}},
        pre_confirmed=["echo"], **({"data_policy": "sensitive"} if restrictive else {}),
    )
    empty = ContextToolBuilder(NativeContextLoader({"commands": {}})).get_context()
    builder = Mock()
    builder.get_context.return_value = snapshot if preload else empty

    def activate(context, *, model_requested):
        assert context == "telemetry" and model_requested
        from eskit.ai.context import ContextActivation
        builder.get_context.return_value = snapshot
        return ContextActivation(ActivationStatus.LOADED)

    builder.add_context.side_effect = activate
    events = Mock()
    requests = []
    argument = {"config": {"description": None}}

    def next_turn(request):
        requests.append(deepcopy(request))
        number = len(requests)
        if not preload and number == 1:
            assert TOOL not in str(request["tools"])
            return [("activation", "add_context", {"contexts": ["telemetry"]}), ("early", TOOL, argument)]
        assert TOOL in str(request["tools"])
        if number == (1 if preload else 2):
            return [("first", TOOL, argument), ("bad", TOOL, {"config": {}}), ("last", TOOL, argument)]
        return []

    def anthropic_reply(**request):
        calls = next_turn(request)
        return Message(
            id="fixture", model=model, role="assistant", type="message",
            content=[ToolUseBlock(id=call_id, name=name, input=args, type="tool_use")
                     for call_id, name, args in calls] or [{"type": "text", "text": "done"}],
            usage={"input_tokens": 1, "output_tokens": 1},
        )

    def ollama_reply(**request):
        calls = next_turn(request)
        return ChatResponse(message={"role": "assistant", "content": "" if calls else "done", "tool_calls": [
            {"function": {"name": name, "arguments": args}} for _, name, args in calls
        ]}, prompt_eval_count=1, eval_count=1)

    if model.startswith("claude"):
        monkeypatch.setattr(helper_anthropic, "load_dotenv", Mock())
        monkeypatch.setattr(helper_anthropic, "Anthropic", lambda **_: SimpleNamespace(
            messages=SimpleNamespace(create=anthropic_reply),
        ))
    else:
        monkeypatch.setattr(helper_ollama.ollama, "chat", ollama_reply)

    canonical = partial(execute_canonical_tool, mcp_servers=servers, mcp_manager=manager)
    assert helper.run_agent(
        "fixture", builder, model, partial(execute_command, canonical_executor=canonical), events,
        {"count_input_token": False, "tool_call_output_mode": "raw"},
    ) == "done"
    client = manager.get.return_value
    assert client.invoke_authorized.call_count == 2
    assert all(call.args == (("echo", argument),) for call in client.invoke_authorized.call_args_list)
    history = requests[-1]["messages"]
    if model.startswith("claude"):
        results = history[-1]["content"]
        assert [result["tool_use_id"] for result in results] == ["first", "bad", "last"]
    else:
        results = history[-3:]
        assert [result["tool_name"] for result in results] == [TOOL] * 3
        assert history[-4]["tool_calls"][0]["function"]["arguments"] == argument
    decoded = [json.loads(result["content"])["value"] for result in results]
    assert [value["execution_status"] for value in decoded] == ["success", "invalid_arguments", "success"]
    assert decoded[0]["admission_status"] == ("withheld" if restrictive else "admitted")
    assert ("raw-private-response" in str(history)) is not restrictive
    assert ("raw-private-response" in str(events.llm_prompt.call_args.kwargs["messages"])) is not restrictive
    assert "raw-private-response" not in repr(events.tool_result.call_args_list)
    assert manager.connect.call_count == 0
    if not preload:
        assert "Tool was not offered for this turn." in str(requests[1]["messages"])
