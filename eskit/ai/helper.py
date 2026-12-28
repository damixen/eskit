from eskit.ai.helper_anthropic import (
    LLM_SOURCE as ANTHROPIC_SOURCE,
    ask as ask_claude,
    append_tool_messages as add_message_claude,
)
from eskit.ai.helper_ollama import (
    LLM_SOURCE as OLLAMA_SOURCE,
    ask as ask_ollama,
    append_tool_messages as add_message_ollama,
)
from eskit.events.generated import EventEmitter
from eskit.ai.options import AgentOptions

MODEL_HANDLERS = {
    "claude-sonnet-4-6": (ask_claude, ANTHROPIC_SOURCE),
    "claude-sonnet-5": (ask_claude, ANTHROPIC_SOURCE),
    "claude-haiku-4-5-20251001": (ask_claude, ANTHROPIC_SOURCE),
    "qwen3:4b": (ask_ollama, OLLAMA_SOURCE),
    "qwen3:8b": (ask_ollama, OLLAMA_SOURCE),
    "qwen3:14b": (ask_ollama, OLLAMA_SOURCE),
    "gemma3:4b": (ask_ollama, OLLAMA_SOURCE),
    "mistral:7b": (ask_ollama, OLLAMA_SOURCE),
}

MESSAGE_HANDLERS = {
    "claude-sonnet-4-6": add_message_claude,
    "claude-sonnet-5": add_message_claude,
    "claude-haiku-4-5-20251001": add_message_claude,
    "qwen3:4b": add_message_ollama,
    "qwen3:8b": add_message_ollama,
    "qwen3:14b": add_message_ollama,
    "gemma3:4b": add_message_ollama,
    "mistral:7b": add_message_ollama,
}


def llm_sources(model):
    registration = MODEL_HANDLERS.get(model)
    return (registration[1],) if registration is not None else ()


def ask(
    messages,
    command_description,
    model,
    tools,
    events,
    options: AgentOptions,
    *,
    external_overview=None,
):
    registration = MODEL_HANDLERS.get(model)

    if registration is None:
        raise ValueError(f"Unsupported model: {model}")

    handler, _ = registration
    return handler(
        messages,
        command_description,
        model,
        tools=tools,
        dump_json=False,
        events=events,
        options=options,
        external_overview=external_overview,
    )


def run_agent(
    question,
    context_builder,
    model,
    executor,
    events: EventEmitter,
    options: AgentOptions,
):
    messages = [{"role": "user", "content": question}]

    while True:
        context = context_builder.get_context()
        tools = list(context.provider_tools)
        offered_tools = tuple(tools)
        options["active_contexts"] = sorted(context.active_contexts)
        response = ask(
            messages=messages,
            command_description=context.command_ir,
            model=model,
            tools=tools,
            events=events,
            options=options,
            external_overview={
                entry["metadata"]["context"]: entry["description"]
                for entry in context.external_overview.values()
                if "context" in entry.get("metadata", {}) and "description" in entry
            },
        )

        if not response.tool_calls:
            events.final_response(response.text, sources=llm_sources(model))
            return response.text

        tool_results = []

        for tool_call in response.tool_calls:
            result = executor(tool_call, offered_tools, events, context_builder, options)
            tool_results.append((tool_call, result))

        MESSAGE_HANDLERS[model](
            messages,
            response,
            tool_results,
        )
