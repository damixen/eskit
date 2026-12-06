from dataclasses import asdict, replace
import json
from unittest.mock import Mock

import pytest
from mcp.types import AudioContent, CallToolResult, EmbeddedResource, ImageContent
from mcp.types import ListToolsResult, ResourceLink, TextContent, TextResourceContents, Tool

from eskit.ai.context import ActivationStatus, ContextToolBuilder, NativeContextLoader
from eskit.ai.external_result import ExternalResourceLink, ExternalText
from eskit.ai.mcp_context import MCPContextLoader
from eskit.ai.mcp_execution import MCPExecutionResult, MCPExecutionStatus
from eskit.ai.mcp_result import process_mcp_execution_result
from eskit.ai.processing import ProcessingStatus
from eskit.utils.config import parse_mcp_servers


TOOL = "mcp__server__tool"


def fixture(output_schema=None, **settings):
    servers = parse_mcp_servers({"mcp_servers": {"server": {
        "context": "fixture", "description": "Test tools.", "url": "https://example.invalid",
        **settings,
    }}}, frozenset())
    manager = Mock()
    manager.connect.return_value.list_tools.return_value = ListToolsResult(tools=[
        Tool(name="tool", input_schema={"type": "object"}, output_schema=output_schema),
    ])
    loader = MCPContextLoader(servers, manager)
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    assert builder.add_context("fixture").status is ActivationStatus.LOADED
    manager.reset_mock()
    return builder.get_context(), servers, manager


def process(raw, *, setup=None):
    context, servers, manager = setup if setup is not None else fixture()
    status = MCPExecutionStatus.REMOTE_ERROR if raw.is_error else MCPExecutionStatus.SUCCESS
    execution = MCPExecutionResult(status, "server", "tool", 1, raw_result=raw)
    processed = process_mcp_execution_result(execution, context, servers, TOOL)
    assert execution.status is status and execution.raw_result is raw
    assert not manager.mock_calls
    return processed


def test_normalize_order_provenance_copy_and_metadata_exclusion():
    raw = CallToolResult(
        content=[
            TextContent(text="First", meta={"private": 1}),
            ResourceLink(
                uri="https://example.invalid/resource", name="details", description="Optional description",
                mime_type="text/plain", size=123, meta={"private": 2},
                annotations={"audience": ["user"]},
            ),
            TextContent(text='{"different": 1}'),
        ],
        structured_content={"nested": [{"value": 2}]},
        meta={"private": 3},
    )
    outcome = process(raw)
    assert outcome.status is ProcessingStatus.ACCEPTED
    value = outcome.data
    assert (value.source_type, value.source_id, value.tool_name, value.is_error) == ("mcp", "server", "tool", False)
    assert value.content == (
        ExternalText("First"),
        ExternalResourceLink("https://example.invalid/resource", "details", "Optional description", "text/plain"),
        ExternalText('{"different": 1}'),
    )
    assert "private" not in str(asdict(value))
    value.structured_content["nested"][0]["value"] = 99
    assert raw.structured_content == {"nested": [{"value": 2}]}


@pytest.mark.parametrize(("unsupported", "label"), [
    (ImageContent(data="AA==", mime_type="image/png"), "image"),
    (AudioContent(data="AA==", mime_type="audio/wav"), "audio"),
    (EmbeddedResource(resource=TextResourceContents(uri="file:///fixture", text="private")), "resource"),
    ({"type": "future"}, None),
])
def test_unsupported_mixed_block_rejects_entire_result(unsupported, label):
    raw = CallToolResult.model_construct(content=[TextContent(text="otherwise valid"), unsupported])
    outcome = process(raw)
    assert (outcome.status, outcome.data) == (ProcessingStatus.BLOCKED, None)
    if label is None:
        assert outcome.reason == "invalid_content"
        assert "future" not in outcome.message
    else:
        assert outcome.reason == "unsupported_content_type"
        assert outcome.message == f"MCP result contains unsupported content type '{label}' at content[1]."
    assert "otherwise valid" not in repr(outcome)
    assert "AA==" not in repr(outcome)
    assert "file:///fixture" not in repr(outcome)


@pytest.mark.parametrize(
    ("content", "structured", "reason"),
    [
        ([TextContent(text="\ud800")], None, "invalid_encoding"),
        ([], {"\ud800": "value"}, "invalid_encoding"),
        ([], {1: "value"}, "invalid_content"),
        ([], {"nested": float("inf")}, "invalid_content"),
        ([], {"nested": (1, 2)}, "invalid_content"),
        ([], ["not an object"], "invalid_content"),
    ],
)
def test_invalid_encoding_and_json(content, structured, reason):
    raw = CallToolResult.model_construct(content=content, structured_content=structured)
    outcome = process(raw)
    assert (outcome.status, outcome.reason, outcome.data) == (ProcessingStatus.BLOCKED, reason, None)


def test_cyclic_structured_content_is_blocked():
    cyclic = {}
    cyclic["loop"] = cyclic
    outcome = process(CallToolResult.model_construct(content=[], structured_content=cyclic))
    assert outcome.status is ProcessingStatus.BLOCKED
    assert outcome.data is None


def test_exact_utf8_size_boundary_before_deduplication_and_output_schema():
    raw = CallToolResult(content=[TextContent(text="é")], structured_content={"value": "é"})
    envelope = json.dumps(
        asdict(process(raw).data), ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
    )
    size = len(envelope.encode("utf-8"))
    assert process(raw, setup=fixture(max_result_bytes=size)).status is ProcessingStatus.ACCEPTED
    rejection = process(raw, setup=fixture(
        output_schema={"type": "object", "required": ["absent"]}, max_result_bytes=size - 1,
    ))
    assert rejection.reason == "result_size_exceeded"
    assert str(size) in rejection.message
    assert str(size - 1) in rejection.message

    duplicate = CallToolResult(content=[TextContent(text='{"value":"é"}')], structured_content={"value": "é"})
    compact_result = process(duplicate)
    assert compact_result.data.content == ()
    compact_size = len(json.dumps(
        asdict(compact_result.data), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8"))
    assert process(duplicate, setup=fixture(max_result_bytes=compact_size)).reason == "result_size_exceeded"


@pytest.mark.parametrize(
    ("schema", "structured", "is_error", "reason"),
    [
        (None, None, False, None),
        ({"type": "object"}, None, False, "missing_structured_content"),
        ({"type": "object", "required": ["x"]}, {}, False, "output_schema_mismatch"),
        ({"type": "object", "required": ["x"]}, None, True, None),
        ({"required": 1}, {}, False, "invalid_output_schema"),
        ({"$ref": "https://example.invalid/private"}, {}, False, "invalid_output_schema"),
        ({"$schema": "http://json-schema.org/draft-07/schema#"}, {}, False, "unsupported_output_schema_dialect"),
        ({"$schema": []}, {}, False, "invalid_output_schema"),
        ({"$ref": "#/$defs/object", "$defs": {"object": {"type": "object"}}}, {}, False, None),
    ],
)
def test_output_schema_on_success_only(schema, structured, is_error, reason):
    raw = CallToolResult(content=[], structured_content=structured, is_error=is_error)
    outcome = process(raw, setup=fixture(schema))
    assert outcome.reason == reason
    if reason is None:
        assert outcome.status is ProcessingStatus.ACCEPTED
        assert outcome.data.is_error is is_error
    else:
        assert outcome.status is ProcessingStatus.BLOCKED
        assert outcome.data is None
        assert "example.invalid" not in outcome.message


@pytest.mark.parametrize(
    ("text", "structured", "removed"),
    [
        (' { "y": [true, null], "x": 1 } ', {"x": 1, "y": [True, None]}, True),
        ('{"x":1}', {"x": True}, False),
        ('{"x":true}', {"x": 1}, False),
        ('{"x":1.0}', {"x": 1}, False),
        ('{"x":0.1}', {"x": 0.1}, True),
        ('{"x":0.10000000000000001}', {"x": 0.1}, False),
        ('{"x":1,"x":1}', {"x": 1}, False),
        ('{"x":NaN}', {"x": 1}, False),
        ('{"x":-0}', {"x": 0}, False),
        ('{"x":[2,1]}', {"x": [1, 2]}, False),
        ('prefix {"x":1}', {"x": 1}, False),
    ],
)
def test_duplicate_equivalence_preserves_ambiguous_text(text, structured, removed):
    raw = CallToolResult(
        content=[TextContent(text="before"), TextContent(text=text), TextContent(text="after")],
        structured_content=structured,
    )
    assert process(raw).data.content == (
        (ExternalText("before"), ExternalText("after")) if removed else
        (ExternalText("before"), ExternalText(text), ExternalText("after"))
    )


def test_nondecodable_execution_not_processed_and_registration_checks_fail_closed():
    context, servers, _ = fixture()
    execution = MCPExecutionResult(MCPExecutionStatus.INVOCATION_FAILED, "server", "tool", 1)
    assert process_mcp_execution_result(execution, context, servers, TOOL) is None

    execution = replace(execution, status=MCPExecutionStatus.SUCCESS)
    assert process_mcp_execution_result(execution, context, servers, TOOL).reason == "missing_sdk_result"
    assert process_mcp_execution_result(execution, context, servers, "wrong").reason == "missing_result_registration"


def test_remote_error_still_applies_content_and_size_limits():
    error = CallToolResult(content=[TextContent(text="remote error")], is_error=True)
    outcome = process(error, setup=fixture(max_result_bytes=1))
    assert (outcome.status, outcome.reason, outcome.data) == (
        ProcessingStatus.BLOCKED, "result_size_exceeded", None,
    )
