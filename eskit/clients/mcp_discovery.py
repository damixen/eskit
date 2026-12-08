"""Bounded discovery over a borrowed MCP client manager."""

from collections.abc import Callable
from dataclasses import dataclass
import json
from time import monotonic

from mcp.types import Tool

from eskit.clients.mcp_client import MCPClientError, MCP_TRANSPORT, mcp_server_origin
from eskit.clients.mcp_client_manager import MCPClientManager
from eskit.clients.mcp_invocation import CatalogToken
from eskit.config.types import MCPServerConfig
from eskit.data_policy import SourceKind, SourceRef
from eskit.events.generated import EventEmitter


_PAGE_LIMIT = 100
_LIST_SECONDS = 60.0


@dataclass(frozen=True)
class MCPDiscoveryResult:
    tools: tuple[Tool, ...]
    missing_includes: tuple[str, ...]
    registration: CatalogToken


def _snapshot_selected_tools(tools: tuple[Tool, ...]) -> list[dict] | None:
    try:
        catalog = [
            {
                "remote_tool_name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
                "output_schema": tool.output_schema,
                "annotations": (
                    tool.annotations.model_dump(
                        by_alias=True, exclude_none=True,
                        include={"title", "read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint"},
                    ) if tool.annotations is not None else None
                ),
            }
            for tool in tools
        ]
        return json.loads(json.dumps(catalog, allow_nan=False))
    except Exception:
        return None


def discover_mcp_tools(
    manager: MCPClientManager,
    server_id: str,
    server: MCPServerConfig,
    *,
    events: EventEmitter | None = None,
    call_id: str | None = None,
    warn_missing_includes: Callable[[str, list[str]], None] | None = None,
) -> MCPDiscoveryResult:
    tool_filter = server.get("filter", {})
    exclude = set(tool_filter.get("exclude", ()))
    pending = set(tool_filter["include"]) - exclude if "include" in tool_filter else None
    max_tools = server.get("max_tools", 50)
    tools: dict[str, Tool] = {}
    pages = received = evaluated = exclusions = 0
    missing: tuple[str, ...] = ()
    termination = "interrupted"
    result = None
    started = monotonic()
    events = events if events is not None else EventEmitter()
    sources = (SourceRef(SourceKind.MCP_SERVER, server_id),)
    events.mcp_tool_discovery_started(
        server_id=server_id, max_tools=max_tools, call_id=call_id, sources=sources,
        server_origin=mcp_server_origin(server.get("url", "")), server_url=server.get("url"),
        transport=server.get("transport", MCP_TRANSPORT),
        include=list(tool_filter["include"]) if "include" in tool_filter else None,
        exclude=list(tool_filter.get("exclude", ())),
    )
    try:
        client = manager.connect(server_id)
        notifications = client.catalog_notifications
        deadline = monotonic() + _LIST_SECONDS
        cursor = None
        seen_cursors: set[str] = set()
        if pending == set():
            termination = "include_satisfied"
        else:
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise MCPClientError("MCP listing deadline exceeded.", reason="listing_timeout")
                page = client.list_tools(cursor=cursor, timeout=remaining)
                pages += 1
                received += len(page.tools)
                for definition in page.tools:
                    evaluated += 1
                    name = definition.name
                    if name in exclude or (
                        pending is not None and name not in pending and name not in tools
                    ):
                        exclusions += 1
                        continue
                    if name in tools:
                        raise MCPClientError(
                            "MCP discovery returned a duplicate selected tool.",
                            reason="duplicate_remote_tool",
                        )
                    tools[name] = definition
                    if pending is not None:
                        pending.discard(name)
                    if len(tools) == max_tools or pending == set():
                        break

                if page.next_cursor is None and evaluated == received:
                    termination = "catalog_exhausted"
                    missing = tuple(sorted(pending or ()))
                    break
                if len(tools) == max_tools:
                    termination = "max_tools_reached"
                    break
                if pending == set():
                    termination = "include_satisfied"
                    break
                cursor = page.next_cursor
                if cursor in seen_cursors:
                    raise MCPClientError("MCP discovery repeated a cursor.", reason="repeated_cursor")
                if pages >= _PAGE_LIMIT:
                    raise MCPClientError("MCP discovery exceeded its page limit.", reason="page_limit")
                seen_cursors.add(cursor)

        registration = client.catalog_token
        if client.catalog_notifications != notifications:
            raise MCPClientError("MCP catalog changed during discovery.", reason="stale_registration")
        result = MCPDiscoveryResult(tuple(tools.values()), missing, registration)
        return result
    except MCPClientError as error:
        termination = error.reason
        raise
    except Exception:
        termination = "unexpected_error"
        raise
    finally:
        events.mcp_tool_discovery_completed(
            server_id=server_id, call_id=call_id, pages=pages, received=received, evaluated=evaluated,
            selected=len(tools), exclusions=exclusions, max_tools=max_tools, missing_includes=list(missing),
            termination=termination, duration_ms=int((monotonic() - started) * 1000), sources=sources,
            selected_tools=_snapshot_selected_tools(result.tools) if result is not None else None,
        )
        if missing and warn_missing_includes is not None:
            warn_missing_includes(server_id, list(missing))
