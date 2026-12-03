from unittest.mock import Mock

import pytest

from eskit.ai import helper_anthropic, helper_ollama
from eskit.ai.context import ContextToolBuilder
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
    builder = ContextToolBuilder(describe_parser(build_parser()))
    overview, initial_tools, _ = builder.get_context()
    control_names = ["ask_user", "wait_tool", "add_context"]

    assert overview["commands"]["cat"]["metadata"]["context_level"] == "overview"
    assert [tool.name for tool in initial_tools] == control_names

    builder.add_context("cat")
    loaded, tools, _ = builder.get_context()
    names = [tool.name for tool in tools]

    assert loaded["commands"]["cat"]["metadata"]["context_level"] == "loaded"
    assert names == ["cat", *control_names]
    assert [tool.name for tool in initial_tools] == control_names

    builder.add_context("cat")
    assert [tool.name for tool in builder.get_context()[1]] == names
    assert len(names) == len(set(names))


@pytest.mark.parametrize("provider", [helper_anthropic, helper_ollama])
@pytest.mark.parametrize("with_mcp", [False, True])
def test_provider_sends_and_traces_composed_prompt(provider, monkeypatch, with_mcp):
    class RequestCaptured(Exception):
        pass

    send = Mock(side_effect=RequestCaptured)
    if provider is helper_anthropic:
        monkeypatch.setattr(provider, "load_dotenv", Mock())
        monkeypatch.setattr(provider, "Anthropic", Mock(return_value=Mock(messages=Mock(create=send))))
    else:
        monkeypatch.setattr(provider.ollama, "chat", send)

    overview = {
        "first": {
            "description": "Aggregated telemetry.",
            "metadata": {"context": "telemetry", "context_level": "overview"},
        },
    }
    messages = [{"role": "user", "content": "List cached indices"}]
    events = Mock()
    with pytest.raises(RequestCaptured):
        provider.ask(
            messages,
            {"commands": {}},
            "test-model",
            tools=[],
            dump_json=False,
            events=events,
            options={"count_input_token": False, "active_contexts": []},
            mcp_overview=overview if with_mcp else {},
        )

    request = send.call_args.kwargs
    if provider is helper_anthropic:
        prompt = request["system"]
        assert request["messages"] == messages
    else:
        system_message, *history = request["messages"]
        assert system_message["role"] == "system"
        assert history == messages
        prompt = system_message["content"]

    assert "ESKit command description:" in prompt
    assert '"commands": {}' in prompt
    assert '"projected": true' in prompt
    assert events.llm_prompt.call_args.kwargs["system_prompt"] == prompt
    if with_mcp:
        heading = "MCP capability overview:"
        assert prompt.index(heading) > prompt.index("ESKit command description:")
        assert '"context": "telemetry"' in prompt
        assert "Do not request activation" in prompt
    else:
        assert "MCP capability overview:" not in prompt
