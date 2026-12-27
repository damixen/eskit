import json
import socket
from unittest.mock import Mock

import pytest

from eskit.ai.context import (
    NATIVE_CONTEXTS, ContextToolBuilder, NativeContextLoader,
)
from eskit.ai.mcp_context import MCPContextLoader
from eskit.ai.response import ToolCall
from eskit.cli import ExitCode, build_parser, describe_parser, execute_command
from eskit.error import ConfigError
from eskit.utils.config import load_config, parse_mcp_servers


SERVER = {
    "context": "telemetry",
    "description": "Aggregated telemetry.",
    "url": "https://example.com/private-endpoint",
    "headers": {"Authorization": "Bearer ${TEST_MCP_TOKEN}"},
}


def test_mcp_config_defaults_and_literal_headers(monkeypatch):
    monkeypatch.setenv("TEST_MCP_TOKEN", "resolved-test-value")
    assert parse_mcp_servers({}, NATIVE_CONTEXTS) == {}
    assert parse_mcp_servers({"mcp_servers": {}}, NATIVE_CONTEXTS) == {}
    parsed = parse_mcp_servers(
        {"mcp_servers": {
            "first": SERVER,
            "second": {**SERVER, "context": "other", "headers": {}},
        }},
        NATIVE_CONTEXTS,
    )
    assert parsed["first"] == {
        **SERVER, "enabled": True, "transport": "streamable_http", "max_tools": 50, "filter": {},
        "policy": "strict", "pre_confirmed": [], "require_confirmation": [],
        "max_result_bytes": 262144,
    }
    assert parsed["second"]["headers"] == {}


@pytest.mark.parametrize(
    ("updates", "field"),
    [
        ({"context": ""}, "context"),
        ({"context": "snapshot"}, "context"),
        ({"description": None}, "description"),
        ({"url": "ftp://example.com/private-endpoint"}, "url"),
        ({"url": "https://example.com:99999/private-endpoint"}, "url"),
        ({"enabled": 1}, "enabled"),
        ({"transport": "stdio"}, "transport"),
        ({"headers": {"Authorization": 12}}, "headers"),
        ({"max_tools": True}, "max_tools"),
        ({"max_tools": 0}, "max_tools"),
        ({"max_result_bytes": True}, "max_result_bytes"),
        ({"max_result_bytes": 0}, "max_result_bytes"),
        ({"max_result_bytes": "123"}, "max_result_bytes"),
        ({"filter": {"include": "one"}}, "filter"),
        ({"filter": {"exclude": [1]}}, "filter"),
        ({"policy": "other"}, "policy"),
        ({"policy": []}, "policy"),
        ({"pre_confirmed": "echo"}, "pre_confirmed"),
        ({"pre_confirmed": ["  "]}, "pre_confirmed"),
        ({"require_confirmation": None}, "require_confirmation"),
        ({"require_confirmation": [1]}, "require_confirmation"),
        ({"policy": "trusted", "pre_confirmed": ["echo"]}, "pre_confirmed"),
        ({"policy": "strict", "require_confirmation": ["echo"]}, "require_confirmation"),
    ],
)
def test_mcp_config_rejects_invalid_fields_without_connection_values(updates, field):
    with pytest.raises(ConfigError, match=rf"\.{field}\b") as error:
        parse_mcp_servers({"mcp_servers": {"first": {**SERVER, **updates}}}, NATIVE_CONTEXTS)
    assert "private-endpoint" not in str(error.value)
    assert "TEST_MCP_TOKEN" not in str(error.value)


def test_mcp_config_rejects_duplicate_context_in_disabled_entry():
    with pytest.raises(ConfigError, match="duplicates"):
        parse_mcp_servers(
            {"mcp_servers": {"first": SERVER, "second": {**SERVER, "enabled": False}}},
            NATIVE_CONTEXTS,
        )


@pytest.mark.parametrize(
    ("enabled", "selection", "native", "valid"),
    [
        (True, [], [], True),
        (True, [], sorted(NATIVE_CONTEXTS), True),
        (True, ["missing"], [], False),
        (False, [], [], True),
        (False, ["telemetry"], [], False),
    ],
)
def test_cli_mcp_context_selection(tmp_path, monkeypatch, caplog, enabled, selection, native, valid):
    def reject_network(*args, **kwargs):
        pytest.fail("Overview-only invocation attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"mcp_servers": {"first": {**SERVER, "enabled": enabled}}}))
    captured = []
    original = ContextToolBuilder.__init__

    def capture_builder(builder, *args, **kwargs):
        original(builder, *args, **kwargs)
        captured.append(builder)

    monkeypatch.setattr(ContextToolBuilder, "__init__", capture_builder)
    cli = ["ai", "", "--config", str(config), "--host", "test"]
    if native:
        cli.extend(["--contexts", *native])
    if selection:
        cli.extend(["--mcp-contexts", *selection])
    args = build_parser().parse_args(cli)
    result = args.function(args)
    if not valid:
        assert not result.success
        reason = "unknown_context" if enabled else "disabled_context"
        assert reason in caplog.text
        assert not captured[0].get_context().active_contexts
        return

    assert result == ExitCode.SUCCESS
    builder, = captured
    compiled = builder.get_context()
    tools = compiled.tools
    assert compiled.active_contexts == set(native)
    advertised = tools[-1].input_schema["properties"]["contexts"]["items"]["enum"]
    assert set(advertised) == NATIVE_CONTEXTS | ({"telemetry"} if enabled else set())
    assert compiled.external_overview == ({
        "first": {
            "description": SERVER["description"],
            "metadata": {"context": "telemetry", "context_level": "overview"},
        },
    } if enabled else {})
    baseline = ContextToolBuilder(NativeContextLoader(describe_parser(build_parser()), native))
    assert [tool.name for tool in tools] == [tool.name for tool in baseline.get_context().tools]


@pytest.mark.parametrize(
    "requested", [["cat"], ["telemetry"], ["telemetry", "cat", "unknown"], ["unknown"]]
)
def test_add_context_reports_unavailable_mcp_and_loads_native(requested):
    builder = ContextToolBuilder(
        NativeContextLoader(describe_parser(build_parser())),
        [MCPContextLoader({"first": SERVER}, Mock())],
        restricted_contexts=frozenset({"telemetry"}),
    )
    events = Mock()
    call = ToolCall(id="test", name="add_context", arguments={"contexts": requested})
    response = execute_command(call, list(builder.get_context().tools), events, builder, {})
    native = {"cat"} & set(requested)
    assert builder.get_context().active_contexts == native
    payload = json.loads(response)
    assert payload["loaded_contexts"] == sorted(native)
    assert not payload["already_active_contexts"]
    if "telemetry" in requested:
        assert payload["unavailable_contexts"] == [{"context": "telemetry", "reason": "activation_unavailable"}]
    if "unknown" in requested:
        assert payload["unknown_contexts"] == [{"context": "unknown", "reason": "unknown_context"}]
    events.tool_result.assert_called_once_with("add_context", response)


def test_fabricated_mcp_tool_call_is_rejected_before_native_dispatch(monkeypatch):
    dispatch = Mock()
    monkeypatch.setattr("eskit.ai.tool.to_argparse", dispatch)
    events = Mock()
    call = ToolCall(id="test", name="mcp__first__echo", arguments={"message": "example"})
    result = json.loads(execute_command(call, [], events, Mock(), {}))
    assert not result["success"]
    assert "MCP tool execution is unavailable to the provider" in result["message"]
    dispatch.assert_not_called()
    events.tool_call.assert_called_once_with(call.name, {})


def test_executor_reports_failed_and_blocked_contexts():
    from eskit.ai.context import ActivationStatus, ContextActivation
    from eskit.ai.tool import ToolDefinition

    builder = Mock()
    builder.add_context.side_effect = [
        ContextActivation(ActivationStatus.LOADED),
        ContextActivation(ActivationStatus.FAILED, "Raw error message", "Untrusted diagnostic", 0),
        ContextActivation(ActivationStatus.BLOCKED, "Attempts exhausted.", "attempt_limit", 0),
    ]
    call = ToolCall(id="test", name="add_context",
                    arguments={"contexts": ["second", "first", "cat", "second"]})
    payload = json.loads(execute_command(
        call, [ToolDefinition("add_context", "", {})], Mock(), builder, {},
    ))
    assert payload["loaded_contexts"] == ["cat"]
    assert payload["failed_contexts"] == [{
        "context": "first",
        "reason": "activation_failed", "attempts_remaining": 0,
    }]
    assert payload["blocked_contexts"][0]["context"] == "second"
    assert [call.args[0] for call in builder.add_context.call_args_list] == ["cat", "first", "second"]
    assert all(call.kwargs == {"model_requested": True} for call in builder.add_context.call_args_list)


@pytest.mark.parametrize(
    ("policy", "field"), [("strict", "pre_confirmed"), ("trusted", "require_confirmation")],
)
def test_mcp_confirmation_settings_preserve_exact_names_and_copy_lists(policy, field):
    names = ["original.tool", "Other"]
    config = {"mcp_servers": {
        "first": {**SERVER, "policy": policy, field: names, "filter": {"include": []}},
    }}
    server = parse_mcp_servers(config, NATIVE_CONTEXTS)["first"]
    assert server["policy"] == policy
    assert server[field] == names
    assert server[field] is not names
    assert server["filter"] == {"include": []}


@pytest.mark.parametrize("raw, message", [
    ('{"mcp_servers":{"duplicate":{},"duplicate":{}}}', "duplicate server IDs"),
    ('{"mcp_servers":{},"mcp_servers":{}}', "duplicate mcp_servers sections"),
])
def test_config_rejects_duplicate_mcp_keys(tmp_path, raw, message):
    path = tmp_path / "config.json"
    path.write_text(raw)
    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_duplicate_mcp_checks_are_scoped_to_configuration_boundary(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"other":{"mcp_servers":1,"mcp_servers":2},"mcp_servers":{}}')
    assert load_config(path) == {"other": {"mcp_servers": 2}, "mcp_servers": {}}


def test_ai_context_help_and_invalid_config_with_ignore(tmp_path, capsys, monkeypatch):
    from eskit.ai import helper

    parser = build_parser()
    with pytest.raises(SystemExit) as help_exit:
        parser.parse_args(["ai", "--help"])
    assert help_exit.value.code == 0
    help_output = capsys.readouterr().out
    assert "--ignore-context-errors" in help_output
    available = help_output.split("Select native contexts. Available:", 1)[1].split("--", 1)[0]
    assert all(name in available for name in NATIVE_CONTEXTS)

    config = tmp_path / "invalid.json"
    config.write_text(json.dumps({"mcp_servers": {"first": {**SERVER, "enabled": "wrong"}}}))
    agent = Mock()
    monkeypatch.setattr(helper, "run_agent", agent)
    args = parser.parse_args([
        "ai", "Question", "--config", str(config), "--host", "test",
        "--mcp-contexts", "telemetry", "--ignore-context-errors",
    ])
    assert not args.function(args).success
    agent.assert_not_called()
