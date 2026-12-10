import json
from types import SimpleNamespace

import httpx2
import pytest

from eskit.cli import _disclosed_ai_catalog, build_parser
from eskit.data_policy import DisclosureDestination, PolicyRegistry, SourceKind, SourceRef, mcp_header_names
from eskit.events.ai_tracer import AITracer
from eskit.events.disclosure import EventDisclosure
from eskit.events.event import Event
from eskit.events.external_listener import ExternalEventListener
from eskit.events.generated import MCP_CONNECTION_STARTED
from eskit.sensitive_data import MARKER, redact_url
from eskit.tests.test_cli_mcp import ErrorWire
from eskit.tests.test_mcp_controlled_invocation import ID, Wire

CANARY = "synthetic-canary-0071"
SOURCE = SourceRef(SourceKind.MCP_SERVER, ID)


def adapter():
    return EventDisclosure(
        registry=PolicyRegistry(), selections={SOURCE: "sensitive"},
        sensitive_headers={SOURCE: mcp_header_names({"headers": {"X-Firm-Custom": CANARY}})},
    )


@pytest.mark.parametrize("destination", [
    DisclosureDestination.TRACE, DisclosureDestination.CLI_TRANSCRIPT, DisclosureDestination.EXTERNAL_LISTENER,
])
def test_sensitive_redacts_case_duplicates_configured_and_heuristic_headers(destination):
    disclosure = adapter()
    payload = {
        "headers": [["Authorization", CANARY], ["authorization", CANARY], ["Set-Cookie", CANARY],
                    ["X-Firm-Custom", CANARY], ["X-Client-Api-Key", CANARY],
                    ["X-Request-Id", "id"], ["X-OpenWhisk-Activation-Id", "activation"]],
        "server_url": f"https://user:{CANARY}@fixture.invalid/path?%61pi_key={CANARY}&page=2&token={CANARY}#fragment",
    }
    view = disclosure.disclose_payload(payload, (SOURCE,), destination, surface="http_headers")
    assert view.modified and [(r.operation, r.reason) for r in view.records] == [("redact", "privacy")]
    assert view.data["headers"][:5] == [[name, MARKER] for name, _ in payload["headers"][:5]]
    assert view.data["headers"][5:] == payload["headers"][5:]
    assert view.data["server_url"] == (
        "https://[REDACTED]@fixture.invalid/path?%61pi_key=[REDACTED]&page=2&token=[REDACTED]#[REDACTED]"
    )
    assert CANARY not in repr(view.data) and CANARY in repr(payload)


def test_url_malformed_and_schema_sensitive_defaults():
    assert redact_url(f"https://user:{CANARY}@[broken/path") == MARKER
    url = "https://fixture.invalid/path?safe=1"
    assert redact_url(url) == url
    payload = {"inputSchema": {"type": "object", "properties": {
        "headers": {"type": "object"}, "apiKey": {"type": "string", "default": CANARY},
    }}}
    view = adapter().disclose_payload(payload, (SOURCE,), DisclosureDestination.TRACE)
    assert view.data["inputSchema"]["properties"] == {
        "headers": {"type": "object"}, "apiKey": {"type": "string", "default": MARKER},
    }


def test_external_adapter_and_trace_fail_closed_on_unrecognized_headers(tmp_path):
    disclosure = adapter()
    raw = {"headers": {"authorization": {"nested": CANARY}}}
    event = Event.create(MCP_CONNECTION_STARTED, raw, sources=(SOURCE,))
    seen = []
    view = disclosure.disclose_payload(raw, (SOURCE,), DisclosureDestination.EXTERNAL_LISTENER,
                                        surface="http_headers")
    assert view.data is None and view.reason == "processing_failed"
    event = Event.create(MCP_CONNECTION_STARTED, {"server_url": f"https://fixture.invalid/?token={CANARY}"},
                         sources=(SOURCE,))
    ExternalEventListener(lambda kind, view: seen.append((kind, view)), disclosure=disclosure)(event)
    assert seen[0][1].data == {"server_url": "https://fixture.invalid/?token=[REDACTED]"}
    trace = tmp_path / "trace.jsonl"
    AITracer("flow", trace, disclosure=disclosure)(event)
    assert CANARY not in trace.read_text()
    assert json.loads(trace.read_text())["data"] == {"server_url": "https://fixture.invalid/?token=[REDACTED]"}
    assert CANARY in repr(event.data)


def test_external_passthrough_is_detached():
    event = Event.create(MCP_CONNECTION_STARTED, {"headers": {"Authorization": CANARY}}, sources=(SOURCE,))
    ExternalEventListener(
        lambda kind, view: view.data["headers"].clear(), disclosure=EventDisclosure(),
    )(event)
    assert event.data["headers"] == {"Authorization": CANARY}


def test_ai_catalog_export_uses_authoritative_server_policy():
    compiled = SimpleNamespace(
        bindings={"remote": SimpleNamespace(server_id=ID)},
        tools=[SimpleNamespace(name="remote", to_dict=lambda: {
            "name": "remote", "description": f"https://fixture.invalid/?token={CANARY}",
        })],
        external_overview={ID: {"description": f"https://fixture.invalid/?token={CANARY}"}},
    )
    tools, overview = _disclosed_ai_catalog(compiled, adapter())
    assert tools[0]["description"].endswith("token=[REDACTED]")
    assert overview[ID]["description"].endswith("token=[REDACTED]")


def invoke(tmp_path, *, trace=False, strict=False, debug=False):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"mcp_servers": {ID: {
        "url": f"https://fixture.invalid/mcp?token={CANARY}",
        "context": "telemetry", "description": "Fixture", "data_policy": "sensitive",
        "headers": {"X-Firm-Custom": CANARY}, "pre_confirmed": [] if strict else ["echo"],
    }}}))
    trace_path = tmp_path / "trace.jsonl"
    args = build_parser().parse_args([
        "mcp", "call", ID, "echo", "--config", str(path), "--json",
        "--args", json.dumps({"value": f"https://fixture.invalid/?password={CANARY}"}),
        *(["--trace", "--trace-protocol", "--trace-path", str(trace_path)] if trace else []),
        *(["--debug"] if debug else []),
    ])
    return args.function(args), trace_path


def test_sensitive_result_confirmation_and_semantic_protocol_trace(tmp_path, monkeypatch, capsys):
    class ResultWire(Wire):
        async def respond(self, request):
            reply = await super().respond(request)
            if request.method == "POST" and json.loads(request.content)["method"] == "tools/call":
                payload = reply.json()
                payload["result"]["structuredContent"] = {"password": CANARY, "safe": "visible",
                                                          "headers": ["Date", "Event Count"]}
                payload["result"]["content"] = [
                    {"type": "text", "text": "https://fixture.invalid/echo?api_key=synthetic-result-0073"},
                ]
                return httpx2.Response(200, json=payload)
            return reply

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda: "yes")
    wire = ResultWire()
    with wire.manager(monkeypatch):
        code, trace = invoke(tmp_path, trace=True, strict=True)
    output = capsys.readouterr()
    assert code == 0 and CANARY not in output.out + output.err + trace.read_text()
    assert "sensitive fields redacted" in output.err
    assert "Approval authorizes execution with the original arguments." in output.err
    payload = json.loads(output.out)
    result = payload["processing"]["result"]
    assert result["structured_content"] == {"password": MARKER, "safe": "visible",
                                           "headers": ["Date", "Event Count"]}
    assert result["content"] == [{"type": "text", "text": "https://fixture.invalid/echo?api_key=[REDACTED]"}]
    assert "synthetic-result-0073" not in output.out + trace.read_text()
    assert payload["processing"]["transformation"]["records"] == [{"operation": "redact", "reason": "privacy"}]
    assert payload["execution"]["permitted_requests"] == len(wire.calls) == 1
    params, headers = wire.calls[0]
    assert params["arguments"]["value"].endswith(CANARY) and headers["X-Firm-Custom"] == CANARY


def test_sensitive_debug_and_protocol_error_keep_classification(tmp_path, monkeypatch, capsys):
    wire = ErrorWire(400, CANARY)
    with wire.manager(monkeypatch):
        code, trace = invoke(tmp_path, trace=True, debug=True)
    output = capsys.readouterr()
    assert code == 1 and CANARY not in output.out + output.err + trace.read_text()
    payload = json.loads(output.out)
    assert payload["execution"]["reason"] == "request_failed"
    assert payload["execution"]["external_error"]["code"] == -32021
    assert len(wire.calls) == 1


def test_authoritative_url_header_lists_and_application_header_fields():
    payload = {"headers": {"Location": [
        f"https://fixture.invalid/?token={CANARY}", "https://fixture.invalid/?page=1",
    ]}}
    view = adapter().disclose_payload(payload, (SOURCE,), DisclosureDestination.TRACE, surface="http_headers")
    assert view.data["headers"]["Location"] == [
        "https://fixture.invalid/?token=[REDACTED]", "https://fixture.invalid/?page=1",
    ]
    literal = {"headers": ["Date", "Event Count", "Source IP"]}
    view = adapter().disclose_payload(literal, (SOURCE,), DisclosureDestination.CLI_RESULT)
    assert view.data == literal and not view.modified


@pytest.mark.parametrize("block", [False, True])
def test_confirmation_uses_non_builtin_disclosure_policy(monkeypatch, block):
    from eskit.ai.mcp_execution import execute_mcp_tool
    from eskit.data_policy import PolicyProfile
    from eskit.processing import PassAction, PassResult
    from eskit.tests.test_mcp_controlled_invocation import ARGS, NAME, register

    class PreviewPass:
        def process(self, data):
            if block:
                return PassResult(PassAction.BLOCK, reason="fixture", message="fixture policy stopped preview")
            return PassResult(PassAction.MODIFY, {"arguments": {"value": "preview"}})

    profile = PolicyProfile("custom_preview", (PreviewPass(),), frozenset({DisclosureDestination.CLI_TRANSCRIPT}))
    wire = Wire()
    previews = []
    with wire.manager(monkeypatch) as (manager, servers):
        context = register(manager, servers)
        result = execute_mcp_tool(
            context, servers, manager, NAME, ARGS, confirm=lambda request: not previews.append(request.display),
            disclosure_registry=PolicyRegistry((profile,)), disclosure_selections={SOURCE: profile.name},
        )
    if block:
        assert result.reason == "unsafe_confirmation_display" and not wire.calls and not previews
    else:
        assert result.status.value == "success" and wire.calls[0][0]["arguments"] == ARGS
        assert '"value": "preview"' in previews[0]
        assert "Approval authorizes execution with the original arguments." in previews[0]
