"""Standalone experiment for synchronous MCP clients sharing an AnyIO portal.
Requires the same MCP 2.3 / httpx2 environment as the earlier experiment.
"""
import os
from contextlib import ExitStack, asynccontextmanager

import httpx2
from anyio.from_thread import start_blocking_portal
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


class MCPClient:
    def __init__(self, url, headers=None, timeout=30.0, *, portal=None):
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        self._borrowed_portal = portal
        self._portal = None
        self._client = None
        self._stack = None

    @property
    def is_connected(self):
        return self._client is not None

    @asynccontextmanager
    async def _session(self):
        async with httpx2.AsyncClient(
            headers=self.headers,
            timeout=httpx2.Timeout(self.timeout),
            follow_redirects=False,
        ) as http_client:
            transport = streamable_http_client(self.url, http_client=http_client)
            async with Client(transport, mode="auto",
                              read_timeout_seconds=self.timeout, cache=None) as client:
                yield client

    def connect(self):
        if self.is_connected:
            return self
        with ExitStack() as stack:
            portal = self._borrowed_portal
            if portal is None:
                portal = stack.enter_context(start_blocking_portal(backend="asyncio"))
            client = stack.enter_context(portal.wrap_async_context_manager(self._session()))
            self._stack = stack.pop_all()
            self._portal = portal
            self._client = client
        return self

    def _require_connected(self):
        if not self.is_connected:
            raise RuntimeError("MCP client is not connected")

    def list_tools(self):
        self._require_connected()
        return self._portal.call(self._client.list_tools)

    def call_tool(self, name, arguments=None):
        self._require_connected()
        return self._portal.call(self._client.call_tool, name, arguments)

    def close(self):
        self.__exit__(None, None, None)

    def __enter__(self):
        return self.connect()

    def __exit__(self, exc_type, exc, tb):
        stack = self._stack
        self._stack = self._client = self._portal = None
        if stack is not None:
            return stack.__exit__(exc_type, exc, tb)
        return False


class MCPClientManager:
    """Single synchronous owner; not intended for concurrent callers."""
    def __init__(self, servers):
        self.servers = servers
        self._clients = {}
        self._portal = None
        self._stack = ExitStack()

    def connect(self, server_id):
        existing = self._clients.get(server_id)
        if existing is not None and existing.is_connected:
            return existing
        config = self.servers[server_id]
        if self._portal is None:
            self._portal = self._stack.enter_context(start_blocking_portal(backend="asyncio"))
        client = MCPClient(**config, portal=self._portal)
        client.connect()
        self._stack.callback(client.close)
        self._clients[server_id] = client
        return client

    def get(self, server_id):
        client = self._clients[server_id]
        client._require_connected()
        return client

    def disconnect(self, server_id):
        client = self._clients.pop(server_id)
        client.close()

    def close(self):
        try:
            self._stack.close()
        finally:
            self._clients.clear()
            self._portal = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def echo(client, message):
    result = client.call_tool("echo", {"message": message})
    assert not result.is_error, "Remote echo returned an error"
    print("Echo OK:", message)


def main():
    url = os.environ["MCP_URL"]
    token = os.environ.get("MCP_AUTH_TOKEN")
    headers = {"X-Require-Whisk-Auth": token} if token else {}
    config = {"url": url, "headers": headers}

    print("1. Standalone context manager")
    with MCPClient(**config) as client:
        echo(client, "standalone context")
    assert not client.is_connected

    print("2. Explicit lifecycle")
    client = MCPClient(**config)
    assert not client.is_connected
    try:
        client.list_tools()
    except RuntimeError:
        pass
    else:
        raise AssertionError("Disconnected call unexpectedly succeeded")
    try:
        assert client.connect() is client
        assert client.connect() is client
        echo(client, "explicit lifecycle")
    finally:
        client.close()
        client.close()
    assert not client.is_connected

    print("3. Shared portal and client reuse")
    manager = MCPClientManager({"honeypot_a": config, "honeypot_b": config})
    assert manager._portal is None
    with manager:
        a = manager.connect("honeypot_a")
        b = manager.connect("honeypot_b")
        assert a is not b
        assert a._portal is b._portal is manager._portal
        assert manager.connect("honeypot_a") is a
        assert manager.get("honeypot_a") is a
        for label, client in (("a", a), ("b", b)):
            tools = client.list_tools()
            print(label, "tools:", [tool.name for tool in tools.tools])
            echo(client, label)
        manager.disconnect("honeypot_a")
        assert not a.is_connected
        echo(b, "b survives a disconnect")
        a2 = manager.connect("honeypot_a")
        assert a2 is not a and a2._portal is b._portal
        echo(a2, "a reconnected")
    assert not b.is_connected and not a2.is_connected
    assert manager._portal is None
    manager.close()

    print("4. Exception cleanup")
    class ExpectedError(Exception):
        pass
    try:
        with manager:
            c = manager.connect("honeypot_a")
            raise ExpectedError()
    except ExpectedError:
        pass
    assert not c.is_connected and manager._portal is None
    print("All experiment checks passed")


if __name__ == "__main__":
    main()
