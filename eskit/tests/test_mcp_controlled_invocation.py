import asyncio
import json
from contextlib import contextmanager
from functools import partial
from unittest.mock import Mock

import httpx2
import pytest
from mcp import types
from mcp.client.session import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION

from eskit.ai.context import ActivationStatus, ContextToolBuilder, NativeContextLoader
from eskit.ai.mcp_context import MCPContextLoader
from eskit.ai.mcp_execution import MCPExecutionStatus as Status, execute_mcp_tool
from eskit.ai.mcp_invocation import execute_and_process_mcp_tool
from eskit.processing import ProcessingStatus
from eskit.clients import mcp_client, mcp_client_manager
from eskit.clients.mcp_client import MCPClient, MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager
from eskit.clients.mcp_invocation import GuardViolation, InvocationOutcome


URL = "https://fixture.invalid/mcp"
ID = "fixture"
NAME = "mcp__fixture__echo"
ARGS = {"value": "café"}


class NotificationStream(httpx2.AsyncByteStream):
    def __init__(self, ready):
        self.ready = ready

    async def __aiter__(self):
        await self.ready.wait()
        yield b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
        await asyncio.sleep(10)


class Wire:
    def __init__(self, modern=True, case="success", parameter=False):
        self.modern = modern
        self.case = case
        self.parameter = parameter
        self.methods = []
        self.calls = []
        self.clients = []
        self.release_notice = None
        self.simulated_effects = 0

    def definition(self):
        tool = {"name": "echo", "inputSchema": {
            "type": "object", "properties": {"value": {"type": "string"}},
            "required": ["value"],
        }}
        if self.parameter:
            tool["inputSchema"]["properties"]["value"]["x-mcp-header"] = "value"
        if self.case in {"schema", "remote_error"}:
            tool["outputSchema"] = {"type": "object", "required": ["expected"]}
        return tool

    async def respond(self, request):
        if request.method != "POST":
            self.methods.append(request.method)
            if request.method == "DELETE" and self.case == "cleanup_timeout":
                await asyncio.sleep(10)
            if request.method == "GET" and self.case == "notification":
                return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                       stream=NotificationStream(self.release_notice))
            return httpx2.Response(405)
        payload = json.loads(request.content)
        method = payload["method"]
        self.methods.append(method)
        reply = {"jsonrpc": "2.0", "id": payload.get("id")}
        headers = {}
        if method == "server/discover":
            if self.modern:
                reply["result"] = {"supportedVersions": [LATEST_MODERN_VERSION], "capabilities": {"tools": {}}}
            else:
                reply["error"] = {"code": -32601, "message": "Synthetic legacy resolution."}
        elif method == "initialize":
            reply["result"] = {
                "protocolVersion": LATEST_HANDSHAKE_VERSION, "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
            if self.case in {"notification", "cleanup_timeout"}:
                self.release_notice = asyncio.Event()
                headers["MCP-Session-Id"] = "fixture"
        elif method == "notifications/initialized":
            return httpx2.Response(202)
        elif method == "tools/list":
            reply["result"] = {"tools": [self.definition()]}
        elif method == "tools/call":
            self.calls.append((payload["params"], request.headers))
            if self.case == "mismatch":
                reply["error"] = {"code": types.HEADER_MISMATCH, "message": "Raw fixture response"}
                return httpx2.Response(400, json=reply)
            if self.case == "input":
                reply["result"] = {"resultType": "input_required", "requestState": "fixture"}
            else:
                self.simulated_effects += 1
                if self.case == "timeout":
                    await asyncio.sleep(1)
                reply["result"] = {
                    "content": [{"type": "text", "text": 42 if self.case == "malformed" else "fixture"}],
                    "isError": self.case == "remote_error",
                    "structuredContent": {"observed": True},
                }
                if self.case == "claimed_like":
                    reply["result"]["resultType"] = "fixture/unknown"
        else:
            pytest.fail(f"Unexpected fixture method {method}")
        if self.modern and "result" in reply:
            reply["result"] = {
                "resultType": "complete", "cacheScope": "private", "ttlMs": 0, **reply["result"],
            }
        return httpx2.Response(200, headers=headers, json=reply)

    @contextmanager
    def manager(self, monkeypatch, mutate=None):
        http_client = httpx2.AsyncClient

        def factory(**kwargs):
            if mutate:
                kwargs["event_hooks"]["request"].insert(0, mutate)
            client = http_client(transport=httpx2.MockTransport(self.respond), **kwargs)
            self.clients.append(client)
            return client

        monkeypatch.setattr(httpx2, "AsyncClient", factory)
        monkeypatch.setattr(mcp_client_manager, "MCPClient", partial(MCPClient, timeout=0.25))
        servers = {ID: {"url": URL, "context": ID, "description": "Fixture."}}
        with MCPClientManager(servers) as manager:
            yield manager, servers
        assert all(client.is_closed for client in self.clients)


def register(manager, servers):
    loader = MCPContextLoader(servers, manager)
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    assert builder.add_context(ID).status is ActivationStatus.LOADED
    return builder.get_context()


def run(context, servers, manager, confirm=lambda request: True):
    return execute_mcp_tool(context, servers, manager, NAME, ARGS, confirm=confirm)


@pytest.mark.parametrize(("modern", "parameter"), [(True, False), (False, False), (True, True)])
def test_real_sdk_controlled_calls_preserve_approved_values(monkeypatch, modern, parameter):
    wire = Wire(modern, parameter=parameter)
    with wire.manager(monkeypatch) as (manager, servers):
        snapshot = register(manager, servers)
        args = ARGS.copy()

        def confirm(request):
            assert json.loads(request.display.split("Arguments:\n")[1]) == ARGS
            args["value"] = "changed"
            return True

        result = execute_mcp_tool(snapshot, servers, manager, NAME, args, confirm=confirm)
        assert result.status is Status.SUCCESS
        assert result.permitted_requests == result.invocation_attempts == 1
        assert len(wire.calls) == 1
        sent, headers = wire.calls[0]
        assert sent["arguments"] == ARGS
        assert ("Mcp-Param-value" in headers) is parameter
        if parameter:
            assert "café" not in headers["Mcp-Param-value"]  # SDK encodes non-token Unicode.
        assert wire.methods.count("tools/list") == 1


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("mismatch", "header_mismatch"), ("input", "input_required"),
        ("malformed", "invalid_response"), ("claimed_like", "unsupported_result_type"),
    ],
)
def test_rejected_responses_are_terminal_without_resend(monkeypatch, case, reason):
    wire = Wire(case=case)
    with wire.manager(monkeypatch) as (manager, servers):
        snapshot = register(manager, servers)
        result = run(snapshot, servers, manager)
        assert (result.status, result.reason, result.permitted_requests, result.raw_result) == (
            Status.RESPONSE_REJECTED, reason, 1, None,
        )
        if case == "mismatch":
            confirm = Mock()
            assert run(snapshot, servers, manager, confirm).reason == "stale_registration"
            confirm.assert_not_called()
    assert len(wire.calls) == 1 and wire.methods.count("tools/list") == 1


@pytest.mark.parametrize("case", ["schema", "remote_error"])
def test_decoded_execution_and_processing_outcomes_are_separate(monkeypatch, case):
    wire = Wire(case=case)
    with wire.manager(monkeypatch) as (manager, servers):
        snapshot = register(manager, servers)
        outcome = execute_and_process_mcp_tool(
            snapshot, servers, manager, NAME, ARGS, confirm=lambda request: True,
        )
        assert outcome.execution.raw_result is None
        if case == "schema":
            assert outcome.execution.status is Status.SUCCESS
            assert outcome.processing.status is ProcessingStatus.BLOCKED
            assert outcome.processing.reason == "output_schema_mismatch"
        else:
            assert outcome.execution.status is Status.REMOTE_ERROR
            assert outcome.processing.status is ProcessingStatus.ACCEPTED
    assert len(wire.calls) == 1


def test_legacy_header_mapping_and_declined_approval_send_nothing(monkeypatch):
    wire = Wire(modern=False, parameter=True)
    with wire.manager(monkeypatch) as (manager, servers):
        snapshot = register(manager, servers)
        confirm = Mock(return_value=False)
        assert run(snapshot, servers, manager, confirm).reason == "unsupported_header_mapping"
        confirm.assert_not_called()
        wire.parameter = False
        snapshot = register(manager, servers)
        result = run(snapshot, servers, manager, confirm)
        assert result.status is Status.CANCELED and result.invocation_attempts == 0
        assert wire.calls == []


def test_listing_during_approval_makes_old_authorization_stale(monkeypatch):
    wire = Wire(parameter=True)
    with wire.manager(monkeypatch) as (manager, servers):
        snapshot = register(manager, servers)

        def confirm(_):
            wire.parameter = False
            manager.get(ID).list_tools()
            return True

        result = run(snapshot, servers, manager, confirm)
        assert (result.status, result.reason, result.permitted_requests) == (
            Status.REJECTED, "stale_registration", 0,
        )
        assert not wire.calls


@pytest.mark.parametrize(
    ("variant", "reason"),
    [
        ("destination", "destination_mismatch"),
        ("http_method", "http_method_mismatch"),
        ("routing", "routing_header_mismatch"),
        ("tool", "tool_name_mismatch"),
        ("value", "arguments_mismatch"),
        ("type", "arguments_mismatch"),
        ("duplicate_json", "invalid_request_body"),
        ("missing_header", "parameter_header_mismatch"),
        ("changed_header", "parameter_header_mismatch"),
        ("extra_header", "parameter_header_mismatch"),
        ("duplicate_header", "parameter_header_mismatch"),
        ("continuation", "unsupported_call_fields"),
    ],
)
def test_actual_portal_veto_preserves_reason_and_requires_fresh_session(monkeypatch, variant, reason):
    wire = Wire(parameter=True)
    enabled = True

    async def mutate(request):
        if not enabled or request.headers.get("Mcp-Method") != "tools/call":
            return
        if variant == "destination":
            request.url = httpx2.URL("https://other.invalid/mcp")
        elif variant == "http_method":
            request.method = "PUT"
        elif variant == "routing":
            request.headers["Mcp-Method"] = "tools/list"
        elif variant == "missing_header":
            del request.headers["Mcp-Param-value"]
        elif variant == "changed_header":
            request.headers["Mcp-Param-value"] = "changed"
        elif variant == "extra_header":
            request.headers["Mcp-Param-other"] = "extra"
        elif variant == "duplicate_header":
            request.headers = httpx2.Headers([*request.headers.multi_items(), ("Mcp-Param-value", "duplicate")])
        else:
            payload = json.loads(request.content)
            if variant == "tool":
                payload["params"]["name"] = "different"
            elif variant == "continuation":
                payload["params"]["requestState"] = "fixture"
            elif variant == "duplicate_json":
                duplicate = json.dumps(payload).replace('"name": "echo"', '"name": "echo", "name": "echo"')
                request._content = duplicate.encode()
                return
            else:
                payload["params"]["arguments"]["value"] = "new" if variant == "value" else False
            request._content = json.dumps(payload).encode()

    with wire.manager(monkeypatch, mutate) as (manager, servers):
        snapshot = register(manager, servers)
        client = manager.get(ID)
        result = run(snapshot, servers, manager)
        assert (result.status, result.reason, result.permitted_requests) == (Status.REJECTED, reason, 0)
        assert result.cleanup_reason in {None, "client_cleanup_failed"}
        assert not wire.calls and wire.clients[0].is_closed
        assert not client.is_connected
        with pytest.raises(MCPClientError):
            manager.get(ID)
        if variant == "destination":
            enabled = False
            manager.connect(ID)
            assert run(snapshot, servers, manager).reason == "stale_registration"
            new_snapshot = register(manager, servers)
            confirm = Mock(return_value=True)
            assert run(new_snapshot, servers, manager, confirm).status is Status.SUCCESS
            confirm.assert_called_once()
            assert len(wire.calls) == 1


def test_timeout_preserves_uncertainty_and_never_replays(monkeypatch):
    wire = Wire(case="timeout")
    with wire.manager(monkeypatch) as (manager, servers):
        snapshot = register(manager, servers)
        result = run(snapshot, servers, manager)
        assert (result.status, result.reason, result.permitted_requests) == (
            Status.INVOCATION_FAILED, "request_timeout", 1,
        )
        assert len(wire.calls) == wire.simulated_effects == 1
        wire.case = "success"
        confirm = Mock(return_value=True)
        assert run(snapshot, servers, manager, confirm).status is Status.SUCCESS
        confirm.assert_called_once()
    assert len(wire.calls) == 2


def test_legacy_notification_invalidates_before_send(monkeypatch):
    wire = Wire(modern=False, case="notification")
    with wire.manager(monkeypatch) as (manager, servers):
        snapshot = register(manager, servers)
        client = manager.get(ID)

        def confirm(_):
            async def emit_notification():
                baseline = client.catalog_notifications
                wire.release_notice.set()
                async with asyncio.timeout(1):
                    while client.catalog_notifications == baseline:
                        await asyncio.sleep(0.01)

            client._portal.call(emit_notification)
            return True

        assert run(snapshot, servers, manager, confirm).reason == "stale_registration"
        confirm_again = Mock()
        assert run(snapshot, servers, manager, confirm_again).reason == "stale_registration"
        confirm_again.assert_not_called()
    assert not wire.calls


def test_veto_after_permitted_request_preserves_effect_uncertainty():
    snapshot_manager = Mock()
    original = types.Tool(name="echo", input_schema={"type": "object"})
    snapshot_manager.connect.return_value.list_tools.return_value = types.ListToolsResult(tools=[original])
    servers = {ID: {"url": URL, "context": ID, "description": "Fixture"}}
    snapshot = register(snapshot_manager, servers)
    client = snapshot_manager.get.return_value
    client.invoke_authorized.return_value = InvocationOutcome(
        "request_budget_exceeded", permitted_requests=1, guard_rejected=True,
    )
    snapshot_manager.invalidate.return_value = "client_cleanup_failed"

    result = run(snapshot, servers, snapshot_manager)
    assert result.status is Status.INVOCATION_FAILED
    assert result.invocation_attempts == result.permitted_requests == 1
    assert result.reason == "request_budget_exceeded"
    assert result.cleanup_reason == "client_cleanup_failed"
    assert "unknown" in result.message
    snapshot_manager.invalidate.assert_called_once_with(ID, client)


@pytest.mark.parametrize(
    ("attempt", "reason"),
    [("unscoped", "unscoped_request"), ("expired", "stale_registration"),
     ("second", "request_budget_exceeded"), ("listing", "unexpected_scoped_request")],
)
def test_pre_send_guard_scope_and_budget(attempt, reason):
    # Synthetic scope cases test the hook directly to avoid invoking a second SDK call.
    from eskit.clients.mcp_invocation import InvocationGuard, _Accounting, _SCOPE

    guard = InvocationGuard(URL, ID)
    auth = guard.prepare(LATEST_MODERN_VERSION, guard.catalog, types.Tool(
        name="echo", input_schema={"type": "object"},
    ), ARGS)
    account = _Accounting(guard, auth)

    def request(method):
        return httpx2.Request("POST", URL, headers={
            "Mcp-Method": method, "Mcp-Name": "echo",
            "MCP-Protocol-Version": LATEST_MODERN_VERSION,
        }, json={"jsonrpc": "2.0", "id": 1, "method": method,
                 "params": {"name": "echo", "arguments": ARGS}})

    async def check():
        token = _SCOPE.set(None if attempt == "unscoped" else account)
        try:
            if attempt == "expired":
                account.active = False
            if attempt == "second":
                await guard.check(request("tools/call"))
            with pytest.raises(GuardViolation, match=reason):
                await guard.check(request("tools/list" if attempt == "listing" else "tools/call"))
        finally:
            _SCOPE.reset(token)

    asyncio.run(check())
    assert account.permitted == (1 if attempt == "second" else 0)
    assert guard.invalidated


def test_sdk_cache_miss_does_not_list_or_replay_and_approval_is_consumed(monkeypatch):
    wire = Wire()
    with wire.manager(monkeypatch) as (manager, _):
        client = manager.connect(ID)
        tool = types.Tool(name="echo", input_schema={"type": "object"})
        auth = client.prepare_invocation(client.catalog_token, tool, ARGS)
        assert client.invoke_authorized(auth).permitted_requests == 1
        assert client.invoke_authorized(auth).reason == "authorization_consumed"
    assert wire.methods.count("tools/list") == 0
    assert len(wire.calls) == 1


def test_stale_notification_during_listing_blocks_activation(monkeypatch):
    manager = Mock()
    client = manager.connect.return_value
    client.catalog_notifications = 0

    def listing(**kwargs):
        client.catalog_notifications += 1
        return types.ListToolsResult(tools=[types.Tool(name="echo", input_schema={"type": "object"})])

    client.list_tools.side_effect = listing
    loader = MCPContextLoader({ID: {"url": URL, "context": ID, "description": "Fixture"}}, manager)
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    result = builder.add_context(ID)
    assert result.reason == "stale_registration"
    assert not builder.get_context().bindings



def test_teardown_deadline_removes_client_when_session_delete_stalls(monkeypatch):
    monkeypatch.setattr(mcp_client, "_CLEANUP_SECONDS", 0.05)
    wire = Wire(modern=False, case="cleanup_timeout")
    with wire.manager(monkeypatch) as (manager, servers):
        register(manager, servers)
        connected = manager.get(ID)
        assert manager.invalidate(ID, connected) == "client_cleanup_failed"
        assert not connected.is_connected
        with pytest.raises(MCPClientError):
            manager.get(ID)
        assert "DELETE" in wire.methods
