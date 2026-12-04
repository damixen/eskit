import json
import socket
from unittest.mock import Mock

import pytest

from eskit.ai.context import (
    NATIVE_CONTEXTS, ContextToolBuilder, ExternalContextLoader, NativeContextLoader,
)
from eskit.ai.response import ToolCall
from eskit.cli import ExitCode, build_parser, describe_parser, execute_command
from eskit.error import ConfigError
from eskit.utils.config import parse_mcp_servers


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
        **SERVER, "enabled": True, "transport": "streamable_http",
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
        (True, ["telemetry"], sorted(NATIVE_CONTEXTS), True),
        (True, ["missing"], [], False),
        (False, [], [], True),
        (False, ["telemetry"], [], False),
    ],
)
def test_cli_mcp_context_selection(tmp_path, monkeypatch, caplog, enabled, selection, native, valid):
    def reject_network(*args, **kwargs):
        pytest.fail("Phase 1A attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"mcp_servers": {"first": {**SERVER, "enabled": enabled}}}))
    captured = []
    original_build = ContextToolBuilder.build

    def capture_build(builder):
        captured.append(builder)
        return original_build(builder)

    monkeypatch.setattr(ContextToolBuilder, "build", capture_build)
    cli = ["ai", "", "--config", str(config), "--host", "test"]
    if native:
        cli.extend(["--contexts", *native])
    if selection:
        cli.extend(["--mcp-contexts", *selection])
    args = build_parser().parse_args(cli)
    result = args.function(args)
    if not valid:
        assert not result.success
        assert "requires enabled MCP context IDs" in caplog.text
        assert not captured
        return

    assert result == ExitCode.SUCCESS
    builder, = captured
    compiled = builder.get_context()
    tools = compiled.tools
    assert compiled.active_contexts == set(native)
    assert ("activation is unavailable" in caplog.text) == bool(selection)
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
        [ExternalContextLoader({"first": {"metadata": {"context": "telemetry"}}})],
    )
    events = Mock()
    call = ToolCall(id="test", name="add_context", arguments={"contexts": requested})
    response = execute_command(call, list(builder.get_context().tools), events, builder, {})
    native = {"cat"} & set(requested)
    assert builder.get_context().active_contexts == native
    if set(requested) - {"cat"}:
        payload = json.loads(response)
        assert payload["loaded_contexts"] == sorted(native)
        if "telemetry" in requested:
            assert payload["unavailable_contexts"] == ["telemetry"]
            assert "activation is unavailable" in payload["message"]
        if "unknown" in requested:
            assert payload["unknown_contexts"] == ["unknown"]
    else:
        assert response == "added"
    events.tool_result.assert_called_once_with("add_context", response)
