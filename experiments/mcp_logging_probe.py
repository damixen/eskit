"""Mock-only SDK logging investigation using ESKit's existing guarded client."""
import asyncio
import json
from queue import SimpleQueue
from threading import Event, get_ident

import httpx2
from pytest import MonkeyPatch

from eskit.ai.mcp_execution import execute_mcp_tool
from eskit.clients import mcp_client
from eskit.clients.mcp_client import MCPClientError
from eskit.clients.mcp_invocation import _SCOPE
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter, MCP_PROGRESS_RECEIVED
from eskit.tests.test_mcp_controlled_invocation import ARGS, ID, NAME, Wire, register
from experiments.mcp_notification_probe import frame


def log(payload):
    return frame({"method": "notifications/message", "params": {
        "level": "info", "logger": "fixture", "data": {"phase": payload, "nested": [1, {"ok": True}]},
    }})


class Stream(httpx2.AsyncByteStream):
    def __init__(self, phase, reply=None, pause=False, idle=None):
        self.phase = phase
        self.reply = reply
        self.pause = pause
        self.closed = False
        self.idle = idle

    async def __aiter__(self):
        yield log(self.phase)
        token = (self.reply or {}).get("token")
        if token is not None:
            yield frame({"method": "notifications/progress", "params": {"progressToken": token, "progress": 1}})
        if self.idle is not None:
            while not self.idle.is_set():
                await asyncio.sleep(0.001)
            yield log("legacy_idle")
        await asyncio.sleep(2 if self.pause else 0.025)
        if self.reply:
            yield frame({key: value for key, value in self.reply.items() if key != "token"})

    async def aclose(self):
        self.closed = True


class LoggingWire(Wire):
    def __init__(self, modern, streaming, interrupt):
        super().__init__(modern, case="notification" if not modern else "success")
        self.streaming, self.interrupt = streaming, interrupt
        self.streams = []
        self.idle = Event()

    def stream(self, phase, reply=None, *, pause=False, headers=None):
        stream = Stream(phase, reply, pause, self.idle if phase == "legacy_session_get" else None)
        self.streams.append(stream)
        return httpx2.Response(200, headers={**(headers or {}), "content-type": "text/event-stream"}, stream=stream)

    async def respond(self, request):
        response = await super().respond(request)
        if request.method == "GET":
            return self.stream("legacy_session_get", pause=True)
        if request.method != "POST" or response.status_code != 200 or not self.streaming:
            return response
        body = json.loads(request.content)
        method = body["method"]
        reply = response.json()
        token = body.get("params", {}).get("_meta", {}).get("progressToken")
        if token is not None:
            reply["token"] = token
        return self.stream(method, reply, pause=self.interrupt and method == "tools/call", headers=response.headers)


def probe(modern, streaming, progress, log_level, interrupt=False, try_legacy_level=False):
    wire = LoggingWire(modern, streaming, interrupt)
    owner = get_ident()
    queued = SimpleQueue()
    observed, milestones, outcomes = [], [], []
    bus = EventBus()
    original_client = mcp_client.Client

    async def collect(params):
        queued.put({
            "params": params.model_dump(mode="json", exclude_none=True),
            "callback_on_owner": get_ident() == owner, "guard_scope_visible": _SCOPE.get() is not None,
        })

    def drain(phase):
        while not queued.empty():
            observed.append({"drain": phase, "drained_on_owner": get_ident() == owner, **queued.get_nowait()})

    def listen(event):
        if event.type_id == MCP_PROGRESS_RECEIVED:
            milestones.append("progress")
            drain("during_progress")
            if interrupt:
                raise KeyboardInterrupt

    bus.subscribe(listen)
    try:
        with MonkeyPatch.context() as patch, wire.manager(patch) as (manager, servers):
            patch.setattr(mcp_client, "Client", lambda *args, **kwargs: original_client(*args, logging_callback=collect, **kwargs))
            context = register(manager, servers)
            drain("after_discovery")
            client = manager.get(ID)
            session = client._client.session
            if try_legacy_level:
                try:
                    client._portal.call(session.set_logging_level, "info")
                except Exception as error:
                    outcomes.append(type(error).__name__)
                outcomes.append({"guard_invalidated": client._guard.invalidated})
            else:
                if log_level:
                    original = session.send_request

                    async def send(request, result, **kwargs):
                        payload = request.model_dump(by_alias=True, mode="json", exclude_none=True)
                        payload["params"].setdefault("_meta", {})["io.modelcontextprotocol/logLevel"] = log_level
                        return await original(type(request).model_validate(payload), result, **kwargs)

                    patch.setattr(session, "send_request", send)
                for attempt in range(1 if interrupt else 2):
                    if attempt and not modern:
                        wire.idle.set()
                        client._portal.call(asyncio.sleep, 0.03)
                        drain("idle_between_calls")
                    try:
                        result = execute_mcp_tool(context, servers, manager, NAME, ARGS, confirm=lambda _: True,
                                                  progress=progress, events=EventEmitter(bus))
                    except KeyboardInterrupt:
                        outcomes.append("interrupted")
                    else:
                        outcomes.append([result.status.value, result.permitted_requests])
                    drain("after_invocation")
    except MCPClientError as error:
        if not try_legacy_level:
            raise
        outcomes.append({"cleanup_error": error.reason})
    drain("after_cleanup")
    return {"modern": modern, "streaming": streaming, "progress": progress, "log_level": log_level,
            "interrupt": interrupt, "legacy_set_level": try_legacy_level, "outcomes": outcomes,
            "methods": wire.methods, "request_meta": [params.get("_meta", {}) for params, _ in wire.calls],
            "observed": observed, "milestones": milestones,
            "stream_closed": [[stream.phase, stream.closed] for stream in wire.streams]}


if __name__ == "__main__":
    for modern, streaming, progress, level, interrupt, legacy in [
        (True, True, False, None, False, False), (True, True, True, "info", False, False),
        (True, False, True, "info", False, False), (False, True, False, None, False, False),
        (False, True, True, None, False, False), (False, False, False, None, False, False),
        (True, True, True, "info", True, False), (False, False, False, None, False, True),
    ]:
        print(json.dumps(probe(modern, streaming, progress, level, interrupt, legacy)))
