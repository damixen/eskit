from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

from jsonschema import Draft202012Validator
from mcp.types import Tool
import pytest

from eskit.ai import helper
from eskit.ai.context import (
    ActivationStatus, ContextPreparationError, ContextToolBuilder,
    ExternalContextBuildResult, NativeContextLoader,
)
from eskit.ai.helper_anthropic import to_anthropic_tools
from eskit.ai.helper_ollama import to_ollama_tools
from eskit.ai.mcp_context import MCPContextLoader, convert_mcp_tool, register_mcp_catalog
from eskit.cli import build_parser, describe_parser
from eskit.clients.mcp_discovery import MCPDiscoveryResult
from eskit.clients.mcp_invocation import CatalogToken
from eskit.events.generated import EventEmitter


ALIAS = "mcp__fixture__echo"
TOKEN = CatalogToken("generation", 4)
SCHEMA = {
    "type": "object",
    "$defs": {
        "filters": {
            "type": "object",
            "properties": {"active": {"type": "boolean"}},
            "additionalProperties": False,
        },
    },
    "properties": {
        "text": {"type": "string", "description": "Text to echo.", "minLength": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 10},
        "ratio": {"type": "number", "exclusiveMinimum": 0},
        "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "filters": {"$ref": "#/$defs/filters"},
    },
    "required": ["text"],
    "additionalProperties": False,
}


def catalog(*tools):
    return MCPDiscoveryResult(tools, (), TOKEN)


def test_supplied_catalog_registers_alongside_native_and_stays_out_of_agent(monkeypatch):
    original = Tool(
        name="echo", description="Echo a value.", input_schema=deepcopy(SCHEMA),
        output_schema={"type": "object"}, annotations={"readOnlyHint": True},
    )
    discovered = catalog(original)
    monkeypatch.setattr("eskit.ai.mcp_context.discover_mcp_tools", lambda *a, **kw: discovered)
    manager = Mock()
    loader = MCPContextLoader({"fixture": {"context": "telemetry", "description": "Fixture."}}, manager)
    native = NativeContextLoader(describe_parser(build_parser()), ("index",))
    builder = ContextToolBuilder(native, [loader])
    assert builder.add_context("telemetry").status is ActivationStatus.LOADED
    snapshot = builder.get_context()
    definition = next(tool for tool in snapshot.tools if tool.name == ALIAS)
    assert any(tool.name == "index_show" for tool in snapshot.tools)
    assert definition.to_dict() == {"name": ALIAS, "description": original.description, "input_schema": SCHEMA}
    binding = snapshot.bindings[ALIAS]
    assert (binding.server_id, binding.remote_tool_name, binding.registration) == ("fixture", "echo", TOKEN)
    assert snapshot.mcp_definition(ALIAS) == original

    assert to_anthropic_tools([definition]) == [
        {"name": ALIAS, "description": original.description, "input_schema": SCHEMA},
    ]
    assert to_ollama_tools([definition]) == [{
        "type": "function",
        "function": {"name": ALIAS, "description": original.description, "parameters": SCHEMA},
    }]

    definition.input_schema["properties"].clear()
    detached = snapshot.mcp_definition(ALIAS)
    detached.output_schema.clear()
    assert original.input_schema == SCHEMA and original.output_schema == {"type": "object"}
    original.input_schema.clear()
    original.output_schema.clear()
    assert next(tool for tool in snapshot.tools if tool.name == ALIAS).input_schema == SCHEMA
    assert snapshot.mcp_definition(ALIAS).output_schema == {"type": "object"}
    assert snapshot.mcp_definition(ALIAS).annotations.read_only_hint is True
    manager.connect.assert_not_called()

    ask = Mock(return_value=SimpleNamespace(tool_calls=[], text="done"))
    monkeypatch.setattr(helper, "ask", ask)
    executor = Mock()
    assert helper.run_agent("Fixture", builder, "unused", executor, EventEmitter(), {}) == "done"
    names = {tool.name for tool in ask.call_args.kwargs["tools"]}
    assert "index_show" in names and ALIAS not in names
    executor.assert_not_called()


@pytest.mark.parametrize("invalid, reason", [
    (Tool(name="echo", input_schema={"type": "object"}), "duplicate_tool"),
    (Tool(name="broken", input_schema={"type": "array"}), "invalid_tool_schema"),
    (Tool(name="broken", input_schema={"type": "object", "properties": {"x": 3}}), "invalid_tool_schema"),
])
def test_catalog_assembly_is_atomic_on_rejection(invalid, reason):
    candidate = ExternalContextBuildResult([], {})
    first = Tool(name="echo", input_schema={"type": "object"})
    with pytest.raises(ContextPreparationError) as failure:
        register_mcp_catalog(candidate, "fixture", catalog(first, invalid))
    assert failure.value.reason == reason
    assert candidate == ExternalContextBuildResult([], {})
    register_mcp_catalog(candidate, "fixture", catalog(first))
    assert candidate.tools[0].description == ""


@pytest.mark.parametrize("serialize, schema_key", [
    (to_anthropic_tools, ("input_schema",)),
    (to_ollama_tools, ("function", "parameters")),
])
def test_existing_provider_cleaner_changes_null_description_inside_const(serialize, schema_key):
    literal = {"description": None, "value": 1}
    original = Tool(name="echo", input_schema={
        "type": "object", "properties": {"item": {"const": deepcopy(literal)}},
    })
    canonical = convert_mcp_tool(original, ALIAS)
    provider_schema = serialize([canonical])[0]
    for key in schema_key:
        provider_schema = provider_schema[key]
    assert provider_schema["properties"]["item"]["const"] == {"value": 1}
    assert Draft202012Validator(canonical.input_schema).is_valid({"item": literal})
    assert not Draft202012Validator(provider_schema).is_valid({"item": literal})
    assert canonical.input_schema == original.input_schema
