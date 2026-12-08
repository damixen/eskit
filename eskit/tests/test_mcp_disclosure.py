from dataclasses import asdict, replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2
from mcp.types import CallToolResult, TextContent
import pytest

from eskit.ai.external_result import ExternalResourceLink, ExternalText
from eskit.ai.mcp_disclosure import disclose_mcp_result
from eskit.ai.mcp_invocation import execute_and_process_mcp_tool
from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
from eskit.exit_code import ExitCode
from eskit.processing import (
    PassAction, PassResult, ProcessingStatus, TransformationOperation, TransformationReason, TransformationRecord,
)
from eskit.tests.test_cli_mcp import ErrorWire, cli, config_path
from eskit.tests.test_mcp_controlled_invocation import ID, Wire
from eskit.tests.test_mcp_result import TOOL, fixture, process


CANARY = "synthetic-private-value"
REDACT = TransformationRecord(TransformationOperation.REDACT, TransformationReason.PRIVACY)
OMIT = TransformationRecord(TransformationOperation.OMIT, TransformationReason.PRIVACY)
TRUNCATE = TransformationRecord(TransformationOperation.TRUNCATE, TransformationReason.SIZE_LIMIT)


def policy(source_id, *handlers, destination=DisclosureDestination.CLI_RESULT):
    profile = PolicyProfile(
        "fixture", tuple(SimpleNamespace(process=handler) for handler in handlers), frozenset({destination}),
    )
    return PolicyRegistry((profile,)), {SourceRef(SourceKind.MCP_SERVER, source_id): profile.name}


def disclose(source, setup, *handlers):
    context, servers, _ = setup
    registry, selections = policy("server", *handlers)
    result, metadata, _ = disclose_mcp_result(source, context, servers, TOOL, registry=registry, selections=selections)
    return result, metadata


def modified(data, **changes):
    return PassResult(PassAction.MODIFY, replace(data, **changes))


def fixture_source(schema=None, *, is_error=False):
    setup = fixture(output_schema=schema)
    raw = CallToolResult(content=[TextContent(text=CANARY)], structured_content={"field": CANARY}, is_error=is_error)
    source = process(raw, setup=setup)
    assert source.status is ProcessingStatus.ACCEPTED
    return setup, source.data


@pytest.mark.parametrize(("schema", "is_error", "drop", "conforms"), [
    ({"required": ["field"]}, False, False, True),
    ({"required": ["field"]}, False, True, False),
    ({"required": ["field"]}, False, None, False),
    (None, False, False, None),
    ({"required": ["absent"]}, True, False, None),
    ({"properties": {"field": {"type": "string", "not": {"const": "external-reference"}},
                     "extra": {"$ref": "https://example.invalid/schema"}}}, False, "extra", None),
])
def test_modification_without_records_reports_schema_conformance(schema, is_error, drop, conforms):
    setup, source = fixture_source(schema, is_error=is_error)
    structured = ({"field": "[redacted]", "extra": 1} if drop == "extra" else
                  {} if drop is True else None if drop is None else {"field": "[redacted]"})
    result, metadata = disclose(source, setup, lambda data: modified(data, structured_content=structured))
    assert result.status is ProcessingStatus.ACCEPTED and result.modified
    assert result.data.structured_content == structured and result.data.is_error is is_error
    assert (metadata.modified, metadata.schema_preserved, metadata.records) == (True, conforms, ())
    assert source.structured_content == {"field": CANARY}


@pytest.mark.parametrize("changes", [
    {"source_type": "other"}, {"source_id": "other"}, {"tool_name": "other"}, {"is_error": 0},
    {"is_error": True}, {"content": [ExternalText("list")]}, {"content": ({"type": "text"},)},
    {"content": (ExternalText(123),)}, {"content": (ExternalText("\ud800"),)},
    {"content": (ExternalResourceLink("fixture://link", "name", description=123),)},
    {"structured_content": {1: "bad key"}}, {"structured_content": {"x": float("inf")}},
    {"structured_content": {"x": (1, 2)}}, {"structured_content": []},
])
def test_invalid_disclosure_shape_or_identity_blocks_without_fallback(changes):
    setup, source = fixture_source()
    result, metadata = disclose(source, setup, lambda data: modified(data, **changes))
    assert (result.status, result.reason, result.data, result.records, metadata) == (
        ProcessingStatus.BLOCKED, "invalid_disclosed_result", None, (), None,
    )


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def test_size_limit_includes_serialized_transformation_at_exact_boundary():
    setup, source = fixture_source()
    result, metadata = disclose(source, setup, lambda data: modified(data, content=()))
    disclosed_size = size({"result": asdict(result.data), "transformation": asdict(metadata)})
    assert disclosed_size > size(asdict(source))
    setup[1]["server"]["max_result_bytes"] = disclosed_size
    assert disclose(source, setup, lambda data: modified(data, content=()))[0].status is ProcessingStatus.ACCEPTED
    setup[1]["server"]["max_result_bytes"] -= 1
    result, metadata = disclose(source, setup, lambda data: modified(data, content=()))
    assert (result.reason, result.data, metadata) == ("disclosure_size_exceeded", None, None)


def test_disclosure_can_exceed_limit_even_if_source_fits():
    setup, source = fixture_source()
    setup[1]["server"]["max_result_bytes"] = size(asdict(source))
    result, _ = disclose(source, setup, lambda data: modified(data, content=(ExternalText("A" * 1000),)))
    assert result.reason == "disclosure_size_exceeded"


@pytest.mark.parametrize(("mode", "reason"), [
    ("blocked", "disclosure_blocked"), ("exception", "disclosure_failed"), ("records", "disclosure_failed"),
    ("unknown", "disclosure_unknown_policy"), ("destination", "disclosure_unsupported_destination"),
])
def test_policy_failures_hide_input_and_unsafe_pass_diagnostics(mode, reason):
    def block_or_fail(data):
        if mode == "blocked":
            return PassResult(PassAction.BLOCK, reason=CANARY, message=CANARY)
        if mode == "records":
            return PassResult(PassAction.MODIFY, data, records=(TransformationRecord(CANARY, CANARY),))
        raise RuntimeError(CANARY)

    handler = Mock(side_effect=block_or_fail)
    setup, source = fixture_source()
    registry, selections = policy(
        "server", handler, destination=(DisclosureDestination.TRACE if mode == "destination"
                                        else DisclosureDestination.CLI_RESULT),
    )
    if mode == "unknown":
        selections[SourceRef(SourceKind.MCP_SERVER, "server")] = CANARY
    context, servers, _ = setup
    result, metadata, policy_name = disclose_mcp_result(source, context, servers, TOOL, registry=registry, selections=selections)
    assert result.reason == reason and result.status is (
        ProcessingStatus.BLOCKED if mode == "blocked" else ProcessingStatus.FAILED
    )
    assert (result.data, result.modified, result.records, metadata) == (None, False, (), None)
    assert CANARY not in repr(result)
    assert policy_name == (None if mode in {"unknown", "destination"} else "fixture")
    assert handler.call_count == (0 if mode in {"unknown", "destination"} else 1)


class DisclosureWire(Wire):
    def definition(self):
        return {**super().definition(), "outputSchema": {"type": "object", "required": ["private", "items"]}}

    async def respond(self, request):
        response = await super().respond(request)
        message = json.loads(request.content)
        if message["method"] != "tools/call":
            return response
        reply = response.json()
        payload = reply["result"]
        structured = {"private": CANARY, "items": [1, 2, 3]}
        payload["structuredContent"] = structured
        payload["content"] = [
            {"type": "text", "text": json.dumps(structured)},  # removed by source deduplication
            {"type": "text", "text": f"Private: {CANARY}"},
            {"type": "text", "text": json.dumps({"different": CANARY})},
            {"type": "resource_link", "uri": f"fixture://{CANARY}", "name": CANARY, "description": CANARY},
        ]
        return httpx2.Response(200, json=reply)


def redact_content(data):
    assert len(data.content) == 3
    plain, encoded, link = data.content
    content = (
        replace(plain, text="Private: [redacted]"),
        replace(encoded, text=json.dumps({"different": "[redacted]"})),
        replace(link, uri="fixture://redacted", name="[redacted]", description="[redacted]"),
    )
    return PassResult(PassAction.MODIFY, replace(data, content=content), records=(REDACT,))


def omit_and_truncate(data):
    return PassResult(
        PassAction.MODIFY, replace(data, structured_content={"items": data.structured_content["items"][:1]}),
        records=(OMIT, TRUNCATE),
    )


def inject_cli_policy(monkeypatch, *handlers):
    registry, selections = policy(ID, *handlers)

    def invoke(*args, **kwargs):
        return execute_and_process_mcp_tool(
            *args, **{**kwargs, "disclosure_registry": registry, "disclosure_selections": selections},
        )

    monkeypatch.setattr(
        "eskit.ai.mcp_invocation.execute_and_process_mcp_tool",
        invoke,
    )


@pytest.mark.parametrize("as_json", [True, False])
def test_cli_discloses_only_transformed_representations(tmp_path, capsys, monkeypatch, as_json):
    inject_cli_policy(monkeypatch, redact_content, omit_and_truncate)
    wire = DisclosureWire()
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}', as_json=as_json) == ExitCode.SUCCESS
    output = capsys.readouterr()
    assert CANARY not in output.out + output.err
    assert output.err == ""
    assert len(wire.calls) == wire.simulated_effects == 1
    if as_json:
        payload = json.loads(output.out)
        assert payload["execution"]["invocation_attempts"] == payload["execution"]["permitted_requests"] == 1
        processing = payload["processing"]
        assert processing["transformation"] == {
            "modified": True, "schema_preserved": False,
            "records": [asdict(record) for record in (REDACT, OMIT, TRUNCATE)],
        }
        assert processing["result"]["structured_content"] == {"items": [1]}
        assert processing["result"]["content"][2]["uri"] == "fixture://redacted"
    else:
        assert output.out.index("Transformation") < output.out.index("External Tool Result")
        assert "Source schema: does not conform" in output.out
        assert "redact (privacy)\nomit (privacy)\ntruncate (size_limit)" in output.out


def test_cli_passthrough_dedup_does_not_report_a_disclosure_change(tmp_path, capsys, monkeypatch):
    wire = DisclosureWire()
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}') == ExitCode.SUCCESS
    processing = json.loads(capsys.readouterr().out)["processing"]
    assert "transformation" not in processing
    assert len(processing["result"]["content"]) == 3
    assert processing["result"]["structured_content"]["private"] == CANARY


@pytest.mark.parametrize(("case", "maximum", "reason"), [
    ("schema", 8192, "output_schema_mismatch"), ("success", 1, "result_size_exceeded"),
])
def test_source_rejection_precedes_disclosure(tmp_path, capsys, monkeypatch, case, maximum, reason):
    handler = Mock(side_effect=AssertionError("Disclosure should not run"))
    inject_cli_policy(monkeypatch, handler)
    wire = Wire(case=case)
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"], max_result_bytes=maximum),
                   "call", ID, "echo", "--args", '{"value":"fixture"}') == ExitCode.FAILURE
    processing = json.loads(capsys.readouterr().out)["processing"]
    assert processing["reason"] == reason and processing["result"] is None
    assert "transformation" not in processing
    handler.assert_not_called()
    assert len(wire.calls) == 1


def test_cli_disclosure_block_hides_all_representations_without_retry(tmp_path, capsys, monkeypatch):
    def block(_):
        return PassResult(PassAction.BLOCK, reason=CANARY, message=CANARY)

    inject_cli_policy(monkeypatch, redact_content, block)
    wire = DisclosureWire()
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}') == ExitCode.FAILURE
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["execution"]["status"] == "success"
    assert payload["execution"]["invocation_attempts"] == payload["execution"]["permitted_requests"] == 1
    assert payload["execution"]["cleanup_reason"] is None
    assert payload["processing"]["reason"] == "disclosure_blocked"
    assert payload["processing"]["result"] is None and "transformation" not in payload["processing"]
    assert CANARY not in output.out + output.err and len(wire.calls) == wire.simulated_effects == 1


def test_protocol_error_diagnostics_bypass_disclosure(tmp_path, capsys, monkeypatch):
    handler = Mock(side_effect=AssertionError("Disclosure should not run"))
    inject_cli_policy(monkeypatch, handler)
    wire = ErrorWire(400)
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}', debug=True) == ExitCode.FAILURE
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["processing"] is None and payload["execution"]["external_error"]["code"] == -32021
    assert "MCP response debug" in output.err
    handler.assert_not_called()
    assert len(wire.calls) == 1


def test_cli_remote_tool_error_can_disclose_a_modified_result(tmp_path, capsys, monkeypatch):
    inject_cli_policy(monkeypatch, lambda data: modified(data, content=(ExternalText("[redacted]"),)))
    wire = Wire(case="remote_error")
    with wire.manager(monkeypatch):
        assert cli(config_path(tmp_path, pre_confirmed=["echo"]), "call", ID, "echo",
                   "--args", '{"value":"fixture"}') == ExitCode.FAILURE
    payload = json.loads(capsys.readouterr().out)
    assert payload["execution"]["status"] == "remote_error"
    assert payload["processing"]["status"] == "accepted"
    assert payload["processing"]["result"]["is_error"] is True
    assert payload["processing"]["transformation"] == {"modified": True, "schema_preserved": None, "records": []}
    assert len(wire.calls) == 1
