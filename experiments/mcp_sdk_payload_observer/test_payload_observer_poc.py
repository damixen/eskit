import asyncio
import gzip
import json

import httpx2
import pytest
from mcp.client.streamable_http import (
    InboundPayloadContext,
    RequestContext,
    StreamableHTTPTransport,
    streamable_http_client,
)
from mcp.shared.message import ClientMessageMetadata, SessionMessage
from mcp_types import JSONRPCRequest

URL = "https://fixture.invalid/mcp"
REQUEST = SessionMessage(JSONRPCRequest(jsonrpc="2.0", id=7, method="tools/list"))
OK = b'{"jsonrpc":"2.0","id":7,"result":{"tools":[]},"extension":null}'
ERROR = b'{"jsonrpc":"2.0","id":null,"error":{"code":-32602,"message":"fixture"}}'
NOTE = '{"jsonrpc":"2.0","method":"notifications/message","params":{"label":"café"}}'
SERVER_REQUEST = '{"jsonrpc":"2.0","id":"server","method":"roots/list"}'


class Body(httpx2.AsyncByteStream):
    def __init__(self, data, *, failure=False, wait=False):
        self.parts = [data[i:i + 5] for i in range(0, len(data), 5)]
        self.failure = failure
        self.wait = wait
        self.pulls = self.closes = 0
        self.blocked = asyncio.Event()

    async def __aiter__(self):
        for part in self.parts:
            self.pulls += 1
            yield part
        if self.failure:
            raise httpx2.ReadError("fixture")
        if self.wait:
            self.blocked.set()
            await asyncio.Event().wait()

    async def aclose(self):
        self.closes += 1


class Sink:
    def __init__(self, after=None):
        self.messages = []
        self.after = after

    async def send(self, item):
        self.messages.append(item)
        if self.after is not None:
            self.after()


def sse(text):
    return ("\n".join("data: " + line for line in text.splitlines()) + "\n\n").encode()


def payloads(scenario):
    if scenario == "json":
        return [(200, "application/json", OK, "identity")]
    if scenario == "buffered":
        return [(200, "application/json", OK, "buffered")]
    if scenario == "gzip_json":
        return [(200, "application/json", OK, "gzip")]
    if scenario == "duplicates":
        return [(200, "application/json", OK.replace(b'"id":7', b'"id":4,"id":7'), "identity")]
    if scenario == "null_error":
        return [(400, "application/json", ERROR, "identity")]
    if scenario in {"parse_error", "read_error"}:
        return [(200, "application/json", b'{"fixture":', scenario)]
    if scenario in {"gzip_sse", "sse"}:
        body = b"id: prime\n\nevent: ignored\ndata: ignored\n\n"
        body += sse(NOTE) + sse('{"jsonrpc":"2.0",\n"id":99,"result":{}}')
        return [(200, "text/event-stream", body, "gzip" if scenario == "gzip_sse" else "wait")]
    if scenario == "more":
        return [(202, "application/json", OK, "identity")]
    if scenario == "media":
        return [(200, "text/plain", OK, "identity")]
    if scenario == "reconnect":
        return [(200, "text/event-stream", b"id: first\nretry: 0\n\n", "identity"),
                (200, "text/event-stream", sse(OK.decode().replace('"id":7', '"id":99')), "identity")]
    if scenario == "resume":
        return [(200, "text/event-stream", sse(OK.decode().replace('"id":7', '"id":99')), "identity")]
    if scenario == "session":
        return [(200, "text/event-stream", sse(NOTE) + sse(SERVER_REQUEST), "identity")]
    if scenario == "truncated":
        return [(200, "text/event-stream", b"data: " + OK, "identity")]
    if scenario == "oversized":
        return [(200, "text/event-stream", sse("x" * 1000), "identity")]
    if scenario == "cancel":
        return [(200, "text/event-stream", sse(NOTE) + b"data: unfinished", "wait")]
    raise AssertionError(scenario)


async def run(scenario, mode):
    scripted = payloads(scenario)
    bodies, requests, calls = [], [], []

    def handler(request):
        requests.append((request.method, request.content, request.headers.get("last-event-id")))
        status, media, data, flavour = scripted[len(requests) - 1]
        headers = {"content-type": media}
        if flavour == "buffered":
            return httpx2.Response(status, content=data, headers=headers)
        if flavour == "gzip":
            data = gzip.compress(data)
            headers["content-encoding"] = "gzip"
        body = Body(data, failure=flavour == "read_error", wait=flavour == "wait")
        bodies.append(body)
        return httpx2.Response(status, headers=headers, stream=body)

    def observer(payload, context):
        calls.append((payload, context))
        if mode == "raise":
            raise ValueError("synthetic observer error")

    kwargs = {
        "inbound_payload_observer": None if mode == "off" else observer,
        "max_sse_event_size": 128 if scenario == "oversized" else 4096,
    }
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False) as client:
        if scenario in {"json", "gzip_json", "buffered", "duplicates", "null_error", "gzip_sse"}:
            async with streamable_http_client(URL, http_client=client, **kwargs) as (reader, writer):
                async with asyncio.timeout(2):
                    await writer.send(REQUEST)
                    count = 2 if scenario == "gzip_sse" else 1
                    messages = [await reader.receive() for _ in range(count)]
        else:
            transport = StreamableHTTPTransport(URL, **kwargs)
            sink = Sink()
            ctx = RequestContext(client, None, REQUEST, None, sink)
            if scenario == "session":
                transport.session_id = "fixture"
                sink.after = lambda: setattr(transport, "session_id", None)
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr("mcp.client.streamable_http.DEFAULT_RECONNECTION_DELAY_MS", 0)
                    await transport.handle_get_stream(client, sink)
            elif scenario == "resume":
                ctx.metadata = ClientMessageMetadata(resumption_token="prior")
                await transport._handle_resumption_request(ctx)
            elif scenario == "cancel":
                task = asyncio.create_task(transport._handle_post_request(ctx))
                async with asyncio.timeout(2):
                    while not bodies:
                        await asyncio.sleep(0)
                    await bodies[0].blocked.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif scenario == "read_error":
                with pytest.raises(httpx2.ReadError, match="fixture"):
                    await transport._handle_post_request(ctx)
            else:
                await transport._handle_post_request(ctx)
            messages = sink.messages
    assert all(body.closes == 1 for body in bodies)
    return requests, [(b.pulls, b.closes) for b in bodies], [
        m.message.model_dump(exclude_unset=True) for m in messages
    ], calls


@pytest.mark.parametrize("scenario", [
    "json", "buffered", "gzip_json", "duplicates", "null_error", "parse_error", "read_error",
    "sse", "gzip_sse", "more", "media", "reconnect", "resume", "session", "truncated", "oversized", "cancel",
])
def test_parity(scenario):
    off, on, raising = (asyncio.run(run(scenario, mode)) for mode in ("off", "on", "raise"))
    assert off[:3] == on[:3] == raising[:3]
    assert not off[3]
    assert on[3] == raising[3]
    calls = on[3]
    if scenario in {"more", "media", "read_error", "truncated", "oversized"}:
        assert calls == []
    elif scenario in {"json", "gzip_json", "buffered"}:
        assert calls == [(OK, InboundPayloadContext("json", "post", 200, 7))]
        assert "extension" not in on[2][0]
    elif scenario == "duplicates":
        assert b'"id":4,"id":7' in calls[0][0]
        assert on[2][0]["id"] == 7
    elif scenario == "null_error":
        assert calls == [(ERROR, InboundPayloadContext("json", "post", 400, 7))]
        assert on[2][0]["id"] == 7
    elif scenario == "parse_error":
        assert calls == [(b'{"fixture":', InboundPayloadContext("json", "post", 200, 7))]
        assert on[2][0]["error"]["code"] == -32700
    elif scenario in {"sse", "gzip_sse"}:
        assert len(calls) == 2 and calls[0][0] == NOTE
        assert '\n' in calls[1][0] and json.loads(calls[1][0])["id"] == 99
        assert all(c == InboundPayloadContext("sse", "post", 200, 7) for _, c in calls)
        assert on[2][-1]["id"] == 7
    elif scenario in {"resume", "reconnect"}:
        assert len(calls) == 1 and json.loads(calls[0][0])["id"] == 99
        assert calls[0][1] == InboundPayloadContext("sse", "request_resume", 200, 7)
        assert on[2][-1]["id"] == 7 and on[0][-1][-1] in {"prior", "first"}
    elif scenario == "session":
        assert calls == [(text, InboundPayloadContext("sse", "session_stream", 200, None))
                         for text in (NOTE, SERVER_REQUEST)]
    elif scenario == "cancel":
        assert calls == [(NOTE, InboundPayloadContext("sse", "post", 200, 7))]
        assert len(on[2]) == 1


@pytest.mark.parametrize("modern", [False, True])
def test_auto_negotiation(modern):
    from mcp import Client
    from mcp_types.version import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION

    async def negotiate(enabled):
        requests, captures = [], []

        def handler(request):
            body = json.loads(request.content)
            method = body["method"]
            requests.append(body)
            reply = {"jsonrpc": "2.0", "id": body.get("id")}
            if method == "server/discover" and modern:
                reply["result"] = {"supportedVersions": [LATEST_MODERN_VERSION], "capabilities": {"tools": {}}}
            elif method == "server/discover":
                reply["error"] = {"code": -32601, "message": "fixture"}
            elif method == "initialize":
                reply["result"] = {"protocolVersion": LATEST_HANDSHAKE_VERSION, "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "fixture", "version": "1"}}
            else:
                assert method == "notifications/initialized"
                return httpx2.Response(202)
            return httpx2.Response(200, json=reply)

        def observer(payload, ctx):
            captures.append((json.loads(payload), ctx))

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False) as http:
            transport = streamable_http_client(URL, http_client=http,
                                               inbound_payload_observer=observer if enabled else None)
            async with asyncio.timeout(2):
                async with Client(transport, mode="auto") as client:
                    version = client.protocol_version
        return requests, version, captures

    off, on = (asyncio.run(negotiate(enabled)) for enabled in (False, True))
    assert off[:2] == on[:2]
    assert not off[2]
    assert len(on[2]) == (1 if modern else 2)
    assert [data["id"] for data, _ in on[2]] == [p["id"] for p in on[0] if "id" in p]
