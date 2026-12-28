from dataclasses import replace
from types import SimpleNamespace

import pytest

from eskit.data_policy import (
    PASSTHROUGH,
    DisclosureContext,
    DisclosureDestination,
    PolicyProfile,
    PolicyRegistry,
    PolicyResolutionError,
    PolicyResolutionReason,
    SourceKind,
    SourceRef,
)
from eskit.processing import (
    PassAction, PassResult, TransformationOperation, TransformationReason, TransformationRecord, run_processing,
)


HOST = SourceRef(SourceKind.HOST, "fixture")
SERVER = SourceRef(SourceKind.MCP_SERVER, "fixture")
INDEPENDENT = SourceRef(SourceKind.INDEPENDENT)
UNKNOWN = SourceRef(SourceKind.UNKNOWN)
TRACE = DisclosureDestination.TRACE


def omit_private(data):
    del data["private"]
    return PassResult(PassAction.MODIFY, data, records=(
        TransformationRecord(TransformationOperation.OMIT, TransformationReason.PRIVACY),
    ))


SYNTHETIC = PolicyProfile("fixture_policy", (SimpleNamespace(process=omit_private),), frozenset({TRACE}))


@pytest.mark.parametrize(("sources", "selections"), [
    ((HOST,), {}),
    ((HOST,), {HOST: PASSTHROUGH}),
    ((HOST,), {SERVER: SYNTHETIC.name}),
    ((INDEPENDENT,), {SERVER: SYNTHETIC.name}),
    ((UNKNOWN,), {}),
    ((UNKNOWN,), {HOST: PASSTHROUGH}),
    ((HOST, SERVER), {HOST: PASSTHROUGH}),
])
def test_passthrough_resolves_and_preserves_input_with_a_copy(sources, selections):
    registry = PolicyRegistry((SYNTHETIC,))
    policy = registry.resolve(DisclosureContext(TRACE, sources), selections)
    source = {"values": [1]}
    result = run_processing(source, policy.passes)
    assert policy.name == PASSTHROUGH and result.data == source and result.records == ()
    result.data["values"].clear()
    assert source == {"values": [1]}


def test_selected_profile_applies_to_the_authoritative_source_and_destination():
    registry = PolicyRegistry((SYNTHETIC,))
    policy = registry.resolve(DisclosureContext(TRACE, (SERVER, SERVER)), {SERVER: SYNTHETIC.name})
    source = {"public": 1, "private": "synthetic-secret"}
    result = run_processing(source, policy.passes)
    assert policy is SYNTHETIC
    assert result.data == {"public": 1}
    assert result.records[0].operation is TransformationOperation.OMIT
    assert source["private"] == "synthetic-secret"
    assert "synthetic-secret" not in repr(result)


@pytest.mark.parametrize(("destination", "sources", "selections", "reason"), [
    (TRACE, (HOST,), {HOST: None}, PolicyResolutionReason.INVALID_POLICY),
    (TRACE, (HOST,), {HOST: ""}, PolicyResolutionReason.INVALID_POLICY),
    (TRACE, (HOST,), {HOST: "synthetic-secret"}, PolicyResolutionReason.UNKNOWN_POLICY),
    (DisclosureDestination.CLI_RESULT, (SERVER,), {SERVER: SYNTHETIC.name},
     PolicyResolutionReason.UNSUPPORTED_DESTINATION),
    (TRACE, (UNKNOWN,), {HOST: SYNTHETIC.name}, PolicyResolutionReason.UNRESOLVED_SOURCE),
    (TRACE, (UNKNOWN,), {HOST: "synthetic-secret"}, PolicyResolutionReason.UNRESOLVED_SOURCE),
    (TRACE, (HOST, UNKNOWN), {}, PolicyResolutionReason.UNRESOLVED_SOURCE),
    (TRACE, (HOST, SERVER), {SERVER: SYNTHETIC.name}, PolicyResolutionReason.UNSUPPORTED_MIXED_SOURCES),
    (TRACE, (HOST, SERVER), {HOST: SYNTHETIC.name, SERVER: SYNTHETIC.name},
     PolicyResolutionReason.UNSUPPORTED_MIXED_SOURCES),
])
def test_resolution_fails_closed(destination, sources, selections, reason):
    with pytest.raises(PolicyResolutionError) as caught:
        PolicyRegistry((SYNTHETIC,)).resolve(DisclosureContext(destination, sources), selections)
    assert caught.value.reason is reason
    assert str(caught.value) == reason.value


@pytest.mark.parametrize("profiles", [
    (replace(SYNTHETIC, name=PASSTHROUGH),),
    (SYNTHETIC, SYNTHETIC),
    (replace(SYNTHETIC, passes=()),),
    (replace(SYNTHETIC, destinations=frozenset()),),
])
def test_registry_rejects_invalid_profile_registration(profiles):
    with pytest.raises(ValueError):
        PolicyRegistry(profiles)


def test_provenance_requires_an_explicit_unknown_or_known_source():
    with pytest.raises(ValueError):
        DisclosureContext(TRACE, ())
    with pytest.raises(ValueError):
        SourceRef(SourceKind.HOST)
    with pytest.raises(ValueError):
        SourceRef(SourceKind.UNKNOWN, "fixture")


@pytest.mark.parametrize("provider", ["anthropic", "ollama"])
def test_llm_source_does_not_inherit_restrictive_mcp_selection(provider):
    from eskit.events.disclosure import EventDisclosure

    server = SourceRef(SourceKind.MCP_SERVER, "fixture")
    llm = SourceRef(SourceKind.LLM, provider)
    disclosure = EventDisclosure(selections={server: "sensitive"})
    data = {"message": "fixture"}
    for destination in (DisclosureDestination.CLI_TRANSCRIPT, DisclosureDestination.TRACE,
                        DisclosureDestination.EXTERNAL_LISTENER):
        assert EventDisclosure().disclose_payload(data, (llm,), destination).passthrough
        assert disclosure.disclose_payload(data, (llm,), destination).passthrough
        assert disclosure.disclose_payload(data, (), destination).reason == "unresolved_source"
        assert disclosure.disclose_payload(data, (llm, server), destination).reason == "unsupported_mixed_sources"
    with pytest.raises(ValueError):
        SourceRef(SourceKind.LLM)
