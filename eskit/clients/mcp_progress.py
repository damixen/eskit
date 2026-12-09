"""Bounded, invocation-local admission of SDK progress notifications."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from threading import Lock
from time import monotonic

_CAPACITY = 128
_MAX_MESSAGE_BYTES = 4096
_DRAIN_BATCH = 16


@dataclass(frozen=True)
class Progress:
    progress: float
    total: float | None
    message: str | None
    receipt_offset_ms: int
    received_at: str


class ProgressCollector:
    def __init__(self, started: float):
        self._started = started
        self._lock = Lock()
        self._closed = False
        self._records: deque[Progress] = deque()
        self.queue_full = self.oversized = self.invalid = 0

    async def receive(self, progress: float, total: float | None, message: str | None) -> None:
        received = monotonic()
        received_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            if self._closed:
                return
            if (type(progress) is not float or not isfinite(progress)
                or (total is not None and (type(total) is not float or not isfinite(total)))
                or (message is not None and type(message) is not str)):
                self.invalid += 1
                return
            if message is not None:
                try:
                    size = len(message.encode("utf-8")) if len(message) <= _MAX_MESSAGE_BYTES else len(message)
                except UnicodeError:
                    self.invalid += 1
                    return
                if size > _MAX_MESSAGE_BYTES:
                    self.oversized += 1
                    return
            if len(self._records) >= _CAPACITY:
                self.queue_full += 1
                return
            self._records.append(Progress(progress, total, message, int((received - self._started) * 1000), received_at))

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def drain(self) -> list[Progress]:
        with self._lock:
            return [self._records.popleft() for _ in range(min(len(self._records), _DRAIN_BATCH))]
