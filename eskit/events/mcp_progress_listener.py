"""Render disclosed MCP progress on the synchronous CLI owner thread."""

from contextlib import suppress
from typing import TextIO

from eskit.data_policy import DisclosureDestination
from eskit.events.disclosure import EventDisclosure
from eskit.events.event import Event
from eskit.events.generated import MCP_PROGRESS_DROPPED, MCP_PROGRESS_RECEIVED
from eskit.events.registry import EventRegistry
from eskit.render.mcp import terminal_text


class MCPProgressListener:
    def __init__(self, output: TextIO, registry: EventRegistry, disclosure: EventDisclosure):
        self.output = output
        self.registry = registry
        self.disclosure = disclosure

    def __call__(self, event: Event) -> None:
        if event.type_id not in (MCP_PROGRESS_RECEIVED, MCP_PROGRESS_DROPPED):
            return
        destination = DisclosureDestination.CLI_TRANSCRIPT
        event_type = self.disclosure.event_type(event, self.registry, destination)
        if event_type is None:
            return
        view = self.disclosure.disclose(event, event_type, destination)
        if view.data is None:
            return

        if event.type_id == MCP_PROGRESS_RECEIVED:
            current = view.data.get("progress")
            if type(current) not in (int, float):
                return
            line = f"MCP progress: {current}"
            total = view.data.get("total")
            if type(total) in (int, float):
                line += f" / {total}"
            message = view.data.get("message")
            if type(message) is str and message:
                line += f" — {terminal_text(message)}"
        else:
            dropped = view.data.get("dropped_count")
            if type(dropped) is not int or dropped <= 0:
                return
            line = f"MCP progress: {dropped} updates dropped"

        with suppress(OSError, ValueError):
            print(line, file=self.output, flush=True)
