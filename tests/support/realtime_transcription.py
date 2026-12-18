"""Test rig for the realtime transcription session: audio, a scripted VAD, a fake model table, a replay of the fixture.

The fixture ``tests/fixtures/realtime_transcription/ga_event_sequences.json`` is the conformance oracle: a scripted client
replays each sequence's client events and the harness checks the server events against ``expect``. ``Rig`` drives the
session core directly (a real fake engine behind the real ``live-pcm-sse`` adapter); the proxy test replays the same
sequences through the real WebSocket route.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from array import array
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from gateway import realtime_transcription as rt
from gateway.engine_protocol.live_stt import LivePcmSseAdapter, LiveTurnRequest
from gateway.engine_protocol.types import Connection
from tests.support.fake_upstream.live_engine import FakeLiveEngine

FIXTURE = Path(__file__).parent.parent / "fixtures" / "realtime_transcription" / "ga_event_sequences.json"
RATE = 24000
SPEECH_SAMPLE = 1000
TERMINAL = ("conversation.item.input_audio_transcription.completed", "conversation.item.input_audio_transcription.failed")
DELTA = "conversation.item.input_audio_transcription.delta"


def pcm(ms: int, *, speech: bool, rate: int = RATE) -> bytes:
    """Mono s16le: ``speech`` is a constant non-zero level, silence is zeros."""
    return array("h", [SPEECH_SAMPLE if speech else 0]) .tobytes() * (rate * ms // 1000)


def b64(ms: int, *, speech: bool, rate: int = RATE) -> str:
    return base64.b64encode(pcm(ms, speech=speech, rate=rate)).decode()


PLACEHOLDERS = {
    "SPEECH_200MS": b64(200, speech=True),
    "SILENCE_200MS": b64(200, speech=False),
    "QUIET_60MS": b64(60, speech=False),
}


class MarkedVad:
    """A scripted VAD: a window is speech (probability 0.9) when it holds any non-zero sample, else silence (0.0).

    The tests say where speech is by what they append. Windows are 40 ms (640 samples at 16 kHz) so the fixture's speech
    bounds, which are multiples of 100 ms, fall on window edges."""

    window_samples = 640

    async def probabilities(self, windows: Sequence[bytes]) -> list[float]:
        return [0.9 if any(window) else 0.0 for window in windows]


MODELS = {
    "gpt-live-transcribe": rt.ModelChoice("gpt-live-transcribe", server_vad_default=False, service_id="fake-stt"),
    "gpt-4o-mini-transcribe": rt.ModelChoice("gpt-4o-mini-transcribe", server_vad_default=True, service_id="fake-stt"),
}


def choose_model(name: str) -> rt.ModelChoice:
    choice = MODELS.get(name)
    if choice is None:
        raise rt.SessionRefused("model_not_found", f"Model '{name}' is not available for transcription.")
    return choice


class Rig:
    """One session over the real adapter and a real local fake engine. Events the server sends land in ``events``."""

    def __init__(self, engine: FakeLiveEngine, **overrides: Any) -> None:
        self.engine = engine
        self.events: list[dict[str, Any]] = []
        self.turn_records: list[rt.TurnRecord] = []
        self.session_records: list[rt.SessionRecord] = []
        self.opened: list[rt.TurnPlan] = []
        self.turns: list[Any] = []         # the live turns the engine opened, to look at them after the fact
        self.vad_made = 0
        self.fail_open: rt.EngineOpenFailure | None = None
        fields: dict[str, Any] = dict(
            default_model="gpt-live-transcribe", choose_model=choose_model, open_turn=self._open_turn,
            make_vad=self._make_vad, record_turn=self.turn_records.append, record_session=self.session_records.append,
            final_wait_s=5.0)
        fields.update(overrides)
        self.deps = rt.SessionDeps(**fields)
        self.session = rt.TranscriptionSession(self.deps, self._on_text)

    async def _on_text(self, text: str) -> None:
        self.events.append(json.loads(text))

    def _make_vad(self) -> MarkedVad:
        self.vad_made += 1
        return MarkedVad()

    async def _open_turn(self, plan: rt.TurnPlan) -> rt.OpenedTurn:
        self.opened.append(plan)
        if self.fail_open is not None:
            raise self.fail_open
        turn = await LivePcmSseAdapter().invoke(
            Connection(address=self.engine.base_url), "stt.live",
            LiveTurnRequest(op="stt.live", model="stream-model", input_rate=16000, language=plan.language, prompt=plan.prompt))
        self.turns.append(turn)
        return rt.OpenedTurn(turn=turn, input_rate=16000, backend="fake-stt", shape="live-pcm-sse", resolved_model="stream-model")

    async def start(self) -> "Rig":
        await self.session.start()
        return self

    async def send(self, event: dict[str, Any] | str) -> None:
        await self.session.handle(event if isinstance(event, str) else json.dumps(event))

    async def append(self, ms: int, *, speech: bool, count: int = 1) -> None:
        for _ in range(count):
            await self.send({"type": "input_audio_buffer.append", "audio": b64(ms, speech=speech)})

    def types(self) -> list[str]:
        return [event["type"] for event in self.events]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["type"] == kind]

    async def wait_for(self, kind: str | Callable[[], bool], *, count: int = 1, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            if (kind() if callable(kind) else len(self.of(kind)) >= count):
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {kind if not callable(kind) else 'a condition'}; saw {self.types()}")
            await asyncio.sleep(0.002)

    def committed_ids(self) -> list[str]:
        return [event["item_id"] for event in self.of("input_audio_buffer.committed")]

    def terminal_ids(self) -> list[str]:
        return [event["item_id"] for event in self.events if event["type"] in TERMINAL]

    async def settle_all(self, timeout: float = 5.0) -> None:
        await self.wait_for(lambda: set(self.committed_ids()) <= set(self.terminal_ids()), timeout=timeout)

    async def close(self, *, client_gone: bool = True, code: int | None = 1000) -> None:
        await self.session.close(code=code, client_gone=client_gone)


def load_sequences() -> dict[str, dict[str, Any]]:
    data = json.loads(FIXTURE.read_text())
    return {sequence["id"][0]: sequence for sequence in data["sequences"]}


def fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text())


def resolve_audio(value: str) -> str:
    return PLACEHOLDERS.get(value, value)


async def replay(sequence: dict[str, Any], send: Callable[[str], Awaitable[None]], *, events: Callable[[], list[dict]],
                 wait: Callable[[str | Callable[[], bool], float], Awaitable[None]], close: Callable[[], Awaitable[None]],
                 pace_s: float = 0.003) -> None:
    """Run a sequence's client steps against a session. ``send`` takes the raw text of one frame."""
    committed_item: dict[str, str] = {}
    for step in sequence["client"]:
        if "_wait_for" in step:
            timeout = step.get("_timeout_ms", 5000) / 1000
            await wait(step["_wait_for"], timeout)
            continue
        if step.get("_wait_for_all_terminal"):
            def done() -> bool:
                seen = events()
                committed = {e["item_id"] for e in seen if e["type"] == "input_audio_buffer.committed"}
                finished = {e["item_id"] for e in seen if e["type"] in TERMINAL}
                return committed <= finished
            await wait(done, step.get("_timeout_ms", 5000) / 1000)
            continue
        if "_close" in step:
            await close()
            continue
        if "_raw_text" in step:
            await send(step["_raw_text"])
            continue
        if step.get("_ping") or "_connect" in step:
            continue  # control frames and the handshake belong to the WebSocket route, not the session core
        repeat = step.get("_repeat", 1)
        for _ in range(repeat):
            event = {key: value for key, value in step.items() if not key.startswith("_")}
            if "audio" in event:
                event["audio"] = resolve_audio(event["audio"])
            if event.get("item_id") == "$committed.item_id":
                event["item_id"] = next(e["item_id"] for e in events() if e["type"] == "input_audio_buffer.committed")
            answered = lambda: sum(1 for e in events() if e["type"] in ("input_audio_buffer.committed", "error"))  # noqa: E731
            before = answered()
            await send(json.dumps(event))
            if event.get("type") == "input_audio_buffer.commit":
                await wait(lambda: answered() > before, 5.0)  # a commit is acknowledged (or refused) before the next step
            if step.get("_paced_ms") or event.get("type") == "input_audio_buffer.append":
                await asyncio.sleep(pace_s)  # let the engine's answers interleave as they would on a real clock


def match_expected(types: list[str], expect: list[str]) -> bool:
    """``expect`` lists server event types in order. Its ``delta*`` rows mark where the examples show deltas; the guide
    says deltas may come before or after ``committed``, so the match ignores deltas on both sides and
    ``check_global_invariants`` holds each delta to its item."""
    wanted = [name for name in expect if not name.endswith("*")]
    return [name for name in types if name != DELTA] == wanted


def check_global_invariants(events: list[dict[str, Any]]) -> None:
    """The fixture's ``global_invariants`` that can be checked on a list of server events."""
    assert events and events[0]["type"] == "session.created", "session.created is first"
    seen_ids = [event["event_id"] for event in events]
    assert len(seen_ids) == len(set(seen_ids)), "event ids are fresh"
    committed_at = {event["item_id"]: index for index, event in enumerate(events) if event["type"] == "input_audio_buffer.committed"}
    terminal: dict[str, int] = {}
    for index, event in enumerate(events):
        if event["type"] == DELTA:  # a delta belongs to an item, and comes before that item's terminal event
            later = [e for e in events[:index] if e["type"] in TERMINAL and e["item_id"] == event["item_id"]]
            assert not later, f"a delta for {event['item_id']} after its terminal event"
    for index, event in enumerate(events):
        if event["type"] in TERMINAL:
            assert event["item_id"] not in terminal, f"exactly one terminal event for {event['item_id']}"
            terminal[event["item_id"]] = index
            assert event["item_id"] in committed_at and committed_at[event["item_id"]] < index, "terminal after committed"
        if event["type"] == "error":
            error = event["error"]
            assert set(error) >= {"type", "code", "message", "param", "event_id"}
