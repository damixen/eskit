"""Compose internal MCP execution and processing without provider dispatch."""

from dataclasses import dataclass, replace
from time import monotonic
from typing import Literal

from mcp.types import CallToolResult

from eskit.ai.external_result import ExternalProcessingResult
from eskit.ai.mcp_disclosure import TransformationMetadata, disclose_mcp_result
from eskit.ai.mcp_execution import MCPExecutionResult, execute_mcp_tool
from eskit.ai.mcp_result import can_process_mcp_result, process_mcp_execution_result
from eskit.data_policy import DisclosureDestination
from eskit.events.generated import EventEmitter
from eskit.processing import ProcessingStatus
from eskit.tool_lifecycle import ToolLifecycle, elapsed_ms


@dataclass(frozen=True)
class ProcessedMCPInvocation:
    execution: MCPExecutionResult
    processing: ExternalProcessingResult | None
    transformation: TransformationMetadata | None = None


def _source_input_metrics(raw: CallToolResult | None) -> tuple[int | None, bool | None]:
    if type(raw) is not CallToolResult:
        return None, None
    content = getattr(raw, "content", None)
    structured = getattr(raw, "structured_content", None)
    return len(content) if type(content) is list else None, structured is not None


def complete_mcp_processing(
    events: EventEmitter,
    lifecycle: ToolLifecycle,
    stage: Literal["post_invocation", "pre_disclosure"],
    destination: str | None,
    result: ExternalProcessingResult,
    duration_ms: int,
    input_count: int | None,
    input_structured: bool | None,
    schema_preserved: bool | None = None,
    data_policy: str | None = None,
) -> None:
    output = result.data if result.status is ProcessingStatus.ACCEPTED else None
    events.tool_processing_completed(
        call_id=lifecycle.call_id, server_id=lifecycle.server_id, tool_name=lifecycle.tool_name,
        implementation=lifecycle.implementation,
        stage=stage, destination=destination, status=result.status.value, reason=result.reason,
        duration_ms=duration_ms, modified=result.modified, schema_preserved=schema_preserved, data_policy=data_policy,
        transformation_records=[
            {"operation": record.operation.value, "reason": record.reason.value}
            for record in result.records
        ],
        input_content_count=input_count, input_has_structured_content=input_structured,
        output_content_count=len(output.content) if output is not None else None,
        output_has_structured_content=output.structured_content is not None if output is not None else None,
        sources=lifecycle.sources,
    )


def process_mcp_source_result(
    execution, context, servers, tool_name, *, lifecycle, events, deduplicate_text=True,
):
    if not can_process_mcp_result(execution):
        return None
    input_count, input_structured = _source_input_metrics(execution.raw_result)
    events.tool_processing_started(
        call_id=lifecycle.call_id, server_id=lifecycle.server_id, tool_name=lifecycle.tool_name,
        implementation=lifecycle.implementation,
        stage="post_invocation", sources=lifecycle.sources,
    )
    started = monotonic()
    processing = process_mcp_execution_result(
        execution, context, servers, tool_name, deduplicate_text=deduplicate_text,
    )
    duration = elapsed_ms(started)
    if processing is not None:
        complete_mcp_processing(
            events, lifecycle, "post_invocation", None, processing, duration, input_count, input_structured,
        )
    return processing


def execute_and_process_mcp_tool(
    context, servers, manager, tool_name, arguments, *, confirm, disclosure_registry=None, disclosure_selections=None,
    lifecycle: ToolLifecycle | None = None,
    events: EventEmitter | None = None,
    progress: bool = False,
):
    if lifecycle is None:
        lifecycle = ToolLifecycle(implementation="mcp")
    if events is None:
        events = EventEmitter()
    execution = execute_mcp_tool(
        context, servers, manager, tool_name, arguments, confirm=confirm, lifecycle=lifecycle, events=events,
        disclosure_selections=disclosure_selections, disclosure_registry=disclosure_registry, progress=progress,
    )
    processing = process_mcp_source_result(
        execution, context, servers, tool_name, lifecycle=lifecycle, events=events,
    )
    execution = replace(execution, raw_result=None)
    if processing is None:
        return ProcessedMCPInvocation(execution, None)
    if processing.status is not ProcessingStatus.ACCEPTED:
        return ProcessedMCPInvocation(execution, processing)

    source = processing.data
    destination = DisclosureDestination.CLI_RESULT.value
    events.tool_processing_started(
        call_id=lifecycle.call_id, server_id=lifecycle.server_id, tool_name=lifecycle.tool_name,
        implementation=lifecycle.implementation,
        stage="pre_disclosure", destination=destination, sources=lifecycle.sources,
    )
    started = monotonic()
    disclosure, transformation, data_policy = disclose_mcp_result(
        source, context, servers, tool_name,
        registry=disclosure_registry, selections=disclosure_selections,
    )
    complete_mcp_processing(
        events, lifecycle, "pre_disclosure", destination, disclosure, elapsed_ms(started),
        len(source.content), source.structured_content is not None,
        transformation.schema_preserved if transformation is not None else None,
        data_policy=data_policy,
    )
    return ProcessedMCPInvocation(execution, disclosure, transformation)
