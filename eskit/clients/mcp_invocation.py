"""SDK framing and the final HTTP request check for controlled MCP invocation."""

from concurrent.futures import wait
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from threading import Event
from uuid import uuid4

import httpx2
from mcp import types
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import (
    encode_header_value,
    find_invalid_x_mcp_header,
    mcp_param_headers,
    x_mcp_header_map,
)
from pydantic import TypeAdapter, ValidationError

from eskit.clients.mcp_error_diagnostics import (
    DiagnosticStream, ExternalError, ResponseCapture, ResponseDiagnostic,
)


_MODERN_VERSION = "2026-07-28"
_LEGACY_VERSIONS = {"2025-11-25", "2025-06-18", "2025-03-26"}
_RESULT = TypeAdapter(types.CallToolResult | types.InputRequiredResult)
_DISCOVERY = ContextVar("mcp_discovery", default=None)
_SCOPE = ContextVar("mcp_invocation", default=None)


@dataclass(frozen=True)
class CatalogToken:
    generation: str
    revision: int


@dataclass(frozen=True)
class InvocationAuthorization:
    server_id: str
    catalog: CatalogToken
    tool_name: str
    protocol: str
    destination: str = field(repr=False)
    arguments_json: str = field(repr=False)
    parameter_headers: tuple[tuple[str, str], ...] = field(repr=False)
    invocation_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class InvocationOutcome:
    reason: str | None = None
    permitted_requests: int = 0
    raw_result: types.CallToolResult | None = field(default=None, repr=False)
    guard_rejected: bool = False
    external_error: ExternalError | None = field(default=None, repr=False)
    diagnostic: ResponseDiagnostic | None = field(default=None, repr=False)


class AuthorizationError(ValueError):
    pass


class GuardViolation(RuntimeError):
    pass


@dataclass
class _Accounting:
    guard: "InvocationGuard"
    authorization: InvocationAuthorization
    permitted: int = 0
    violation: str | None = None
    active: bool = True
    request: httpx2.Request | None = field(default=None, repr=False)
    request_id: int | str | None = None
    response: ResponseCapture | None = field(default=None, repr=False)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


class InvocationGuard:
    def __init__(self, destination: str, server_id: str | None, *, protected_values=()):
        self.destination = str(httpx2.URL(destination))
        self.server_id = server_id
        self._protected_values = protected_values
        self.generation = uuid4().hex
        self.revision = 0
        self.notification_revision = 0
        self.invalidated = False
        self._consumed: set[str] = set()
        self.negotiating = True
        self.closing = False
        self.initialized_pending = False

    @property
    def catalog(self) -> CatalogToken:
        return CatalogToken(self.generation, self.revision)

    async def message(self, incoming):
        root = getattr(incoming, "root", incoming)
        if getattr(root, "method", None) == "notifications/tools/list_changed":
            self.notification_revision += 1
            self.revision += 1

    async def list_tools(self, sdk, cursor):
        self.revision += 1
        token = _DISCOVERY.set(self)
        try:
            return await sdk.list_tools(cursor=cursor)
        finally:
            _DISCOVERY.reset(token)

    def prepare(self, protocol, catalog, tool, arguments) -> InvocationAuthorization:
        if self.invalidated or catalog != self.catalog or self.server_id is None:
            raise AuthorizationError("stale_registration")
        if protocol != _MODERN_VERSION and protocol not in _LEGACY_VERSIONS:
            raise AuthorizationError("unsupported_protocol")
        if find_invalid_x_mcp_header(tool.input_schema):
            raise AuthorizationError("unsupported_header_mapping")
        mapping = x_mcp_header_map(tool.input_schema)
        if mapping and protocol != _MODERN_VERSION:
            raise AuthorizationError("unsupported_header_mapping")
        try:
            arguments_json = _canonical(arguments)
            headers = mcp_param_headers(mapping, json.loads(arguments_json))
        except (ValueError, UnicodeError, RecursionError):
            raise AuthorizationError("unsupported_request_encoding") from None
        return InvocationAuthorization(
            self.server_id, catalog, tool.name, protocol, self.destination,
            arguments_json, tuple(sorted((key.lower(), value) for key, value in headers.items())),
        )

    def _reject(self, state, reason):
        self.invalidated = True
        if state is not None and state.guard is self:
            state.violation = reason
        raise GuardViolation(reason)

    async def check(self, request):
        state = _SCOPE.get()
        if str(request.url) != self.destination:
            self._reject(state, "destination_mismatch")
        if state is None and request.method in {"GET", "DELETE"}:
            session_ids = request.headers.get_list("MCP-Session-Id")
            if len(session_ids) != 1 or not session_ids[0]:
                self._reject(state, "unsupported_lifecycle_request")
            if request.method == "DELETE" and self.closing:
                return
            if request.method == "GET" and not self.closing and not self.invalidated:
                if "text/event-stream" in request.headers.get("accept", ""):
                    return
            self._reject(state, "unsupported_lifecycle_request")
        if request.method != "POST":
            self._reject(state, "http_method_mismatch")
        try:
            payload = json.loads(request.content, object_pairs_hook=_unique_object)
            method = payload["method"]
            params = payload.get("params", {})
            if (
                payload.get("jsonrpc") != "2.0" or not isinstance(method, str)
                or not isinstance(params, dict)
                or not set(payload) <= {"jsonrpc", "id", "method", "params"}
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, httpx2.RequestNotRead):
            self._reject(state, "invalid_request_body")
        if state is None:
            if self.negotiating and method in {"server/discover", "initialize"}:
                self.initialized_pending |= method == "initialize"
                return
            if method == "tools/list" and _DISCOVERY.get() is self and not self.invalidated:
                return
            # Legacy initialized notification may be queued before negotiation returns.
            if method == "notifications/initialized" and self.initialized_pending and not self.invalidated:
                self.initialized_pending = False
                return
            self._reject(state, "unscoped_request")
        auth = state.authorization
        if (
            state.guard is not self or not state.active or self.invalidated
            or auth.catalog != self.catalog or auth.server_id != self.server_id
            or auth.destination != self.destination
        ):
            self._reject(state, "stale_registration")
        if method != "tools/call":
            self._reject(state, "unexpected_scoped_request")
        if state.permitted:
            self._reject(state, "request_budget_exceeded")
        if type(payload.get("id")) not in (int, str) or set(params) - {"name", "arguments", "_meta"}:
            self._reject(state, "unsupported_call_fields")
        if params.get("name") != auth.tool_name:
            self._reject(state, "tool_name_mismatch")
        try:
            matches = isinstance(params.get("arguments"), dict) and _canonical(params["arguments"]) == auth.arguments_json
        except (ValueError, RecursionError):
            matches = False
        if not matches:
            self._reject(state, "arguments_mismatch")
        for key, expected in (
            ("Mcp-Method", "tools/call"), ("Mcp-Name", encode_header_value(auth.tool_name)),
            ("MCP-Protocol-Version", auth.protocol),
        ):
            actual = request.headers.get_list(key)
            if auth.protocol != _MODERN_VERSION and key != "MCP-Protocol-Version" and not actual:
                continue
            if actual != [expected]:
                self._reject(state, "routing_header_mismatch")
        parameters = tuple(sorted(
            (name.lower(), value) for name, value in request.headers.multi_items()
            if name.lower().startswith("mcp-param-")
        ))
        if parameters != auth.parameter_headers:
            self._reject(state, "parameter_header_mismatch")
        state.permitted += 1
        state.request = request
        state.request_id = payload["id"]

    def matches_permitted_call(self, request_id: int | str | None) -> bool:
        state = _SCOPE.get()
        return (
            state is not None and state.guard is self and state.active
            and not state.violation and not self.invalidated
            and state.permitted == 1 and state.request is not None
            and type(request_id) in (int, str)
            and type(request_id) is type(state.request_id) and request_id == state.request_id
        )

    async def observe_response(self, response):
        state = _SCOPE.get()
        if (
            state is None or state.guard is not self or not state.active
            or state.violation or response.request is not state.request
        ):
            return
        try:
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            encoding = response.headers.get("content-encoding", "identity").strip().lower()
            if content_type != "application/json":
                note = "SSE body omitted" if content_type == "text/event-stream" else "non-JSON body omitted"
            elif encoding not in {"", "identity"}:
                note = "encoded body omitted"
            else:
                note = "JSON"
            state.response = capture = ResponseCapture(response.status_code, note)
            if note == "JSON":
                try:
                    buffered = response.content
                except httpx2.ResponseNotRead:
                    response.stream = DiagnosticStream(response.stream, capture)
                else:
                    capture.append(buffered)
                    capture.complete = True
        except Exception:
            # Observation cannot prevent the SDK from handling the response.
            state.response = None

    def _diagnostics(self, state, error):
        try:
            name = type(error).__name__
            if state.response is not None:
                if isinstance(error, MCPError):
                    return state.response.describe(state.request_id, error, name, self._protected_values)
                return None, ResponseDiagnostic(state.response.status, name, "body omitted")
            return None, ResponseDiagnostic(None, name, "response capture unavailable")
        except Exception:
            return None, None

    async def invoke(self, sdk, auth, state, *, log_level=None, **request_options) -> InvocationOutcome:
        self._consumed.add(auth.invocation_id)
        token = _SCOPE.set(state)
        try:
            result = await sdk.session.send_request(
                types.CallToolRequest(params=types.CallToolRequestParams(
                    name=auth.tool_name, arguments=json.loads(auth.arguments_json),
                    **({"_meta": {"io.modelcontextprotocol/logLevel": log_level}}
                       if log_level is not None and auth.protocol == _MODERN_VERSION else {}),
                )),
                _RESULT,
                **request_options,
            )
        except MCPError as error:
            if state.violation:
                return InvocationOutcome(state.violation, state.permitted, guard_rejected=True)
            if error.code == types.HEADER_MISMATCH:
                self.revision += 1
                reason = "header_mismatch"
            elif state.permitted == 0:
                return InvocationOutcome("request_not_sent")
            elif error.code == -32700:
                reason = "invalid_response"
            elif error.code == -32001:
                reason = "request_timeout"
            else:
                reason = "request_failed"
            external, diagnostic = self._diagnostics(state, error)
            return InvocationOutcome(
                reason, state.permitted,
                external_error=external if reason in {"header_mismatch", "request_failed"} else None,
                diagnostic=diagnostic,
            )
        except ValidationError as error:
            _, diagnostic = self._diagnostics(state, error)
            return InvocationOutcome("invalid_response", state.permitted, diagnostic=diagnostic)
        finally:
            if state.response is not None:
                state.response.body.clear()
            state.active = False
            _SCOPE.reset(token)

        if isinstance(result, types.InputRequiredResult):
            return InvocationOutcome("input_required", state.permitted)
        if result.result_type != "complete":
            return InvocationOutcome("unsupported_result_type", state.permitted)
        return InvocationOutcome(permitted_requests=state.permitted, raw_result=result)

    def invoke_blocking(self, portal, sdk, auth, *, progress=None, publish=None, invalidate=None, drain_observations=None, log_level=None) -> InvocationOutcome:
        if self.invalidated or auth.catalog != self.catalog:
            return InvocationOutcome("stale_registration")
        if auth.invocation_id in self._consumed:
            return InvocationOutcome("authorization_consumed")
        state = _Accounting(self, auth)
        if progress is None and drain_observations is None:
            return self._invocation_result(lambda: portal.call(self.invoke, sdk, auth, state), state)

        stopped = Event()

        async def invoke_observed():
            options = {"progress_callback": progress.receive} if progress is not None else {}
            try:
                return await self.invoke(sdk, auth, state, log_level=log_level, **options)
            finally:
                if progress is not None:
                    progress.close()
                stopped.set()

        future = None
        try:
            future = portal.start_task_soon(invoke_observed)
            while not future.done():
                if drain_observations is not None:
                    drain_observations(False)
                if publish is not None:
                    publish(False)
                wait((future,), timeout=0.02)
            if progress is not None:
                progress.close()
                publish(True)
            if drain_observations is not None:
                drain_observations(True)
            return self._invocation_result(future.result, state)
        except BaseException as primary:
            if progress is not None:
                progress.close()
            pending = future is None or not future.done()
            try:
                if future is not None and pending:
                    future.cancel()
                confirmed = stopped.is_set() or (pending and stopped.wait(0.5))
            except BaseException:
                confirmed = False
                primary.add_note("MCP invocation cancellation could not be confirmed.")
            # The SDK transport can own the POST separately from the request task.
            if not confirmed or (pending and state.permitted):
                state.active = False
                self.invalidated = True
                try:
                    if invalidate is not None and invalidate() is not None:
                        primary.add_note("MCP connection cleanup failed after interruption.")
                except BaseException:
                    primary.add_note("MCP connection cleanup failed after interruption.")
            raise

    def _invocation_result(self, get_result, state) -> InvocationOutcome:
        try:
            return get_result()
        except (RuntimeError, OSError, httpx2.TransportError, ExceptionGroup) as error:
            if state.violation:
                return InvocationOutcome(state.violation, state.permitted, guard_rejected=True)
            if isinstance(error, ExceptionGroup) and error.subgroup(
                (AssertionError, AttributeError, NameError, TypeError)
            ):
                raise
            reason = "request_failed" if state.permitted else "request_not_sent"
            _, diagnostic = self._diagnostics(state, error) if state.permitted else (None, None)
            return InvocationOutcome(reason, state.permitted, diagnostic=diagnostic)
