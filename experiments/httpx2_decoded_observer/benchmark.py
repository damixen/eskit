import asyncio
import json
from statistics import median
from time import perf_counter

import httpx2


class Chunks(httpx2.SyncByteStream, httpx2.AsyncByteStream):
    def __iter__(self):
        for _ in range(40_000):
            yield b"fixed chunk"

    async def __aiter__(self):
        for chunk in self:
            yield chunk


async def run_async():
    return sum([len(chunk) async for chunk in httpx2.Response(200, stream=Chunks()).aiter_bytes()])


def measure(run):
    samples = []
    for _ in range(9):
        t = perf_counter()
        assert run() == 440_000
        samples.append(round(1000 * (perf_counter() - t), 3))
    return {"median_ms": median(samples), "samples_ms": samples}


print(json.dumps({
    "sync": measure(lambda: sum(map(len, httpx2.Response(200, stream=Chunks()).iter_bytes()))),
    "async": measure(lambda: asyncio.run(run_async())),
}))
