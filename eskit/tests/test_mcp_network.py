import asyncio
import gzip
from inspect import signature
import json
from threading import get_ident

import httpx2
import pytest

from eskit.cli import build_parser
from eskit.clients import mcp_client
from eskit.clients.http_observation import HTTPObservation
from eskit.events.bus import EventBus
from eskit.events.registry import EventRegistry
from eskit.tests.test_cli_mcp import config_path
from eskit.tests.test_mcp_protocol import Chunks, run_cli
from experiments.mcp_protocol_probe import ProtocolWire


@pytest.mark.parametrize("flags", [(), ("--trace-network",), ("--trace-protocol",),
                                    ("--trace-network", "--trace-protocol")])
@pytest.mark.parametrize("sse", [False, True])
def test_mcp_network_and_protocol_independent(tmp_path, monkeypatch, capsys, flags, sse):
    class Wire(ProtocolWire):
        async def respond(self, request):
            response = await super().respond(request)
            if request.headers.get("Mcp-Method") == "tools/call":
                body = response.content
                media = "application/json"
                if sse:
                    body = b"data: " + body + b"\n\n"
                    media = "text/event-stream"
                stream = Chunks(gzip.compress(body))
                self.streams.append(stream)
                return httpx2.Response(200, stream=stream, headers={
                    "CONTENT-Encoding": "gzip", "Content-Type": media, "Set-Cookie": "network-cookie-marker",
                })
            return response

    wire = Wire(True, False, "standard")
    path = config_path(tmp_path, pre_confirmed=["echo"], headers={"Authorization": "Bearer network-auth-marker"})
    trace = tmp_path / "trace.jsonl"
    owner, registry, bus = get_ident(), EventRegistry(), EventBus()
    threads = []

    def listen(event):
        if registry.get_type(event.type_id).startswith("mcp.network."):
            threads.append(get_ident())

    bus.subscribe(listen)
    with wire.manager(monkeypatch):
        assert run_cli(path, "--trace", "--trace-path", str(trace), *flags, bus=bus) == 0
    assert json.loads(capsys.readouterr().out)["execution"]["permitted_requests"] == len(wire.calls) == 1
    assert wire.streams[-1].iterations == wire.streams[-1].closed == 1
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    network = [row for row in rows if row["type"].startswith("mcp.network.")]
    protocol = [row for row in rows if row["type"].startswith("mcp.protocol.")]
    assert bool(network) == ("--trace-network" in flags)
    assert bool(protocol) == ("--trace-protocol" in flags)
    if network:
        requests = {r["data"]["exchange_id"]: r["data"] for r in network if r["type"].endswith(".request")}
        responses = {r["data"]["exchange_id"]: r["data"] for r in network if r["type"].endswith(".response")}
        assert len(requests) == len(responses) == 3
        assert len(network) == 6 and threads == [owner] * 6
        assert requests.keys() == responses.keys()
        assert all(r["http_status"] == 200 and r["elapsed_ms"] >= 0 for r in responses.values())
        assert any(r["headers"].get("content-encoding") == "gzip" for r in responses.values())
        assert not any("network-auth-marker" in repr(r) or "network-cookie-marker" in repr(r) for r in network)
    if protocol:
        patched = "inbound_payload_observer" in signature(mcp_client.streamable_http_client).parameters
        assert any(r["type"] == "mcp.protocol.capture_omitted"
                   and "unsupported_content_encoding" in r["data"]["reasons"] for r in protocol) is not patched


def test_network_observes_headers_only_and_sanitizes_url():
    async def run():
        observer = HTTPObservation()
        request = httpx2.Request("POST", "https://user:password@example.test/path?secret=value#fragment",
                                 stream=Chunks(b"request"), headers={
                                     "aCCept": "application/json", "X-Api-Key": "excluded",
                                     "MCP-Session-Id": "excluded",
                                 })
        stream = Chunks(b"response")
        response = httpx2.Response(418, request=request, stream=stream,
                                   headers={"Content-Length": "8", "Proxy-Authorization": "excluded"})
        await observer.request(request)
        await observer.response(response)
        sent, received = (row for _, row in observer.drain())
        assert sent["url"] == "https://example.test/path"
        assert sent["headers"] == {"accept": "application/json"}
        assert received["headers"] == {"content-length": "8"} and received["http_status"] == 418
        assert received["exchange_id"] == sent["exchange_id"]
        assert response.stream is stream and stream.iterations == stream.closed == 0
        assert request.stream.iterations == request.stream.closed == 0
        await observer.request(request)
        observer.error(httpx2.ConnectTimeout("private message", request=request))
        (kind, sent), (error_kind, error) = observer.drain()
        assert (kind, error_kind) == ("request", "error")
        assert error == {"exchange_id": sent["exchange_id"], "elapsed_ms": error["elapsed_ms"],
                         "error_type": "timeout"}
        assert error["elapsed_ms"] >= 0

    asyncio.run(run())


def test_network_observer_failures_do_not_change_cli_outcome(tmp_path, monkeypatch):
    def fail(*args):
        raise ValueError("observer failure fixture")

    monkeypatch.setattr(HTTPObservation, "_record", fail)
    wire = ProtocolWire(True, False, "standard")
    with wire.manager(monkeypatch):
        assert run_cli(config_path(tmp_path, pre_confirmed=["echo"]), "--trace", "--trace-network",
                       "--trace-path", str(tmp_path / "trace.jsonl")) == 0
    assert len(wire.calls) == 1


def test_network_cli_flags(tmp_path, capsys):
    path = config_path(tmp_path)
    assert run_cli(path, "--trace-network") == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "trace_required_for_network"
    with pytest.raises(SystemExit):
        build_parser().parse_args(["mcp", "list", "--trace-network"])
    args = build_parser().parse_args(["ai", "fixture prompt", "--trace", "--trace-network", "--trace-protocol"])
    assert args.trace and args.trace_network and args.trace_protocol


def test_ai_trace_uses_network_for_mcp_context_activation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from eskit import cli

    wire = ProtocolWire(True, False, "standard")
    path = config_path(tmp_path)
    config = json.loads(path.read_text())
    monkeypatch.setattr(cli, "load_command_context", lambda *a, **kw: SimpleNamespace(config=config))
    monkeypatch.setattr(cli, "_run_ai_session", lambda *a, **kw: "synthetic")
    trace = tmp_path / "ai.jsonl"
    args = build_parser().parse_args([
        "ai", "fixture prompt", "--trace", "--trace-network", "--trace-path", str(trace),
        "--mcp-contexts", "telemetry",
    ])
    with wire.manager(monkeypatch):
        assert cli.cmd_ai(args) == "synthetic"
    names = [json.loads(line)["type"] for line in trace.read_text().splitlines()]
    assert names.count("mcp.network.request") == names.count("mcp.network.response") == 2
    assert not any(name.startswith("mcp.protocol.") for name in names)


def test_status_network_trace_uses_shared_output_defaults(tmp_path, monkeypatch):
    trace = tmp_path / "status.jsonl"
    args = build_parser().parse_args([
        "mcp", "status", "fixture", "--config", str(config_path(tmp_path)),
        "--trace", "--trace-network", "--trace-path", str(trace),
    ])
    assert args.json is False
    wire = ProtocolWire(True, False, "standard")
    with wire.manager(monkeypatch):
        assert args.function(args) == 0
    events = [json.loads(line)["type"] for line in trace.read_text().splitlines()]
    assert events.count("mcp.network.request") == events.count("mcp.network.response") == 1


def test_network_headers_use_sensitive_disclosure(tmp_path, monkeypatch):
    wire = ProtocolWire(True, False, "standard")
    path = config_path(tmp_path, data_policy="sensitive", pre_confirmed=["echo"],
                       headers={"Accept": "application/json"})
    trace = tmp_path / "sensitive.jsonl"
    with wire.manager(monkeypatch):
        assert run_cli(path, "--trace", "--trace-network", "--trace-path", str(trace)) == 0
    requests = [row["data"] for line in trace.read_text().splitlines()
                if (row := json.loads(line))["type"] == "mcp.network.request"]
    assert requests and all(row["headers"]["accept"] == "[REDACTED]" for row in requests)


@pytest.mark.parametrize(("flags", "restrictive"), [
    ((), False),
    (("--trace-network",), False),
    (("--trace-protocol",), False),
    (("--trace-network", "--trace-protocol"), False),
    (("--trace-network", "--trace-protocol"), True),
])
def test_ai_session_routes_internal_calls_over_dynamic_connection(tmp_path, monkeypatch, flags, restrictive):
    from eskit import cli
    from eskit.ai import helper
    from eskit.ai.response import ToolCall
    from eskit.tests.test_mcp_controlled_invocation import ID, Wire

    wire = Wire()
    path = config_path(
        tmp_path, pre_confirmed=["echo"], **({"data_policy": "sensitive"} if restrictive else {}),
    )
    trace = tmp_path / "ai-route.jsonl"

    def synthetic_agent(*, context_builder, executor, events, options, **kwargs):
        tools = context_builder.get_context().provider_tools
        assert not wire.clients
        activation = executor(ToolCall("activation", "add_context", {"contexts": ["telemetry"]}),
                              tools, events, context_builder, options)
        assert json.loads(activation)["loaded_contexts"] == ["telemetry"]
        snapshot = context_builder.get_context()
        alias, = snapshot.bindings
        assert alias not in {tool.name for tool in snapshot.provider_tools}
        for index in range(2):
            call = ToolCall(str(index), alias, {"value": "synthetic-argument"})
            response = json.loads(executor.keywords["canonical_executor"](call, events, context_builder, options))
            outcome = response["value"]
            assert response["success"] and outcome["execution_status"] == "success"
            assert outcome["permitted_requests"] == 1 and outcome["source"]["server_id"] == ID
            assert outcome["admission_status"] == ("withheld" if restrictive else "admitted")
            assert ("result" in outcome) is not restrictive
            assert not wire.clients[0].is_closed
        forged = executor(call, snapshot.provider_tools, events, context_builder, options)
        assert json.loads(forged)["code"] == "INVALID_ARGUMENT"

    monkeypatch.setattr(helper, "run_agent", synthetic_agent)
    args = build_parser().parse_args([
        "ai", "synthetic", "--config", str(path), "--host", "test",
        "--trace", "--trace-path", str(trace), *flags,
    ])
    with wire.manager(monkeypatch):
        assert cli.cmd_ai(args) == 0

    assert len(wire.clients) == wire.methods.count("tools/list") == 1
    assert len(wire.calls) == 2 and wire.clients[0].is_closed
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    names = [row["type"] for row in rows]
    assert names.count("tool.call_started") == names.count("tool.call_completed") == 2
    assert names.count("tool.invocation_started") == names.count("tool.invocation_completed") == 2
    processing = [row["data"] for row in rows if row["type"] == "tool.processing_completed"]
    assert [(row["stage"], row["destination"]) for row in processing] == [
        ("post_invocation", None), ("pre_disclosure", "provider"),
    ] * 2
    for call_id in {row["call_id"] for row in processing}:
        assert [row["type"] for row in rows if row["data"].get("call_id") == call_id and row["type"].startswith("tool.")] == [
            "tool.call_started", "tool.invocation_started", "tool.invocation_completed",
            "tool.processing_started", "tool.processing_completed",
            "tool.processing_started", "tool.processing_completed", "tool.call_completed",
        ]
    assert any(name.startswith("mcp.network.") for name in names) == ("--trace-network" in flags)
    assert any(name.startswith("mcp.protocol.") for name in names) == ("--trace-protocol" in flags)
