"""A stand-in for an audio.cpp server doing ``task: "sep"``, on a loopback port.

It speaks the two routes the separation service calls: ``GET /health`` and ``POST /v1/tasks/run``. As the real server
does, it takes a path to a WAV on this machine in ``request.audio`` and answers ``named_audio_outputs`` with one base64
16-bit WAV per source. Each source is a constant level, so a test can tell the sources apart and check a sum of them.
"""
from __future__ import annotations

import base64
import io
import json
import struct
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LEVELS = {"drums": 1000, "bass": 2000, "other": 3000, "vocals": 4000}


def level_wav(level: int, frames: int, rate: int = 44100) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(struct.pack("<hh", level, level) * frames)
    return out.getvalue()


class FakeSeparator:
    """``with FakeSeparator() as engine:`` serves until the block ends. ``hold`` blocks each run until it is set."""

    def __init__(self, levels: dict[str, int] | None = None) -> None:
        self.levels = levels or LEVELS
        self.runs: list[dict] = []
        self.refuse: tuple[int, dict] | None = None
        self.trickle_path = ""
        self.hold = threading.Event()
        self.hold.set()
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, status, body):
                data = json.dumps(body, separators=(",", ":")).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.path == engine.trickle_path:
                    try:
                        for byte in data[:16]:
                            self.wfile.write(bytes([byte]))
                            time.sleep(0.1)
                        self.wfile.write(data[16:])
                    except OSError:
                        pass  # the client reached its deadline
                    return
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                self._json(200, {"status": "ok"}) if self.path == "/health" else self._json(404, {})

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                path = Path(body["request"]["audio"])
                with wave.open(str(path), "rb") as handle:
                    seen = {"model": body["model"], "path": path, "rate": handle.getframerate(),
                            "channels": handle.getnchannels(), "frames": handle.getnframes()}
                engine.runs.append(seen)
                engine.hold.wait(30)
                if engine.refuse is not None:
                    self._json(*engine.refuse)
                    return
                self._json(200, {"named_audio_outputs": [
                    {"id": name, "audio": base64.b64encode(level_wav(level, seen["frames"])).decode(),
                     "sample_rate": seen["rate"], "channels": 2} for name, level in engine.levels.items()],
                    "timing": {"wall_ms": 1}})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.hold.set()
        self._server.shutdown()
        self._server.server_close()
