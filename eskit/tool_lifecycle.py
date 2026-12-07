"""Correlation and authoritative source state for a single tool call."""

from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from eskit.data_policy import SourceKind, SourceRef


def elapsed_ms(start: float) -> int:
    return int((monotonic() - start) * 1000)


@dataclass
class ToolLifecycle:
    call_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    started: float = field(default_factory=monotonic, init=False)
    source: SourceRef | None = None
    tool_name: str | None = None

    @property
    def sources(self) -> tuple[SourceRef, ...]:
        return (self.source,) if self.source is not None else ()

    @property
    def server_id(self) -> str | None:
        if self.source is not None and self.source.kind is SourceKind.MCP_SERVER:
            return self.source.source_id
        return None
