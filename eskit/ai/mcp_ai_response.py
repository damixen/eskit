"""Admit normalized MCP results to an internal AI response."""

from dataclasses import asdict
from time import monotonic

from eskit.ai.mcp_execution import MCPExecutionResult, MCPExecutionStatus as Status
from eskit.ai.mcp_invocation import complete_mcp_processing
from eskit.ai.mcp_result import UnsupportedMCPContent
from eskit.data_policy import DisclosureDestination, PASSTHROUGH, SourceKind, SourceRef
from eskit.processing import ProcessingResult, ProcessingStatus
from eskit.result import Result, ResultCode, result_to_ai_response
from eskit.tool_lifecycle import elapsed_ms


_EXECUTION_REASONS = frozenset({
    "argument_object_required", "arguments_mismatch", "authorization_consumed",
    "authorization_rejected", "client_unavailable", "confirmation_not_granted",
    "destination_mismatch", "header_mismatch", "http_method_mismatch", "ineligible_server",
    "input_required", "invalid_binding", "invalid_json_arguments", "invalid_policy",
    "invalid_request_body", "invalid_response", "parameter_header_mismatch",
    "request_budget_exceeded", "request_failed", "request_not_sent", "request_timeout",
    "routing_header_mismatch", "schema_validation_depth", "schema_validation_failed",
    "stale_registration", "tool_name_mismatch", "unexpected_scoped_request",
    "unregistered_tool", "unresolved_schema_reference", "unsafe_confirmation_display",
    "unscoped_request", "unsupported_call_fields", "unsupported_header_mapping",
    "unsupported_lifecycle_request", "unsupported_protocol", "unsupported_request_encoding",
    "unsupported_result_type",
})
_PROCESSING_REASONS = frozenset({
    "inconsistent_sdk_result", "invalid_content", "invalid_encoding", "invalid_output_schema",
    "invalid_result_limit", "missing_result_registration", "missing_sdk_result",
    "missing_structured_content", "output_schema_mismatch", "processing_failure",
    "result_size_exceeded", "unsupported_content_type", "unsupported_output_schema_dialect",
})
_RESPONSE_STATUS = {
    Status.SUCCESS: (ResultCode.SUCCESS, "MCP execution succeeded."),
    Status.REMOTE_ERROR: (ResultCode.INTERNAL_ERROR, "The remote MCP tool reported an error."),
    Status.INVALID_ARGUMENTS: (ResultCode.INVALID_ARGUMENT, "MCP arguments failed validation."),
    Status.CANCELED: (ResultCode.CANCELED, "MCP invocation was not confirmed."),
    Status.REJECTED: (ResultCode.OPERATION_BLOCKED, "MCP invocation was rejected."),
    Status.INVOCATION_FAILED: (ResultCode.INTERNAL_ERROR, "MCP invocation failed."),
    Status.RESPONSE_REJECTED: (ResultCode.INTERNAL_ERROR, "MCP response was rejected."),
}
_FAILURE_CODES = {
    "client_unavailable": ResultCode.CONNECTION_ERROR,
    "request_timeout": ResultCode.TIMEOUT,
}
_PROVIDER = DisclosureDestination.PROVIDER
_POLICY_BLOCK = "data_policy_restriction"


def admit_mcp_ai_result(processing, execution, server, *, lifecycle, events, selections=None, disclosure=None):
    """Apply the phase's passthrough-only admission rule to one verified source."""
    source = lifecycle.source
    expected = SourceRef(SourceKind.MCP_SERVER, execution.server_id) if execution.server_id else None
    if (
        source is None or source != expected or server is None or server.get("enabled", True) is not True
        or lifecycle.tool_name != execution.remote_tool_name
    ):
        allowed = False
        reason = "unresolved_source"
    else:
        configured = server.get("data_policy", PASSTHROUGH)
        selected = selections.get(source, PASSTHROUGH) if selections is not None else configured
        allowed = (
            configured == selected == PASSTHROUGH
            and (disclosure is None or disclosure.allows_passthrough((source,), _PROVIDER) is True)
        )
        reason = _POLICY_BLOCK

    if allowed and processing.status is not ProcessingStatus.ACCEPTED:
        return processing
    events.tool_processing_started(
        call_id=lifecycle.call_id, implementation=lifecycle.implementation, server_id=lifecycle.server_id,
        tool_name=lifecycle.tool_name, stage="pre_disclosure", destination=_PROVIDER.value, sources=lifecycle.sources,
    )
    started = monotonic()
    admitted = processing if allowed else ProcessingResult(ProcessingStatus.BLOCKED, reason)
    data = processing.data
    complete_mcp_processing(
        events, lifecycle, "pre_disclosure", _PROVIDER.value, admitted, elapsed_ms(started),
        len(data.content) if data is not None else None, data.structured_content is not None if data is not None else None,
        data_policy=PASSTHROUGH if allowed else None,
    )
    return admitted


def mcp_execution_to_ai_response(execution: MCPExecutionResult, processing=None) -> str:
    """Serialize only controlled metadata and content that has passed admission."""
    reason = execution.reason if execution.reason in _EXECUTION_REASONS else None
    if reason is None and execution.reason is not None:
        reason = "execution_failed"
    code, message = _RESPONSE_STATUS[execution.status]
    code = _FAILURE_CODES.get(reason, code)
    if execution.status in {Status.SUCCESS, Status.REMOTE_ERROR}:
        effects = "reported"
    elif execution.permitted_requests:
        effects = "unknown"
        message += " The remote execution outcome is unknown."
    elif (
        reason in {"request_not_sent", "stale_registration", "authorization_consumed"} or execution.guard_rejected
        or execution.failure_stage in {"input", "authorization", "confirmation"}
    ):
        effects = "not_sent"
    else:
        effects = "unknown"
    value = {
        "execution_status": execution.status.value,
        "execution_reason": reason,
        "remote_effects": effects,
        "invocation_attempts": execution.invocation_attempts,
        "permitted_requests": execution.permitted_requests,
        "admission_status": "not_applicable",
    }
    if (
        execution.server_id is not None and execution.remote_tool_name is not None
        and (processing is None or processing.reason != "unresolved_source")
    ):
        value["source"] = {"type": "mcp", "server_id": execution.server_id, "tool_name": execution.remote_tool_name}
    if processing is not None:
        if processing.status is ProcessingStatus.ACCEPTED and processing.data is not None:
            value["admission_status"] = "admitted"
            data = processing.data
            value["result"] = {
                "content": [asdict(block) for block in data.content],
                "structured_content": data.structured_content,
            }
        else:
            value["admission_status"] = "withheld"
            message += " The result payload was withheld."
            if processing.reason in {_POLICY_BLOCK, "unresolved_source"}:
                value["admission_reason"] = processing.reason
            else:
                value["admission_reason"] = "source_processing_failed"
                value["processing_status"] = processing.status.value
                value["processing_reason"] = (
                    processing.reason if processing.reason in _PROCESSING_REASONS else "processing_failure"
                )
                if isinstance(processing, UnsupportedMCPContent):
                    value["unsupported_content"] = {
                        "type": processing.content_type, "index": processing.content_index,
                    }
    return result_to_ai_response(Result(code, message, value))
