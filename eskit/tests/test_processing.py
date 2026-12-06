from types import SimpleNamespace

import pytest

from eskit.processing import (
    PassAction,
    PassResult,
    ProcessingStatus,
    TransformationOperation,
    TransformationReason,
    TransformationRecord,
    run_processing,
)


REDACT = TransformationRecord(TransformationOperation.REDACT, TransformationReason.PRIVACY)
OMIT = TransformationRecord(TransformationOperation.OMIT, TransformationReason.PRIVACY)
TRUNCATE = TransformationRecord(TransformationOperation.TRUNCATE, TransformationReason.SIZE_LIMIT)


def test_order_and_nested_mutation_isolation():
    steps = []
    source = {"values": [1]}
    replacement = {"values": [2]}

    def preserve(copy):
        steps.append(copy["values"][:])
        copy["values"].append(99)
        return PassResult(PassAction.PASS)

    def modify(copy):
        steps.append(copy["values"][:])
        return PassResult(PassAction.MODIFY, replacement)

    outcome = run_processing(source, [
        SimpleNamespace(process=handler) for handler in (preserve, modify, preserve)
    ])
    assert steps == [[1], [1], [2]]
    assert outcome.status is ProcessingStatus.ACCEPTED
    assert outcome.modified is True
    assert outcome.data == {"values": [2]}
    assert outcome.records == ()
    outcome.data["values"].append(3)
    assert source == {"values": [1]}
    assert replacement == {"values": [2]}


@pytest.mark.parametrize(
    ("result", "status", "reason"),
    [
        (PassResult(PassAction.BLOCK, reason="denied", message="Rejected."),
         ProcessingStatus.BLOCKED, "denied"),
        (PassResult(PassAction.MODIFY), ProcessingStatus.FAILED, "invalid_pass_result"),
        (PassResult(PassAction.MODIFY, []), ProcessingStatus.FAILED, "invalid_pass_result"),
        (PassResult(PassAction.PASS, {}), ProcessingStatus.FAILED, "invalid_pass_result"),
        (PassResult(PassAction.BLOCK, {}, "denied", "Rejected."),
         ProcessingStatus.FAILED, "invalid_pass_result"),
        (PassResult("pass"), ProcessingStatus.FAILED, "invalid_pass_result"),
        ({}, ProcessingStatus.FAILED, "invalid_pass_result"),
    ],
)
def test_block_or_invalid_pass_discards_data_and_stops(result, status, reason):
    def stop(_):
        return result

    def unexpected(_):
        pytest.fail("Pass after rejection was reached.")

    outcome = run_processing({"secret": "private"}, [
        SimpleNamespace(process=stop), SimpleNamespace(process=unexpected),
    ])
    assert (outcome.status, outcome.reason, outcome.data) == (status, reason, None)
    assert outcome.modified is False


def test_exceptions_fail_closed_and_interrupts_propagate():
    def fail(_):
        raise RuntimeError("private payload")

    result = run_processing({}, [SimpleNamespace(process=fail)])
    assert result.status is ProcessingStatus.FAILED
    assert "private payload" not in repr(result)
    assert result.data is None

    def interrupt(_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_processing({}, [SimpleNamespace(process=interrupt)])


def test_transformations_accumulate_in_order_on_copies():
    canary = "synthetic-private-value"
    source = {"email": canary, "token": canary, "items": [1, 2, 3]}

    def redact_and_omit(data):
        data["email"] = "[redacted]"
        del data["token"]
        return PassResult(PassAction.MODIFY, data, records=(REDACT, OMIT))

    def truncate(data):
        assert data["email"] == "[redacted]" and "token" not in data
        data["items"].pop()
        return PassResult(PassAction.MODIFY, data, records=(TRUNCATE,))

    result = run_processing(source, map(
        lambda handler: SimpleNamespace(process=handler), (redact_and_omit, truncate),
    ))
    assert result.status is ProcessingStatus.ACCEPTED
    assert result.data == {"email": "[redacted]", "items": [1, 2]}
    assert source == {"email": canary, "token": canary, "items": [1, 2, 3]}
    assert result.records == (REDACT, OMIT, TRUNCATE)
    assert result.records[0] is not REDACT
    assert canary not in repr(result.records)


@pytest.mark.parametrize(("stop", "status", "reason"), [
    (PassResult(PassAction.BLOCK, reason="denied", message="Rejected."),
     ProcessingStatus.BLOCKED, "denied"),
    (PassResult(PassAction.PASS, records=(REDACT,)),
     ProcessingStatus.FAILED, "invalid_transformation_records"),
    (PassResult(PassAction.BLOCK, reason="denied", message="Rejected.", records=(OMIT,)),
     ProcessingStatus.FAILED, "invalid_transformation_records"),
    (PassResult(PassAction.MODIFY, {}, records=[OMIT]),
     ProcessingStatus.FAILED, "invalid_transformation_records"),
    (PassResult(PassAction.MODIFY, {}, records=({"reason": "synthetic-secret"},)),
     ProcessingStatus.FAILED, "invalid_transformation_records"),
    (PassResult(PassAction.MODIFY, {}, records=(TransformationRecord("omit", TransformationReason.PRIVACY),)),
     ProcessingStatus.FAILED, "invalid_transformation_records"),
    (PassResult(PassAction.MODIFY, {}, records=(TransformationRecord(TransformationOperation.OMIT, "synthetic-secret"),)),
     ProcessingStatus.FAILED, "invalid_transformation_records"),
])
def test_block_or_invalid_records_discard_all_intermediate_records(stop, status, reason):
    def modify(_):
        return PassResult(PassAction.MODIFY, {"value": "[redacted]"}, records=(REDACT,))

    result = run_processing({"value": "synthetic-secret"}, [
        SimpleNamespace(process=modify), SimpleNamespace(process=lambda _: stop),
    ])
    assert (result.status, result.reason, result.data, result.records) == (status, reason, None, ())
    assert result.modified is False
    assert "synthetic-secret" not in repr(result)


def test_pass_exception_discards_prior_records():
    def fail(_):
        raise RuntimeError("synthetic-secret")

    result = run_processing({}, [
        SimpleNamespace(process=lambda _: PassResult(PassAction.MODIFY, {}, records=(OMIT,))),
        SimpleNamespace(process=fail),
    ])
    assert (result.status, result.data, result.records) == (ProcessingStatus.FAILED, None, ())
    assert result.modified is False
    assert "synthetic-secret" not in repr(result)


def test_modify_flag_tracks_action_even_if_data_is_equal():
    source = {"value": 1}
    result = run_processing(source, [SimpleNamespace(process=lambda data: PassResult(PassAction.MODIFY, data))])
    assert result.modified and result.data == source and result.records == ()
