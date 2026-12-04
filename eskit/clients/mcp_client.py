"""Blocking Streamable HTTP client for a single synchronous owner."""

from collections.abc import Mapping
from contextlib import ExitStack, asynccontextmanager

import httpx2
from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from eskit.error import ESKitError


class MCPClientError(ESKitError):
    """An MCP lifecycle or request failure with a safe public message."""


class MCPClient:
    def __init__(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        *,
        portal: BlockingPortal | None = None,
    ):
        self._url = url
        self._headers = dict(headers or {})
        self._timeout = timeout
        self._borrowed_portal = portal
        self._portal = None
        self._client = None
        self._stack = None

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    @asynccontextmanager
    async def _session(self):
        async with httpx2.AsyncClient(
            headers=self._headers,
            timeout=httpx2.Timeout(self._timeout),
            follow_redirects=False,
        ) as http_client:
            transport = streamable_http_client(self._url, http_client=http_client)
            async with Client(
                transport,
                mode="auto",
                read_timeout_seconds=self._timeout,
                cache=None,
            ) as client:
                yield client

    def connect(self):
        if self.is_connected:
            return self

        stack = ExitStack()
        try:
            portal = self._borrowed_portal
            if portal is None:
                portal = stack.enter_context(start_blocking_portal(backend="asyncio"))
            client = stack.enter_context(portal.wrap_async_context_manager(self._session()))
        except BaseException as primary:
            cleanup_failed = False
            try:
                # An owned portal cancels unfinished tasks on exceptional exit.
                stack.__exit__(type(primary), primary, primary.__traceback__)
            except BaseException:
                cleanup_failed = True
            if not isinstance(primary, Exception):
                if cleanup_failed:
                    primary.add_note("MCP cleanup also failed after interrupted setup.")
                raise
        else:
            self._stack = stack.pop_all()
            self._portal = portal
            self._client = client
            return self

        error = MCPClientError("MCP connection initialization failed.")
        if cleanup_failed:
            error.add_note("MCP cleanup also failed after unsuccessful setup.")
        raise error from None

    def list_tools(self):
        return self._call("tool discovery", "list_tools")

    def call_tool(self, name: str, arguments: dict | None = None):
        return self._call("tool call", "call_tool", name, arguments)

    def _call(self, operation, method, *args):
        if self._client is None:
            raise MCPClientError("MCP client is not connected.")
        try:
            return self._portal.call(getattr(self._client, method), *args)
        except Exception:
            pass
        raise MCPClientError(f"MCP {operation} failed.") from None

    def close(self):
        stack = self._stack
        self._stack = self._client = self._portal = None
        if stack is None:
            return
        try:
            stack.close()
        except Exception:
            pass
        else:
            return
        raise MCPClientError("MCP client cleanup failed.") from None

    def __enter__(self):
        return self.connect()

    def __exit__(self, exc_type, exc, traceback):
        if exc is None:
            self.close()
        else:
            try:
                self.close()
            except BaseException:
                exc.add_note("MCP client cleanup also failed.")
        return False
