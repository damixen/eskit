"""Observe the installed SDK transport streams in place, using synthetic HTTP only."""

import asyncio
from contextlib import asynccontextmanager
import json
from threading import get_ident
import zlib

import httpx2
from pytest import MonkeyPatch

from eskit.ai.mcp_execution import execute_mcp_tool
from eskit.clients import mcp_client
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter, MCP_PROGRESS_RECEIVED
from eskit.events.registry import EventRegistry
from eskit.tests.test_mcp_controlled_invocation import ARGS, ID, NAME, register
from experiments.mcp_protocol_probe import ProtocolWire


class GzipChunks(httpx2.AsyncByteStream):
    def __init__(self, source):
        self.source = source
        self.iterations = 0
        self.closed = 0

    async def __aiter__(self):
        self.iterations += 1
        encoder = zlib.compressobj(wbits=31)
        async for chunk in self.source:
            data = encoder.compress(chunk) + encoder.flush(zlib.Z_SYNC_FLUSH)
            middle = len(data) // 2
            yield data[:middle]
            yield data[middle:]
        yield encoder.flush()

    async def aclose(self):
        self.closed += 1
        await self.source.aclose()


class Body(httpx2.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        for part in (self.data[:9], self.data[9:]):
            yield part


class Wire(ProtocolWire):
    def __init__(self, modern, streaming, case):
        super().__init__(modern, streaming, case)
        self.compressed = []

    async def respond(self, request):
        response = await super().respond(request)
        message = json.loads(request.content) if request.content else {}
        if message.get("method") != "tools/call":
            return response
        if self.probe_case in ("gzip_json", "gzip_sse"):
            source = Body(response.content) if response.is_stream_consumed else response.stream
            tap = GzipChunks(source)
            self.compressed.append(tap)
            return httpx2.Response(200, headers={
                "content-type": response.headers["content-type"], "content-encoding": "gzip",
                "transfer-encoding": "chunked",
            }, stream=tap)
        if self.probe_case == "invalid_json":
            return httpx2.Response(200, headers={"content-type": "application/json"}, stream=Body(b'{"bad":'))
        if self.probe_case == "extra_fields":
            payload = response.json()
            payload["fixtureExtension"] = {"name": "extra"}
            payload["result"]["_meta"] = {"fixture/name": {"value": 1}}
            payload["result"]["fixtureResultExtension"] = {"value": 2}
            return httpx2.Response(200, json=payload)
        return response


class StreamProxy:
    def __init__(self, stream, observe):
        self.stream, self.observe = stream, observe

    def __getattr__(self, name):
        # The SDK dispatcher reads last_context on this stream after each item.
        return getattr(self.stream, name)

    async def __aenter__(self):
        await self.stream.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.stream.__aexit__(*exc)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.stream.__anext__()
        self.observe(item)
        return item

    async def send(self, item):
        self.observe(item)
        await self.stream.send(item)


def probe(modern, streaming, case, *, tapped=True, http_capture=True, notifications=False):
    wire = Wire(modern, streaming, case)
    owner = get_ident()
    registry = EventRegistry()
    bus = EventBus()
    messages, observed, outcomes = [], [], []
    original_transport = mcp_client.streamable_http_client
    original_http = httpx2.AsyncClient

    def capture(direction, item):
        meta = getattr(item, "metadata", None)
        body = getattr(item, "message", None)
        messages.append({
            "direction": direction, "on_owner": get_ident() == owner,
            "message": body.model_dump(mode="json", by_alias=True, exclude_unset=True) if body is not None else None,
            "exception_type": type(item).__name__ if isinstance(item, Exception) else None,
            "metadata_type": type(meta).__name__ if meta is not None else None,
            "related_id": getattr(meta, "related_request_id", None),
        })

    @asynccontextmanager
    async def transport(*args, **kwargs):
        async with original_transport(*args, **kwargs) as (read, write):
            yield StreamProxy(read, lambda item: capture("inbound", item)), StreamProxy(
                write, lambda item: capture("submitted", item),
            )

    async def reject(request):
        if request.headers.get("Mcp-Method") == "tools/call":
            body = json.loads(request.content)
            body["params"]["arguments"] = {"value": "fixture mutation"}
            request._content = json.dumps(body).encode()

    clients = []

    def http_factory(**kwargs):
        if case == "guard_rejection":
            kwargs["event_hooks"]["request"].insert(0, reject)
        client = original_http(transport=httpx2.MockTransport(wire.respond), **kwargs)
        clients.append(client)
        return client

    def listen(event):
        kind = registry.get_type(event.type_id)
        if kind.startswith("mcp.protocol."):
            observed.append({"kind": kind, "data": event.data, "on_owner": get_ident() == owner})
        if kind in ("mcp.connection_completed", "mcp.connection_retry"):
            observed.append({"kind": kind, "data": event.data, "on_owner": get_ident() == owner})
        if case == "interrupt" and event.type_id == MCP_PROGRESS_RECEIVED:
            raise KeyboardInterrupt

    bus.subscribe(listen)
    events = EventEmitter(bus)
    servers = {ID: {"url": "https://fixture.invalid/mcp", "context": ID, "description": "Fixture."}}
    with MonkeyPatch.context() as patch:
        patch.setattr(httpx2, "AsyncClient", http_factory)
        patch.setattr(mcp_client, "sleep", lambda _: None)
        if tapped:
            patch.setattr(mcp_client, "streamable_http_client", transport)
        try:
            with MCPClientManager(
                servers, events=events, call_id="fixture-call", trace_protocol=http_capture,
                collect_logs=notifications, log_level="info" if notifications else None,
            ) as manager:
                context = register(manager, servers)
                client = manager.get(ID)
                if case == "reuse":
                    assert manager.connect(ID) is client
                    wire.idle.set()
                    client._portal.call(asyncio.sleep, 0.04)
                try:
                    result = execute_mcp_tool(
                        context, servers, manager, NAME, ARGS, confirm=lambda _: True,
                        progress=notifications, events=events,
                    )
                except KeyboardInterrupt:
                    outcomes.append(["interrupted"])
                else:
                    outcomes.append([result.status.value, result.reason, result.permitted_requests])
        except MCPClientError as error:
            if case not in {"server_request", "transport_error"}:
                raise
            outcomes.append(["manager_cleanup", error.reason])
    return {
        "case": case, "modern": modern, "streaming": streaming, "tapped": tapped, "http_capture": http_capture,
        "outcomes": outcomes, "dispatch": wire.dispatched, "sdk_stream": messages, "http_events": observed,
        "clients_closed": all(client.is_closed for client in clients),
        "streams_closed": all(stream.closed for stream in wire.streams),
        "gzip_streams": [[stream.iterations, stream.closed] for stream in wire.compressed],
    }


if __name__ == "__main__":
    for modern, streaming, case, notifications in [
        (True, False, "standard", False), (True, False, "gzip_json", False),
        (True, True, "standard", True), (True, True, "gzip_sse", True),
        (False, True, "reuse", True), (True, False, "extra_fields", False),
        (True, False, "error_null_id", False), (True, False, "invalid_json", False),
        (False, True, "server_request", False), (True, False, "guard_rejection", False),
        (True, False, "retry", False), (True, True, "interrupt", True),
    ]:
        print(json.dumps(probe(modern, streaming, case, notifications=notifications)), flush=True)
    for case, streaming, notifications in [("standard", False, False), ("gzip_sse", True, True)]:
        print(json.dumps(probe(True, streaming, case, tapped=False, http_capture=False,
                               notifications=notifications)), flush=True)
