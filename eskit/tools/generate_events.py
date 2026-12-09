import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "eskit" / "events" / "registry.json"
OUTPUT = ROOT / "eskit" / "events" / "generated.py"


TYPE_MAP = {
    "str": "str",
    "dict": "dict",
    "Any": "Any",
    'Literal["mcp"]': 'Literal["mcp"]',
    'Literal["sync"]': 'Literal["sync"]',
    "int": "int",
    "float": "float",
    "float | None": "float | None",
    "list[str] | None": "list[str] | None",
    "list[dict] | None": "list[dict] | None",
    "bool": "bool",
    "list": "list",
    "list[str]": "list[str]",
    "str | None": "str | None",
    "str | int | None": "str | int | None",
    "int | None": "int | None",
    "bool | None": "bool | None",
    "list[dict[str, str]]": "list[dict[str, str]]",
    'Literal["post_invocation", "pre_disclosure"]': 'Literal["post_invocation", "pre_disclosure"]',
    "dict | None": "dict | None",
    "list[str | int] | None": "list[str | int] | None",
}

EVENT_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")


def load_registry() -> dict:
    with REGISTRY.open("r", encoding="utf-8") as f:
        return json.load(f)


def validate_registry(registry: dict) -> None:
    if not isinstance(registry, dict):
        raise ValueError("Registry must be an object")

    if not isinstance(registry.get("version"), int):
        raise ValueError("Registry version must be an integer")

    events = registry.get("events")

    if not isinstance(events, dict):
        raise ValueError("Registry must contain an 'events' object")

    seen_types = set()
    seen_methods = set()
    seen_ids = set()

    for event_id, event in events.items():
        # Event ID
        try:
            numeric_id = int(event_id)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid event ID: {event_id!r}")

        if numeric_id <= 0:
            raise ValueError(f"Event ID must be positive: {event_id!r}")

        if numeric_id in seen_ids:
            raise ValueError(f"Duplicate event ID: {numeric_id}")

        seen_ids.add(numeric_id)

        # Event definition
        if not isinstance(event, dict):
            raise ValueError(f"Event {event_id} must be an object")

        event_type = event.get("type")

        if not isinstance(event_type, str):
            raise ValueError(f"Event {event_id} must have a string 'type'")

        # Event type format
        if not EVENT_TYPE_PATTERN.match(event_type):
            raise ValueError(f"Invalid event type: {event_type!r}")

        # Unique event type
        if event_type in seen_types:
            raise ValueError(f"Duplicate event type: {event_type!r}")

        seen_types.add(event_type)
        method = method_name(event_type)
        if method in seen_methods:
            raise ValueError(f"Duplicate emitter method: {method}")
        seen_methods.add(method)

        # Description
        if not isinstance(event.get("description"), str):
            raise ValueError(f"Event {event_type} must have a string 'description'")

        # Parameters
        parameters = event.get("parameters", {})
        keyword_only = event.get("keyword_only", False)
        if type(keyword_only) is not bool:
            raise ValueError(f"keyword_only for {event_type} must be a boolean")

        if not isinstance(parameters, dict):
            raise ValueError(f"Parameters for {event_type} must be an object")

        for parameter, type_name in parameters.items():
            if not isinstance(parameter, str):
                raise ValueError(f"Invalid parameter name in {event_type}")

            if not isinstance(type_name, str) or type_name not in TYPE_MAP:
                raise ValueError(
                    f"Unsupported parameter type "
                    f"{type_name!r} in "
                    f"{event_type}.{parameter}"
                )
            if type_name.endswith(" | None") and not keyword_only:
                raise ValueError(f"Nullable parameter {event_type}.{parameter} requires keyword-only fields")


def event_constant(event_type: str) -> str:
    return event_type.upper().replace(".", "_")


def method_name(event_type: str) -> str:
    namespace, name = event_type.split(".", 1)
    return (name if namespace == "ai" else event_type).replace(".", "_")


def python_type(type_name: str) -> str:
    try:
        return TYPE_MAP[type_name]
    except KeyError:
        raise ValueError(f"Unsupported event parameter type: {type_name}")


def generate_event_constants(registry: dict) -> list[str]:
    lines = []

    for event_id, event in registry["events"].items():
        constant = event_constant(event["type"])
        lines.append(f"{constant} = {event_id}")

    return lines


def generate_event_method(event: dict) -> list[str]:
    event_type = event["type"]
    constant = event_constant(event_type)
    name = method_name(event_type)
    parameters = event.get("parameters", {})
    keyword_only = event.get("keyword_only", False)

    lines = []

    lines.append(f"    def {name}(")
    lines.append("        self,")
    if keyword_only:
        lines.append("        *,")
    for parameter, type_name in parameters.items():
        default = " = None" if type_name.endswith(" | None") else ""
        lines.append(f"        {parameter}: {python_type(type_name)}{default},")
    if not keyword_only:
        lines.append("        *,")
    lines.extend(("        sources: tuple[SourceRef, ...] = (),", "    ) -> None:"))

    lines.append("        self._emit(")
    lines.append(f"            {constant},")

    if parameters:
        lines.append("            {")
        for parameter in parameters:
            lines.append(f'                "{parameter}": {parameter},')
        lines.append("            },")
    else:
        lines.append("            {},")

    lines.append("            sources=sources,")
    lines.append("        )")
    lines.append("")

    return lines


def generate_emitter(registry: dict) -> list[str]:
    lines = [
        "class EventEmitter:",
        "    def __init__(self, bus: EventBus | None = None, *, isolate_listener_errors: bool = False) -> None:",
        "        self._bus = bus",
        "        self._isolate_listener_errors = isolate_listener_errors",
        "",
        "    def _emit(",
        "        self,",
        "        type_id: int,",
        "        data: dict[str, Any],",
        "        sources: tuple[SourceRef, ...],",
        "    ) -> None:",
        "        if self._bus is None:",
        "            return",
        "        event = Event.create(type_id=type_id, data=data, sources=sources)",
        "        try:",
        "            self._bus.emit(event)",
        "        except Exception:",
        "            if not self._isolate_listener_errors:",
        "                raise",
        "",
    ]

    for event in registry["events"].values():
        if event["type"].startswith(("ai.", "mcp.", "tool.")):
            lines.extend(generate_event_method(event))

    return lines


def generate(registry: dict) -> str:
    lines = [
        "# AUTO-GENERATED FILE.",
        "# DO NOT EDIT.",
        "# Generated by eskit.tools.generate_events.",
        "",
        '"""Generated event definitions."""',
        "",
        "from typing import Any, Literal",
        "",
        "from eskit.data_policy import SourceRef",
        "from eskit.events.bus import EventBus",
        "from eskit.events.event import Event",
        "",
    ]

    lines.extend(generate_event_constants(registry))
    lines.append("")
    lines.extend(generate_emitter(registry))

    return "\n".join(lines)


def main() -> None:
    registry = load_registry()

    validate_registry(registry)

    output = generate(registry)

    OUTPUT.write_text(output, encoding="utf-8")

    print(f"Generated {OUTPUT}")


if __name__ == "__main__":
    main()
