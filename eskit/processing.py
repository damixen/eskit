"""Ordered processing passes for external data."""

from collections.abc import Callable, Iterable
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


class TransformationOperation(StrEnum):
    REDACT = "redact"
    OMIT = "omit"
    TRUNCATE = "truncate"


class TransformationReason(StrEnum):
    PRIVACY = "privacy"
    SIZE_LIMIT = "size_limit"


@dataclass(frozen=True, slots=True)
class TransformationRecord:
    operation: TransformationOperation
    reason: TransformationReason


@dataclass(frozen=True)
class PassResult(Generic[T]):
    action: PassAction
    replacement: T | None = None
    reason: str | None = None
    message: str | None = None
    records: tuple[TransformationRecord, ...] = ()


@dataclass(frozen=True)
class ProcessingResult(Generic[T]):
    status: ProcessingStatus
    reason: str | None = None
    message: str | None = None
    data: T | None = None
    records: tuple[TransformationRecord, ...] = ()
    modified: bool = False  # An accepted MODIFY action occurred.


class ProcessingPass(Protocol[T]):
    def process(self, data: T) -> PassResult[T]: ...


def run_processing(
    data: T,
    passes: Iterable[ProcessingPass[T]],
    *,
    copy_data: Callable[[T], T] = deepcopy,
) -> ProcessingResult[T]:
    try:
        current = copy_data(data)
        records: list[TransformationRecord] = []
        modified = False
        for processing_pass in passes:
            result = processing_pass.process(copy_data(current))
            if not isinstance(result, PassResult):
                break
            if (
                type(result.records) is not tuple
                or (result.records and result.action is not PassAction.MODIFY)
                or any(
                    type(record) is not TransformationRecord
                    or type(record.operation) is not TransformationOperation
                    or type(record.reason) is not TransformationReason
                    for record in result.records
                )
            ):
                return ProcessingResult(
                    ProcessingStatus.FAILED,
                    "invalid_transformation_records",
                    "A processing pass returned invalid transformation records.",
                )
            if result.action is PassAction.PASS and result.replacement is None:
                continue
            if (
                result.action is PassAction.MODIFY and result.replacement is not None
                and type(result.replacement) is type(current)
            ):
                current = copy_data(result.replacement)
                records.extend(TransformationRecord(record.operation, record.reason) for record in result.records)
                modified = True
                continue
            if (
                result.action is PassAction.BLOCK and result.replacement is None
                and isinstance(result.reason, str) and bool(result.reason)
                and isinstance(result.message, str) and bool(result.message)
            ):
                return ProcessingResult(ProcessingStatus.BLOCKED, result.reason, result.message)
            break
        else:
            return ProcessingResult(ProcessingStatus.ACCEPTED, data=current, records=tuple(records), modified=modified)
    except Exception:
        return ProcessingResult(
            ProcessingStatus.FAILED, "processing_failure", "External result processing failed.",
        )

    return ProcessingResult(
        ProcessingStatus.FAILED, "invalid_pass_result", "A processing pass returned an invalid outcome.",
    )
