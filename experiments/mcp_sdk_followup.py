"""F01–F09 MCP SDK investigation with synthetic HTTP only."""

import asyncio
from contextvars import ContextVar
from functools import partial
import json
import logging
from unittest.mock import patch

import httpx2
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client

from mcp_sdk_investigation import ARGUMENTS, Fixture, URL, error_chain
from eskit.clients import mcp_client_manager
from eskit.clients.mcp_client import MCPClient, MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager


SCOPE = ContextVar("fixture_invocation", default=None)
CASES = {
    "F01": "E01", "F02": "E02", "F03-schema": "E03", "F03-annotation": "E04",
    "F03-dropped": "E03-dropped", "F04": "E01", "F05": "E02", "F06": "E02",
    "F07-input": "E07-state", "F07-cache-miss": "E01", "F08": "E01",
    "F09": "E05-invalid", "F09-header": "E01", "F09-mismatch": "E02", "F09-input": "E07-state",
}


class GuardRejected(RuntimeError):
    pass


class NotificationStream(httpx2.AsyncByteStream):
    def __init__(self, ready):
        self.ready = ready

    async def __aiter__(self):
        await self.ready.wait()
        yield b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
        await asyncio.sleep(2)


class Scenario(Fixture):
    def __init__(self, case, era):
        super().__init__(CASES[case], era)
        self.label = case
        self.events = []
        self.seen_calls = {}
        self.notice = None
        self.send_notice = None
        self.http = None
        self.timeout_call = False

    def tool(self):
        definition = super().tool()
        if self.label == "F09-header":
            definition["inputSchema"] = {"type": "object", "properties": {
                "value": {"type": "string", "x-mcp-header": "value"},
            }}
        return definition

    @staticmethod
    def identify(request):
        if request.method != "POST":
            return request.method, None, None
        payload = json.loads(request.content)
        method = payload.get("method")
        name = (payload.get("params") or {}).get("name")
        return method, name, request.headers.get("Mcp-Method")

    async def on_request(self, request):
        method, name, header_method = self.identify(request)
        scope = SCOPE.get()
        self.events.append({"event": "request_hook", "method": method, "scope": scope,
                            "name": name, "header_method_matches": header_method == method,
                            "protocol_header": request.headers.get("MCP-Protocol-Version")})
        if scope is None:
            return
        if self.label == "F05" and method == "tools/list":
            raise GuardRejected("synthetic listing veto")
        if method == "tools/call":
            self.seen_calls[scope] = self.seen_calls.get(scope, 0) + 1
            if self.label == "F06" and self.seen_calls[scope] > 1:
                raise GuardRejected("synthetic second call veto")

    async def on_response(self, response):
        method, _, _ = self.identify(response.request)
        row = {"event": "response_hook", "method": method, "scope": SCOPE.get(),
               "status": response.status_code}
        # Isolated observer variant: buffering only a synthetic JSON listing.
        if self.label.startswith("F03") and method == "tools/list":
            payload = json.loads(await response.aread())
            tool = payload["result"]["tools"][0]
            row["definition"] = {
                key: tool[key] for key in ("name", "inputSchema", "outputSchema", "annotations")
                if key in tool
            }
        self.events.append(row)

    async def observe_message(self, incoming):
        root = getattr(incoming, "root", incoming)
        method = getattr(root, "method", None)
        self.events.append({"event": "message_handler", "method": method,
                            "kind": type(root).__name__, "scope": SCOPE.get()})
        if method == "notifications/tools/list_changed":
            self.notice.set()

    async def respond(self, request):
        method, _, _ = self.identify(request)
        self.events.append({"event": "wire", "method": method, "scope": SCOPE.get()})
        if self.label == "F04" and method == "GET":
            self.wire.append({"method": "GET"})
            return httpx2.Response(200, stream=NotificationStream(self.send_notice),
                                   headers={"content-type": "text/event-stream"})
        if self.timeout_call and SCOPE.get() == "second" and method == "tools/call":
            self.wire.append({"method": "tools/call", "name": "echo", "fixture_timeout": True})
            self.calls += 1
            self.executions += 1
            await asyncio.sleep(0.7)
            payload = json.loads(request.content)
            return httpx2.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"content": [], "isError": False, "cacheScope": "private",
                           "ttlMs": 0, "resultType": "complete"},
            })
        response = await super().respond(request)
        if self.label == "F04" and method == "initialize":
            response.headers["MCP-Session-Id"] = "fixture-session"
        return response

    def open_http(self, constructor=httpx2.AsyncClient, **kwargs):
        hooks = kwargs.pop("event_hooks", {})
        self.http = constructor(
            transport=httpx2.MockTransport(self.respond), trust_env=False,
            event_hooks={"request": [self.on_request, *hooks.get("request", [])],
                         "response": [self.on_response, *hooks.get("response", [])]},
            **kwargs,
        )
        return self.http

    def report(self, **extra):
        assert self.http.is_closed
        wire = []
        for original in self.wire:
            row = original.copy()
            if "arguments" in row:
                row["arguments_match_fixture"] = row.pop("arguments") == ARGUMENTS
            if "mirrored_value" in row:
                row["parameter_header_present"] = row.pop("mirrored_value") is not None
            if "request_state" in row:
                row["request_state_present"] = row.pop("request_state") is not None
            if "input_responses" in row:
                row["input_responses_present"] = row.pop("input_responses") is not None
            wire.append(row)
        return {"case": self.label, "era": self.era, "wire_tools_calls": self.calls,
                "simulated_executions": self.executions, "http_closed": self.http.is_closed,
                "wire": wire, "events": self.events, **extra}


def outcome(result):
    return {"type": type(result).__name__, "is_error": getattr(result, "is_error", None),
            "structured_present": getattr(result, "structured_content", None) is not None}


async def run(case, era="modern", path="high"):
    scenario = Scenario(case, era)
    scenario.notice = asyncio.Event()
    scenario.send_notice = asyncio.Event()
    results = []
    protocol = None
    active = None
    async with asyncio.timeout(4):
        async with scenario.open_http() as http:
            try:
                async with Client(
                    streamable_http_client(URL, http_client=http), mode="auto", cache=None,
                    message_handler=scenario.observe_message, read_timeout_seconds=0.2,
                ) as client:
                    protocol = client.protocol_version
                    if case != "F07-cache-miss":
                        await client.list_tools()
                    if case == "F04":
                        scenario.send_notice.set()
                        await asyncio.wait_for(scenario.notice.wait(), 0.5)
                    for invocation in (("first", "second") if case in ("F05", "F06") else ("first",)):
                        active = invocation
                        token = SCOPE.set(invocation)
                        try:
                            if path == "high":
                                result = await client.call_tool("echo", ARGUMENTS)
                            elif path == "session":
                                result = await client.session.call_tool("echo", ARGUMENTS)
                            else:
                                result = await client.session.send_request(
                                    types.CallToolRequest(params=types.CallToolRequestParams(
                                        name="echo", arguments=ARGUMENTS,
                                    )),
                                    types.CallToolResult,
                                )
                            results.append({"scope": invocation, **outcome(result)})
                        except Exception as error:
                            results.append({"scope": invocation, "chain": error_chain(error)})
                        finally:
                            SCOPE.reset(token)
            except ExceptionGroup as error:
                if case not in ("F05", "F06"):
                    raise
                results.append({"scope": active, "phase": "transport_unwind", "chain": error_chain(error)})
    return scenario.report(path=path, protocol=protocol, outcomes=results)


def portal_run():
    scenario = Scenario("F08", "modern")
    scenario.timeout_call = True
    results = []
    servers = {"fixture": {"context": "fixture", "description": "fixture", "url": URL}}
    constructor = httpx2.AsyncClient
    client_factory = partial(MCPClient, timeout=0.2)
    with (
        patch("httpx2.AsyncClient", lambda **kwargs: scenario.open_http(constructor, **kwargs)),
        patch.object(mcp_client_manager, "MCPClient", client_factory),
        MCPClientManager(servers) as manager,
    ):
        client = manager.connect("fixture")
        client.list_tools()
        for invocation in ("first", "second", "third"):
            token = SCOPE.set(invocation)
            try:
                result = manager.get("fixture").call_tool("echo", ARGUMENTS)
                results.append({"scope": invocation, **outcome(result)})
            except MCPClientError as error:
                results.append({"scope": invocation, "eskit_reason": error.reason})
            finally:
                SCOPE.reset(token)
        client.list_tools()
    assert SCOPE.get() is None
    return scenario.report(path="actual_blocking_portal_manager", outcomes=results)


async def main():
    for case, era, path in (
        ("F01", "modern", "high"), ("F01", "legacy", "high"), ("F02", "modern", "high"),
        ("F03-schema", "modern", "high"), ("F03-annotation", "modern", "high"),
        ("F03-dropped", "modern", "high"), ("F04", "legacy", "high"),
        ("F05", "modern", "high"), ("F06", "modern", "high"), ("F06", "modern", "session"),
        ("F07-input", "modern", "high"), ("F07-cache-miss", "modern", "session"),
        ("F09", "modern", "session"), ("F09", "modern", "send_request"),
        ("F09", "legacy", "send_request"), ("F09-header", "modern", "session"),
        ("F09-header", "modern", "send_request"), ("F09-mismatch", "modern", "send_request"),
        ("F09-input", "modern", "send_request"),
    ):
        print(json.dumps(await run(case, era, path)), flush=True)


def deny_network(*args, **kwargs):
    raise AssertionError("An experiment attempted external network access.")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with patch("socket.getaddrinfo", deny_network), patch("urllib.request.urlopen", deny_network):
        asyncio.run(main())
        print(json.dumps(portal_run()), flush=True)
