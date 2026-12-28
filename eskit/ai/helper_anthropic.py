import json
from copy import deepcopy
import os
from dotenv import load_dotenv
from anthropic import Anthropic
from eskit.ai.usage import print_usage, get_usage
from eskit.ai.tool import ToolDefinition
from eskit.ai.response import LLMResponse, ToolCall
from eskit.data_policy import SourceKind, SourceRef
from eskit.events.generated import EventEmitter
from eskit.ai.options import AgentOptions
from eskit.ai.prompt import EXTERNAL_CAPABILITY_INSTRUCTIONS, build_system_prompt

LLM_SOURCE = SourceRef(SourceKind.LLM, "anthropic")


AGENT_INSTRUCTIONS = """
You are an AI assistant for ESKit.

You help users understand how to use the ESKit command-line interface.
"""

NATIVE_COMMAND_INSTRUCTIONS = """
The ESKit command description below is the authoritative source for
available commands, arguments, options, and their meanings.

When answering a question about how to perform an operation:
- Explain the relevant command briefly.
- Provide the complete ESKit command when possible.
- Do not execute commands.
- Do not invent commands or options that are not present in the command description.
- Respect safety metadata and explain destructive operations when relevant.

When you need information, clarification, confirmation, or a decision from the user
in order to continue executing their request:
- You MUST call the ask_user tool.
- Do not ask such questions in your text response. The ask_user tool is the mechanism
for interactive user input.
- After receiving the user's answer through ask_user, continue with the original task.
"""

CONTEXT_INSTRUCTIONS = """
When handling a request:

1. If the current command context does not contain the commands needed
   to complete the request, check the available contexts.

2. If a required context is available, you MUST call add_context tool
   before telling the user that the command is unavailable.

3. Calling add_context is an internal agent action. NEVER ask the user
   for permission to load an available context.

4. After calling add_context, continue working on the original request
   using the newly available commands.

5. Report unavailable commands when activation fails or the requested
   command is absent from the current tool interface after activation.
   
6. Loading a context does not complete the user's request.
   After loading the required contexts, use the available commands
   to actually complete the request when the user has asked you to
   perform the operation.
   
7. Do not merely describe commands that could accomplish the request
   when those commands are available as tools and the user asked you
   to execute the operation.
   
8. Loading a context is an internal action. Follow the operation's existing
   authorization and confirmation requirements before executing it.
   
The currently loaded commands are only a subset of the available ESKit
commands. Do not assume that a required command is unavailable simply
because it is not in the current command context.

If the command needed to fulfill the request is not currently loaded,
check the available contexts and use add_context before proceeding.

If your answer will include a concrete ESKit command or command syntax,
make sure the relevant command context is loaded before providing it.
The overview may be used to identify the relevant context, but do not
construct command syntax from the overview alone. The "context_level" in the 
ESKit command description shows if the command context is at overview or loaded.
"""

TOOL_RESULT_INSTRUCTIONS = """
Tool results are internal agent context and are not shown to the user or terminal.

After a tool call, do not assume the user can see the tool result. Use the
result to determine what to tell the user and, when appropriate, present
the relevant information in a clear, user-friendly form.

The tools ask_user, wait_tool, and add_context are agent-control tools.
Their results do not need to be presented to the user.

When a tool result contains "projected": true:

- ESKit has selected specific fields from the original
  tool result before returning it to you.
- Additional information may be available through ESKit
  if the result is not projected.
- Do not assume additional information is available
  outside the ESKit system.
- Treat the returned value as partial information.
- Do not make assumptions about omitted fields,
  including their existence, absence, or configuration.
- Explicitly acknowledge that the information is
  projected when presenting the result to the user.
- Do not make statements that imply the returned data
  represents all information in the source data.
"""


def ask(
    messages,
    command_description,
    model,
    tools,
    dump_json,
    events: EventEmitter,
    options: AgentOptions,
    *,
    external_overview=None,
):

    if not messages:
        return LLMResponse("no question asked.")

    load_dotenv()

    client = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

    anthropic_tools = to_anthropic_tools(tools)

    if dump_json:
        with open("anthropic_tools.json", "w", encoding="UTF-8") as f:
            json.dump(anthropic_tools, f, indent=2)

    prompt = build_system_prompt(
        (
            AGENT_INSTRUCTIONS,
            NATIVE_COMMAND_INSTRUCTIONS,
            CONTEXT_INSTRUCTIONS,
            TOOL_RESULT_INSTRUCTIONS,
            EXTERNAL_CAPABILITY_INSTRUCTIONS if external_overview else "",
        ),
        (
            ("ESKit command description:", command_description),
            ("Additional available contexts:", external_overview or None),
            ("Startup context activation:", options.get("startup_context_activation")),
        ),
    )

    input_token_counts = {}
    if options["count_input_token"]:
        _messages = [
            {
                "role": "user",
                "content": "hi",
            }
        ]

        # command_ir
        response = client.messages.count_tokens(
            model=model,
            system=json.dumps(
                command_description,
            ),
            messages=_messages,
        )
        input_token_counts["command_ir"] = response.input_tokens
        # print("command_ir:", input_token_counts["command_ir"])

        # prompt
        response = client.messages.count_tokens(
            model=model,
            system=prompt,
            messages=_messages,
        )
        input_token_counts["prompt"] = response.input_tokens
        # print("prompt:", input_token_counts["prompt"])

        # messages
        response = client.messages.count_tokens(
            model=model,
            messages=messages,
        )
        input_token_counts["messages"] = response.input_tokens
        # print("messages:", response.input_tokens)

        # tools
        response = client.messages.count_tokens(
            model=model,
            tools=anthropic_tools,
            messages=_messages,
        )
        input_token_counts["tools"] = response.input_tokens
        # print("tools:", response.input_tokens)

        # all
        response = client.messages.count_tokens(
            model=model,
            system=prompt,
            messages=messages,
            tools=anthropic_tools,
        )
        input_token_counts["all"] = response.input_tokens
        # print("all:", response.input_tokens)

    max_tokens = options.get("max_output_token") or 10000
    events.llm_prompt(
        system_prompt=prompt,
        messages=messages,
        tool_def=tools,
        input_token_counts=input_token_counts,
        active_contexts=list(options["active_contexts"]),
        provider_options={"max_tokens": max_tokens},
    )

    response = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=prompt,
        messages=messages,
        tools=anthropic_tools,
    )

    usage = get_usage(response, model)

    texts = [block.text for block in response.content if block.type == "text"]

    text = "\n".join(texts) if texts else None

    tool_calls = [
        ToolCall(
            id=block.id,
            name=block.name,
            arguments=block.input,
            output_mode=options["tool_call_output_mode"],
        )
        for block in response.content
        if block.type == "tool_use"
    ]

    stop_reason = "final_response"
    if len(tool_calls) > 0:
        stop_reason = "tool_call"

    res = LLMResponse(tool_calls=tool_calls, text=text, content=response.content)

    # Only attribute the full envelope when it contains supported model output blocks.
    model_blocks = {"text", "tool_use", "thinking", "redacted_thinking"}
    sources = (LLM_SOURCE,) if all(block.type in model_blocks for block in response.content) else ()
    events.llm_response(response=res, stop_reason=stop_reason, usage=usage, sources=sources)

    return res


def append_tool_messages(messages, response, tool_results):
    messages.append(
        {
            "role": "assistant",
            "content": response.content,
        }
    )

    messages.append(
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_call.id,
                    "content": result,
                }
                for tool_call, result in tool_results
            ],
        }
    )


def to_anthropic_tools(tools: list[ToolDefinition]):

    if not tools:
        return []

    return [
        {
            "name": tool.name,
            "description": tool.description,
            "input_schema": deepcopy(tool.input_schema),
        }
        for tool in tools
    ]



def remove_defaults(value):
    if isinstance(value, dict):
        return {
            key: remove_defaults(val) for key, val in value.items() if key != "default"
        }

    if isinstance(value, list):
        return [remove_defaults(item) for item in value]

    return value
