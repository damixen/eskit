import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
import traceback
from unittest.mock import Mock

import pytest
from anyio.from_thread import start_blocking_portal
from mcp.types import Tool as SDKTool
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from eskit.clients import mcp_client, mcp_client_manager
from eskit.clients.mcp_client import MCPClient, MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager
from eskit.events.generated import EventEmitter



SECRET = "sensitive-fixture-value"
TOOLS = ListToolsResult(tools=[Tool(name="echo", inputSchema={"type": "object"})])
TOOL_ERROR = CallToolResult(isError=True, content=[TextContent(type="text", text="tool error")])


@pytest.fixture
def sdk(monkeypatch):
    state = SimpleNamespace(events=[], headers=[], barriers={}, portal_threads=[])

    class HTTP:
        def __init__(self, **kwargs):
            state.headers.append(dict(kwargs["headers"]))
            assert kwargs["timeout"].connect == 30.0
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            if state.barriers.get("http"):
                raise RuntimeError(SECRET)
            self.owner = asyncio.current_task()
            state.events.append(("http-open", None))
            return self

        async def __aexit__(self, *exc):
            assert self.owner is asyncio.current_task()
            state.events.append(("http-close", None))

    def transport(url, *, http_client):
        if state.barriers.get("transport"):
            raise RuntimeError(SECRET)
        return url

    class Client:
        def __init__(self, url, **kwargs):
            self.url = url
            assert callable(kwargs.pop("message_handler"))
            assert kwargs == {"mode": "auto", "read_timeout_seconds": 30.0, "cache": None}
            self.protocol_version = "2025-11-25"
            self.server_info = SimpleNamespace(name="fixture server", version="1.2.3")
            self.session = self

        async def __aenter__(self):
            if self.url in state.barriers:
                raise state.barriers[self.url]
            self.owner = asyncio.current_task()
            self.loop = asyncio.get_running_loop()
            state.events.append(("client-open", self.url))
            return self

        async def __aexit__(self, *exc):
            assert self.owner is asyncio.current_task()
            state.events.append(("client-close", self.url))
            if state.barriers.get("cleanup") == self.url:
                raise RuntimeError(SECRET)

        async def list_tools(self, *, cursor=None):
            assert self.loop is asyncio.get_running_loop()
            state.events.append(("list-tools", self.url))
            if state.barriers.get("request"):
                raise RuntimeError(SECRET)
            return TOOLS

        async def send_request(self, request, _result_type):
            name, arguments = request.params.name, request.params.arguments
            assert self.loop is asyncio.get_running_loop()
            if name == "fail":
                return TOOL_ERROR
            return CallToolResult(
                content=[TextContent(type="text", text=(arguments or {}).get("message", ""))]
            )

    @contextmanager
    def portal(**kwargs):
        if state.barriers.get("portal"):
            raise RuntimeError(SECRET)
        from threading import current_thread

        with start_blocking_portal(**kwargs) as running:
            state.portal_threads.append(running.call(current_thread))
            state.events.append(("portal-open", None))
            try:
                yield running
            finally:
                state.events.append(("portal-close", None))

    monkeypatch.setattr(mcp_client.httpx2, "AsyncClient", HTTP)
    monkeypatch.setattr(mcp_client, "Client", Client)
    monkeypatch.setattr(mcp_client, "streamable_http_client", transport)
    monkeypatch.setattr(mcp_client, "start_blocking_portal", portal)
    monkeypatch.setattr(mcp_client_manager, "start_blocking_portal", portal)
    return state


def server(context, **kwargs):
    return {"url": f"https://{context}.example", "description": context, "context": context, **kwargs}


def assert_redacted(error, caplog):
    rendered = "".join(traceback.format_exception(error))
    assert SECRET not in rendered
    assert SECRET not in caplog.text


def test_standalone_reconnect_and_sdk_results(sdk, caplog):
    headers = {"X-Test": "original"}
    client = MCPClient("https://a.example", headers=headers, server_id="test")
    headers["X-Test"] = "mutated"
    assert sdk.events == []
    with pytest.raises(MCPClientError, match="not connected"):
        client.list_tools()
    assert client.invoke_authorized(None).reason == "request_not_sent"

    with client as connected:
        assert connected is client.connect()
        assert len(sdk.portal_threads) == 1
        assert sdk.headers == [{"X-Test": "original"}]
        assert client.list_tools() is TOOLS
        def invoke(name, arguments):
            tool = SDKTool(name=name, input_schema={"type": "object"})
            authorization = client.prepare_invocation(client.catalog_token, tool, arguments)
            return client.invoke_authorized(authorization).raw_result

        assert invoke("echo", {"message": "hi"}).content[0].text == "hi"
        assert invoke("echo", {}).content[0].text == ""
        assert invoke("fail", {}) is TOOL_ERROR
        sdk.barriers["request"] = True
        with pytest.raises(MCPClientError, match="discovery failed") as error:
            client.list_tools()
        assert_redacted(error.value, caplog)
        assert client.is_connected

    assert not client.is_connected
    assert not sdk.portal_threads[0].is_alive()
    client.close()
    assert client.connect() is client
    client.close()
    assert len(sdk.portal_threads) == 2
    assert all(not thread.is_alive() for thread in sdk.portal_threads)


@pytest.mark.parametrize("boundary", ["portal", "http", "transport", "https://a.example"])
def test_standalone_acquisition_is_transactional(sdk, caplog, boundary):
    sdk.barriers[boundary] = RuntimeError(SECRET)
    client = MCPClient("https://a.example")
    with pytest.raises(MCPClientError, match="initialization failed") as error:
        client.connect()
    assert_redacted(error.value, caplog)
    assert not client.is_connected
    assert sdk.events.count(("http-open", None)) == sdk.events.count(("http-close", None))
    assert all(not thread.is_alive() for thread in sdk.portal_threads)
    del sdk.barriers[boundary]
    with client:
        assert client.is_connected


def test_borrowed_portal_survives_close(sdk):
    with start_blocking_portal() as portal:
        with MCPClient("https://a.example", portal=portal) as client:
            assert client.list_tools() is TOOLS
        assert portal.call(lambda: "alive") == "alive"
        assert not sdk.portal_threads


def test_manager_shares_portal_and_recovers_after_failed_connection(sdk, caplog):
    events = Mock(spec=EventEmitter)
    with MCPClientManager({"a": server("a"), "b": server("b")}, events=events) as manager:
        assert not sdk.events
        a = manager.connect("a")
        sdk.barriers["https://b.example"] = RuntimeError(SECRET)
        with pytest.raises(MCPClientError, match="'b'.*initialization failed") as error:
            manager.connect("b")
        assert_redacted(error.value, caplog)
        with pytest.raises(MCPClientError, match="not connected"):
            manager.get("b")
        assert manager.get("a") is a
        assert a.list_tools() is TOOLS
        del sdk.barriers["https://b.example"]
        b = manager.connect("b")
        events.reset_mock()
        before = list(sdk.events)
        assert b is manager.connect("b")
        assert sdk.events == before
        assert [call[0] for call in events.method_calls] == ["mcp_connection_started", "mcp_connection_completed"]
        from eskit.data_policy import SourceKind, SourceRef

        identity = {"server_id": "b", "call_id": None, "sources": (SourceRef(SourceKind.MCP_SERVER, "b"),)}
        settings = {"server_origin": "https://b.example", "server_url": "https://b.example", "transport": "streamable_http",
                    "sdk_mode": "auto", "timeout_seconds": 30.0}
        events.mcp_connection_started.assert_called_once_with(**identity, **settings, connection_id=b._connection_id)
        completed = dict(events.mcp_connection_completed.call_args.kwargs)
        assert completed.pop("duration_ms") >= 0
        assert completed == {**identity, **settings, "attempts": 0, "outcome": "already_connected",
                             "reason": None, "is_connected": True, "protocol_version": "2025-11-25",
                             "server_name": "fixture server", "server_version": "1.2.3",
                             "connection_id": b._connection_id}
        manager.disconnect("a")
        manager.disconnect("a")
        assert b.list_tools() is TOOLS
        assert manager.connect("a") is not a
        assert len(sdk.portal_threads) == 1
    assert sdk.events[-5:] == [
        ("client-close", "https://a.example"),
        ("http-close", None),
        ("client-close", "https://b.example"),
        ("http-close", None),
        ("portal-close", None),
    ]
    assert not sdk.portal_threads[0].is_alive()
    assert events.mcp_cleanup_completed.call_args.kwargs["sources"] == ()
    manager.close()
    with manager:
        assert manager.connect("a").is_connected


def test_credentials_resolve_before_portal_start_and_on_reconnect(sdk, monkeypatch, caplog):
    headers = {"Auth": "Bearer ${MCP_FIRST}:${MCP_SECOND}", "Other": "literal"}
    config = {"a": server("a", headers=headers), "disabled": server("x", enabled=False)}
    monkeypatch.setenv("MCP_FIRST", SECRET)
    monkeypatch.delenv("MCP_SECOND", raising=False)

    with MCPClientManager(config) as manager:
        with pytest.raises(MCPClientError, match="Unknown MCP server"):
            manager.connect("unknown")
        with pytest.raises(MCPClientError, match="disabled"):
            manager.connect("disabled")
        with pytest.raises(MCPClientError, match="MCP_SECOND") as missing:
            manager.connect("a")
        assert_redacted(missing.value, caplog)
        monkeypatch.setenv("MCP_SECOND", "")
        with pytest.raises(MCPClientError, match="MCP_SECOND"):
            manager.connect("a")
        assert not sdk.events

        monkeypatch.setenv("MCP_SECOND", "${MCP_FIRST}")
        client = manager.connect("a")
        assert sdk.headers[-1] == {"Auth": f"Bearer {SECRET}:${{MCP_FIRST}}", "Other": "literal"}
        assert SECRET not in repr(client)
        manager.disconnect("a")
        monkeypatch.setenv("MCP_SECOND", "new")
        manager.connect("a")
        assert sdk.headers[-1]["Auth"] == f"Bearer {SECRET}:new"
        assert config["a"]["headers"]["Auth"] == "Bearer ${MCP_FIRST}:${MCP_SECOND}"


@pytest.mark.parametrize("body_error", [False, True])
def test_manager_finishes_cleanup_when_client_exit_fails(sdk, caplog, body_error):
    manager = MCPClientManager({"a": server("a"), "b": server("b")})
    sdk.barriers["cleanup"] = "https://b.example"
    expected = ValueError if body_error else MCPClientError

    with pytest.raises(expected) as error:
        with manager:
            a = manager.connect("a")
            b = manager.connect("b")
            if body_error:
                raise ValueError("application failure")

    assert_redacted(error.value, caplog)
    assert "MCP server 'b' cleanup failed." in error.value.__notes__
    assert not a.is_connected and not b.is_connected
    assert ("client-close", "https://a.example") in sdk.events
    assert sdk.events[-1] == ("portal-close", None)
    assert not sdk.portal_threads[0].is_alive()


def test_standalone_retains_body_exception_if_cleanup_also_fails(sdk, caplog):
    sdk.barriers["cleanup"] = "https://a.example"
    client = MCPClient("https://a.example")
    with pytest.raises(KeyboardInterrupt) as error:
        with client:
            raise KeyboardInterrupt
    assert_redacted(error.value, caplog)
    assert error.value.__notes__ == ["MCP client cleanup also failed."]
    assert not client.is_connected
    assert not sdk.portal_threads[0].is_alive()


def test_manager_can_retry_after_portal_start_fails(sdk, caplog):
    sdk.barriers["portal"] = True
    with MCPClientManager({"a": server("a")}) as manager:
        with pytest.raises(MCPClientError, match="'a'.*could not start") as error:
            manager.connect("a")
        assert_redacted(error.value, caplog)
        assert not sdk.events
        with pytest.raises(MCPClientError, match="not connected"):
            manager.get("a")
        del sdk.barriers["portal"]
        assert manager.connect("a").is_connected
    assert not sdk.portal_threads[0].is_alive()


def test_manager_closes_portal_after_first_connection_fails(sdk, caplog):
    sdk.barriers["https://a.example"] = RuntimeError(SECRET)
    with pytest.raises(MCPClientError, match="'a'.*initialization failed") as error:
        with MCPClientManager({"a": server("a")}) as manager:
            manager.connect("a")
    assert_redacted(error.value, caplog)
    assert sdk.events == [
        ("portal-open", None),
        ("http-open", None),
        ("http-close", None),
        ("portal-close", None),
    ]
    assert not sdk.portal_threads[0].is_alive()


def test_transient_connect_timeout_retries_after_cleanup(sdk, monkeypatch):
    url = "https://a.example"
    sdk.barriers[url] = mcp_client.httpx2.ConnectTimeout(SECRET)
    events = Mock(spec=EventEmitter)

    now = 0
    monkeypatch.setattr(mcp_client, "monotonic", lambda: now)

    def wait(delay):
        nonlocal now
        assert delay == 1
        now += delay
        assert sdk.events[-2:] == [("http-close", None), ("portal-close", None)]
        assert not sdk.portal_threads[0].is_alive()
        del sdk.barriers[url]

    monkeypatch.setattr(mcp_client, "sleep", wait)
    client = MCPClient(url)
    try:
        client.connect(events=events)
        assert client.is_connected
        assert [call[0] for call in events.method_calls] == [
            "mcp_connection_started", "mcp_connection_retry", "mcp_connection_completed",
        ]
        failed_id = events.mcp_connection_retry.call_args.kwargs["connection_id"]
        assert failed_id != client._connection_id
        events.mcp_connection_retry.assert_called_once_with(
            failed_attempt=1, connection_id=failed_id, reason="connect_timeout", delay_ms=1000, server_id=None, call_id=None, sources=(),
        )
        settings = {"server_origin": url, "server_url": url, "transport": "streamable_http", "sdk_mode": "auto", "timeout_seconds": 30.0}
        negotiated = {"protocol_version": "2025-11-25", "server_name": "fixture server", "server_version": "1.2.3"}
        events.mcp_connection_completed.assert_called_once_with(
            attempts=2, outcome="connected", reason=None, is_connected=True, duration_ms=1000,
            server_id=None, call_id=None, sources=(), connection_id=client._connection_id, **settings, **negotiated,
        )
        events.reset_mock()
        before = list(sdk.events)
        assert client.connect(events=events, call_id="reuse") is client
        assert sdk.events == before
        events.mcp_connection_started.assert_called_once_with(server_id=None, call_id="reuse", sources=(), connection_id=client._connection_id, **settings)
        events.mcp_connection_completed.assert_called_once_with(
            attempts=0, outcome="already_connected", reason=None, is_connected=True, duration_ms=0,
            server_id=None, call_id="reuse", sources=(), connection_id=client._connection_id, **settings, **negotiated,
        )
    finally:
        client.close()


@pytest.mark.parametrize("interrupted_during", ["setup", "backoff"])
def test_connection_interrupt_completes_only_attempts_entered(monkeypatch, interrupted_during):
    client = MCPClient("https://example.invalid")
    events = Mock(spec=EventEmitter)
    attempt = Mock(side_effect=(
        KeyboardInterrupt() if interrupted_during == "setup"
        else MCPClientError("fixture timeout", reason="connect_timeout")
    ))
    monkeypatch.setattr(client, "_connect_once", attempt)
    wait = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(mcp_client, "sleep", wait)
    with pytest.raises(KeyboardInterrupt):
        client.connect(events=events)
    attempt.assert_called_once()
    assert wait.call_count == events.mcp_connection_retry.call_count == (interrupted_during == "backoff")
    assert [call[0] for call in events.method_calls] == [
        "mcp_connection_started",
        *(["mcp_connection_retry"] if interrupted_during == "backoff" else []),
        "mcp_connection_completed",
    ]
    completed = events.mcp_connection_completed.call_args.kwargs
    assert completed["outcome"] == "interrupted" and completed["reason"] is None
    assert completed["attempts"] == 1 and completed["is_connected"] is False


@pytest.mark.parametrize(
    ("status", "expected_attempts", "reason"),
    [(401, 1, "authentication_rejected"), (403, 1, "authentication_rejected"),
     (503, 2, "service_unavailable")],
)
def test_real_sdk_classifies_http_handshake_failures(monkeypatch, status, expected_attempts, reason):
    import httpx2

    methods = []

    def respond(request):
        method = json.loads(request.content)["method"]
        methods.append(method)
        return httpx2.Response(status)

    async_client = httpx2.AsyncClient
    monkeypatch.setattr(httpx2, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx2.MockTransport(respond), **kwargs,
    ))
    monkeypatch.setattr(mcp_client, "sleep", Mock())
    events = Mock(spec=EventEmitter)
    client = MCPClient("https://example.invalid")
    with pytest.raises(MCPClientError) as error:
        client.connect(events=events)
    assert error.value.reason == reason
    assert not client.is_connected
    assert methods.count("server/discover") == expected_attempts
    events.mcp_connection_completed.assert_called_once()
    completed = events.mcp_connection_completed.call_args.kwargs
    assert (completed["outcome"], completed["reason"], completed["attempts"], completed["is_connected"]) == (
        "failed", reason, expected_attempts, False,
    )
    assert completed["protocol_version"] is completed["server_name"] is completed["server_version"] is None
    assert events.mcp_connection_retry.call_count == expected_attempts - 1


@pytest.mark.parametrize("mode", ["output", "provider", "failure", "interrupt", "native"])
def test_cli_mcp_startup_lifecycle_and_export_boundary(sdk, tmp_path, monkeypatch, caplog, mode):
    from eskit.ai import helper
    from eskit.cli import build_parser

    monkeypatch.chdir(tmp_path)
    config = {
        "mcp_servers": {
            "a": {
                **server("a", headers={"Authorization": "Bearer ${PHASE_2B_TOKEN}"}),
                "context": "telemetry",
            },
        },
    }
    config["mcp_servers"]["a"]["filter"] = {"include": ["echo", "missing-tool"]}
    (tmp_path / "config.json").write_text(json.dumps(config))
    monkeypatch.setenv("PHASE_2B_TOKEN", SECRET)
    agent = Mock()
    if mode == "failure":
        sdk.barriers["request"] = True
    elif mode == "interrupt":
        agent.side_effect = KeyboardInterrupt
    monkeypatch.setattr(helper, "run_agent", agent)
    command = [
        "ai", "Question" if mode != "output" else "", "--host", "test",
        "--config", "config.json", "--contexts", "cat",
        "--output-command-json", "ir.json", "--trace", "--trace-path", "trace.jsonl",
    ]
    if mode != "native":
        command.extend(["--mcp-contexts", "telemetry"])
    args = build_parser().parse_args(command)

    if mode == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            args.function(args)
    else:
        outcome = args.function(args)
        if mode == "failure":
            assert not outcome.success
        else:
            assert outcome == 0

    trace = (tmp_path / "trace.jsonl").read_text()
    assert SECRET not in trace
    assert "Authorization" not in trace
    events = [json.loads(line) for line in trace.splitlines()]
    types = [event["type"] for event in events]
    assert not set(types) & {
        "ai.connection_started", "ai.connection_completed",
        "ai.discovery_started", "ai.discovery_completed",
        "ai.mcp_session_ended", "ai.mcp_cleanup_completed",
    }
    if mode == "native":
        assert not sdk.portal_threads
        assert not any(name.startswith("mcp.") for name in types)
        agent.assert_called_once()
        return

    assert not sdk.portal_threads[0].is_alive()
    assert types[:5] == [
        "ai.context_activation_started", "ai.context_activation_completed",
        "ai.context_activation_started", "mcp.tool_discovery_started", "mcp.connection_started",
    ]
    assert "mcp.cleanup_completed" in types
    assert types.count("mcp.connection_completed") == 1
    assert types.count("mcp.tool_discovery_completed") == 1
    connection = next(event["data"] for event in events if event["type"] == "mcp.connection_completed")
    assert connection["server_origin"] == "https://a.example"
    assert connection["protocol_version"] == "2025-11-25"
    catalog = next(event["data"]["selected_tools"] for event in events if event["type"] == "mcp.tool_discovery_completed")

    if mode == "failure":
        assert catalog is None
        agent.assert_not_called()
        assert "ai.run_started" not in types
        assert not (tmp_path / "ir.json").exists()
        assert not (tmp_path / "tools.json").exists()
        assert "ai.error" in types
        return

    assert [tool["remote_tool_name"] for tool in catalog] == ["echo"]
    assert "did not return requested tools: ['missing-tool']" in caplog.text
    exported = json.loads((tmp_path / "tools.json").read_text())
    assert [tool["name"] for tool in exported] == [
        "cat", "mcp__a__echo", "ask_user", "wait_tool", "add_context",
    ]
    assert "mcp__a__echo" not in (tmp_path / "ir.json").read_text()
    if mode == "output":
        agent.assert_not_called()
        assert "ai.run_started" not in types
    else:
        agent.assert_called_once()
        assert types.index("ai.context_activation_completed") < types.index("ai.run_started")
        assert "mcp__a__echo" in trace
        assert ("mcp.session_ended" in types) == (mode == "interrupt")


def test_real_sdk_paginates_and_preserves_output_for_local_validation(monkeypatch):
    import httpx2

    cursors = []
    calls = []

    def respond(request):
        if request.method != "POST":
            return httpx2.Response(405)
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "server/discover":
            response = {"error": {"code": -32601, "message": "Method not found"}}
        elif method == "initialize":
            response = {"result": {
                "protocolVersion": payload["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }}
        elif method == "notifications/initialized":
            return httpx2.Response(202)
        elif method == "tools/list":
            cursor = (payload.get("params") or {}).get("cursor")
            cursors.append(cursor)
            response = {"result": {
                "tools": [{"name": "first" if cursor is None else "second",
                           "inputSchema": {"type": "object"},
                           "outputSchema": {"type": "object", "required": ["expected"]}}],
            }}
            if cursor is None:
                response["result"]["nextCursor"] = "opaque"
        elif method == "tools/call":
            calls.append(payload["params"]["name"])
            response = {"result": {
                "content": [{"type": "text", "text": "fixture output"}],
                "structuredContent": {"unexpected": True},
                "isError": len(calls) == 2,
            }}
        else:
            pytest.fail(f"Unexpected MCP method: {method}")
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], **response})

    async_client = httpx2.AsyncClient
    monkeypatch.setattr(httpx2, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx2.MockTransport(respond), **kwargs,
    ))
    with MCPClient("https://example.invalid", server_id="test") as client:
        first = client.list_tools(timeout=5)
        second = client.list_tools(cursor=first.next_cursor, timeout=5)
        for is_error in (False, True):
            authorization = client.prepare_invocation(client.catalog_token, first.tools[0], {})
            outcome = client.invoke_authorized(authorization)
            assert outcome.permitted_requests == 1
            assert outcome.raw_result.is_error is is_error
            assert outcome.raw_result.structured_content == {"unexpected": True}
    assert calls == ["first", "first"]
    assert [tool.name for tool in (*first.tools, *second.tools)] == ["first", "second"]
    assert cursors == [None, "opaque"]


def test_mcp_observer_uses_registered_server_provenance_for_trace(sdk, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from eskit.ai import helper
    from eskit.cli import build_parser
    from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
    from eskit.events.disclosure import EventDisclosure
    from eskit.processing import PassAction, PassResult

    seen = []

    def record(data):
        seen.append(data.get("server_id"))
        return PassResult(PassAction.MODIFY, {"outcome": "fixture"})

    registry = PolicyRegistry((PolicyProfile(
        "fixture", (SimpleNamespace(process=record),), frozenset({DisclosureDestination.TRACE}),
    ),))
    disclosure = EventDisclosure(
        registry=registry, selections={SourceRef(SourceKind.MCP_SERVER, "a"): "fixture"},
    )
    monkeypatch.setattr(helper, "run_agent", Mock())
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"mcp_servers": {"a": {**server("a"), "context": "telemetry"}}}))
    trace = tmp_path / "trace.jsonl"
    args = build_parser().parse_args([
        "ai", "Question", "--host", "test", "--config", str(config_path),
        "--mcp-contexts", "telemetry", "--trace", "--trace-path", str(trace),
    ])

    assert args.function(args, event_disclosure=disclosure) == 0
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    assert seen == ["a"] * 4 + [None]
    accepted = [record for record in records if "transformation" in record]
    assert len(accepted) == 5
    assert all(record["data"] == {"outcome": "fixture"} for record in accepted)
    aggregate = next(record for record in records if record["type"] == "mcp.cleanup_completed")
    assert aggregate["data"] == {"outcome": "fixture"}


def test_manager_owns_detached_server_configuration(sdk):
    config = {"a": server("a", headers={"Auth": "initial"}, filter={"include": ["original"]})}
    with MCPClientManager(config) as manager:
        first = manager.connect("a")
        config["a"]["url"] = "https://replacement.example"
        config["a"]["headers"]["Auth"] = "replacement"
        config["a"]["filter"]["include"].append("replacement")
        config["new"] = server("new")

        assert manager.connect("a") is first
        with pytest.raises(MCPClientError, match="Unknown MCP server"):
            manager.connect("new")
        manager.disconnect("a")
        assert manager.connect("a") is not first
        assert sdk.headers[-1] == {"Auth": "initial"}
        assert ("client-close", "https://replacement.example") not in sdk.events
        assert manager._server("a")["url"] == "https://a.example"
        assert manager._server("a")["filter"]["include"] == ["original"]


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_activation_failure_releases_only_new_connection(sdk, monkeypatch, cleanup_fails):
    from eskit.ai.context import ActivationStatus, ContextToolBuilder, NativeContextLoader
    from eskit.ai.mcp_context import MCPContextLoader

    servers = {name: server(name) for name in ("a", "b", "c")}
    with MCPClientManager(servers) as manager:
        a = manager.connect("a")
        c = manager.connect("c")
        builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [MCPContextLoader(servers, manager)])
        assert builder.add_context("a").status is ActivationStatus.LOADED
        active = builder.get_context()
        original_compile = builder._compile

        def reject_candidate(*args):
            from eskit.ai.context import ContextPreparationError

            if args[1].context_id in {"b", "c"}:
                raise ContextPreparationError("invalid_bindings", "Fixture compilation rejected the candidate.")
            return original_compile(*args)

        with monkeypatch.context() as patch:
            patch.setattr(builder, "_compile", reject_candidate)
            if cleanup_fails:
                patch.setitem(sdk.barriers, "cleanup", "https://b.example")
            rejected = builder.add_context("b")
            assert rejected.status is ActivationStatus.FAILED
            assert rejected.reason == "invalid_bindings"
            assert rejected.cleanup_failed is cleanup_fails
            assert builder.add_context("c").status is ActivationStatus.FAILED
            assert builder.get_context() is active
            assert manager.registered_client("b") is None
            assert manager.get("a") is a
            assert manager.get("c") is c

        before = list(sdk.events)
        a.close()
        assert builder.add_context("a", model_requested=True).status is ActivationStatus.ALREADY_ACTIVE
        assert sdk.events[len(before):] == [("client-close", "https://a.example"), ("http-close", None)]
        assert builder.add_context("b").status is ActivationStatus.LOADED


@pytest.mark.parametrize("tolerant", [False, True])
def test_startup_context_failure_policy(sdk, tmp_path, monkeypatch, caplog, tolerant):
    from eskit.ai import helper
    from eskit.cli import build_parser

    config = tmp_path / "config.json"
    config.write_text(json.dumps({"mcp_servers": {
        **{name: server(name) for name in ("a", "b", "c")},
        "disabled": {**server("disabled"), "enabled": False},
    }}))
    sdk.barriers["https://b.example"] = RuntimeError(SECRET)
    run = Mock()
    monkeypatch.setattr(helper, "run_agent", run)
    args = build_parser().parse_args([
        "ai", "Question", "--config", str(config), "--host", "test",
        "--contexts", "snapshot", "cat", "cat",
        "--mcp-contexts", "c", "disabled", "cat", "b", "a", "unknown",
        *(["--ignore-context-errors"] if tolerant else []),
    ])
    result = args.function(args)
    opened = [value for action, value in sdk.events if action == "client-open"]
    if tolerant:
        assert result == 0
        assert opened == ["https://a.example", "https://c.example"]
        run.assert_called_once()
        kwargs = run.call_args.kwargs
        assert kwargs["context_builder"].get_context().active_contexts == {"cat", "snapshot", "a", "c"}
        summary = kwargs["options"]["startup_context_activation"]
        assert summary["status"] == "partial_success"
        assert summary["loaded_contexts"] == ["cat", "snapshot", "a", "c"]
        assert [item["reason"] for item in summary["failed_contexts"]] == [
            "initialization_failed", "wrong_context_type", "disabled_context",
        ]
        assert summary["unknown_contexts"] == [{"context": "unknown", "reason": "unknown_context"}]
        assert SECRET not in json.dumps(summary)
    else:
        assert not result.success
        assert opened == ["https://a.example"]
        run.assert_not_called()
    assert "initialization_failed" in caplog.text
    assert SECRET not in caplog.text
    assert all(not thread.is_alive() for thread in sdk.portal_threads)


def test_dynamic_context_uses_session_manager_and_keeps_provider_filter(sdk, tmp_path, monkeypatch):
    from eskit.ai import helper
    from eskit.ai.response import LLMResponse, ToolCall
    from eskit.cli import build_parser

    config = tmp_path / "config.json"
    config.write_text(json.dumps({"mcp_servers": {
        name: server(name) for name in ("a", "b")
    }}))
    sdk.barriers["https://b.example"] = RuntimeError(SECRET)
    calls = [
        ToolCall(id="one", name="add_context", arguments={"contexts": ["a", "b", "cat", "a"]}),
        ToolCall(id="two", name="add_context", arguments={"contexts": ["a"]}),
    ]
    replies = []
    rounds = []

    def ask(**kwargs):
        rounds.append((list(kwargs["options"]["active_contexts"]), list(sdk.events)))
        assert any(tool.name.startswith("mcp__") for tool in kwargs["tools"]) is bool(rounds[:-1])
        if calls:
            return LLMResponse("", [calls.pop(0)])
        return LLMResponse("done")

    def collect(_messages, _response, results):
        replies.extend(json.loads(result) for _, result in results)

    monkeypatch.setattr(helper, "ask", ask)
    monkeypatch.setitem(helper.MESSAGE_HANDLERS, "qwen3:4b", collect)
    args = build_parser().parse_args(["ai", "Question", "--config", str(config), "--host", "test", "--model", "qwen3:4b"])
    assert args.function(args) == 0
    assert rounds[0] == ([], [])
    assert rounds[1][0] == ["a", "cat"]
    assert rounds[1] == rounds[2]
    assert sdk.events.count(("list-tools", "https://a.example")) == 1
    assert replies[0]["status"] == "partial_success"
    assert replies[0]["loaded_contexts"] == ["a", "cat"]
    assert replies[0]["failed_contexts"][0]["reason"] == "initialization_failed"
    assert replies[1] == {"status": "success", "loaded_contexts": [], "already_active_contexts": ["a"]}
    assert SECRET not in json.dumps(replies)
    assert all(not thread.is_alive() for thread in sdk.portal_threads)


@pytest.mark.parametrize("interrupt", [False, True])
def test_activation_commit_boundary_controls_connection_rollback(sdk, monkeypatch, interrupt):
    from eskit.ai.context import ContextToolBuilder, NativeContextLoader
    from eskit.ai.mcp_context import MCPContextLoader

    def observe(event, data):
        if event == "context_activation_completed" and data["outcome"] == "loaded":
            raise RuntimeError("subscriber failed after publication")

    servers = {"a": server("a")}
    with MCPClientManager(servers) as manager:
        builder = ContextToolBuilder(
            NativeContextLoader({"commands": {}}), [MCPContextLoader(servers, manager)], observe=observe,
        )
        compiled = builder.get_context()
        if interrupt:
            with monkeypatch.context() as patch:
                patch.setattr(builder, "_compile", Mock(side_effect=KeyboardInterrupt))
                with pytest.raises(KeyboardInterrupt):
                    builder.add_context("a")
            assert manager.registered_client("a") is None
            assert builder.get_context() is compiled
        else:
            with pytest.raises(RuntimeError, match="after publication"):
                builder.add_context("a")
            assert manager.get("a").is_connected
            assert builder.get_context().active_contexts == {"a"}
