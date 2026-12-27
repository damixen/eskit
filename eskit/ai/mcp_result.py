"""Normalize and validate decoded MCP results before any future exposure."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
import json
import math

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from mcp.types import AudioContent, CallToolResult, EmbeddedResource, ImageContent, ResourceLink, TextContent
from referencing import Registry
from referencing.exceptions import Unresolvable

from eskit.ai.context import CompiledContext
from eskit.ai.external_result import (
    ExternalProcessingResult,
    ExternalResourceLink,
    ExternalText,
    ExternalToolResult,
)
from eskit.ai.mcp_execution import MCPExecutionResult, MCPExecutionStatus
from eskit.processing import (
    PassAction,
    PassResult,
    ProcessingResult,
    ProcessingStatus,
    run_processing,
)
from eskit.config.types import DEFAULT_MAX_RESULT_BYTES, MCPServerConfig


_UNSUPPORTED_TYPES = {ImageContent: "image", AudioContent: "audio", EmbeddedResource: "resource"}


class _UnsupportedContent(ValueError):
    def __init__(self, label: str, index: int):
        super().__init__(f"MCP result contains unsupported content type '{label}' at content[{index}].")
        self.label = label
        self.index = index


@dataclass(frozen=True, kw_only=True)
class UnsupportedMCPContent(ProcessingResult[ExternalToolResult]):
    content_type: str
    content_index: int


class _InvalidContent(ValueError):
    pass


def _block(reason: str, message: str) -> PassResult[ExternalToolResult]:
    return PassResult(PassAction.BLOCK, reason=reason, message=message)


def _string(value: object) -> str:
    if type(value) is not str:
        raise _InvalidContent
    value.encode("utf-8", errors="strict")
    return value


def _copy_json(value):
    if type(value) is str:
        return _string(value)
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return [_copy_json(item) for item in value]
    if type(value) is dict:
        return {_string(key): _copy_json(item) for key, item in value.items()}
    raise _InvalidContent


def _serialized_size(value) -> int:
    envelope = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return len(envelope.encode("utf-8", errors="strict"))


def _normalize(raw: CallToolResult, server_id: str, tool_name: str) -> ExternalToolResult:
    if not isinstance(raw, CallToolResult) or type(raw.content) is not list:
        raise _InvalidContent
    if type(raw.is_error) is not bool:
        raise _InvalidContent
    content: list[ExternalText | ExternalResourceLink] = []
    for index, block in enumerate(raw.content):
        if isinstance(block, TextContent) and block.type == "text":
            content.append(ExternalText(_string(block.text)))
        elif isinstance(block, ResourceLink) and block.type == "resource_link":
            content.append(ExternalResourceLink(
                _string(block.uri), _string(block.name),
                _string(block.description) if block.description is not None else None,
                _string(block.mime_type) if block.mime_type is not None else None,
            ))
        else:
            label = _UNSUPPORTED_TYPES.get(type(block))
            if label is not None and block.type == label:
                raise _UnsupportedContent(label, index)
            raise _InvalidContent
    structured = raw.structured_content
    if structured is not None and type(structured) is not dict:
        raise _InvalidContent
    return ExternalToolResult(
        "mcp", _string(server_id), _string(tool_name), raw.is_error, tuple(content),
        _copy_json(structured),
    )


@dataclass(frozen=True)
class _SizeLimit:
    maximum: int

    def process(self, data: ExternalToolResult) -> PassResult[ExternalToolResult]:
        try:
            size = _serialized_size(asdict(data))
        except (UnicodeError, ValueError, RecursionError):
            return _block("invalid_encoding", "MCP result cannot be encoded as strict UTF-8 JSON.")
        if size > self.maximum:
            return _block("result_size_exceeded", f"Normalized MCP result is {size} bytes. Limit is {self.maximum} bytes.")
        return PassResult(PassAction.PASS)


@dataclass(frozen=True)
class _OutputSchema:
    schema: dict | None

    def process(self, data: ExternalToolResult) -> PassResult[ExternalToolResult]:
        if data.is_error or self.schema is None:
            return PassResult(PassAction.PASS)
        if data.structured_content is None:
            return _block("missing_structured_content", "MCP result has no structured content for its output schema.")
        try:
            Draft202012Validator.check_schema(self.schema)
            if (
                "$schema" in self.schema
                and validator_for(self.schema, default=None) is not Draft202012Validator
            ):
                return _block("unsupported_output_schema_dialect", "MCP output schema uses an unsupported dialect.")
            validator = Draft202012Validator(self.schema, registry=Registry())
            if next(validator.iter_errors(data.structured_content), None) is not None:
                return _block("output_schema_mismatch", "MCP structured content does not match its output schema.")
        except (SchemaError, Unresolvable, RecursionError):
            return _block("invalid_output_schema", "MCP output schema is invalid or unavailable locally.")
        return PassResult(PassAction.PASS)


@dataclass(frozen=True)
class _JSONNumber:
    token: str


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError


def _same_json(value, structured):
    if isinstance(value, _JSONNumber):
        return type(structured) in (int, float) and value.token == json.dumps(structured)
    if type(value) is not type(structured):
        return False
    if isinstance(value, dict):
        return value.keys() == structured.keys() and all(
            _same_json(item, structured[key]) for key, item in value.items()
        )
    if isinstance(value, list):
        return len(value) == len(structured) and all(
            _same_json(item, target) for item, target in zip(value, structured)
        )
    return value == structured


def _duplicates_structured(block, structured):
    if not isinstance(block, ExternalText):
        return False
    try:
        value = json.loads(
            block.text, object_pairs_hook=_unique_object,
            parse_int=_JSONNumber, parse_float=_JSONNumber, parse_constant=_reject_constant,
        )
        return type(value) is dict and _same_json(value, structured)
    except (ValueError, RecursionError):
        return False


class _DeduplicateText:
    def process(self, data: ExternalToolResult) -> PassResult[ExternalToolResult]:
        if data.structured_content is None:
            return PassResult(PassAction.PASS)
        content = tuple(
            block for block in data.content if not _duplicates_structured(block, data.structured_content)
        )
        if len(content) == len(data.content):
            return PassResult(PassAction.PASS)
        return PassResult(PassAction.MODIFY, replace(data, content=content))


def can_process_mcp_result(execution: MCPExecutionResult) -> bool:
    return execution.status in (MCPExecutionStatus.SUCCESS, MCPExecutionStatus.REMOTE_ERROR)


def process_mcp_execution_result(
    execution: MCPExecutionResult,
    context: CompiledContext,
    servers: Mapping[str, MCPServerConfig],
    registered_tool_name: str,
    *,
    deduplicate_text: bool = True,
) -> ExternalProcessingResult | None:
    """Process decoded results independently of the original execution outcome."""
    if not can_process_mcp_result(execution):
        return None
    try:
        binding = context.bindings.get(registered_tool_name)
        definition = context.mcp_definition(registered_tool_name)
        server = servers.get(binding.server_id) if binding else None
        if (
            binding is None or definition is None or definition.name != binding.remote_tool_name
            or server is None or binding.server_id != execution.server_id
            or binding.remote_tool_name != execution.remote_tool_name
        ):
            return ProcessingResult(
                ProcessingStatus.FAILED, "missing_result_registration", "MCP result registration is unavailable.",
            )
        maximum = server.get("max_result_bytes", DEFAULT_MAX_RESULT_BYTES)
        if type(maximum) is not int or maximum < 1:
            return ProcessingResult(
                ProcessingStatus.FAILED, "invalid_result_limit", "MCP result size limit is invalid.",
            )
        raw = execution.raw_result
        if raw is None:
            return ProcessingResult(
                ProcessingStatus.FAILED, "missing_sdk_result", "Decoded MCP result is unavailable.",
            )
        normalized = _normalize(raw, binding.server_id, binding.remote_tool_name)
        if normalized.is_error != (execution.status is MCPExecutionStatus.REMOTE_ERROR):
            return ProcessingResult(
                ProcessingStatus.FAILED, "inconsistent_sdk_result", "Decoded MCP result status is inconsistent.",
            )
        validation = (_SizeLimit(maximum), _OutputSchema(definition.output_schema))
        return run_processing(normalized, (*validation, _DeduplicateText()) if deduplicate_text else validation)
    except (UnicodeError, RecursionError):
        return ProcessingResult(
            ProcessingStatus.BLOCKED, "invalid_encoding", "MCP result contains invalid UTF-8 or excessively nested data.",
        )
    except _UnsupportedContent as error:
        return UnsupportedMCPContent(
            ProcessingStatus.BLOCKED, "unsupported_content_type", str(error),
            content_type=error.label, content_index=error.index,
        )
    except _InvalidContent:
        return ProcessingResult(
            ProcessingStatus.BLOCKED, "invalid_content", "MCP result contains invalid JSON or malformed content.",
        )
    except Exception:
        return ProcessingResult(
            ProcessingStatus.FAILED, "processing_failure", "External result processing failed.",
        )
