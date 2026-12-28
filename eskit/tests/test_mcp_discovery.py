from unittest.mock import Mock

import pytest
from mcp.types import ListToolsResult, Tool

from eskit.ai.context import (
    ActivationStatus,
    ContextToolBuilder,
    MCPToolBinding,
    NativeContextLoader,
)
from eskit.ai.mcp_context import MCPContextLoader
from eskit.clients import mcp_discovery
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_discovery import discover_mcp_tools
from eskit.events.generated import EventEmitter


def page(*names, cursor=None):
    return ListToolsResult(
        next_cursor=cursor,
        tools=[Tool(name=name, input_schema={"type": "object"}) for name in names],
    )


@pytest.mark.parametrize(
    ("pages", "settings", "selected", "missing", "termination", "received", "evaluated"),
    [
        ([page("a", "b")], {}, ["a", "b"], [], "catalog_exhausted", 2, 2),
        ([page("a", cursor="opaque"), page("b")], {}, ["a", "b"], [],
         "catalog_exhausted", 2, 2),
        ([page("a", "b", "c")], {"max_tools": 2}, ["a", "b"], [],
         "max_tools_reached", 3, 2),
        ([page("a", cursor="opaque")], {"max_tools": 1}, ["a"], [],
         "max_tools_reached", 1, 1),
        ([page("a", "b", "c", cursor="opaque")], {"filter": {"include": ["b", "a"], "exclude": ["a"]}},
         ["b"], [], "include_satisfied", 3, 2),
        ([], {"filter": {"include": []}}, [], [], "include_satisfied", 0, 0),
        ([page()], {}, [], [], "catalog_exhausted", 0, 0),
        ([page("a")], {"filter": {"include": ["b"]}}, [], ["b"],
         "catalog_exhausted", 1, 1),
        ([page("a", cursor="opaque")], {"max_tools": 1, "filter": {"include": ["a", "b"]}},
         ["a"], [], "max_tools_reached", 1, 1),
    ],
)
def test_discovery_stops_without_extra_requests(
    pages, settings, selected, missing, termination, received, evaluated,
):
    manager = Mock()
    listing = manager.connect.return_value.list_tools
    listing.side_effect = pages
    events = Mock(spec=EventEmitter)

    result = discover_mcp_tools(manager, "source", settings, events=events)

    manager.connect.assert_called_once_with("source")
    assert listing.call_count == len(pages)
    assert [call.kwargs["cursor"] for call in listing.call_args_list] == [None, "opaque"][:len(pages)]
    assert all(0 < call.kwargs["timeout"] <= 60 for call in listing.call_args_list)
    assert [tool.name for tool in result.tools] == selected
    assert result.missing_includes == tuple(missing)
    details = events.mcp_tool_discovery_completed.call_args.kwargs
    assert details["termination"] == termination
    assert details["received"] == received
    assert details["evaluated"] == evaluated
    assert details["selected"] == len(selected)
    assert details["exclusions"] == evaluated - len(selected)
    assert [tool["remote_tool_name"] for tool in details["selected_tools"]] == selected
    start = events.mcp_tool_discovery_started.call_args.kwargs
    assert start["include"] == settings.get("filter", {}).get("include")
    assert start["exclude"] == settings.get("filter", {}).get("exclude", [])


@pytest.mark.parametrize(
    ("pages", "limit", "reason"),
    [
        ([page("a", cursor="repeat"), page("b", cursor="repeat")], 100, "repeated_cursor"),
        ([page("a", cursor="next")], 1, "page_limit"),
        ([page("a", "a")], 100, "duplicate_remote_tool"),
        ([page("a", cursor="next"), page("a")], 100, "duplicate_remote_tool"),
        ([page("a", cursor="next"), MCPClientError("Page failed.", reason="discovery_failed")],
         100, "discovery_failed"),
    ],
)
def test_discovery_failure_never_returns_a_partial_catalog(monkeypatch, pages, limit, reason):
    monkeypatch.setattr(mcp_discovery, "_PAGE_LIMIT", limit)
    manager = Mock()
    manager.connect.return_value.list_tools.side_effect = pages
    events = Mock(spec=EventEmitter)
    with pytest.raises(MCPClientError) as error:
        discover_mcp_tools(manager, "source", {}, events=events)
    assert error.value.reason == reason
    assert events.mcp_tool_discovery_completed.call_args.kwargs["selected_tools"] is None
    assert manager.connect.return_value.list_tools.call_count == len(pages)


def test_catalog_snapshot_keeps_contract_and_is_detached():
    manager = Mock()
    tool = Tool(
        name="fixture", description="Synthetic description",
        input_schema={"type": "object", "properties": {"x": {"type": "integer"}}},
        output_schema={"type": "object"}, annotations={"readOnlyHint": False, "destructiveHint": True},
    )
    manager.connect.return_value.list_tools.return_value = ListToolsResult(tools=[tool])
    events = Mock(spec=EventEmitter)
    result = discover_mcp_tools(manager, "source", {}, events=events)
    result.tools[0].input_schema["properties"]["x"]["type"] = "string"
    assert events.mcp_tool_discovery_completed.call_args.kwargs["selected_tools"] == [{
        "remote_tool_name": "fixture", "description": "Synthetic description",
        "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
        "output_schema": {"type": "object"}, "annotations": {"readOnlyHint": False, "destructiveHint": True},
    }]


def test_discovery_reports_origin_when_credentials_fail_before_connection():
    manager = Mock()
    manager.connect.side_effect = MCPClientError("Fixture credential unavailable.", reason="missing_credential")
    events = Mock(spec=EventEmitter)
    with pytest.raises(MCPClientError, match="credential unavailable"):
        discover_mcp_tools(manager, "source", {
            "url": "https://user:private@[2001:db8::1]:8443/private-path?token=private#private",
        }, events=events)
    assert events.mcp_tool_discovery_started.call_args.kwargs["server_origin"] == "https://[2001:db8::1]:8443"
    assert events.mcp_tool_discovery_completed.call_args.kwargs["selected_tools"] is None
    events.mcp_connection_started.assert_not_called()
    assert events.mcp_tool_discovery_started.call_args.kwargs["server_url"] == (
        "https://user:private@[2001:db8::1]:8443/private-path?token=private#private"
    )


def test_discovery_stops_at_listing_deadline_before_reading_another_page(monkeypatch):
    clock = iter([0, 10, 10, 70, 70])
    monkeypatch.setattr(mcp_discovery, "monotonic", lambda: next(clock))
    manager = Mock()
    manager.connect.return_value.list_tools.return_value = page("one", cursor="next")
    with pytest.raises(MCPClientError, match="deadline"):
        discover_mcp_tools(manager, "source", {})
    manager.connect.return_value.list_tools.assert_called_once_with(cursor=None, timeout=60)


def server(context):
    return {"url": "https://example.invalid", "context": context, "description": context}


@pytest.mark.parametrize(
    ("invalid", "reason"),
    [
        (Tool(name="a/b", input_schema={"type": "object"}), "invalid_tool_name"),
        (Tool(name="a" * 64, input_schema={"type": "object"}), "invalid_tool_name"),
        (Tool(name="broken", input_schema={"type": "object", "properties": {"x": 1}}),
         "invalid_tool_schema"),
    ],
)
def test_failed_mcp_preparation_leaves_snapshot_intact_and_can_retry(invalid, reason):
    manager = Mock()
    listing = manager.connect.return_value.list_tools
    schema = {
        "type": "object", "properties": {"x": {"type": "integer", "minimum": 2}},
        "required": ["x"], "additionalProperties": False,
    }
    valid = Tool(name="echo", description="fixture", input_schema=schema,
                 output_schema={"type": "object"}, annotations={"readOnlyHint": True})
    listing.side_effect = [ListToolsResult(tools=[invalid]), ListToolsResult(tools=[valid])]
    loader = MCPContextLoader({"server": server("telemetry")}, manager)
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    before = builder.get_context()
    assert not listing.called

    rejected = builder.add_context("telemetry")
    assert rejected.status is ActivationStatus.FAILED
    assert rejected.reason == reason
    assert builder.get_context() is before
    assert not loader.active_contexts
    assert not loader.build().bindings

    assert builder.add_context("telemetry").status is ActivationStatus.LOADED
    compiled = builder.get_context()
    assert compiled.bindings == {"mcp__server__echo": MCPToolBinding("server", "echo")}
    compiled.bindings.clear()
    assert compiled.bindings
    assert compiled.tools[0].input_schema == schema
    assert [tool.name for tool in compiled.provider_tools] == ["mcp__server__echo", "ask_user", "wait_tool", "add_context"]
    assert loader.build().original_tools["server"][0] == valid
    assert builder.add_context("telemetry").status is ActivationStatus.ALREADY_ACTIVE
    builder.build()
    assert listing.call_count == 2


def test_mcp_alias_collision_leaves_other_mcp_context_committed():
    manager = Mock()
    manager.connect.return_value.list_tools.side_effect = [page("b__c"), page("c")]
    loader = MCPContextLoader({"a": server("first"), "a__b": server("second")}, manager)
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    assert builder.add_context("first").status is ActivationStatus.LOADED
    first = builder.get_context()
    assert builder.add_context("second").reason == "duplicate_tool"
    assert builder.get_context() is first
    assert loader.active_contexts == {"first"}
    assert first.bindings["mcp__a__b__c"] == MCPToolBinding("a", "b__c")
