from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eskit.cli import build_parser
from eskit.clients.mcp_client import MCPClient, MCPClientError
from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry
from eskit.events.ai_tracer import AITracer
from eskit.events.bus import EventBus
from eskit.exit_code import ExitCode
from eskit.processing import PassAction, PassResult
from eskit.tests.test_cli_mcp import config_path
from eskit.tests.test_mcp_controlled_invocation import ID, Wire


CANARY = "synthetic-trace-canary"


def run(path, command, *flags, arguments='{"value":"synthetic-trace-canary"}', policies=None, bus=None):
    positional = [] if command == "list" else [ID]
    if command in ("show", "call"):
        positional.append("echo")
    if command == "call":
        positional.extend(("--args", arguments))
    args = build_parser().parse_args(["mcp", command, *positional, "--config", str(path), "--json", *flags])
    return args.function(args, policy_registry=policies, bus=bus)


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


CONNECTION = ["mcp.connection_started", "mcp.connection_completed"]
DISCOVERY = ["mcp.tool_discovery_started", *CONNECTION, "mcp.tool_discovery_completed"]
PROCESSING = ["tool.processing_started", "tool.processing_completed"]


@pytest.mark.parametrize(("command", "expected"), [
    ("status", [*CONNECTION, "mcp.cleanup_completed"]),
    ("tools", [*DISCOVERY, "mcp.cleanup_completed"]),
    ("show", [*DISCOVERY, "mcp.cleanup_completed"]),
    ("call", [
        *DISCOVERY, "tool.invocation_started", "tool.invocation_completed",
        *PROCESSING, *PROCESSING, "mcp.cleanup_completed",
    ]),
])
def test_trace_command_coverage_and_cli_output(tmp_path, monkeypatch, capsys, command, expected):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "trace.jsonl"
    wire = Wire()
    with wire.manager(monkeypatch):
        assert run(path, command, "--trace-path", str(trace)) == ExitCode.SUCCESS
        baseline = capsys.readouterr()
        assert not trace.exists()
        assert run(path, command, "--trace", "--trace-path", str(trace)) == ExitCode.SUCCESS
        assert baseline == capsys.readouterr()
    assert len(wire.calls) == (2 if command == "call" else 0)
    rows = records(trace)
    assert [row["type"] for row in rows] == expected
    assert [row["sequence_id"] for row in rows] == list(range(1, len(rows) + 1))
    assert len({row["flow_id"] for row in rows}) == 1
    assert all("sources" not in row for row in rows)
    assert next(row["data"] for row in rows if row["type"] == "mcp.connection_completed")["server_id"] == ID
    if command == "call":
        assert len({row["data"]["call_id"] for row in rows}) == 1
        assert next(row["data"] for row in rows if row["type"] == "tool.invocation_started")["arguments"]["value"] == CANARY


@pytest.mark.parametrize("flags", [("--trace",), ("--trace-path", "trace.jsonl")])
def test_list_rejects_trace_options(flags, capsys):
    parser = build_parser()
    args = parser.parse_args(["mcp", "list"])
    assert args.trace is False and args.trace_path is None
    with pytest.raises(SystemExit, match="^2$"):
        parser.parse_args(["mcp", "list", *flags])
    assert f"unrecognized arguments: {flags[0]}" in capsys.readouterr().err


def test_list_help_omits_trace_options(capsys):
    with pytest.raises(SystemExit, match="^0$"):
        build_parser().parse_args(["mcp", "list", "--help"])
    assert "--trace" not in capsys.readouterr().out


def test_default_path_and_explicit_append(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = config_path(tmp_path)
    wire = Wire()
    with wire.manager(monkeypatch):
        assert run(path, "status", "--trace") == ExitCode.SUCCESS
        trace, = (tmp_path / ".eskit" / "traces").glob("*.jsonl")
        first = records(trace)
        assert run(path, "status", "--trace", "--trace-path", str(trace)) == ExitCode.SUCCESS
    rows = records(trace)
    assert len(rows) == 2 * len(first)
    assert rows[:len(first)] == first and first[0]["flow_id"] != rows[len(first)]["flow_id"]
    assert all(json.loads(line)["status"] == "success" for line in capsys.readouterr().out.splitlines())


@pytest.mark.parametrize("failure", ["arguments", "config"])
def test_preflight_failures_do_not_initialize_trace(tmp_path, monkeypatch, capsys, failure):
    path = config_path(tmp_path)
    trace = tmp_path / "existing.jsonl"
    trace.write_text('{"sentinel":true}\n')
    initialize = Mock(side_effect=AssertionError("tracer should not be initialized"))
    monkeypatch.setattr(AITracer, "__init__", initialize)
    if failure == "config":
        path.write_text(CANARY)
    args = CANARY if failure == "arguments" else "{}"
    assert run(path, "call", "--trace", "--trace-path", str(trace), arguments=args) == ExitCode.FAILURE
    assert json.loads(capsys.readouterr().out)["reason"] == {
        "arguments": "invalid_arguments_json", "config": "invalid_config",
    }[failure]
    initialize.assert_not_called()
    assert records(trace) == [{"sentinel": True}]


@pytest.mark.parametrize("trace_allowed", [False, True])
def test_trace_uses_configured_destination_policy_independently(tmp_path, monkeypatch, capsys, trace_allowed):
    def apply(data):
        if type(data) is dict:
            return PassResult(PassAction.MODIFY, {key: value for key, value in data.items() if key != "arguments"})
        return PassResult(PassAction.PASS)

    destinations = {DisclosureDestination.CLI_RESULT}
    if trace_allowed:
        destinations.add(DisclosureDestination.TRACE)
    profile = PolicyProfile("fixture", (SimpleNamespace(process=apply),), frozenset(destinations))
    path = config_path(tmp_path, pre_confirmed=["echo"], data_policy=profile.name)
    trace = tmp_path / "trace.jsonl"
    wire = Wire()
    with wire.manager(monkeypatch):
        assert run(path, "call", "--trace", "--trace-path", str(trace), policies=PolicyRegistry((profile,))) == ExitCode.SUCCESS
    assert json.loads(capsys.readouterr().out)["processing"]["status"] == "accepted"
    rows = records(trace)
    cleanup = next(row for row in rows if row["type"] == "mcp.cleanup_completed")
    if trace_allowed:
        assert cleanup["data"]["outcome"] == "closed"
    else:
        assert cleanup["disclosure"]["reason"] == "unsupported_destination" and cleanup["data"] == {}
    started = next(row for row in rows if row["type"] == "tool.invocation_started")
    if trace_allowed:
        assert started["data"]["server_id"] == ID
        assert started["transformation"]["modified"] is True
        assert "arguments" not in started["data"]
    else:
        assert started["disclosure"]["reason"] == "unsupported_destination" and started["data"] == {}
    assert CANARY not in trace.read_text()
    assert len(wire.calls) == 1


@pytest.mark.parametrize("failure", ["init", "write"])
def test_trace_failure_does_not_repeat_invocation(tmp_path, monkeypatch, capsys, failure):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "trace.jsonl"
    if failure == "init":
        fault = Mock(side_effect=OSError(CANARY))
        monkeypatch.setattr(AITracer, "__init__", fault)
    else:
        open_file = Path.open
        fault = Mock(side_effect=OSError(CANARY))

        def open_with_failure(file, *args, **kwargs):
            if file == trace:
                return fault(*args, **kwargs)
            return open_file(file, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_with_failure)
    wire = Wire()
    with wire.manager(monkeypatch):
        assert run(path, "call", "--trace", "--trace-path", str(trace)) == ExitCode.SUCCESS
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == "success"
    assert len(wire.calls) == 1 and not trace.exists()
    if failure == "init":
        assert output.err == "MCP trace initialization failed. Tracing disabled.\n"
        fault.assert_called_once()
    else:
        assert output.err == "" and fault.call_count > 1


def test_standalone_tracing_reuses_passthrough_serializer(tmp_path, monkeypatch, capsys):
    path = config_path(tmp_path)
    trace = tmp_path / "trace.jsonl"
    original = AITracer.__call__

    def add_non_json_value(tracer, event):
        original(tracer, replace(event, data={**event.data, "fixture": Path(CANARY)}))

    monkeypatch.setattr(AITracer, "__call__", add_non_json_value)
    wire = Wire()
    with wire.manager(monkeypatch):
        assert run(path, "status", "--trace", "--trace-path", str(trace)) == ExitCode.SUCCESS
    assert all(row["data"]["fixture"] == CANARY for row in records(trace))
    assert json.loads(capsys.readouterr().out)["status"] == "success"


def test_status_traces_existing_retry_and_cleanup(tmp_path, monkeypatch, capsys):
    path = config_path(tmp_path)
    trace = tmp_path / "trace.jsonl"
    original = MCPClient._connect_once
    connection_attempts = []

    def first_fails(client):
        connection_attempts.append(client)
        if len(connection_attempts) == 1:
            raise MCPClientError("fixture timeout", reason="connect_timeout")
        return original(client)

    sleep = Mock()
    monkeypatch.setattr(MCPClient, "_connect_once", first_fails)
    monkeypatch.setattr("eskit.clients.mcp_client.sleep", sleep)
    wire = Wire()
    with wire.manager(monkeypatch):
        assert run(path, "status", "--trace", "--trace-path", str(trace)) == ExitCode.SUCCESS
    rows = records(trace)
    assert [row["type"] for row in rows] == [
        "mcp.connection_started", "mcp.connection_retry", "mcp.connection_completed", "mcp.cleanup_completed",
    ]
    assert rows[2]["data"]["attempts"] == 2
    sleep.assert_called_once_with(1.0)
    assert not wire.calls and json.loads(capsys.readouterr().out)["status"] == "success"


def test_trace_interrupt_propagates_after_manager_cleanup(tmp_path, monkeypatch):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "trace.jsonl"
    original = AITracer.__call__

    def interrupt(tracer, event):
        if tracer.registry.get_type(event.type_id) == "tool.invocation_started":
            raise KeyboardInterrupt
        original(tracer, event)

    monkeypatch.setattr(AITracer, "__call__", interrupt)
    wire = Wire()
    with wire.manager(monkeypatch), pytest.raises(KeyboardInterrupt):
        run(path, "call", "--trace", "--trace-path", str(trace))
    assert not wire.calls and wire.clients and all(client.is_closed for client in wire.clients)
    names = [row["type"] for row in records(trace)]
    assert "mcp.cleanup_completed" in names and "tool.invocation_completed" not in names


def test_trace_subscriber_does_not_remain_on_injected_bus(tmp_path, monkeypatch, capsys):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "trace.jsonl"
    bus = EventBus()
    observed = []
    bus.subscribe(observed.append)
    wire = Wire()
    with wire.manager(monkeypatch):
        assert run(path, "call", "--trace", "--trace-path", str(trace), bus=bus) == ExitCode.SUCCESS
        first = records(trace)
        assert run(path, "call", bus=bus) == ExitCode.SUCCESS
    assert records(trace) == first and len(observed) == 2 * len(first)
    assert [row["sequence_id"] for row in first] == [event.sequence_id for event in observed[:len(first)]]
    assert all(row["flow_id"] == bus.flow_id for row in first)
    assert len(wire.calls) == 2
    assert all(json.loads(line)["status"] == "success" for line in capsys.readouterr().out.splitlines())
