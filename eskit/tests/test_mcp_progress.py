import asyncio
import json
from threading import Event, get_ident
from time import monotonic

import httpx2
import pytest

from eskit.ai.mcp_execution import MCPExecutionStatus, execute_mcp_tool
from eskit.cli import build_parser
from eskit.clients import mcp_invocation
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_progress import ProgressCollector
from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter
from eskit.events.registry import EventRegistry
from eskit.processing import PassAction, PassResult
from eskit.tests.test_cli_mcp import config_path
from eskit.tests.test_mcp_controlled_invocation import ARGS, ID, NAME, Wire, register


def frame(message):
    return ("data: " + json.dumps({"jsonrpc": "2.0", **message}) + "\n\n").encode()


class ProgressStream(httpx2.AsyncByteStream):
    def __init__(self, reply, token, gate, closed, *, final=True):
        self.reply, self.token, self.gate, self.closed, self.final = reply, token, gate, closed, final

    async def __aiter__(self):
        for token, progress, message in [
            ("stale-fixture", 99, None),
            (self.token, 0, "x" * 4097),
            (self.token, 1, "fixture progress"),
            (self.token, 2, None),
        ]:
            yield frame({"method": "notifications/progress", "params": {
                "progressToken": token, "progress": progress, "message": message,
            }})
        while not self.gate.is_set():
            await asyncio.sleep(0.001)
        if self.final:
            yield frame(self.reply)

    async def aclose(self):
        self.closed.set()


class ProgressWire(Wire):
    def __init__(self, modern=True):
        super().__init__(modern=modern)
        self.gate = Event()
        self.closed = Event()

    async def respond(self, request):
        response = await super().respond(request)
        if request.method == "POST":
            payload = json.loads(request.content)
            token = payload.get("params", {}).get("_meta", {}).get("progressToken")
            if payload["method"] == "tools/call" and token is not None:
                assert token == payload["id"]
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=ProgressStream(
                    response.json(), token, self.gate, self.closed,
                ))
        return response


def invoke(context, servers, manager, bus, *, enabled=True, isolated=False):
    return execute_mcp_tool(
        context, servers, manager, NAME, ARGS, confirm=lambda _: True,
        progress=enabled, events=EventEmitter(bus, isolate_listener_errors=isolated),
    )


@pytest.mark.parametrize("modern", [True, False])
def test_progress_wire_parity_owner_thread_and_final_drain(monkeypatch, modern):
    wire = ProgressWire(modern)
    bus = EventBus()
    registry = EventRegistry()
    owner = get_ident()
    seen = []

    def listener(event):
        assert get_ident() == owner
        name = registry.get_type(event.type_id)
        if name == "mcp.progress_received":
            assert event.sources == (SourceRef(SourceKind.MCP_SERVER, ID),)
            if event.data["progress"] == 2:
                wire.gate.set()
        seen.append((name, event))

    bus.subscribe(listener)
    with wire.manager(monkeypatch) as (manager, servers):
        context = register(manager, servers)
        assert invoke(context, servers, manager, bus, enabled=False).status is MCPExecutionStatus.SUCCESS
        assert not any(name.startswith("mcp.progress_") for name, _ in seen)
        seen.clear()
        for _ in range(2):
            wire.gate.clear()
            result = invoke(context, servers, manager, bus)
            assert result.status is MCPExecutionStatus.SUCCESS and result.permitted_requests == 1

    disabled, first, second = (dict(params) for params, _ in wire.calls)
    baseline_meta = disabled.pop("_meta", {})
    for params in (first, second):
        meta = params.pop("_meta")
        assert type(meta.pop("progressToken")) is int
        assert meta == baseline_meta and params == disabled == {"name": "echo", "arguments": ARGS}
    assert wire.methods.count("tools/call") == 3 and wire.closed.is_set()
    events = [event for name, event in seen if name == "mcp.progress_received"]
    assert [event.data["progress"] for event in events] == [1.0, 2.0, 1.0, 2.0]
    assert events[0].data["total"] is None and events[1].data["message"] is None
    assert all(event.data["receipt_offset_ms"] >= 0 for event in events)
    completions = [event for name, event in seen if name == "tool.invocation_completed"]
    assert len({event.data["call_id"] for event in completions}) == 2
    for complete in completions:
        related = [(name, event) for name, event in seen if event.data["call_id"] == complete.data["call_id"]]
        assert [name for name, _ in related] == [
            "tool.invocation_started", "tool.confirmation_started", "tool.confirmation_completed",
            "mcp.progress_received", "mcp.progress_received", "mcp.progress_dropped", "tool.invocation_completed",
        ]
        assert related[-2][1].data["oversized"] == related[-2][1].data["dropped_count"] == 1


def test_collector_bounds_cutoff_and_detached_records():
    collector = ProgressCollector(monotonic())

    async def fill():
        await collector.receive(float("nan"), None, None)
        await collector.receive(1.0, None, "\ud800")
        await collector.receive(1.0, None, "é" * 2049)
        for number in range(130):
            await collector.receive(float(number), 130.0, None)
        collector.close()
        await collector.receive(1000.0, None, None)
        await collector.receive(float("nan"), None, None)

    asyncio.run(fill())
    batches = list(iter(collector.drain, []))
    assert [len(batch) for batch in batches] == [16] * 8
    assert [record.progress for batch in batches for record in batch] == list(range(128))
    assert (collector.queue_full, collector.oversized, collector.invalid) == (2, 1, 2)


@pytest.mark.parametrize("modern", [True, False])
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, RuntimeError])
def test_interruption_retires_scope_and_closes_actual_stream(monkeypatch, modern, error_type):
    wire = ProgressWire(modern)
    bus = EventBus()
    registry = EventRegistry()
    names = []
    primary = error_type("fixture listener failure")

    def interrupt(event):
        name = registry.get_type(event.type_id)
        names.append(name)
        if name == "mcp.progress_received":
            raise primary

    bus.subscribe(interrupt)
    with wire.manager(monkeypatch) as (manager, servers):
        context = register(manager, servers)
        guard = manager.get(ID)._guard
        original = guard.invoke
        retired = []

        async def record_scope(sdk, auth, state, **options):
            try:
                return await original(sdk, auth, state, **options)
            finally:
                retired.append((state.active, mcp_invocation._SCOPE.get(), state.permitted))

        monkeypatch.setattr(guard, "invoke", record_scope)
        with pytest.raises(error_type) as caught:
            invoke(context, servers, manager, bus)
        assert caught.value is primary
        assert wire.closed.is_set()
        with pytest.raises(MCPClientError, match="not connected"):
            manager.get(ID)
        assert guard.invalidated
        assert retired == [(False, None, 1)]
    assert wire.methods.count("tools/call") == 1
    assert "tool.invocation_completed" not in names


def test_standalone_progress_trace_policy(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    seen = []

    def apply(data):
        if type(data) is dict and "receipt_offset_ms" in data:
            seen.append(data["message"])
            if data["progress"] == 2:
                wire.gate.set()
            return PassResult(PassAction.MODIFY, {**data, "message": None})
        return PassResult(PassAction.PASS)

    profile = PolicyProfile("progress_fixture", (SimpleNamespace(process=apply),),
                            frozenset({DisclosureDestination.TRACE, DisclosureDestination.CLI_RESULT}))
    path = config_path(tmp_path, pre_confirmed=["echo"], data_policy=profile.name)
    trace = tmp_path / "trace.jsonl"
    args = build_parser().parse_args([
        "mcp", "call", ID, "echo", "--args", json.dumps(ARGS), "--config", str(path),
        "--progress", "--trace", "--trace-path", str(trace), "--json",
    ])
    wire = ProgressWire()
    with wire.manager(monkeypatch):
        assert args.function(args, policy_registry=PolicyRegistry((profile,))) == 0
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    progress_events = [row for row in rows if row["type"] == "mcp.progress_received"]
    assert seen == ["fixture progress", None]
    assert all(row["data"]["message"] is None for row in progress_events)
    assert rows.index(progress_events[-1]) < next(i for i, row in enumerate(rows) if row["type"] == "tool.invocation_completed")
    output = capsys.readouterr()
    assert "MCP progress:" not in output.err
    payload = json.loads(output.out)
    assert payload["status"] == "success" and "progress" not in payload
    assert payload["execution"]["permitted_requests"] == len(wire.calls) == 1


def test_progress_standalone_listener_isolation(monkeypatch):
    wire = ProgressWire()
    bus = EventBus()
    registry = EventRegistry()

    def fail(event):
        if registry.get_type(event.type_id) == "mcp.progress_received":
            if event.data["progress"] == 2:
                wire.gate.set()
            raise RuntimeError("fixture isolated listener")

    bus.subscribe(fail)
    with wire.manager(monkeypatch) as (manager, servers):
        context = register(manager, servers)
        result = invoke(context, servers, manager, bus, isolated=True)
        assert result.status is MCPExecutionStatus.SUCCESS and result.permitted_requests == 1


@pytest.mark.parametrize("case", ["success", "remote_error"])
def test_json_response_with_progress_opt_in_keeps_outcome(monkeypatch, case):
    wire = Wire(case=case)
    bus = EventBus()
    events = []
    bus.subscribe(events.append)
    with wire.manager(monkeypatch) as (manager, servers):
        result = invoke(register(manager, servers), servers, manager, bus)
    assert result.status.value == case and result.permitted_requests == 1
    assert not any(EventRegistry().get_type(event.type_id).startswith("mcp.progress_") for event in events)


def test_enabled_request_timeout_preserves_classification(monkeypatch):
    wire = Wire(case="timeout")
    with wire.manager(monkeypatch) as (manager, servers):
        result = invoke(register(manager, servers), servers, manager, EventBus())
    assert result.status is MCPExecutionStatus.INVOCATION_FAILED
    assert result.reason == "request_timeout" and result.permitted_requests == len(wire.calls) == 1


@pytest.mark.parametrize("as_json", [False, True])
def test_progress_renders_without_trace_and_escapes_message(tmp_path, monkeypatch, capsys, as_json):
    from types import SimpleNamespace

    wire = ProgressWire()

    def release(data):
        if type(data) is dict and data.get("progress") == 2:
            wire.gate.set()
        if type(data) is dict and data.get("message"):
            return PassResult(PassAction.MODIFY, {**data, "message": "first\n\x1b[31m", "total": 2.0})
        return PassResult(PassAction.PASS)

    profile = PolicyProfile("operator_progress", (SimpleNamespace(process=release),),
                            frozenset({DisclosureDestination.CLI_TRANSCRIPT, DisclosureDestination.CLI_RESULT}))
    path = config_path(tmp_path, pre_confirmed=["echo"], data_policy=profile.name)
    parsed = build_parser().parse_args([
        "mcp", "call", ID, "echo", "--args", json.dumps(ARGS), "--config", str(path), "--progress",
        *(["--json"] if as_json else []),
    ])
    with wire.manager(monkeypatch):
        assert parsed.function(parsed, policy_registry=PolicyRegistry((profile,))) == 0
    output = capsys.readouterr()
    stream = output.err if as_json else output.out
    assert stream.splitlines()[:3] == [
        "MCP progress: 1.0 / 2.0 — first\\n\\u001b[31m",
        "MCP progress: 2.0",
        "MCP progress: 1 updates dropped",
    ]
    if as_json:
        payload = json.loads(output.out)
        assert payload["status"] == "success" and "progress" not in payload
    else:
        assert "MCP execution success" in stream.splitlines()[3:]
        assert output.err == ""
    assert len(wire.calls) == 1


def test_progress_and_trace_share_bus_and_listener_is_removed(tmp_path, monkeypatch, capsys):
    wire = ProgressWire()
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "progress.jsonl"
    parsed = build_parser().parse_args([
        "mcp", "call", ID, "echo", "--args", json.dumps(ARGS), "--config", str(path),
        "--progress", "--trace", "--trace-path", str(trace), "--json",
    ])
    registry = EventRegistry()
    bus = EventBus()
    during = []

    def observe(event):
        name = registry.get_type(event.type_id)
        if name == "mcp.progress_received" and event.data["progress"] == 2:
            wire.gate.set()
        if name == "tool.invocation_completed":
            during.append(capsys.readouterr())

    bus.subscribe(observe)
    with wire.manager(monkeypatch):
        assert parsed.function(parsed, bus=bus) == 0
    assert len(during) == 1 and during[0].out == ""
    assert "MCP progress: 1.0 — fixture progress" in during[0].err
    assert json.loads(capsys.readouterr().out)["status"] == "success"
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    progress_rows = [row for row in rows if row["type"] == "mcp.progress_received"]
    assert len(progress_rows) == 2 and all(row["flow_id"] == bus.flow_id for row in progress_rows)
    EventEmitter(bus).mcp_progress_received(
        server_id=ID, tool_name="echo", call_id="later", progress=3.0, receipt_offset_ms=0,
    )
    assert capsys.readouterr() == ("", "")
    assert len(trace.read_text().splitlines()) == len(rows)
    assert len(wire.calls) == 1


def test_default_and_trace_only_do_not_display_or_request_progress(tmp_path, monkeypatch, capsys):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "trace.jsonl"
    wire = ProgressWire()
    with wire.manager(monkeypatch):
        for flags in ([], ["--trace", "--trace-path", str(trace)]):
            parsed = build_parser().parse_args([
                "mcp", "call", ID, "echo", "--args", json.dumps(ARGS), "--config", str(path), *flags,
            ])
            assert parsed.function(parsed) == 0
            output = capsys.readouterr()
            assert "MCP progress:" not in output.out + output.err
    assert len(wire.calls) == 2
    assert all("progressToken" not in params.get("_meta", {}) for params, _ in wire.calls)
    assert not any(json.loads(line)["type"].startswith("mcp.progress_") for line in trace.read_text().splitlines())
