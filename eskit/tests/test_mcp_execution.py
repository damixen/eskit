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
