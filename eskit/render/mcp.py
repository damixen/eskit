"""Presentation for native MCP commands, isolated from result processing."""

import json
import sys
import unicodedata
from dataclasses import asdict

from eskit.ai.external_result import ExternalResourceLink, ExternalText
from eskit.render.generic import render_heading


def terminal_text(text: str, *, multiline: bool = False) -> str:
    return "".join(
        char if (multiline and char == "\n") or unicodedata.category(char) not in
        {"Cc", "Cf", "Cs", "Zl", "Zp"}
        else json.dumps(char, ensure_ascii=True)[1:-1]
        for char in text
    )


def _scalar(value) -> bool:
    return value is None or isinstance(value, (str, bool, int, float))


def _cell(value) -> str:
    return terminal_text(value) if isinstance(value, str) else json.dumps(value, ensure_ascii=True)


def _table(headers, rows) -> None:
    header = tuple(terminal_text(label) for label in headers)
    cells = [tuple(_cell(value) for value in row) for row in rows]
    widths = [max(map(len, column)) for column in zip(header, *cells)]
    for row in (header, tuple("-" * width for width in widths), *cells):
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def _columns(value):
    if not isinstance(value, list) or not value or not isinstance(value[0], dict) or not value[0]:
        return None
    fields = list(value[0])
    if all(
        isinstance(row, dict) and row.keys() == value[0].keys()
        and all(_scalar(item) for item in row.values())
        for row in value
    ):
        return fields
    return None


def render_data(value) -> None:
    if isinstance(value, dict) and value and all(_scalar(item) for item in value.values()):
        _table(("Field", "Value"), value.items())
        return
    if isinstance(value, dict) and len(value) == 1:
        # MCP structured content is an object. Support a named collection of rows.
        label, rows = next(iter(value.items()))
        if _columns(rows):
            print(terminal_text(label))
            value = rows
    fields = _columns(value)
    if fields:
        _table(fields, ([row[field] for field in fields] for row in value))
    else:
        print(json.dumps(value, indent=2, ensure_ascii=True, allow_nan=False))


def render_cli_outcome(status: str, data, *, as_json: bool, diagnostic: str | None = None) -> None:
    if as_json:
        print(json.dumps(_json_payload(data), ensure_ascii=True, allow_nan=False))
    else:
        if "execution" in data:
            execution = data["execution"]
            label = execution["status"]
            if execution["reason"]:
                label = f"{label} ({execution['reason']})"
            print(f"MCP execution {terminal_text(label)}")
            processed = data["processing"]
            if processed and processed["result"] is not None:
                if transformation := processed.get("transformation"):
                    render_heading("Transformation")
                    schema = transformation["schema_preserved"]
                    if schema is True:
                        print("Source schema: conforms")
                    elif schema is False:
                        print("Source schema: does not conform")
                    else:
                        print("Source schema: not established or not applicable")
                    for record in transformation["records"]:
                        print(f"{record['operation']} ({record['reason']})")
                    if not transformation["records"]:
                        print("Modified by data policy.")
                render_external_result(processed["result"])
        elif status == "success":
            render_data(data["data"])
    if not as_json:
        if diagnostic:
            print(terminal_text(diagnostic), file=sys.stderr)
        external = data.get("execution", {}).get("external_error")
        if external is not None:
            render_heading("External Tool Error", file=sys.stderr)
            print(f"Code:    {external['code']}", file=sys.stderr)
            print(f"Message: {terminal_text(external['message'])}", file=sys.stderr)


def render_response_diagnostic(diagnostic, external_error) -> None:
    detail = {
        "http_status": diagnostic.http_status,
        "sdk_exception": diagnostic.sdk_exception,
        "body": diagnostic.body_note,
    }
    if external_error is not None:
        detail["error"] = {"code": external_error.code, "message": external_error.message}
    if diagnostic.required_capabilities:
        detail["required_capabilities"] = diagnostic.required_capabilities
    print("MCP response debug " + json.dumps(detail, ensure_ascii=True), file=sys.stderr)


def render_external_result(result) -> None:
    render_heading("External Tool Result")
    previous_link = False
    for block in result.content:
        if isinstance(block, ExternalText):
            if previous_link:
                print()
            print(terminal_text(block.text, multiline=True))
        elif isinstance(block, ExternalResourceLink):
            if not previous_link:
                render_heading("Resource Links")
            else:
                print()
            print(f"Name:        {terminal_text(block.name)}")
            print(f"URI:         {terminal_text(block.uri)}")
            if block.description is not None:
                print(f"Description: {terminal_text(block.description)}")
        previous_link = isinstance(block, ExternalResourceLink)
    if result.structured_content is not None:
        render_data(result.structured_content)


def _json_payload(data):
    """Convert accepted normalized content only; never serialize execution internals."""
    if "execution" in data and data["processing"] and data["processing"]["result"] is not None:
        processed = data["processing"]
        return {**data, "processing": {**processed, "result": asdict(processed["result"])}}
    return data
