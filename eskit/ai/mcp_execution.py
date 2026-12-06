"""Internal MCP execution boundary. Outcomes are not provider messages."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
import json
import math
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator
from mcp.types import CallToolResult
from referencing import Registry
from referencing.exceptions import Unresolvable

from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_error_diagnostics import ExternalError, ResponseDiagnostic
from eskit.clients.mcp_invocation import AuthorizationError
from eskit.clients.mcp_policy import evaluate_mcp_confirmation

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


def execute_mcp_tool(
    context: "CompiledContext",
    servers: "Mapping[str, MCPServerConfig]",
    manager: "MCPClientManager",
    tool_name: str,
    arguments: object,
    *,
    confirm: Callable[[MCPConfirmationRequest], bool],
) -> MCPExecutionResult:
    binding = context.bindings.get(tool_name)
    if binding is None:
        return MCPExecutionResult(MCPExecutionStatus.REJECTED, reason="unregistered_tool",
                                  message="MCP tool is not registered.")

    def outcome(status, *, reason=None, message=None, attempts=0, raw_result=None, permitted=0, cleanup=None,
                external_error=None, diagnostic=None):
        return MCPExecutionResult(
            status, binding.server_id, binding.remote_tool_name, attempts, reason, message,
            raw_result, permitted, cleanup, external_error, diagnostic,
        )

    definition = context.mcp_definition(tool_name)
    if definition is None or definition.name != binding.remote_tool_name:
        return outcome(MCPExecutionStatus.REJECTED, reason="invalid_binding",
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
        return outcome(MCPExecutionStatus.REJECTED, reason="ineligible_server",
                       message="MCP server is not eligible for this invocation.")

    if type(arguments) is not dict:
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="argument_object_required",
                       message="MCP arguments must be a JSON object.")
    try:
        submitted = _copy_json(arguments)
    except (ValueError, RecursionError):
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="invalid_json_arguments",
                       message="MCP arguments must contain finite, acyclic JSON values.")

    validator = Draft202012Validator(definition.input_schema, registry=Registry())
    try:
        error = next(validator.iter_errors(submitted), None)
    except Unresolvable:
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="unresolved_schema_reference",
                       message="MCP input schema contains a reference unavailable locally.")
    except RecursionError:
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="schema_validation_depth",
                       message="MCP input schema or arguments exceed validation nesting limits.")
    if error is not None:
        path = json.dumps(list(error.absolute_path), ensure_ascii=True)
        constraint = json.dumps(error.validator, ensure_ascii=True)
        return outcome(MCPExecutionStatus.INVALID_ARGUMENTS, reason="schema_validation_failed",
                       message=f"MCP arguments at path {path} failed the {constraint} constraint.")

    decision = evaluate_mcp_confirmation(server, definition.name, definition.annotations)
    if decision.reason == "invalid_policy":
        return outcome(MCPExecutionStatus.REJECTED, reason=decision.reason,
                       message="MCP confirmation policy is invalid.")

    try:
        client = manager.get(binding.server_id)
    except MCPClientError:
        return outcome(MCPExecutionStatus.INVOCATION_FAILED, reason="client_unavailable",
                       message="MCP client is unavailable for the registered server.")

    try:
        authorization = client.prepare_invocation(binding.registration, definition, submitted)
    except AuthorizationError as failure:
        return outcome(MCPExecutionStatus.REJECTED, reason=str(failure),
                       message="MCP registration or request contract is unavailable. Start a new session if stale.")

    if decision.required:
        destructive = decision.reason == "destructive_hint"
        try:
            display = "\n".join([
                "WARNING: Potentially destructive MCP operation." if destructive else "MCP operation",
                f"Server: {json.dumps(binding.server_id, ensure_ascii=True)}",
                f"Tool: {json.dumps(definition.name, ensure_ascii=True)}",
                f"Policy: {server.get('policy', 'strict')}",
                f"Reason: {decision.reason}",
                "Arguments:",
                json.dumps(submitted, ensure_ascii=True, allow_nan=False, indent=2),
            ])
        except (ValueError, RecursionError):
            return outcome(MCPExecutionStatus.REJECTED, reason="unsafe_confirmation_display",
                           message="MCP invocation could not be displayed safely.")

        request = MCPConfirmationRequest(display, definition.name if destructive else None)
        try:
            approved = confirm(request)
        except (EOFError, OSError):
            approved = False
        if approved is not True:
            return outcome(MCPExecutionStatus.CANCELED, reason="confirmation_not_granted",
                           message="MCP invocation was not confirmed.")

    invocation = client.invoke_authorized(authorization)
    permitted = invocation.permitted_requests
    if invocation.guard_rejected:
        cleanup = manager.invalidate(binding.server_id, client)
        status = MCPExecutionStatus.INVOCATION_FAILED if permitted else MCPExecutionStatus.REJECTED
        message = (
            "MCP request guard rejected a later request. The earlier remote outcome is unknown."
            if permitted else "MCP request failed the pre-send authorization guard."
        )
        return outcome(status, reason=invocation.reason, message=message,
                       attempts=1, permitted=permitted, cleanup=cleanup)
    if invocation.reason in {"stale_registration", "authorization_consumed", "request_not_sent"}:
        return outcome(MCPExecutionStatus.REJECTED, reason=invocation.reason, attempts=1,
                       message="MCP authorization could not be sent.")
    if invocation.reason in {"header_mismatch", "input_required", "invalid_response", "unsupported_result_type"}:
        return outcome(MCPExecutionStatus.RESPONSE_REJECTED, reason=invocation.reason,
                       message="MCP response was rejected. Remote effects are not established.",
                       attempts=1, permitted=permitted, external_error=invocation.external_error,
                       diagnostic=invocation.diagnostic)
    if invocation.reason:
        return outcome(MCPExecutionStatus.INVOCATION_FAILED, reason=invocation.reason,
                       message="MCP request failed. The remote execution outcome is unknown.",
                       attempts=1, permitted=permitted, external_error=invocation.external_error,
                       diagnostic=invocation.diagnostic)
    raw_result = invocation.raw_result
    status = MCPExecutionStatus.REMOTE_ERROR if raw_result.is_error else MCPExecutionStatus.SUCCESS
    return outcome(status, attempts=1, permitted=permitted, raw_result=raw_result)
