"""0078 synthetic probes for a Response subclass at the transport boundary."""

import asyncio
from contextlib import aclosing
import gzip
import json
import logging

import httpx2
from pytest import MonkeyPatch

from eskit.clients.mcp_protocol import JSONCapture, SSECapture
from experiments import mcp_decoded_boundary_probe as decoded


class TapResponse(httpx2.Response):
    row = None
    parser = None

    def configure(self, row):
        self.row = row
        parser_type = SSECapture if self.headers["content-type"] == "text/event-stream" else JSONCapture
        self.parser = parser_type(decoded.Collector(row), {})

    def observe(self, operation, *args, **kwargs):
        try:
            operation(*args, **kwargs)
        except Exception:
            self.row["omissions"].append("observer_failure")
            self.parser = None

    async def aiter_bytes(self, chunk_size=None):
        if self.parser is None:
            async with aclosing(super().aiter_bytes(chunk_size)) as chunks:
                async for chunk in chunks:
                    yield chunk
            return
        self.row["decoded_iterations"] += 1
        complete = False
        try:
            async with aclosing(super().aiter_bytes(chunk_size)) as chunks:
                async for chunk in chunks:
                    if self.parser is not None:
                        self.observe(self.parser.feed, chunk)
                    yield chunk
            complete = True
        finally:
            if self.parser is not None:
                self.observe(self.parser.finish, complete=complete)
            self.parser = None
            self.row["decoded_finished"].append(complete)


def adapt(response):
    # Preserve buffered/closed responses intact. Rebinding a consumed stream
    # would lose cached decoded bytes or revive a closed response.
    if response.is_closed or response.is_stream_consumed:
        return response
    return TapResponse(response.status_code, headers=response.headers.raw,
                       stream=response.stream, extensions=response.extensions)


def blank():
    return {"messages": [], "omissions": [], "decoded_iterations": 0, "decoded_finished": []}


def configure(response, row):
    row["hook_type"] = type(response).__name__
    row["hook_request_associated"] = response.request is not None
    try:
        content = response.content
    except httpx2.ResponseNotRead:
        row["buffered"] = False
        assert isinstance(response, TapResponse)
        response.configure(row)
    else:
        row["buffered"] = True
        # Buffered gzip fixtures use standard httpx2 decoding during construction.
        parser = JSONCapture(decoded.Collector(row), {})
        parser.feed(content)
        parser.finish(complete=True)


def mock_run(case, streaming, mode):
    if mode != "subclass":
        return decoded.run(case, streaming, mode == "instance")
    original_mock = httpx2.MockTransport
    original_client = httpx2.AsyncClient
    pending = {}

    def attach(response, row, enabled):
        if enabled:
            pending[id(response)] = row

    def transport(handler):
        async def send(request):
            original = await handler(request)
            row = pending.pop(id(original), None)
            response = adapt(original)
            if row is not None:
                row["transport_type"] = type(response).__name__
                pending[id(response)] = row
            return response
        return original_mock(send)

    def client(**kwargs):
        async def hook(response):
            row = pending.pop(id(response), None)
            if row is not None:
                configure(response, row)
        kwargs["event_hooks"].setdefault("response", []).append(hook)
        return original_client(**kwargs)

    with MonkeyPatch.context() as patch:
        patch.setattr(decoded, "attach", attach)
        patch.setattr(httpx2, "MockTransport", transport)
        patch.setattr(httpx2, "AsyncClient", client)
        result = decoded.run(case, streaming, True)
    assert not pending
    return result


class LoopbackTransport(httpx2.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        original = await super().handle_async_request(request)
        candidate = adapt(original)
        assert isinstance(candidate, TapResponse) and candidate.stream is original.stream
        return candidate


async def loopback():
    payload = b'{"jsonrpc":"2.0","id":1,"result":{"fixture":true}}'
    compressed = gzip.compress(payload)
    counts = {"connections": 0, "requests": 0}
    disconnected = asyncio.Event()

    async def serve(reader, writer):
        counts["connections"] += 1
        try:
            while True:
                try:
                    await reader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError:
                    break
                counts["requests"] += 1
                writer.write(b"HTTP/1.1 200 Fixture\r\nTransfer-Encoding: chunked\r\n"
                             b"Content-Encoding: gzip\r\nContent-Type: application/json\r\n"
                             b"X-Fixture: one\r\nX-Fixture: two\r\n\r\n")
                for part in (compressed[:9], compressed[9:17], compressed[17:]):
                    writer.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                    await writer.drain()
                    await asyncio.sleep(0)
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    results = []

    async def hook(response):
        row = blank()
        configure(response, row)
        assert response.headers.get_list("x-fixture") == ["one", "two"]
        assert response.http_version == "HTTP/1.1" and response.reason_phrase == "Fixture"
        results.append(row)

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with httpx2.AsyncClient(transport=LoopbackTransport(), trust_env=False,
                                      event_hooks={"response": [hook]}) as client:
            for _ in range(2):
                async with client.stream("GET", f"http://127.0.0.1:{port}/fixture") as response:
                    assert await response.aread() == payload
                    assert response.is_closed and response.elapsed.total_seconds() >= 0
        await asyncio.wait_for(disconnected.wait(), timeout=3)
    assert counts == {"connections": 1, "requests": 2}
    assert all(row["decoded_finished"] == [True] and len(row["messages"]) == 1 for row in results)
    return {"case": "loopback_chunked_gzip", **counts, "responses": results}


def main():
    cases = {"standard": False, "gzip_json": False, "gzip_sse": True, "buffered_gzip": False,
             "extra_fields": False, "error_null_id": False, "invalid_json": False, "long_lived": True,
             "gzip_cancel": True, "guard_rejection": False, "retry": False, "transport_error": False}
    for case, streaming in cases.items():
        results = {mode: mock_run(case, streaming, mode) for mode in ("off", "instance", "subclass")}
        for key in ("outcomes", "dispatch", "clients_closed", "streams_closed", "gzip_streams"):
            assert all(row[key] == results["off"][key] for row in results.values()), (case, key)
        for key in ("messages", "omissions", "decoded_iterations", "decoded_finished", "buffered"):
            assert [row[key] for row in results["instance"]["decoded"]] == [
                row[key] for row in results["subclass"]["decoded"]], (case, key)
        for mode, result in results.items():
            for item in result["sdk_stream"]:
                error = (item["message"] or {}).get("error")
                if error:
                    error.pop("message", None)
            print(json.dumps({"mode": mode, **result}), flush=True)
    print(json.dumps(asyncio.run(loopback())), flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    main()
