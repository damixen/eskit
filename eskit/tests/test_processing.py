from types import SimpleNamespace

import pytest

from eskit.ai.processing import PassAction, PassResult, ProcessingStatus, run_processing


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
    assert outcome.data == {"values": [2]}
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
