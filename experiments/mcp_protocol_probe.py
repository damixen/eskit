"""Mock-only protocol capture boundary probe against the installed MCP SDK."""
import asyncio
import json
from threading import get_ident

import httpx2
from pytest import MonkeyPatch

from eskit.ai.mcp_execution import execute_mcp_tool
from eskit.clients import mcp_client
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter, MCP_PROGRESS_RECEIVED
from eskit.tests.test_mcp_controlled_invocation import ARGS, ID, NAME, register
from experiments.mcp_logging_probe import LoggingWire
from experiments.mcp_notification_probe import frame

ROUTING = ("MCP-Protocol-Version", "Mcp-Method", "Mcp-Name")


class Tap(httpx2.AsyncByteStream):
    def __init__(self, stream, row):
        self.stream = stream
        self.row = row

    async def __aiter__(self):
        try:
            async for chunk in self.stream:
                self.row["chunks"].append(chunk.decode("ascii"))
                yield chunk
            self.row["eof"] = True
        finally:
            self.row["iteration_ended"] = True

    async def aclose(self):
        try:
            await self.stream.aclose()
        finally:
            self.row["closed"] = True


class IncomingRequest(httpx2.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        yield frame({"id": "server-fixture-1", "method": "sampling/createMessage",
                     "params": {"messages": [], "maxTokens": 1}})
        async for chunk in self.stream:
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


class ProtocolWire(LoggingWire):
    def __init__(self, modern, streaming, case):
        super().__init__(modern, streaming, case == "interrupt")
        self.probe_case = case
        self.dispatched = []
        self.pages = 0
        self.negotiations = 0

    async def respond(self, request):
        payload = json.loads(request.content) if request.content else None
        self.dispatched.append([request.method, payload])
        if payload and payload.get("method") == "server/discover" and self.probe_case == "retry":
            self.negotiations += 1
            if self.negotiations == 1:
                raise httpx2.ConnectTimeout("synthetic negotiation timeout", request=request)
        if payload and payload.get("method") == "tools/call" and self.probe_case == "transport_error":
            raise httpx2.ConnectError("synthetic transport failure", request=request)
        if payload and payload.get("method") == "tools/list" and self.probe_case == "pagination":
            self.pages += 1
            result = {"resultType": "complete", "cacheScope": "private", "ttlMs": 0, "tools": [self.definition()]}
            if self.pages == 1:
                result["nextCursor"] = "fixture-next"
            else:
                result["tools"][0]["name"] = "second"
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})
        if payload and payload.get("method") == "tools/call" and self.probe_case == "error_null_id":
            return httpx2.Response(400, json={"jsonrpc": "2.0", "id": None,
                                            "error": {"code": -32602, "message": "fixture error"}})
        response = await super().respond(request)
        if payload and payload.get("method") == "tools/call" and self.probe_case == "server_request":
            response.stream = IncomingRequest(response.stream)
        return response


def probe(modern, streaming, case, enabled=False):
    owner = get_ident()
    rows, normalized, outcomes = [], [], []
    wire = ProtocolWire(modern, streaming, case)
    sdk_client = mcp_client.Client
    actual_http = httpx2.AsyncClient
    clients = []

    async def before(request):
        if case == "guard_rejection" and request.headers.get("Mcp-Method") == "tools/call":
            body = json.loads(request.content)
            body["params"]["arguments"] = {"value": "different"}
            request._content = json.dumps(body).encode()

    async def after(request):
        rows.append({"boundary": "after_guard", "http_method": request.method,
                     "message": json.loads(request.content) if request.content else None,
                     "routing": {field: request.headers.get(field) for field in ROUTING},
                     "on_owner": get_ident() == owner})

    async def response_hook(response):
        row = {"boundary": "response_hook", "status": response.status_code,
               "for": response.request.method, "content_type": response.headers.get("content-type"),
               "on_owner": get_ident() == owner}
        rows.append(row)
        try:
            row["buffered"] = response.content.decode("ascii")
        except httpx2.ResponseNotRead:
            row["chunks"] = []
            response.stream = Tap(response.stream, row)

    def http_factory(**kwargs):
        if case == "guard_rejection":
            kwargs["event_hooks"]["request"].insert(0, before)
        kwargs["event_hooks"]["request"].append(after)
        kwargs["event_hooks"]["response"].append(response_hook)
        client = actual_http(transport=httpx2.MockTransport(wire.respond), **kwargs)
        clients.append(client)
        return client

    def sdk_factory(*args, **kwargs):
        original = kwargs["message_handler"]

        async def handle(message):
            root = getattr(message, "root", message)
            normalized.append({"method": getattr(root, "method", type(root).__name__),
                               "on_owner": get_ident() == owner})
            await original(message)

        return sdk_client(*args, **{**kwargs, "message_handler": handle})

    servers = {ID: {"url": "https://fixture.invalid/mcp", "context": ID, "description": "Fixture."}}
    bus = EventBus()

    def interrupt(event):
        if event.type_id == MCP_PROGRESS_RECEIVED:
            raise KeyboardInterrupt

    if case == "interrupt":
        bus.subscribe(interrupt)
    with MonkeyPatch.context() as patch:
        patch.setattr(httpx2, "AsyncClient", http_factory)
        patch.setattr(mcp_client, "Client", sdk_factory)
        patch.setattr(mcp_client, "sleep", lambda _: None)
        try:
            with MCPClientManager(servers, collect_logs=enabled, log_level="info" if enabled else None) as manager:
                context = register(manager, servers)
                client = manager.get(ID)
                if case == "reuse":
                    assert manager.connect(ID) is client
                    wire.idle.set()
                    client._portal.call(asyncio.sleep, 0.04)
                try:
                    result = execute_mcp_tool(context, servers, manager, NAME, ARGS, confirm=lambda _: True,
                                              progress=enabled, events=EventEmitter(bus))
                except KeyboardInterrupt:
                    outcomes.append(["interrupted"])
                else:
                    outcomes.append([result.status.value, result.reason, result.permitted_requests])
        except MCPClientError as error:
            if case not in {"server_request", "transport_error"}:
                raise
            outcomes.append(["manager_cleanup", error.reason])
    return {"modern": modern, "streaming": streaming, "case": case, "enabled": enabled,
            "outcomes": outcomes, "rows": rows, "dispatch": wire.dispatched, "sdk_handler": normalized,
            "clients_closed": all(client.is_closed for client in clients),
            "streams_closed": all(stream.closed for stream in wire.streams)}


if __name__ == "__main__":
    for case in [(True, False, "standard"), (False, False, "standard"),
                 (True, True, "standard", True), (False, True, "reuse", True),
                 (True, False, "pagination"), (True, False, "guard_rejection"),
                 (True, False, "error_null_id"), (True, False, "transport_error"),
                 (False, True, "server_request"), (True, False, "retry"),
                 (True, True, "interrupt", True)]:
        print(json.dumps(probe(*case)), flush=True)
