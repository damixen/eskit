"""Policy boundary for built-in event disclosure destinations."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import json

from eskit.data_policy import (
    DisclosureContext,
    DisclosureDestination,
    PASSTHROUGH,
    PolicyRegistry,
    PolicyResolutionError,
    SourceKind,
    SourceRef,
)
from eskit.events.event import Event
from eskit.events.payload import copy_normalized_payload, normalize_payload
from eskit.events.registry import EventRegistry
from eskit.processing import ProcessingStatus, TransformationRecord, run_processing
from eskit.sensitive_data import DisclosureSurface


UNKNOWN_SOURCES = (SourceRef(SourceKind.UNKNOWN),)
INDEPENDENT_SOURCES = (SourceRef(SourceKind.INDEPENDENT),)

# These names belong to the outer envelope. Existing payload fields with
# coincident names remain payload data and have no authority over the envelope.
_ENVELOPE_FIELDS = {"type_id", "timestamp", "flow_id", "sequence_id", "sources"}
_USAGE_FIELDS = {"input_tokens", "output_tokens", "input_cost", "output_cost"}

@dataclass(frozen=True)
class EventView:
    data: dict | None = None
    passthrough: bool = False
    status: ProcessingStatus = ProcessingStatus.ACCEPTED
    reason: str | None = None
    modified: bool = False
    records: tuple[TransformationRecord, ...] = ()


def valid_envelope(event: Event) -> bool:
    return (
        type(event.type_id) is int and event.type_id > 0
        and type(event.timestamp) is datetime
        and (event.flow_id is None or (
            type(event.flow_id) is str and event.flow_id.isascii()
            and all(char.isalnum() or char in "-_" for char in event.flow_id)
        ))
        and (event.sequence_id is None or (type(event.sequence_id) is int and event.sequence_id > 0))
    )


def _validate_destination(data: dict, event_type: str, destination: DisclosureDestination) -> None:
    # Check fields that renderers interpret. Policies may retain or add other
    # JSON fields, and can omit any interpreted field.
    if event_type in {"ai.tool_call", "ai.function_call_started"}:
        if type(data.get("arguments", {})) is not dict:
            raise ValueError("Invalid event arguments.")
    if event_type == "ai.llm_response":
        response = data.get("response")
        usage = data.get("usage", {})
        if response is not None and (type(response) is not dict or (
            response.get("text") is not None and type(response["text"]) is not str
        )):
            raise ValueError("Invalid event response.")
        if type(usage) is not dict or any(
            type(usage[key]) not in (int, float) for key in _USAGE_FIELDS & usage.keys()
        ):
            raise ValueError("Invalid event response usage.")
    if destination is DisclosureDestination.TRACE:
        if event_type == "ai.llm_prompt":
            contexts = data.get("active_contexts")
            messages = data.get("messages")
            if contexts is not None and (type(contexts) is not list or any(type(item) is not str for item in contexts)):
                raise ValueError("Invalid trace context list.")
            if messages is not None and (type(messages) is not list or any(type(item) is not dict for item in messages)):
                raise ValueError("Invalid trace message list.")
        if event_type == "ai.tool_call" and data.get("tool") == "add_context":
            contexts = data.get("arguments", {}).get("contexts")
            if contexts is not None and (type(contexts) is not list or any(type(item) is not str for item in contexts)):
                raise ValueError("Invalid trace context arguments.")
    json.dumps(data, allow_nan=False)


class EventDisclosure:
    def __init__(
        self,
        *,
        registry: PolicyRegistry[dict] | None = None,
        selections: Mapping[SourceRef, str] | None = None,
        sensitive_headers: Mapping[SourceRef, frozenset[str]] | None = None,
    ) -> None:
        self._registry = registry if registry is not None else PolicyRegistry()
        self._selections = dict(selections) if selections is not None else {}
        self._sensitive_headers = dict(sensitive_headers) if sensitive_headers is not None else {}

    def _resolve(self, sources, destination, surface="data"):
        headers = self._sensitive_headers.get(sources[0], frozenset()) if len(sources) == 1 else frozenset()
        return self._registry.resolve(DisclosureContext(destination, sources or UNKNOWN_SOURCES, headers, surface), self._selections)

    def allows_passthrough(
        self, sources: tuple[SourceRef, ...], destination: DisclosureDestination,
    ) -> bool:
        try:
            return self._resolve(sources, destination).name == PASSTHROUGH
        except Exception:
            return False

    def allows_legacy_transcript(self, sources: tuple[SourceRef, ...] = ()) -> bool:
        """Direct transcript paths may print original text only under passthrough."""
        return self.allows_passthrough(sources, DisclosureDestination.CLI_TRANSCRIPT)

    def event_type(self, event: Event, registry: EventRegistry, destination: DisclosureDestination) -> str | None:
        if type(event.type_id) is not int and not self.allows_passthrough(event.sources, destination):
            return None
        try:
            return registry.get_type(event.type_id)
        except KeyError:
            if self.allows_passthrough(event.sources, destination):
                raise
            return None

    def disclose(self, event: Event, event_type: str, destination: DisclosureDestination) -> EventView:
        surface = "http_headers" if event_type in {"mcp.network.request", "mcp.network.response"} else "data"
        return self._disclose(event.data, event.sources, event_type, destination, valid_envelope(event), surface)

    def disclose_payload(
        self, data: dict, sources: tuple[SourceRef, ...], destination: DisclosureDestination,
        *, surface: DisclosureSurface = "data",
    ) -> EventView:
        return self._disclose(data, sources, "", destination, True, surface)

    def _disclose(self, payload, sources, event_type, destination, envelope_valid, surface="data"):
        try:
            policy = self._resolve(sources, destination, surface)
        except PolicyResolutionError as error:
            return EventView(status=ProcessingStatus.BLOCKED, reason=error.reason.value)
        except Exception:
            return EventView(status=ProcessingStatus.FAILED, reason="policy_resolution_failed")
        if policy.name == PASSTHROUGH:
            return EventView(data=payload, passthrough=True)
        try:
            if not envelope_valid:
                raise ValueError("Invalid event envelope.")
            source = normalize_payload(payload)
            result = run_processing(source, policy.passes, copy_data=copy_normalized_payload)
            if result.status is ProcessingStatus.BLOCKED:
                return EventView(status=ProcessingStatus.BLOCKED, reason="policy_blocked")
            if result.status is ProcessingStatus.FAILED:
                return EventView(status=ProcessingStatus.FAILED, reason="processing_failed")
            data = result.data
            if (data.keys() - source.keys()) & _ENVELOPE_FIELDS:
                raise ValueError("Disclosed data cannot introduce event envelope fields.")
            _validate_destination(data, event_type, destination)
            return EventView(data=data, modified=result.modified, records=result.records)
        except Exception:
            return EventView(status=ProcessingStatus.FAILED, reason="invalid_event_disclosure")
