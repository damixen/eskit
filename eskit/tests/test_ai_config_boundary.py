import json
from unittest.mock import Mock

import pytest

from eskit.ai.context import ActivationStatus, ContextToolBuilder, NativeContextLoader
from eskit.ai.response import ToolCall
from eskit.ai.tool import ToolDefinition
from eskit.cli import build_parser, describe_parser, execute_command
from eskit.events.ai_cli_listener import AICLIListener
from eskit.events.ai_tracer import AITracer
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter


CANARY = "private-override-path.json"


def test_config_is_human_only_in_parser_and_all_native_contexts():
    parser = build_parser()
    assert parser.parse_args(["ai", "Question", "--config", CANARY]).config == CANARY
    assert parser.parse_args(["cat", "index", "-c", CANARY]).config == CANARY
    assert parser.parse_args(["mcp", "list", "--config", CANARY]).config == CANARY

    raw = describe_parser(parser)
    assert '"config"' not in json.dumps(raw)
    builder = ContextToolBuilder(NativeContextLoader(raw, ["cat"]))
    assert builder.add_context("index").status is ActivationStatus.LOADED
    compiled = builder.get_context()
    assert '"config"' not in json.dumps(compiled.command_ir)
    assert any(tool.name == "index_show" for tool in compiled.provider_tools)
    for tool in compiled.provider_tools:
        assert "config" not in tool.input_schema.get("properties", {})
    cat = next(tool for tool in compiled.provider_tools if tool.name == "cat")
    assert "host" in cat.input_schema.get("properties", {})


@pytest.mark.parametrize("argument", ["config", "--config", "-c", "--conf=" + CANARY, "-c" + CANARY])
def test_explicit_config_override_is_rejected_without_echo(tmp_path, monkeypatch, capsys, argument):
    forbidden = Mock(side_effect=AssertionError("A forged config must stop before argument translation."))
    monkeypatch.setattr("eskit.cli.build_parser", forbidden)
    bus = EventBus()
    trace = tmp_path / "trace.jsonl"
    bus.subscribe(AICLIListener(verbose=True))
    bus.subscribe(AITracer(bus.flow_id, trace))
    result = execute_command(ToolCall("test", "cat", {"kind": "index", argument: CANARY}),
                             [], EventEmitter(bus), None, {}, session_config={"hosts": []})
    response = json.loads(result)
    assert response["code"] == "INVALID_ARGUMENT"
    assert response["message"] == "Configuration is controlled by the AI session."
    forbidden.assert_not_called()
    capture = capsys.readouterr()
    assert CANARY not in result + capture.out + capture.err + trace.read_text()


@pytest.mark.parametrize("tokens", [
    ["--config", CANARY], ["--conf=" + CANARY], ["-c", CANARY], ["-c" + CANARY],
])
def test_config_option_in_translated_cli_tokens_cannot_run(tmp_path, monkeypatch, capsys, tokens):
    monkeypatch.setattr("eskit.ai.tool.to_argparse", lambda *args: ["cat", "index", *tokens])
    forbidden = Mock(side_effect=AssertionError("A translated override must not run the command."))
    monkeypatch.setattr("eskit.core.metadata.get_metadata", forbidden)
    bus = EventBus()
    trace = tmp_path / "trace.jsonl"
    bus.subscribe(AICLIListener(verbose=True))
    bus.subscribe(AITracer(bus.flow_id, trace))
    result = execute_command(ToolCall("test", "cat", {"kind": "index", "fields": tokens}),
                             [ToolDefinition("cat", "", {})], EventEmitter(bus), None, {},
                             session_config={"hosts": []})
    response = json.loads(result)
    assert response["code"] == "INVALID_ARGUMENT"
    assert response["message"] == "Invalid arguments for native AI dispatch."
    forbidden.assert_not_called()
    capture = capsys.readouterr()
    assert CANARY not in result + capture.out + capture.err + trace.read_text()
