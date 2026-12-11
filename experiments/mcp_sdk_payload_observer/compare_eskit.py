"""Compare the 0089 callback with ESKit's existing synthetic HTTP observation."""

import argparse
from collections import Counter
import inspect
import json
import logging
from pathlib import Path
from threading import get_ident

import httpx2
from pytest import MonkeyPatch

from eskit.clients import mcp_client
from eskit.clients.mcp_protocol import MAX_MESSAGE_BYTES, ProtocolBudget, ProtocolCapture
from experiments import mcp_sdk_stream_probe as fixtures


class ComparisonSink:
    """Independent capture budgets, with no EventBus or trace subscriber."""

    def __init__(self):
        self.capture = ProtocolCapture(ProtocolBudget(), call_id=None)

    def observe(self, payload, context):
        if len(payload) > MAX_MESSAGE_BYTES:
            self.capture.omit("oversized")
            return
        if isinstance(payload, str):
            try:
                payload = payload.encode("utf-8")
            except UnicodeError:
                self.capture.omit("invalid_json")
                return
        channel = "post" if context.channel == "post" else "session_stream"
        self.capture.message(payload, channel=channel, status=context.http_status,
                             request_id=context.initiating_request_id)


class ComparisonWire(fixtures.Wire):
    async def respond(self, request):
        response = await super().respond(request)
        message = json.loads(request.content) if request.content else {}
        if message.get("method") != "tools/call":
            return response
        if self.probe_case == "partial_sse":
            response = httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                      stream=fixtures.Body(b'data: {"jsonrpc":"2.0"'))
        if self.probe_case == "unsupported":
            response = httpx2.Response(200, headers={"content-type": "text/plain"},
                                      stream=fixtures.Body(b"fixture"))
        return response


def without_times(value):
    if isinstance(value, dict):
        return {key: without_times(item) for key, item in value.items()
                if key not in {"observed_at", "timestamp", "duration_ms"}}
    if isinstance(value, list):
        return [without_times(item) for item in value]
    return value


def run(mode):
    original = mcp_client.streamable_http_client
    supported = "inbound_payload_observer" in inspect.signature(original).parameters
    assert supported == (mode != "stock")
    cases = [
        (True, False, "standard", False),
        (True, False, "gzip_json", False),
        (True, True, "gzip_sse", True),
        (True, False, "extra_fields", False),
        (True, False, "error_null_id", False),
        (True, False, "invalid_json", False),
        (True, False, "partial_sse", False),
        (True, False, "unsupported", False),
        (True, False, "guard_rejection", False),
        (True, False, "retry", False),
        (True, True, "interrupt", True),
        (False, True, "reuse", True),
        (False, True, "server_request", False),
    ]
    for modern, streaming, case, notifications in cases:
        sink = ComparisonSink()
        observer_threads = set()

        def observer(payload, context):
            observer_threads.add(get_ident())
            sink.observe(payload, context)

        def transport(*args, **kwargs):
            if mode == "enabled":
                kwargs["inbound_payload_observer"] = observer
            return original(*args, **kwargs)

        with MonkeyPatch.context() as patch:
            patch.setattr(fixtures, "Wire", ComparisonWire)
            patch.setattr(mcp_client, "streamable_http_client", transport)
            result = fixtures.probe(modern, streaming, case, tapped=False, notifications=notifications)
        rows, omissions = sink.capture.drain(True)
        assert bool(rows or omissions) == (mode == "enabled")
        assert all(event["on_owner"] for event in result["http_events"])
        print(json.dumps(without_times({
            "mode": mode, **result, "callback_rows": rows, "callback_omissions": omissions,
            "callback_off_owner": bool(observer_threads) and get_ident() not in observer_threads,
        })), flush=True)

    # With tracing off the harness also leaves the enabled SDK callback unregistered.
    result = fixtures.probe(True, False, "standard", tapped=False, http_capture=False)
    assert not any(event["kind"].startswith("mcp.protocol.") for event in result["http_events"])
    print(json.dumps(without_times({"mode": mode, **result, "case": "observation_off"})), flush=True)


def verify(directory):
    runs = {}
    for mode in ("stock", "disabled", "enabled"):
        path = directory / f"{mode}.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        runs[mode] = {row["case"]: row for row in rows}
        assert len(runs[mode]) == len(rows)
    stock = runs["stock"]
    assert all(run.keys() == stock.keys() for run in runs.values())
    reordered = set()
    for case, baseline in stock.items():
        for mode in ("disabled", "enabled"):
            observed = runs[mode][case]
            for key in ("outcomes", "dispatch", "clients_closed", "streams_closed", "gzip_streams"):
                assert observed[key] == baseline[key], (case, mode, key)
            before = comparable_events(baseline)
            after = comparable_events(observed)
            if before != after:
                # The legacy GET stream and initialized POST can publish around
                # connection completion in either order. Preserve every record.
                assert case in {"reuse", "server_request"}
                assert Counter(before) == Counter(after), (case, mode, "events")
                reordered.add(case)
    print(f"{len(stock)} cases compared in three modes")
    print(f"Legacy scheduling order differed in: {', '.join(sorted(reordered))}")


def comparable_events(row):
    connection_ids = {}
    events = []
    for event in row["http_events"]:
        data = event["data"].copy()
        connection = data.get("connection_id")
        if connection is not None:
            data["connection_id"] = connection_ids.setdefault(connection, len(connection_ids))
        events.append(json.dumps({**event, "data": data}, sort_keys=True))
    return events


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("stock", "disabled", "enabled", "verify"))
    parser.add_argument("--results", type=Path)
    options = parser.parse_args()
    if options.mode == "verify":
        if options.results is None:
            parser.error("verify requires --results")
        verify(options.results)
    else:
        run(options.mode)
