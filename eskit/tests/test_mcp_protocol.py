import asyncio
from datetime import datetime
import json
from threading import get_ident

import httpx2
import pytest

from eskit.cli import build_parser
from eskit.clients import mcp_protocol
from eskit.clients.mcp_protocol import JSONCapture, ObservedStream, ProtocolBudget, ProtocolCapture, SSECapture
from eskit.events.bus import EventBus
from eskit.events.registry import EventRegistry
from eskit.tests.test_cli_mcp import config_path
from eskit.tests.test_mcp_controlled_invocation import ARGS, ID
from experiments.mcp_protocol_probe import ProtocolWire


class Chunks(httpx2.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = 0
        self.iterations = 0

    async def __aiter__(self):
        self.iterations += 1
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed += 1


def test_sse_fragmentation_multiline_and_exact_forwarding():
    encoded = b': comment\r\nevent: message\r\ndata: {"jsonrpc":"2.0",\r\ndata: "id":3,"result":"caf\xc3\xa9"}\r\n\r\n'
    chunks = tuple(bytes([byte]) for byte in encoded)
    capture = ProtocolCapture(ProtocolBudget(), None)
    source = Chunks(*chunks)
    stream = ObservedStream(source, SSECapture(capture, {"request_id": 3}))

    async def run():
        assert tuple([chunk async for chunk in stream]) == chunks
        await stream.aclose()

    asyncio.run(run())
    rows, omitted = capture.drain(True)
    assert rows[0][1]["message"] == {"jsonrpc": "2.0", "id": 3, "result": "café"}
    assert len(rows) == 1 and not omitted
    assert source.closed == source.iterations == 1


def test_sse_oversize_resynchronizes_and_reports_incomplete(monkeypatch):
    monkeypatch.setattr(mcp_protocol, "MAX_MESSAGE_BYTES", 64)
    capture = ProtocolCapture(ProtocolBudget(), None)
    frame = b'data: {"jsonrpc":"2.0","method":"notifications/fixture"}\r\r'
    # A valid prefix followed by padding must never be presented as complete.
    chunk = frame[:-2] + b" " * 1000 + b"\r\r" + frame + b'data: {"jsonrpc":'
    source = Chunks(chunk, b'"2.0"}\n\n')
    stream = ObservedStream(source, SSECapture(capture, {}))

    async def interrupted():
        iterator = stream.__aiter__()
        assert await anext(iterator) == chunk
        await iterator.aclose()
        await stream.aclose()

    asyncio.run(interrupted())
    rows, omitted = capture.drain(True)
    assert [row[0] for row in rows] == ["notification"]
    assert omitted["reasons"] == {"oversized": 1, "incomplete": 1}
    assert omitted["dropped_count"] == 0 and omitted["unquantified_observations"] == 2
    assert source.closed == source.iterations == 1


def test_json_stream_validation_forwarding_and_local_limits(monkeypatch):
    capture = ProtocolCapture(ProtocolBudget(), None)
    source = Chunks(b'{"jsonrpc":"2.0",', b'"id":null,"error":{"code":-1,"message":"fixture"}}')
    stream = ObservedStream(source, JSONCapture(capture, {"status": 400, "request_id": 8, "tool_call": True}))

    async def run():
        assert tuple([chunk async for chunk in stream]) == source.chunks
        await stream.aclose()

    asyncio.run(run())
    rows, omitted = capture.drain(True)
    assert not omitted and rows[0][1]["message"]["id"] is None
    assert rows[0][1]["request_id"] == 8
    capture.message(b'{"jsonrpc":"2.0","id":1,"result":1e999}')
    capture.message(b'{"jsonrpc":"2.0","id":1,"result":1,"result":2}')
    monkeypatch.setattr(mcp_protocol, "_MAX_RECORDS", 1)
    for _ in range(2):
        capture.message(b'{"jsonrpc":"2.0","method":"fixture"}')
    omitted = capture.drain(True)[1]
    assert omitted["reasons"] == {"unrepresentable_message": 1, "invalid_json": 1, "queue_full": 1}
    assert omitted["dropped_count"] == 2 and omitted["unquantified_observations"] == 1
    capture.budget.remaining = 1
    capture.message(b'{"jsonrpc":"2.0","method":"fixture"}')
    omitted = capture.drain(True)[1]
    assert omitted["reasons"] == {"budget_exhausted": 1}
    assert omitted["dropped_count"] == 1 and omitted["unquantified_observations"] == 0
    capture.message(b'{"jsonrpc":"2.0","method":"fixture"}')
    omitted = capture.drain(True)[1]
    assert omitted["dropped_count"] == 0 and omitted["unquantified_observations"] == 1


def run_cli(path, *flags, bus=None, policies=None):
    args = build_parser().parse_args([
        "mcp", "call", ID, "echo", "--config", str(path), "--args", json.dumps(ARGS), "--json", *flags,
    ])
    return args.function(args, bus=bus, policy_registry=policies)


@pytest.mark.parametrize(("modern", "streaming"), [(True, False), (True, True), (False, True)])
def test_protocol_trace_observes_wire_fields_and_preserves_scope(tmp_path, monkeypatch, capsys, modern, streaming):
    wire = ProtocolWire(modern, streaming, "standard")
    path = config_path(tmp_path, pre_confirmed=["echo"], headers={"Authorization": "Bearer synthetic-secret"})
    trace = tmp_path / "protocol.jsonl"
    bus = EventBus()
    owner = get_ident()
    registry = EventRegistry()
    owned = []

    def receive(event):
        if registry.get_type(event.type_id).startswith("mcp.protocol."):
            assert get_ident() == owner
            owned.append(event)

    bus.subscribe(receive)
    with wire.manager(monkeypatch):
        assert run_cli(path, "--trace", "--trace-path", str(trace), "--trace-protocol",
                       "--progress", "--log-level", "info", bus=bus) == 0
    assert json.loads(capsys.readouterr().out)["execution"]["permitted_requests"] == len(wire.calls) == 1
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    assert "synthetic-secret" not in trace.read_text()
    assert len(owned) == sum(row["type"].startswith("mcp.protocol.") for row in rows)
    requests = [row["data"] for row in rows if row["type"] == "mcp.protocol.request"]
    methods = [row["message"]["method"] for row in requests]
    assert methods == (["server/discover", "tools/list", "tools/call"] if modern else
                       ["server/discover", "initialize", "tools/list", "tools/call"])
    call = requests[-1]
    assert call["boundary"] == "permit_to_send" and call["direction"] == "outbound"
    assert call["message"]["params"]["arguments"] == ARGS
    meta = call["message"]["params"]["_meta"]
    assert meta["progressToken"] == call["message"]["id"]
    assert meta.get("io.modelcontextprotocol/logLevel") == ("info" if modern else None)
    assert call["routing"]["MCP-Protocol-Version"] == ("2026-07-28" if modern else "2025-11-25")
    assert all(datetime.fromisoformat(data["observed_at"]).tzinfo for data in requests)
    response = next(row["data"] for row in rows if row["type"] == "mcp.protocol.response"
                    and row["data"]["call_id"] == call["call_id"] and call["call_id"] is not None)
    assert response["message"]["id"] == call["message"]["id"]
    assert response["connection_id"] == call["connection_id"]
    notices = [row["data"] for row in rows if row["type"] == "mcp.protocol.notification"
               and row["data"]["direction"] == "inbound"]
    assert bool(notices) == streaming
    if streaming:
        assert any(data["message"]["method"] == "notifications/message" for data in notices)
        assert all(data["call_id"] is None for data in notices)
    if not modern:
        assert any(data["channel"] == "session_stream" for data in notices)
    assert "logging/setLevel" not in wire.methods
    assert not any(row["type"] == "mcp.log_received" for row in rows)
    assert all(stream.closed for stream in wire.streams)


def test_protocol_disabled_and_requires_trace(tmp_path, monkeypatch, capsys):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    assert run_cli(path, "--trace-protocol") == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "trace_required_for_protocol"
    wire = ProtocolWire(True, False, "standard")
    trace = tmp_path / "ordinary.jsonl"

    def unavailable(*args):
        pytest.fail("Ordinary tracing built a protocol collector.")

    monkeypatch.setattr("eskit.clients.mcp_client.ProtocolCapture", unavailable)
    with wire.manager(monkeypatch):
        assert run_cli(path, "--trace", "--trace-path", str(trace)) == 0
    assert len(wire.calls) == 1
    assert not any(json.loads(line)["type"].startswith("mcp.protocol.") for line in trace.read_text().splitlines())


@pytest.mark.parametrize("case", ["error_null_id", "guard_rejection"])
def test_protocol_trace_preserves_raw_error_and_excludes_rejected_request(tmp_path, monkeypatch, capsys, case):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "error.jsonl"
    wire = ProtocolWire(True, False, case)

    async def reject(request):
        if request.headers.get("Mcp-Method") == "tools/call":
            body = json.loads(request.content)
            body["params"]["arguments"] = {"value": "rejected"}
            request._content = json.dumps(body).encode()

    with wire.manager(monkeypatch, mutate=reject if case == "guard_rejection" else None):
        assert run_cli(path, "--trace", "--trace-path", str(trace), "--trace-protocol") == 1
    output = json.loads(capsys.readouterr().out)
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    if case == "guard_rejection":
        assert output["execution"]["permitted_requests"] == 0 and not wire.calls
        assert not any(row["data"].get("message", {}).get("method") == "tools/call" for row in rows)
        assert '"rejected"' not in " ".join(json.dumps(row) for row in rows if row["type"].startswith("mcp.protocol."))
    else:
        assert output["execution"]["permitted_requests"] == 1
        error = next(row["data"] for row in rows if row["type"] == "mcp.protocol.response"
                     and row["data"]["http_status"] == 400)
        assert error["message"]["id"] is None and error["request_id"] == 3
        assert error["message"]["error"]["code"] == -32602


def test_trace_policy_controls_protocol_payload_independently(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry
    from eskit.processing import PassAction, PassResult

    def pass_result(data):
        return PassResult(PassAction.PASS)

    profile = PolicyProfile("cli_only", (SimpleNamespace(process=pass_result),),
                            frozenset({DisclosureDestination.CLI_RESULT}))
    path = config_path(tmp_path, pre_confirmed=["echo"], data_policy=profile.name)
    trace = tmp_path / "blocked.jsonl"
    wire = ProtocolWire(True, False, "standard")
    with wire.manager(monkeypatch):
        assert run_cli(path, "--trace", "--trace-path", str(trace), "--trace-protocol",
                       policies=PolicyRegistry((profile,))) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    protocol = [row for row in rows if row["type"].startswith("mcp.protocol.")]
    assert protocol and all(row["data"] == {} for row in protocol)
    assert {row["disclosure"]["reason"] for row in protocol} == {"unsupported_destination"}
    assert len(wire.calls) == 1


def test_stream_interruption_does_not_fabricate_final_response(tmp_path, monkeypatch):
    wire = ProtocolWire(True, True, "interrupt")
    path = config_path(tmp_path, pre_confirmed=["echo"])
    trace = tmp_path / "interrupted.jsonl"
    bus = EventBus()
    registry = EventRegistry()

    def interrupt(event):
        if registry.get_type(event.type_id) == "mcp.progress_received":
            raise KeyboardInterrupt

    bus.subscribe(interrupt)
    with wire.manager(monkeypatch), pytest.raises(KeyboardInterrupt):
        run_cli(path, "--trace", "--trace-path", str(trace), "--trace-protocol", "--progress", bus=bus)
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    assert any(row["type"] == "mcp.protocol.request" and row["data"]["message"]["method"] == "tools/call"
               for row in rows)
    assert not any(row["type"] == "tool.invocation_completed" or
                   (row["type"] == "mcp.protocol.response" and row["data"]["call_id"] is not None)
                   for row in rows)
    assert len(wire.calls) == 1 and all(stream.closed for stream in wire.streams)


def test_protocol_negotiation_retry_and_pagination(tmp_path, monkeypatch, capsys):
    path = config_path(tmp_path, pre_confirmed=["echo"])
    for case in ("retry", "pagination"):
        wire = ProtocolWire(True, False, case)
        trace = tmp_path / f"{case}.jsonl"
        # The mock transport and factory must be restored between cases.
        with monkeypatch.context() as patch, wire.manager(patch):
            patch.setattr("eskit.clients.mcp_client.sleep", lambda _: None)
            assert run_cli(path, "--trace", "--trace-path", str(trace), "--trace-protocol") == 0
        assert json.loads(capsys.readouterr().out)["execution"]["permitted_requests"] == 1
        rows = [json.loads(line) for line in trace.read_text().splitlines()]
        requests = [row["data"] for row in rows if row["type"] == "mcp.protocol.request"]
        if case == "retry":
            first, second = [data for data in requests if data["message"]["method"] == "server/discover"]
            assert first["connection_id"] != second["connection_id"]
            assert first["message"]["id"] == second["message"]["id"]
        else:
            first, second = [data["message"] for data in requests if data["message"]["method"] == "tools/list"]
            assert "cursor" not in first["params"] and second["params"]["cursor"] == "fixture-next"


def test_unsupported_bodies_are_not_counted_as_messages_or_read():
    capture = ProtocolCapture(ProtocolBudget(), None)
    source = Chunks(b"unread")
    request = httpx2.Request("POST", "https://fixture.invalid/mcp", content=b"{}")

    async def run():
        for headers in [
            {"Content-Type": "application/json; diagnostic=private", "Content-Encoding": "gzip"},
            {"Content-Type": "text/html"},
            *[{"Content-Type": "application/x-synthetic-secret"}] * 10,
        ]:
            response = httpx2.Response(502, request=request, headers=headers, stream=source)
            await capture.inbound(response)
            assert response.stream is source

    asyncio.run(run())
    rows, omitted = capture.drain(True)
    assert rows == [] and source.iterations == source.closed == 0
    assert omitted["dropped_count"] == 0 and omitted["unquantified_observations"] == 12
    assert omitted["reasons"] == {"unsupported_content_encoding": 1, "unsupported_content_type": 11}
    diagnostics = omitted["diagnostics"]
    assert len(diagnostics) == 8
    assert diagnostics[0] == {
        "direction": "inbound", "channel": "post", "stage": "body_capture", "http_status": 502,
        "reason": "unsupported_content_encoding", "content_type": "application/json", "content_encoding": "gzip",
    }
    assert diagnostics[1]["content_type"] == "text/html" and diagnostics[2]["content_type"] == "other"
    assert "synthetic-secret" not in repr(diagnostics) and "private" not in repr(diagnostics)
