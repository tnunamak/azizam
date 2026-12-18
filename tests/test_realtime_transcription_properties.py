"""Property: whatever the client does, a committed item ends exactly once, and nothing else does.

Random interleavings of append, commit, clear, bad events, mode changes and a disconnect, in manual and ``server_vad`` mode,
against an in-process engine that answers instantly (no sockets, so a thousand sessions are cheap). The engine fails some
items on purpose. After every interleaving the rules of design 1.4 hold:

* an item gets at most one terminal event, and only after its ``committed`` event;
* an item the client never committed (cleared, or open at the disconnect) gets none;
* when the session settles, every committed item has one; when the client disconnects, none is sent after the close;
* every engine request that was opened is finished, aborted or ended, and no task outlives the session.
"""
from __future__ import annotations

import asyncio
import json

from hypothesis import HealthCheck, given, settings, strategies as st

from gateway import realtime_transcription as rt
from gateway.engine_protocol.live_stt import Delta, Failure, Final
from tests.support.realtime_transcription import DELTA, TERMINAL, MarkedVad, b64, choose_model

MANUAL = {"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
    "transcription": {"model": "gpt-live-transcribe"}, "turn_detection": None}}}}
VAD = {"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
    "transcription": {"model": "gpt-4o-mini-transcribe"}, "turn_detection": {"type": "server_vad"}}}}}


class InstantTurn:
    """An engine that answers at once: a delta per ~100 ms of audio, a final at the end of audio.

    ``fails`` is 0 (never), 1 (a failure instead of the final) or 2 (a failure in the middle of the audio, before any commit)."""

    def __init__(self, fails: int) -> None:
        self.fails, self.sent = fails, 0
        self.queue: asyncio.Queue = asyncio.Queue()
        self.done = False

    async def send(self, pcm: bytes) -> None:
        before, self.sent = self.sent, self.sent + len(pcm)
        if not self.done and self.sent // 3200 > before // 3200:
            self.queue.put_nowait(Delta("w "))
            if self.fails == 2:
                self.done = True
                self.queue.put_nowait(Failure("engine_error", "failed"))
                self.queue.put_nowait(None)

    async def finish(self) -> None:
        if not self.done:
            self.done = True
            self.queue.put_nowait(Failure("engine_error", "failed") if self.fails == 1 else Final("w"))
            self.queue.put_nowait(None)

    async def abort(self) -> None:
        if not self.done:
            self.done = True
            self.queue.put_nowait(None)

    async def events(self):
        while True:
            event = await self.queue.get()
            if event is None:
                return
            yield event


OPERATIONS = st.one_of(
    st.tuples(st.just("append"), st.sampled_from([20, 40, 100, 200, 520]), st.booleans()),
    st.tuples(st.just("commit")),
    st.tuples(st.just("clear")),
    st.tuples(st.just("manual")),
    st.tuples(st.just("vad")),
    st.tuples(st.just("junk")),
    st.tuples(st.just("yield")),
)


async def run(operations: list[tuple], fail_pattern: list[int], disconnect: bool, yields: list[int]) -> None:
    events: list[dict] = []
    opened: list[InstantTurn] = []

    async def send_text(text: str) -> None:
        events.append(json.loads(text))

    async def open_turn(plan: rt.TurnPlan) -> rt.OpenedTurn:
        turn = InstantTurn(fail_pattern[len(opened) % len(fail_pattern)])
        opened.append(turn)
        return rt.OpenedTurn(turn=turn, input_rate=16000, backend="fake", shape="fake", resolved_model="fake")

    deps = rt.SessionDeps(default_model="gpt-live-transcribe", choose_model=choose_model, open_turn=open_turn,
                          make_vad=MarkedVad, final_wait_s=30.0, idle_rotate_s=30.0)
    session = rt.TranscriptionSession(deps, send_text)
    await session.start()
    for index, operation in enumerate(operations):
        kind = operation[0]
        if kind == "append":
            await session.handle(json.dumps({"type": "input_audio_buffer.append", "audio": b64(operation[1], speech=operation[2])}))
        elif kind == "commit":
            await session.handle(json.dumps({"type": "input_audio_buffer.commit"}))
        elif kind == "clear":
            await session.handle(json.dumps({"type": "input_audio_buffer.clear"}))
        elif kind == "manual":
            await session.handle(json.dumps(MANUAL))
        elif kind == "vad":
            await session.handle(json.dumps(VAD))
        elif kind == "junk":
            await session.handle("{not json")
        elif kind == "yield":
            await asyncio.sleep(0.001)
        for _ in range(yields[index % len(yields)]):   # how many turns the engine's tasks get before the next event
            await asyncio.sleep(0)
    if not disconnect:
        committed = {e["item_id"] for e in events if e["type"] == "input_audio_buffer.committed"}
        for _ in range(500):
            if committed <= {e["item_id"] for e in events if e["type"] in TERMINAL}:
                break
            await asyncio.sleep(0.001)
            committed = {e["item_id"] for e in events if e["type"] == "input_audio_buffer.committed"}
    await session.close(client_gone=disconnect)
    after_close = len(events)
    await asyncio.sleep(0.01)
    assert len(events) == after_close, "an event was sent after the session closed"

    committed_at: dict[str, int] = {}
    terminal: dict[str, int] = {}
    for index, event in enumerate(events):
        if event["type"] == "input_audio_buffer.committed":
            assert event["item_id"] not in committed_at, "an item is committed once"
            committed_at[event["item_id"]] = index
        if event["type"] in TERMINAL:
            item = event["item_id"]
            assert item not in terminal, f"{item} has two terminal events"
            assert item in committed_at, f"{item} has a terminal event but was never committed"
            terminal[item] = index
        if event["type"] == DELTA:
            assert event["item_id"] not in terminal, "a delta after the item's terminal event"
    if not disconnect:
        assert set(committed_at) == set(terminal), "a committed item never ended"
    assert all(turn.done for turn in opened), "an engine request was left open"
    assert session._tasks == set(), "a task outlived the session"


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(OPERATIONS, max_size=25), st.lists(st.integers(0, 2), min_size=1, max_size=4), st.booleans(),
       st.lists(st.integers(0, 6), min_size=1, max_size=5))
def test_each_committed_item_ends_exactly_once(operations, fail_pattern, disconnect, yields) -> None:
    asyncio.run(run(operations, fail_pattern, disconnect, yields))
