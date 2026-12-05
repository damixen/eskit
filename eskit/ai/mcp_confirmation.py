"""Synchronous terminal confirmation for a single prepared MCP invocation."""

import json
import sys

from eskit.ai.mcp_execution import MCPConfirmationRequest


def confirm_mcp_invocation(request: MCPConfirmationRequest) -> bool:
    """Require an interactive terminal and explicit operator approval."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        print(request.display)
        if request.exact_response is not None:
            name = json.dumps(request.exact_response, ensure_ascii=True)
            return input(f"Type {name} to confirm execution: ") == request.exact_response
        return input("Proceed with execution? [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, OSError):
        return False
