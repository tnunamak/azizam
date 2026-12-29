"""Live transcription adapters (``executor: adapter:live-pcm-sse``), behind the adapter interface.

One reviewed adapter per engine wire shape (docs/design/REALTIME_TRANSCRIPTION.md, 3.1). This module holds the
``live-pcm-sse`` shape: one HTTP/1.1 request per item, raw PCM sent as a chunked request body while it arrives, and
server-sent events read back from the same connection *before the body ends*. The operation is ``stt.live``;
``invoke`` returns a ``LiveTurn`` for one item (or one piece of an item).

Why this module speaks HTTP/1.1 itself. The shape needs full duplex: deltas must arrive while the body is still
being sent. httpx (through httpcore) writes the whole request body before it reads any response, so a delta reaches the
caller only after the end of audio. A loopback experiment against a real local HTTP/1.1 server showed this (design
3.3). h11, which httpx already depends on, speaks the wire; the sockets are asyncio streams. The adapter keeps its own
sockets, like the node-graph adapter, so it serves local engines only: a connection marked remote, or bound to a remote
capability, is refused.

The adapter never names an engine, a host or a path in a failure it reports: a ``Failure`` carries a stable code and a
fixed sentence.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Mapping, Protocol
from urllib.parse import urlencode, urlsplit

import h11

from gateway import engine_egress, stt_chunking
from gateway.engine_protocol import bound_wire
from gateway.engine_protocol.adapter import ADAPTER_INTERFACE_VERSION, AdapterOrigin
from gateway.engine_protocol.description import ProtocolDescription, load_shipped_description, shipped_for_implementation
from gateway.engine_protocol.errors import UnknownOperation, UnsupportedByAdapter
from gateway.engine_protocol.types import AssetRef, CanonicalRequest, Connection, Health, Inventory, JobEvent, JobRef, JobStatus

_DEFAULT_PROTOCOL = shipped_for_implementation("live_pcm_sse")
ADAPTER_ID = _DEFAULT_PROTOCOL.adapter_identity
OPERATION = "stt.live"
DEFAULT_PATH = "/v1/audio/transcriptions/live"
_DEFAULT_LABEL = "live transcription engine"
_NO_JOBS = "A live transcription is one open request; it has no job."
# One SSE line from an engine is a short JSON event; a line past this is not one.
MAX_LINE_BYTES = 1024 * 1024
# A failed engine answer is read only to end the request cleanly; none of it is passed on.
MAX_ERROR_BODY_BYTES = 64 * 1024
SEND_TIMEOUT_S = 30.0
MAX_PENDING_EVENTS = 64
# A query the record supplies as data may not replace one the adapter sets.
_CORE_QUERY = ("model", "sample_rate", "channels", "sample_format", "language", "prompt")


@dataclass(frozen=True)
class Delta:
    """Settled text: append it."""

    text: str


@dataclass(frozen=True)
class Partial:
    """Provisional text: it replaces the last provisional text and may still change."""

    text: str


@dataclass(frozen=True)
class Final:
    """The engine's final text for the item (or piece)."""

    text: str


@dataclass(frozen=True)
class Failure:
    """The engine could not produce the item. ``message`` names no engine, host or path."""

    code: str
    message: str


LiveEvent = Delta | Partial | Final | Failure


class LiveTurn(Protocol):
    """One item's engine request (design 2.2)."""

    async def send(self, pcm: bytes) -> None: ...      # mono s16le at the record's input rate

    async def finish(self) -> None: ...                # end of audio for this item

    async def abort(self) -> None: ...                 # cut: no final may be produced

    def events(self) -> AsyncIterator[LiveEvent]: ...  # ends after Final, after Failure, or after abort


@dataclass(kw_only=True)
class LiveTurnRequest(CanonicalRequest):
    """What core decides for one live request. ``model`` is the engine's own model id."""

    model: str = ""
    input_rate: int = 16000
    language: str | None = None
    prompt: str | None = None
    path: str = DEFAULT_PATH
    query: Mapping[str, str] = field(default_factory=dict)
    deadline_at: float | None = None    # monotonic; the request ends with a Failure after it


_STATUS_FAILURES = (
    (lambda status: status in (408, 504), "engine_timeout", "The transcription engine did not answer in time."),
    (lambda status: status in (429, 502, 503), "engine_unavailable", "The transcription engine is not available."),
    (lambda status: 400 <= status < 500, "engine_rejected", "The transcription engine refused this audio."),
    (lambda status: True, "engine_error", "The transcription engine failed."),
)


def _status_failure(status: int) -> Failure:
    for matches, code, message in _STATUS_FAILURES:
        if matches(status):
            return Failure(code, message)
    raise AssertionError("unreachable")  # pragma: no cover - the last row matches every status


_LOST = Failure("engine_connection_lost", "The transcription engine dropped the connection.")
_TIMEOUT = Failure("engine_timeout", "The transcription engine did not answer in time.")
_BAD_STREAM = Failure("engine_bad_stream", "The transcription engine sent an answer that could not be read.")
_ENGINE_FAILED = Failure("engine_error", "The transcription engine failed.")
_ENDED_EARLY = Failure("engine_ended_early", "The transcription engine ended without a final transcript.")


def _query_string(request: LiveTurnRequest) -> str:
    pairs: list[tuple[str, str]] = [
        ("model", request.model), ("sample_rate", str(request.input_rate)), ("channels", "1"), ("sample_format", "s16le"),
    ]
    if request.language:
        pairs.append(("language", request.language))
    if request.prompt:
        pairs.append(("prompt", request.prompt))
    pairs += [(str(name), str(value)) for name, value in request.query.items() if name not in _CORE_QUERY]
    return urlencode(pairs)


class _SseTurn:
    """One open request: the body goes out through ``send``/``finish``, events come back from a reader task."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, wire: h11.Connection, *,
                 deadline_at: float | None, release: contextlib.AsyncExitStack) -> None:
        self._reader, self._writer, self._wire = reader, writer, wire
        self._deadline_at = deadline_at
        self._release = release
        # Reserve space for a failure and the end marker even when the client has stopped reading.
        self._queue: asyncio.Queue[LiveEvent | None] = asyncio.Queue(maxsize=MAX_PENDING_EVENTS + 2)
        self._space = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._finished = False       # the terminating chunk was written
        self._ended = False          # a terminal event (or the end marker) was queued
        self._closed = False
        self._saw_final = False
        self._status: int | None = None
        self._error_body = 0
        self._buffer = bytearray()
        self._data_lines: list[str] = []
        self._event_name = ""
        self._reader_task = asyncio.create_task(self._read())

    # -- the body ---------------------------------------------------------------------------------------------------

    async def send(self, pcm: bytes) -> None:
        if not pcm or self._finished or self._ended or self._closed:
            return
        async with self._send_lock:
            if self._finished or self._ended or self._closed:
                return
            try:
                self._writer.write(self._wire.send(h11.Data(data=pcm)) or b"")
                await asyncio.wait_for(self._writer.drain(), SEND_TIMEOUT_S)
            except asyncio.TimeoutError:
                await self._end(_TIMEOUT)
            except (ConnectionError, OSError, RuntimeError, h11.ProtocolError):
                await self._end(_LOST)

    async def finish(self) -> None:
        async with self._send_lock:
            if self._finished or self._closed:
                return
            self._finished = True
            if self._ended:
                return
            try:
                self._writer.write(self._wire.send(h11.EndOfMessage()) or b"")
                await asyncio.wait_for(self._writer.drain(), SEND_TIMEOUT_S)
            except asyncio.TimeoutError:
                await self._end(_TIMEOUT)
            except (ConnectionError, OSError, RuntimeError, h11.ProtocolError):
                await self._end(_LOST)

    async def abort(self) -> None:
        """Cut the connection without the terminating chunk: the engine treats the audio as cut, never as a final."""
        await self._end()

    def events(self) -> AsyncIterator[LiveEvent]:
        return self._events()

    async def _events(self) -> AsyncIterator[LiveEvent]:
        while True:
            event = await self._queue.get()
            self._space.set()
            if event is None:
                return
            yield event

    # -- the answer -------------------------------------------------------------------------------------------------

    async def _end(self, failure: Failure | None = None) -> None:
        """Queue the last event (a failure, or nothing) once, and release the connection."""
        if not self._ended:
            self._ended = True
            if failure is not None:
                self._queue.put_nowait(failure)
            self._queue.put_nowait(None)
        await self._close()

    async def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if asyncio.current_task() is not self._reader_task:
            self._reader_task.cancel()
        with contextlib.suppress(Exception):
            self._writer.close()
        try:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._writer.wait_closed(), 2.0)
        finally:
            await self._release.aclose()

    async def _read(self) -> None:
        try:
            while not self._ended:
                event = self._wire.next_event()
                if event is h11.NEED_DATA:
                    timeout = None if self._deadline_at is None else self._deadline_at - time.monotonic()
                    if timeout is not None and timeout <= 0:  # also when an engine keeps sending keepalives
                        raise asyncio.TimeoutError
                    data = await asyncio.wait_for(self._reader.read(65536), timeout)
                    self._wire.receive_data(data)  # b"" is the end of the stream
                    continue
                if event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                    break
                if isinstance(event, h11.Response):
                    self._status = event.status_code
                elif isinstance(event, h11.Data):
                    if self._status == 200:
                        await self._feed(bytes(event.data))
                    else:
                        self._error_body += len(event.data)
                        if self._error_body > MAX_ERROR_BODY_BYTES:
                            break
                elif isinstance(event, h11.EndOfMessage):
                    break
            await self._finish_answer()
        except asyncio.TimeoutError:
            await self._end(_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError, h11.ProtocolError):
            await self._end(_LOST)
        except Exception:  # noqa: BLE001 - the reader must end the request however it fails
            await self._end(_BAD_STREAM)
        await self._close()  # idempotent: the request is over, whichever way it ended

    async def _finish_answer(self) -> None:
        if self._ended:
            return
        if self._status is None:
            await self._end(_LOST)
        elif self._status != 200:
            await self._end(_status_failure(self._status))
        elif self._saw_final:
            await self._end()
        else:
            await self._end(_ENDED_EARLY)

    # -- server-sent events -----------------------------------------------------------------------------------------

    async def _feed(self, data: bytes) -> None:
        self._buffer += data
        while not self._ended:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                if len(self._buffer) > MAX_LINE_BYTES:
                    self._fail(_BAD_STREAM)
                return
            line = bytes(self._buffer[:newline]).rstrip(b"\r").decode("utf-8", "replace")
            del self._buffer[:newline + 1]
            await self._line(line)

    async def _line(self, line: str) -> None:
        if line == "":
            data, name = "\n".join(self._data_lines), self._event_name
            self._data_lines, self._event_name = [], ""
            if data:
                await self._dispatch(name, data)
        elif line.startswith("data:"):
            self._data_lines.append(line[5:].removeprefix(" "))
        elif line.startswith("event:"):
            self._event_name = line[6:].strip()

    def _fail(self, failure: Failure) -> None:
        if not self._ended:
            self._ended = True
            self._queue.put_nowait(failure)
            self._queue.put_nowait(None)

    async def _settled(self, event: Delta | Final) -> None:
        # One socket read can contain hundreds of settled words. Give an active
        # reader time to catch up, keeping the last two slots for errors and EOF.
        if self._queue.qsize() >= MAX_PENDING_EVENTS:
            self._space.clear()
            timeout = SEND_TIMEOUT_S
            if self._deadline_at is not None:
                timeout = min(timeout, self._deadline_at - time.monotonic())
            await asyncio.wait_for(self._space.wait(), timeout)
        self._queue.put_nowait(event)

    async def _dispatch(self, name: str, data: str) -> None:
        if data.strip() == "[DONE]":
            if self._saw_final:
                self._ended = True
                self._queue.put_nowait(None)
            else:
                self._fail(_ENDED_EARLY)
            return
        try:
            event = json.loads(data)
        except ValueError:
            self._fail(_BAD_STREAM)
            return
        kind = event.get("type") if isinstance(event, dict) else None
        if name == "error" or kind == "error":
            self._fail(_ENGINE_FAILED)
        elif kind == "transcript.text.partial" and isinstance(event.get("text"), str):
            # Revisions replace earlier text. Leave room for the authoritative final.
            if self._queue.qsize() < MAX_PENDING_EVENTS - 1:
                self._queue.put_nowait(Partial(event["text"]))
        elif kind == "transcript.text.delta" and isinstance(event.get("delta"), str):
            await self._settled(Delta(event["delta"]))
        elif kind == "transcript.text.done" and isinstance(event.get("text"), str):
            self._saw_final = True
            await self._settled(Final(event["text"]))
        # any other event kind (a progress or keep-alive row) carries no transcript


class LivePcmSseAdapter:
    interface_version = ADAPTER_INTERFACE_VERSION

    def __init__(self, description: ProtocolDescription | None = None) -> None:
        description = description if description is not None else load_shipped_description(_DEFAULT_PROTOCOL.id)
        self.adapter_id = description.adapter_identity
        self.built_from = AdapterOrigin.of(description)
        self.label = description.label or _DEFAULT_LABEL

    async def health(self, conn: Connection) -> Health:
        return Health("unknown", "Readiness of this engine is observed by its lifecycle driver, not by this adapter.")

    async def inventory(self, conn: Connection) -> Inventory:
        raise UnsupportedByAdapter("The live transcription adapter lists no inventory.")

    async def invoke(self, conn: Connection, op: str, request: CanonicalRequest) -> LiveTurn:  # type: ignore[override]
        if op != OPERATION:
            raise UnknownOperation(f"The live transcription adapter has no operation '{op}'.")
        if not isinstance(request, LiveTurnRequest):
            raise UnsupportedByAdapter("A live transcription takes a LiveTurnRequest.")
        # This adapter keeps its own sockets, so it cannot carry the remote guard: a remote connection is refused.
        if bound_wire.bound_transport(conn) is not None:
            from gateway.remote_engine import refused
            raise refused()
        parts = urlsplit(conn.address)
        host, secure = parts.hostname or "", parts.scheme == "https"
        port = parts.port or (443 if secure else 80)
        release = contextlib.AsyncExitStack()
        # The same unload gate and in-flight count the guarded httpx client gives every request to this engine.
        await release.enter_async_context(engine_egress.count_request(host, port, parts.scheme))
        try:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port, ssl=ssl.create_default_context() if secure else None,
                                            server_hostname=host if secure else None),
                    conn.timeouts.connect_s)
            except asyncio.TimeoutError as error:
                raise stt_chunking.SttBackendTimeout(f"{self.label} timed out") from error
            except (ConnectionError, OSError) as error:
                raise stt_chunking.SttBackendUnavailable(f"{self.label} is unavailable") from error
            wire = h11.Connection(h11.CLIENT)
            target = f"{(parts.path or '').rstrip('/')}{request.path}?{_query_string(request)}"
            try:
                writer.write(wire.send(h11.Request(method="POST", target=target, headers=[
                    ("Host", parts.netloc), ("Content-Type", "application/octet-stream"), ("Accept", "text/event-stream"),
                    ("Transfer-Encoding", "chunked"), ("Connection", "close")])) or b"")
                await asyncio.wait_for(writer.drain(), conn.timeouts.connect_s)
            except BaseException as error:   # a cancelled invoke must not leave the socket open either
                with contextlib.suppress(Exception):
                    writer.close()
                if isinstance(error, (ConnectionError, OSError, asyncio.TimeoutError, h11.ProtocolError)):
                    raise stt_chunking.SttBackendConnectionLost(f"{self.label} dropped the connection") from error
                raise
        except BaseException:
            await release.aclose()
            raise
        return _SseTurn(reader, writer, wire, deadline_at=request.deadline_at, release=release)

    async def submit(self, conn: Connection, op: str, request: CanonicalRequest) -> JobRef:
        raise UnsupportedByAdapter(_NO_JOBS)

    async def poll(self, conn: Connection, ref: JobRef) -> JobStatus:
        raise UnsupportedByAdapter(_NO_JOBS)

    async def events(self, conn: Connection, ref: JobRef) -> AsyncIterator[JobEvent]:
        raise UnsupportedByAdapter(_NO_JOBS)
        yield  # pragma: no cover

    async def cancel(self, conn: Connection, ref: JobRef) -> None:
        raise UnsupportedByAdapter(_NO_JOBS)

    async def recover(self, conn: Connection, ref: JobRef) -> JobStatus | None:
        raise UnsupportedByAdapter(_NO_JOBS)

    async def fetch_assets(self, conn: Connection, ref: JobRef, status: JobStatus) -> tuple[AssetRef, ...]:
        raise UnsupportedByAdapter(_NO_JOBS)
