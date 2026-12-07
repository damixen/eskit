"""Compose internal MCP execution and processing without provider dispatch."""

from dataclasses import dataclass, replace

from eskit.ai.external_result import ExternalProcessingResult
from eskit.ai.mcp_disclosure import TransformationMetadata, disclose_mcp_result
from eskit.ai.mcp_execution import MCPExecutionResult, execute_mcp_tool
from eskit.ai.mcp_result import process_mcp_execution_result
from eskit.events.generated import EventEmitter
from eskit.processing import ProcessingStatus
from eskit.tool_lifecycle import ToolLifecycle


@dataclass(frozen=True)
class ProcessedMCPInvocation:
    execution: MCPExecutionResult
    processing: ExternalProcessingResult | None
    transformation: TransformationMetadata | None = None


def execute_and_process_mcp_tool(
    context, servers, manager, tool_name, arguments, *, confirm, disclosure_registry=None, disclosure_selections=None,
    lifecycle: ToolLifecycle | None = None,
    events: EventEmitter | None = None,
):
    if lifecycle is None:
        lifecycle = ToolLifecycle()
    execution = execute_mcp_tool(context, servers, manager, tool_name, arguments, confirm=confirm, lifecycle=lifecycle, events=events)
    processing = process_mcp_execution_result(execution, context, servers, tool_name)
    execution = replace(execution, raw_result=None)
    if processing is None or processing.status is not ProcessingStatus.ACCEPTED:
        return ProcessedMCPInvocation(execution, processing)
    disclosure, transformation = disclose_mcp_result(
        processing.data, context, servers, tool_name,
        registry=disclosure_registry, selections=disclosure_selections,
    )
    return ProcessedMCPInvocation(execution, disclosure, transformation)
