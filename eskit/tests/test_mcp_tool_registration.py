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


def test_supplied_catalog_registers_and_is_offered_alongside_native(monkeypatch):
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
    assert "index_show" in names and ALIAS in names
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
def test_provider_adapter_preserves_null_description_inside_const(serialize, schema_key):
    literal = {"description": None, "value": 1}
    original = Tool(name="echo", input_schema={
        "type": "object", "properties": {"item": {"const": deepcopy(literal)}},
    })
    canonical = convert_mcp_tool(original, ALIAS)
    provider_schema = serialize([canonical])[0]
    for key in schema_key:
        provider_schema = provider_schema[key]
    assert provider_schema["properties"]["item"]["const"] == literal
    assert Draft202012Validator(canonical.input_schema).is_valid({"item": literal})
    assert Draft202012Validator(provider_schema).is_valid({"item": literal})
    assert canonical.input_schema == original.input_schema


def test_same_remote_name_is_distinct_and_catalog_cannot_be_replaced():
    candidate = ExternalContextBuildResult([], {})
    original = Tool(name="echo", input_schema={"type": "object"})
    register_mcp_catalog(candidate, "first", catalog(original))
    register_mcp_catalog(candidate, "second", catalog(original))
    before = deepcopy(candidate)
    assert {tool.name for tool in candidate.tools} == {"mcp__first__echo", "mcp__second__echo"}
    assert candidate.bindings["mcp__first__echo"].server_id == "first"
    assert candidate.bindings["mcp__second__echo"].server_id == "second"
    with pytest.raises(ContextPreparationError, match="already registered"):
        register_mcp_catalog(candidate, "first", catalog(Tool(name="new", input_schema={"type": "object"})))
    assert candidate == before


@pytest.mark.parametrize("corruption", ["alias", "binding", "schema", "token", "missing_token", "native"])
def test_compiler_rejects_inconsistent_mcp_candidate(monkeypatch, corruption):
    from dataclasses import replace

    original = Tool(name="echo", input_schema={"type": "object"})
    other = Tool(name="other", input_schema={"type": "object"})
    loader = MCPContextLoader({"fixture": {"context": "telemetry", "description": "Fixture."}}, Mock())
    monkeypatch.setattr("eskit.ai.mcp_context.discover_mcp_tools", lambda *a, **kw: catalog(original, other))
    prepare = loader.prepare_context

    def corrupt(context):
        prepared = prepare(context)
        candidate = prepared.build_result
        if corruption == "alias":
            candidate.tools[0].name = "mcp__fixture__different"
        elif corruption == "binding":
            candidate.bindings[ALIAS] = replace(candidate.bindings[ALIAS], remote_tool_name="different")
        elif corruption == "schema":
            candidate.tools[0].input_schema["required"] = ["new"]
        else:
            token = None if corruption == "missing_token" else CatalogToken("other", 9)
            other_alias = "mcp__fixture__other"
            candidate.bindings[other_alias] = replace(candidate.bindings[other_alias], registration=token)
        return prepared

    native = NativeContextLoader({"commands": {}})
    builder = ContextToolBuilder(native, [loader])
    before = builder.get_context()
    if corruption == "native":
        native_build = native.build

        def use_reserved_alias():
            result = native_build()
            result.tools.append(convert_mcp_tool(original, ALIAS))
            return result

        monkeypatch.setattr(native, "build", use_reserved_alias)
    else:
        monkeypatch.setattr(loader, "prepare_context", corrupt)
    outcome = builder.add_context("telemetry")
    assert outcome.reason == ("reserved_namespace" if corruption == "native" else "invalid_bindings")
    assert builder.get_context() is before and not loader.active_contexts


def test_registered_alias_preserves_exact_64_character_boundary():
    from eskit.ai.context import registered_mcp_tool_name

    prefix = "mcp__foo__"
    name = "a" * (64 - len(prefix))
    alias = registered_mcp_tool_name("foo", name)
    assert alias == prefix + name
    definition = convert_mcp_tool(Tool(name=name, input_schema={"type": "object"}), alias)
    assert to_anthropic_tools([definition])[0]["name"] == alias
    assert to_ollama_tools([definition])[0]["function"]["name"] == alias
    with pytest.raises(ContextPreparationError, match="unsupported generated name"):
        registered_mcp_tool_name("foo", name + "a")


def test_ollama_sdk_serialization_has_known_schema_limits():
    from ollama._types import ChatRequest, Tool as OllamaTool

    literal = {"description": None, "values": [None, {"description": None}]}
    schema = {"type": "object", "additionalProperties": False, "properties": {
        "item": {"const": literal, "enum": [literal]},
    }}
    canonical = convert_mcp_tool(Tool(name="echo", input_schema=schema), ALIAS)
    adapter_tool, = to_ollama_tools([canonical])
    serialized = ChatRequest(model="fixture", tools=[OllamaTool.model_validate(adapter_tool)]).model_dump(exclude_none=True)
    wire_schema = serialized["tools"][0]["function"]["parameters"]
    assert adapter_tool["function"]["parameters"] == schema
    assert wire_schema["properties"]["item"]["enum"] == [literal]
    assert "const" not in wire_schema["properties"]["item"]
    assert "additionalProperties" not in wire_schema
