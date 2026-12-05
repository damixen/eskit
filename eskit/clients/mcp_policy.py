"""Pure MCP confirmation decisions for tools eligible for future execution."""

from dataclasses import dataclass
from typing import Literal

from mcp.types import ToolAnnotations

from eskit.config.types import MCPConfirmationConfig
from eskit.utils.config import is_tool_name_list


@dataclass(frozen=True)
class ConfirmationDecision:
    required: bool
    reason: Literal[
        "invalid_policy",
        "destructive_hint",
        "pre_confirmed",
        "strict_default",
        "explicit_confirmation",
        "unknown_operation",
        "trusted_non_destructive",
    ]


def evaluate_mcp_confirmation(
    settings: MCPConfirmationConfig,
    remote_tool_name: str,
    annotations: ToolAnnotations | None,
) -> ConfirmationDecision:
    """Decide whether to ask for confirmation. Eligibility is checked separately."""
    policy = settings.get("policy", "strict")
    pre_confirmed = settings.get("pre_confirmed", [])
    require_confirmation = settings.get("require_confirmation", [])
    if (
        policy not in ("strict", "trusted")
        or not is_tool_name_list(pre_confirmed)
        or not is_tool_name_list(require_confirmation)
        or (policy == "strict" and require_confirmation)
        or (policy == "trusted" and pre_confirmed)
    ):
        return ConfirmationDecision(True, "invalid_policy")

    # The SDK preserves omitted hints as None. Explicit destructive hints
    # take precedence even when a server also claims the tool is read-only.
    if annotations is not None and annotations.destructive_hint is True:
        return ConfirmationDecision(True, "destructive_hint")

    if policy == "strict":
        if remote_tool_name in pre_confirmed:
            return ConfirmationDecision(False, "pre_confirmed")
        return ConfirmationDecision(True, "strict_default")

    if remote_tool_name in require_confirmation:
        return ConfirmationDecision(True, "explicit_confirmation")
    if annotations is not None and (
        annotations.read_only_hint is True or annotations.destructive_hint is False
    ):
        return ConfirmationDecision(False, "trusted_non_destructive")
    return ConfirmationDecision(True, "unknown_operation")
