"""Standalone experiment: session-scoped MCP client with a synchronous facade."""
import json
import os
import time
from contextlib import ExitStack, asynccontextmanager

import httpx2
from anyio.from_thread import start_blocking_portal
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


class MCPClient:
    def __init__(self, url, headers=None, timeout=30.0):
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        self._stack = None
        self._portal = None
        self._client = None

    @asynccontextmanager
    async def _session(self):
        async with httpx2.AsyncClient(
            headers=self.headers,
            timeout=httpx2.Timeout(self.timeout),
            follow_redirects=False,
        ) as http_client:
            transport = streamable_http_client(self.url, http_client=http_client)
            async with Client(
                transport, mode="auto",
                read_timeout_seconds=self.timeout, cache=None,
            ) as client:
                yield client

    def __enter__(self):
        if self._stack is not None:
            raise RuntimeError("MCP client is already open")
        with ExitStack() as stack:
            portal = stack.enter_context(start_blocking_portal(backend="asyncio"))
            client = stack.enter_context(
                portal.wrap_async_context_manager(self._session())
            )
            self._stack = stack.pop_all()
            self._portal = portal
            self._client = client
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if self._stack is not None:
                return self._stack.__exit__(exc_type, exc_value, traceback)
        finally:
            self._stack = self._portal = self._client = None

    def list_tools(self):
        if self._client is None:
            raise RuntimeError("MCP client is not open")
        return self._portal.call(self._client.list_tools)

    def call_tool(self, name, arguments=None):
        if self._client is None:
            raise RuntimeError("MCP client is not open")
        return self._portal.call(self._client.call_tool, name, arguments)


def print_result(result, elapsed, show_full=True):
    payload = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    serialized = json.dumps(payload, ensure_ascii=False)
    if show_full:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"Elapsed: {elapsed:.3f}s")
    print(f"Result size: {len(serialized.encode('utf-8')):,} bytes")


def main():
    url = os.environ["MCP_URL"]
    token = os.environ.get("MCP_AUTH_TOKEN")
    headers = {"X-Require-Whisk-Auth": token} if token else {}
    started = time.perf_counter()
    with MCPClient(url, headers) as client:
        print("\n=== Connection ===")
        print(f"Connected in {time.perf_counter() - started:.3f}s")
        print("\n=== Tool Discovery ===")
        started = time.perf_counter()
        result = client.list_tools()
        print_result(result, time.perf_counter() - started)
        for i in range(2):
            print(f"\n=== Echo {i + 1} ===")
            started = time.perf_counter()
            result = client.call_tool("echo", {"message": f"Hello from ESKit! #{i + 1}"})
            print_result(result, time.perf_counter() - started)
            if result.is_error:
                raise RuntimeError("Echo tool returned an error")
            if i == 0:
                print("Simulating synchronous agent work (2 seconds)...")
                time.sleep(2)
        print("\n=== Telemetry ===")
        started = time.perf_counter()
        result = client.call_tool("get_honeypot_telemetry", {
            "host_id": "hp-do-sfo3",
            "start_date": "2026-11-29",
            "end_date": "2026-11-29",
        })
        print_result(result, time.perf_counter() - started, show_full=False)
        if result.is_error:
            raise RuntimeError("Telemetry tool returned an error")
        for item in result.content:
            if item.type != "text":
                continue
            try:
                data = json.loads(item.text)
            except json.JSONDecodeError:
                print(item.text)
                continue
            if not isinstance(data, dict):
                print(data)
                continue
            for key in ("host_id", "requested_days", "available_days", "missing_dates", "_cache_summary"):
                print(f"{key}: {data.get(key)}")
            for report in data.get("data", []):
                print(report.get("date"), "Events:", report.get("events"))
        print("\n=== Closing session ===")
        started = time.perf_counter()
    print(f"Closed in {time.perf_counter() - started:.3f}s")


if __name__ == "__main__":
    main()
