import json
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2
import pytest

from eskit.ai.context import ContextToolBuilder, NATIVE_CONTEXTS, NativeContextLoader
from eskit.ai.response import ToolCall
from eskit.ai.tool import ToolDefinition
from eskit.cli import build_parser, describe_parser, execute_command
from eskit.exit_code import ExitCode
from eskit.render.mcp import render_data
from eskit.tests.test_mcp_controlled_invocation import ID, URL, Wire


def config_path(tmp_path, **settings):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"mcp_servers": {ID: {
        "url": URL, "context": "telemetry", "description": "Fixture.", **settings,
    }}}))
    return path


def cli(path, *args, as_json=True, debug=False):
    parsed = build_parser().parse_args([
        "mcp", *args, "--config", str(path), *(["--json"] if as_json else []),
        *(["--debug"] if debug else []),
    ])
    return parsed.function(parsed)


def test_list_is_local_and_omits_connection_settings(tmp_path, capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Listing attempted to start a manager.")

    monkeypatch.setattr("eskit.clients.mcp_client_manager.MCPClientManager", forbidden)
    path = config_path(tmp_path, headers={"Authorization": "${UNSET_FIXTURE_TOKEN}"})
    assert cli(path, "list") == ExitCode.SUCCESS
    result = capsys.readouterr()
    assert json.loads(result.out) == {"status": "success", "data": [{"server": ID, "enabled": True}]}
    assert result.err == ""


@pytest.mark.parametrize(("server", "settings", "reason"), [
    ("unknown", {}, "unknown_server"),
    (ID, {"enabled": False}, "disabled_server"),
    (ID, {"headers": {"Authorization": "${ESKIT_0032_MISSING}"}}, "missing_credential"),
])
def test_status_rejects_unavailable_config_without_http(tmp_path, capsys, monkeypatch, server, settings, reason):
    monkeypatch.delenv("ESKIT_0032_MISSING", raising=False)
    no_http = Mock(side_effect=AssertionError("HTTP should be unavailable"))
    monkeypatch.setattr(httpx2, "AsyncClient", no_http)
    assert cli(config_path(tmp_path, **settings), "status", server) == ExitCode.FAILURE
    assert json.loads(capsys.readouterr().out)["reason"] == reason
    no_http.assert_not_called()


@pytest.mark.parametrize("source", [
    "[]", '{"value":1, "value":2}', '{"value": {"nested": 1, "nested": 2}}',
    '{"value":NaN}', '{"value":1e999}', '{"value":"\\ud800"}',
])
def test_invalid_json_fails_before_discovery(tmp_path, capsys, monkeypatch, source):
    no_http = Mock(side_effect=AssertionError("HTTP should be unavailable"))
    monkeypatch.setattr(httpx2, "AsyncClient", no_http)
    assert cli(config_path(tmp_path), "call", ID, "echo", "--args", source) == ExitCode.FAILURE
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_arguments_json"
    no_http.assert_not_called()


def test_status_negotiates_without_listing_and_closes(tmp_path, capsys, monkeypatch):
    wire = Wire()
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path), "status", ID) == ExitCode.SUCCESS
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["connected"] and result["data"]["protocol_version"]
    assert wire.methods == ["server/discover"]


class CatalogWire(Wire):
    async def respond(self, request):
        if request.method == "POST":
            payload = json.loads(request.content)
            if payload["method"] == "tools/list":
                self.methods.append("tools/list")
                cursor = (payload.get("params") or {}).get("cursor")
                names = ["skip", "next"] if cursor is None else ["echo", "extra"]
                result = {
                    "resultType": "complete", "cacheScope": "private", "ttlMs": 0,
                    "tools": [{**self.definition(), "name": name} for name in names],
                }
                if cursor is None:
                    result["nextCursor"] = "fixture-page"
                return httpx2.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})
        return await super().respond(request)


@pytest.mark.parametrize("operation", ["tools", "show", "missing"])
def test_selected_catalog_filters_limits_and_exact_names(tmp_path, capsys, monkeypatch, operation):
    wire = CatalogWire()
    path = config_path(tmp_path, filter={"exclude": ["skip", "next"]}, max_tools=1)
    args = {
        "tools": ["tools", ID], "show": ["show", ID, "echo"], "missing": ["show", ID, "Echo"],
    }[operation]
    with wire.manager(monkeypatch):
        status = cli(path, *args)
    payload = json.loads(capsys.readouterr().out)
    if operation == "missing":
        assert status == ExitCode.FAILURE and payload["reason"] == "tool_not_registered"
    else:
        assert status == ExitCode.SUCCESS
        if operation == "tools":
            assert [tool["name"] for tool in payload["data"]] == ["echo"]
        else:
            assert payload["data"]["name"] == "echo"
            assert payload["data"]["input_schema"]["required"] == ["value"]
    assert wire.methods.count("tools/list") == 2
    assert wire.calls == []


@pytest.mark.parametrize(
    ("case", "status", "execution", "processing"),
    [
        ("success", ExitCode.SUCCESS, "success", "accepted"),
        ("remote_error", ExitCode.FAILURE, "remote_error", "accepted"),
        ("schema", ExitCode.FAILURE, "success", "blocked"),
        ("timeout", ExitCode.FAILURE, "invocation_failed", None),
        ("mismatch", ExitCode.FAILURE, "response_rejected", None),
    ],
)
def test_operator_call_reuses_controlled_execution_and_processing(tmp_path, capsys, monkeypatch,
                                                                case, status, execution, processing):
    wire = Wire(case=case)
    with wire.manager(monkeypatch):
        code = cli(config_path(tmp_path, pre_confirmed=["echo"]),
                   "call", ID, "echo", "--args", '{"value":"fixture"}')
    assert code == status
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["execution"]["status"] == execution
    assert result["execution"]["permitted_requests"] == 1
    if processing is None:
        assert result["processing"] is None
    else:
        processed = result["processing"]
        assert processed["status"] == processing
        assert (processed["result"] is not None) == (processing == "accepted")
        if processing == "accepted":
            assert processed["result"]["structured_content"] == {"observed": True}
    if case == "mismatch":
        assert result["execution"]["external_error"]["message"] == "Raw fixture response"
    else:
        assert "external_error" not in result["execution"]
    assert len(wire.calls) == 1 and wire.methods.count("tools/list") == 1


@pytest.mark.parametrize(("interactive", "answer", "exit_code"), [
    (False, "", ExitCode.CANCELED), (True, "no", ExitCode.CANCELED), (True, "yes", ExitCode.SUCCESS),
])
def test_confirmation_uses_stderr_and_leaves_stdout_json(
    tmp_path, capsys, monkeypatch, interactive, answer, exit_code,
):
    wire = Wire()
    read = Mock(return_value=answer)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: interactive))
    monkeypatch.setattr("builtins.input", read)
    with wire.manager(monkeypatch):
        code = cli(config_path(tmp_path), "call", ID, "echo", "--args", '{"value":"fixture"}')
    assert code == exit_code
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert len(wire.calls) == (exit_code == ExitCode.SUCCESS)
    if interactive:
        assert "Proceed with execution? [y/N]" in output.err
        assert "Arguments" in output.err
        read.assert_called_once_with()
    else:
        read.assert_not_called()
        assert payload["status"] == "canceled"


def test_invalid_schema_arguments_skip_confirmation_and_invocation(tmp_path, capsys, monkeypatch):
    wire = Wire()
    confirm = Mock(side_effect=AssertionError("Invalid input must not prompt."))
    monkeypatch.setattr("eskit.ai.mcp_confirmation.confirm_mcp_invocation", confirm)
    with wire.manager(monkeypatch):
        code = cli(config_path(tmp_path), "call", ID, "echo", "--args", '{"value":5}')
    assert code == ExitCode.FAILURE
    assert json.loads(capsys.readouterr().out)["execution"]["status"] == "invalid_arguments"
    assert not wire.calls
    confirm.assert_not_called()


def test_status_does_not_print_sdk_payloads_on_authentication_failure(tmp_path, capsys, monkeypatch, caplog):
    class AuthWire(Wire):
        async def respond(self, request):
            logging.getLogger("mcp.client.fixture").warning("synthetic-private-response")
            return httpx2.Response(401, text="synthetic-private-response")

    wire = AuthWire()
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path), "status", ID) == ExitCode.FAILURE
    output = capsys.readouterr()
    assert json.loads(output.out)["reason"] == "authentication_rejected"
    assert "synthetic-private-response" not in output.out + output.err + caplog.text


@pytest.mark.parametrize(("value", "expected"), [
    ({"key": "value"}, "Field"),
    ([{"name": "first"}, {"name": "second"}], "first"),
    ({"rows": [{"name": "first"}, {"name": "second"}]}, "rows\nname"),
    ({"nested": {"key": 1}}, '"nested": {'),
    ([{"first": 1}, {"second": 2}], '"second": 2'),
])
def test_generic_human_rendering(value, expected, capsys):
    render_data(value)
    assert expected in capsys.readouterr().out


def test_cli_only_commands_are_excluded_from_ir_exports_and_dispatch(monkeypatch):
    parser = build_parser()
    ir = describe_parser(parser)
    assert "mcp" not in ir["commands"]
    compiled = ContextToolBuilder(NativeContextLoader(ir, NATIVE_CONTEXTS)).get_context()
    assert not any(tool.name.startswith("mcp_") for tool in compiled.tools)
    command = Mock()
    monkeypatch.setattr("eskit.cli_mcp.cmd_mcp", command)
    import eskit.ai.tool

    dispatch = Mock(return_value=["mcp", "list"])
    monkeypatch.setattr(eskit.ai.tool, "to_argparse", dispatch)
    events = Mock()
    for tool_name in ("mcp_list", "synthetic_alias"):
        response = execute_command(
            ToolCall(id="id", name=tool_name, arguments={}), [ToolDefinition(tool_name, "", {})],
            events, None, {}, session_config={},
        )
        assert not json.loads(response)["success"]
    command.assert_not_called()
    dispatch.assert_called_once()


@pytest.mark.parametrize(("args", "code"), [(["list", "--json"], 0), (["status", "missing", "--json"], 1),
                                                (["call", ID, "echo"], 2)])
def test_native_mcp_subprocess_exit_status(tmp_path, args, code):
    script = Path(__file__).resolve().parents[2] / "eskit.py"
    path = config_path(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(script), "mcp", *args, "--config", str(path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode == code
    if code != 2:
        assert json.loads(proc.stdout)["status"] == ("success" if code == 0 else "failure")


class RichWire(Wire):
    async def respond(self, request):
        response = await super().respond(request)
        if request.method != "POST" or json.loads(request.content)["method"] != "tools/call":
            return response
        reply = response.json()
        result = reply["result"]
        result["content"] = [
            {"type": "text", "text": "first\x1b[31m\nnext"},
            {"type": "resource_link", "name": "fixture\u202e", "uri": "https://resource.invalid/sample",
             "description": "Description\x07", "mimeType": "text/plain"},
            {"type": "text", "text": '{"unparsed":"text"}'},
        ]
        result["structuredContent"] = {"rows": [{"name": "one", "value": 3}, {"name": "two", "value": 4}]}
        return httpx2.Response(200, json=reply)


@pytest.mark.parametrize("as_json", [False, True])
def test_rich_accepted_output_preserves_order_without_fetching_resources(tmp_path, capsys, monkeypatch, as_json):
    wire = RichWire()
    with wire.manager(monkeypatch):
        status = cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                     "--args", '{"value":"fixture"}', as_json=as_json)
    output = capsys.readouterr()
    assert status == ExitCode.SUCCESS and output.err == ""
    assert not any(char in output.out for char in "\x1b\u202e\x07")
    if as_json:
        result = json.loads(output.out)["processing"]["result"]
        assert result == {
            "source_type": "mcp", "source_id": ID, "tool_name": "echo", "is_error": False,
            "content": [
                {"type": "text", "text": "first\x1b[31m\nnext"},
                {"type": "resource_link", "name": "fixture\u202e", "uri": "https://resource.invalid/sample",
                 "description": "Description\x07", "mime_type": "text/plain"},
                {"type": "text", "text": '{"unparsed":"text"}'},
            ],
            "structured_content": {"rows": [{"name": "one", "value": 3}, {"name": "two", "value": 4}]},
        }
    else:
        assert output.out.index("External Tool Result") < output.out.index("first\\u001b")
        assert output.out.index("first\\u001b") < output.out.index("Resource Links") < output.out.index("resource.invalid")
        assert "Name:        fixture\\u202e" in output.out
        assert "Description: Description\\u0007" in output.out
        assert output.out.index("resource.invalid") < output.out.index('{"unparsed":"text"}')
        assert "rows\nname" in output.out
    assert wire.methods == ["server/discover", "tools/list", "tools/call"]


@pytest.mark.parametrize(("policy", "answer", "approved"), [("trusted", "", False), ("strict", "echo", True)])
def test_destructive_hint_requires_exact_name_even_with_exception(tmp_path, capsys, monkeypatch,
                                                               policy, answer, approved):
    class DestructiveWire(Wire):
        def definition(self):
            return {**super().definition(), "annotations": {"readOnlyHint": True, "destructiveHint": True}}

    wire = DestructiveWire()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    read = Mock(return_value=answer)
    monkeypatch.setattr("builtins.input", read)
    fields = {"policy": policy, "pre_confirmed": ["echo"] if policy == "strict" else []}
    with wire.manager(monkeypatch):
        status = cli(config_path(tmp_path, **fields), "call", ID, "echo", "--args", '{"value":"fixture"}')
    assert status == (ExitCode.SUCCESS if approved else ExitCode.CANCELED)
    output = capsys.readouterr()
    assert 'Type "echo" to confirm execution:' in output.err
    assert len(wire.calls) == int(approved)


def test_trusted_read_only_tool_bypasses_interactive_confirmation(tmp_path, capsys, monkeypatch):
    class ReadWire(Wire):
        def definition(self):
            return {**super().definition(), "annotations": {"readOnlyHint": True}}

    wire = ReadWire()
    read = Mock(side_effect=AssertionError("Trusted read-only must not read stdin"))
    monkeypatch.setattr("builtins.input", read)
    with wire.manager(monkeypatch):
        status = cli(config_path(tmp_path, policy="trusted"), "call", ID, "echo", "--args", '{"value":"fixture"}')
    assert status == ExitCode.SUCCESS
    assert json.loads(capsys.readouterr().out)["execution"]["status"] == "success"
    assert len(wire.calls) == 1
    read.assert_not_called()


def test_failed_processing_has_no_raw_fallback(tmp_path, capsys, monkeypatch):
    from eskit.processing import ProcessingResult, ProcessingStatus

    monkeypatch.setattr(
        "eskit.ai.mcp_invocation.process_mcp_execution_result",
        lambda *args, **kwargs: ProcessingResult(ProcessingStatus.FAILED, "processing_failure", "Processing failed."),
    )
    wire = RichWire()
    with wire.manager(monkeypatch):
        status = cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                     "--args", '{"value":"fixture"}', as_json=False)
    output = capsys.readouterr()
    assert status == ExitCode.FAILURE
    assert "Processing failed." in output.err
    assert "resource.invalid" not in output.out + output.err
    assert "unparsed" not in output.out + output.err


def test_guard_veto_cannot_reach_mock_transport(tmp_path, capsys, monkeypatch):
    async def mutate(request):
        if request.headers.get("Mcp-Method") == "tools/call":
            request.url = httpx2.URL("https://other.invalid")

    wire = Wire()
    with wire.manager(monkeypatch, mutate):
        status = cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                     "--args", '{"value":"fixture"}')
    output = capsys.readouterr()
    execution = json.loads(output.out)["execution"]
    assert status == ExitCode.FAILURE
    assert execution["reason"] == "destination_mismatch"
    assert execution["permitted_requests"] == 0
    assert not wire.calls
    assert "other.invalid" not in output.out + output.err


def test_stale_registration_during_confirmation_fails_without_sending(tmp_path, capsys, monkeypatch):
    import asyncio

    wire = Wire(modern=False, case="notification")
    created = []
    from eskit.clients import mcp_client_manager

    def approve(request, *, output):
        client = created[0].get(ID)

        async def notify():
            old = client.catalog_notifications
            wire.release_notice.set()
            async with asyncio.timeout(1):
                while client.catalog_notifications == old:
                    await asyncio.sleep(0.01)

        client._portal.call(notify)
        return True

    monkeypatch.setattr("eskit.ai.mcp_confirmation.confirm_mcp_invocation", approve)
    manager_factory = mcp_client_manager.MCPClientManager

    def track_manager(servers, **kwargs):
        manager = manager_factory(servers, **kwargs)
        created.append(manager)
        return manager

    with wire.manager(monkeypatch):
        monkeypatch.setattr(mcp_client_manager, "MCPClientManager", track_manager)
        status = cli(config_path(tmp_path), "call", ID, "echo", "--args", '{"value":"fixture"}')
    assert status == ExitCode.FAILURE and not wire.calls
    assert json.loads(capsys.readouterr().out)["execution"]["reason"] == "stale_registration"


def test_declined_mcp_call_returns_canceled_process_status(tmp_path):
    root = Path(__file__).resolve().parents[2]
    path = config_path(tmp_path)
    setup = f"""
import runpy
import sys
sys.path.insert(0, {str(root)!r})
from pytest import MonkeyPatch
from eskit.tests.test_mcp_controlled_invocation import Wire
sys.argv.pop(0)
with MonkeyPatch.context() as patch, Wire().manager(patch):
    runpy.run_path(sys.argv[0], run_name="__main__")
"""
    proc = subprocess.run(
        [sys.executable, "-c", setup, str(root / "eskit.py"), "mcp", "call", ID,
         "echo", "--args", '{"value":"fixture"}', "--config", str(path), "--json"],
        input="", cwd=tmp_path, capture_output=True, text=True, timeout=8,
    )
    assert proc.returncode == ExitCode.CANCELED
    envelope = json.loads(proc.stdout)
    assert envelope["status"] == "canceled"
    assert envelope["execution"]["permitted_requests"] == 0


class ErrorStream(httpx2.AsyncByteStream):
    def __init__(self, body):
        self.body = body
        self.reads = self.closes = 0

    async def __aiter__(self):
        self.reads += 1
        yield self.body[:17]
        yield self.body[17:]

    async def aclose(self):
        self.closes += 1


class ErrorWire(Wire):
    def __init__(self, status, message="Sampling unavailable", *, representation="json"):
        super().__init__()
        self.status = status
        self.message = message
        self.representation = representation
        self.stream = None

    async def respond(self, request):
        payload = json.loads(request.content)
        if payload["method"] != "tools/call":
            return await super().respond(request)
        self.calls.append((payload["params"], request.headers))
        reply = {"jsonrpc": "2.0", "id": payload["id"], "error": {
            "code": -32021, "message": self.message,
            "data": {"requiredCapabilities": {"sampling": {"secret": "omit-me"}}, "private": "omit-me"},
        }}
        body = json.dumps(reply).encode()
        if self.representation == "malformed":
            body = b'{"incomplete":'
        elif self.representation == "wrong_id":
            reply["id"] = payload["id"] + 1
            body = json.dumps(reply).encode()
        self.stream = ErrorStream(body)
        content_type = "text/plain" if self.representation == "plain" else "application/json"
        return httpx2.Response(self.status, headers={"Content-Type": content_type}, stream=self.stream)


@pytest.mark.parametrize(("status", "debug", "as_json"), [(400, True, True), (200, False, True), (400, False, False)])
def test_verified_external_error_separates_diagnostics(tmp_path, capsys, monkeypatch, status, debug, as_json):
    wire = ErrorWire(status, "Sampling unavailable\x1b[31m")
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}', debug=debug, as_json=as_json) == ExitCode.FAILURE
    output = capsys.readouterr()
    assert "omit-me" not in output.out + output.err
    assert "\x1b" not in output.out + output.err
    assert (wire.stream.reads, wire.stream.closes, len(wire.calls)) == (1, 1, 1)
    expected = {"code": -32021, "message": "Sampling unavailable\\u001b[31m"}
    if as_json:
        assert "External Tool Error" not in output.out + output.err
        execution = json.loads(output.out)["execution"]
        assert execution["external_error"] == expected
        assert (execution["status"], execution["reason"]) == ("invocation_failed", "request_failed")
        assert execution["invocation_attempts"] == execution["permitted_requests"] == 1
    else:
        assert output.out == "MCP execution invocation_failed (request_failed)\n"
        assert output.err.splitlines() == [
            "MCP request failed. The remote execution outcome is unknown.",
            "",
            "External Tool Error",
            "-------------------",
            "Code:    -32021",
            "Message: Sampling unavailable\\u001b[31m",
        ]
    if debug:
        assert output.err.startswith("MCP response debug ")
        detail = json.loads(output.err.removeprefix("MCP response debug "))
        assert detail["http_status"] == 400 and detail["sdk_exception"] == "MCPError"
        assert detail["error"] == expected and detail["required_capabilities"] == ["sampling"]
    else:
        assert "MCP response debug" not in output.err


@pytest.mark.parametrize(("representation", "message", "note"), [
    ("plain", "unsafe body", "non-JSON body omitted"),
    ("malformed", "unsafe body", "no matching JSON-RPC error"),
    ("wrong_id", "unsafe body", "no matching JSON-RPC error"),
    ("json", "a " * 4500, "JSON body exceeds capture limit"),
])
def test_unverified_responses_have_no_external_error(tmp_path, capsys, monkeypatch, representation, message, note):
    wire = ErrorWire(400, message, representation=representation)
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}', debug=True) == ExitCode.FAILURE
    output = capsys.readouterr()
    execution = json.loads(output.out)["execution"]
    assert execution["reason"] == "request_failed"
    assert "external_error" not in execution
    assert note in output.err and "unsafe body" not in output.out + output.err
    assert wire.stream.closes == len(wire.calls) == 1
    assert wire.stream.reads == (representation != "plain")


@pytest.mark.parametrize("message", ["See https://user:private@fixture.invalid", "API key: super-private", "word " * 200])
def test_external_message_is_withheld_or_bounded(tmp_path, capsys, monkeypatch, message):
    wire = ErrorWire(400, message)
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}', debug=True) == ExitCode.FAILURE
    output = capsys.readouterr()
    external = json.loads(output.out)["execution"]["external_error"]
    assert external["code"] == -32021
    assert "private" not in output.out + output.err
    if message.startswith("word"):
        assert len(external["message"]) == 512 and external["message"].endswith("…")
    else:
        assert "withheld" in external["message"]


def test_capture_failure_does_not_change_execution(tmp_path, capsys, monkeypatch):
    def fail_capture(*args):
        raise ValueError("failure in diagnostics")

    monkeypatch.setattr("eskit.clients.mcp_error_diagnostics.ResponseCapture.append", fail_capture)
    wire = ErrorWire(400)
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}', debug=True) == ExitCode.FAILURE
    output = capsys.readouterr()
    execution = json.loads(output.out)["execution"]
    assert (execution["reason"], execution["permitted_requests"]) == ("request_failed", 1)
    assert "external_error" not in execution
    assert "capture unavailable" in output.err
    assert (wire.stream.reads, wire.stream.closes, len(wire.calls)) == (1, 1, 1)


def test_protocol_error_cannot_carry_over_to_next_call(monkeypatch):
    from eskit.tests.test_mcp_controlled_invocation import register, run

    wire = ErrorWire(400)
    with wire.manager(monkeypatch) as (manager, servers):
        context = register(manager, servers)
        first = run(context, servers, manager)
        wire.representation = "plain"
        second = run(context, servers, manager)
    assert first.external_error.code == -32021
    assert second.external_error is None
    assert second.diagnostic.body_note == "non-JSON body omitted"
    assert first.permitted_requests == second.permitted_requests == 1
    assert len(wire.calls) == 2



def test_reflected_configured_header_value_is_withheld(tmp_path, capsys, monkeypatch):
    wire = ErrorWire(400, "Server rejected local-fixture-1234")
    config = config_path(tmp_path, pre_confirmed=["echo"], headers={"X-Fixture": "local-fixture-1234"})
    with wire.manager(monkeypatch):
        assert cli(config, "call", ID, "echo", "--args", '{"value":"fixture"}', debug=True) == ExitCode.FAILURE
    output = capsys.readouterr()
    assert wire.calls[0][1]["X-Fixture"] == "local-fixture-1234"
    assert "withheld" in json.loads(output.out)["execution"]["external_error"]["message"]
    assert "local-fixture-1234" not in output.out + output.err
