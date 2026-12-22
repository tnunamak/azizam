"""The stand-in separator as a process of its own, for the browser journey (web/e2e/song-parts.spec.ts):

    python -m uvicorn tests.support.stems_engine_app:app --port <port> --lifespan off

It differs from the in-process engine in three ways a person can see: the parts can be heard and belong to their song
(another song gives other files), the model decides how many there are, and a split goes on until the test says it is finished (``POST /test/finish``).
"""
from __future__ import annotations

import io
import math
import struct
import wave

from tests.support.stems_engine import STEMS, StemsEngine

RATE, SECONDS = 8000, 6


def tone_wav(index: int, base: int = 110) -> bytes:
    """Six seconds of a tone that swells ``index + 2`` times, so each part looks and sounds like itself."""
    samples = bytearray()
    for n in range(RATE * SECONDS):
        at = n / RATE
        swell = 0.15 + 0.85 * abs(math.sin(math.pi * (index + 2) * at / SECONDS)) ** (1 + index % 3)
        samples += struct.pack("<h", int(9000 * swell * math.sin(2 * math.pi * base * (index + 1) * at)))
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(RATE)
        file.writeframes(bytes(samples))
    return out.getvalue()


class ListenableStems(StemsEngine):
    def __init__(self) -> None:
        super().__init__()
        self.models = ["two-parts", "four-parts"]
        self.base = 110

    def files(self) -> dict[str, bytes]:
        return {name: tone_wav(index, self.base) for index, name in enumerate(self.stems)}

    async def __call__(self, scope, receive, send):
        if (scope["method"], scope["path"]) == ("POST", "/test/finish"):
            self.state = "ready"
            await self._reply(send, 200, b"{}", "application/json")
            return
        await super().__call__(scope, receive, send)
        if (scope["method"], scope["path"]) == ("POST", "/v1/separate"):
            self.state = "working"
            self.base = 90 + sum(self.submits[-1]["audio"]["bytes"]) % 60
            self.stems = STEMS[2 if self.submits[-1]["model"]["bytes"] == b"two-parts" else 4]


app = ListenableStems()
