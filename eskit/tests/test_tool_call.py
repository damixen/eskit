from unittest.mock import Mock

from eskit.ai.context import ContextToolBuilder, NativeContextLoader
from eskit.ai.tool import ToolCall
from eskit.cli import build_parser, describe_parser, execute_command
from eskit.result import ResultCode


def test_execute_command_invalid_argument():
    tool_call = ToolCall(
        id="abc",
        name="cat",
        arguments={"kind": "index", "unknown": True},
    )
    builder = ContextToolBuilder(NativeContextLoader(describe_parser(build_parser()), {"cat"}))
    tools = list(builder.get_context().tools)
    events = Mock()

    response = execute_command(
        tool_call,
        tools,
        events,
        builder,
        options={"tool_call_projections": {}},
    )

    events.function_call_completed.assert_called_once()
    _, _, result = events.function_call_completed.call_args.args
    assert result.code == ResultCode.INVALID_ARGUMENT
    assert "Argument 'unknown'" in result.message
    events.tool_result.assert_called_once_with("cat", response)
