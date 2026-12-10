"""Reusable, structured credential redaction for the sensitive profile."""

from dataclasses import dataclass, replace
import re
from typing import Literal
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from eskit.processing import PassAction, PassResult, TransformationOperation, TransformationReason, TransformationRecord

DisclosureSurface = Literal["data", "http_headers", "diagnostics"]

MARKER = "[REDACTED]"
_KNOWN = {
    "authorization", "proxy_authorization", "cookie", "set_cookie", "api_key", "apikey", "access_token",
    "refresh_token", "session_token", "password", "client_secret", "credential", "credentials", "token", "secret",
}
_HEADER_WORDS = {"auth", "authorization", "token", "secret", "password", "apikey", "credential", "credentials"}
_URL_FIELDS = {"url", "server_url", "server_origin", "uri", "endpoint", "location", "referer"}
_RECORD = TransformationRecord(TransformationOperation.REDACT, TransformationReason.PRIVACY)


def _name(key: str) -> str:
    key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")


def _sensitive_name(key: str) -> bool:
    name = _name(key)
    return (name in _KNOWN or bool(set(name.split("_")) & _HEADER_WORDS)
            or name.startswith("api_key_") or name.endswith("_api_key"))


def redact_url(value: str) -> str:
    if not value.lower().startswith(("http://", "https://")):
        return value
    try:
        if any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
            return MARKER
        parts = urlsplit(value)
        if not parts.hostname:
            return MARKER
        # Validate bracket/port syntax without changing the displayed authority.
        _ = parts.port
        netloc = f"{MARKER}@{parts.netloc.rsplit('@', 1)[1]}" if "@" in parts.netloc else parts.netloc
        query = []
        for part in re.split(r"([&;])", parts.query):
            key, sep, _ = part.partition("=")
            query.append(f"{key}={MARKER}" if sep and _sensitive_name(unquote_plus(key, errors="strict")) else part)
        fragment = MARKER if parts.fragment else ""
        query = "".join(query)
        if (netloc, query, fragment) == (parts.netloc, parts.query, parts.fragment):
            return value
        return urlunsplit(parts._replace(netloc=netloc, query=query, fragment=fragment))
    except (ValueError, UnicodeError):
        return MARKER


@dataclass(frozen=True)
class SensitivePass:
    header_names: frozenset[str] = frozenset()
    surface: DisclosureSurface = "data"

    def _header(self, name, value):
        if type(name) is not str or type(value) not in (str, list):
            raise ValueError("Unsupported HTTP header representation.")
        if type(value) is list and any(type(item) is not str for item in value):
            raise ValueError("Unsupported HTTP header values.")
        if name.casefold() in self.header_names or _sensitive_name(name):
            return [MARKER] * len(value) if type(value) is list else MARKER
        if _name(name) in _URL_FIELDS:
            return [redact_url(item) for item in value] if type(value) is list else redact_url(value)
        return value

    def _headers(self, value):
        if type(value) is dict:
            return {key: self._header(key, item) for key, item in value.items()}
        if type(value) is list:
            if any(type(pair) is not list or len(pair) != 2 for pair in value):
                raise ValueError("Unsupported HTTP header pairs.")
            return [[name, self._header(name, item)] for name, item in value]
        raise ValueError("Unsupported HTTP headers.")

    def _structured(self, value):
        if type(value) is dict:
            result = {}
            for key, item in value.items():
                name = _name(key)
                if key == "error" and value.get("jsonrpc") == "2.0" and type(item) is dict:
                    result[key] = self._structured(item)
                    if type(item.get("message")) is str:
                        result[key]["message"] = MARKER
                elif name in {"input_schema", "output_schema"}:
                    result[key] = self._schema(item)
                elif name in _KNOWN:
                    result[key] = MARKER
                else:
                    result[key] = self._structured(item)
            return result
        if type(value) is list:
            return [self._structured(item) for item in value]
        return redact_url(value) if type(value) is str else value

    def _schema(self, value, *, credential=False):
        if type(value) is dict:
            result = {}
            for key, item in value.items():
                if credential and key in {"default", "const", "enum", "examples", "example"}:
                    result[key] = [MARKER] * len(item) if type(item) is list else MARKER
                elif key == "properties" and type(item) is dict:
                    result[key] = {name: self._schema(schema, credential=_name(name) in _KNOWN)
                                   for name, schema in item.items()}
                else:
                    result[key] = self._schema(item)
            return result
        if type(value) is list:
            return [self._schema(item) for item in value]
        return redact_url(value) if type(value) is str else value

    def process(self, data):
        if type(data) is dict:
            result = self._structured(data)
            if self.surface == "http_headers" and "headers" in data:
                result["headers"] = self._headers(data["headers"])
            elif self.surface == "diagnostics":
                for name in ("message", "external_error_message"):
                    if type(result.get(name)) is str:
                        result[name] = MARKER
        else:
            from eskit.ai.external_result import ExternalResourceLink, ExternalText, ExternalToolResult

            if type(data) is not ExternalToolResult:
                raise ValueError("Unsupported sensitive disclosure payload.")
            result = replace(
                data,
                content=tuple(
                    replace(block, uri=redact_url(block.uri)) if type(block) is ExternalResourceLink
                    else replace(block, text=redact_url(block.text))
                    if type(block) is ExternalText and not any(char.isspace() for char in block.text)
                    else block
                    for block in data.content
                ),
                structured_content=self._structured(data.structured_content),
            )
        if result == data:
            return PassResult(PassAction.PASS)
        return PassResult(PassAction.MODIFY, result, records=(_RECORD,))
