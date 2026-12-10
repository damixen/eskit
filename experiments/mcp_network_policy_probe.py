"""Synthetic protocol limits, HTTP observation gaps, and disclosure probe."""
from contextlib import redirect_stderr, redirect_stdout
import gzip
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx2
from pytest import MonkeyPatch

from eskit.clients import mcp_protocol
from eskit.data_policy import DisclosureDestination, PolicyProfile, PolicyRegistry
from eskit.events.bus import EventBus
from eskit.processing import PassAction, PassResult
from eskit.tests.test_mcp_controlled_invocation import ID
from experiments.mcp_protocol_probe import ProtocolWire
from eskit.cli import build_parser

CANARY = "SYNTHETIC_CREDENTIAL_0070"


class Body(httpx2.AsyncByteStream):
    def __init__(self, content):
        self.content = content
        self.reads = 0
        self.closed = False

    async def __aiter__(self):
        self.reads += 1
        middle = len(self.content) // 2
        yield self.content[:middle]
        yield self.content[middle:]

    async def aclose(self):
        self.closed = True


class Wire(ProtocolWire):
    def __init__(self, kind):
        super().__init__(True, False, "standard")
        self.kind = kind
        self.body = None

    async def respond(self, request):
        response = await super().respond(request)
        if (request.method == "POST"
                and json.loads(request.content).get("method") == "tools/call"):
            if self.kind == "gzip":
                self.body = Body(gzip.compress(response.content))
                return httpx2.Response(200, headers={"content-type": "application/json", "content-encoding": "gzip",
                   "set-cookie": CANARY, "x-request-id": "fixture-request"}, stream=self.body)
            if self.kind == "html":
                self.body = Body(f"<html>{CANARY}</html>".encode())
                return httpx2.Response(502, headers={"content-type": "text/html", "set-cookie": CANARY,
                   "x-request-id": "fixture-request"}, stream=self.body)
        return response


def limits():
    budget = mcp_protocol.ProtocolBudget()
    capture = mcp_protocol.ProtocolCapture(budget, None)
    prefix = b'{"jsonrpc":"2.0","id":1,"result":"'
    suffix = b'"}'
    exact = prefix + b"x" * (mcp_protocol.MAX_MESSAGE_BYTES - len(prefix) - len(suffix)) + suffix
    capture.message(exact)
    capture.message(exact + b" ")
    rows, omitted = capture.drain(True)
    return {"case": "limits", "message_bytes": mcp_protocol.MAX_MESSAGE_BYTES,
            "queued_records": mcp_protocol._MAX_RECORDS, "queue_bytes": mcp_protocol._MAX_QUEUED_BYTES,
            "session_bytes": mcp_protocol._MAX_TRACE_BYTES,
            "exact_record_count": len(rows), "one_byte_over_omissions": omitted}


def probe(kind, *, tracing, restrictive=False):
    wire = Wire(kind)
    bus = EventBus()
    internal_seen = []
    bus.subscribe(lambda event: internal_seen.append(CANARY in json.dumps(event.data, default=str)))
    out, err = StringIO(), StringIO()
    with TemporaryDirectory() as root:
        trace = Path(root) / "trace.jsonl"
        config = Path(root) / "config.json"
        server = {"url": f"https://fixture.invalid/mcp?api_key={CANARY}", "context": "fixture",
                  "description": "Fixture", "pre_confirmed": ["echo"]}
        registry = None
        if restrictive:
            def redact(data):
                if type(data) is dict and "server_url" in data:
                    return PassResult(PassAction.MODIFY, {**data, "server_url": "[REDACTED]"})
                return PassResult(PassAction.PASS)

            profile = PolicyProfile("fixture", (SimpleNamespace(process=redact),),
                                    frozenset({DisclosureDestination.TRACE, DisclosureDestination.CLI_RESULT}))
            registry = PolicyRegistry((profile,))
            server["data_policy"] = profile.name
        config.write_text(json.dumps({"mcp_servers": {ID: server}}))
        args = build_parser().parse_args([
            "mcp", "call", ID, "echo", "--config", str(config), "--args", '{"value":"fixture"}', "--json",
            *(["--trace", "--trace-protocol", "--trace-path", str(trace)] if tracing else []),
        ])
        with MonkeyPatch.context() as patch, wire.manager(patch), redirect_stdout(out), redirect_stderr(err):
            code = args.function(args, bus=bus, policy_registry=registry)
        trace_text = trace.read_text() if trace.exists() else ""
        rows = [json.loads(line) for line in trace_text.splitlines()]
        payload = json.loads(out.getvalue())
        return {"case": kind, "trace": tracing, "restrictive": restrictive, "exit": int(code),
                "execution": payload["execution"]["status"], "reason": payload["execution"]["reason"],
                "calls": len(wire.calls), "permitted": payload["execution"]["permitted_requests"],
                "body_iterations": wire.body.reads if wire.body else None,
                "body_closed": wire.body.closed if wire.body else None,
                "trace_omissions": [row["data"].get("reasons") for row in rows
                                    if row["type"] == "mcp.protocol.capture_omitted"],
                "trace_contains_canary": CANARY in trace_text, "raw_observer_contains_canary": any(internal_seen),
                "stdout_contains_canary": CANARY in out.getvalue(), "stderr_contains_canary": CANARY in err.getvalue(),
                "http_headers_captured": "x-request-id" in trace_text or "set-cookie" in trace_text}


if __name__ == "__main__":
    print(json.dumps(limits()), flush=True)
    for kind, tracing, restrictive in [
        ("gzip", False, False), ("gzip", True, False), ("html", False, False), ("html", True, False),
        ("normal", True, False), ("normal", True, True),
    ]:
        print(json.dumps(probe(kind, tracing=tracing, restrictive=restrictive)), flush=True)
