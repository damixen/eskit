"""Opt-in ESKit CLI checks against official Everything 2.4.1 on Linux loopback."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import pty
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from jsonschema import Draft202012Validator
from mcp.shared.inbound import encode_header_value


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "@modelcontextprotocol/server-everything"
VERSION = "2.4.1"
PORT = 30131
SAFE_TOOLS = {
    "echo", "get-sum", "get-structured-content", "get-header-params", "get-annotated-message",
    "get-resource-links", "get-resource-reference", "get-tiny-image",
    "trigger-long-running-operation", "trigger-elicitation-request", "trigger-sampling-request",
}
EXCLUDED = ["get-env", "gzip-file-as-resource"]


def _listeners(pid=None):
    sockets = None
    if pid is not None:
        try:
            sockets = {
                os.readlink(fd)[8:-1] for fd in Path(f"/proc/{pid}/fd").iterdir()
                if os.readlink(fd).startswith("socket:[")
            }
        except FileNotFoundError:
            return []
    rows = []
    for table in ("tcp", "tcp6"):
        for line in Path("/proc/net", table).read_text().splitlines()[1:]:
            parts = line.split()
            if parts[3] != "0A" or (sockets is not None and parts[9] not in sockets):
                continue
            address, port = parts[1].rsplit(":", 1)
            rows.append((table, address, int(port, 16), parts[9]))
    return rows


def _stop(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)
        except ProcessLookupError:
            process.wait(timeout=2)


def _environment(work, node):
    return {
        "HOME": str(work), "TMPDIR": str(work),
        "PATH": f"{Path(node).parent}:{os.defpath}",
        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
    }


@contextmanager
def everything(package_dir, work, port):
    node = shutil.which("node")
    manifest_path = package_dir / "node_modules" / PACKAGE / "package.json"
    if node is None or not manifest_path.is_file():
        raise RuntimeError("Install the pinned package and make Node available first.")
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("name") != PACKAGE or manifest.get("version") != VERSION:
        raise RuntimeError("The installed Everything package does not match the pin.")
    if any(port == entry[2] for entry in _listeners()):
        raise RuntimeError("The requested port is already in use. No process was stopped.")
    entry = manifest_path.parent / manifest["bin"]["mcp-server-everything"]
    env = _environment(work, node)
    process = subprocess.Popen(
        [node, str(entry), "streamableHttp"], cwd=work,
        env={**env, "HOST": "127.0.0.1", "PORT": str(port)},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    owned = []
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Everything exited at startup with status {process.returncode}.")
            owned = [item for item in _listeners(process.pid) if item[2] == port]
            if owned:
                if len(owned) != 1 or owned[0][:3] != ("tcp", "0100007F", port):
                    raise RuntimeError("The owned listener did not bind exclusively to IPv4 loopback.")
                yield env, owned[0]
                return
            time.sleep(0.05)
        raise RuntimeError("Everything did not bind the verified loopback endpoint within 15 seconds.")
    finally:
        _stop(process)
        if owned and any(row[3] == owned[0][3] for row in _listeners()):
            raise RuntimeError("The owned listener remained after cleanup.")


class Harness:
    def __init__(self, directory, env, port, report):
        self.directory = directory
        self.env = env
        self.port = port
        self.report = report
        self.deadline = time.monotonic() + 180
        self.catalog = set()
        self.contracts = {}
        self.failures = 0

    def record(self, case, classification, **fields):
        self.failures += classification == "Unexpected failure"
        print(json.dumps({"case": case, "classification": classification, **fields},
                         ensure_ascii=True), file=self.report, flush=True)

    def config(self, name="strict", **settings):
        path = self.directory / f"{name}.json"
        path.write_text(json.dumps({"mcp_servers": {"everything": {
            "url": f"http://127.0.0.1:{self.port}/mcp", "context": "everything",
            "description": "Isolated Everything reference server fixture.",
            "policy": "strict", "filter": {"include": sorted(SAFE_TOOLS), "exclude": EXCLUDED},
            **settings,
        }}}))
        return path

    def cli(self, args, *, config, answer=None, human=False, budget=12):
        command = [sys.executable, str(ROOT / "eskit.py"), "mcp", *args, "--config", str(config)]
        if not human:
            command += ["--json"]
        start = time.monotonic()
        limit = min(start + budget, self.deadline)
        def remaining():
            return max(0.001, limit - time.monotonic())

        master = slave = None
        process = None
        prefix = b""
        try:
            if answer is not None:
                master, slave = pty.openpty()
            process = subprocess.Popen(
                command, cwd=self.directory, env=self.env,
                stdin=slave if slave is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            )
            if slave is not None:
                os.close(slave)
                slave = None
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stderr, selectors.EVENT_READ)
                    while b"[y/N]" not in prefix and b"to confirm execution:" not in prefix:
                        if not selector.select(remaining()):
                            break
                        piece = os.read(process.stderr.fileno(), 4096)
                        if not piece:
                            break
                        prefix += piece
                        if len(prefix) > 16384:
                            break
                if b"[y/N]" in prefix or b"to confirm execution:" in prefix:
                    os.write(master, answer.encode() + b"\n")
            out, err = process.communicate(timeout=remaining())
        except subprocess.TimeoutExpired:
            return {"exit_code": None, "harness_timeout": True, "elapsed_ms": round((time.monotonic()-start)*1000)}, None, ""
        finally:
            if process is not None:
                _stop(process)
            for fd in (master, slave):
                if fd is not None:
                    os.close(fd)
        observation = {
            "exit_code": process.returncode, "elapsed_ms": round((time.monotonic()-start)*1000),
            "prompt_on_stderr": b"[y/N]" in prefix + err or b"to confirm execution:" in prefix + err,
            "prompt_on_stdout": b"[y/N]" in out or b"to confirm execution:" in out,
            "stdout_bytes": len(out),
        }
        if human:
            return observation, None, out.decode("utf-8", "replace")
        try:
            payload = json.loads(out)
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            observation["stdout_json"] = False
            return observation, None, ""
        observation["stdout_json"] = True
        invocation = payload.get("execution") or {}
        processing = payload.get("processing") or {}
        for key in ("status", "reason", "invocation_attempts", "permitted_requests"):
            observation[f"execution_{key}"] = invocation.get(key)
        observation["processing_status"] = processing.get("status")
        observation["processing_reason"] = processing.get("reason")
        observation["reason"] = payload.get("reason")
        observation["accepted_result_present"] = processing.get("result") is not None
        return observation, payload, ""

    def case(self, key, args, check, *, config, expected="Supported", answer=None, human=False, budget=12):
        observation, payload, output = self.cli(args, config=config, answer=answer, human=human, budget=budget)
        ok = (human or observation.get("stdout_json")) and check(observation, payload or {}, output)
        scrubbed = [part if not part.startswith("{") else "<synthetic JSON>" for part in args]
        command = ["eskit", "mcp", *scrubbed, "--config", config.name]
        if not human:
            command.append("--json")
        self.record(key, expected if ok else "Unexpected failure", command=command, **observation)
        return payload or {}

    def schema(self, tool):
        if tool not in self.catalog:
            return None
        if tool not in self.contracts:
            payload = self.case(f"show:{tool}", ["show", "everything", tool],
                                lambda o, p, _: o["exit_code"] == 0 and p.get("data", {}).get("name") == tool,
                                config=self.strict)
            self.contracts[tool] = payload.get("data", {}).get("input_schema")
        return self.contracts[tool]

    def call(self, key, tool, args, check, *, config=None, invalid=False, **options):
        schema = self.schema(tool)
        if schema is None:
            self.record(key, "Not exercised", reason="Tool or registered input contract unavailable.")
            return {}
        valid = Draft202012Validator(schema).is_valid(args)
        if valid == invalid:
            self.record(key, "Not exercised", reason="Fixture arguments do not match the discovered input contract.")
            return {}
        return self.case(
            key, ["call", "everything", tool, "--args", json.dumps(args)], check,
            config=config or self.preconfirmed, **options,
        )

    def run(self):
        self.strict = self.config()
        self.preconfirmed = self.config("automated", pre_confirmed=sorted(SAFE_TOOLS))
        status = self.case("status", ["status", "everything"], lambda o, p, _: o["exit_code"] == 0 and
                           p.get("data", {}).get("connected") is True and p["data"].get("protocol_version"),
                           config=self.strict)
        protocol = status.get("data", {}).get("protocol_version")
        self.record("negotiated_protocol", "Supported" if protocol else "Not exercised", protocol=protocol)
        tools = self.case("tools", ["tools", "everything"], lambda o, p, _: o["exit_code"] == 0 and
                          "echo" in tool_names(p) and not tool_names(p).intersection(EXCLUDED), config=self.strict)
        self.catalog = tool_names(tools)
        self.record("selected_catalog", "Supported" if self.catalog else "Not exercised", tools=sorted(self.catalog))
        filtered = self.config("filtered", filter={"include": ["echo", "get-sum", "get-env"],
                                                  "exclude": ["get-env"]}, max_tools=1)
        self.case("filter_and_cap", ["tools", "everything"], lambda o, p, _: o["exit_code"] == 0 and
                  len(tool_names(p)) == 1 and tool_names(p) <= {"echo", "get-sum"}, config=filtered)
        if "echo" in self.catalog:
            # The only permitted invocation in this fixture is echo. Calling a known
            # safe but excluded tool exercises selection without invoking get-env.
            excluded = self.config("excluded", filter={"include": ["get-sum", "echo"], "exclude": ["echo", *EXCLUDED]})
            self.case("excluded_tool", ["call", "everything", "echo", "--args", '{}'],
                      lambda o, p, _: o["exit_code"] == 1 and p.get("reason") == "tool_not_registered",
                      config=excluded, expected="Correctly rejected")
        self.call("echo", "echo", {"message": "localhost fixture"},
                  lambda o, p, text: accepted(o, p, text) and "Echo: localhost fixture" in text_blocks(p))
        self.call("arithmetic", "get-sum", {"a": 2, "b": 3},
                  lambda o, p, text: accepted(o, p, text) and "The sum of 2 and 3 is 5." in text_blocks(p))
        self.call("invalid_arguments", "echo", {"message": 42},
                  lambda o, p, _: o["exit_code"] == 1 and o["execution_status"] == "invalid_arguments" and
                  o["execution_permitted_requests"] == 0 and not o["prompt_on_stderr"],
                  config=self.strict, invalid=True, expected="Correctly rejected")
        self.call("structured_json", "get-structured-content", {"location": "Chicago"},
                  lambda o, p, text: accepted(o, p, text) and
                  isinstance(result(p).get("structured_content"), dict))
        self.call("structured_human", "get-structured-content", {"location": "Chicago"},
                  lambda o, p, text: o["exit_code"] == 0 and "temperature" in text.lower(), human=True)
        if protocol == "2026-07-28":
            self.call("parameter_header", "get-header-params", {"region": "café"},
                      lambda o, p, text: accepted(o, p, text) and
                      result(p)["structured_content"]["region"] == "café" and
                      result(p)["structured_content"]["regionHeader"] == encode_header_value("café"))
        else:
            self.record("parameter_header", "Not exercised", reason="Modern protocol not negotiated.")
        self.call("annotated_text", "get-annotated-message", {"messageType": "success", "includeImage": False},
                  lambda o, p, text: accepted(o, p, text) and
                  all("annotations" not in b for b in result(p).get("content", [])))
        self.call("resource_links", "get-resource-links", {"count": 2},
                  lambda o, p, text: accepted(o, p, text) and
                  sum(b.get("type") == "resource_link" for b in result(p).get("content", [])) == 2)
        for key, tool, arguments in (
            ("unsupported_image", "get-tiny-image", {}),
            ("unsupported_embedded_resource", "get-resource-reference", {"resourceType": "Text", "resourceId": 2}),
        ):
            self.call(key, tool, arguments, lambda o, p, _: o["exit_code"] == 1 and
                      o["processing_status"] == "blocked" and
                      o["processing_reason"] == "unsupported_content_type" and not o["accepted_result_present"],
                      expected="Correctly rejected")
        self.record("unsupported_audio", "Not exercised", reason="No audio fixture in the verified allowlist.")
        self.call("long_operation", "trigger-long-running-operation", {"duration": 1, "steps": 2}, accepted)
        self.call("timeout", "trigger-long-running-operation", {"duration": 32, "steps": 1},
                  lambda o, p, _: o["exit_code"] == 1 and o["execution_status"] == "invocation_failed" and
                  o["execution_permitted_requests"] == 1 and not o["accepted_result_present"],
                  expected="Correctly rejected", budget=40)
        self.call("remote_error", "get-resource-reference", {"resourceType": "Text", "resourceId": 0},
                  lambda o, p, _: o["exit_code"] == 1 and o["execution_status"] == "remote_error" and
                  o["processing_status"] == "accepted" and result(p).get("is_error") is True)

        for capability, tool, args in (
            ("elicitation", "trigger-elicitation-request", {}),
            ("sampling", "trigger-sampling-request", {"prompt": "Fixture", "maxTokens": 8}),
        ):
            self.call(capability, tool, args, lambda o, p, _: o["exit_code"] == 1 and
                      o["execution_status"] in {"response_rejected", "invocation_failed", "remote_error"} and
                      o["execution_permitted_requests"] == 1 and not o["prompt_on_stderr"],
                      expected="Correctly rejected")
        for key, answer, code in (("strict_approve", "yes", 0), ("strict_decline", "no", 2),
                                  ("strict_noninteractive", None, 2)):
            self.call(key, "echo", {"message": "approval fixture"},
                      lambda o, p, _: o["exit_code"] == code and not o["prompt_on_stdout"] and
                      o["prompt_on_stderr"] == (answer is not None) and
                      o["execution_permitted_requests"] == (1 if code == 0 else 0),
                      config=self.strict, answer=answer,
                      expected="Supported" if code == 0 else "Correctly rejected")


def tool_names(payload):
    return {tool["name"] for tool in payload.get("data", [])}


def result(payload):
    return (payload.get("processing") or {}).get("result") or {}


def text_blocks(payload):
    return [block["text"] for block in result(payload).get("content", []) if block.get("type") == "text"]


def accepted(observation, payload, _):
    return (observation["exit_code"] == 0 and observation["execution_status"] == "success"
            and observation["processing_status"] == "accepted" and observation["execution_permitted_requests"] == 1)


def _terminate(_signum, _frame):
    # The server and CLI children have separate process groups. Unwind their
    # context managers on SIGTERM as well as on interactive interruption.
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, _terminate)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-dir", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--serve", action="store_true", help="Foreground manual playground; stop with Ctrl+C.")
    args = parser.parse_args()
    if args.output is None and not args.serve:
        parser.error("--output is required for an automated run")
    package_dir = args.package_dir.resolve()
    with tempfile.TemporaryDirectory(prefix="eskit-everything-live-") as directory:
        work = Path(directory)
        if args.serve:
            with everything(package_dir, work, args.port) as (env, _):
                harness = Harness(work, env, args.port, sys.stdout)
                config = harness.config()
                print(f"Verified listener: http://127.0.0.1:{args.port}/mcp", flush=True)
                print(f"Strict config: {config}", flush=True)
                try:
                    while True:
                        time.sleep(1)
                except KeyboardInterrupt:
                    return 0
        with args.output.open("w", encoding="utf-8") as report:
            try:
                node = shutil.which("node")
                if node is None:
                    raise RuntimeError("Node is unavailable.")
                harness = Harness(work, _environment(work, node), args.port, report)
                harness.case("list_offline", ["list"], lambda o, p, _: o["exit_code"] == 0 and
                             p.get("data") == [{"server": "everything", "enabled": True}],
                             config=harness.config())
                with everything(package_dir, work, args.port) as (_, listener):
                    harness.record("server_listener", "Supported", host="127.0.0.1", port=listener[2], version=VERSION)
                    harness.run()
            except (RuntimeError, OSError) as error:
                print(json.dumps({"case": "harness", "classification": "Unexpected failure",
                                  "reason": str(error)}), file=report, flush=True)
                return 1
            harness.record("owned_listener_cleanup", "Supported", removed=True)
            return int(harness.failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
