"""Session-scoped registry for blocking MCP clients sharing one portal."""

from collections.abc import Mapping
from contextlib import ExitStack
from copy import deepcopy
import os
import re

from anyio.from_thread import start_blocking_portal

from eskit.clients.mcp_client import MCPClient, MCPClientError
from eskit.clients.mcp_protocol import ProtocolBudget
from eskit.config.types import MCPServerConfig
from eskit.data_policy import SourceKind, SourceRef
from eskit.events.generated import EventEmitter


_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z_0-9]*)\}")


class MCPClientManager:
    """Own clients and their portal from a single synchronous caller.

    Unknown IDs raise MCPClientError. get() also raises for disconnected IDs.
    disconnect() is idempotent for known IDs. close() resets the manager for reuse.
    """

    def __init__(
        self, servers: Mapping[str, MCPServerConfig], *, events: EventEmitter | None = None, call_id: str | None = None,
        collect_logs: bool = False, log_level: str | None = None, trace_protocol: bool = False,
        trace_network: bool = False,
    ):
        self._events = events if events is not None else EventEmitter()
        self._call_id = call_id
        self._observation_options = {"collect_logs": True, "log_level": log_level} if collect_logs or log_level else {}
        if trace_protocol:
            self._observation_options["protocol_budget"] = ProtocolBudget()
        if trace_network:
            self._observation_options["trace_network"] = True
        self._servers = deepcopy(dict(servers))
        self._clients: dict[str, MCPClient] = {}
        self._portal = None
        self._runtime = ExitStack()
        self._runtime_sources: set[str] = set()

    def _server(self, server_id: str) -> MCPServerConfig:
        if server_id not in self._servers:
            raise MCPClientError(f"Unknown MCP server ID {server_id!r}.")
        return self._servers[server_id]

    def connect(self, server_id: str) -> MCPClient:
        server = self._server(server_id)
        if not server.get("enabled", True):
            raise MCPClientError(f"MCP server {server_id!r} is disabled.")

        existing = self._clients.get(server_id)
        if existing is not None and existing.is_connected:
            return existing.connect(events=self._events, call_id=self._call_id)
        self._clients.pop(server_id, None)

        def resolve(match: re.Match[str]) -> str:
            value = os.getenv(match[1])
            if not value:
                raise MCPClientError(
                    f"MCP server {server_id!r} requires environment variable {match[1]!r}.",
                    reason="missing_credential",
                )
            return value

        headers = {
            name: _ENV_REFERENCE.sub(resolve, value)
            for name, value in server.get("headers", {}).items()
        }

        if self._portal is None:
            try:
                self._portal = self._runtime.enter_context(
                    start_blocking_portal(backend="asyncio")
                )
            except Exception:
                pass
            if self._portal is None:
                raise MCPClientError(
                    f"MCP server {server_id!r} could not start the client runtime.",
                    reason="runtime_start_failed",
                ) from None

        self._runtime_sources.add(server_id)
        client = MCPClient(server["url"], headers=headers, portal=self._portal, server_id=server_id, **self._observation_options)
        try:
            client.connect(events=self._events, call_id=self._call_id)
        except MCPClientError as failure:
            reason = failure.reason
            notes = getattr(failure, "__notes__", ())
        except BaseException as primary:
            if client.is_connected:
                try:
                    client.close()
                except BaseException:
                    primary.add_note("MCP cleanup also failed after connection reporting.")
            raise
        else:
            self._clients[server_id] = client
            return client

        error = MCPClientError(
            f"MCP server {server_id!r} connection initialization failed (reason: {reason}).", reason=reason
        )
        for note in notes:
            error.add_note(note)
        raise error from None

    def registered_client(self, server_id: str) -> MCPClient | None:
        """Inspect session ownership without reaching the transport."""
        self._server(server_id)
        return self._clients.get(server_id)

    def get(self, server_id: str) -> MCPClient:
        client = self.registered_client(server_id)
        if client is None or not client.is_connected:
            raise MCPClientError(f"MCP server {server_id!r} is not connected.")
        return client

    def disconnect(self, server_id: str):
        self._server(server_id)
        client = self._clients.pop(server_id, None)
        if client is not None:
            try:
                client.close()
            except MCPClientError:
                pass
            else:
                return
            raise MCPClientError(f"MCP server {server_id!r} cleanup failed.") from None

    def invalidate(self, server_id: str, expected: MCPClient) -> str | None:
        """Remove a failed connection before attempting its teardown."""
        if self._clients.get(server_id) is not expected:
            return None
        try:
            self.disconnect(server_id)
        except MCPClientError:
            return "client_cleanup_failed"
        return None

    def close(self):
        self._close()

    def _close(self, primary=None):
        clients, self._clients = self._clients, {}
        runtime, self._runtime = self._runtime, ExitStack()
        had_runtime = self._portal is not None
        source_ids, self._runtime_sources = self._runtime_sources, set()
        self._portal = None

        failures = []
        interruption = None
        for server_id, client in reversed(clients.items()):
            try:
                client.close()
            except BaseException as error:
                failures.append(f"MCP server {server_id!r} cleanup failed.")
                if interruption is None and not isinstance(error, Exception):
                    interruption = error
        try:
            if primary is None:
                runtime.close()
            else:
                runtime.__exit__(type(primary), primary, primary.__traceback__)
        except BaseException as error:
            failures.append("MCP client runtime cleanup failed.")
            if interruption is None and not isinstance(error, Exception):
                interruption = error

        if had_runtime:
            try:
                self._events.mcp_cleanup_completed(
                    outcome="failed" if failures else "closed", clients=len(clients), call_id=self._call_id,
                    sources=tuple(SourceRef(SourceKind.MCP_SERVER, name) for name in sorted(source_ids)) if len(source_ids) == 1 else (),
                )
            except Exception:
                failures.append("MCP cleanup outcome could not be recorded.")

        if failures:
            error = interruption or MCPClientError("MCP manager cleanup failed.")
            for failure in failures:
                error.add_note(failure)
            raise error from None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc is None:
            self.close()
        else:
            try:
                self._close(exc)
            except BaseException as failure:
                exc.add_note("MCP manager cleanup also failed.")
                for note in getattr(failure, "__notes__", ()):
                    exc.add_note(note)
        return False
