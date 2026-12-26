"""Discovery-backed MCP context preparation for internal activation and exports."""

from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from typing import cast

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mcp.types import Tool

from eskit.ai.context import (
    ContextBuildResult,
    ContextPreparationError,
    ExternalContextBuildResult,
    MCPToolBinding,
    PreparedContext,
    registered_mcp_tool_name,
)
from eskit.ai.tool import ToolDefinition
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_client_manager import MCPClientManager
from eskit.clients.mcp_discovery import MCPDiscoveryResult, discover_mcp_tools
from eskit.config.types import MCPServerConfig
from eskit.events.generated import EventEmitter


def convert_mcp_tool(tool: Tool, name: str) -> ToolDefinition:
    """Convert a discovered definition using the caller's registration name."""
    try:
        if tool.input_schema.get("type") != "object":
            raise SchemaError("Expected an object schema.")
        Draft202012Validator.check_schema(tool.input_schema)
    except SchemaError:
        raise ContextPreparationError(
            "invalid_tool_schema", "A selected MCP tool has an invalid input schema."
        ) from None
    return ToolDefinition(name, tool.description or "", deepcopy(tool.input_schema))


def register_mcp_catalog(
    candidate: ExternalContextBuildResult, server_id: str, discovered: MCPDiscoveryResult,
) -> None:
    """Add a supplied discovery snapshot to a detached registration candidate."""
    if server_id in candidate.original_tools:
        raise ContextPreparationError("duplicate_tool", "An MCP catalog is already registered for this server.")
    tools: list[ToolDefinition] = []
    bindings: dict[str, MCPToolBinding] = {}
    for tool in discovered.tools:
        name = registered_mcp_tool_name(server_id, tool.name)
        if name in candidate.bindings or name in bindings:
            raise ContextPreparationError("duplicate_tool", "Duplicate generated MCP tool name.")
        tools.append(convert_mcp_tool(tool, name))
        bindings[name] = MCPToolBinding(server_id, tool.name, discovered.registration)

    originals = deepcopy(discovered.tools)
    candidate.tools.extend(tools)
    candidate.bindings.update(bindings)
    candidate.original_tools[server_id] = originals


class MCPContextLoader:
    def __init__(
        self,
        servers: dict[str, MCPServerConfig],
        manager: MCPClientManager,
        *,
        events: EventEmitter | None = None,
        call_id: str | None = None,
        warn_missing_includes: Callable[[str, list[str]], None] | None = None,
    ):
        self._servers = {key: server for key, server in servers.items() if server.get("enabled", True)}
        self._owners = {server["context"]: key for key, server in self._servers.items()}
        if len(self._owners) != len(self._servers):
            raise ValueError("Duplicate MCP context ownership.")
        self._manager = manager
        self._events = events
        self._call_id = call_id
        self._warn_missing_includes = warn_missing_includes
        overview = {
            key: {
                "description": server["description"],
                "metadata": {"context": server["context"], "context_level": "overview"},
            }
            for key, server in self._servers.items()
        }
        self._state: tuple[ExternalContextBuildResult, frozenset[str]] = (
            ExternalContextBuildResult([], overview), frozenset(),
        )

    @property
    def available_contexts(self) -> frozenset[str]:
        return frozenset(self._owners)

    @property
    def active_contexts(self) -> frozenset[str]:
        return self._state[1]

    def build(self) -> ExternalContextBuildResult:
        return deepcopy(self._state[0])

    @contextmanager
    def activation_scope(self, context: str):
        server_id = self._owners[context]
        previous = self._manager.registered_client(server_id)
        try:
            yield
        except BaseException as primary:
            try:
                current = self._manager.registered_client(server_id)
                cleanup_reason = (
                    self._manager.invalidate(server_id, current)
                    if current is not None and current is not previous else None
                )
            except BaseException:
                cleanup_reason = "client_cleanup_failed"
            if cleanup_reason:
                primary.add_note("MCP activation connection cleanup also failed.")
            raise

    def prepare_context(self, context: str) -> PreparedContext[ExternalContextBuildResult]:
        server_id = self._owners[context]
        try:
            discovered = discover_mcp_tools(
                self._manager, server_id, self._servers[server_id], events=self._events,
                call_id=self._call_id, warn_missing_includes=self._warn_missing_includes,
            )
        except MCPClientError as failure:
            error = ContextPreparationError(failure.reason, str(failure))
            if getattr(failure, "__notes__", ()):
                error.add_note("MCP cleanup also failed during activation.")
            raise error from None

        result = self.build()
        register_mcp_catalog(result, server_id, discovered)
        result.overview[server_id]["metadata"]["context_level"] = "active"
        return PreparedContext(context, result, self.active_contexts | {context})

    def commit_context(self, prepared: PreparedContext[ContextBuildResult]) -> None:
        self._state = (cast(ExternalContextBuildResult, prepared.build_result), prepared.active_contexts)
