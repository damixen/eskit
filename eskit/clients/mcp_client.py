"""Blocking Streamable HTTP client for a single synchronous owner."""

from collections.abc import Mapping
import errno
from inspect import Parameter, signature
import json
import logging
import socket
import ssl
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4
from contextlib import ExitStack, asynccontextmanager

import httpx2
from anyio import CancelScope, current_time, fail_after
from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from eskit.clients.http_observation import HTTPObservation
from eskit.clients.mcp_invocation import InvocationGuard, InvocationOutcome, _MODERN_VERSION
from eskit.clients.mcp_log import LogCollector
from eskit.clients.mcp_protocol import ProtocolBudget, ProtocolCapture
from eskit.data_policy import SourceKind, SourceRef
from eskit.error import ESKitError
from eskit.events.generated import EventEmitter


MCP_TRANSPORT = "streamable_http"
logger = logging.getLogger(__name__)
_SDK_MODE = "auto"
_RETRYABLE = {"connect_timeout", "connection_unavailable", "service_unavailable"}
_CLEANUP_SECONDS = 5.0
_TRANSIENT_ERRNOS = {errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT, errno.ENETUNREACH}


def mcp_server_origin(url: str) -> str | None:
    if type(url) is not str or any(char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        endpoint = urlsplit(url)
        host, port = endpoint.hostname, endpoint.port
    except ValueError:
        return None
    if endpoint.scheme not in {"http", "https"} or not host or port == 0 or any(char in host for char in "\\%"):
        return None
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    return f"{endpoint.scheme}://{authority}"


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
        server_id: str | None = None,
        collect_logs: bool = False,
        log_level: str | None = None,
        protocol_budget: ProtocolBudget | None = None,
        trace_network: bool = False,
    ):
        self._url = url
        self._server_id = server_id
        self._collect_logs = collect_logs or log_level is not None
        self._log_level = log_level
        self._trace_network = trace_network
        self._network = None
        self._protocol_budget = protocol_budget
        self._protocol = None
        self._logs = None
        self._events = None
        self._connection_id = None
        self._headers = dict(headers or {})
        self._guard = InvocationGuard(url, server_id, protected_values=self._headers.values())
        self._timeout = timeout
        self._borrowed_portal = portal
        self._portal = None
        self._client = None
        self._stack = None

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    @property
    def protocol_version(self) -> str:
        if self._client is None:
            raise MCPClientError("MCP client is not connected.")
        return self._client.protocol_version

    @property
    def supports_request_log_level(self) -> bool:
        return self.protocol_version == _MODERN_VERSION

    @asynccontextmanager
    async def _session(self, handshake_status: list[int]):
        negotiating = True
        guard = self._guard

        async def observe_response(response):
            if not negotiating:
                await guard.observe_response(response)
                return
            if response.request.method != "POST":
                return
            request = json.loads(response.request.content)
            if request.get("method") in {"initialize", "server/discover"}:
                handshake_status[:] = [response.status_code]

        hooks = {"request": [guard.check], "response": [observe_response]}
        transport_options = {}
        if (capture := self._protocol) is not None:
            async def observe_request(request):
                try:
                    await capture.outbound(request)
                except Exception:
                    capture.omit("observer_failure")

            async def observe_body(response):
                try:
                    await capture.inbound(response)
                except Exception:
                    capture.omit("observer_failure")

            def observe_payload(payload, context):
                try:
                    capture.inbound_sdk(
                        payload, context,
                        tool_call=context.channel == "post"
                        and guard.matches_permitted_call(context.initiating_request_id),
                    )
                except Exception:
                    capture.omit("observer_failure")

            hooks["request"].append(observe_request)
            parameter = signature(streamable_http_client).parameters.get("inbound_payload_observer")
            if parameter is not None and parameter.kind in (
                Parameter.KEYWORD_ONLY, Parameter.POSITIONAL_OR_KEYWORD,
            ):
                transport_options["inbound_payload_observer"] = observe_payload
                logger.debug("MCP inbound protocol observation: sdk")
            else:
                hooks["response"].append(observe_body)
                logger.debug("MCP inbound protocol observation: http")

        if (network := self._network) is not None:
            hooks["request"].append(network.request)
            hooks["response"].append(network.response)

        # Enter outside the SDK's task groups so the deadline can cancel teardown.
        with CancelScope() as teardown:
            async with httpx2.AsyncClient(
                headers=self._headers,
                timeout=httpx2.Timeout(self._timeout),
                follow_redirects=False,
                event_hooks=hooks,
            ) as http_client:
                transport = streamable_http_client(self._url, http_client=http_client, **transport_options)
                async with Client(
                    transport,
                    mode=_SDK_MODE,
                    read_timeout_seconds=self._timeout,
                    cache=None,
                    message_handler=guard.message,
                    **({"logging_callback": self._logs.receive} if self._logs is not None else {}),
                ) as client:
                    negotiating = False
                    guard.negotiating = False
                    try:
                        yield client
                    finally:
                        guard.closing = True
                        teardown.deadline = current_time() + _CLEANUP_SECONDS
        if teardown.cancel_called:
            raise MCPClientError("MCP client cleanup timed out.", reason="cleanup_timeout")

    def connect(self, *, events: EventEmitter | None = None, call_id: str | None = None):
        events = events if events is not None else EventEmitter()
        self._events = events
        sources = (SourceRef(SourceKind.MCP_SERVER, self._server_id),) if self._server_id is not None else ()
        settings = {
            "server_origin": mcp_server_origin(self._url),
            "server_url": self._url,
            "transport": MCP_TRANSPORT,
            "sdk_mode": _SDK_MODE,
            "timeout_seconds": self._timeout,
        }
        events.mcp_connection_started(
            server_id=self._server_id, call_id=call_id, sources=sources,
            connection_id=self._connection_id if self.is_connected else None, **settings,
        )
        started = monotonic()
        attempts = 0
        outcome = "interrupted"
        reason = None
        try:
            if self.is_connected:
                self._drain_observations(True)
                outcome = "already_connected"
                return self
            for attempts in (1, 2):
                self._connection_id = uuid4().hex
                self._network = HTTPObservation() if self._trace_network else None
                self._logs = LogCollector(monotonic()) if self._collect_logs else None
                self._protocol = (ProtocolCapture(self._protocol_budget, call_id)
                                  if self._protocol_budget is not None else None)
                try:
                    try:
                        self._connect_once()
                    finally:
                        if self.is_connected:
                            self._drain_observations(True)
                        else:
                            self._finish_observations(sys.exception())
                except MCPClientError as error:
                    if attempts == 2 or error.reason not in _RETRYABLE or getattr(error, "__notes__", ()):
                        outcome, reason = "failed", error.reason
                        raise
                    delay_ms = 1000
                    # A strict listener failure is outside the connection attempt.
                    outcome = None
                    events.mcp_connection_retry(
                        failed_attempt=attempts, reason=error.reason, delay_ms=delay_ms,
                        server_id=self._server_id, call_id=call_id, sources=sources, connection_id=self._connection_id,
                    )
                    outcome = "interrupted"
                except Exception:
                    outcome, reason = "failed", "unexpected_error"
                    raise
                else:
                    outcome = "connected"
                    return self
                sleep(delay_ms / 1000)
        finally:
            if outcome is not None:
                duration_ms = int((monotonic() - started) * 1000)
                server_info = getattr(self._client, "server_info", None)
                events.mcp_connection_completed(
                    outcome=outcome, reason=reason, is_connected=self.is_connected, attempts=attempts,
                    duration_ms=duration_ms,
                    protocol_version=getattr(self._client, "protocol_version", None),
                    server_name=getattr(server_info, "name", None), server_version=getattr(server_info, "version", None),
                    server_id=self._server_id, call_id=call_id, sources=sources,
                    connection_id=self._connection_id, **settings,
                )

    def _connect_once(self):
        self._guard = InvocationGuard(self._url, self._server_id, protected_values=self._headers.values())
        handshake_status: list[int] = []
        stack = ExitStack()
        try:
            portal = self._borrowed_portal
            if portal is None:
                portal = stack.enter_context(start_blocking_portal(backend="asyncio"))
            client = stack.enter_context(portal.wrap_async_context_manager(self._session(handshake_status)))
        except BaseException as primary:
            if isinstance(primary, Exception):
                self._observe_network_error(primary)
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
                return await self._guard.list_tools(self._client, cursor)
            with fail_after(timeout):
                return await self._guard.list_tools(self._client, cursor)

        try:
            return self._call("tool discovery", list_page)
        finally:
            self._drain_observations(True, primary=sys.exception())

    @property
    def catalog_token(self):
        return self._guard.catalog

    @property
    def catalog_notifications(self) -> int:
        return self._guard.notification_revision

    def prepare_invocation(self, registration, tool, arguments):
        return self._guard.prepare(self._client.protocol_version, registration, tool, arguments)

    def _drain_logs(self, final, *, primary=None):
        if self._logs is None or self._server_id is None:
            return
        identity = {
            "server_id": self._server_id, "connection_id": self._connection_id,
            "sources": (SourceRef(SourceKind.MCP_SERVER, self._server_id),),
        }
        try:
            for record in self._logs.drain(final=final):
                self._events.mcp_log_received(**identity, **record)
            if final:
                queue_full, oversized, invalid = self._logs.take_drops()
                if dropped := queue_full + oversized + invalid:
                    self._events.mcp_log_dropped(
                        **identity, dropped_count=dropped, queue_full=queue_full, oversized=oversized, invalid=invalid,
                    )
        except BaseException:
            if primary is None:
                raise
            primary.add_note("MCP log delivery failed during cleanup.")

    def _finish_logs(self, primary=None):
        if self._logs is not None:
            self._logs.close()
            try:
                self._drain_logs(True, primary=primary)
            finally:
                self._logs = None

    def _observe_network_error(self, error):
        if self._network is not None:
            for item in _exception_tree(error):
                if isinstance(item, httpx2.RequestError):
                    self._network.error(item)
                    break

    def _drain_network(self):
        if self._network is None or self._server_id is None:
            return
        identity = {
            "server_id": self._server_id, "connection_id": self._connection_id,
            "sources": (SourceRef(SourceKind.MCP_SERVER, self._server_id),),
        }
        handlers = {
            "request": self._events.mcp_network_request,
            "response": self._events.mcp_network_response,
            "error": self._events.mcp_network_error,
        }
        for kind, data in self._network.drain():
            try:
                handlers[kind](**identity, **data)
            except Exception:
                # Trace sinks must not change the outcome of the HTTP exchange.
                pass

    def _drain_observations(self, boundary, *, primary=None):
        self._drain_network()
        self._drain_logs(boundary, primary=primary)
        if self._protocol is None or self._server_id is None:
            return
        identity = {"server_id": self._server_id, "connection_id": self._connection_id,
                    "sources": (SourceRef(SourceKind.MCP_SERVER, self._server_id),)}
        handlers = {
            "request": self._events.mcp_protocol_request,
            "response": self._events.mcp_protocol_response,
            "notification": self._events.mcp_protocol_notification,
        }
        rows, omitted = self._protocol.drain(boundary)
        try:
            for kind, data in rows:
                handlers[kind](**identity, **data)
            if omitted:
                self._events.mcp_protocol_capture_omitted(
                    **identity, **omitted,
                )
        except BaseException:
            if primary is None:
                raise
            primary.add_note("MCP protocol event delivery failed during cleanup.")

    def _finish_observations(self, primary=None):
        try:
            self._finish_logs(primary)
        finally:
            self._drain_network()
            self._network = None
            if self._protocol is not None:
                self._protocol.close()
                try:
                    self._drain_observations(True, primary=primary if primary is not None else sys.exception())
                finally:
                    self._protocol = None

    def invoke_authorized(self, authorization, **progress_options) -> InvocationOutcome:
        if not self.is_connected:
            return InvocationOutcome("request_not_sent")
        if self._logs is not None or self._protocol is not None:
            progress_options.setdefault("invalidate", self.close)
            progress_options.update(drain_observations=self._drain_observations, log_level=self._log_level)
        try:
            return self._guard.invoke_blocking(self._portal, self._client, authorization, **progress_options)
        except Exception as error:
            self._observe_network_error(error)
            raise
        finally:
            self._drain_network()

    def _call(self, operation, call):
        if self._client is None:
            raise MCPClientError("MCP client is not connected.")
        try:
            return self._portal.call(call)
        except TimeoutError:
            reason = "listing_timeout" if operation == "tool discovery" else "request_timeout"
        except Exception as error:
            self._observe_network_error(error)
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
            try:
                stack.close()
            except Exception as error:
                self._observe_network_error(error)
                raise MCPClientError("MCP client cleanup failed.") from None
        finally:
            self._finish_observations(sys.exception())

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
