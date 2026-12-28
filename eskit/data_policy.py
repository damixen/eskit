"""Source and destination policy resolution for disclosure adapters."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Generic, TypeVar

from eskit.processing import ProcessingPass
from eskit.sensitive_data import DisclosureSurface, SensitivePass


T = TypeVar("T")
PASSTHROUGH = "passthrough"
SENSITIVE = "sensitive"


class SourceKind(StrEnum):
    HOST = "host"
    MCP_SERVER = "mcp_server"
    LLM = "llm"
    INDEPENDENT = "independent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SourceRef:
    kind: SourceKind
    source_id: str | None = None

    def __post_init__(self):
        if not isinstance(self.kind, SourceKind):
            raise ValueError("Invalid disclosure source kind.")
        if self.kind in (SourceKind.HOST, SourceKind.MCP_SERVER, SourceKind.LLM):
            if type(self.source_id) is not str or not self.source_id.strip():
                raise ValueError("A host, MCP, or LLM disclosure source requires an ID.")
        elif self.source_id is not None:
            raise ValueError("This disclosure source kind cannot have an ID.")


def mcp_header_names(server: Mapping) -> frozenset[str]:
    """Only propagate configured names, including literal and templated headers."""
    return frozenset(name.casefold() for name in server.get("headers", {}))


class DisclosureDestination(StrEnum):
    CLI_RESULT = "cli_result"
    CLI_TRANSCRIPT = "cli_transcript"
    TRACE = "trace"
    EXTERNAL_LISTENER = "external_listener"
    PROVIDER = "provider"


@dataclass(frozen=True)
class DisclosureContext:
    destination: DisclosureDestination
    sources: tuple[SourceRef, ...]
    sensitive_headers: frozenset[str] = frozenset()
    surface: DisclosureSurface = "data"

    def __post_init__(self):
        if not isinstance(self.destination, DisclosureDestination):
            raise ValueError("Invalid disclosure destination.")
        if (
            type(self.sources) is not tuple or not self.sources
            or any(type(source) is not SourceRef for source in self.sources)
        ):
            raise ValueError("Disclosure requires at least one explicit source reference.")


@dataclass(frozen=True)
class PolicyProfile(Generic[T]):
    name: str
    passes: tuple[ProcessingPass[T], ...]
    destinations: frozenset[DisclosureDestination]


class PolicyResolutionReason(StrEnum):
    INVALID_POLICY = "invalid_policy"
    UNKNOWN_POLICY = "unknown_policy"
    UNSUPPORTED_DESTINATION = "unsupported_destination"
    UNRESOLVED_SOURCE = "unresolved_source"
    UNSUPPORTED_MIXED_SOURCES = "unsupported_mixed_sources"


class PolicyResolutionError(ValueError):
    def __init__(self, reason: PolicyResolutionReason):
        self.reason = reason
        super().__init__(reason.value)


class PolicyRegistry(Generic[T]):
    def __init__(self, profiles: Iterable[PolicyProfile[T]] = ()):
        self._passthrough: PolicyProfile[T] = PolicyProfile(
            PASSTHROUGH, (), frozenset(DisclosureDestination),
        )
        self._profiles = {
            PASSTHROUGH: self._passthrough,
            SENSITIVE: PolicyProfile(SENSITIVE, (SensitivePass(),), frozenset((
                DisclosureDestination.CLI_RESULT, DisclosureDestination.CLI_TRANSCRIPT,
                DisclosureDestination.TRACE, DisclosureDestination.EXTERNAL_LISTENER,
            ))),
        }
        for profile in profiles:
            if type(profile.name) is not str or not profile.name.strip() or profile.name in self._profiles:
                raise ValueError("Each data policy must have a unique, nonempty name.")
            if type(profile.passes) is not tuple or not profile.passes:
                raise ValueError("A registered data policy must declare at least one processing pass.")
            if (
                type(profile.destinations) is not frozenset or not profile.destinations
                or any(not isinstance(destination, DisclosureDestination) for destination in profile.destinations)
            ):
                raise ValueError("A registered data policy must declare valid destinations.")
            self._profiles[profile.name] = profile

    def lookup(self, name: object) -> PolicyProfile[T]:
        """Validate a configured name independently of any destination."""
        if type(name) is not str or not name.strip():
            raise PolicyResolutionError(PolicyResolutionReason.INVALID_POLICY)
        profile = self._profiles.get(name)
        if profile is None:
            raise PolicyResolutionError(PolicyResolutionReason.UNKNOWN_POLICY)
        return profile

    def resolve(
        self,
        context: DisclosureContext,
        selections: Mapping[SourceRef, str],
    ) -> PolicyProfile[T]:
        """Resolve selected policies without inferring a missing source ID.

        Supply all potentially applicable selections for an unknown source.
        Repeated references to the same source use its one selected policy.
        """
        sources = tuple(dict.fromkeys(context.sources))
        if any(source.kind is SourceKind.UNKNOWN for source in sources):
            if len(sources) > 1 or any(
                type(name) is not str or name != PASSTHROUGH for name in selections.values()
            ):
                raise PolicyResolutionError(PolicyResolutionReason.UNRESOLVED_SOURCE)
            return self._passthrough

        resolved = tuple(self._resolve_source(source, context.destination, selections) for source in sources)
        if len(resolved) == 1:
            profile = resolved[0]
            if profile.name == SENSITIVE:
                return replace(profile, passes=(SensitivePass(context.sensitive_headers, context.surface),))
            return profile
        if any(profile is not self._passthrough for profile in resolved):
            raise PolicyResolutionError(PolicyResolutionReason.UNSUPPORTED_MIXED_SOURCES)
        return self._passthrough

    def _resolve_source(self, source, destination, selections) -> PolicyProfile[T]:
        if source.kind is SourceKind.INDEPENDENT:
            return self._passthrough
        if source.kind is SourceKind.LLM:
            # Temporary until per-provider LLM disclosure policies are configurable.
            return self._passthrough
        profile = self.lookup(selections.get(source, PASSTHROUGH))
        if destination not in profile.destinations:
            raise PolicyResolutionError(PolicyResolutionReason.UNSUPPORTED_DESTINATION)
        return profile
