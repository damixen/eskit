"""Synthetic comparison of raw HTTP, decoded bytes, and MCP transport output."""

import asyncio
import gzip
from importlib.metadata import version
import json
import logging

import httpx2
from mcp.types import jsonrpc_message_adapter
from pytest import MonkeyPatch

from eskit.clients.mcp_protocol import JSONCapture, SSECapture
from experiments import mcp_sdk_stream_probe as previous


class Tail(httpx2.AsyncByteStream):
    def __init__(self, source):
        self.source = source

    async def __aiter__(self):
        async for chunk in self.source:
            yield chunk
        await asyncio.Event().wait()

    async def aclose(self):
        await self.source.aclose()


class Collector:
    def __init__(self, row):
        self.row = row

    def message(self, raw, **fields):
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            self.omit("invalid_json")
        else:
            self.row["messages"].append(value)

    def omit(self, reason):
        self.row["omissions"].append(reason)


def attach(response, row, enabled):
    media = response.headers["content-type"]
    parser = (SSECapture if media == "text/event-stream" else JSONCapture)(Collector(row), {})
    try:
        buffered = response.content
    except httpx2.ResponseNotRead:
        row["buffered"] = False
    else:
        row["buffered"] = True
        if enabled:
            parser.feed(buffered)
            parser.finish(complete=True)
        return
    if not enabled:
        return

    original = response.aiter_bytes

    async def decoded(chunk_size=None):
        row["decoded_iterations"] += 1
        iterator = original(chunk_size)
        complete = False
        try:
            async for chunk in iterator:
                parser.feed(chunk)
                yield chunk
            complete = True
        finally:
            try:
                await iterator.aclose()
            finally:
                parser.finish(complete=complete)
                row["decoded_finished"].append(complete)

    # Experiment only. httpx2 exposes the iterator, but no decoded observer hook.
    response.aiter_bytes = decoded


def run(case, streaming, enabled):
    rows = []
    wire_type = previous.Wire
    underlying_case = {"buffered_gzip": "standard", "long_lived": "standard",
                       "gzip_cancel": "interrupt"}.get(case, case)

    class Wire(wire_type):
        def __init__(self, modern, streaming, _case):
            super().__init__(modern, streaming, underlying_case)

        async def respond(self, request):
            response = await super().respond(request)
            payload = json.loads(request.content) if request.content else {}
            if payload.get("method") != "tools/call":
                return response
            if case == "buffered_gzip":
                response = httpx2.Response(200, content=gzip.compress(response.content), headers={
                    "content-type": "application/json", "content-encoding": "gzip",
                })
            if case in {"long_lived", "gzip_cancel"}:
                source = Tail(response.stream) if case == "long_lived" else response.stream
                compressed = previous.GzipChunks(source)
                self.compressed.append(compressed)
                response = httpx2.Response(200, headers={
                    "content-type": "text/event-stream", "content-encoding": "gzip",
                }, stream=compressed)

            row = {"channel": "post", "http_status": response.status_code, "request_id": payload["id"],
                   "messages": [], "omissions": [], "decoded_iterations": 0, "decoded_finished": []}
            rows.append(row)
            attach(response, row, enabled)
            return response

    with MonkeyPatch.context() as patch:
        patch.setattr(previous, "Wire", Wire)
        result = previous.probe(True, streaming, "interrupt" if case == "gzip_cancel" else case,
                                tapped=enabled, http_capture=enabled, notifications=streaming)
    result.update(case=case, decoded=rows)
    return result


def main():
    cases = {"gzip_json": False, "gzip_sse": True, "buffered_gzip": False, "extra_fields": False,
             "error_null_id": False, "invalid_json": False, "long_lived": True, "gzip_cancel": True,
             "guard_rejection": False}
    print(json.dumps({"versions": {name: version(name) for name in ("mcp", "httpx2", "anyio")}}))
    for case, streaming in cases.items():
        baseline = run(case, streaming, False)
        observed = run(case, streaming, True)
        for key in ("outcomes", "dispatch", "clients_closed", "streams_closed", "gzip_streams"):
            assert baseline[key] == observed[key], (case, key)
        assert observed["clients_closed"] and observed["streams_closed"]
        assert all(pair == [1, 1] for pair in observed["gzip_streams"])
        if case == "guard_rejection":
            assert not observed["decoded"]
        else:
            row, = observed["decoded"]
            assert row["decoded_iterations"] == (0 if row["buffered"] else 1)
            if case == "invalid_json":
                assert row["omissions"] == ["invalid_json"] and not row["messages"]
            elif case == "gzip_cancel":
                assert not any("result" in message for message in row["messages"])
            elif case == "error_null_id":
                assert row["messages"][0]["id"] is None
            elif case == "extra_fields":
                original = row["messages"][0]
                typed = jsonrpc_message_adapter.validate_python(original, by_name=False)
                direct = jsonrpc_message_adapter.validate_json(json.dumps(original), by_name=False)
                assert typed == direct and "fixtureExtension" in original
                assert "fixtureExtension" not in typed.model_dump()
            else:
                assert any("result" in message for message in row["messages"])
        for result in (baseline, observed):
            # Keep shapes and codes, never persist parse-error excerpts.
            for item in result["sdk_stream"]:
                error = (item["message"] or {}).get("error")
                if error:
                    error.pop("message", None)
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    main()
