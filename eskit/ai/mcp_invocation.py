"""Compose internal MCP execution and processing without provider dispatch."""

from dataclasses import dataclass

from eskit.ai.external_result import ExternalProcessingResult
from eskit.ai.mcp_execution import MCPExecutionResult, execute_mcp_tool
from eskit.ai.mcp_result import process_mcp_execution_result


@dataclass(frozen=True)
class ProcessedMCPInvocation:
    execution: MCPExecutionResult
    processing: ExternalProcessingResult | None


def execute_and_process_mcp_tool(context, servers, manager, tool_name, arguments, *, confirm):
    execution = execute_mcp_tool(context, servers, manager, tool_name, arguments, confirm=confirm)
    processing = process_mcp_execution_result(execution, context, servers, tool_name)
    return ProcessedMCPInvocation(execution, processing)
