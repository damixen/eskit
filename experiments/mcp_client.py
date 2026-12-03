
import asyncio
import json
import os
import time

import httpx2

from mcp import Client
from mcp.client.streamable_http import streamable_http_client


def print_result(result, elapsed, show_full=True):
    payload = result.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
    )

    serialized = json.dumps(payload, ensure_ascii=False)

    if show_full:
        print(json.dumps(payload, indent=2, ensure_ascii=False))

    print(f"Elapsed: {elapsed:.3f}s")
    print(f"Result size: {len(serialized.encode('utf-8')):,} bytes")


async def main():
    url = os.environ["MCP_URL"]
    token = os.environ.get("MCP_AUTH_TOKEN")

    headers = {}

    if token:
        headers["X-Require-Whisk-Auth"] = token

    async with httpx2.AsyncClient(
        headers=headers,
        timeout=httpx2.Timeout(30.0),
        follow_redirects=False,
    ) as http_client:

        transport = streamable_http_client(
            url,
            http_client=http_client,
        )

        started = time.perf_counter()

        async with Client(
            transport,
            mode="auto",
            read_timeout_seconds=30.0,
            cache=None,
        ) as client:

            print("\n=== Connection ===")
            print("Connected")
            print(f"Elapsed: {time.perf_counter() - started:.3f}s")

            print("\n=== Tool Discovery ===")

            started = time.perf_counter()
            result = await client.list_tools()
            elapsed = time.perf_counter() - started

            print_result(result, elapsed)

            print("\n=== Echo ===")

            started = time.perf_counter()

            result = await client.call_tool(
                "echo",
                {"message": "Hello from ESKit!"},
            )

            elapsed = time.perf_counter() - started
            print_result(result, elapsed)

            print("\n=== Telemetry ===")

            started = time.perf_counter()

            result = await client.call_tool(
                "get_honeypot_telemetry",
                {
                    "host_id": "hp-do-sfo3",
                    "start_date": "2026-11-29",
                    "end_date": "2026-11-29",
                },
            )

            elapsed = time.perf_counter() - started
            print_result(result, elapsed, show_full=False)

            for item in result.content:
                if item.type != "text":
                    continue

                try:
                    data = json.loads(item.text)
                    print("Host:", data.get("host_id"))
                    print("Requested days:", data.get("requested_days"))
                    print("Available days:", data.get("available_days"))
                    print("Missing dates:", data.get("missing_dates"))
                    print("Cache:", data.get("_cache_summary"))

                    for report in data.get("data", []):
                        print(
                            report.get("date"),
                            "Events:", report.get("events"),
                        )

                except json.JSONDecodeError:
                    print(item.text)


if __name__ == "__main__":
    asyncio.run(main())
