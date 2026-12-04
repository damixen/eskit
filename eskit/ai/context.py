from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Protocol, TypeVar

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

MCP_ACTIVATION_UNAVAILABLE = "MCP context activation is unavailable in this ESKit version."


class ActivationStatus(Enum):
    LOADED = auto()
    ALREADY_ACTIVE = auto()
    UNAVAILABLE = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class ContextActivation:
    status: ActivationStatus
    message: str = ""


@dataclass
class ContextBuildResult:
    tools: list[ToolDefinition]


@dataclass
class NativeContextBuildResult(ContextBuildResult):
    command_ir: dict[str, Any]


@dataclass
class ExternalContextBuildResult(ContextBuildResult):
    overview: dict[str, Any]


BuildResultT = TypeVar("BuildResultT", bound=ContextBuildResult, covariant=True)


class ContextLoader(Protocol[BuildResultT]):
    """Own a fixed set of context IDs and their activation state."""

    @property
    def available_contexts(self) -> frozenset[str]: ...

    @property
    def active_contexts(self) -> frozenset[str]: ...

    def load_context(self, context: str) -> ContextActivation:
        """Activate a known, inactive ID. Failure leaves loader state intact."""
        ...

    def build(self) -> BuildResultT: ...


@dataclass(frozen=True)
class CompiledContext:
    _command_ir: dict[str, Any]
    _external_overview: dict[str, Any]
    _tools: tuple[ToolDefinition, ...]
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


class NativeContextLoader:
    def __init__(
        self, command_ir: dict[str, Any], contexts: Iterable[str] = ()
    ) -> None:
        self._command_ir = command_ir
        self._active_contexts = set(contexts)
        unknown = self._active_contexts - NATIVE_CONTEXTS
        if unknown:
            raise ValueError(f"Unknown native contexts: {', '.join(sorted(unknown))}")

    @property
    def available_contexts(self) -> frozenset[str]:
        return NATIVE_CONTEXTS

    @property
    def active_contexts(self) -> frozenset[str]:
        return frozenset(self._active_contexts)

    def load_context(self, context: str) -> ContextActivation:
        self._active_contexts.add(context)
        return ContextActivation(ActivationStatus.LOADED)

    def build(self) -> NativeContextBuildResult:
        passes = [
            SelectContexts(self._active_contexts),
            ContextOverviewPass(self._command_ir),
            RemoveUnnecessaryFields(),
            DeduplicateCommonArgs(),
        ]
        command_ir = run_passes(self._command_ir, passes)
        tools = build_native_tool_definitions(command_ir, self._active_contexts)
        return NativeContextBuildResult(tools=tools, command_ir=command_ir)


class ExternalContextLoader:
    """Advertise locally configured MCP capabilities at overview level."""

    def __init__(self, overview: dict[str, Any]) -> None:
        self._overview = deepcopy(overview)
        self._available_contexts = frozenset(
            server["metadata"]["context"] for server in self._overview.values()
        )
        if len(self._available_contexts) != len(self._overview):
            raise ValueError("Duplicate context ownership in external overview.")

    @property
    def available_contexts(self) -> frozenset[str]:
        return self._available_contexts

    @property
    def active_contexts(self) -> frozenset[str]:
        return frozenset()

    def load_context(self, context: str) -> ContextActivation:
        return ContextActivation(ActivationStatus.UNAVAILABLE, MCP_ACTIVATION_UNAVAILABLE)

    def build(self) -> ExternalContextBuildResult:
        return ExternalContextBuildResult(tools=[], overview=deepcopy(self._overview))


class ContextToolBuilder:
    def __init__(
        self,
        native_context_loader: ContextLoader[NativeContextBuildResult],
        external_context_loaders: Iterable[ContextLoader[ExternalContextBuildResult]] = (),
    ) -> None:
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
        native = self._native_loader.build()
        tools = list(native.tools)
        overview = {}
        for loader in self._external_loaders:
            external = loader.build()
            duplicate_entries = overview.keys() & external.overview.keys()
            if duplicate_entries:
                names = ", ".join(sorted(duplicate_entries))
                raise ValueError(f"Duplicate external overview entries: {names}.")
            overview.update(external.overview)
            tools.extend(external.tools)

        available = frozenset(self._owners)
        add_ask_user_tool(tools)
        add_wait_tool(tools)
        add_add_context_tool(tools, available)
        names = set()
        for tool in tools:
            if tool.name in names:
                raise ValueError(f"Duplicate tool name: {tool.name!r}.")
            names.add(tool.name)

        self._context = CompiledContext(
            deepcopy(native.command_ir),
            deepcopy(overview),
            deepcopy(tuple(tools)),
            frozenset().union(*(loader.active_contexts for loader in self._loaders)),
            available,
        )
        return self._context

    def get_context(self) -> CompiledContext:
        if self._context is None:
            return self.build()
        return self._context

    def add_context(self, context: str) -> ContextActivation:
        loader = self._owners.get(context)
        if loader is None:
            return ContextActivation(ActivationStatus.UNKNOWN)
        if context in loader.active_contexts:
            return ContextActivation(ActivationStatus.ALREADY_ACTIVE)

        outcome = loader.load_context(context)
        if outcome.status is ActivationStatus.LOADED:
            self._context = None
        return outcome
