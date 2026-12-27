from collections.abc import Callable, Iterable
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum, auto
import re
from typing import TYPE_CHECKING, Any, Generic, Protocol, TypeVar

from eskit.ai.tool import (
    ToolDefinition,
    add_add_context_tool,
    add_ask_user_tool,
    add_wait_tool,
    build_native_tool_definitions,
)
from eskit.command.passes import (
    ContextOverviewPass,
    DeduplicateCommonArgs,
    RemoveUnnecessaryFields,
    SelectContexts,
    run_passes,
)


if TYPE_CHECKING:
    from mcp.types import Tool

    from eskit.clients.mcp_invocation import CatalogToken


NATIVE_CONTEXTS = frozenset(
    {
        "init",
        "pull",
        "cat",
        "host",
        "index",
        "snapshot",
        "repository",
        "archive",
        "reindex",
        "ilm",
        "status",
        "task",
        "job",
    }
)

MCP_TOOL_PREFIX = "mcp__"
_MCP_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
MCP_ACTIVATION_UNAVAILABLE = "MCP context activation is unavailable to the model in this version."
_MAX_ACTIVATION_ATTEMPTS = 3


class ActivationStatus(Enum):
    LOADED = auto()
    ALREADY_ACTIVE = auto()
    UNAVAILABLE = auto()
    UNKNOWN = auto()
    FAILED = auto()
    BLOCKED = auto()


@dataclass(frozen=True)
class ContextActivation:
    status: ActivationStatus
    message: str = ""
    reason: str = ""
    attempts_remaining: int | None = None
    cleanup_failed: bool = False


class ContextPreparationError(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def registered_mcp_tool_name(server_id: str, remote_name: str) -> str:
    name = f"{MCP_TOOL_PREFIX}{server_id}__{remote_name}"
    if not remote_name or not _MCP_TOOL_NAME.fullmatch(name):
        raise ContextPreparationError(
            "invalid_tool_name", "A selected MCP tool has an unsupported generated name."
        )
    return name


@dataclass(frozen=True)
class MCPToolBinding:
    server_id: str
    remote_tool_name: str
    registration: "CatalogToken | None" = field(default=None, compare=False, repr=False)


@dataclass
class ContextBuildResult:
    tools: list[ToolDefinition]
    bindings: dict[str, MCPToolBinding] = field(default_factory=dict, kw_only=True)


@dataclass
class NativeContextBuildResult(ContextBuildResult):
    command_ir: dict[str, Any]


@dataclass
class ExternalContextBuildResult(ContextBuildResult):
    overview: dict[str, Any]
    original_tools: dict[str, tuple["Tool", ...]] = field(default_factory=dict)


BuildResultT = TypeVar("BuildResultT", bound=ContextBuildResult, covariant=True)


@dataclass(frozen=True)
class PreparedContext(Generic[BuildResultT]):
    context_id: str
    build_result: BuildResultT
    active_contexts: frozenset[str]


class ContextLoader(Protocol[BuildResultT]):
    """Own a fixed set of context IDs and their activation state."""

    @property
    def available_contexts(self) -> frozenset[str]: ...

    @property
    def active_contexts(self) -> frozenset[str]: ...

    def prepare_context(self, context: str) -> PreparedContext[BuildResultT]:
        """Prepare a known, inactive ID without publishing changes."""
        ...

    def commit_context(self, prepared: PreparedContext[ContextBuildResult]) -> None:
        """Publish a validated candidate by local assignment only."""
        ...

    def build(self) -> BuildResultT: ...


@dataclass(frozen=True)
class CompiledContext:
    _command_ir: dict[str, Any]
    _external_overview: dict[str, Any]
    _tools: tuple[ToolDefinition, ...]
    _bindings: dict[str, MCPToolBinding]
    _mcp_definitions: dict[str, "Tool"]
    active_contexts: frozenset[str]
    available_contexts: frozenset[str]

    @property
    def command_ir(self) -> dict[str, Any]:
        return deepcopy(self._command_ir)

    @property
    def external_overview(self) -> dict[str, Any]:
        return deepcopy(self._external_overview)

    @property
    def tools(self) -> tuple[ToolDefinition, ...]:
        return deepcopy(self._tools)


    @property
    def bindings(self) -> dict[str, MCPToolBinding]:
        return self._bindings.copy()

    def mcp_definition(self, tool_name: str) -> "Tool | None":
        return deepcopy(self._mcp_definitions.get(tool_name))

    @property
    def provider_tools(self) -> tuple[ToolDefinition, ...]:
        # Temporary through C.6e. Enable MCP exposure in C.6f only after provider schema fidelity
        # (MCP-005), reviewed result admission, and provider integration are ready.
        return deepcopy(tuple(tool for tool in self._tools if tool.name not in self._bindings))


class NativeContextLoader:
    def __init__(
        self, command_ir: dict[str, Any], contexts: Iterable[str] = ()
    ) -> None:
        self._command_ir = command_ir
        self._active_contexts = frozenset(contexts)
        unknown = self._active_contexts - NATIVE_CONTEXTS
        if unknown:
            raise ValueError(f"Unknown native contexts: {', '.join(sorted(unknown))}")

    @property
    def available_contexts(self) -> frozenset[str]:
        return NATIVE_CONTEXTS

    @property
    def active_contexts(self) -> frozenset[str]:
        return frozenset(self._active_contexts)

    def prepare_context(self, context: str) -> PreparedContext[NativeContextBuildResult]:
        active = self._active_contexts | {context}
        return PreparedContext(context, self._build(active), active)

    def commit_context(self, prepared: PreparedContext[ContextBuildResult]) -> None:
        self._active_contexts = prepared.active_contexts

    def build(self) -> NativeContextBuildResult:
        return self._build(self._active_contexts)

    def _build(self, active: frozenset[str]) -> NativeContextBuildResult:
        passes = [
            SelectContexts(active),
            ContextOverviewPass(self._command_ir),
            RemoveUnnecessaryFields(),
            DeduplicateCommonArgs(),
        ]
        command_ir = run_passes(self._command_ir, passes)
        tools = build_native_tool_definitions(command_ir, active)
        return NativeContextBuildResult(tools=tools, command_ir=command_ir)


class ContextToolBuilder:
    def __init__(
        self,
        native_context_loader: ContextLoader[NativeContextBuildResult],
        external_context_loaders: Iterable[ContextLoader[ExternalContextBuildResult]] = (),
        *,
        restricted_contexts: frozenset[str] = frozenset(),
        observe: Callable[[str, dict], None] | None = None,
    ) -> None:
        self._restricted_contexts = restricted_contexts
        self._observe = observe
        self._attempts: dict[str, int] = {}
        self._native_loader = native_context_loader
        self._external_loaders = tuple(external_context_loaders)
        self._loaders = (self._native_loader, *self._external_loaders)
        self._owners: dict[str, ContextLoader[ContextBuildResult]] = {}
        for loader in self._loaders:
            for context in sorted(loader.available_contexts):
                if context in self._owners:
                    raise ValueError(f"Duplicate context ownership: {context!r}.")
                self._owners[context] = loader
        self._context: CompiledContext | None = None

    def build(self) -> CompiledContext:
        self._context = self._compile()
        return self._context

    def _compile(
        self,
        owner: ContextLoader[ContextBuildResult] | None = None,
        prepared: PreparedContext[ContextBuildResult] | None = None,
    ) -> CompiledContext:
        native = (
            prepared.build_result
            if prepared is not None and owner is self._native_loader
            else self._native_loader.build()
        )
        if not isinstance(native, NativeContextBuildResult):
            raise RuntimeError("Native loader returned an invalid build result.")
        tools = list(native.tools)
        if native.bindings or any(tool.name.startswith(MCP_TOOL_PREFIX) for tool in tools):
            raise ContextPreparationError("reserved_namespace", "Native tools use the reserved MCP namespace.")
        overview = {}
        bindings: dict[str, MCPToolBinding] = {}
        definitions: dict[str, "Tool"] = {}
        for loader in self._external_loaders:
            external = prepared.build_result if prepared is not None and owner is loader else loader.build()
            if not isinstance(external, ExternalContextBuildResult):
                raise RuntimeError("External loader returned an invalid build result.")
            duplicate_entries = overview.keys() & external.overview.keys()
            if duplicate_entries:
                names = ", ".join(sorted(duplicate_entries))
                raise ContextPreparationError("overview_collision", f"Duplicate external overview entries: {names}.")
            overview.update(external.overview)
            tools.extend(external.tools)
            mcp_tools = {tool.name: tool for tool in external.tools if tool.name.startswith(MCP_TOOL_PREFIX)}
            expected_names = set()
            for server_id, originals in external.original_tools.items():
                registration = None
                for tool in originals:
                    name = registered_mcp_tool_name(server_id, tool.name)
                    if name in definitions:
                        raise ContextPreparationError("duplicate_tool", "Duplicate MCP tool name.")
                    binding = external.bindings.get(name)
                    canonical = mcp_tools.get(name)
                    if (
                        binding is None or binding.server_id != server_id or binding.remote_tool_name != tool.name
                        or binding.registration is None
                        or (registration is not None and binding.registration != registration)
                        or canonical is None or canonical.input_schema != tool.input_schema
                        or canonical.description != (tool.description or "")
                    ):
                        raise ContextPreparationError("invalid_bindings", "MCP definitions and bindings do not match.")
                    registration = binding.registration
                    expected_names.add(name)
                    definitions[name] = tool
            if mcp_tools.keys() != expected_names or external.bindings.keys() != expected_names:
                raise ContextPreparationError("invalid_bindings", "MCP definitions and bindings do not match.")
            if bindings.keys() & external.bindings.keys():
                raise ContextPreparationError("duplicate_tool", "Duplicate MCP tool name.")
            bindings.update(external.bindings)

        available = frozenset(self._owners)
        add_ask_user_tool(tools)
        add_wait_tool(tools)
        add_add_context_tool(tools, available)
        names = set()
        for tool in tools:
            if tool.name in names:
                raise ContextPreparationError("duplicate_tool", f"Duplicate tool name: {tool.name!r}.")
            names.add(tool.name)

        active = frozenset().union(*(
            prepared.active_contexts if prepared is not None and owner is loader else loader.active_contexts
            for loader in self._loaders
        ))
        return CompiledContext(
            deepcopy(native.command_ir),
            deepcopy(overview),
            deepcopy(tuple(tools)),
            bindings,
            deepcopy(definitions),
            active,
            available,
        )

    def get_context(self) -> CompiledContext:
        if self._context is None:
            return self.build()
        return self._context

    def add_context(self, context: str, *, model_requested: bool = False) -> ContextActivation:
        loader = self._owners.get(context)
        if loader is None:
            return ContextActivation(ActivationStatus.UNKNOWN, reason="unknown_context")
        if context in loader.active_contexts:
            return ContextActivation(ActivationStatus.ALREADY_ACTIVE)
        if model_requested and context in self._restricted_contexts:
            return ContextActivation(ActivationStatus.UNAVAILABLE, MCP_ACTIVATION_UNAVAILABLE, "activation_unavailable")

        attempts = self._attempts.get(context, 0)
        remaining = _MAX_ACTIVATION_ATTEMPTS - attempts
        if not remaining:
            result = ContextActivation(
                ActivationStatus.BLOCKED, "Context activation attempt limit reached.",
                "attempt_limit", 0,
            )
            self._emit_activation("context_activation_blocked", context, result)
            return result

        self._attempts[context] = attempts + 1
        if self._observe:
            self._observe("context_activation_started", {"context": context, "attempt": attempts + 1})
        try:
            activation_scope = getattr(loader, "activation_scope", nullcontext)
            with activation_scope(context):
                prepared = loader.prepare_context(context)
                if (
                    prepared.context_id != context
                    or prepared.active_contexts != loader.active_contexts | {context}
                ):
                    raise RuntimeError("Loader returned an invalid prepared context.")
                compiled = self._compile(loader, prepared)
                loader.commit_context(prepared)
                self._context = compiled
        except ContextPreparationError as failure:
            result = ContextActivation(
                ActivationStatus.FAILED, str(failure), failure.reason, remaining - 1,
                cleanup_failed=bool(getattr(failure, "__notes__", ())),
            )
        except BaseException as failure:
            if self._observe:
                reason = "unexpected_error" if isinstance(failure, Exception) else "interrupted"
                try:
                    self._observe("context_activation_completed", {
                        "context": context, "outcome": reason, "attempts_remaining": remaining - 1,
                    })
                except Exception:
                    failure.add_note("Context activation outcome could not be recorded.")
            raise
        else:
            result = ContextActivation(ActivationStatus.LOADED)

        self._emit_activation("context_activation_completed", context, result)
        return result

    def _emit_activation(self, event: str, context: str, result: ContextActivation) -> None:
        if self._observe:
            self._observe(event, {
                "context": context,
                "outcome": result.status.name.lower(),
                "reason": result.reason,
                "attempts_remaining": result.attempts_remaining,
            })
