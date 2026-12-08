"""Synthetic SDK notification probe. Run with python -m experiments.mcp_notification_probe."""
import asyncio
from concurrent.futures import TimeoutError
from contextvars import ContextVar
import json
from queue import Empty, Queue
from threading import Event, get_ident
from time import monotonic

import httpx2
from anyio import CancelScope
from anyio.from_thread import start_blocking_portal
from pytest import MonkeyPatch

from eskit.tests.test_mcp_controlled_invocation import ID, Wire, register, run


class Stream(httpx2.AsyncByteStream):
    def __init__(self, reply):
        self.reply = reply

    async def __aiter__(self):
        token = self.reply["id"]
        notifications = [
            {"method": "notifications/progress", "params": {"progressToken": "stale", "progress": 99}},
            {"method": "notifications/progress", "params": {"progressToken": token, "progress": 1}},
            {"method": "notifications/message", "params": {"level": "info", "logger": "fixture", "data": {"n": 1}}},
        ]
        for message in notifications:
            yield frame(message)
        await asyncio.sleep(0.05)
        yield frame(self.reply)
        yield frame({"method": "notifications/progress", "params": {"progressToken": token, "progress": 2}})


def frame(message):
    return ("event: message\ndata: " + json.dumps({"jsonrpc": "2.0", **message}) + "\n\n").encode()


class NotificationWire(Wire):
    def __init__(self, modern, streaming):
        super().__init__(modern)
        self.streaming = streaming

    async def respond(self, request):
        response = await super().respond(request)
        if request.method == "POST" and json.loads(request.content)["method"] == "tools/call" and self.streaming:
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream(response.json()))
        return response


def probe(modern, streaming, future_wait, log_opt_in=False):
    wire = NotificationWire(modern, streaming)
    queue = Queue(maxsize=8)
    delivered, messages, logs = [], [], []
    owner = get_ident()

    async def progress(value, total, message):
        queue.put_nowait((value, total, message, get_ident()))

    async def logging_callback(params):
        logs.append([params.model_dump(mode="json", exclude_none=True), get_ident() != owner])

    async def handler(notification):
        root = getattr(notification, "root", notification)
        messages.append((getattr(root, "method", type(root).__name__), get_ident()))
        await original_handler(notification)

    def drain(before_result):
        while True:
            try:
                value, total, message, thread = queue.get_nowait()
            except Empty:
                break
            delivered.append([value, total, message, thread != owner, before_result])

    with MonkeyPatch.context() as patch, wire.manager(patch) as (manager, servers):
        context = register(manager, servers)
        client = manager.get(ID)
        session = client._client.session
        original_send = session.send_request
        original_handler = session._message_handler

        async def send(request, result_type, **kwargs):
            if log_opt_in:
                payload = request.model_dump(by_alias=True, mode="json", exclude_none=True)
                payload["params"]["_meta"] = {"io.modelcontextprotocol/logLevel": "info"}
                request = type(request).model_validate(payload)
            return await original_send(request, result_type, progress_callback=progress, **kwargs)

        patch.setattr(session, "send_request", send)
        patch.setattr(session, "_message_handler", handler)
        patch.setattr(session, "_logging_callback", logging_callback)
        if future_wait:
            portal = client._portal

            def wait(fn, *args):
                future = portal.start_task_soon(fn, *args)
                while True:
                    drain(not future.done())
                    try:
                        return future.result(timeout=0.005)
                    except TimeoutError:
                        if future.done():
                            return future.result()

            class ExperimentalPortal:
                call = staticmethod(wait)

            patch.setattr(client, "_portal", ExperimentalPortal())
        result = run(context, servers, manager)
        drain(False)
    (params, _), = wire.calls
    return {
        "modern": modern, "streaming": streaming, "future": future_wait, "status": result.status.value,
        "permitted": result.permitted_requests, "params": params, "methods": wire.methods,
        "log_opt_in": log_opt_in, "logging_callback": logs,
        "delivered": delivered, "message_handler": [[method, thread != owner] for method, thread in messages],
    }


def cancellation_probe():
    marker = ContextVar("marker")
    marker.set("owner")
    entered, finished = Event(), Event()

    async def task():
        value = marker.get()
        if value != "owner":
            raise AssertionError(value)
        entered.set()
        try:
            await asyncio.sleep(10)
        finally:
            with CancelScope(shield=True):
                await asyncio.sleep(0.03)
                finished.set()

    with start_blocking_portal() as portal:
        started = monotonic()
        future = portal.start_task_soon(task)
        assert entered.wait(1)
        future.cancel()
        complete_at_cancel_return = finished.is_set()
        assert finished.wait(1)
    return {"context_propagated": True, "future_canceled": future.cancelled(),
            "finally_completed_at_cancel_return": complete_at_cancel_return,
            "finally_completed_after_portal_exit": finished.is_set(), "elapsed_ms": int((monotonic() - started) * 1000)}


if __name__ == "__main__":
    for modern in (True, False):
        for streaming, future in ((True, False), (True, True), (False, True)):
            print(json.dumps(probe(modern, streaming, future)))
    print(json.dumps(probe(True, True, True, log_opt_in=True)))
    print(json.dumps(cancellation_probe()))
