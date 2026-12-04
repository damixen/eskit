"""Blocking Streamable HTTP client for a single synchronous owner."""

from collections.abc import Callable, Mapping
import errno
import json
import socket
import ssl
from time import monotonic, sleep
from contextlib import ExitStack, asynccontextmanager

import httpx2
from anyio import fail_after
from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from eskit.error import ESKitError


MCPObserver = Callable[[str, dict], None]
_RETRYABLE = {"connect_timeout", "connection_unavailable", "service_unavailable"}
_TRANSIENT_ERRNOS = {errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT, errno.ENETUNREACH}


class MCPClientError(ESKitError):
    """An MCP lifecycle or request failure with a safe public message."""

    def __init__(self, message: str, *, reason: str = "mcp_error"):
        super().__init__(message)
        self.reason = reason


def _exception_tree(error: BaseException):
    pending = [error]
    visited = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        chained = current.__cause__ or current.__context__
        if chained is not None:
            pending.append(chained)


def _connection_reason(error: Exception, status: int | None) -> str:
    if status in {401, 403}:
        return "authentication_rejected"
    errors = tuple(_exception_tree(error))
    if status == 503 and any(isinstance(item, (MCPError, httpx2.HTTPStatusError)) for item in errors):
        return "service_unavailable"
    if status is not None and status >= 400 and status not in {400, 404, 405}:
        return "http_rejected"

    if any(isinstance(item, ssl.SSLError) for item in errors):
        return "tls_error"
    if any(isinstance(item, httpx2.ConnectTimeout) for item in errors):
        return "connect_timeout"
    if any(
        isinstance(item, OSError)
        and item.errno in (_TRANSIENT_ERRNOS | {socket.EAI_AGAIN})
        for item in errors
    ):
        return "connection_unavailable"
    return "initialization_failed"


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
    async def _session(self, handshake_status: list[int]):
        negotiating = True

        async def observe_response(response):
            if not negotiating or response.request.method != "POST":
                return
            request = json.loads(response.request.content)
            if request.get("method") in {"initialize", "server/discover"}:
                handshake_status[:] = [response.status_code]

        async with httpx2.AsyncClient(
            headers=self._headers,
            timeout=httpx2.Timeout(self._timeout),
            follow_redirects=False,
            event_hooks={"response": [observe_response]},
        ) as http_client:
            transport = streamable_http_client(self._url, http_client=http_client)
            async with Client(
                transport,
                mode="auto",
                read_timeout_seconds=self._timeout,
                cache=None,
            ) as client:
                negotiating = False
                yield client

    def connect(self, *, observe: MCPObserver | None = None):
        if self.is_connected:
            return self
        for attempt in (1, 2):
            started = monotonic()
            if observe:
                observe("mcp.connection_started", {"attempt": attempt})
            reason = "interrupted"
            try:
                self._connect_once()
                reason = "connected"
                return self
            except MCPClientError as error:
                reason = error.reason
                if attempt == 2 or reason not in _RETRYABLE or getattr(error, "__notes__", ()):
                    raise
            except Exception:
                reason = "unexpected_error"
                raise
            finally:
                if observe:
                    observe("mcp.connection_completed", {
                        "attempt": attempt,
                        "outcome": reason,
                        "duration_ms": int((monotonic() - started) * 1000),
                    })
            sleep(1.0)

    def _connect_once(self):
        handshake_status: list[int] = []
        stack = ExitStack()
        try:
            portal = self._borrowed_portal
            if portal is None:
                portal = stack.enter_context(start_blocking_portal(backend="asyncio"))
            client = stack.enter_context(portal.wrap_async_context_manager(self._session(handshake_status)))
        except BaseException as primary:
            cleanup_failed = False
            try:
                # An owned portal cancels unfinished tasks on exceptional exit.
                stack.__exit__(type(primary), primary, primary.__traceback__)
            except BaseException:
                cleanup_failed = True
            if not isinstance(primary, Exception) or any(
                isinstance(error, (AssertionError, AttributeError, NameError, TypeError))
                for error in _exception_tree(primary)
            ):
                if cleanup_failed:
                    primary.add_note("MCP cleanup also failed after interrupted setup.")
                raise
            reason = _connection_reason(primary, handshake_status[-1] if handshake_status else None)
        else:
            self._stack = stack.pop_all()
            self._portal = portal
            self._client = client
            return self

        error = MCPClientError(f"MCP connection initialization failed (reason: {reason}).", reason=reason)
        if cleanup_failed:
            error.add_note("MCP cleanup also failed after unsuccessful setup.")
        raise error from None

    def list_tools(self, *, cursor: str | None = None, timeout: float | None = None):
        async def list_page():
            if timeout is None:
                return await self._client.list_tools(cursor=cursor)
            with fail_after(timeout):
                return await self._client.list_tools(cursor=cursor)

        return self._call("tool discovery", list_page)

    def call_tool(self, name: str, arguments: dict | None = None):
        return self._call("tool call", lambda: self._client.call_tool(name, arguments))

    def _call(self, operation, call):
        if self._client is None:
            raise MCPClientError("MCP client is not connected.")
        try:
            return self._portal.call(call)
        except TimeoutError:
            reason = "listing_timeout" if operation == "tool discovery" else "request_timeout"
        except Exception as error:
            if any(
                isinstance(item, (AssertionError, AttributeError, NameError, TypeError))
                for item in _exception_tree(error)
            ):
                raise
            reason = "discovery_failed" if operation == "tool discovery" else "request_failed"
        raise MCPClientError(f"MCP {operation} failed.", reason=reason) from None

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
