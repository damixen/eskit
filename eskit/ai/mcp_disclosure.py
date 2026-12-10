"""Apply disclosure policy to validated MCP results for the operator CLI."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass

from eskit.ai.context import CompiledContext
from eskit.ai.external_result import ExternalProcessingResult, ExternalResourceLink, ExternalText, ExternalToolResult
from eskit.ai.mcp_result import _copy_json, _InvalidContent, _OutputSchema, _serialized_size, _string
from eskit.config.types import DEFAULT_MAX_RESULT_BYTES, MCPServerConfig
from eskit.data_policy import (
    DisclosureContext,
    DisclosureDestination,
    PolicyRegistry,
    PolicyResolutionError,
    SourceKind,
    SourceRef,
    mcp_header_names,
)
from eskit.processing import PassAction, ProcessingResult, ProcessingStatus, TransformationRecord, run_processing


@dataclass(frozen=True)
class TransformationMetadata:
    modified: bool
    schema_preserved: bool | None
    records: tuple[TransformationRecord, ...]


def _validate_disclosed_result(result, server_id: str, tool_name: str, is_error: bool) -> None:
    if (
        type(result) is not ExternalToolResult
        or _string(result.source_type) != "mcp"
        or _string(result.source_id) != server_id
        or _string(result.tool_name) != tool_name
        or result.is_error is not is_error
        or type(result.content) is not tuple
    ):
        raise _InvalidContent
    for block in result.content:
        if type(block) is ExternalText and _string(block.type) == "text":
            _string(block.text)
        elif type(block) is ExternalResourceLink and _string(block.type) == "resource_link":
            _string(block.uri)
            _string(block.name)
            if block.description is not None:
                _string(block.description)
            if block.mime_type is not None:
                _string(block.mime_type)
        else:
            raise _InvalidContent
    if result.structured_content is not None:
        if type(result.structured_content) is not dict:
            raise _InvalidContent
        _copy_json(result.structured_content)


def _schema_preserved(result: ExternalToolResult, schema: dict | None) -> bool | None:
    if result.is_error or schema is None:
        return None
    conformance = _OutputSchema(schema).process(result)
    if conformance.action is PassAction.PASS:
        return True
    if conformance.reason in {"missing_structured_content", "output_schema_mismatch"}:
        return False
    return None


def disclose_mcp_result(
    source: ExternalToolResult,
    context: CompiledContext,
    servers: Mapping[str, MCPServerConfig],
    registered_tool_name: str,
    *,
    registry: PolicyRegistry[ExternalToolResult] | None = None,
    selections: Mapping[SourceRef, str] | None = None,
) -> tuple[ExternalProcessingResult, TransformationMetadata | None, str | None]:
    """Return the renderable result, transformation metadata, and resolved policy name."""
    policy_name = None
    try:
        binding = context.bindings[registered_tool_name]
        definition = context.mcp_definition(registered_tool_name)
        server = servers[binding.server_id]
        source_ref = SourceRef(SourceKind.MCP_SERVER, binding.server_id)
        disclosure_context = DisclosureContext(DisclosureDestination.CLI_RESULT, (source_ref,), mcp_header_names(server))
        policy = (registry if registry is not None else PolicyRegistry()).resolve(
            disclosure_context, selections if selections is not None else {},
        )
        policy_name = policy.name
        # Source processing already validated the normalized DTO. Take the
        # authoritative error flag before any pass receives a copy of it.
        is_error = source.is_error
        disclosed = run_processing(source, policy.passes)
        if disclosed.status is ProcessingStatus.BLOCKED:
            return ProcessingResult(
                ProcessingStatus.BLOCKED, "disclosure_blocked", "Data policy blocked disclosure of the MCP result.",
            ), None, policy_name
        if disclosed.status is ProcessingStatus.FAILED:
            return ProcessingResult(
                ProcessingStatus.FAILED, "disclosure_failed", "MCP result disclosure processing failed.",
            ), None, policy_name

        result = disclosed.data
        _validate_disclosed_result(result, binding.server_id, definition.name, is_error)
        metadata = None
        envelope = asdict(result)
        if disclosed.modified:
            metadata = TransformationMetadata(True, _schema_preserved(result, definition.output_schema), disclosed.records)
            envelope = {"result": envelope, "transformation": asdict(metadata)}
        if _serialized_size(envelope) > server.get("max_result_bytes", DEFAULT_MAX_RESULT_BYTES):
            return ProcessingResult(
                ProcessingStatus.BLOCKED, "disclosure_size_exceeded", "MCP disclosure exceeds the result size limit.",
            ), None, policy_name
        return disclosed, metadata, policy_name
    except PolicyResolutionError as error:
        return ProcessingResult(
            ProcessingStatus.FAILED, f"disclosure_{error.reason.value}", "MCP result data policy could not be resolved.",
        ), None, policy_name
    except (_InvalidContent, UnicodeError, RecursionError):
        return ProcessingResult(
            ProcessingStatus.BLOCKED, "invalid_disclosed_result", "MCP disclosure result is invalid.",
        ), None, policy_name
    except Exception:
        return ProcessingResult(
            ProcessingStatus.FAILED, "disclosure_failed", "MCP result disclosure processing failed.",
        ), None, policy_name
