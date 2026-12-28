import ast
import json
from unittest.mock import Mock

import pytest
from mcp.types import ListToolsResult, Tool

from eskit.ai import helper_anthropic, helper_ollama
from eskit.ai.context import (
    ActivationStatus,
    ContextActivation,
    ContextToolBuilder,
    ExternalContextBuildResult,
    ContextPreparationError,
    PreparedContext,
    NativeContextLoader,
)
from eskit.ai.helper import run_agent
from eskit.ai.mcp_context import MCPContextLoader
from eskit.ai.tool import ToolDefinition
from eskit.ai.prompt import build_system_prompt
from eskit.cli import build_parser, describe_parser


def test_prompt_composes_independent_capability_sections():
    prompt = build_system_prompt(
        ("Agent instructions", "", "Context instructions"),
        (
            ("ESKit command description:", {"commands": {}}),
            ("Absent description:", None),
            ("Additional description:", {}),
        ),
    )

    assert prompt == (
        "Agent instructions\n\nContext instructions\n\n"
        'ESKit command description:\n\n{"commands": {}}\n\n'
        "Additional description:\n\n{}"
    )


def test_loading_context_refreshes_native_tool_definitions():
    builder = ContextToolBuilder(NativeContextLoader(describe_parser(build_parser())))
    initial = builder.get_context()
    control_names = ["ask_user", "wait_tool", "add_context"]

    assert initial.command_ir["commands"]["cat"]["metadata"]["context_level"] == "overview"
    assert [tool.name for tool in initial.tools] == control_names

    assert builder.add_context("cat").status is ActivationStatus.LOADED
    loaded = builder.get_context()
    names = [tool.name for tool in loaded.tools]

    assert loaded.command_ir["commands"]["cat"]["metadata"]["context_level"] == "loaded"
    assert names == ["cat", *control_names]
    assert [tool.name for tool in initial.tools] == control_names

    assert builder.add_context("cat").status is ActivationStatus.ALREADY_ACTIVE
    assert builder.get_context() is loaded
    assert len(names) == len(set(names))


@pytest.mark.parametrize("provider", [helper_anthropic, helper_ollama])
@pytest.mark.parametrize("state", ["none", "overview", "active"])
def test_provider_sends_and_traces_composed_prompt(provider, monkeypatch, state):
    class RequestCaptured(Exception):
        pass

    send = Mock(side_effect=RequestCaptured)
    if provider is helper_anthropic:
        monkeypatch.setattr(provider, "load_dotenv", Mock())
        monkeypatch.setattr(provider, "Anthropic", Mock(return_value=Mock(messages=Mock(create=send))))
    else:
        monkeypatch.setattr(provider.ollama, "chat", send)

    manager = Mock()
    manager.connect.return_value.list_tools.return_value = ListToolsResult(
        tools=[Tool(name="echo", input_schema={"type": "object"})]
    )
    loader = MCPContextLoader(
        {"first": {"context": "telemetry", "description": "Aggregated telemetry.",
                   "url": "https://example.invalid/private", "headers": {"secret": "token"}}},
        manager,
    )
    with_mcp = state != "none"
    builder = ContextToolBuilder(
        NativeContextLoader({"commands": {}}),
        [loader] if with_mcp else [],
    )
    if state == "active":
        assert builder.add_context("telemetry").status is ActivationStatus.LOADED
    question = "List cached indices"
    messages = [{"role": "user", "content": question}]
    events = Mock()
    with pytest.raises(RequestCaptured):
        run_agent(
            question=question,
            context_builder=builder,
            model="claude-sonnet-4-6" if provider is helper_anthropic else "qwen3:4b",
            executor=Mock(),
            events=events,
            options={"count_input_token": False},
        )

    request = send.call_args.kwargs
    if provider is helper_anthropic:
        prompt = request["system"]
        assert request["messages"] == messages
        advertised = request["tools"][-1]["input_schema"]
    else:
        system_message, *history = request["messages"]
        assert system_message["role"] == "system"
        assert history == messages
        prompt = system_message["content"]
        advertised = request["tools"][-1]["function"]["parameters"]

    ids = advertised["properties"]["contexts"]["items"]["enum"]
    assert ("telemetry" in ids) is with_mcp
    assert "cat" in ids
    trace_tools = events.llm_prompt.call_args.kwargs["tool_def"]
    assert [tool.name for tool in trace_tools] == (["mcp__first__echo"] if state == "active" else []) + [
        "ask_user", "wait_tool", "add_context",
    ]

    assert "ESKit command description:" in prompt
    assert '"arguments": []' in prompt
    assert '"projected": true' in prompt
    assert events.llm_prompt.call_args.kwargs["system_prompt"] == prompt
    if with_mcp:
        heading = "Additional available contexts:"
        assert prompt.index(heading) > prompt.index("ESKit command description:")
        assert '"telemetry": "Aggregated telemetry."' in prompt
        assert "Only invoke tools listed in the current tool interface." in prompt
        assert '"context_level"' not in prompt.split(heading, 1)[1]
        assert '"first"' not in prompt
        assert "example.invalid" not in prompt
        assert ("mcp__first__echo" in str(request["tools"])) is (state == "active")
    else:
        assert "Additional available contexts:" not in prompt


class SyntheticLoader:
    def __init__(self, context="synthetic", tool_name="calculate"):
        self.context = context
        self.tool_name = tool_name
        self.load_calls = []
        self.build_calls = 0
        self._active = frozenset()

    @property
    def available_contexts(self):
        return frozenset({self.context, "unavailable"})

    @property
    def active_contexts(self):
        return self._active

    def prepare_context(self, context):
        self.load_calls.append(context)
        if context == "unavailable":
            raise ContextPreparationError("fixture_error", "Unavailable in fixture.")
        active = self._active | {context}
        return PreparedContext(context, self._build(active), active)

    def commit_context(self, prepared):
        self._active = prepared.active_contexts

    def build(self):
        self.build_calls += 1
        return self._build(self._active)

    def _build(self, active):
        tools = [ToolDefinition(self.tool_name, "Test only", {"type": "object"})] if active else []
        return ExternalContextBuildResult(
            tools=tools,
            overview={self.context: {"context": self.context}},
        )


def test_external_activation_routes_and_invalidates_only_on_success():
    native = NativeContextLoader(describe_parser(build_parser()), ["cat"])
    loader = SyntheticLoader()
    builder = ContextToolBuilder(native, [loader])
    initial = builder.get_context()

    assert initial.active_contexts == {"cat"}
    assert {"cat", "synthetic", "unavailable"} <= initial.available_contexts
    assert initial.external_overview == {"synthetic": {"context": "synthetic"}}
    assert builder.add_context("missing").status is ActivationStatus.UNKNOWN
    assert builder.add_context("unavailable") == ContextActivation(
        ActivationStatus.FAILED, "Unavailable in fixture.", "fixture_error", 2
    )
    assert builder.get_context() is initial

    assert builder.add_context("synthetic").status is ActivationStatus.LOADED
    compiled = builder.get_context()
    assert compiled is not initial
    assert compiled.active_contexts == {"cat", "synthetic"}
    assert "synthetic" not in compiled.command_ir["commands"]
    assert [tool.name for tool in compiled.tools] == [
        "cat", "calculate", "ask_user", "wait_tool", "add_context",
    ]
    assert builder.add_context("synthetic").status is ActivationStatus.ALREADY_ACTIVE
    assert builder.get_context() is compiled
    assert loader.build_calls == 1
    assert loader.load_calls == ["unavailable", "synthetic"]


def test_cached_compilation_is_protected_from_consumer_mutations():
    loader = SyntheticLoader()
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    compiled = builder.get_context()

    compiled.command_ir["arguments"].append({"injected": True})
    compiled.external_overview["synthetic"]["context"] = "changed"
    compiled.tools[-1].input_schema["properties"].clear()

    assert builder.get_context() is compiled
    assert compiled.command_ir["arguments"] == []
    assert compiled.external_overview == {"synthetic": {"context": "synthetic"}}
    assert "contexts" in compiled.tools[-1].input_schema["properties"]


def test_builder_rejects_duplicate_context_ownership():
    with pytest.raises(ValueError, match="Duplicate context ownership: 'cat'"):
        ContextToolBuilder(NativeContextLoader({"commands": {}}), [SyntheticLoader(context="cat")])


@pytest.mark.parametrize("tool_name", ["cat", "add_context"])
def test_builder_does_not_publish_tool_collisions(tool_name):
    native = NativeContextLoader(describe_parser(build_parser()), ["cat"])
    loader = SyntheticLoader(tool_name=tool_name)
    builder = ContextToolBuilder(native, [loader])
    initial = builder.get_context()

    for remaining in (2, 1):
        outcome = builder.add_context("synthetic")
        assert outcome.status is ActivationStatus.FAILED
        assert outcome.reason == "duplicate_tool"
        assert outcome.attempts_remaining == remaining
        assert builder.get_context() is initial
        assert not loader.active_contexts
    loader.tool_name = "calculate"
    assert builder.add_context("synthetic").status is ActivationStatus.LOADED
    assert builder.get_context().active_contexts == {"cat", "synthetic"}
    assert builder.add_context("synthetic", model_requested=True).status is ActivationStatus.ALREADY_ACTIVE
    assert loader.load_calls == ["synthetic"] * 3


def test_ai_output_only_and_describe_export_same_native_context(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.json"
    config.write_text("{}")
    parser = build_parser()

    ai_args = parser.parse_args([
        "ai", "", "--config", str(config), "--host", "test",
        "--contexts", "cat", "--output-command-json", "ai_ir.json",
    ])
    assert ai_args.function(ai_args) == 0

    describe_args = parser.parse_args(["describe", "--context", "cat", "--out-dir", "export"])
    assert describe_args.function(describe_args).success
    assert json.loads((tmp_path / "ai_ir.json").read_text()) == json.loads(
        (tmp_path / "export" / "optimized_command_ir.json").read_text()
    )
    assert (tmp_path / "tools.json").read_text() == (tmp_path / "export" / "tools.json").read_text()
    assert ast.literal_eval((tmp_path / "export" / "active_context.txt").read_text()) == {"cat"}


def test_attempt_budget_skips_unknown_and_blocks_without_preparing_again():
    loader = SyntheticLoader()
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    first = builder.get_context()
    assert builder.add_context("missing").status is ActivationStatus.UNKNOWN
    for remaining in (2, 1, 0):
        outcome = builder.add_context("unavailable")
        assert outcome.status is ActivationStatus.FAILED
        assert outcome.attempts_remaining == remaining
        assert builder.get_context() is first
    assert builder.add_context("unavailable").status is ActivationStatus.BLOCKED
    assert loader.load_calls == ["unavailable"] * 3
    assert builder.add_context("synthetic").status is ActivationStatus.LOADED


@pytest.mark.parametrize("message", [None, "", "[REDACTED]"])
def test_unusable_disclosed_question_does_not_read_stdin(monkeypatch, message):
    import json
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool
    from eskit.data_policy import SourceKind, SourceRef
    from eskit.events.disclosure import EventView

    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}))
    source = (SourceRef(SourceKind.LLM, "ollama"),)
    disclosure = Mock()
    disclosure.disclose_payload.return_value = EventView(data=None if message is None else {"message": message})
    read = Mock(side_effect=AssertionError("withheld question read stdin"))
    monkeypatch.setattr("builtins.input", read)
    events = Mock()
    result = execute_canonical_tool(ToolCall("call", "ask_user", {"question": "private"}), events, builder, {},
                                    disclosure=disclosure, model_sources=source)
    read.assert_not_called()
    events.user_input_requested.assert_called_once_with("private", sources=source)
    events.user_input_received.assert_not_called()
    assert json.loads(result)["code"] == "OPERATION_BLOCKED" and "private" not in result


def test_disclosed_question_uses_safe_terminal_text_and_preserves_interrupt(monkeypatch):
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool
    from eskit.data_policy import SourceKind, SourceRef
    from eskit.events.disclosure import EventView

    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}))
    source = (SourceRef(SourceKind.LLM, "ollama"),)
    disclosure = Mock()
    disclosure.disclose_payload.return_value = EventView(data={"message": "Safe\x1b\nQuestion?"}, modified=True)
    read = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr("builtins.input", read)
    events = Mock()
    with pytest.raises(KeyboardInterrupt):
        execute_canonical_tool(ToolCall("call", "ask_user", {"question": "private"}), events, builder, {},
                               disclosure=disclosure, model_sources=source)
    read.assert_called_once_with("Safe\\u001b\nQuestion?\n> ")
    events.user_input_received.assert_not_called()


@pytest.mark.parametrize("subscriber", ["none", "failing", "verbose"])
def test_ask_user_prompt_is_rendered_once_by_input(monkeypatch, capsys, subscriber):
    from eskit.ai.response import ToolCall
    from eskit.cli import execute_canonical_tool
    from eskit.data_policy import SourceKind, SourceRef
    from eskit.events.ai_cli_listener import AICLIListener
    from eskit.events.bus import EventBus
    from eskit.events.disclosure import EventDisclosure
    from eskit.events.generated import EventEmitter

    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}))
    bus = EventBus()
    failed = Mock(side_effect=RuntimeError("observer failed"))
    if subscriber == "failing":
        bus.subscribe(failed)
    elif subscriber == "verbose":
        bus.subscribe(AICLIListener(verbose=True))

    def input_stub(prompt):
        print(prompt, end="")
        return "fixture answer"

    read = Mock(side_effect=input_stub)
    monkeypatch.setattr("builtins.input", read)
    source = (SourceRef(SourceKind.LLM, "ollama"),)
    restrictive = EventDisclosure(selections={SourceRef(SourceKind.MCP_SERVER, "fixture"): "sensitive"})
    result = execute_canonical_tool(
        ToolCall("call", "ask_user", {"question": "Which fixture?"}), EventEmitter(bus), builder, {},
        disclosure=restrictive, model_sources=source,
    )
    assert result == "fixture answer"
    read.assert_called_once_with("Which fixture?\n> ")
    assert capsys.readouterr().out.count("Which fixture?") == 1
    assert failed.call_count == (4 if subscriber == "failing" else 0)
