"""Bounded admission of untrusted SDK log records for one connection."""

from collections import deque
from datetime import datetime, timezone
import json
from math import isfinite
from threading import Lock
from time import monotonic

_CAPACITY = 128
_MAX_BYTES = 4096
_MAX_DEPTH = 16
_MAX_NODES = 512
_BATCH = 16


class _Oversized(ValueError):
    pass


def _snapshot(value):
    remaining_nodes = _MAX_NODES
    remaining_text = _MAX_BYTES

    def copy(item, depth):
        nonlocal remaining_nodes, remaining_text
        remaining_nodes -= 1
        if remaining_nodes < 0 or depth > _MAX_DEPTH:
            raise _Oversized
        kind = type(item)
        if kind is str:
            if len(item) > remaining_text:
                raise _Oversized
            remaining_text -= len(item.encode("utf-8"))
            if remaining_text < 0:
                raise _Oversized
            return item
        if item is None or kind is bool or (kind is float and isfinite(item)):
            return item
        if kind is int:
            if item.bit_length() > _MAX_BYTES * 3:
                raise _Oversized
            return item
        if kind in (list, dict) and len(item) > remaining_nodes:
            raise _Oversized
        if kind is list:
            return [copy(child, depth + 1) for child in item]
        if kind is dict and all(type(key) is str for key in item):
            return {copy(key, depth + 1): copy(child, depth + 1) for key, child in item.items()}
        raise ValueError("Unsupported log data.")

    result = copy(value, 0)
    if len(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")) > _MAX_BYTES:
        raise _Oversized
    return result


class LogCollector:
    def __init__(self, started: float):
        self._started = started
        self._lock = Lock()
        self._closed = False
        self._records = deque()
        self._queue_full = self._oversized = self._invalid = 0

    async def receive(self, params):
        received = datetime.now(timezone.utc).isoformat()
        offset = int((monotonic() - self._started) * 1000)
        with self._lock:
            if self._closed:
                return
            if len(self._records) >= _CAPACITY:
                self._queue_full += 1
                return
            try:
                record = _snapshot({
                    "level": params.level, "logger": params.logger, "data": params.data,
                    "received_at": received, "receipt_offset_ms": offset,
                })
            except _Oversized:
                self._oversized += 1
            except (ValueError, TypeError, AttributeError, RecursionError):
                self._invalid += 1
            else:
                self._records.append(record)

    def close(self):
        with self._lock:
            self._closed = True

    def drain(self, *, final=False):
        with self._lock:
            count = len(self._records) if final else min(len(self._records), _BATCH)
            return [self._records.popleft() for _ in range(count)]

    def take_drops(self):
        with self._lock:
            counts = self._queue_full, self._oversized, self._invalid
            self._queue_full = self._oversized = self._invalid = 0
        return counts
