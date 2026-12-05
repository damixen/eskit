"""Phase 1C.3a, E01–E09. All MCP traffic uses HTTPX2 MockTransport."""

import asyncio
import json
import logging
from unittest.mock import patch

import httpx2
from mcp import Client, types
from mcp.client.session import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION
from mcp.client.streamable_http import streamable_http_client

from eskit.clients.mcp_client import MCPClient, MCPClientError


URL = "https://fixture.invalid/mcp"
ARGUMENTS = {"value": "approved"}
OBJECT = {"type": "object"}


class Fixture:
    def __init__(self, case, era):
        self.case = case
        self.era = era
        self.wire = []
        self.executions = 0
        self.listings = 0
        self.calls = 0
        self.closed = False

    def tool(self):
        schema = OBJECT
        annotations = {"readOnlyHint": True}
        output = None
        if self.case.startswith("E03") and self.listings > 1:
            schema = {"type": "object", "properties": {"value": {"type": "integer", "x-mcp-header": True if self.case == "E03-dropped" else "value"}}}
            output = {"type": "object", "required": ["revised"]}
        elif self.case == "E04" and self.listings > 1:
            annotations = {"readOnlyHint": False, "destructiveHint": True}
        elif self.case.startswith("E05"):
            output = {"type": "object", "required": ["expected"]}
        elif self.case == "E06-external":
            output = {"type": "object", "$ref": "https://schema.invalid/fixture"}
        elif self.case == "E06-local":
            output = {"type": "object", "$ref": "#/$defs/object", "$defs": {"object": OBJECT}}
        tool = {"name": "echo", "inputSchema": schema, "annotations": annotations}
        if output is not None:
            tool["outputSchema"] = output
        return tool

    async def respond(self, request):
        if request.method != "POST":
            self.wire.append({"method": request.method})
            return httpx2.Response(405)
        rpc = json.loads(request.content)
        method = rpc["method"]
        params = rpc.get("params") or {}
        row = {"method": method}
        self.wire.append(row)
        reply = {"jsonrpc": "2.0", "id": rpc.get("id")}
        if method == "server/discover":
            if self.era == "legacy":
                reply["error"] = {"code": -32601, "message": "Fixture has no modern discovery."}
            else:
                reply["result"] = {"supportedVersions": [LATEST_MODERN_VERSION], "capabilities": {"tools": {}}}
        elif method == "initialize":
            reply["result"] = {
                "protocolVersion": LATEST_HANDSHAKE_VERSION,
                "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"},
            }
        elif method == "notifications/initialized":
            return httpx2.Response(202)
        elif method == "tools/list":
            self.listings += 1
            tool = self.tool()
            row["definition"] = tool
            reply["result"] = {"tools": [tool]}
        elif method == "tools/call":
            self.calls += 1
            row.update(name=params["name"], arguments=params.get("arguments"),
                       request_state=params.get("requestState"), input_responses=params.get("inputResponses"),
                       mirrored_value=request.headers.get("Mcp-Param-value"))
            if self.case.startswith(("E02", "E03", "E04")) and (
                self.calls == 1 or self.case == "E02-repeated"
            ):
                reply["error"] = {"code": types.HEADER_MISMATCH, "message": "Synthetic rejection before execution."}
                return httpx2.Response(400, json=reply)
            if self.case.startswith("E07") and (self.calls == 1 or self.case == "E07-cap"):
                result = {"resultType": "input_required", "requestState": "fixture-state"}
                if self.case == "E07-callback":
                    result["inputRequests"] = {"roots": {"method": "roots/list"}}
                reply["result"] = result
                if self.era == "modern":
                    reply["result"].update(cacheScope="private", ttlMs=0)
                return httpx2.Response(200, json=reply)
            self.executions += 1
            if self.case == "E08-timeout":
                await asyncio.sleep(1)
            if self.case == "E08-disconnect":
                raise httpx2.ReadError("Synthetic connection interruption.", request=request)
            if self.case == "E09-json":
                return httpx2.Response(200, content=b'{"broken":', headers={"content-type": "application/json"})
            if self.case == "E09-shape":
                reply["result"] = {"content": [{"type": "text", "text": 42}]}
            else:
                reply["result"] = {
                    "content": [{"type": "text", "text": "fixture"}],
                    "structuredContent": {"observed": True},
                    "isError": self.case == "E05-remote-error",
                }
        else:
            raise AssertionError(f"Unexpected fixture method {method}")
        if self.era == "modern" and "result" in reply:
            reply["result"] = {
                "cacheScope": "private", "ttlMs": 0, "resultType": "complete", **reply["result"],
            }
        return httpx2.Response(200, json=reply)


def error_chain(error):
    result = []
    while error is not None:
        item = {"type": type(error).__name__}
        if hasattr(error, "code"):
            item["code"] = error.code
        if isinstance(error, BaseExceptionGroup):
            item["children"] = [error_chain(child) for child in error.exceptions]
        result.append(item)
        error = error.__cause__ or error.__context__
    return result


def classify_eskit(error):
    class RaisingPortal:
        def call(self, _):
            raise error

    wrapper = MCPClient(URL)
    # Exercise ESKit's existing exception boundary without starting a second transport.
    wrapper._client = object()
    wrapper._portal = RaisingPortal()
    try:
        wrapper.call_tool("echo", ARGUMENTS)
    except MCPClientError as safe:
        return safe.reason
    except Exception as unexpected:
        return f"propagated:{type(unexpected).__name__}"
    raise AssertionError("Expected the wrapper to raise.")


async def run(case, era, path="high", rounds=None):
    fixture = Fixture(case, era)
    callback_count = 0
    retrievals = []

    async def roots(_):
        nonlocal callback_count
        callback_count += 1
        return types.ListRootsResult(roots=[])

    def deny_external(uri, *args, **kwargs):
        retrievals.append(str(uri))
        raise AssertionError("External schema retrieval attempted.")

    options = {"input_required_max_rounds": rounds} if rounds is not None else {}
    if case == "E07-callback":
        options["list_roots_callback"] = roots
    transport = httpx2.MockTransport(fixture.respond)
    async with asyncio.timeout(5):
        with (
            patch("urllib.request.urlopen", deny_external),
            patch("socket.getaddrinfo", deny_external),
        ):
            async with httpx2.AsyncClient(transport=transport, trust_env=False) as http:
                try:
                    async with Client(streamable_http_client(URL, http_client=http), cache=None,
                                      mode="auto", read_timeout_seconds=0.2, **options) as client:
                        await client.list_tools()
                        protocol = client.protocol_version
                        try:
                            if path == "high":
                                result = await client.call_tool("echo", ARGUMENTS)
                            else:
                                result = await client.session.call_tool(
                                    "echo", ARGUMENTS, allow_input_required=path == "session-return",
                                )
                            outcome = {"type": type(result).__name__, "is_error": getattr(result, "is_error", None)}
                        except Exception as error:
                            outcome = {"chain": error_chain(error), "eskit_reason": classify_eskit(error)}
                except ExceptionGroup as error:
                    if case != "E08-disconnect":
                        raise
                    outcome = {"chain": error_chain(error), "eskit_reason": classify_eskit(error),
                               "phase": "transport context unwind"}
            fixture.closed = http.is_closed
    assert fixture.closed
    assert not retrievals
    return {
        "case": case, "era": era, "protocol": protocol, "path": path, "rounds": rounds,
        "harness_calls": 1, "wire_tool_calls": fixture.calls, "simulated_executions": fixture.executions,
        "callback_count": callback_count, "retrieval_attempts": retrievals, "http_closed": fixture.closed,
        "outcome": outcome, "wire": fixture.wire,
    }


async def main():
    for era in ("modern", "legacy"):
        for case in ("E01", "E02", "E05-invalid", "E05-remote-error", "E06-local", "E06-external",
                     "E08-timeout", "E08-disconnect", "E09-json", "E09-shape"):
            print(json.dumps(await run(case, era)), flush=True)
    for case, path, rounds in (
        ("E02", "session-reject", None), ("E02-repeated", "high", None),
        ("E03", "high", None), ("E03-dropped", "high", None), ("E04", "high", None),
        ("E07-state", "high", None), ("E07-state", "high", 0),
        ("E07-state", "session-reject", None), ("E07-state", "session-return", None),
        ("E07-cap", "high", 1), ("E07-callback", "high", None),
    ):
        print(json.dumps(await run(case, "modern", path, rounds)), flush=True)
    print(json.dumps(await run("E07-state", "legacy")), flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
