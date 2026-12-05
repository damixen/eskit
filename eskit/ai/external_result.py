"""Protocol-independent external tool result data."""

from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from eskit.ai.processing import ProcessingResult


JSONValue: TypeAlias = "str | int | float | bool | None | list[JSONValue] | dict[str, JSONValue]"


@dataclass(frozen=True)
class ExternalText:
    text: str = field(repr=False)
    type: Literal["text"] = field(default="text", init=False)


@dataclass(frozen=True)
class ExternalResourceLink:
    uri: str = field(repr=False)
    name: str = field(repr=False)
    description: str | None = field(default=None, repr=False)
    mime_type: str | None = None
    type: Literal["resource_link"] = field(default="resource_link", init=False)


@dataclass(frozen=True)
class ExternalToolResult:
    source_type: str
    source_id: str
    tool_name: str
    is_error: bool
    content: tuple[ExternalText | ExternalResourceLink, ...]
    structured_content: dict[str, JSONValue] | None = field(default=None, repr=False)


ExternalProcessingResult: TypeAlias = ProcessingResult[ExternalToolResult]
