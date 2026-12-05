"""Phase 1C.3b mock-only prototype. No real network transport is installed."""

import argparse
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
import json
import logging
from unittest.mock import Mock, patch

import httpx2
from mcp import Client, types
from mcp.client.session import LATEST_MODERN_VERSION
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import (
    encode_header_value, find_invalid_x_mcp_header, mcp_param_headers, x_mcp_header_map,
)
from pydantic import TypeAdapter, ValidationError

from eskit.ai.context import ActivationStatus, ContextToolBuilder, NativeContextLoader
from eskit.ai.mcp_context import MCPContextLoader
from eskit.ai.mcp_execution import MCPExecutionResult, MCPExecutionStatus
from eskit.ai.mcp_result import process_mcp_execution_result
from eskit.clients import mcp_client, mcp_client_manager
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager

from mcp_sdk_followup import NotificationStream, deny_network
from mcp_sdk_investigation import Fixture, URL, error_chain


RESULT_TYPE = TypeAdapter(types.CallToolResult | types.InputRequiredResult)
CURRENT = ContextVar("controlled_mcp_invocation", default=None)
DISCOVERY = ContextVar("controlled_mcp_discovery", default=False)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class Authorization:
    invocation_id: str
    server_id: str
    destination: str
    name: str
    protocol: str
    args_json: str = field(repr=False)
    parameter_headers: tuple = field(repr=False)


@dataclass
class Accounting:
    authorization: Authorization
    checks: int = 0
    permitted: int = 0
    violation: str | None = None
    active: bool = True


@contextmanager
def approved(authorization):
    state = Accounting(authorization)
    token = CURRENT.set(state)
    try:
        yield state
    finally:
        state.active = False
        CURRENT.reset(token)


@contextmanager
def discovering():
    token = DISCOVERY.set(True)
    try:
        yield
    finally:
        DISCOVERY.reset(token)


class GuardViolation(RuntimeError):
    pass


class UnsupportedMapping(ValueError):
    pass


def authorize(probe, protocol, tool, arguments):
    if find_invalid_x_mcp_header(tool.input_schema):
        raise UnsupportedMapping
    arguments_json = canonical(arguments)
    mapping = x_mcp_header_map(tool.input_schema)
    if mapping and protocol != LATEST_MODERN_VERSION:
        raise UnsupportedMapping
    headers = mcp_param_headers(mapping, json.loads(arguments_json))
    return Authorization(
        f"approval-{probe.approvals + 1}", "fixture", URL, tool.name, protocol, arguments_json,
        tuple(sorted((key.lower(), val) for key, val in headers.items())),
    )


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


class Probe:
    def __init__(self, case, era="modern", variant=None):
        source_case = {
            "P04-drift": "E03", "P08": "E02", "P09": "E05-invalid",
            "P10": "E07-state", "extra-remote-error": "E05-remote-error",
            "extra-malformed": "E09-shape",
        }.get(case, "E01")
        self.fixture = Fixture(source_case, era)
        if case in {"P03", "P04"}:
            original_tool = self.fixture.tool

            def with_header():
                definition = original_tool()
                definition["inputSchema"] = {"type": "object", "properties": {
                    "value": {"type": "string", "x-mcp-header": "value"},
                }}
                return definition

            self.fixture.tool = with_header
        self.case = case
        self.era = era
        self.variant = variant
        self.events = []
        self.approvals = 0
        self.invalidated = False
        self.stale = False
        self.http = None
        self.notice = None
        self.send_notice = None
        self.last_state = None

    def reject(self, state, reason):
        if state is not None:
            state.violation = reason
        self.events.append({"event": "guard_rejected", "reason": reason})
        self.invalidated = True
        raise GuardViolation(reason)

    def mutate(self, request):
        # Test-only mutation of an otherwise correctly constructed request, before the guard.
        variant = self.variant
        if variant == "missing_header":
            del request.headers["Mcp-Param-value"]
        elif variant == "changed_header":
            request.headers["Mcp-Param-value"] = "synthetic-drift"
        elif variant == "unexpected_header":
            request.headers["Mcp-Param-other"] = "synthetic-drift"
        elif variant == "duplicate_header":
            request.headers = httpx2.Headers([*request.headers.multi_items(), ("mcp-param-VALUE", "duplicate")])
        elif variant == "destination":
            request.url = httpx2.URL("https://other.invalid/mcp")
        elif variant == "http_method":
            request.method = "PUT"
        elif variant == "routing_method":
            request.headers["Mcp-Method"] = "tools/list"
        elif variant in ("name", "arguments", "argument_type", "continuation"):
            payload = json.loads(request.content)
            if variant == "name":
                payload["params"]["name"] = "other"
            elif variant == "continuation":
                payload["params"]["requestState"] = "synthetic-state"
            else:
                payload["params"]["arguments"]["value"] = False if variant == "argument_type" else 5
            # Build a new buffered body via the documented Request constructor.
            return httpx2.Request(request.method, request.url, headers=request.headers, json=payload)
        return request

    async def guard(self, request):
        state = CURRENT.get()
        if state is not None:
            state.checks += 1
        method = request.method
        if str(request.url) != URL:
            self.reject(state, "destination")
        if method in ("GET", "DELETE") and state is None:
            self.events.append({"event": "lifecycle", "method": method})
            return
        if method != "POST":
            self.reject(state, "http_method")
        try:
            rpc = json.loads(request.content, object_pairs_hook=unique_object)
            operation = rpc["method"]
            params = rpc.get("params") or {}
        except (KeyError, TypeError, ValueError, httpx2.RequestNotRead):
            self.reject(state, "request_body")
        self.events.append({
            "event": "guard_check", "method": operation,
            "scope": state.authorization.invocation_id if state else None,
        })
        if state is None:
            if operation in {"initialize", "server/discover", "notifications/initialized"}:
                return
            if operation == "tools/list" and DISCOVERY.get():
                return
            self.reject(state, "unscoped_call")
        if not state.active or self.invalidated or self.stale:
            self.reject(state, "inactive_scope")
        if operation != "tools/call":
            self.reject(state, "unexpected_rpc")
        if state.permitted >= 1:
            self.reject(state, "request_budget")
        contract = state.authorization
        if contract.server_id != "fixture" or str(request.url) != contract.destination:
            self.reject(state, "destination")
        if "requestState" in params or "inputResponses" in params:
            self.reject(state, "continuation")
        if params.get("name") != contract.name:
            self.reject(state, "tool_name")
        if not isinstance(params.get("arguments"), dict) or canonical(params["arguments"]) != contract.args_json:
            self.reject(state, "arguments")
        for key, expected in (
            ("Mcp-Method", "tools/call"), ("Mcp-Name", encode_header_value(contract.name)),
            ("MCP-Protocol-Version", contract.protocol),
        ):
            actual = request.headers.get_list(key)
            # Legacy tools/call does not require modern routing headers.
            if contract.protocol != LATEST_MODERN_VERSION and key != "MCP-Protocol-Version" and not actual:
                continue
            if actual != [expected]:
                self.reject(state, "routing_headers")
        actual_parameters = tuple(sorted(
            (key.lower(), val) for key, val in request.headers.multi_items()
            if key.lower().startswith("mcp-param-")
        ))
        if actual_parameters != contract.parameter_headers:
            self.reject(state, "parameter_headers")
        state.permitted += 1
        self.events.append({
            "event": "guard_permitted", "scope": contract.invocation_id,
            "parameter_header_count": len(actual_parameters),
        })

    async def on_request(self, request):
        state = CURRENT.get()
        if self.variant and state is not None and state.checks == 0:
            guarded = self.mutate(request)
        else:
            guarded = request
        await self.guard(guarded)
        assert guarded is request or self.variant is None, "Mutated body unexpectedly passed guard."

    async def respond(self, request):
        if self.case == "P14" and request.method == "GET":
            self.fixture.wire.append({"method": "GET"})
            return httpx2.Response(200, stream=NotificationStream(self.send_notice),
                                   headers={"content-type": "text/event-stream"})
        if request.method == "POST":
            rpc = json.loads(request.content)
            method = rpc["method"]
            if (self.case == "P13" and method == "tools/call"
                    and CURRENT.get().authorization.invocation_id == "approval-1"):
                self.fixture.wire.append({"method": method})
                self.fixture.calls += 1
                self.fixture.executions += 1
                await asyncio.sleep(1)
            response = await self.fixture.respond(request)
            if self.case == "P14" and method == "initialize":
                response.headers["MCP-Session-Id"] = "fixture-session"
            if self.case == "extra-claimed-like" and method == "tools/call":
                reply = json.loads(response.content)
                reply["result"]["resultType"] = "fixture/claimed"
                return httpx2.Response(200, json=reply)
            return response
        return await self.fixture.respond(request)

    async def message(self, incoming):
        if getattr(getattr(incoming, "root", incoming), "method", None) == "notifications/tools/list_changed":
            self.stale = True
            self.events.append({"event": "catalog_stale", "scoped": CURRENT.get() is not None})
            self.notice.set()

    def open_http(self, constructor=httpx2.AsyncClient, **kwargs):
        hooks = kwargs.pop("event_hooks", {})
        self.http = constructor(
            transport=httpx2.MockTransport(self.respond), trust_env=False,
            event_hooks={"request": [self.on_request, *hooks.get("request", [])],
                         "response": hooks.get("response", [])},
            **kwargs,
        )
        return self.http

    def report(self, outcomes):
        assert self.http.is_closed
        return {
            "case": self.case, "variant": self.variant, "era": self.era,
            "approvals": self.approvals, "wire_calls": self.fixture.calls,
            "simulated_executions": self.fixture.executions,
            "wire_methods": [row["method"] for row in self.fixture.wire],
            "http_closed": self.http.is_closed, "invalidated": self.invalidated,
            "stale": self.stale, "events": self.events, "outcomes": outcomes,
        }


async def typed_call(client, authorization):
    return await client.session.send_request(
        types.CallToolRequest(params=types.CallToolRequestParams(
            name=authorization.name, arguments=json.loads(authorization.args_json),
        )), RESULT_TYPE,
    )


def process_local(tool, result):
    servers = {"fixture": {"url": URL, "context": "fixture", "description": "Fixture"}}
    manager = Mock()
    manager.connect.return_value.list_tools.return_value = types.ListToolsResult(tools=[tool])
    loader = MCPContextLoader(servers, manager)
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    assert builder.add_context("fixture").status is ActivationStatus.LOADED
    status = MCPExecutionStatus.REMOTE_ERROR if result.is_error else MCPExecutionStatus.SUCCESS
    execution = MCPExecutionResult(status, "fixture", tool.name, 1, raw_result=result)
    processed = process_mcp_execution_result(execution, builder.get_context(), servers, "mcp__fixture__echo")
    return {"execution": status.value, "processing": processed.status.value, "reason": processed.reason}


async def invoke(probe, client, tool, arguments):
    if probe.invalidated or probe.stale:
        return {"status": "requires_fresh_registration"}
    if probe.case == "P04-unsupported":
        tool = tool.model_copy(update={"input_schema": {"type": "object", "x-mcp-header": True}})
    try:
        authorization = authorize(probe, client.protocol_version, tool, arguments)
    except UnsupportedMapping:
        return {"status": "unsupported_header_mapping"}
    probe.approvals += 1
    with approved(authorization) as state:
        probe.last_state = state
        try:
            raw = await typed_call(client, authorization)
            if probe.case == "P06-second":
                await typed_call(client, authorization)
            if probe.case == "P06-list":
                await client.list_tools()
        except MCPError as error:
            if state.violation is not None:
                return {"status": "pre_send_guard_rejected", "reason": state.violation,
                        "chain": error_chain(error), "attempts": state.permitted}
            if error.code == types.HEADER_MISMATCH:
                probe.stale = True
                return {"status": "response_rejected", "reason": "header_mismatch", "attempts": state.permitted}
            return {"status": "invocation_uncertain", "chain": error_chain(error), "attempts": state.permitted}
        except ValidationError as error:
            return {"status": "response_rejected", "reason": "invalid_response",
                    "chain": error_chain(error), "attempts": state.permitted}
        if isinstance(raw, types.InputRequiredResult):
            return {"status": "response_rejected", "reason": "input_required", "attempts": state.permitted}
        if raw.result_type != "complete":
            return {"status": "response_rejected", "reason": "unsupported_result_type",
                    "attempts": state.permitted}
        return {"status": "decoded", "attempts": state.permitted, **process_local(tool, raw)}


def unwind(probe, error):
    assert probe.invalidated
    state = probe.last_state
    return {
        "status": "session_invalidated",
        "guard_checks": state.checks if state else 0,
        "attempts": state.permitted if state else 0,
        "reason": state.violation if state else "unscoped_call",
        "chain": error_chain(error),
    }


async def isolated(case, era="modern", variant=None):
    probe = Probe(case, era, variant)
    probe.notice = asyncio.Event()
    probe.send_notice = asyncio.Event()
    outcomes = []
    async with asyncio.timeout(4):
        async with probe.open_http() as http:
            try:
                async with Client(
                    streamable_http_client(URL, http_client=http), mode="auto", cache=None,
                    message_handler=probe.message, read_timeout_seconds=0.2,
                ) as client:
                    if case == "extra-cache-miss":
                        # A definition from the registered snapshot, absent from the session maps.
                        tool = types.Tool(name="echo", input_schema={"type": "object"})
                    else:
                        with discovering():
                            tool, = (await client.list_tools()).tools
                    if case == "P04-drift":
                        with discovering():
                            await client.list_tools()
                    if case == "P07":
                        auth = authorize(probe, client.protocol_version, tool, {"value": 0})
                        await typed_call(client, auth)
                    elif case == "P14":
                        outcomes.append(await invoke(probe, client, tool, {"value": 0}))
                        probe.send_notice.set()
                        await asyncio.wait_for(probe.notice.wait(), 0.5)
                        outcomes.append(await invoke(probe, client, tool, {"value": 0}))
                    else:
                        value = "approved" if case in {"P04", "P04-drift"} else 0
                        if case == "P03":
                            value = "approved café"
                        args = {"value": value}
                        outcomes.append(await invoke(probe, client, tool, args))
                        if case == "P08":
                            outcomes.append(await invoke(probe, client, tool, args))
            except ExceptionGroup as error:
                outcomes.append(unwind(probe, error))
    assert CURRENT.get() is None
    return probe.report(outcomes)


def portal_case(case, manager, active_probe):
    probe = Probe(case, variant="destination" if case == "P11" else None)
    active_probe[0] = probe
    connected = manager.connect("fixture")
    with discovering():
        tool, = connected.list_tools(timeout=0.5).tools
    outcomes = []
    # Test-only access to the existing blocking bridge and SDK instance.
    try:
        outcomes.append(connected._portal.call(invoke, probe, connected._client, tool, {"value": 0}))
        if case == "P13":
            outcomes.append(connected._portal.call(invoke, probe, connected._client, tool, {"value": 0}))
    except BaseException as error:
        if case != "P11" or not probe.invalidated:
            raise
        outcomes.append({"status": "bridge_failure", "chain": error_chain(error)})
    try:
        manager.disconnect("fixture")
    except MCPClientError as error:
        if case != "P11" or not probe.invalidated:
            raise
        outcomes.append({"status": "cleanup_classified_failure", "reason": error.reason})
    if case == "P11":
        outcomes.append({
            "status": "session_invalidated",
            "reason": probe.last_state.violation,
            "guard_checks": probe.last_state.checks,
            "attempts": probe.last_state.permitted,
        })
        try:
            manager.get("fixture")
        except MCPClientError:
            outcomes.append({"status": "old_client_unavailable"})
        else:
            raise AssertionError("Invalidated client remained registered.")
    return probe.report(outcomes)


def portal_runs():
    active_probe = [None]
    constructor = httpx2.AsyncClient
    servers = {"fixture": {"url": URL, "context": "fixture", "description": "Fixture"}}
    with (
        patch.object(mcp_client.httpx2, "AsyncClient", lambda **kw: active_probe[0].open_http(constructor, **kw)),
        patch.object(mcp_client_manager, "MCPClient", partial(mcp_client.MCPClient, timeout=0.25)),
        MCPClientManager(servers) as manager,
    ):
        yield portal_case("P11", manager, active_probe)
        yield portal_case("P12", manager, active_probe)
        yield portal_case("P13", manager, active_probe)
    assert CURRENT.get() is None


async def main():
    inputs = [
        ("P01", "modern", None), ("P02", "legacy", None), ("P03", "modern", None),
        *(("P04", "modern", variant) for variant in (
            "missing_header", "changed_header", "unexpected_header", "duplicate_header",
        )),
        ("P04-drift", "modern", None), ("P04-unsupported", "modern", None), ("P04", "legacy", None),
        *(("P05", "modern", variant) for variant in (
            "destination", "http_method", "routing_method", "name", "arguments", "argument_type",
        )),
        ("P06-second", "modern", None), ("P06-list", "modern", None),
        ("P06-continuation", "modern", "continuation"),
        ("P07", "modern", None), ("P08", "modern", None), ("P08", "legacy", None),
        ("P09", "modern", None), ("P10", "modern", None), ("P10", "legacy", None),
        ("P14", "legacy", None), ("extra-cache-miss", "modern", None),
        ("extra-remote-error", "modern", None), ("extra-malformed", "modern", None),
        ("extra-claimed-like", "modern", None),
    ]
    for case, era, variant in inputs:
        print(json.dumps(await isolated(case, era, variant)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portal-only", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    with patch("socket.getaddrinfo", deny_network), patch("urllib.request.urlopen", deny_network):
        if args.portal_only:
            for result in portal_runs():
                print(json.dumps(result), flush=True)
        else:
            asyncio.run(main())
