"""A fake live-transcription engine: a real local HTTP/1.1 server (loopback, ephemeral port).

It speaks the ``live-pcm-sse`` shape (docs/design/REALTIME_TRANSCRIPTION.md, 3.3): one POST per item with a raw PCM
body sent chunked, and an SSE answer that starts *before* the body ends. It records, for every request, the
bytes it received, whether the terminating chunk arrived (``terminated``) and whether the client cut the
connection instead (``cut``), so a test can say what the gateway sent and how it ended.

Scripted text is keyed to received byte offsets: ``script`` is a list of ``(offset, text)``; when the body
reaches ``offset`` bytes the engine writes ``text`` as one SSE event. Without a script it says ``word0``,
``word1`` ... every ``bytes_per_word`` bytes.

Modes:
  ``settled``                 ``transcript.text.delta`` events (append-only text); ``done`` carries the joined text.
  ``partials``                ``transcript.text.partial`` events (each replaces the last); ``done`` carries the final.
  ``fail_after_first_delta``  after the first delta the stream carries an ``error`` event and ends.
  ``slow``                    ``settled`` with ``delay_s`` before every event.
  ``status``                  answers ``status_code`` with a small JSON error before any stream.
  ``hang``                    reads the body but never answers; ``client_closed`` shows when the client gave up.
  ``keepalives``              answers 200 and then sends only comment lines, without end.
  ``truncated``               answers 200 and ends the response at once, with no event and no final.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

import h11


@dataclass
class LiveRequest:
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytearray = field(default_factory=bytearray)
    body_chunks: list[int] = field(default_factory=list)
    terminated: bool = False  # the terminating chunk arrived: a real end of audio
    client_closed: bool = False  # ``hang`` mode: the client closed the connection after the end of its body
    cut: bool = False  # the connection ended without it
    finished: bool = False  # the response is complete or the request is over
    started_at: float = field(default_factory=time.monotonic)
    first_body_at: float | None = None
    sent_events: list[tuple[float, str]] = field(default_factory=list)  # (monotonic time, event type)
    body_len_at_event: list[int] = field(default_factory=list)  # body bytes seen when each event was written


class FakeLiveEngine:
    def __init__(
        self, *, mode: str = "settled", script: list[tuple[int, str]] | None = None, bytes_per_word: int = 6400,
        delay_s: float = 0.0, status_code: int = 503, fail_text: str = "engine stopped",
    ) -> None:
        self.mode, self.script, self.bytes_per_word = mode, script, bytes_per_word
        self.delay_s, self.status_code, self.fail_text = delay_s, status_code, fail_text
        self.requests: list[LiveRequest] = []
        self.open_requests = 0
        self.max_open_requests = 0
        self._server: asyncio.AbstractServer | None = None
        self._handlers: set[asyncio.Task] = set()
        self.port = 0

    async def start(self) -> "FakeLiveEngine":
        self._server = await asyncio.start_server(self._on_connection, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._handlers):
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()

    async def __aenter__(self) -> "FakeLiveEngine":
        return await self.start()

    async def __aexit__(self, *exc) -> None:
        await self.stop()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def _on_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._handlers.add(task)
        try:
            await self._serve(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, h11.ProtocolError):
            pass
        finally:
            self._handlers.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001 - the peer may already be gone
                pass

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h11.Connection(h11.SERVER)
        request: LiveRequest | None = None
        sent_words = 0
        response_started = False
        failed = False
        words: list[str] = []
        pending_script = sorted(self.script) if self.script is not None else None

        def next_word() -> str:
            return f"word{len(words)}"

        async def emit(kind: str, payload: dict) -> None:
            nonlocal response_started
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            if not response_started:
                writer.write(conn.send(h11.Response(status_code=200, headers=[
                    ("content-type", "text/event-stream"), ("cache-control", "no-cache")])))
                response_started = True
            writer.write(conn.send(h11.Data(data=f"data: {json.dumps(payload)}\n\n".encode())))
            await writer.drain()
            request.sent_events.append((time.monotonic(), kind))
            request.body_len_at_event.append(len(request.body))

        self.open_requests += 1
        self.max_open_requests = max(self.max_open_requests, self.open_requests)
        try:
            while True:
                event = conn.next_event()
                if event is h11.NEED_DATA:
                    data = await reader.read(65536)
                    if not data:
                        if request is not None and not request.terminated:
                            request.cut = True
                        return
                    conn.receive_data(data)
                    continue
                if isinstance(event, h11.Request):
                    target = urlsplit(event.target.decode())
                    request = LiveRequest(
                        path=target.path, query=dict(parse_qsl(target.query)),
                        headers={k.decode().lower(): v.decode() for k, v in event.headers},
                    )
                    self.requests.append(request)
                    if self.mode == "truncated":
                        writer.write(conn.send(h11.Response(status_code=200, headers=[
                            ("content-type", "text/event-stream"), ("content-length", "0")])))
                        writer.write(conn.send(h11.EndOfMessage()))
                        await writer.drain()
                        request.finished = True
                        return
                    if self.mode == "keepalives":
                        writer.write(conn.send(h11.Response(status_code=200, headers=[("content-type", "text/event-stream")])))
                        while True:
                            writer.write(conn.send(h11.Data(data=b": keepalive\n\n" * 64)))
                            await writer.drain()
                            await asyncio.sleep(0)
                    if self.mode == "status":
                        body = json.dumps({"error": {"message": self.fail_text}}).encode()
                        writer.write(conn.send(h11.Response(status_code=self.status_code, headers=[
                            ("content-type", "application/json"), ("content-length", str(len(body)))])))
                        writer.write(conn.send(h11.Data(data=body)))
                        writer.write(conn.send(h11.EndOfMessage()))
                        await writer.drain()
                        request.finished = True
                        return
                elif isinstance(event, h11.Data):
                    if request.first_body_at is None:
                        request.first_body_at = time.monotonic()
                    request.body += event.data
                    request.body_chunks.append(len(event.data))
                    if failed:
                        continue
                    while True:
                        if pending_script is not None:
                            if not pending_script or len(request.body) < pending_script[0][0]:
                                break
                            text = pending_script.pop(0)[1]
                        else:
                            if len(request.body) < (sent_words + 1) * self.bytes_per_word:
                                break
                            text = next_word()
                            sent_words += 1
                        words.append(text)
                        if self.mode == "partials":
                            await emit("partial", {"type": "transcript.text.partial", "text": " ".join(words)})
                        else:
                            await emit("delta", {"type": "transcript.text.delta", "delta": text if len(words) == 1 else " " + text})
                        if self.mode == "fail_after_first_delta":
                            await emit("error", {"type": "error", "error": {"message": self.fail_text}})
                            failed = True
                            break
                elif isinstance(event, h11.EndOfMessage):
                    request.terminated = True
                    if self.mode == "hang":
                        while await reader.read(65536):
                            pass
                        request.client_closed = True
                        return
                    if not failed:
                        await emit("done", {"type": "transcript.text.done", "text": " ".join(words)})
                        if not response_started:  # pragma: no cover - emit always starts it
                            return
                    writer.write(conn.send(h11.Data(data=b"data: [DONE]\n\n")))
                    writer.write(conn.send(h11.EndOfMessage()))
                    await writer.drain()
                    request.finished = True
                    return
                elif isinstance(event, h11.ConnectionClosed):
                    return
        finally:
            self.open_requests -= 1
            if request is not None:
                if not request.terminated and not request.finished:
                    request.cut = True  # a reset, or any end before the terminating chunk, is a cut body
                request.finished = True


class ThreadedFakeLiveEngine:
    """The fake engine on its own thread and event loop, for tests whose gateway runs on another loop (a TestClient)."""

    def __init__(self, **options) -> None:
        self.engine = FakeLiveEngine(**options)
        self._loop = asyncio.new_event_loop()
        self._thread = None

    def start(self) -> "ThreadedFakeLiveEngine":
        import threading
        self._thread = threading.Thread(target=self._loop.run_forever, name="fake-live-engine", daemon=True)
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.engine.start(), self._loop).result(10)
        return self

    def stop(self) -> None:
        asyncio.run_coroutine_threadsafe(self.engine.stop(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(10)
        self._loop.close()

    @property
    def port(self) -> int:
        return self.engine.port

    @property
    def requests(self) -> list[LiveRequest]:
        return self.engine.requests
