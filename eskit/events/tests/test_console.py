from eskit.events import Event
from eskit.events.ai_cli_listener import AICLIListener
from eskit.events.generated import AI_TOOL_CALL, AI_TOOL_RESULT


def test_console_listener_shows_tool_name(capsys) -> None:
    listener = AICLIListener()

    event = Event.create(
        type_id=AI_TOOL_CALL,
        data={
            "tool": "index_status",
            "arguments": {"host": "HP-DO"},
        },
    )

    listener(event)

    captured = capsys.readouterr()

    assert captured.out.strip() == "→ index_status"


def test_console_listener_verbose_shows_arguments(capsys) -> None:
    listener = AICLIListener(verbose=True)

    event = Event.create(
        type_id=AI_TOOL_CALL,
        data={
            "tool": "index_status",
            "arguments": {"host": "HP-DO"},
        },
    )

    listener(event)

    captured = capsys.readouterr()

    assert "index_status" in captured.out
    assert "HP-DO" in captured.out


def test_console_listener_shows_tool_result_summary_by_default(capsys) -> None:
    listener = AICLIListener()

    event = Event.create(
        type_id=AI_TOOL_RESULT,
        data={
            "tool": "index_status",
            "result": {"code": "SUCCESS", "message": "Index is green"},
        },
    )

    listener(event)

    captured = capsys.readouterr()

    assert captured.out.strip() == "✓ index_status (SUCCESS)"


def test_console_listener_shows_tool_result_when_verbose(capsys) -> None:
    listener = AICLIListener(verbose=True)

    event = Event.create(
        type_id=AI_TOOL_RESULT,
        data={
            "tool": "index_status",
            "result": {"code": "SUCCESS", "message": "Index is green"},
        },
    )

    listener(event)

    captured = capsys.readouterr()

    assert "index_status" in captured.out
    assert "Index is green" in captured.out
