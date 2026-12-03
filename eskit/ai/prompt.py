import json
from collections.abc import Iterable
from typing import Any


MCP_OVERVIEW_INSTRUCTIONS = (
    "MCP capabilities are listed for reference. Activation is unavailable in this "
    "ESKit version. Do not request activation or retry an unavailable MCP context."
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
