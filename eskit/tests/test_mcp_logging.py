import asyncio
from datetime import datetime
import json
from threading import get_ident
from time import monotonic
from types import SimpleNamespace

import pytest

from eskit.ai.mcp_execution import execute_mcp_tool
from eskit.cli import build_parser
from eskit.clients.mcp_client_manager import MCPClientManager
from eskit.clients.mcp_log import LogCollector
from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter, MCP_LOG_RECEIVED
from eskit.events.registry import EventRegistry
from eskit.processing import PassAction, PassResult
from eskit.tests.test_cli_mcp import config_path
from eskit.tests.test_mcp_controlled_invocation import ARGS, ID, NAME, register
from experiments.mcp_logging_probe import LoggingWire


def parsed(path, *flags):
    return build_parser().parse_args([
        "mcp", "call", ID, "echo", "--args", json.dumps(ARGS), "--config", str(path), "--json", *flags,
    ])


@pytest.mark.parametrize(("modern", "streaming", "progress", "request_level"), [
    (True, True, False, True), (True, True, True, True), (True, False, False, True),
    (False, True, True, True), (False, False, False, False),
])
def test_cli_logging_wire_scope_and_trace(tmp_path, monkeypatch, capsys, modern, streaming, progress, request_level):
    wire = LoggingWire(modern, streaming, False)
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "log.jsonl"
    flags = ["--trace", "--trace-path", str(trace), "--show-logs", "--trace-logs"]
    if request_level:
        flags += ["--log-level", "info"]
    if progress:
        flags.append("--progress")
    args = parsed(path, *flags)
    bus = EventBus()
    owner = get_ident()
    observed = []

    def observe(event):
        assert get_ident() == owner
        observed.append(event)

    bus.subscribe(observe)
    with wire.manager(monkeypatch):
        assert args.function(args, bus=bus) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["execution"]["permitted_requests"] == len(wire.calls) == 1
    params, _ = wire.calls[0]
    meta = params.get("_meta", {})
    assert meta.get("io.modelcontextprotocol/logLevel") == ("info" if modern and request_level else None)
    assert ("progressToken" in meta) == progress
    assert params["arguments"] == ARGS and params["name"] == "echo"
    assert "logging/setLevel" not in wire.methods
    assert ("Remote log levels are unsupported" in output.err) == (not modern and request_level)

    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    logs = [row for row in rows if row["type"] == "mcp.log_received"]
    assert bool(logs) == (streaming or not modern)
    if logs:
        connection = next(row["data"]["connection_id"] for row in rows if row["type"] == "mcp.connection_completed")
        for row in logs:
            data = row["data"]
            assert data["connection_id"] == connection
            assert "call_id" not in data and "tool_name" not in data
            assert data["data"]["nested"] == [1, {"ok": True}]
            assert datetime.fromisoformat(data["received_at"]) <= datetime.fromisoformat(row["timestamp"])
            assert data["receipt_offset_ms"] >= 0
        assert "MCP log [info fixture]" in output.err
        assert all(event.sources == (SourceRef(SourceKind.MCP_SERVER, ID),)
                   for event in observed if event.type_id == MCP_LOG_RECEIVED)
    assert all(stream.closed for stream in wire.streams)


def test_ordinary_trace_excludes_displayed_logs_and_requires_trace_flag(tmp_path, monkeypatch, capsys):
    wire = LoggingWire(True, True, False)
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "log.jsonl"
    args = parsed(path, "--trace-logs")
    assert args.function(args) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "trace_required_for_logs"

    args = parsed(path, "--trace", "--trace-path", str(trace), "--show-logs")
    with wire.manager(monkeypatch):
        assert args.function(args) == 0
    output = capsys.readouterr()
    assert "MCP log" in output.err and json.loads(output.out)["status"] == "success"
    assert not any(json.loads(line)["type"].startswith("mcp.log_") for line in trace.read_text().splitlines())


def test_log_collector_bounds_detachment_and_cutoff():
    collector = LogCollector(monotonic())
    data = {"nested": ["original"]}

    async def fill():
        await collector.receive(SimpleNamespace(level="info", logger=None, data=data))
        data["nested"][0] = "mutated"
        for value in ("é" * 4096, [[None] * 513], float("inf"), "\ud800", {1: "invalid"}):
            await collector.receive(SimpleNamespace(level="info", logger=None, data=value))
        deep = None
        for _ in range(20):
            deep = [deep]
        await collector.receive(SimpleNamespace(level="info", logger=None, data=deep))
        for _ in range(129):
            await collector.receive(SimpleNamespace(level="info", logger=None, data=None))
        collector.close()
        await collector.receive(SimpleNamespace(level="info", logger=None, data="late"))

    asyncio.run(fill())
    rows = [row for batch in iter(collector.drain, []) for row in batch]
    assert len(rows) == 128 and rows[0]["data"] == {"nested": ["original"]}
    assert collector.take_drops() == (2, 3, 3)
    assert collector.take_drops() == (0, 0, 0)


def test_logging_identity_reuse_replacement_idle_and_interruption(monkeypatch):
    wire = LoggingWire(False, True, False)
    bus = EventBus()
    events = EventEmitter(bus)
    rows = []
    interrupt = False

    def observe(event):
        rows.append(event)
        if interrupt and event.type_id == MCP_LOG_RECEIVED and event.data["data"]["phase"] == "tools/call":
            raise KeyboardInterrupt

    bus.subscribe(observe)
    with wire.manager(monkeypatch) as (_, servers), MCPClientManager(servers, collect_logs=True, events=events) as manager:
        context = register(manager, servers)
        client = manager.get(ID)
        assert manager.connect(ID) is client
        first_id = client._connection_id

        wire.idle.set()
        client._portal.call(asyncio.sleep, 0.03)
        manager.connect(ID)
        assert any(row.type_id == MCP_LOG_RECEIVED and row.data["data"]["phase"] == "legacy_idle"
                   for row in rows)
        assert {row.data["connection_id"] for row in rows if row.type_id == MCP_LOG_RECEIVED} == {first_id}

        manager.disconnect(ID)
        context = register(manager, servers)
        new_client = manager.get(ID)
        assert new_client._connection_id != first_id
        wire.interrupt = interrupt = True
        with pytest.raises(KeyboardInterrupt):
            execute_mcp_tool(context, servers, manager, NAME, ARGS, confirm=lambda _: True, events=events)
        assert not new_client.is_connected
        assert new_client._guard.invalidated and len(wire.calls) == 1
    assert all(stream.closed for stream in wire.streams)


def test_cli_log_disclosure_escaped_and_trace_independently_blocked(tmp_path, monkeypatch, capsys):
    wire = LoggingWire(True, True, False)
    trace = tmp_path / "log.jsonl"

    def transform(data):
        if type(data) is dict and "received_at" in data:
            return PassResult(PassAction.MODIFY, {**data, "data": "one\n\x1b[31m"})
        return PassResult(PassAction.PASS)

    profile = PolicyProfile("cli_logs", (SimpleNamespace(process=transform),),
                            frozenset({DisclosureDestination.CLI_TRANSCRIPT, DisclosureDestination.CLI_RESULT}))
    path = config_path(tmp_path, pre_confirmed=["echo"], data_policy=profile.name)
    args = parsed(path, "--trace", "--trace-path", str(trace), "--trace-logs", "--show-logs")
    with wire.manager(monkeypatch):
        assert args.function(args, policy_registry=PolicyRegistry((profile,))) == 0
    output = capsys.readouterr()
    assert "one\\n\\u001b[31m" in output.err and "\x1b" not in output.err
    assert json.loads(output.out)["status"] == "success"
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    logs = [row for row in rows if row["type"] == "mcp.log_received"]
    assert logs and all(row["data"] == {} and row["disclosure"]["reason"] == "unsupported_destination" for row in logs)
