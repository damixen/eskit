import json
from pathlib import Path
import subprocess
import sys

import pytest

from eskit.exit_code import ExitCode


_ENTRY = Path(__file__).resolve().parents[2] / "eskit.py"


def run_cli(tmp_path, *args, setup=None):
    if setup is None:
        command = [sys.executable, str(_ENTRY), *args]
    else:
        bootstrap = f"import sys\nsys.path.insert(0, {str(_ENTRY.parent)!r})\n"
        command = [sys.executable, "-c", bootstrap + setup, str(_ENTRY), *args]
    return subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=15)


@pytest.mark.parametrize("command", ["describe", "ai"])
@pytest.mark.parametrize(
    ("result", "status"), [("SUCCESS", ExitCode.SUCCESS), ("INTERNAL_ERROR", ExitCode.FAILURE),
                           ("CANCELED", ExitCode.CANCELED)],
)
def test_process_exit_status_is_independent_of_rendering(tmp_path, command, result, status):
    setup = f"""
import argparse
import runpy
import sys
from eskit.result import Result, ResultCode

parse = argparse.ArgumentParser.parse_args
def parse_args(self, *args, **kwargs):
    parsed = parse(self, *args, **kwargs)
    parsed.function = lambda _: Result(ResultCode.{result}, message="fixture", value="fixture")
    return parsed
argparse.ArgumentParser.parse_args = parse_args
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    args = [command, "question"] if command == "ai" else [command, "--verbose"]
    process = run_cli(tmp_path, *args, setup=setup)
    assert process.returncode == status, process.stderr
    assert not process.stderr
    if command == "ai":
        assert process.stdout == ""
    elif status == ExitCode.CANCELED:
        assert "Canceled." in process.stdout
    else:
        assert "fixture" in process.stdout


@pytest.mark.parametrize("args", [(), ("--version",)])
def test_root_command_exits_successfully(tmp_path, args):
    process = run_cli(tmp_path, *args)
    assert process.returncode == ExitCode.SUCCESS, process.stderr
    assert process.stdout.strip()


def test_output_only_ai_exits_successfully(tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}")
    process = run_cli(
        tmp_path, "ai", "", "--config", str(config), "--host", "test",
        "--contexts", "cat", "--output-command-json", "ir.json",
    )
    assert process.returncode == ExitCode.SUCCESS, process.stderr
    assert process.stdout == ""
    assert (tmp_path / "tools.json").exists()
    assert (tmp_path / "ir.json").exists()


@pytest.mark.parametrize(
    ("failure", "reason", "attempts"),
    [
        ("missing", "missing_credential", 0),
        ("auth", "authentication_rejected", 1),
        ("unreachable", "connection_unavailable", 2),
    ],
)
def test_mcp_startup_errors_propagate_and_match_trace(tmp_path, failure, reason, attempts):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"mcp_servers": {"test": {
        "context": "telemetry", "description": "Telemetry fixture.",
        "url": "https://example.invalid/private-endpoint",
        "headers": {"Authorization": "Bearer ${ESKIT_TEST_0016_TOKEN}"},
    }}}))
    setup = f"""
import errno
import os
import runpy
import sys
import httpx2
from eskit.ai import helper
from eskit.clients import mcp_client

def unexpected_model(**kwargs):
    raise AssertionError("A startup failure reached the model.")
helper.run_agent = unexpected_model
failure = {failure!r}
if failure == "missing":
    os.environ.pop("ESKIT_TEST_0016_TOKEN", None)
else:
    os.environ["ESKIT_TEST_0016_TOKEN"] = "fixture-secret-token"

def respond(request):
    if failure == "missing":
        raise AssertionError("Missing credentials reached the transport.")
    if failure == "auth":
        return httpx2.Response(401, text="private-response-body")
    raise httpx2.ConnectError("raw-transport-message") from ConnectionRefusedError(
        errno.ECONNREFUSED, "raw-transport-details"
    )

client = httpx2.AsyncClient
httpx2.AsyncClient = lambda **kwargs: client(transport=httpx2.MockTransport(respond), **kwargs)
mcp_client.sleep = lambda _: None
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    process = run_cli(
        tmp_path, "ai", "question", "--config", str(config), "--host", "test",
        "--mcp-contexts", "telemetry", "--trace", "--trace-path", "trace.jsonl",
        "--output-command-json", "ir.json", setup=setup,
    )
    assert process.returncode == ExitCode.FAILURE, process.stderr
    assert not (tmp_path / "ir.json").exists()
    assert not (tmp_path / "tools.json").exists()
    trace = (tmp_path / "trace.jsonl").read_text()
    events = [json.loads(line) for line in trace.splitlines()]
    completed = [
        event["data"] for event in events if event["type"] == "mcp.connection_completed"
    ]
    assert [(item["outcome"], item["reason"], item["attempts"]) for item in completed] == (
        [("failed", reason, attempts)] if attempts else []
    )
    retries = [event["data"] for event in events if event["type"] == "mcp.connection_retry"]
    assert [(item["failed_attempt"], item["reason"]) for item in retries] == (
        [(1, reason)] if attempts == 2 else []
    )
    assert sum(event["type"] == "ai.context_activation_started" for event in events) == 1
    assert not any(event["type"] == "ai.run_started" for event in events)

    output = process.stdout + process.stderr
    if failure == "missing":
        assert "requires environment variable" in output
    else:
        assert f"(reason: {reason})" in output
    activation = next(event for event in events if event["type"] == "ai.context_activation_completed")
    assert activation["data"]["details"]["reason"] == reason
    discovery = next(event for event in events if event["type"] == "mcp.tool_discovery_started")
    assert discovery["data"]["server_url"] == "https://example.invalid/private-endpoint"
    for sensitive in (
        "fixture-secret-token", "private-response-body",
        "raw-transport-message", "raw-transport-details", "Authorization",
    ):
        assert sensitive not in output + trace
