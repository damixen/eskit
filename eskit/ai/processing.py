"""Ordered processing passes for external data."""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from typing import Generic, Protocol, TypeVar


T = TypeVar("T")


class PassAction(StrEnum):
    PASS = "pass"
    MODIFY = "modify"
    BLOCK = "block"


class ProcessingStatus(StrEnum):
    ACCEPTED = "accepted"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(frozen=True)
class PassResult(Generic[T]):
    action: PassAction
    replacement: T | None = None
    reason: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class ProcessingResult(Generic[T]):
    status: ProcessingStatus
    reason: str | None = None
    message: str | None = None
    data: T | None = None


class ProcessingPass(Protocol[T]):
    def process(self, data: T) -> PassResult[T]: ...


def run_processing(data: T, passes: Iterable[ProcessingPass[T]]) -> ProcessingResult[T]:
    try:
        current = deepcopy(data)
        for processing_pass in passes:
            result = processing_pass.process(deepcopy(current))
            if not isinstance(result, PassResult):
                break
            if result.action is PassAction.PASS and result.replacement is None:
                continue
            if (
                result.action is PassAction.MODIFY and result.replacement is not None
                and type(result.replacement) is type(current)
            ):
                current = deepcopy(result.replacement)
                continue
            if (
                result.action is PassAction.BLOCK and result.replacement is None
                and isinstance(result.reason, str) and bool(result.reason)
                and isinstance(result.message, str) and bool(result.message)
            ):
                return ProcessingResult(ProcessingStatus.BLOCKED, result.reason, result.message)
            break
        else:
            return ProcessingResult(ProcessingStatus.ACCEPTED, data=current)
    except Exception:
        return ProcessingResult(
            ProcessingStatus.FAILED, "processing_failure", "External result processing failed.",
        )

    return ProcessingResult(
        ProcessingStatus.FAILED, "invalid_pass_result", "A processing pass returned an invalid outcome.",
    )
