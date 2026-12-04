import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
import traceback

import pytest
from anyio.from_thread import start_blocking_portal
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from eskit.clients import mcp_client, mcp_client_manager
from eskit.clients.mcp_client import MCPClient, MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager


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
            assert kwargs == {"mode": "auto", "read_timeout_seconds": 30.0, "cache": None}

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

        async def list_tools(self):
            assert self.loop is asyncio.get_running_loop()
            if state.barriers.get("request"):
                raise RuntimeError(SECRET)
            return TOOLS

        async def call_tool(self, name, arguments):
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
    client = MCPClient("https://a.example", headers=headers)
    headers["X-Test"] = "mutated"
    assert sdk.events == []
    with pytest.raises(MCPClientError, match="not connected"):
        client.list_tools()
    with pytest.raises(MCPClientError, match="not connected"):
        client.call_tool("echo")

    with client as connected:
        assert connected is client.connect()
        assert len(sdk.portal_threads) == 1
        assert sdk.headers == [{"X-Test": "original"}]
        assert client.list_tools() is TOOLS
        assert client.call_tool("echo", {"message": "hi"}).content[0].text == "hi"
        assert client.call_tool("echo").content[0].text == ""
        assert client.call_tool("fail") is TOOL_ERROR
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
    with MCPClientManager({"a": server("a"), "b": server("b")}) as manager:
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
        assert b is manager.connect("b")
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
