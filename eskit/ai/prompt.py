import json
from collections.abc import Iterable
from typing import Any


EXTERNAL_CAPABILITY_INSTRUCTIONS = (
    "MCP capabilities shown here are for reference, including internally active contexts. "
    "MCP tools cannot be executed in this version. Do not request activation of an "
    "overview-only capability or retry an unavailable context."
)


def build_system_prompt(
    instruction_blocks: Iterable[str],
    capability_sections: Iterable[tuple[str, dict[str, Any] | None]],
    *,
    json_indent: int | None = None,
) -> str:
    sections = [block.strip() for block in instruction_blocks if block.strip()]

    for heading, description in capability_sections:
        if description is not None:
            payload = json.dumps(description, indent=json_indent)
            sections.append(f"{heading}\n\n{payload}")

    return "\n\n".join(sections)
