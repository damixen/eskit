"""Operator display of disclosed, connection-scoped MCP logs."""

from contextlib import suppress
import json

from eskit.data_policy import DisclosureDestination
from eskit.events.generated import MCP_LOG_DROPPED, MCP_LOG_RECEIVED
from eskit.render.mcp import terminal_text


class MCPLogListener:
    def __init__(self, output, registry, disclosure):
        self.output = output
        self.registry = registry
        self.disclosure = disclosure

    def __call__(self, event):
        if event.type_id not in (MCP_LOG_RECEIVED, MCP_LOG_DROPPED):
            return
        destination = DisclosureDestination.CLI_TRANSCRIPT
        kind = self.disclosure.event_type(event, self.registry, destination)
        if kind is None:
            return
        view = self.disclosure.disclose(event, kind, destination)
        if view.data is None:
            return

        if event.type_id == MCP_LOG_DROPPED:
            count = view.data.get("dropped_count")
            if type(count) is not int or count <= 0:
                return
            line = f"MCP logs: {count} records dropped"
        else:
            if "data" not in view.data:
                return
            level, logger = view.data.get("level"), view.data.get("logger")
            label = " ".join(terminal_text(value) for value in (level, logger) if type(value) is str)
            data = view.data["data"]
            content = terminal_text(data) if type(data) is str else json.dumps(data, ensure_ascii=True, allow_nan=False)
            line = f"MCP log{f' [{label}]' if label else ''}: {content}"
        with suppress(OSError, ValueError):
            print(line, file=self.output, flush=True)
