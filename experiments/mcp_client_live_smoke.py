"""Opt-in live smoke test for production ESKit MCP infrastructure.
Run from ESKit root: .venv/bin/python -m experiments.mcp_client_live_smoke
Requires MCP_URL; MCP_AUTH_TOKEN is optional for public endpoints.
Never prints credentials, URLs, raw responses or exception text.
"""
import os
import sys

from eskit.clients.mcp_client import MCPClient
from eskit.clients.mcp_client_manager import MCPClientManager


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def echo(client, label):
    result = client.call_tool("echo", {"message": label})
    check(not result.is_error, "Echo returned a tool error")
    check(any(label in item.text for item in result.content
              if item.type == "text"), "Echo payload mismatch")
    print(f"  Echo OK: {label}")


def discover(client):
    result = client.list_tools()
    names = {tool.name for tool in result.tools}
    check({"echo", "get_honeypot_telemetry"} <= names,
          "Expected tools missing from first discovery page")
    print("  Expected tools discovered")


def main():
    url = os.environ.get("MCP_URL")
    if not url:
        print("Set MCP_URL before running this opt-in test.", file=sys.stderr)
        return 2
    token = os.environ.get("MCP_AUTH_TOKEN")
    headers = {"X-Require-Whisk-Auth": token} if token else {}
    servers = {
        name: {
            "enabled": True, "context": f"smoke_{name}",
            "transport": "streamable_http", "url": url,
            "description": "Live smoke test",
            "headers": {"X-Require-Whisk-Auth": "${MCP_AUTH_TOKEN}"} if token else {},
        } for name in ("a", "b")
    }
    stage = "standalone context manager"
    try:
        print("1. Standalone context manager")
        with MCPClient(url, headers=headers) as client:
            discover(client)
            echo(client, "standalone context")
        check(not client.is_connected, "Standalone client remained open")

        stage = "explicit lifecycle"
        print("2. Explicit lifecycle")
        client = MCPClient(url, headers=headers)
        check(not client.is_connected, "Constructor connected unexpectedly")
        try:
            client.connect()
            client.connect()
            echo(client, "explicit lifecycle")
        finally:
            client.close()
            client.close()
        check(not client.is_connected, "Explicit close failed")

        stage = "managed lifecycle"
        print("3. Managed clients and credential interpolation")
        manager = MCPClientManager(servers)
        with manager:
            a = manager.connect("a")
            b = manager.connect("b")
            check(a is not b, "Distinct server IDs reused same client")
            check(manager.connect("a") is a, "Client reuse failed")
            check(manager.get("a") is a, "Registry lookup failed")
            discover(a)
            discover(b)
            echo(a, "client a")
            echo(b, "client b")
            manager.disconnect("a")
            manager.disconnect("a")
            check(not a.is_connected, "Disconnected client remained open")
            echo(b, "b survives a disconnect")
            a2 = manager.connect("a")
            check(a2.is_connected, "Reconnect failed")
            echo(a2, "a reconnected")
        check(not a2.is_connected and not b.is_connected, "Manager cleanup failed")
        if token:
            check(servers["a"]["headers"]["X-Require-Whisk-Auth"] == "${MCP_AUTH_TOKEN}",
                  "Source configuration was modified")

        stage = "exception cleanup and manager reuse"
        print("4. Exception cleanup and manager reuse")
        class ExpectedError(Exception):
            pass
        try:
            with manager:
                c = manager.connect("a")
                echo(c, "manager reused")
                raise ExpectedError()
        except ExpectedError:
            pass
        else:
            raise AssertionError("Application exception was suppressed")
        check(not c.is_connected, "Exception cleanup failed")
        manager.close()
    except Exception as exc:
        print(f"FAIL: {stage} ({type(exc).__name__})", file=sys.stderr)
        # Only our own fixed assertion messages are safe to print.
        if type(exc) is AssertionError:
            print("A smoke-test assertion failed; inspect the stage locally.", file=sys.stderr)
        return 1
    print("All live smoke checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
