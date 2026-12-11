"""Bounded JSON-RPC observation for explicitly enabled MCP traces."""

from collections import Counter, deque
from datetime import datetime, timezone
import json
from threading import Lock

import httpx2

MAX_MESSAGE_BYTES = 64 * 1024
_MAX_QUEUED_BYTES = 1024 * 1024
_MAX_RECORDS = 64
_MAX_TRACE_BYTES = 16 * 1024 * 1024
_MAX_DIAGNOSTICS = 8
_KNOWN_MEDIA = {"application/json", "text/event-stream", "text/html", "text/plain", "application/octet-stream"}
_KNOWN_ENCODINGS = {"identity", "gzip", "br", "deflate", "zstd", "compress"}
_ROUTING = ("MCP-Protocol-Version", "Mcp-Method", "Mcp-Name")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON member.")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("Nonfinite JSON value.")


class ProtocolBudget:
    def __init__(self):
        self.remaining = _MAX_TRACE_BYTES
        self.lock = Lock()

    def admit(self, size):
        with self.lock:
            if size > self.remaining:
                self.remaining = 0
                return False
            self.remaining -= size
            return True


class ProtocolCapture:
    def __init__(self, budget, call_id):
        self.budget = budget
        self.call_id = call_id
        self._lock = Lock()
        self._records = deque()
        self._bytes = 0
        self._dropped = Counter()
        self._known_messages = 0
        self._diagnostics = []
        self._closed = False

    def omit(self, reason, *, known_message=False, diagnostic=None):
        with self._lock:
            if not self._closed:
                self._dropped[reason] += 1
                self._known_messages += known_message
                if diagnostic is not None and len(self._diagnostics) < _MAX_DIAGNOSTICS:
                    self._diagnostics.append({"reason": reason, **diagnostic})

    def close(self):
        with self._lock:
            self._closed = True

    def drain(self, boundary):
        with self._lock:
            count = len(self._records) if boundary else min(16, len(self._records))
            rows = []
            for _ in range(count):
                size, kind, data = self._records.popleft()
                self._bytes -= size
                rows.append((kind, data))
            omissions = None
            if boundary and self._dropped:
                omissions = {
                    "dropped_count": self._known_messages,
                    "unquantified_observations": sum(self._dropped.values()) - self._known_messages,
                    "reasons": dict(self._dropped),
                    "diagnostics": self._diagnostics,
                }
                self._dropped.clear()
                self._known_messages = 0
                self._diagnostics = []
            return rows, omissions

    def message(self, raw, *, outbound=False, channel="post", status=None, request_id=None,
                tool_call=False, routing=None, request_resume=False):
        if not self.budget.remaining:
            self.omit("budget_exhausted", known_message=outbound)
            return
        if len(raw) > MAX_MESSAGE_BYTES:
            self.omit("oversized", known_message=outbound)
            return
        try:
            message = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError):
            self.omit("invalid_json", known_message=outbound)
            return
        kind = None
        try:
            if type(message) is not dict or message.get("jsonrpc") != "2.0":
                raise ValueError
            rpc_id = message.get("id")
            if "id" in message and type(rpc_id) not in (int, str, type(None)):
                raise ValueError
            if "method" in message:
                if type(message["method"]) is not str or "result" in message or "error" in message:
                    raise ValueError
                if "params" in message and type(message["params"]) not in (dict, list):
                    raise ValueError
                if "id" in message and rpc_id is None:
                    raise ValueError
                kind = "request" if "id" in message else "notification"
            elif "id" in message and (("result" in message) != ("error" in message)):
                if "error" in message:
                    error = message["error"]
                    if type(error) is not dict or type(error.get("code")) is not int or type(error.get("message")) is not str:
                        raise ValueError
                kind = "response"
            else:
                raise ValueError

            # Bound structural work using an iterator stack, including for a wide object.
            levels = [iter((message,))]
            nodes = 0
            while levels:
                item = next(levels[-1], levels)
                if item is levels:
                    levels.pop()
                    continue
                nodes += 1
                if nodes > 4096 or len(levels) > 32:
                    self.omit("oversized", known_message=True)
                    return
                if type(item) is dict:
                    levels.append(iter(item.values()))
                elif type(item) is list:
                    levels.append(iter(item))
            # Reject escaped lone surrogates and values such as 1e999.
            json.dumps(message, ensure_ascii=False, allow_nan=False).encode("utf-8")
            data = {
                "message": message,
                "direction": "outbound" if outbound else "inbound",
                "boundary": "permit_to_send" if outbound else "body_observed",
                "channel": channel,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "http_status": status,
                "routing": routing,
                "request_id": request_id if kind == "response" else None,
                "call_id": self.call_id if (tool_call or (outbound and message.get("method") == "tools/call")) and (
                    outbound or (kind == "response" and (rpc_id is None or
                    (type(rpc_id) is type(request_id) and rpc_id == request_id)))
                ) else None,
            }
            if not request_resume and kind == "response" and data["request_id"] is not None and rpc_id is not None and (
                type(rpc_id) is not type(request_id) or rpc_id != request_id
            ):
                data["request_id"] = None
            size = len(json.dumps(data, ensure_ascii=True, allow_nan=False).encode("utf-8")) + 512
        except (ValueError, UnicodeError, TypeError, RecursionError):
            self.omit("invalid_jsonrpc_message" if kind is None else "unrepresentable_message",
                      known_message=outbound or kind is not None)
            return

        with self._lock:
            if self._closed:
                return
            if len(self._records) >= _MAX_RECORDS or self._bytes + size > _MAX_QUEUED_BYTES:
                self._dropped["queue_full"] += 1
                self._known_messages += 1
            elif not self.budget.admit(size):
                self._dropped["budget_exhausted"] += 1
                self._known_messages += 1
            else:
                self._records.append((size, kind, data))
                self._bytes += size

    async def outbound(self, request):
        if request.method != "POST":
            return
        routing = {key: request.headers[key] for key in _ROUTING if key in request.headers}
        self.message(request.content, outbound=True, routing=routing)

    def inbound_sdk(self, payload, context, *, tool_call=False):
        if isinstance(payload, str):
            if len(payload) > MAX_MESSAGE_BYTES:
                self.omit("oversized")
                return
            try:
                payload = payload.encode("utf-8")
            except UnicodeError:
                self.omit("invalid_json")
                return

        is_post = context.channel == "post"
        request_resume = context.channel == "request_resume"
        self.message(
            payload, channel="post" if is_post else "session_stream",
            status=context.http_status,
            request_id=context.initiating_request_id if is_post or request_resume else None,
            tool_call=is_post and tool_call, request_resume=request_resume,
        )

    async def inbound(self, response):
        channel = "session_stream" if response.request.method == "GET" else "post"
        if response.status_code in (202, 204) or response.request.method not in ("POST", "GET"):
            return
        content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        reason = None
        if encoding not in ("", "identity"):
            reason = "unsupported_content_encoding"
        elif content_type not in ("application/json", "text/event-stream"):
            reason = "unsupported_content_type"
        if reason:
            self.omit(reason, diagnostic={
                "direction": "inbound", "channel": channel, "stage": "body_capture",
                "http_status": response.status_code,
                "content_type": content_type if content_type in _KNOWN_MEDIA else "other" if content_type else None,
                "content_encoding": encoding if encoding in _KNOWN_ENCODINGS else "other" if encoding else None,
            })
            return
        request_id, tool_call = _request_fields(response.request)
        kwargs = {"channel": channel, "status": response.status_code, "request_id": request_id, "tool_call": tool_call}
        parser = SSECapture(self, kwargs) if content_type == "text/event-stream" else JSONCapture(self, kwargs)
        try:
            buffered = response.content
        except httpx2.ResponseNotRead:
            response.stream = ObservedStream(response.stream, parser)
        else:
            parser.feed(buffered)
            parser.finish(complete=True)


def _request_fields(request):
    if request.method == "POST" and len(request.content) <= MAX_MESSAGE_BYTES:
        try:
            message = json.loads(request.content)
            rpc_id = message.get("id")
            return rpc_id if type(rpc_id) in (int, str) else None, message.get("method") == "tools/call"
        except (ValueError, AttributeError, RecursionError):
            pass
    return None, False


class JSONCapture:
    def __init__(self, capture, fields):
        self.capture, self.fields = capture, fields
        self.data = bytearray()
        self.oversized = False

    def feed(self, chunk):
        if not self.oversized:
            if len(chunk) + len(self.data) > MAX_MESSAGE_BYTES:
                self.oversized = True
                self.data.clear()
            else:
                self.data.extend(chunk)

    def finish(self, *, complete):
        if self.oversized:
            self.capture.omit("oversized")
        elif not complete:
            self.capture.omit("incomplete")
        elif self.data:
            self.capture.message(self.data, **self.fields)


class SSECapture:
    def __init__(self, capture, fields):
        self.capture, self.fields = capture, fields
        self.line = bytearray()
        self.data = bytearray()
        self.oversized = False
        self.after_cr = False
        self.line_overflow = False
        self.event = b"message"

    def feed(self, chunk):
        for byte in chunk:
            if byte == 10 and self.after_cr:
                self.after_cr = False
                continue
            self.after_cr = byte == 13
            if byte in (10, 13):
                self._line()
            elif len(self.line) < MAX_MESSAGE_BYTES + 6:
                self.line.append(byte)
            else:
                self.line_overflow = True

    def _line(self):
        if not self.line:
            if self.oversized:
                self.capture.omit("oversized")
            elif self.data:
                if self.event in (b"message", b""):
                    self.capture.message(self.data[:-1], **self.fields)
                else:
                    self.capture.omit("unsupported_sse_event")
            self.data.clear()
            self.oversized = False
            self.event = b"message"
            return
        name, _, value = self.line.partition(b":")
        if value.startswith(b" "):
            value = value[1:]
        if name == b"event":
            self.event = bytes(value)
            self.oversized |= self.line_overflow
        if name == b"data":
            if self.line_overflow or len(self.data) + len(value) + 1 > MAX_MESSAGE_BYTES + 1:
                self.oversized = True
                self.data.clear()
            elif not self.oversized:
                self.data.extend(value)
                self.data.append(10)
        self.line.clear()
        self.line_overflow = False

    def finish(self, *, complete):
        if self.oversized:
            self.capture.omit("oversized")
        elif self.data or self.line.startswith(b"data:"):
            self.capture.omit("incomplete")


class ObservedStream(httpx2.AsyncByteStream):
    def __init__(self, stream, parser):
        self.stream, self.parser = stream, parser
        self.finished = False

    async def __aiter__(self):
        iterator = self.stream.__aiter__()
        complete = False
        try:
            async for chunk in iterator:
                self._observe(self.parser.feed, chunk)
                yield chunk
            complete = True
        finally:
            self._finish(complete)
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()

    async def aclose(self):
        try:
            await self.stream.aclose()
        finally:
            self._finish(False)

    def _finish(self, complete):
        if not self.finished:
            self.finished = True
            self._observe(self.parser.finish, complete=complete)

    def _observe(self, operation, *args, **kwargs):
        try:
            operation(*args, **kwargs)
        except Exception:
            self.parser.capture.omit("observer_failure")
