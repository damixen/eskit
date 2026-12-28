from copy import deepcopy
from unittest.mock import Mock

import pytest
from mcp.types import ListToolsResult, Tool, ToolAnnotations

from eskit.ai.context import ActivationStatus, ContextToolBuilder, NativeContextLoader
from eskit.ai.mcp_context import MCPContextLoader
from eskit.clients.mcp_policy import ConfirmationDecision, evaluate_mcp_confirmation
from eskit.utils.config import parse_mcp_servers


@pytest.mark.parametrize(
    ("hints", "trusted_reason"),
    [
        (None, "unknown_operation"),
        ({}, "unknown_operation"),
        ({"readOnlyHint": False}, "unknown_operation"),
        ({"readOnlyHint": None, "destructiveHint": None}, "unknown_operation"),
        ({"idempotentHint": True, "openWorldHint": False}, "unknown_operation"),
        ({"readOnlyHint": True}, "trusted_non_destructive"),
        ({"destructiveHint": False}, "trusted_non_destructive"),
        ({"readOnlyHint": False, "destructiveHint": False}, "trusted_non_destructive"),
        ({"destructiveHint": True}, "destructive_hint"),
        ({"readOnlyHint": True, "destructiveHint": True}, "destructive_hint"),
    ],
)
def test_confirmation_matrix_with_sdk_annotations(hints, trusted_reason):
    tool = Tool(name="echo", input_schema={"type": "object"}, annotations=hints)
    original_tool = tool.model_dump()
    destructive = trusted_reason == "destructive_hint"
    cases = [
        ({}, True, "strict_default"),
        ({"policy": "strict", "pre_confirmed": ["echo"]}, False, "pre_confirmed"),
        ({"policy": "trusted"}, trusted_reason == "unknown_operation", trusted_reason),
        ({"policy": "trusted", "require_confirmation": ["echo"]}, True, "explicit_confirmation"),
    ]
    for settings, required, reason in cases:
        original_settings = deepcopy(settings)
        expected = ConfirmationDecision(True, "destructive_hint") if destructive else (
            ConfirmationDecision(required, reason)
        )
        for _ in range(2):
            assert evaluate_mcp_confirmation(settings, tool.name, tool.annotations) == expected
        assert settings == original_settings
        assert tool.model_dump() == original_tool


@pytest.mark.parametrize("other_name", ["Echo", "echo*", "mcp__server__echo", "echo "])
def test_exceptions_match_exact_remote_name(other_name):
    assert evaluate_mcp_confirmation(
        {"pre_confirmed": [other_name]}, "echo", None,
    ) == ConfirmationDecision(True, "strict_default")
    assert evaluate_mcp_confirmation(
        {"policy": "trusted", "require_confirmation": [other_name]},
        "echo",
        ToolAnnotations(readOnlyHint=True),
    ) == ConfirmationDecision(False, "trusted_non_destructive")


@pytest.mark.parametrize(
    "settings",
    [
        {"policy": "unexpected", "pre_confirmed": ["echo"]},
        {"policy": None},
        {"policy": "trusted", "pre_confirmed": ["echo"]},
        {"policy": "strict", "require_confirmation": ["echo"]},
        {"policy": "trusted", "require_confirmation": None},
        {"pre_confirmed": "echo"},
    ],
)
def test_invalid_policy_state_requires_confirmation(settings):
    assert evaluate_mcp_confirmation(
        settings, "echo", ToolAnnotations(readOnlyHint=True),
    ) == ConfirmationDecision(True, "invalid_policy")


@pytest.mark.parametrize(
    "settings",
    [
        {"pre_confirmed": ["excluded", "absent"]},
        {"policy": "trusted", "require_confirmation": ["excluded", "absent"]},
    ],
)
def test_confirmation_exceptions_do_not_expand_discovery_eligibility(settings):
    manager = Mock()
    manager.connect.return_value.list_tools.return_value = ListToolsResult(
        tools=[
            Tool(name=name, input_schema={"type": "object"})
            for name in ("eligible", "excluded", "unlisted")
        ],
    )
    servers = parse_mcp_servers({"mcp_servers": {"test": {
        "url": "https://example.invalid",
        "context": "telemetry",
        "description": "Fixture tools.",
        "filter": {"include": ["eligible", "excluded"], "exclude": ["excluded"]},
        **settings,
    }}}, frozenset())
    loader = MCPContextLoader(servers, manager)
    builder = ContextToolBuilder(
        NativeContextLoader({"commands": {}}),
        [loader],
        restricted_contexts=loader.available_contexts,
    )

    assert builder.add_context("telemetry", model_requested=True).status is ActivationStatus.UNAVAILABLE
    manager.connect.assert_not_called()
    assert builder.add_context("telemetry").status is ActivationStatus.LOADED
    snapshot = builder.get_context()
    assert set(snapshot.bindings) == {"mcp__test__eligible"}
    assert {tool.name for tool in snapshot.provider_tools} == {"mcp__test__eligible", "ask_user", "wait_tool", "add_context"}
