"""Bounded, metadata-only observation through httpx2 client hooks."""

from collections import deque
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx2


_EXCHANGE = "eskit.network_exchange"
_BODY_HEADERS = ("content-type", "content-encoding", "content-length", "transfer-encoding")
_REQUEST_HEADERS = ("accept", "accept-encoding", *_BODY_HEADERS)


def _headers(headers, allowed):
    result = {}
    for name in allowed:
        value = headers.get(name)
        if value is not None and len(value) <= 512 and all(32 <= ord(char) < 127 for char in value):
            result[name] = value
    return result


def _url(url):
    parts = urlsplit(str(url))
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    safe = urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))
    return safe if len(safe) <= 2048 and all(32 <= ord(char) < 127 for char in safe) else None


class HTTPObservation:
    def __init__(self):
        self._records = deque()
        self._lock = Lock()

    def _record(self, kind, data):
        with self._lock:
            if len(self._records) >= 256:
                return False
            self._records.append((kind, data))
            return True

    def drain(self):
        with self._lock:
            records = list(self._records)
            self._records.clear()
        return records

    async def request(self, request):
        try:
            exchange_id = uuid4().hex
            started = monotonic()
            request.extensions.pop(_EXCHANGE, None)
            if self._record("request", {
                "exchange_id": exchange_id, "method": request.method,
                "url": _url(request.url), "headers": _headers(request.headers, _REQUEST_HEADERS),
            }):
                request.extensions[_EXCHANGE] = (self, exchange_id, started)
        except Exception:
            pass

    def _finish(self, request):
        exchange = request.extensions.get(_EXCHANGE)
        if exchange is None or exchange[0] is not self:
            return None, None
        _, exchange_id, started = request.extensions.pop(_EXCHANGE)
        return exchange_id, int((monotonic() - started) * 1000)

    async def response(self, response):
        try:
            exchange_id, elapsed = self._finish(response.request)
            if exchange_id is not None:
                self._record("response", {
                    "exchange_id": exchange_id, "http_status": response.status_code,
                    "elapsed_ms": elapsed, "headers": _headers(response.headers, _BODY_HEADERS),
                })
        except Exception:
            pass

    def error(self, error):
        try:
            try:
                request = error.request
            except RuntimeError:
                exchange_id, elapsed = None, None
            else:
                exchange_id, elapsed = self._finish(request)
            # Use fixed categories and never serialize error messages or URLs.
            category = (
                "timeout" if isinstance(error, httpx2.TimeoutException) else
                "connection_error" if isinstance(error, httpx2.ConnectError) else
                "request_error"
            )
            self._record("error", {
                "exchange_id": exchange_id, "elapsed_ms": elapsed, "error_type": category,
            })
        except Exception:
            pass
