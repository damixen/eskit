"""Bounded diagnostics for the authorized MCP call response."""

from dataclasses import dataclass, field
import json
import re
import unicodedata

import httpx2

_CAPTURE_LIMIT = 8 * 1024
_MESSAGE_LIMIT = 512
_SENSITIVE = re.compile(
    r"//[^\s/]|\bwww\.|\b(?:bearer|basic|authorization|proxy-authorization|cookie|set-cookie)\b"
    r"|\b(?:password|passwd|secret|credentials?|api[ _-]?key|access[ _-]?token|"
    r"refresh[ _-]?token|session[ _-]?id|token)\s*[:=]"
    r"|\b(?:sk|ghp|github_pat|xox[baprs])[-_][\w-]+|\bAKIA[A-Z0-9]{16}\b"
    r"|\b[A-Za-z0-9_+/=-]{32,}\b|-----BEGIN",
    re.IGNORECASE,
)


def _safe_message(message: str, protected_values) -> str:
    # Check the whole bounded wire message before truncation. Check a normalized
    # copy so invisible formatting cannot split common credential markers.
    normalized = unicodedata.normalize("NFKC", message)
    scan = "".join(
        "" if unicodedata.category(char) == "Cf" else (" " if char.isspace() else char)
        for char in normalized
    )
    if _SENSITIVE.search(scan) or any(value and value in message for value in protected_values):
        return "External error message withheld because it may contain sensitive information."
    escaped = "".join(
        json.dumps(char, ensure_ascii=True)[1:-1]
        if unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} else char
        for char in message
    )
    return escaped if len(escaped) <= _MESSAGE_LIMIT else escaped[:_MESSAGE_LIMIT - 1] + "…"


@dataclass(frozen=True)
class ExternalError:
    code: int
    message: str = field(repr=False)


@dataclass(frozen=True)
class ResponseDiagnostic:
    http_status: int | None
    sdk_exception: str
    body_note: str
    required_capabilities: tuple[str, ...] = ()


@dataclass
class ResponseCapture:
    status: int
    note: str
    body: bytearray = field(default_factory=bytearray, repr=False)
    complete: bool = False

    def append(self, chunk: bytes) -> None:
        if self.note != "JSON":
            return
        if len(chunk) + len(self.body) > _CAPTURE_LIMIT:
            self.body.clear()
            self.note = "JSON body exceeds capture limit"
        else:
            self.body.extend(chunk)

    def describe(self, request_id, exception, exception_name, protected_values):
        if not self.complete or self.note != "JSON":
            note = self.note if self.note != "JSON" else "incomplete JSON body"
            return None, ResponseDiagnostic(self.status, exception_name, note)
        try:
            reply = json.loads(self.body, object_pairs_hook=_unique_object)
            error = reply["error"]
            reply_id = reply["id"]
            matches = type(reply_id) is type(request_id) and reply_id == request_id
            if (
                reply["jsonrpc"] != "2.0" or "result" in reply
                or not (matches or (reply_id is None and self.status >= 400))
                or type(error["code"]) is not int or type(error["message"]) is not str
                or error["code"] != exception.code or error["message"] != exception.message
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError):
            return None, ResponseDiagnostic(self.status, exception_name, "no matching JSON-RPC error")
        data = exception.data
        capabilities = data.get("requiredCapabilities") if isinstance(data, dict) else None
        allowed = tuple(
            name for name in ("elicitation", "sampling")
            if isinstance(capabilities, dict) and name in capabilities
        )
        return ExternalError(exception.code, _safe_message(exception.message, protected_values)), ResponseDiagnostic(
            self.status, exception_name, "parsed JSON-RPC error; other body fields omitted", allowed,
        )


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


class DiagnosticStream(httpx2.AsyncByteStream):
    """Observe a bounded copy of bytes the SDK already reads."""

    def __init__(self, stream, capture):
        self.stream = stream
        self.capture = capture

    async def __aiter__(self):
        iterator = self.stream.__aiter__()
        try:
            async for chunk in iterator:
                try:
                    self.capture.append(chunk)
                except Exception:
                    self.capture.note = "capture unavailable"
                    self.capture.body.clear()
                yield chunk
            self.capture.complete = True
        finally:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()

    async def aclose(self):
        await self.stream.aclose()
