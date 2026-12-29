"""The OpenAI Realtime transcription session (GA), served by the gateway itself.

``GET /v1/realtime?intent=transcription`` is this module: session state, the audio path, the two turn modes (manual
commit and ``server_vad``), item ids, events, errors and the records receipts are built from
(docs/design/REALTIME_TRANSCRIPTION.md, sections 1, 2, 4 and 7). The relay to the speech-to-speech service
(``realtime_proxy.py``) keeps every other ``/v1/realtime`` connection.

This module imports nothing from ``proxy``. Everything outside the protocol is behind a seam that ``proxy.py`` fills in
(or a test fills in with a fake):

* ``SessionDeps.choose_model`` resolves and checks a model name (the alias table and the model-level policy);
* ``SessionDeps.open_turn`` opens one engine request for an item and returns a ``LiveTurn`` (the adapter);
* ``SessionDeps.make_vad`` makes the per-stream voice-activity detector (``Vad``);
* ``SessionDeps.record_turn`` and ``record_session`` receive the facts a receipt is built from.

The session is the state machine of design 2.3. Row numbers in the comments are that table's rows.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import math
import secrets
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from gateway.engine_protocol.live_stt import Delta, Failure, Final, LiveTurn, Partial
from gateway.pcm_resample import Resampler, make_resampler
from gateway.transcription_text import join_transcription_text

SESSION_ORIGINAL_RATE = 24000
ACCEPTED_RATES = (16000, 24000, 48000)
VAD_RATE = 16000
MIN_COMMIT_MS = 100
MAX_APPEND_BYTES = 15 * 1024 * 1024
KEPT_SETTLED_ITEMS = 64
DEFAULT_THRESHOLD, DEFAULT_PREFIX_MS, DEFAULT_SILENCE_MS = 0.5, 300, 500
NEG_THRESHOLD_GAP = 0.15
ONSET_WINDOWS = 2
SESSION_SECONDS = 3600
INVALID_REQUEST = "invalid_request_error"
SERVER_ERROR = "server_error"
IGNORED_INPUTS = ("keywords", "delay", "noise_reduction")
_PARAM = "session.audio.input"
AUDIO = "audio"   # the wire field that carries base64 PCM, and the receipt input name for it


class SessionRefused(Exception):
    """A client mistake or refusal, said as one ``error`` event; the session stays open."""

    def __init__(self, code: str, message: str, param: str | None = None, error_type: str = INVALID_REQUEST) -> None:
        super().__init__(message)
        self.code, self.message, self.param, self.error_type = code, message, param, error_type


class EngineOpenFailure(Exception):
    """An engine request could not be opened for an item; the item fails when it is committed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class ModelChoice:
    """What a model name resolved to: the data core needs, never an engine name."""

    model: str
    server_vad_default: bool = True   # the alias row's default turn mode (data); False means manual commit
    service_id: str = ""


@dataclass(frozen=True)
class TurnPlan:
    """What core knows when an item's first audio arrives."""

    item_id: str
    model: str
    language: str | None
    prompt: str | None


@dataclass(frozen=True)
class OpenedTurn:
    turn: LiveTurn
    input_rate: int = 16000     # the rate the engine wants; core resamples to it
    backend: str = ""
    shape: str = ""
    resolved_model: str = ""
    max_request_seconds: float | None = None   # the record's cap on audio in one request; None = the session default
    answered: asyncio.Event = field(default_factory=asyncio.Event, compare=False)


class Vad(Protocol):
    """One stream's voice-activity detector, run on 16 kHz mono s16le windows of ``window_samples`` samples."""

    window_samples: int

    async def probabilities(self, windows: Sequence[bytes]) -> Sequence[float]: ...


@dataclass(frozen=True)
class TurnRecord:
    """What a turn receipt is built from. Never audio and never transcript text."""

    item_id: str
    status: str                  # succeeded | failed | cancelled
    requested_model: str
    resolved_model: str
    backend: str
    shape: str
    engine_requests: int
    audio_bytes: int             # bytes sent to the engine
    audio_seconds: float
    first_delta_ms: int | None   # first audio sent -> first delta
    commit_to_final_ms: int | None
    started_at_ms: int | None    # wall clock, first audio sent to the engine
    first_output_at_ms: int | None
    finished_at_ms: int | None
    revisions: int
    accepted_inputs: tuple[str, ...]
    ignored_inputs: tuple[str, ...]
    error_code: str | None = None


@dataclass(frozen=True)
class SessionRecord:
    turn_mode: str
    input_rate: int
    items_committed: int
    items_failed: int
    items_abandoned: int
    audio_bytes_in: int
    audio_seconds_in: float
    close_code: int | None
    close_reason: str
    revisions: int
    status: str                  # succeeded | cancelled | failed
    duration_ms: int


@dataclass(frozen=True)
class SessionDeps:
    default_model: str
    choose_model: Callable[[str], ModelChoice]
    open_turn: Callable[[TurnPlan], Awaitable[OpenedTurn]]
    make_vad: Callable[[], Vad]
    vad_available: bool = True              # False until a detector ships: server_vad is refused and manual commit is the default
    record_turn: Callable[[TurnRecord], None] = lambda record: None
    record_session: Callable[[SessionRecord], None] = lambda record: None
    final_wait_s: float = 25.0              # design 1.7: after commit, the engine's final is awaited this long
    max_request_seconds: float = 600.0      # design 1.7: one engine request carries at most this much audio
    idle_rotate_s: float = 20.0             # design 1.7: a manual item with no audio this long ends its engine request
    session_seconds: float = SESSION_SECONDS  # design 1.7: a session ends at this age, whatever the client does
    idle_close_s: float = 900.0             # design 1.7: a session whose client sends nothing this long ends
    send_timeout_s: float = 30.0            # a client that stops reading cannot hold the engine indefinitely
    ending_wait_s: float = 5.0              # design 1.6: at either limit, speech already received has this long to finish
    clock: Callable[[], float] = time.monotonic
    wall_ms: Callable[[], int] = lambda: int(time.time() * 1000)


@dataclass(frozen=True)
class TurnDetection:
    threshold: float = DEFAULT_THRESHOLD
    prefix_padding_ms: int = DEFAULT_PREFIX_MS
    silence_duration_ms: int = DEFAULT_SILENCE_MS

    def as_event(self) -> dict[str, Any]:
        return {"type": "server_vad", "threshold": self.threshold, "prefix_padding_ms": self.prefix_padding_ms,
                "silence_duration_ms": self.silence_duration_ms}


@dataclass(frozen=True)
class Config:
    model: str
    rate: int = SESSION_ORIGINAL_RATE
    language: str | None = None
    languages: tuple[str, ...] | None = None
    prompt: str | None = None
    keywords: Any = None
    delay: Any = None
    noise_reduction: Any = None
    turn_detection: TurnDetection | None = None
    turn_detection_explicit: bool = False
    include: tuple[str, ...] | None = None


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clean_text(value: Any, param: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SessionRefused("invalid_type", "Expected a string.", param)
    return value


def parse_session_update(update: Any, current: Config, choose_model: Callable[[str], ModelChoice], vad_available: bool = True) -> Config:
    """The effective config after ``update``, or a ``SessionRefused`` that changes nothing (OpenAI's merge rule)."""
    if not isinstance(update, Mapping):
        raise SessionRefused("missing_required_parameter", "The 'session' field is required.", "session")
    if update.get("type") != "transcription":
        raise SessionRefused("invalid_value", "session.type must be 'transcription'.", "session.type")
    config = current
    audio = update.get(AUDIO)
    audio_input: Mapping[str, Any] = {}
    if audio is not None:
        if not isinstance(audio, Mapping) or not isinstance(audio.get("input", {}), Mapping):
            raise SessionRefused("invalid_type", "Expected an object.", "session.audio")
        audio_input = audio.get("input") or {}
    fmt = audio_input.get("format")
    if fmt is not None:
        if not isinstance(fmt, Mapping):
            raise SessionRefused("invalid_type", "Expected an object.", f"{_PARAM}.format")
        if fmt.get("type", "audio/pcm") != "audio/pcm":
            raise SessionRefused("invalid_value", "Only audio/pcm is accepted.", f"{_PARAM}.format.type")
        rate = fmt.get("rate", SESSION_ORIGINAL_RATE)
        if not _is_int(rate) or rate not in ACCEPTED_RATES:
            raise SessionRefused("invalid_value", f"The rate must be one of {', '.join(map(str, ACCEPTED_RATES))}.", f"{_PARAM}.format.rate")
        config = replace(config, rate=rate)
    transcription = audio_input.get("transcription")
    model_changed = False
    if transcription is not None:
        if not isinstance(transcription, Mapping):
            raise SessionRefused("invalid_type", "Expected an object.", f"{_PARAM}.transcription")
        param = f"{_PARAM}.transcription"
        if "language" in transcription and "languages" in transcription and transcription["language"] is not None and transcription["languages"] is not None:
            raise SessionRefused("invalid_value", "Send either language or languages, not both.", f"{param}.languages")
        if "model" in transcription:
            name = transcription["model"]
            if not isinstance(name, str) or not name:
                raise SessionRefused("invalid_type", "Expected a model name.", f"{param}.model")
            try:
                choose_model(name)
            except SessionRefused as refused:
                raise SessionRefused(refused.code, refused.message, f"{param}.model", refused.error_type) from None
            model_changed = name != config.model
            config = replace(config, model=name)
        if "language" in transcription:
            config = replace(config, language=_clean_text(transcription["language"], f"{param}.language"), languages=None)
        if "languages" in transcription:
            languages = transcription["languages"]
            if languages is not None and (not isinstance(languages, list) or not all(isinstance(x, str) for x in languages)):
                raise SessionRefused("invalid_type", "Expected a list of language codes.", f"{param}.languages")
            config = replace(config, languages=None if languages is None else tuple(languages), language=None)
        if "prompt" in transcription:
            config = replace(config, prompt=_clean_text(transcription["prompt"], f"{param}.prompt"))
        if "keywords" in transcription:
            config = replace(config, keywords=transcription["keywords"])
        if "delay" in transcription:
            config = replace(config, delay=transcription["delay"])
    if "turn_detection" in audio_input:
        config = replace(config, turn_detection=_parse_turn_detection(audio_input["turn_detection"], vad_available), turn_detection_explicit=True)
    elif model_changed and not config.turn_detection_explicit:
        config = replace(config, turn_detection=default_turn_detection(choose_model(config.model), vad_available))
    if "noise_reduction" in audio_input:
        config = replace(config, noise_reduction=audio_input["noise_reduction"])
    if "include" in update:
        include = update["include"]
        if include is not None and (not isinstance(include, list) or not all(isinstance(x, str) for x in include)):
            raise SessionRefused("invalid_type", "Expected a list of strings.", "session.include")
        config = replace(config, include=None if include is None else tuple(include))
    return config


def _parse_turn_detection(value: Any, vad_available: bool = True) -> TurnDetection | None:
    param = f"{_PARAM}.turn_detection"
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise SessionRefused("invalid_type", "Expected an object or null.", param)
    if value.get("type") != "server_vad":
        raise SessionRefused("invalid_value", "Only server_vad (or null) is accepted.", f"{param}.type")
    if not vad_available:
        raise SessionRefused("server_vad_unavailable", "Voice-activity turn detection is not available on this gateway yet; "
                             "set turn_detection to null and commit the audio buffer by hand.", f"{param}.type")
    threshold = value.get("threshold", DEFAULT_THRESHOLD)
    prefix = value.get("prefix_padding_ms", DEFAULT_PREFIX_MS)
    silence = value.get("silence_duration_ms", DEFAULT_SILENCE_MS)
    if not _is_number(threshold) or not 0 <= threshold <= 1:
        raise SessionRefused("invalid_value", "threshold must be between 0 and 1.", f"{param}.threshold")
    if not _is_int(prefix) or prefix < 0:
        raise SessionRefused("invalid_value", "prefix_padding_ms must be 0 or more.", f"{param}.prefix_padding_ms")
    if not _is_int(silence) or silence < 0:
        raise SessionRefused("invalid_value", "silence_duration_ms must be 0 or more.", f"{param}.silence_duration_ms")
    return TurnDetection(float(threshold), prefix, silence)


def default_turn_detection(choice: ModelChoice, vad_available: bool = True) -> TurnDetection | None:
    return TurnDetection() if choice.server_vad_default and vad_available else None


def session_object(session_id: str, config: Config, expires_at: int) -> dict[str, Any]:
    transcription: dict[str, Any] = {"model": config.model}
    if config.language is not None:
        transcription["language"] = config.language
    if config.languages is not None:
        transcription["languages"] = list(config.languages)
    if config.prompt is not None:
        transcription["prompt"] = config.prompt
    if config.keywords is not None:
        transcription["keywords"] = config.keywords
    if config.delay is not None:
        transcription["delay"] = config.delay
    return {
        "type": "transcription", "object": "realtime.transcription_session", "id": session_id, "expires_at": expires_at,
        AUDIO: {"input": {
            "format": {"type": "audio/pcm", "rate": config.rate}, "transcription": transcription,
            "turn_detection": config.turn_detection.as_event() if config.turn_detection else None,
            "noise_reduction": config.noise_reduction}},
        "include": list(config.include) if config.include is not None else None,
    }


@dataclass
class Item:
    id: str
    model: str
    plan: TurnPlan
    state: str = "collecting"             # collecting | committed | done | abandoned
    vad: bool = False
    turns: "asyncio.Queue[OpenedTurn | None]" = field(default_factory=asyncio.Queue)
    live: OpenedTurn | None = None        # the engine request that audio goes to now
    opened: list[OpenedTurn] = field(default_factory=list)   # every engine request of the item, to cut them all
    idle: asyncio.TimerHandle | None = None
    resampler: Resampler | None = None    # 16 kHz -> the live request's rate
    open_failure: Failure | None = None
    audio16_bytes: int = 0                # item audio at 16 kHz
    request_audio16: int = 0              # of it, in the live request (rotation resets it)
    request_opened_at: float = 0.0        # when the live request opened, on the session clock
    last_audio_at: float = 0.0
    audio_bytes_out: int = 0
    engine_requests: int = 0
    finals: list[str] = field(default_factory=list)
    failure: Failure | None = None
    committed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    committed_at: float | None = None
    first_audio_at: float | None = None
    first_delta_at: float | None = None
    final_at: float | None = None
    started_wall_ms: int | None = None
    first_output_wall_ms: int | None = None
    sent_text: bool = False
    backend: str = ""
    shape: str = ""
    resolved_model: str = ""
    deadline: asyncio.TimerHandle | None = None

    @property
    def audio_ms(self) -> int:
        return self.audio16_bytes // 2 * 1000 // VAD_RATE


class TranscriptionSession:
    """One WebSocket session. ``handle`` takes one client frame; ``close`` ends the session (rows 19 and 20)."""

    def __init__(self, deps: SessionDeps, send_text: Callable[[str], Awaitable[None]]) -> None:
        self._deps = deps
        self._send_text = send_text
        self._send_lock = asyncio.Lock()
        self._send_failed = asyncio.Event()
        self._id = new_id("sess")
        self._started_at = deps.clock()
        self._created_at_s = int(time.time())
        self._config = Config(model=deps.default_model)
        try:
            self._config = replace(self._config, turn_detection=default_turn_detection(deps.choose_model(deps.default_model), deps.vad_available))
        except SessionRefused:
            self._config = replace(self._config, turn_detection=TurnDetection() if deps.vad_available else None)
        self._pending_rate: int | None = None
        self._items: dict[str, Item] = {}
        self._open: Item | None = None
        self._last_committed: str | None = None
        self._to16: Resampler = make_resampler(self._config.rate, VAD_RATE)
        self._rate = self._config.rate
        self._clock_samples = 0            # samples the client appended, at the client's rate
        self._vad: Vad | None = None
        self._carry = bytearray()          # 16 kHz audio waiting for a whole VAD window
        self._total16 = 0                  # 16 kHz samples the session resampler has produced
        self._window_start16 = 0           # 16 kHz sample index of the first window to come
        self._vad_synced = False
        self._preroll: deque[bytes] = deque()
        self._onset: list[bytes] = []
        self._onset_start_ms = 0
        self._silent_ms = 0
        self._last_speech_end_ms = 0
        self._since_commit_ms = 0
        self._boundary_ms = 0
        self._closed = False
        self.ended = ""                    # the limit that ended the session: "session_expired", "idle", or none
        self._tasks: set[asyncio.Task] = set()
        self._audio_bytes_in = 0
        self._items_committed = 0
        self._items_failed = 0
        self._items_abandoned = 0

    # -- events out -------------------------------------------------------------------------------------------------

    async def _send(self, *events: dict[str, Any]) -> None:
        """Send events back to back: nothing else the session sends can fall between them."""
        async with self._send_lock:
            for event in events:
                if self._closed or self._send_failed.is_set():
                    return
                try:
                    async with asyncio.timeout(self._deps.send_timeout_s):
                        await self._send_text(json.dumps({"event_id": new_id("event"), **event}))
                except TimeoutError:
                    self._send_failed.set()
                    return

    async def _error(self, refused: SessionRefused, client_event_id: Any = None) -> None:
        await self._send({"type": "error", "error": {
            "type": refused.error_type, "code": refused.code, "message": refused.message, "param": refused.param,
            "event_id": client_event_id if isinstance(client_event_id, str) else None}})

    async def start(self) -> None:
        """Row 1: ``session.created`` goes out before any client event is read."""
        await self._send({"type": "session.created", "session": self._session()})

    def _session(self) -> dict[str, Any]:
        return session_object(self._id, self._config, self._created_at_s + int(self._deps.session_seconds))

    # -- the session's own limits (row 20) ---------------------------------------------------------------------------

    async def next_frame(self, receive: Callable[[], Awaitable[Any]]) -> Any | None:
        """The client's next frame, or ``None`` when the session reached a limit: ``ended`` then says which.

        By then speech already received has its text or its failure, and an expired session has said so."""
        left = self._started_at + self._deps.session_seconds - self._deps.clock()
        expires_first = left <= self._deps.idle_close_s
        if left > 0:
            frame = asyncio.ensure_future(receive())
            failed = asyncio.create_task(self._send_failed.wait())
            try:
                done, _ = await asyncio.wait((frame, failed), timeout=min(left, self._deps.idle_close_s),
                                             return_when=asyncio.FIRST_COMPLETED)
                if self._send_failed.is_set():
                    self.ended = "client_timeout"
                    return None
                if frame in done:
                    return frame.result()
            finally:
                frame.cancel()
                failed.cancel()
                await asyncio.gather(frame, failed, return_exceptions=True)
        self.ended = "session_expired" if expires_first else "idle"
        try:
            await asyncio.wait_for(self._finish_speech(), self._deps.ending_wait_s)
        except asyncio.TimeoutError:
            # The client must hear that this speech has no text: say so for each item, as when a final is overdue.
            if self._open is not None and self._open.audio_ms >= MIN_COMMIT_MS:  # so slow that even its commit did not get through
                self._open.state, self._open = "committed", None
                self._items_committed += 1
            overdue = [item for item in self._items.values() if item.state == "committed"]
            for item in overdue:
                self._final_overdue(item)
            if overdue and self._tasks:
                await asyncio.wait(set(self._tasks), timeout=self._deps.ending_wait_s)
        if expires_first:
            # Last, because a client that reconnects on this code stops listening here.
            with contextlib.suppress(asyncio.TimeoutError):  # a client that no longer reads must not hold the end
                await asyncio.wait_for(self._error(SessionRefused(
                    "session_expired", "The session reached its maximum duration. Open a new one to go on.")), self._deps.ending_wait_s)
        return None

    async def _finish_speech(self) -> None:
        """Commit the open item, if it holds enough audio, and wait until every committed item's terminal event is out."""
        if self._open is not None:
            with contextlib.suppress(SessionRefused):
                await self._commit()
        # An item is "done" just before its terminal event is sent, so its task says when that event is out. The task can
        # change while this waits (a final that is overdue is settled by a new one), so look again until none is left.
        while settling := [item.task for item in self._items.values()
                           if item.state in ("committed", "done") and item.task is not None and not item.task.done()]:
            await asyncio.wait(settling)

    # -- events in --------------------------------------------------------------------------------------------------

    async def handle(self, text: str | None) -> None:
        """One client frame: its text, or ``None`` for a binary frame."""
        if self._closed:
            return
        if text is None:
            return await self._error(SessionRefused("invalid_event", "Binary frames are not part of a transcription session."))
        try:
            event = json.loads(text)
        except ValueError:
            return await self._error(SessionRefused("invalid_event", "The event is not valid JSON."))
        if not isinstance(event, dict):
            return await self._error(SessionRefused("invalid_event", "The event must be a JSON object."))
        client_id = event.get("event_id")
        kind = event.get("type")
        try:
            if not isinstance(kind, str):
                raise SessionRefused("invalid_event", "The 'type' field is missing.")
            if kind == "session.update":
                await self._session_update(event)
            elif kind == "input_audio_buffer.append":
                await self._append(event)
            elif kind == "input_audio_buffer.commit":
                await self._commit()
            elif kind == "input_audio_buffer.clear":
                await self._clear()
            elif kind == "conversation.item.delete":
                await self._delete(event)
            elif kind == "transcription_session.update":
                raise SessionRefused("invalid_event", "Use session.update with session.type 'transcription'.")
            else:
                raise SessionRefused("invalid_event", f"The event '{kind[:64]}' is not part of a transcription session.")
        except SessionRefused as refused:
            await self._error(refused, client_id)

    async def _session_update(self, event: Mapping[str, Any]) -> None:
        # Row 2 and row 3: the whole update is validated first; a refusal changes nothing.
        updated = parse_session_update(event.get("session"), self._config, self._deps.choose_model, self._deps.vad_available)
        self._config = updated
        if updated.rate != self._rate:
            self._pending_rate = updated.rate
            self._apply_pending_rate()
        await self._send({"type": "session.updated", "session": self._session()})

    def _apply_pending_rate(self) -> None:
        """A format change applies from the next turn (design 1.3): not while an item is open."""
        if self._pending_rate is None or self._open is not None:
            return
        self._rate, self._pending_rate = self._pending_rate, None
        self._to16 = make_resampler(self._rate, VAD_RATE)

    # -- audio in ---------------------------------------------------------------------------------------------------

    async def _append(self, event: Mapping[str, Any]) -> None:
        audio = event.get(AUDIO)
        if not isinstance(audio, str):
            raise SessionRefused("invalid_type", "The audio field must be a base64 string.", AUDIO)
        if len(audio) > MAX_APPEND_BYTES * 4 // 3 + 4:
            raise SessionRefused("invalid_value", "The audio is larger than 15 MiB.", AUDIO)
        try:
            pcm = base64.b64decode(audio, validate=True)
        except (binascii.Error, ValueError):
            raise SessionRefused("invalid_value", "The audio is not valid base64.", AUDIO) from None
        if len(pcm) % 2:
            raise SessionRefused("invalid_value", "The audio must hold whole 16-bit samples.", AUDIO)
        if len(pcm) > MAX_APPEND_BYTES:
            raise SessionRefused("invalid_value", "The audio is larger than 15 MiB.", AUDIO)
        if not pcm:
            return
        self._audio_bytes_in += len(pcm)
        self._clock_samples += len(pcm) // 2
        pcm16 = self._to16.process(pcm)
        before, self._total16 = self._total16, self._total16 + len(pcm16) // 2
        if self._config.turn_detection is None:
            await self._manual_audio(pcm16)
        else:
            await self._vad_audio(pcm16, before)

    async def _manual_audio(self, pcm16: bytes) -> None:
        # Rows 4 and 5.
        self._reset_vad_state()
        if self._open is None:
            await self._begin_item(vad=False)
        item = self._open
        assert item is not None
        await self._give(item, pcm16)

    async def _begin_item(self, *, vad: bool) -> Item:
        item_id = new_id("item")
        config = self._config
        language = config.language or (config.languages[0] if config.languages and len(config.languages) == 1 else None)
        item = Item(id=item_id, model=config.model, vad=vad, plan=TurnPlan(item_id, config.model, language, config.prompt))
        self._items[item.id] = item
        self._open = item
        item.task = self._spawn(self._run_item(item))
        return item

    def _spawn(self, coroutine: Awaitable[None]) -> asyncio.Task:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _open_engine_request(self, item: Item) -> None:
        """Open an engine request for the item (its first, or the next piece of a rotated item)."""
        try:
            opened = await self._deps.open_turn(item.plan)
        except EngineOpenFailure as failure:
            item.open_failure = Failure(failure.code, failure.message)
            item.live = None
            item.turns.put_nowait(None)
            return
        except Exception:  # noqa: BLE001 - an adapter bug must not end the session
            item.open_failure = Failure("engine_unavailable", "The transcription engine is not available.")
            item.live = None
            item.turns.put_nowait(None)
            return
        item.live, item.resampler = opened, make_resampler(VAD_RATE, opened.input_rate)
        item.opened.append(opened)
        item.backend, item.shape, item.resolved_model = opened.backend, opened.shape, opened.resolved_model
        item.engine_requests += 1
        item.request_audio16 = 0
        item.request_opened_at = self._deps.clock()
        if item.started_wall_ms is None:
            item.started_wall_ms = self._deps.wall_ms()
        item.turns.put_nowait(opened)

    async def _give(self, item: Item, pcm16: bytes) -> None:
        """Audio for the open item: count it, and send it to the engine as one piece."""
        if not pcm16:
            return
        now = self._deps.clock()
        if item.first_audio_at is None:
            item.first_audio_at = now
        item.last_audio_at = now
        item.audio16_bytes += len(pcm16)
        if item.open_failure is not None:
            return
        if item.live is None:
            await self._open_engine_request(item)
            if item.live is None:
                return
        # Row 18: one engine request carries at most max_request_seconds of audio, and lives at most that long on the
        # clock (the engine call has a wall-clock deadline, and a slow push-to-talk item reaches it before the audio cap).
        # The item goes on in a new request.
        limit = item.live.max_request_seconds or self._deps.max_request_seconds
        if item.request_audio16 // 2 >= limit * VAD_RATE or self._deps.clock() - item.request_opened_at >= limit:
            await self._rotate(item)
            if item.live is None:
                return
        out = item.resampler.process(pcm16) if item.resampler is not None else pcm16
        item.request_audio16 += len(pcm16)
        item.audio_bytes_out += len(out)
        opened = item.live
        try:
            await opened.turn.send(out)
        except Exception as error:  # an adapter failure belongs to this request, not to the socket
            await self._request_failed(item, opened, error)
            return
        if not item.vad:
            self._arm_idle(item)

    def _arm_idle(self, item: Item) -> None:
        """A manual item whose client stops sending audio ends its engine request after ``idle_rotate_s`` (design 1.7).

        The next audio opens a new request under the same item id; the engine's own idle limit never fires."""
        self._cancel_idle(item)
        item.idle = asyncio.get_running_loop().call_later(self._deps.idle_rotate_s, self._idle_fired, item)

    @staticmethod
    def _cancel_idle(item: Item) -> None:
        if item.idle is not None:
            item.idle.cancel()
            item.idle = None

    def _idle_fired(self, item: Item) -> None:
        item.idle = None
        if item.state == "collecting" and item.live is not None:
            old, item.live = item.live, None
            self._spawn(self._finish_rotated(item, old))

    async def _rotate(self, item: Item) -> None:
        old = item.live
        item.live = None
        if old is not None:
            self._spawn(self._finish_rotated(item, old))
        await self._open_engine_request(item)

    async def _request_failed(self, item: Item, opened: OpenedTurn, error: Exception) -> None:
        if item.live is opened:
            item.live = None
        if item.failure is None:
            item.failure = (Failure("engine_timeout", "The transcription engine did not answer in time.")
                            if isinstance(error, TimeoutError) else
                            Failure("engine_connection_lost", "The transcription engine dropped the connection."))
        with contextlib.suppress(Exception):
            await opened.turn.abort()

    async def _finish_rotated(self, item: Item, opened: OpenedTurn) -> None:
        """Bound the previous request even when the client keeps dictating for hours."""
        try:
            async with asyncio.timeout(self._deps.final_wait_s):
                await opened.turn.finish()
                await opened.answered.wait()
        except Exception as error:
            await self._request_failed(item, opened, error)

    # -- VAD mode ---------------------------------------------------------------------------------------------------

    def _reset_vad_state(self) -> None:
        self._carry.clear()
        self._preroll.clear()
        self._onset = []
        self._silent_ms = 0
        self._vad_synced = False

    async def _vad_audio(self, pcm16: bytes, before: int) -> None:
        detection = self._config.turn_detection
        assert detection is not None
        if self._vad is None:
            self._vad = self._deps.make_vad()
        if not self._vad_synced:
            self._window_start16, self._vad_synced = before, True
        vad = self._vad
        window_bytes = vad.window_samples * 2
        window_ms = vad.window_samples * 1000 // VAD_RATE
        self._carry += pcm16
        windows = []
        while len(self._carry) >= window_bytes:
            windows.append(bytes(self._carry[:window_bytes]))
            del self._carry[:window_bytes]
        if not windows:
            return
        probabilities = await vad.probabilities(windows)
        negative = detection.threshold - NEG_THRESHOLD_GAP
        for window, probability in zip(windows, probabilities):
            start_ms = self._window_start16 * 1000 // VAD_RATE
            self._window_start16 += vad.window_samples
            item = self._open
            if item is None:
                self._since_commit_ms += window_ms
                await self._listen(window, probability, start_ms, window_ms, detection)
            else:
                await self._give(item, window)
                end_ms = start_ms + window_ms
                if probability >= detection.threshold:
                    self._last_speech_end_ms, self._silent_ms = end_ms, 0
                elif probability < negative:
                    self._silent_ms += window_ms
                else:
                    self._silent_ms = 0
                if self._silent_ms >= detection.silence_duration_ms:
                    await self._speech_stopped(item, detection)

    async def _listen(self, window: bytes, probability: float, start_ms: int, window_ms: int, detection: TurnDetection) -> None:
        """Rows 8 and 9: keep the pre-roll ring; two speech windows in a row start an item."""
        if probability >= detection.threshold:
            if not self._onset:
                self._onset_start_ms = start_ms
            self._onset.append(window)
        else:
            self._preroll.extend(self._onset)
            self._onset = []
            self._preroll.append(window)
        keep = math.ceil(detection.prefix_padding_ms / window_ms) if window_ms else 0
        while len(self._preroll) > keep:
            self._preroll.popleft()
        if len(self._onset) < ONSET_WINDOWS:
            return
        item = await self._begin_item(vad=True)
        start = max(self._onset_start_ms - detection.prefix_padding_ms, self._boundary_ms)
        await self._send({"type": "input_audio_buffer.speech_started", "audio_start_ms": start, "item_id": item.id})
        audio = b"".join(self._preroll) + b"".join(self._onset)
        self._preroll.clear()
        self._onset = []
        self._silent_ms = 0
        self._last_speech_end_ms = start_ms + window_ms
        await self._give(item, audio)

    async def _speech_stopped(self, item: Item, detection: TurnDetection) -> None:
        # Row 10.
        end = self._last_speech_end_ms + detection.silence_duration_ms
        await self._commit_item(item, before={"type": "input_audio_buffer.speech_stopped", "audio_end_ms": end, "item_id": item.id})
        self._boundary_ms = end
        self._since_commit_ms = 0
        self._silent_ms = 0

    # -- commit, clear, delete --------------------------------------------------------------------------------------

    async def _commit(self) -> None:
        item = self._open
        detection = self._config.turn_detection
        if item is not None and item.vad:
            # Row 11: a manual commit during speech ends the item at once, without speech_stopped.
            if self._carry:
                await self._give(item, bytes(self._carry))
                self._window_start16 += len(self._carry) // 2
                self._carry.clear()
            await self._commit_item(item)
            self._boundary_ms = self._window_start16 * 1000 // VAD_RATE
            self._since_commit_ms = 0
            self._silent_ms = 0
            return
        if item is None:
            # Row 12 (silence the VAD saw) or row 7 (nothing to commit).
            if detection is not None and self._since_commit_ms >= MIN_COMMIT_MS:
                await self._commit_silence()
                return
            raise self._empty_commit()
        # Row 6 or row 7.
        if item.audio_ms < MIN_COMMIT_MS:
            raise self._empty_commit()
        await self._commit_item(item)

    @staticmethod
    def _empty_commit() -> SessionRefused:
        return SessionRefused("input_audio_buffer_commit_empty",
                              "Error committing input audio buffer: buffer too small. Expected at least 100ms of audio.")

    async def _commit_item(self, item: Item, *, before: dict[str, Any] | None = None) -> None:
        self._open = None
        self._items_committed += 1
        item.state = "committed"
        self._cancel_idle(item)
        committed = {"type": "input_audio_buffer.committed", "previous_item_id": self._last_committed, "item_id": item.id}
        await self._send(*([before] if before else []), committed)
        self._last_committed = item.id
        item.committed_at = self._deps.clock()
        item.deadline = asyncio.get_running_loop().call_later(self._deps.final_wait_s, self._final_overdue, item)
        opened, item.live = item.live, None
        try:
            if opened is not None:
                await asyncio.wait_for(opened.turn.finish(), self._deps.final_wait_s)
        except Exception as error:
            await self._request_failed(item, opened, error)
        finally:
            item.turns.put_nowait(None)
            item.committed.set()
            self._apply_pending_rate()

    async def _commit_silence(self) -> None:
        """Row 12: audio the VAD saw as silence is committed with an empty transcript and no engine call."""
        item = Item(id=new_id("item"), model=self._config.model, plan=TurnPlan("", self._config.model, None, None))
        item.audio16_bytes = self._since_commit_ms * VAD_RATE // 1000 * 2
        self._items[item.id] = item
        self._items_committed += 1
        item.state = "committed"
        await self._send({"type": "input_audio_buffer.committed", "previous_item_id": self._last_committed, "item_id": item.id})
        self._last_committed = item.id
        item.finals.append("")
        item.turns.put_nowait(None)
        item.committed_at = self._deps.clock()
        item.task = self._spawn(self._run_item(item))
        item.committed.set()
        self._since_commit_ms = 0

    async def _clear(self) -> None:
        # Row 13.
        item = self._open
        if item is not None:
            self._open = None
            item.state = "abandoned"
            self._items_abandoned += 1
            item.committed.set()
            item.live = None
            for opened in item.opened:   # an earlier request of the item (idle rotation) may still be answering
                with contextlib.suppress(Exception):
                    await opened.turn.abort()
            item.turns.put_nowait(None)
            self._cancel_idle(item)
        self._reset_vad_state()
        self._since_commit_ms = 0
        self._boundary_ms = self._window_start16 * 1000 // VAD_RATE
        self._apply_pending_rate()
        await self._send({"type": "input_audio_buffer.cleared"})

    async def _delete(self, event: Mapping[str, Any]) -> None:
        item_id = event.get("item_id")
        item = self._items.get(item_id) if isinstance(item_id, str) else None
        if item is None or item.state != "done":
            raise SessionRefused("item_delete_invalid_item_id", "The item does not exist or cannot be deleted.", "item_id")
        del self._items[item.id]
        await self._send({"type": "conversation.item.deleted", "item_id": item.id})

    # -- one item's engine answers (rows 14, 15 and 17) -------------------------------------------------------------

    def _final_overdue(self, item: Item) -> None:
        """The engine's final did not come within the budget: the item fails and its request is cut."""
        if item.state != "committed":
            return
        item.failure = item.failure or Failure("engine_timeout", "The transcription engine did not answer in time.")
        if item.task is not None:
            item.task.cancel()
        item.task = self._spawn(self._settle_failed(item))   # the end of the session waits for the item's task

    async def _settle_failed(self, item: Item) -> None:
        for opened in item.opened:
            with contextlib.suppress(Exception):
                await opened.turn.abort()
        await self._terminal(item)

    async def _run_item(self, item: Item) -> None:
        """Forward the item's engine events, then, once it is committed, send its one terminal event."""
        try:
            while True:
                opened = await item.turns.get()
                if opened is None:
                    break
                try:
                    await self._consume(item, opened)
                except Exception as error:
                    await self._request_failed(item, opened, error)
                finally:
                    opened.answered.set()
            if item.state == "abandoned":
                return
            await item.committed.wait()
            if item.state == "abandoned":
                return
            if item.open_failure is not None and item.failure is None:
                item.failure = item.open_failure
            await self._terminal(item)
        except asyncio.CancelledError:
            raise

    async def _consume(self, item: Item, opened: OpenedTurn) -> None:
        got_final = False
        async for event in opened.turn.events():
            if isinstance(event, Delta):
                await self._send_delta(item, event.text)
            elif isinstance(event, Final):
                item.finals.append(event.text)
                got_final = True
            elif isinstance(event, Failure):
                item.failure = item.failure or event
                return
            elif isinstance(event, Partial):
                pass  # revisable text needs the stabilizer (design 5, a later slice); the final carries the text
        if not got_final and item.state != "abandoned" and item.failure is None and not self._closed:
            item.failure = Failure("engine_ended_early", "The transcription engine ended without a final transcript.")

    async def _send_delta(self, item: Item, text: str) -> None:
        if not text or item.state == "abandoned":
            return
        now = self._deps.clock()
        if item.first_delta_at is None:
            item.first_delta_at = now
            item.first_output_wall_ms = self._deps.wall_ms()
        item.sent_text = True
        await self._send({"type": "conversation.item.input_audio_transcription.delta", "item_id": item.id,
                          "content_index": 0, "delta": text})

    async def _terminal(self, item: Item) -> None:
        if item.state == "done":
            return
        if item.deadline is not None:
            item.deadline.cancel()
        item.state = "done"
        item.final_at = self._deps.clock()
        seconds = round(item.audio16_bytes / 2 / VAD_RATE, 3)
        if item.failure is not None:
            self._items_failed += 1
            await self._send({"type": "conversation.item.input_audio_transcription.failed", "item_id": item.id, "content_index": 0,
                              "error": {"type": "transcription_error", "code": item.failure.code,
                                        "message": item.failure.message, "param": None}})
            self._record_turn(item, "failed", error_code=item.failure.code)
        else:
            transcript = join_transcription_text(item.finals)
            await self._send({"type": "conversation.item.input_audio_transcription.completed", "item_id": item.id,
                              "content_index": 0, "transcript": transcript, "usage": {"type": "duration", "seconds": seconds}})
            self._record_turn(item, "succeeded", error_code=None)
        self._prune()

    def _prune(self) -> None:
        settled = [item for item in self._items.values() if item.state == "done"]
        for item in settled[:-KEPT_SETTLED_ITEMS]:
            del self._items[item.id]

    def _record_turn(self, item: Item, status: str, *, error_code: str | None) -> None:
        def ms(a: float | None, b: float | None) -> int | None:
            return None if a is None or b is None else max(0, int((b - a) * 1000))
        config = self._config
        accepted = (AUDIO,) + tuple(name for name, present in (
            ("language", config.language is not None or config.languages is not None), ("prompt", config.prompt is not None)) if present)
        ignored = tuple(name for name, present in (
            ("keywords", config.keywords is not None), ("delay", config.delay is not None),
            ("noise_reduction", config.noise_reduction is not None)) if present)
        record = TurnRecord(
            item_id=item.id, status=status, requested_model=item.model, resolved_model=item.resolved_model,
            backend=item.backend or self._service_of(item.model), shape=item.shape, engine_requests=item.engine_requests,
            audio_bytes=item.audio_bytes_out, audio_seconds=round(item.audio16_bytes / 2 / VAD_RATE, 3),
            first_delta_ms=ms(item.first_audio_at, item.first_delta_at), commit_to_final_ms=ms(item.committed_at, item.final_at),
            started_at_ms=item.started_wall_ms, first_output_at_ms=item.first_output_wall_ms,
            finished_at_ms=self._deps.wall_ms() if status != "cancelled" else None, revisions=0,
            accepted_inputs=accepted, ignored_inputs=ignored, error_code=error_code)
        with contextlib.suppress(Exception):
            self._deps.record_turn(record)

    def _service_of(self, model: str) -> str:
        try:
            return self._deps.choose_model(model).service_id
        except SessionRefused:
            return ""

    # -- the end ----------------------------------------------------------------------------------------------------

    async def close(self, *, code: int | None = 1000, reason: str = "", client_gone: bool = False, failed: bool = False) -> None:
        """Rows 19 and 20: abort every open engine request, stop the item tasks, hand over the session record."""
        if self._closed:
            return
        open_item = self._open
        self._closed = True
        status = "failed" if failed else ("cancelled" if client_gone and open_item is not None else "succeeded")
        for item in list(self._items.values()):
            if item.deadline is not None:
                item.deadline.cancel()
            self._cancel_idle(item)
            if item.state in ("collecting", "committed"):
                was_committed = item.state == "committed"
                if not was_committed:
                    self._items_abandoned += 1
                item.state = "abandoned"
                item.live = None
                for opened in item.opened:
                    with contextlib.suppress(Exception):
                        await opened.turn.abort()
                if was_committed:
                    self._record_turn(item, "cancelled", error_code=None)
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        detection = self._config.turn_detection
        duration_ms = int((self._deps.clock() - self._started_at) * 1000)
        with contextlib.suppress(Exception):
            self._deps.record_session(SessionRecord(
                turn_mode="manual" if detection is None else "server_vad", input_rate=self._rate,
                items_committed=self._items_committed, items_failed=self._items_failed, items_abandoned=self._items_abandoned,
                audio_bytes_in=self._audio_bytes_in, audio_seconds_in=round(self._clock_samples / self._rate, 3),
                close_code=code, close_reason=reason, revisions=0, status=status, duration_ms=duration_ms))
