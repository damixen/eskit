"""Internal MCP execution boundary. Outcomes are not provider messages."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
import json
import math
from time import monotonic
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator
from mcp.types import CallToolResult
from referencing import Registry
from referencing.exceptions import Unresolvable

from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_error_diagnostics import ExternalError, ResponseDiagnostic
from eskit.clients.mcp_invocation import AuthorizationError
from eskit.clients.mcp_policy import ConfirmationDecision, evaluate_mcp_confirmation
from eskit.clients.mcp_progress import ProgressCollector
from eskit.data_policy import DisclosureDestination, PASSTHROUGH, SourceKind, SourceRef, mcp_header_names
from eskit.events.generated import EventEmitter
from eskit.tool_lifecycle import ToolLifecycle, elapsed_ms
from eskit.events.disclosure import EventDisclosure

if TYPE_CHECKING:
    from eskit.ai.context import CompiledContext
    from eskit.clients.mcp_client_manager import MCPClientManager
    from eskit.config.types import MCPServerConfig


class MCPExecutionStatus(StrEnum):
    REJECTED = "rejected"
    INVALID_ARGUMENTS = "invalid_arguments"
    CANCELED = "canceled"
    SUCCESS = "success"
    REMOTE_ERROR = "remote_error"
    INVOCATION_FAILED = "invocation_failed"
    RESPONSE_REJECTED = "response_rejected"


@dataclass(frozen=True)
class MCPConfirmationRequest:
    display: str = field(repr=False)
    exact_response: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class MCPExecutionResult:
    status: MCPExecutionStatus
    server_id: str | None = None
    remote_tool_name: str | None = None
    invocation_attempts: int = 0
    reason: str | None = None
    message: str | None = None
    raw_result: CallToolResult | None = field(default=None, repr=False)
    permitted_requests: int = 0
    cleanup_reason: str | None = None
    external_error: ExternalError | None = field(default=None, repr=False)
    diagnostic: ResponseDiagnostic | None = field(default=None, repr=False)
    failure_stage: str | None = None
    constraint: str | None = None
    field_path: list[str | int] | None = None
    guard_rejected: bool = False
    client_duration_ms: int | None = None
    effective_arguments: dict | None = field(default=None, repr=False)
    policy: str | None = None
    data_policy: str | None = None
    confirmation: ConfirmationDecision | None = None


def _copy_json(value):
    """Capture plain JSON values without coercion or references to caller state."""
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise ValueError("JSON object keys must be strings.")
        return {key: _copy_json(item) for key, item in value.items()}
    if type(value) is list:
        return [_copy_json(item) for item in value]
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError("Expected a plain JSON value.")


def _snapshot_arguments(arguments: object) -> dict | None:
    if type(arguments) is not dict:
        return None
    try:
        snapshot = _copy_json(arguments)
        json.dumps(snapshot, ensure_ascii=True, allow_nan=False)
    except (ValueError, RuntimeError):
        return None
    return snapshot


def _policy_names(server, source, selections) -> tuple[str | None, str | None]:
    if server is None:
        return None, None
    policy = server.get("policy", "strict")
    data_policy = selections.get(source, PASSTHROUGH) if source is not None and selections is not None else None
    return policy if policy in ("strict", "trusted") else None, data_policy


def execute_mcp_tool(
    context: "CompiledContext",
    servers: "Mapping[str, MCPServerConfig]",
    manager: "MCPClientManager",
    tool_name: str,
    arguments: object,
    *,
    confirm: Callable[[MCPConfirmationRequest], bool],
    lifecycle: ToolLifecycle | None = None,
    events: EventEmitter | None = None,
    disclosure_selections: Mapping[SourceRef, str] | None = None,
    disclosure_registry=None,
    preview_disclosure: EventDisclosure | None = None,
    progress: bool = False,
) -> MCPExecutionResult:
    if lifecycle is None:
        lifecycle = ToolLifecycle(implementation="mcp")
    events = events if events is not None else EventEmitter()
    execution_mode = "sync"
    server = servers.get(lifecycle.server_id) if lifecycle.server_id is not None else None
    policy, data_policy = _policy_names(server, lifecycle.source, disclosure_selections)
    events.tool_invocation_started(
        call_id=lifecycle.call_id, server_id=lifecycle.server_id, tool_name=lifecycle.tool_name,
        implementation=lifecycle.implementation,
        arguments=_snapshot_arguments(arguments), execution_mode=execution_mode,
        policy=policy, data_policy=data_policy,
        sources=lifecycle.sources,
    )
    started = monotonic()
    result = _execute_mcp_tool(context, servers, manager, tool_name, arguments,
                               confirm=confirm, lifecycle=lifecycle, events=events,
                               disclosure_selections=disclosure_selections, disclosure_registry=disclosure_registry,
                               preview_disclosure=preview_disclosure,
                               progress=ProgressCollector(started) if progress else None)
    events.tool_invocation_completed(
        call_id=lifecycle.call_id, server_id=lifecycle.server_id, tool_name=lifecycle.tool_name,
        implementation=lifecycle.implementation,
        status=result.status.value, reason=result.reason, failure_stage=result.failure_stage,
        constraint=result.constraint, field_path=result.field_path,
        invocation_attempts=result.invocation_attempts, permitted_requests=result.permitted_requests,
        guard_rejected=result.guard_rejected, cleanup_reason=result.cleanup_reason,
        duration_ms=elapsed_ms(started), client_duration_ms=result.client_duration_ms,
        protocol_error_code=result.external_error.code if result.external_error is not None else None,
        arguments=_copy_json(result.effective_arguments), execution_mode=execution_mode,
        policy=result.policy, data_policy=result.data_policy,
        confirmation_required=result.confirmation.required if result.confirmation is not None else None,
        confirmation_reason=result.confirmation.reason if result.confirmation is not None else None,
        sources=lifecycle.sources,
    )
    return result


def _execute_mcp_tool(
    context: "CompiledContext",
    servers: "Mapping[str, MCPServerConfig]",
    manager: "MCPClientManager",
    tool_name: str,
    arguments: object,
    *,
    confirm: Callable[[MCPConfirmationRequest], bool],
    lifecycle: ToolLifecycle,
    events: EventEmitter,
    disclosure_selections: Mapping[SourceRef, str] | None,
    disclosure_registry,
    preview_disclosure: EventDisclosure | None,
    progress: ProgressCollector | None,
) -> MCPExecutionResult:
    binding = context.bindings.get(tool_name)
    policy, data_policy = None, None
    decision = None

    def outcome(status, **fields):
        return MCPExecutionResult(
            status=status,
            server_id=binding.server_id if binding else None,
            remote_tool_name=binding.remote_tool_name if binding else None,
            policy=policy, data_policy=data_policy, confirmation=decision,
            **fields,
        )

    if binding is None:
        return outcome(MCPExecutionStatus.REJECTED, reason="unregistered_tool", failure_stage="input", message="MCP tool is not registered.")

    definition = context.mcp_definition(tool_name)
    if definition is None or definition.name != binding.remote_tool_name:
        return outcome(MCPExecutionStatus.REJECTED, reason="invalid_binding", failure_stage="input",
                       message="MCP tool registration is incomplete or inconsistent.")

    server = servers.get(binding.server_id)
    overview = context.external_overview.get(binding.server_id)
    if (
        server is None
        or server.get("enabled", True) is not True
        or overview is None
        or overview.get("metadata", {}).get("context") != server.get("context")
        or server.get("context") not in context.active_contexts
    ):
        return outcome(MCPExecutionStatus.REJECTED, reason="ineligible_server", failure_stage="input",
                       message="MCP server is not eligible for this invocation.")

    lifecycle.source = SourceRef(SourceKind.MCP_SERVER, binding.server_id)
    lifecycle.tool_name = binding.remote_tool_name
    policy, data_policy = _policy_names(server, lifecycle.source, disclosure_selections)

    if type(arguments) is not dict:
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="argument_object_required", failure_stage="input",
                       message="MCP arguments must be a JSON object.")
    try:
        submitted = _copy_json(arguments)
    except (ValueError, RecursionError):
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="invalid_json_arguments", failure_stage="input",
                       message="MCP arguments must contain finite, acyclic JSON values.")

    validator = Draft202012Validator(definition.input_schema, registry=Registry())
    try:
        error = next(validator.iter_errors(submitted), None)
    except Unresolvable:
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="unresolved_schema_reference", failure_stage="input",
                       message="MCP input schema contains a reference unavailable locally.")
    except RecursionError:
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="schema_validation_depth", failure_stage="input",
                       message="MCP input schema or arguments exceed validation nesting limits.")
    if error is not None:
        path = json.dumps(list(error.absolute_path), ensure_ascii=True)
        constraint = json.dumps(error.validator, ensure_ascii=True)
        schema_path = tuple(error.absolute_schema_path)
        properties = {
            name for parent, name in zip(schema_path, schema_path[1:])
            if parent == "properties" and type(name) is str
        }
        field_path = [part if type(part) is int or part in properties else "*" for part in error.absolute_path]
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="schema_validation_failed", failure_stage="input",
                       constraint=error.validator, field_path=field_path,
                       message=f"MCP arguments at path {path} failed the {constraint} constraint.")

    decision = evaluate_mcp_confirmation(server, definition.name, definition.annotations)
    if decision.reason == "invalid_policy":
        return outcome(MCPExecutionStatus.REJECTED, reason=decision.reason, failure_stage="authorization",
                       message="MCP confirmation policy is invalid.")

    try:
        client = manager.get(binding.server_id)
    except MCPClientError:
        return outcome(MCPExecutionStatus.INVOCATION_FAILED, reason="client_unavailable", failure_stage="authorization",
                       message="MCP client is unavailable for the registered server.")

    try:
        authorization = client.prepare_invocation(binding.registration, definition, submitted)
    except AuthorizationError as failure:
        reason = str(failure)
        if reason not in {
            "stale_registration", "unsupported_protocol", "unsupported_header_mapping", "unsupported_request_encoding",
        }:
            reason = "authorization_rejected"
        return outcome(MCPExecutionStatus.REJECTED, reason=reason, failure_stage="authorization",
                       message="MCP registration or request contract is unavailable. Start a new session if stale.")

    if decision.required:
        destructive = decision.reason == "destructive_hint"
        try:
            disclosure = preview_disclosure if preview_disclosure is not None else EventDisclosure(
                registry=disclosure_registry, selections=disclosure_selections,
                sensitive_headers={lifecycle.source: mcp_header_names(server)},
            )
            view = disclosure.disclose_payload(
                {"arguments": submitted}, lifecycle.sources, DisclosureDestination.CLI_TRANSCRIPT,
            )
            preview = view.data.get("arguments") if view.data is not None else None
            if type(preview) is not dict:
                raise ValueError("Confirmation preview could not be disclosed.")
            transformed = view.modified or preview != submitted
            display = "\n".join([
                "WARNING: Potentially destructive MCP operation." if destructive else "MCP operation",
                f"Server: {json.dumps(binding.server_id, ensure_ascii=True)}",
                f"Tool: {json.dumps(definition.name, ensure_ascii=True)}",
                f"Policy: {server.get('policy', 'strict')}",
                f"Reason: {decision.reason}",
                "Arguments (sensitive fields redacted):" if transformed else "Arguments:",
                json.dumps(preview, ensure_ascii=True, allow_nan=False, indent=2),
            ])
            if transformed:
                display += "\n\nApproval authorizes execution with the original arguments."
        except (ValueError, RecursionError):
            return outcome(MCPExecutionStatus.REJECTED, reason="unsafe_confirmation_display", failure_stage="confirmation",
                           message="MCP invocation could not be displayed safely.")

        request = MCPConfirmationRequest(display, definition.name if destructive else None)
        events.tool_confirmation_started(
            call_id=lifecycle.call_id, server_id=lifecycle.server_id, tool_name=lifecycle.tool_name,
            implementation=lifecycle.implementation,
            reason=decision.reason, sources=lifecycle.sources,
        )
        confirmation_started = monotonic()
        try:
            approved = confirm(request) is True
        except (EOFError, OSError):
            approved = False

        events.tool_confirmation_completed(
            call_id=lifecycle.call_id, server_id=lifecycle.server_id, tool_name=lifecycle.tool_name,
            implementation=lifecycle.implementation,
            outcome="approved" if approved else "denied",
            reason=decision.reason, duration_ms=elapsed_ms(confirmation_started), sources=lifecycle.sources,
        )
        if not approved:
            return outcome(MCPExecutionStatus.CANCELED, reason="confirmation_not_granted",
                           failure_stage="confirmation", message="MCP invocation was not confirmed.")

    effective_arguments = _snapshot_arguments(submitted)
    client_started = monotonic()
    if progress is None:
        invocation = client.invoke_authorized(authorization)
    else:
        def publish(final: bool) -> None:
            batch = progress.drain()
            while batch:
                for record in batch:
                    events.mcp_progress_received(
                        call_id=lifecycle.call_id, server_id=binding.server_id, tool_name=binding.remote_tool_name,
                        progress=record.progress, total=record.total, message=record.message,
                        receipt_offset_ms=record.receipt_offset_ms, received_at=record.received_at, sources=lifecycle.sources,
                    )
                if not final:
                    return
                batch = progress.drain()
            if final:
                dropped_count = progress.queue_full + progress.oversized + progress.invalid
                if dropped_count:
                    events.mcp_progress_dropped(
                        call_id=lifecycle.call_id, server_id=binding.server_id, tool_name=binding.remote_tool_name,
                        dropped_count=dropped_count, queue_full=progress.queue_full,
                        oversized=progress.oversized, invalid=progress.invalid, sources=lifecycle.sources,
                    )

        invocation = client.invoke_authorized(
            authorization, progress=progress, publish=publish,
            invalidate=lambda: manager.invalidate(binding.server_id, client),
        )
    client_fields = {
        "invocation_attempts": 1,
        "client_duration_ms": elapsed_ms(client_started),
        "effective_arguments": effective_arguments,
    }
    permitted = invocation.permitted_requests
    if invocation.guard_rejected:
        cleanup = manager.invalidate(binding.server_id, client)
        status = MCPExecutionStatus.INVOCATION_FAILED if permitted else MCPExecutionStatus.REJECTED
        message = (
            "MCP request guard rejected a later request. The earlier remote outcome is unknown."
            if permitted else "MCP request failed the pre-send authorization guard."
        )
        return outcome(status, reason=invocation.reason, message=message, failure_stage="client",
                       permitted_requests=permitted, cleanup_reason=cleanup, guard_rejected=True, **client_fields)
    if invocation.reason in {"stale_registration", "authorization_consumed", "request_not_sent"}:
        return outcome(MCPExecutionStatus.REJECTED, reason=invocation.reason, failure_stage="client",
                       message="MCP authorization could not be sent.", **client_fields)
    if invocation.reason in {"header_mismatch", "input_required", "invalid_response", "unsupported_result_type"}:
        return outcome(MCPExecutionStatus.RESPONSE_REJECTED, reason=invocation.reason, failure_stage="client",
                       message="MCP response was rejected. Remote effects are not established.",
                       permitted_requests=permitted, external_error=invocation.external_error,
                       diagnostic=invocation.diagnostic, **client_fields)
    if invocation.reason:
        return outcome(MCPExecutionStatus.INVOCATION_FAILED, reason=invocation.reason, failure_stage="client",
                       message="MCP request failed. The remote execution outcome is unknown.",
                       permitted_requests=permitted, external_error=invocation.external_error,
                       diagnostic=invocation.diagnostic, **client_fields)
    raw_result = invocation.raw_result
    status = MCPExecutionStatus.REMOTE_ERROR if raw_result.is_error else MCPExecutionStatus.SUCCESS
    return outcome(status, failure_stage="client" if raw_result.is_error else None,
                   permitted_requests=permitted, raw_result=raw_result, **client_fields)
