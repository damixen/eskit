import asyncio
import gzip
from contextlib import aclosing, closing

import httpx2
import pytest


class Pieces(httpx2.SyncByteStream, httpx2.AsyncByteStream):
    def __init__(self, parts, fail=False):
        self.parts = parts
        self.fail = fail
        self.pulls = self.closes = 0

    def __iter__(self):
        for part in self.parts:
            self.pulls += 1
            yield part
        if self.fail:
            raise httpx2.ReadError("synthetic")

    async def __aiter__(self):
        for part in self:
            yield part

    def close(self):
        self.closes += 1

    async def aclose(self):
        self.close()


def fixture(payload, encoded=True, fail=False):
    body = gzip.compress(payload) if encoded else payload
    stream = Pieces([body[:8], body[8:17], body[17:]], fail=fail)
    return httpx2.Response(200, stream=stream, headers={
        "content-encoding": "gzip" if encoded else "identity",
        "content-type": "text/event-stream",
    }), stream


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("encoded", [False, True])
def test_chunk_parity(async_mode, encoded):
    payload = "data: héllo\n\n".encode()
    outcomes = []
    for enabled in (False, True):
        response, stream = fixture(payload, encoded)
        seen = []
        if enabled:
            response.set_decoded_body_observer(seen.append)

        async def consume():
            return [p async for p in response.aiter_bytes(4)]

        assert stream.pulls == 0 and not seen
        chunks = asyncio.run(consume()) if async_mode else list(response.iter_bytes(4))
        assert b"".join(chunks) == payload
        assert chunks[-1] == payload[-(len(payload) % 4):]
        assert seen == (chunks if enabled else [])
        outcomes.append((chunks, stream.pulls, stream.closes, response.num_bytes_downloaded))
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][2] == 1


@pytest.mark.parametrize("async_mode", [False, True])
def test_read_cache_and_raw_bypass(async_mode):
    payload = b"synthetic"
    response, stream = fixture(payload)
    seen = []
    response.set_decoded_body_observer(seen.append)
    raw, raw_stream = fixture(payload)
    raw.set_decoded_body_observer(lambda _: pytest.fail("raw path called observer"))

    async def consume():
        assert await response.aread() == await response.aread() == payload
        assert b"".join([p async for p in response.aiter_bytes(1)]) == payload
        return b"".join([p async for p in raw.aiter_raw()])

    if async_mode:
        encoded = asyncio.run(consume())
    else:
        assert response.read() == response.read() == payload
        assert b"".join(response.iter_bytes(1)) == payload
        encoded = b"".join(raw.iter_raw())
    assert gzip.decompress(encoded) == payload
    assert b"".join(seen) == payload
    assert stream.closes == raw_stream.closes == 1
    preloaded = httpx2.Response(200, content=gzip.compress(payload),
                               headers={"content-encoding": "gzip"})
    assert preloaded.content == payload
    with pytest.raises(httpx2.StreamConsumed):
        preloaded.set_decoded_body_observer(seen.append)


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("failure", ["transport", "decoder"])
def test_observer_failure_preserves_stream_error(async_mode, failure):
    response, stream = fixture(b"long enough for multiple chunks", fail=failure == "transport")
    if failure == "decoder":
        # Deliver some decoded output before a corrupt gzip footer.
        body = gzip.compress(b"a" * 50)
        stream.parts = [body[:-8], b"\xff" * 8]
    attempts = []

    def observer(chunk):
        attempts.append(chunk)
        raise ValueError("observer failure")

    response.set_decoded_body_observer(observer)
    expected = httpx2.ReadError if failure == "transport" else httpx2.DecodingError

    async def consume():
        await response.aread()

    with pytest.raises(expected):
        if async_mode:
            asyncio.run(consume())
        else:
            response.read()
    assert len(attempts) == 1
    assert stream.closes == 1


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("with_observer", [False, True])
def test_sse_early_close(async_mode, with_observer):
    frame = "data: héllo\n\n".encode()
    stream = Pieces([frame[:8], frame[8:], b"data: unused\n\n"])
    response = httpx2.Response(200, stream=stream, request=httpx2.Request("GET", "https://fixture.invalid"),
                               headers={"content-type": "text/event-stream"})
    seen = []
    if with_observer:
        response.set_decoded_body_observer(seen.append)

    async def consume():
        async with aclosing(httpx2.EventSource(response).__aiter__()) as events:
            assert (await anext(events)).data == "héllo"
            await response.aclose()

    if async_mode:
        asyncio.run(consume())
    else:
        with closing(iter(httpx2.EventSource(response))) as events:
            assert next(events).data == "héllo"
            response.close()
    assert stream.pulls == 2 and stream.closes == 1
    assert b"".join(seen) == (frame if with_observer else b"")


@pytest.mark.parametrize("async_mode", [False, True])
def test_hook_redirect_and_request_association(async_mode):
    captured = []
    streams = []

    def handler(request):
        response, stream = fixture(request.url.path.encode(), encoded=False)
        streams.append(stream)
        if request.url.path == "/start":
            response.status_code = 302
            response.headers["location"] = "/end"
        return response

    def hook(response):
        record = []
        captured.append((response.request.url.path, record))
        response.set_decoded_body_observer(record.append)
        assert not record

    async def ahook(response):
        hook(response)

    async def consume():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), follow_redirects=True,
                                     event_hooks={"response": [ahook]}) as client:
            return await client.get("https://fixture.invalid/start")

    if async_mode:
        response = asyncio.run(consume())
    else:
        with httpx2.Client(transport=httpx2.MockTransport(handler), follow_redirects=True,
                           event_hooks={"response": [hook]}) as client:
            response = client.get("https://fixture.invalid/start")
    assert response.content == b"/end" and response.history[0].content == b"/start"
    assert [(path, b"".join(parts)) for path, parts in captured] == [
        ("/start", b"/start"), ("/end", b"/end"),
    ]
    assert [s.closes for s in streams] == [1, 1]


@pytest.mark.parametrize("with_observer", [False, True])
def test_async_cancellation(with_observer):
    async def run():
        started = asyncio.Event()

        class Blocking(Pieces):
            async def __aiter__(self):
                yield b"first"
                started.set()
                await asyncio.Event().wait()

        stream = Blocking([])
        response = httpx2.Response(200, stream=stream)
        seen = []
        if with_observer:
            response.set_decoded_body_observer(seen.append)
        task = asyncio.create_task(response.aread())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stream.closes == 1 and response.is_closed
        assert seen == ([b"first"] if with_observer else [])

    asyncio.run(run())


@pytest.mark.parametrize("async_mode", [False, True])
def test_close_without_pull(async_mode):
    response, stream = fixture(b"body")
    seen = []
    response.set_decoded_body_observer(seen.append)
    if async_mode:
        asyncio.run(response.aclose())
    else:
        response.close()
    assert stream.pulls == 0 and stream.closes == 1 and not seen


@pytest.mark.parametrize("async_mode", [False, True])
def test_raising_observer_does_not_change_success(async_mode):
    payload = b"several chunks of decoded output"
    response, stream = fixture(payload, encoded=False)
    attempts = []

    def observer(chunk):
        attempts.append(chunk)
        raise RuntimeError("fixture")

    response.set_decoded_body_observer(observer)
    content = asyncio.run(response.aread()) if async_mode else response.read()
    assert content == payload and len(attempts) == stream.closes == 1
