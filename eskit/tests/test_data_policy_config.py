import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eskit.ai.context import NATIVE_CONTEXTS
from eskit.ai.response import ToolCall
from eskit.cli import build_parser
from eskit.data_policy import PASSTHROUGH, DisclosureDestination, PolicyProfile, PolicyRegistry, SourceKind, SourceRef
from eskit.error import ConfigError
from eskit.exit_code import ExitCode
from eskit.processing import PassAction, PassResult, TransformationOperation, TransformationReason, TransformationRecord
from eskit.result import Result, ResultCode
from eskit.tests.test_mcp_controlled_invocation import ID, URL, Wire
from eskit.utils.config import data_policy_selections, load_config, parse_mcp_servers


CANARY = "synthetic-private-value"
PROFILE = "fixture_policy"
SERVER = {"context": "telemetry", "description": "Fixture.", "url": URL}
HOST = {"name": ID, "ip": "192.0.2.1", "ssh": {}, "elastic": {}}
REDACTION = TransformationRecord(TransformationOperation.REDACT, TransformationReason.PRIVACY)


def registry(handler, *destinations):
    return PolicyRegistry((PolicyProfile(PROFILE, (SimpleNamespace(process=handler),), frozenset(destinations)),))


def config_file(tmp_path, config, *, name="config.json"):
    path = tmp_path / name
    path.write_text(json.dumps(config))
    return path


def mcp_cli(path, policies, *args):
    parsed = build_parser().parse_args(["mcp", *args, "--config", str(path), "--json"])
    return parsed.function(parsed, policy_registry=policies)


def ai_cli(path, trace, policies, *args):
    parsed = build_parser().parse_args([
        "ai", "Question", "--config", str(path), "--host", ID, "--contexts", "cat",
        "--trace", "--trace-path", str(trace), "--verbose", *args,
    ])
    return parsed.function(parsed, policy_registry=policies)


def test_explicit_selections_and_source_namespaces_survive_load_and_parse(tmp_path):
    policies = registry(lambda data: PassResult(PassAction.PASS), DisclosureDestination.TRACE)
    config = {
        "hosts": [{**HOST, "data_policy": PASSTHROUGH}, {**HOST, "name": "other"}],
        "mcp_servers": {
            ID: {**SERVER, "enabled": False, "data_policy": PROFILE, "headers": {"Authorization": "${TOKEN}"}},
            "second": {**SERVER, "context": "telemetry-2"},
        },
    }
    loaded = load_config(config_file(tmp_path, config), policy_registry=policies)
    assert loaded == config
    assert load_config(config_file(tmp_path, loaded, name="roundtrip.json"), policy_registry=policies) == config
    assert data_policy_selections(loaded, policies) == {
        SourceRef(SourceKind.HOST, ID): PASSTHROUGH,
        SourceRef(SourceKind.MCP_SERVER, ID): PROFILE,
    }
    parsed = parse_mcp_servers(loaded, NATIVE_CONTEXTS, policy_registry=policies)
    assert parsed[ID]["data_policy"] == PROFILE and parsed[ID]["headers"] == {"Authorization": "${TOKEN}"}
    assert "data_policy" not in parsed["second"]
    assert "data_policy" not in loaded["hosts"][1]


@pytest.mark.parametrize("value", [None, "", "  ", 42, {}, CANARY])
@pytest.mark.parametrize("source", [SourceKind.HOST, SourceKind.MCP_SERVER])
def test_invalid_policies_fail_during_local_config_validation(tmp_path, monkeypatch, capsys, source, value):
    config = {"hosts": [{**HOST, "data_policy": value}]} if source is SourceKind.HOST else {
        "mcp_servers": {ID: {**SERVER, "enabled": False, "data_policy": value}},
    }
    path = config_file(tmp_path, config)
    with pytest.raises(ConfigError, match="data_policy") as caught:
        load_config(path)
    assert CANARY not in str(caught.value)
    monkeypatch.setattr(
        "eskit.clients.mcp_client_manager.MCPClientManager",
        Mock(side_effect=AssertionError("No client manager for invalid configuration.")),
    )
    assert mcp_cli(path, None, "list") == ExitCode.FAILURE
    payload = json.loads(capsys.readouterr().out)
    assert payload["reason"] == "invalid_config" and "data_policy" in payload["message"]
    assert CANARY not in payload["message"]


def test_duplicate_host_id_is_rejected_before_local_lookup(tmp_path, monkeypatch):
    path = config_file(tmp_path, {"hosts": [HOST, HOST]})
    monkeypatch.setattr("eskit.cli.get_current_host", Mock(side_effect=AssertionError("Host selection is premature.")))
    args = build_parser().parse_args(["host", "show", "--config", str(path)])
    assert args.function(args).code is ResultCode.INTERNAL_ERROR
    with pytest.raises(ConfigError, match="duplicates another host"):
        load_config(path)


def test_local_host_inspection_preserves_explicit_policy(tmp_path):
    host = {**HOST, "data_policy": PASSTHROUGH}
    path = config_file(tmp_path, {"hosts": [host]})
    args = build_parser().parse_args(["host", "show", "--host", ID, "--config", str(path)])
    result = args.function(args)
    assert result.success and result.value == host
    assert json.loads(path.read_text()) == {"hosts": [host]}


def test_ai_invalid_policy_stops_before_startup(tmp_path, monkeypatch, caplog):
    path = config_file(tmp_path, {"hosts": [{**HOST, "data_policy": CANARY}]})
    trace = tmp_path / "trace.jsonl"
    forbidden = Mock(side_effect=AssertionError("Invalid configuration must stop AI startup."))
    monkeypatch.setattr("eskit.ai.helper.run_agent", forbidden)
    monkeypatch.setattr("eskit.clients.mcp_client_manager.MCPClientManager", forbidden)
    assert ai_cli(path, trace, None).code is ResultCode.INTERNAL_ERROR
    assert "data_policy" in caplog.text and CANARY not in caplog.text
    assert not trace.exists()
    forbidden.assert_not_called()


def test_disabled_server_is_listed_and_call_never_connects(tmp_path, capsys, monkeypatch):
    policies = registry(lambda data: PassResult(PassAction.PASS), DisclosureDestination.CLI_RESULT)
    path = config_file(tmp_path, {"mcp_servers": {ID: {**SERVER, "data_policy": PROFILE, "enabled": False}}})
    forbidden = Mock(side_effect=AssertionError("A disabled server must not be contacted."))
    monkeypatch.setattr("eskit.clients.mcp_client_manager.MCPClientManager", forbidden)
    assert mcp_cli(path, policies, "list") == ExitCode.SUCCESS
    assert json.loads(capsys.readouterr().out)["data"] == [{"server": ID, "enabled": False}]
    assert mcp_cli(path, policies, "call", ID, "echo", "--args", "{}") == ExitCode.FAILURE
    assert json.loads(capsys.readouterr().out)["reason"] == "disabled_server"
    forbidden.assert_not_called()


@pytest.mark.parametrize(("case", "destination", "reason", "expected_calls"), [
    ("success", DisclosureDestination.CLI_RESULT, None, 1),
    ("schema", DisclosureDestination.CLI_RESULT, "output_schema_mismatch", 0),
    ("success", DisclosureDestination.TRACE, "disclosure_unsupported_destination", 0),
])
def test_mcp_cli_uses_configured_policy_after_source_validation(
    tmp_path, capsys, monkeypatch, case, destination, reason, expected_calls,
):
    from dataclasses import replace

    handler = Mock(side_effect=lambda data: PassResult(
        PassAction.MODIFY, replace(data, content=()), records=(REDACTION,),
    ))
    policies = registry(handler, destination)
    path = config_file(tmp_path, {"mcp_servers": {
        ID: {**SERVER, "data_policy": PROFILE, "policy": "strict", "pre_confirmed": ["echo"]},
    }})
    wire = Wire(case=case)
    with wire.manager(monkeypatch):
        status = mcp_cli(path, policies, "call", ID, "echo", "--args", '{"value":"fixture"}')
    payload = json.loads(capsys.readouterr().out)
    assert payload["execution"]["status"] == "success"
    assert payload["execution"]["invocation_attempts"] == payload["execution"]["permitted_requests"] == 1
    assert len(wire.calls) == 1 and handler.call_count == expected_calls
    if reason is None:
        assert status == ExitCode.SUCCESS
        assert payload["processing"]["result"]["content"] == []
        assert payload["processing"]["transformation"]["records"] == [{"operation": "redact", "reason": "privacy"}]
    else:
        assert status == ExitCode.FAILURE
        assert payload["processing"]["reason"] == reason and payload["processing"]["result"] is None


@pytest.mark.parametrize("selection", [{}, {"data_policy": PASSTHROUGH}])
def test_mcp_default_and_explicit_passthrough_keep_existing_output(tmp_path, capsys, monkeypatch, selection):
    path = config_file(tmp_path, {"mcp_servers": {ID: {**SERVER, "pre_confirmed": ["echo"], **selection}}})
    wire = Wire()
    with wire.manager(monkeypatch):
        assert mcp_cli(path, None, "call", ID, "echo", "--args", '{"value":"fixture"}') == ExitCode.SUCCESS
    processing = json.loads(capsys.readouterr().out)["processing"]
    assert set(processing) == {"status", "reason", "message", "result"}
    assert processing["result"]["content"] == [{"type": "text", "text": "fixture"}]


def test_disabled_restrictive_selection_blocks_unknown_and_mixed_ai_events(tmp_path, capsys, monkeypatch):
    def forbidden(*args):
        pytest.fail("Unresolved provenance reached normalization, a policy, or a connection.")

    policies = registry(forbidden, DisclosureDestination.TRACE, DisclosureDestination.CLI_TRANSCRIPT)
    path = config_file(tmp_path, {
        "hosts": [HOST],
        "mcp_servers": {ID: {**SERVER, "data_policy": PROFILE, "enabled": False}},
    })
    trace = tmp_path / "trace.jsonl"

    def fake_agent(*, events, **kwargs):
        events.user_input_requested(CANARY)
        events.tool_result("fixture", CANARY, sources=(
            SourceRef(SourceKind.HOST, ID), SourceRef(SourceKind.MCP_SERVER, ID),
        ))

    monkeypatch.setattr("eskit.ai.helper.run_agent", fake_agent)
    monkeypatch.setattr("eskit.events.disclosure.normalize_payload", forbidden)
    monkeypatch.setattr("eskit.clients.mcp_client_manager.MCPClientManager", forbidden)
    assert ai_cli(path, trace, policies) == ExitCode.SUCCESS
    output = capsys.readouterr()
    assert CANARY not in output.out + output.err + trace.read_text()
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [(item["type"], item["disclosure"]["reason"]) for item in records] == [
        ("ai.context_activation_started", "unresolved_source"),
        ("ai.context_activation_completed", "unresolved_source"),
        ("ai.run_started", "unresolved_source"),
        ("ai.user_input_requested", "unresolved_source"),
        ("ai.tool_result", "unsupported_mixed_sources"),
    ]
    assert all(item["data"] == {} for item in records)


def test_ai_config_uses_registered_mcp_provenance_for_trace(tmp_path, capsys, monkeypatch):
    handler = Mock(side_effect=lambda data: PassResult(
        PassAction.MODIFY, {"outcome": "redacted"}, records=(REDACTION,),
    ))
    policies = registry(handler, DisclosureDestination.TRACE)
    path = config_file(tmp_path, {"hosts": [HOST], "mcp_servers": {ID: {**SERVER, "data_policy": PROFILE}}})
    trace = tmp_path / "trace.jsonl"
    wire = Wire()
    monkeypatch.setattr("eskit.ai.helper.run_agent", Mock())
    with wire.manager(monkeypatch):
        assert ai_cli(path, trace, policies, "--mcp-contexts", "telemetry") == ExitCode.SUCCESS

    records = [json.loads(line) for line in trace.read_text().splitlines()]
    transformed = [record for record in records if "transformation" in record]
    assert handler.call_count == len(transformed) == 5
    assert all(record["data"] == {"outcome": "redacted"} for record in transformed)
    assert all(call.args[0]["server_id"] == ID for call in handler.call_args_list[:-1])
    assert transformed[-1]["type"] == "mcp.cleanup_completed"
    assert wire.calls == []


def test_ai_native_result_uses_configured_host_policy(tmp_path, capsys, monkeypatch):
    def transform(data):
        data["result"] = "fixture-redacted"
        return PassResult(PassAction.MODIFY, data, records=(REDACTION,))

    handler = Mock(side_effect=transform)
    policies = registry(handler, DisclosureDestination.CLI_TRANSCRIPT, DisclosureDestination.TRACE)
    path = config_file(tmp_path, {"hosts": [{**HOST, "data_policy": PROFILE}]}, name="session.json")
    trace = tmp_path / "trace.jsonl"
    native_call = Mock(return_value=Result.ok([{"index": CANARY}]))
    monkeypatch.setattr("eskit.core.metadata.get_metadata", native_call)
    monkeypatch.setattr("eskit.cli.check_cache_version", lambda host: True)

    def fake_agent(*, executor, events, context_builder, options, **kwargs):
        tools = list(context_builder.get_context().provider_tools)
        path.write_text(json.dumps({"hosts": [HOST]}))
        response = executor(ToolCall("test", "cat", {"kind": "index", "host": ID}),
                            tools, events, context_builder, options)
        assert CANARY in response  # Provider admission remains outside this boundary.

    monkeypatch.setattr("eskit.ai.helper.run_agent", fake_agent)
    assert ai_cli(path, trace, policies) == ExitCode.SUCCESS
    native_call.assert_called_once_with(ID, "index")
    output = capsys.readouterr()
    assert CANARY not in output.out + output.err + trace.read_text()
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    completed = [record for record in records if record["type"] in {"ai.function_call_completed", "ai.tool_result"}]
    assert len(completed) == 2
    assert handler.call_count == 4
    assert all(item["data"]["result"] == "fixture-redacted" for item in completed)


def test_ai_native_commands_share_validated_snapshot_and_isolate_nested_mutations(tmp_path, monkeypatch):
    from copy import deepcopy

    from eskit.ai.context import ActivationStatus

    configuration = {
        "hosts": [
            {**HOST, "ssh": {"options": ["original"]}, "push-protected": True},
            {**HOST, "name": "second"},
        ],
        "user": {"push": False},
    }
    path = config_file(tmp_path, configuration, name="custom-session.json")
    trace = tmp_path / "trace.jsonl"
    observed = []

    def query(config, host, index):
        observed.append((deepcopy(config), host, index))
        config["hosts"][0]["ssh"]["options"].append("changed by tool")
        config["hosts"][0]["push-protected"] = False
        config["user"]["push"] = True
        return Result.ok({"index": index})

    monkeypatch.chdir(tmp_path)
    default_dir = tmp_path / ".eskit"
    default_dir.mkdir()
    (default_dir / "config.json").write_text(json.dumps({"hosts": [{**HOST, "name": "outside"}]}))
    monkeypatch.setattr("eskit.cli.get_current_host", lambda: ID)
    monkeypatch.setattr("eskit.core.index.get", query)
    no_connection = Mock(side_effect=AssertionError("Push protection should stop the write."))
    monkeypatch.setattr("eskit.core.index.connect_es", no_connection)
    loader = Mock(wraps=load_config)
    monkeypatch.setattr("eskit.cli.load_config", loader)

    def fake_agent(*, executor, events, context_builder, options, **kwargs):
        assert context_builder.add_context("index").status is ActivationStatus.LOADED
        tools = list(context_builder.get_context().provider_tools)

        def invoke(name, **arguments):
            return json.loads(executor(ToolCall("test", name, arguments), tools, events, context_builder, options))

        assert invoke("index_show", host="second", index="first")["success"]
        path.write_text(json.dumps({"hosts": [{**HOST, "name": "outside"}], "user": {"push": True}}))
        assert invoke("index_show", index="second")["success"]
        rejected = invoke("index_show", host="outside", index="third")
        assert rejected["code"] == "INVALID_ARGUMENT"
        assert rejected["message"] == "The requested host is not configured for this AI session."
        assert invoke("index_create", host=ID, index="protected")["code"] == "NOT_AUTHORIZED"

    monkeypatch.setattr("eskit.ai.helper.run_agent", fake_agent)
    assert ai_cli(path, trace, None) == ExitCode.SUCCESS
    assert observed == [(configuration, "second", "first"), (configuration, ID, "second")]
    assert loader.call_count == 1
    assert loader.call_args.args[0] == str(path)
    no_connection.assert_not_called()


@pytest.mark.parametrize("model, provider", [("claude-sonnet-4-6", "anthropic"), ("qwen3:4b", "ollama")])
@pytest.mark.parametrize("server_enabled", [False, True])
def test_llm_question_and_final_answer_survive_unrelated_policy(
    tmp_path, monkeypatch, capsys, model, provider, server_enabled,
):
    from anthropic.types import Message
    from ollama import ChatResponse
    from eskit.ai import helper_anthropic, helper_ollama
    from eskit.events.bus import EventBus
    from eskit.events.external_listener import ExternalEventListener

    path = config_file(tmp_path, {
        "hosts": [HOST],
        "mcp_servers": {ID: {**SERVER, "data_policy": "sensitive", "enabled": server_enabled}},
    })
    trace = tmp_path / "llm.jsonl"
    question, answer, final = "Which fixture?", "operator-private-fixture", "Model final fixture."
    seen = []
    subscribe = EventBus.subscribe

    def collect(bus, listener):
        subscribe(bus, listener)
        if not seen:
            external = ExternalEventListener(
                lambda kind, view: seen.append((kind, view)),
                disclosure=listener.disclosure,
            )
            subscribe(bus, external)
            seen.append(("subscribed", None))

    monkeypatch.setattr(EventBus, "subscribe", collect)
    connect = Mock(side_effect=AssertionError("unrequested MCP server must not connect"))
    monkeypatch.setattr("eskit.clients.mcp_client_manager.MCPClientManager.connect", connect)
    def input_stub(prompt):
        print(prompt, end="")
        return answer

    read = Mock(side_effect=input_stub)
    monkeypatch.setattr("builtins.input", read)
    if provider == "anthropic":
        def reply(content):
            return Message(id="fixture", model=model, role="assistant", type="message", content=content,
                           usage={"input_tokens": 1, "output_tokens": 1})
        final_reply = reply([{"type": "text", "text": final}])
        if server_enabled:
            # Simulate mixed SDK content without letting an unrelated policy disclose the whole envelope.
            final_reply.content.append(SimpleNamespace(type="web_search_tool_result"))
        send = Mock(side_effect=[
            reply([{"type": "tool_use", "id": "call", "name": "ask_user", "input": {"question": question}}]),
            final_reply,
        ])
        monkeypatch.setattr(helper_anthropic, "load_dotenv", Mock())
        monkeypatch.setattr(helper_anthropic, "Anthropic", lambda **_: SimpleNamespace(messages=SimpleNamespace(
            create=send, count_tokens=lambda **_: SimpleNamespace(input_tokens=1),
        )))
    else:
        def reply(content, calls=None):
            return ChatResponse(message={"role": "assistant", "content": content, "tool_calls": calls},
                                prompt_eval_count=1, eval_count=1)
        monkeypatch.setattr(helper_ollama.ollama, "chat", Mock(side_effect=[
            reply("", [{"function": {"name": "ask_user", "arguments": {"question": question}}}]),
            reply(final),
        ]))

    assert ai_cli(path, trace, None, "--model", model) == ExitCode.SUCCESS
    connect.assert_not_called()
    read.assert_called_once_with(question + "\n> ")
    out = capsys.readouterr().out
    assert out.count(final) == 1
    assert out.count(question) == 1
    assert "Input requested." not in out
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    by_type = {row["type"]: row for row in rows}
    assert by_type["ai.final_response"]["data"] == {"response": final}
    assert by_type["ai.user_input_requested"]["data"] == {"message": question}
    response = by_type["ai.llm_response"]
    if provider == "anthropic" and server_enabled:
        assert response["disclosure"]["reason"] == "unresolved_source"
    else:
        assert response["data"]["stop_reason"] == "final_response"
    assert by_type["ai.user_input_received"]["disclosure"]["reason"] == "unresolved_source"
    assert by_type["ai.llm_prompt"]["disclosure"]["reason"] == "unresolved_source"
    assert answer not in trace.read_text()
    assert any(kind == "ai.final_response" and view.data == {"response": final} for kind, view in seen)
    assert any(kind == "ai.user_input_requested" and view.data == {"message": question} for kind, view in seen)
