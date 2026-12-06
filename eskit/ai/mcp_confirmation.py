"""Synchronous terminal confirmation for a single prepared MCP invocation."""

import json
import sys
from typing import TextIO

from eskit.ai.mcp_execution import MCPConfirmationRequest


def confirm_mcp_invocation(request: MCPConfirmationRequest, *, output: TextIO | None = None) -> bool:
    """Require an interactive terminal and explicit operator approval."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        print(request.display, file=output)
        if request.exact_response is not None:
            name = json.dumps(request.exact_response, ensure_ascii=True)
            prompt = f"Type {name} to confirm execution: "
        else:
            prompt = "Proceed with execution? [y/N] "
        if output is None:
            answer = input(prompt)
        else:
            print(prompt, end="", file=output, flush=True)
            answer = input()
        if request.exact_response is not None:
            return answer == request.exact_response
        return answer.strip().lower() in ("y", "yes")
    except (EOFError, OSError):
        return False
