"""The realtime transcription session core against a real fake engine: the fixture's sequences A-K, and the rules around them.

The session talks to the real ``live-pcm-sse`` adapter, which talks HTTP/1.1 to ``tests/support/fake_upstream/live_engine.py`` on a
loopback port. The VAD is scripted (``MarkedVad``). Sequence L (key and coexistence) is in ``test_realtime_transcription_route.py``.
"""
from __future__ import annotations

import asyncio
import json
import time
import unittest

from gateway import realtime_transcription as rt
from gateway.pcm_resample import LinearResampler
from tests.support.fake_upstream.live_engine import FakeLiveEngine
from tests.support.realtime_transcription import (
    DELTA, PLACEHOLDERS, RATE, TERMINAL, Rig, b64, check_global_invariants, fixture, load_sequences, match_expected, pcm, replay,
)

SEQUENCES = load_sequences()
COMPLETED = "conversation.item.input_audio_transcription.completed"
FAILED = "conversation.item.input_audio_transcription.failed"
UPDATE_MANUAL = {"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
    "transcription": {"model": "gpt-live-transcribe"}, "turn_detection": None}}}}


def update(**fields) -> dict:
    return {"type": "session.update", "session": {"type": "transcription", **fields}}


class EngineCase(unittest.IsolatedAsyncioTestCase):
    engine_options: dict = {}

    async def asyncSetUp(self) -> None:
        self.engine = await FakeLiveEngine(**self.engine_options).start()
        self.addAsyncCleanup(self.engine.stop)

    async def rig(self, **overrides) -> Rig:
        rig = Rig(self.engine, **overrides)
        self.addAsyncCleanup(rig.close, client_gone=True)
        return await rig.start()

    async def run_sequence(self, letter: str, rig: Rig | None = None) -> Rig:
        sequence = SEQUENCES[letter]
        rig = rig or await self.rig()
        async def wait(kind, timeout):
            await rig.wait_for(kind, timeout=timeout)
        await replay(sequence, rig.send, events=lambda: rig.events, wait=wait, close=rig.close)
        await rig.settle_all()
        return rig

    def assert_matches(self, rig: Rig, letter: str) -> None:
        self.assertTrue(match_expected(rig.types(), SEQUENCES[letter]["expect"]),
                        f"{letter}: {rig.types()} does not match {SEQUENCES[letter]['expect']}")
        check_global_invariants(rig.events)


class FixtureTests(unittest.TestCase):
    def test_the_fixture_has_the_twelve_sequences(self) -> None:
        self.assertEqual(sorted(SEQUENCES), list("ABCDEFGHIJKL"))
        self.assertEqual(len(fixture()["global_invariants"]), 7)


class ManualCommitSequences(EngineCase):
    async def test_a_pause_does_not_start_the_committed_items_final_deadline(self) -> None:
        rig = await self.rig(idle_rotate_s=0.04, final_wait_s=0.8)  # longer than a busy machine needs for the second answer
        await rig.send(UPDATE_MANUAL)
        self.engine.delay_s = 1.0  # and shorter than the pause takes
        await rig.append(200, speech=True)
        await rig.wait_for(lambda: self.engine.requests and self.engine.requests[0].finished, timeout=5)
        self.engine.delay_s = 0
        await rig.append(400, speech=True)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all(timeout=5)
        self.assertEqual(rig.of(FAILED), [])
        self.assertEqual([event["transcript"] for event in rig.of(COMPLETED)], ["word0 word0 word1"])

    async def test_a_broken_request_fails_once_and_the_next_item_can_finish(self) -> None:
        from unittest.mock import AsyncMock
        for operation in ("send", "finish", "events"):
            with self.subTest(operation):
                rig = await self.rig(final_wait_s=0.3)
                await rig.send(UPDATE_MANUAL)
                open_turn = rig.deps.open_turn

                async def broken(plan):
                    opened = await open_turn(plan)
                    if len(rig.turns) == 1:
                        if operation == "events":
                            def events():
                                raise ConnectionResetError()
                            opened.turn.events = events
                        else:
                            setattr(opened.turn, operation, AsyncMock(side_effect=ConnectionResetError()))
                    return opened

                from dataclasses import replace
                rig.session._deps = replace(rig.deps, open_turn=broken)
                for _ in range(2):
                    await rig.append(300, speech=True)
                    await rig.send({"type": "input_audio_buffer.commit"})
                    await rig.settle_all(timeout=1)
                self.assertEqual(rig.terminal_ids(), rig.committed_ids())
                self.assertEqual([record.status for record in rig.turn_records], ["failed", "succeeded"])
                self.assertTrue(rig.turns[0]._closed)

    async def test_a_hung_rotated_request_is_cut_when_the_committed_item_times_out(self) -> None:
        self.engine.mode = "hang"
        rig = await self.rig(idle_rotate_s=0.05, final_wait_s=0.15)
        await rig.send(UPDATE_MANUAL)
        await rig.append(400, speech=True)
        await rig.wait_for(lambda: self.engine.requests and self.engine.requests[0].terminated, timeout=1)
        await asyncio.sleep(0.2)
        self.assertFalse(self.engine.requests[0].client_closed)
        self.engine.mode = "settled"
        await rig.append(400, speech=True)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all(timeout=1)
        await rig.wait_for(lambda: self.engine.requests[0].client_closed, timeout=1)
        self.assertEqual(len(self.engine.requests), 2)
        self.assertEqual([event["error"]["code"] for event in rig.of(FAILED)], ["engine_timeout"])
        self.assertEqual(rig.terminal_ids(), rig.committed_ids())

    async def test_pieces_of_a_language_without_spaces_join_without_spaces(self) -> None:
        rig = await self.rig()
        item = rt.Item(id="item_pieces", model="stream-model", plan=rt.TurnPlan("item_pieces", "stream-model", None, None),
                       finals=["你好", "世界"])
        await rig.session._terminal(item)
        self.assertEqual(rig.of(COMPLETED)[0]["transcript"], "你好世界")

    async def test_A_guide_manual_commit(self) -> None:
        rig = await self.run_sequence("A")
        self.assert_matches(rig, "A")
        created, updated = rig.events[0], rig.events[1]
        self.assertEqual(created["session"]["type"], "transcription")
        self.assertEqual(updated["session"]["object"], "realtime.transcription_session")
        self.assertIsNone(updated["session"]["audio"]["input"]["turn_detection"])
        committed = rig.of("input_audio_buffer.committed")[0]
        completed = rig.of(COMPLETED)[0]
        self.assertEqual(completed["item_id"], committed["item_id"])
        self.assertTrue(all(d["item_id"] == committed["item_id"] for d in rig.of(DELTA)))
        self.assertEqual(completed["usage"]["type"], "duration")
        self.assertAlmostEqual(completed["usage"]["seconds"], 2.0, delta=0.01)
        # Settled engine text: the deltas join to the final transcript.
        self.assertEqual("".join(d["delta"] for d in rig.of(DELTA)), completed["transcript"])
        self.assertEqual(len(rig.of(DELTA)), 10)

    async def test_the_engine_gets_one_request_per_item_with_the_audio_resampled_once(self) -> None:
        rig = await self.run_sequence("A")
        self.assertEqual(len(self.engine.requests), 1)
        seen = self.engine.requests[0]
        sent = pcm(200, speech=True) * 10
        self.assertEqual(bytes(seen.body), LinearResampler(RATE, 16000).process(sent))
        self.assertTrue(seen.terminated)
        self.assertFalse(seen.cut)
        self.assertEqual(seen.query["sample_rate"], "16000")
        self.assertEqual(rig.turn_records[0].audio_bytes, len(seen.body))

    async def test_C_openwhispr_live_transcribe(self) -> None:
        rig = await self.run_sequence("C")
        self.assert_matches(rig, "C")
        self.assertFalse([t for t in rig.types() if t.startswith("input_audio_buffer.speech_")])
        completed = rig.of(COMPLETED)[0]
        self.assertEqual("".join(d["delta"] for d in rig.of(DELTA)), completed["transcript"])
        self.assertEqual(len(completed["transcript"].split()), 25)  # 15 burst + 10 paced frames, one word each
        record = rig.turn_records[0]
        self.assertLess(record.commit_to_final_ms, 500)
        await rig.close(client_gone=True)
        self.assertEqual(rig.session_records[-1].status, "succeeded")
        self.assertEqual(rig.session_records[-1].items_committed, 1)

    async def test_E_empty_and_short_commits(self) -> None:
        rig = await self.rig()
        await rig.send({**UPDATE_MANUAL})
        await rig.send({"type": "input_audio_buffer.commit", "event_id": "evt_empty"})
        await rig.send({"type": "input_audio_buffer.append", "audio": PLACEHOLDERS["QUIET_60MS"]})
        await rig.send({"type": "input_audio_buffer.commit", "event_id": "evt_short"})
        self.assertEqual(rig.types(), ["session.created", "session.updated", "error", "error"])
        for error, echoed in zip(rig.of("error"), ("evt_empty", "evt_short")):
            body = error["error"]
            self.assertEqual((body["type"], body["code"], body["event_id"]), ("invalid_request_error", "input_audio_buffer_commit_empty", echoed))
            self.assertIn("buffer too small", body["message"])
            self.assertIn("100ms", body["message"])
        # The session stays open and a later valid turn completes (the 60 ms stay in the open item).
        await rig.append(200, speech=True, count=2)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(len(rig.of(COMPLETED)), 1)
        self.assertEqual(len(rig.of("input_audio_buffer.committed")), 1)

    async def test_F_clear(self) -> None:
        rig = await self.run_sequence("F")
        self.assert_matches(rig, "F")
        self.assertEqual(rig.of("error")[0]["error"]["code"], "input_audio_buffer_commit_empty")
        self.assertEqual(rig.of(COMPLETED), [])
        self.assertEqual(rig.of("input_audio_buffer.committed"), [])
        await rig.wait_for(lambda: self.engine.requests and self.engine.requests[0].finished)
        self.assertTrue(self.engine.requests[0].cut)
        self.assertFalse(self.engine.requests[0].terminated)
        self.assertEqual(rig.turn_records, [])  # an item the client never committed has no turn receipt
        # Clear on an empty buffer still answers cleared.
        await rig.send({"type": "input_audio_buffer.clear"})
        self.assertEqual(rig.types()[-1], "input_audio_buffer.cleared")

    async def test_G_invalid_events(self) -> None:
        rig = await self.run_sequence("G")
        self.assert_matches(rig, "G")
        errors = [event["error"] for event in rig.of("error")]
        self.assertEqual([e["event_id"] for e in errors], [None, "evt_notype", "evt_conv", "evt_badrate", "evt_both", "evt_model", "evt_b64"])
        self.assertEqual(errors[1]["code"], "invalid_event")
        self.assertEqual(errors[2]["code"], "invalid_event")
        self.assertEqual(errors[3]["param"], "session.audio.input.format.rate")
        self.assertEqual(errors[4]["param"], "session.audio.input.transcription.languages")
        self.assertEqual((errors[5]["code"], errors[5]["param"]), ("model_not_found", "session.audio.input.transcription.model"))
        self.assertEqual(errors[6]["param"], "audio")
        self.assertEqual(rig.of("session.updated"), [])
        # Nothing changed: the session is still the one session.created announced.
        await rig.send({"type": "session.update", "session": {"type": "transcription"}})
        self.assertEqual(rig.of("session.updated")[0]["session"]["audio"]["input"]["transcription"]["model"], "gpt-live-transcribe")
        self.assertEqual(rig.of("session.updated")[0]["session"]["audio"]["input"]["format"]["rate"], 24000)

    async def test_H_disconnect_mid_turn(self) -> None:
        rig = await self.run_sequence("H")
        self.assertTrue(match_expected(rig.types(), SEQUENCES["H"]["expect"]))
        await rig.wait_for(lambda: self.engine.requests and self.engine.requests[0].finished)
        seen = self.engine.requests[0]
        self.assertTrue(seen.cut)
        self.assertFalse(seen.terminated)
        self.assertEqual(rig.session_records[-1].status, "cancelled")
        self.assertEqual(rig.session_records[-1].items_abandoned, 1)
        self.assertEqual([record for record in rig.turn_records if record.status == "succeeded"], [])
        self.assertEqual(self.engine.open_requests, 0)
        self.assertEqual(rig.session._tasks, set())

    async def test_I_backend_failure(self) -> None:
        self.engine.mode = "fail_after_first_delta"
        self.engine.fail_text = "CUDA out of memory at /srv/engine/model.gguf"
        rig = await self.run_sequence("I")
        self.assert_matches(rig, "I")
        failed = rig.of(FAILED)[0]
        committed = rig.of("input_audio_buffer.committed")[0]
        self.assertEqual(failed["item_id"], committed["item_id"])
        self.assertEqual(failed["error"]["type"], "transcription_error")
        text = json.dumps(failed)
        for leaked in ("CUDA", "/srv", "127.0.0.1", str(self.engine.port)):
            self.assertNotIn(leaked, text)
        # The socket stays open and the next turn is served.
        self.engine.mode = "settled"
        await rig.append(200, speech=True, count=2)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(len(rig.of(COMPLETED)), 1)
        self.assertEqual(rig.session_records or [], [])
        self.assertEqual([record.status for record in rig.turn_records], ["failed", "succeeded"])

    async def test_K_item_delete(self) -> None:
        rig = await self.run_sequence("K")
        self.assert_matches(rig, "K")
        self.assertEqual(rig.of("conversation.item.deleted")[0]["item_id"], rig.of("input_audio_buffer.committed")[0]["item_id"])
        self.assertEqual(rig.of("error")[0]["error"]["code"], "item_delete_invalid_item_id")


class ServerVadSequences(EngineCase):
    async def test_B_reference_server_vad(self) -> None:
        rig = await self.run_sequence("B")
        self.assert_matches(rig, "B")
        started, stopped = rig.of("input_audio_buffer.speech_started")[0], rig.of("input_audio_buffer.speech_stopped")[0]
        committed, completed = rig.of("input_audio_buffer.committed")[0], rig.of(COMPLETED)[0]
        self.assertEqual(started["item_id"], stopped["item_id"])
        self.assertEqual(stopped["item_id"], committed["item_id"])
        self.assertEqual(committed["item_id"], completed["item_id"])
        self.assertEqual(started["audio_start_ms"], 700)
        self.assertIn(stopped["audio_end_ms"], range(2500, 2533))
        self.assertIsNone(committed["previous_item_id"])
        self.assertEqual(rig.vad_made, 1)

    async def test_the_engine_hears_the_pre_roll_and_the_speech_but_not_the_silence_before_it(self) -> None:
        rig = await self.run_sequence("B")
        body = bytes(self.engine.requests[0].body)
        # 8 pre-roll windows of 40 ms (ceil(300/40)) + 1000 ms of speech + the silence up to the stop (13 windows of 40 ms).
        self.assertEqual(len(body), (8 * 40 + 1000 + 13 * 40) * 32)
        self.assertEqual(len(self.engine.requests), 1)
        self.assertTrue(self.engine.requests[0].terminated)

    async def test_D_openwhispr_server_vad_legacy_model(self) -> None:
        rig = await self.run_sequence("D")
        self.assert_matches(rig, "D")
        starts, stops = rig.of("input_audio_buffer.speech_started"), rig.of("input_audio_buffer.speech_stopped")
        committed = rig.of("input_audio_buffer.committed")
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["item_id"], starts[0]["item_id"])
        self.assertEqual(committed[1]["item_id"], starts[1]["item_id"])
        self.assertEqual(committed[1]["previous_item_id"], committed[0]["item_id"])
        # audio_end_ms is a position in the audio the client appended, so the client can turn it back into bytes.
        appended_ms = 6 * 200 + 5 * 200 + 3 * 200
        self.assertLessEqual(stops[0]["audio_end_ms"], appended_ms)
        self.assertEqual(stops[0]["audio_end_ms"], 1200 + 600)
        self.assertGreaterEqual(starts[1]["audio_start_ms"], stops[0]["audio_end_ms"])
        self.assertNotEqual(rig.of(COMPLETED)[0]["transcript"], "")
        self.assertEqual(len(self.engine.requests), 2)
        self.assertTrue(all(request.terminated for request in self.engine.requests))
        self.assertEqual(self.engine.open_requests, 0)

    async def test_J_warm_socket_holds_no_engine_request_while_idle(self) -> None:
        rig = await self.rig()
        await rig.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
            "transcription": {"model": "gpt-4o-mini-transcribe"}, "turn_detection": {"type": "server_vad"}}}}})
        await asyncio.sleep(0.05)
        self.assertEqual(self.engine.requests, [])  # an open warm socket does not open an engine request
        await rig.append(200, speech=True, count=5)
        await rig.append(200, speech=False, count=4)
        await rig.settle_all()
        self.assert_matches(rig, "J")
        self.assertEqual(self.engine.open_requests, 0)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.engine.requests), 1)
        await rig.append(200, speech=False, count=3)  # silence after the item: still no engine request
        self.assertEqual(len(self.engine.requests), 1)

    async def test_a_manual_commit_in_listening_with_silence_is_completed_empty_without_the_engine(self) -> None:
        rig = await self.rig()
        await rig.send(update(audio={"input": {"transcription": {"model": "gpt-4o-mini-transcribe"}, "turn_detection": {"type": "server_vad"}}}))
        await rig.send({"type": "input_audio_buffer.commit", "event_id": "evt_none"})
        self.assertEqual(rig.of("error")[0]["error"]["code"], "input_audio_buffer_commit_empty")
        await rig.append(200, speech=False, count=2)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(rig.of(COMPLETED)[0]["transcript"], "")
        self.assertEqual(self.engine.requests, [])
        self.assertEqual(rig.turn_records[0].engine_requests, 0)
        # With under 100 ms of new audio since that commit, a commit is empty again.
        await rig.append(60, speech=False)
        await rig.send({"type": "input_audio_buffer.commit"})
        self.assertEqual(len(rig.of("error")), 2)

    async def test_a_commit_after_the_vad_already_committed_with_little_new_audio_is_empty(self) -> None:
        rig = await self.rig()
        await rig.send(update(audio={"input": {"transcription": {"model": "gpt-4o-mini-transcribe"},
                                               "turn_detection": {"type": "server_vad"}}}))
        await rig.append(200, speech=True, count=5)
        await rig.append(520, speech=False)       # exactly the 500 ms of silence, in whole 40 ms windows: the VAD stops here
        await rig.settle_all()
        await rig.append(60, speech=False)        # 40 ms of it fills a window; the rest waits
        await rig.send({"type": "input_audio_buffer.commit"})
        self.assertEqual(rig.of("error")[-1]["error"]["code"], "input_audio_buffer_commit_empty")


class SessionConfigurationTests(EngineCase):
    async def test_session_created_carries_the_route_default_and_that_models_turn_mode(self) -> None:
        rig = await self.rig()
        session = rig.events[0]["session"]
        self.assertEqual(session["id"].split("_")[0], "sess")
        self.assertEqual(session["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertEqual(session["audio"]["input"]["transcription"], {"model": "gpt-live-transcribe"})
        self.assertIsNone(session["audio"]["input"]["turn_detection"])
        self.assertIn("expires_at", session)
        other = await self.rig(default_model="gpt-4o-mini-transcribe")
        self.assertEqual(other.events[0]["session"]["audio"]["input"]["turn_detection"],
                         {"type": "server_vad", "threshold": 0.5, "prefix_padding_ms": 300, "silence_duration_ms": 500})

    async def test_naming_a_model_without_turn_detection_takes_that_models_default_until_the_client_sets_one(self) -> None:
        rig = await self.rig()
        await rig.send(update(audio={"input": {"transcription": {"model": "gpt-4o-mini-transcribe"}}}))
        self.assertEqual(rig.events[-1]["session"]["audio"]["input"]["turn_detection"]["type"], "server_vad")
        await rig.send(update(audio={"input": {"turn_detection": None}}))
        await rig.send(update(audio={"input": {"transcription": {"model": "gpt-4o-mini-transcribe"}}}))
        await rig.send(update(audio={"input": {"transcription": {"model": "gpt-live-transcribe"}}}))
        self.assertIsNone(rig.events[-1]["session"]["audio"]["input"]["turn_detection"])

    async def test_an_update_merges_fields_and_echoes_the_effective_session(self) -> None:
        rig = await self.rig()
        await rig.send(update(include=["item.input_audio_transcription.logprobs"], audio={"input": {
            "format": {"type": "audio/pcm", "rate": 16000},
            "transcription": {"model": "gpt-live-transcribe", "language": "en", "prompt": "Dictation.", "keywords": ["Azizam"], "delay": 1},
            "turn_detection": {"type": "server_vad", "threshold": 0.6, "silence_duration_ms": 600, "prefix_padding_ms": 500,
                               "create_response": False},
            "noise_reduction": {"type": "near_field"}}}))
        session = rig.events[-1]["session"]
        audio = session["audio"]["input"]
        self.assertEqual(audio["format"]["rate"], 16000)
        self.assertEqual(audio["transcription"], {"model": "gpt-live-transcribe", "language": "en", "prompt": "Dictation.",
                                                    "keywords": ["Azizam"], "delay": 1})
        self.assertEqual(audio["turn_detection"], {"type": "server_vad", "threshold": 0.6, "prefix_padding_ms": 500, "silence_duration_ms": 600})
        self.assertEqual(audio["noise_reduction"], {"type": "near_field"})
        self.assertEqual(session["include"], ["item.input_audio_transcription.logprobs"])
        # A later update that names one field leaves the others alone; null clears turn detection.
        await rig.send(update(audio={"input": {"turn_detection": None}}))
        audio = rig.events[-1]["session"]["audio"]["input"]
        self.assertIsNone(audio["turn_detection"])
        self.assertEqual(audio["transcription"]["language"], "en")
        self.assertEqual(audio["format"]["rate"], 16000)

    async def test_refused_updates_name_the_param_and_change_nothing(self) -> None:
        rig = await self.rig()
        cases = [
            (update(audio={"input": {"turn_detection": {"type": "semantic_vad"}}}), "session.audio.input.turn_detection.type"),
            (update(audio={"input": {"format": {"type": "audio/pcmu"}}}), "session.audio.input.format.type"),
            (update(audio={"input": {"turn_detection": {"type": "server_vad", "threshold": 2}}}), "session.audio.input.turn_detection.threshold"),
            ({"type": "session.update", "session": {"type": "realtime"}}, "session.type"),
            ({"type": "session.update"}, "session"),
        ]
        for event, param in cases:
            with self.subTest(param=param):
                before = len(rig.events)
                await rig.send({**event, "event_id": "evt_x"})
                self.assertEqual(len(rig.events), before + 1)
                error = rig.events[-1]["error"]
                self.assertEqual((error["param"], error["event_id"]), (param, "evt_x"))
        self.assertEqual(rig.of("session.updated"), [])

    async def test_the_model_policy_runs_at_each_update_and_a_refusal_keeps_the_previous_model(self) -> None:
        def choose(name):
            if name == "gpt-4o-mini-transcribe":
                raise rt.SessionRefused("model_not_allowed", "This key may not use that model.")
            return rt.ModelChoice(name, server_vad_default=False, service_id="fake-stt")
        rig = await self.rig(choose_model=choose, default_model="gpt-live-transcribe")
        await rig.send(update(audio={"input": {"transcription": {"model": "gpt-4o-mini-transcribe"}}}))
        error = rig.events[-1]["error"]
        self.assertEqual(error["code"], "model_not_allowed")
        self.assertEqual(error["param"], "session.audio.input.transcription.model")
        await rig.send(update())
        self.assertEqual(rig.events[-1]["session"]["audio"]["input"]["transcription"]["model"], "gpt-live-transcribe")

    async def test_the_beta_update_name_and_other_events_are_refused_and_the_session_stays_open(self) -> None:
        rig = await self.rig()
        await rig.send({"type": "transcription_session.update", "session": {}})
        self.assertIn("session.update", rig.events[-1]["error"]["message"])
        await rig.session.handle(None)  # a binary frame
        self.assertEqual(rig.events[-1]["error"]["code"], "invalid_event")
        await rig.send({"type": "conversation.item.create"})
        self.assertEqual(rig.events[-1]["error"]["code"], "invalid_event")
        await rig.send("[1, 2]")
        self.assertEqual(rig.events[-1]["error"]["code"], "invalid_event")
        self.assertEqual(rig.types().count("error"), 4)

    async def test_append_checks_bad_base64_odd_length_and_size(self) -> None:
        rig = await self.rig()
        await rig.send({"type": "input_audio_buffer.append", "audio": "AAA"})   # base64 of an odd byte count after padding is bad
        await rig.send({"type": "input_audio_buffer.append", "audio": "AQ=="})  # one byte
        await rig.send({"type": "input_audio_buffer.append", "audio": 5})
        await rig.send({"type": "input_audio_buffer.append", "audio": "A" * (21 * 1024 * 1024)})
        self.assertEqual([e["error"]["param"] for e in rig.of("error")], ["audio"] * 4)
        self.assertEqual(self.engine.requests, [])
        await rig.send({"type": "input_audio_buffer.append", "audio": ""})  # empty: nothing to do, no reply
        self.assertEqual(rig.types().count("error"), 4)

    async def test_a_format_change_with_an_item_open_applies_from_the_next_item(self) -> None:
        rig = await self.rig()
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True)
        await rig.send(update(audio={"input": {"format": {"type": "audio/pcm", "rate": 16000}}}))
        await rig.send({"type": "input_audio_buffer.append", "audio": b64(200, speech=True, rate=24000)})
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        first = bytes(self.engine.requests[0].body)
        self.assertEqual(len(first), 2 * 6400)  # both frames were read at 24 kHz
        await rig.send({"type": "input_audio_buffer.append", "audio": b64(200, speech=True, rate=16000)})
        await rig.send({"type": "input_audio_buffer.append", "audio": b64(200, speech=True, rate=16000)})
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(len(bytes(self.engine.requests[1].body)), 2 * 6400)  # now read at 16 kHz: passed through


class FailureAndLimitTests(EngineCase):
    async def test_an_engine_that_cannot_be_opened_fails_the_item_when_it_is_committed(self) -> None:
        rig = await self.rig()
        rig.fail_open = rt.EngineOpenFailure("engine_unavailable", "The transcription engine is not available.")
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=2)
        self.assertEqual(rig.types()[-1], "session.updated")  # nothing is reported before the commit
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(rig.types()[-2:], ["input_audio_buffer.committed", FAILED])
        self.assertEqual(rig.of(FAILED)[0]["error"]["code"], "engine_unavailable")

    async def test_a_final_that_does_not_come_in_time_fails_the_item_and_cuts_the_request(self) -> None:
        self.engine.mode = "hang"
        rig = await self.rig(final_wait_s=0.15)
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=2)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.wait_for(FAILED)
        self.assertEqual(rig.of(FAILED)[0]["error"]["code"], "engine_timeout")
        await rig.wait_for(lambda: self.engine.requests[0].client_closed)
        self.assertEqual(rig.types().count(FAILED) + rig.types().count(COMPLETED), 1)

    async def test_an_item_past_the_request_cap_goes_on_in_a_new_request_with_the_same_item_id(self) -> None:
        rig = await self.rig(max_request_seconds=0.5)
        await rig.send(UPDATE_MANUAL)
        for _ in range(5):                      # 1 s of audio at 200 ms a frame
            await rig.append(200, speech=True)
            await asyncio.sleep(0.01)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(len(self.engine.requests), 2)
        self.assertTrue(all(request.terminated for request in self.engine.requests))
        self.assertEqual(len(rig.of("input_audio_buffer.committed")), 1)
        completed = rig.of(COMPLETED)[0]
        item_id = completed["item_id"]
        self.assertTrue(all(delta["item_id"] == item_id for delta in rig.of(DELTA)))
        self.assertEqual(len(completed["transcript"].split()), len(rig.of(DELTA)))
        self.assertEqual(rig.turn_records[0].engine_requests, 2)
        self.assertEqual(sum(len(request.body) for request in self.engine.requests), 5 * 6400)  # every sample reached an engine once

    async def test_a_manual_item_whose_client_goes_quiet_ends_its_engine_request_and_continues_in_a_new_one(self) -> None:
        rig = await self.rig(idle_rotate_s=0.1)
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=2)
        await rig.wait_for(lambda: self.engine.requests and self.engine.requests[0].terminated)
        self.assertEqual(self.engine.open_requests, 0)
        await rig.append(200, speech=True, count=2)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(len(self.engine.requests), 2)
        self.assertEqual(len(rig.of("input_audio_buffer.committed")), 1)

    async def test_a_slow_item_goes_on_in_a_new_request_before_the_request_deadline_even_with_little_audio(self) -> None:
        # Push-to-talk with short gaps: the audio cap is far away, but the engine call has a wall-clock deadline.
        now = [1000.0]
        rig = await self.rig(clock=lambda: now[0], max_request_seconds=600, idle_rotate_s=3600)
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True)
        now[0] += 599
        await rig.append(200, speech=True)
        self.assertEqual(len(rig.opened), 1)                 # 599 s old: still inside its limit
        now[0] += 2
        await rig.append(200, speech=True)
        self.assertEqual(len(rig.opened), 2)                 # 601 s old: the item went on in a new request
        now[0] += 1
        await rig.append(200, speech=True)
        self.assertEqual(len(rig.opened), 2)                 # the new request starts its own age
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        self.assertEqual(len(rig.of("input_audio_buffer.committed")), 1)
        self.assertEqual(len(rig.of(COMPLETED)), 1)
        self.assertEqual(rig.turn_records[0].engine_requests, 2)

    @staticmethod
    async def _silence():
        await asyncio.Event().wait()

    async def test_a_session_whose_client_sends_nothing_ends_and_says_idle(self) -> None:
        rig = await self.rig(idle_close_s=0.05)
        self.assertIsNone(await rig.session.next_frame(self._silence))
        self.assertEqual(rig.session.ended, "idle")
        self.assertEqual(rig.types(), ["session.created"])     # an idle end is a plain close, not an error

    async def test_frames_put_off_the_idle_end_but_never_the_end_of_the_session(self) -> None:
        now = [1000.0]
        rig = await self.rig(clock=lambda: now[0], session_seconds=3600, idle_close_s=900)

        async def frame():
            return "frame"
        for _ in range(4):                                     # a frame every 899 s: never idle
            self.assertEqual(await rig.session.next_frame(frame), "frame")
            now[0] += 899
        self.assertEqual((rig.session.ended, rig.of("error")), ("", []))
        now[0] += 4                                            # 3600 s old, and a frame is waiting
        self.assertIsNone(await rig.session.next_frame(frame))
        self.assertEqual(rig.session.ended, "session_expired")
        self.assertEqual([e["error"]["code"] for e in rig.of("error")], ["session_expired"])

    async def test_the_session_says_when_it_will_expire(self) -> None:
        rig = await self.rig(session_seconds=120)
        self.assertAlmostEqual(rig.events[0]["session"]["expires_at"], time.time() + 120, delta=5)

    async def test_speech_in_progress_at_either_limit_gets_its_text_before_the_session_ends(self) -> None:
        for limits, tail in (({"session_seconds": 0.5}, ["error"]), ({"idle_close_s": 0.1}, [])):
            with self.subTest(limits):
                rig = await self.rig(**limits)
                await rig.send(UPDATE_MANUAL)
                await rig.append(200, speech=True, count=2)    # never committed by the client
                self.assertIsNone(await rig.session.next_frame(self._silence))
                self.assertEqual(rig.types()[-1 - len(tail):], [COMPLETED, *tail])
                self.assertTrue(rig.of(COMPLETED)[0]["transcript"])
                await rig.session.close(reason=rig.session.ended)
                self.assertEqual([r.status for r in rig.turn_records], ["succeeded"])
                self.assertEqual((rig.session_records[0].status, rig.session_records[0].items_abandoned), ("succeeded", 0))
                self.assertEqual(self.engine.open_requests, 0)

    async def test_an_engine_that_hangs_at_the_limit_does_not_hold_the_session_and_the_client_hears_it(self) -> None:
        self.engine.mode = "hang"
        rig = await self.rig(idle_close_s=0.05, ending_wait_s=0.1)
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=2)
        self.assertIsNone(await asyncio.wait_for(rig.session.next_frame(self._silence), 5))
        self.assertEqual([e["error"]["code"] for e in rig.of(FAILED)], ["engine_timeout"])
        self.assertEqual(rig.of(COMPLETED), [])
        await rig.session.close(reason=rig.session.ended)
        await rig.wait_for(lambda: self.engine.requests[0].client_closed)
        self.assertEqual([r.status for r in rig.turn_records], ["failed"])

    async def test_speech_whose_commit_does_not_get_through_at_the_limit_is_reported_failed(self) -> None:
        rig = await self.rig(idle_close_s=0.05, ending_wait_s=0.1)
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=2)

        async def stuck() -> None:
            await asyncio.Event().wait()
        rig.session._commit = stuck
        self.assertIsNone(await asyncio.wait_for(rig.session.next_frame(self._silence), 5))
        self.assertEqual([e["error"]["code"] for e in rig.of(FAILED)], ["engine_timeout"])
        await rig.session.close(reason=rig.session.ended)
        self.assertEqual([r.status for r in rig.turn_records], ["failed"])
        self.assertEqual(rig.session_records[0].items_abandoned, 0)

    async def test_a_last_event_that_is_being_sent_at_the_limit_still_goes_out(self) -> None:
        for mode, kind, status in ((self.engine.mode, COMPLETED, "succeeded"), ("hang", FAILED, "failed")):
            with self.subTest(kind):
                self.engine.mode = mode
                rig = await self.rig(idle_close_s=0.05, final_wait_s=5.0 if kind == COMPLETED else 0.05)
                send, sending, go_on = rig.session._send_text, asyncio.Event(), asyncio.Event()

                async def slow(text: str) -> None:
                    if json.loads(text)["type"] == kind:
                        sending.set()
                        await go_on.wait()
                    await send(text)
                rig.session._send_text = slow
                await rig.send(UPDATE_MANUAL)
                await rig.append(200, speech=True, count=2)
                await rig.send({"type": "input_audio_buffer.commit"})
                await sending.wait()
                asyncio.get_running_loop().call_later(0.3, go_on.set)
                self.assertIsNone(await rig.session.next_frame(self._silence))
                await rig.session.close(reason=rig.session.ended)
                self.assertEqual(len(rig.of(kind)), 1)
                self.assertEqual([r.status for r in rig.turn_records], [status])

    async def test_a_final_that_becomes_overdue_during_the_ending_is_still_reported(self) -> None:
        self.engine.mode = "hang"
        rig = await self.rig(idle_close_s=0.05, final_wait_s=0.2)
        send = rig.session._send_text

        async def slow(text: str) -> None:
            await asyncio.sleep(0.05)
            await send(text)
        rig.session._send_text = slow
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=2)             # the ending commits it; its final is overdue 0.2 s later
        self.assertIsNone(await rig.session.next_frame(self._silence))
        self.assertEqual([e["error"]["code"] for e in rig.of(FAILED)], ["engine_timeout"])
        await rig.session.close(reason=rig.session.ended)
        self.assertEqual([r.status for r in rig.turn_records], ["failed"])

    async def test_a_blocked_delta_send_ends_an_active_session_even_while_waiting_for_input(self) -> None:
        rig = await self.rig(send_timeout_s=0.05)
        await rig.send(UPDATE_MANUAL)
        rig.session._send_text = lambda text: asyncio.Event().wait()
        await rig.append(400, speech=True)
        self.assertIsNone(await asyncio.wait_for(rig.session.next_frame(self._silence), 1))
        self.assertEqual(rig.session.ended, "client_timeout")
        await rig.close()
        self.assertTrue(rig.turns[0]._closed)

    async def test_a_client_that_no_longer_reads_does_not_hold_the_end(self) -> None:
        now = [1000.0]
        rig = await self.rig(clock=lambda: now[0], session_seconds=60, ending_wait_s=0.1)
        rig.session._send_text = lambda text: asyncio.Event().wait()   # the connection's buffer is full
        now[0] += 61
        self.assertIsNone(await asyncio.wait_for(rig.session.next_frame(self._silence), 5))
        self.assertEqual(rig.session.ended, "session_expired")

    async def test_clear_cuts_every_request_of_the_item_and_no_delta_follows_cleared(self) -> None:
        # An idle rotation leaves an earlier request still answering; clear must cut it too.
        self.engine.mode, self.engine.delay_s = "slow", 0.15
        rig = await self.rig(idle_rotate_s=0.05)
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=3)
        await rig.wait_for(lambda: self.engine.requests and self.engine.requests[0].terminated)
        await rig.append(200, speech=True)                    # a second request under the same item
        await rig.wait_for(lambda: len(self.engine.requests) == 2)
        await rig.send({"type": "input_audio_buffer.clear"})
        await rig.wait_for("input_audio_buffer.cleared")
        self.assertEqual(len(rig.turns), 2)
        self.assertTrue(all(turn._closed for turn in rig.turns), "an earlier request of the item was left open")
        seen = len(rig.events)
        await asyncio.sleep(0.6)                              # longer than the engine's own delay between answers
        self.assertEqual(rig.types()[seen:], [])              # nothing after cleared: no delta, no terminal event
        self.assertEqual(rig.types().count("input_audio_buffer.cleared"), 1)
        self.assertEqual([t for t in rig.types() if t in TERMINAL], [])

    async def test_closing_with_an_item_still_settling_cuts_its_request_and_records_it_cancelled(self) -> None:
        self.engine.mode = "slow"
        self.engine.delay_s = 5.0
        rig = await self.rig()
        await rig.send(UPDATE_MANUAL)
        await rig.append(200, speech=True, count=2)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.close(client_gone=True)
        self.assertEqual([record.status for record in rig.turn_records], ["cancelled"])
        self.assertEqual(rig.session_records[0].items_committed, 1)
        self.assertEqual(rig.session_records[0].status, "succeeded")  # no item was open: the client left cleanly

    async def test_a_session_ending_in_failure_is_recorded_failed(self) -> None:
        rig = await self.rig()
        await rig.session.close(code=1011, failed=True)
        self.assertEqual(rig.session_records[0].status, "failed")
        self.assertEqual(rig.session_records[0].close_code, 1011)


class RecordTests(EngineCase):
    async def test_records_hold_facts_and_never_audio_or_text(self) -> None:
        rig = await self.rig()
        await rig.send(update(audio={"input": {"transcription": {"model": "gpt-live-transcribe", "language": "en", "prompt": "CANARYPROMPT",
                                                                  "keywords": ["x"]}, "turn_detection": None}}))
        await rig.append(200, speech=True, count=3)
        await rig.send({"type": "input_audio_buffer.commit"})
        await rig.settle_all()
        await rig.close()
        turn, session = rig.turn_records[0], rig.session_records[0]
        self.assertEqual((turn.status, turn.shape, turn.backend, turn.resolved_model, turn.requested_model),
                         ("succeeded", "live-pcm-sse", "fake-stt", "stream-model", "gpt-live-transcribe"))
        self.assertEqual(turn.engine_requests, 1)
        self.assertAlmostEqual(turn.audio_seconds, 0.6, delta=0.01)
        self.assertEqual(turn.accepted_inputs, ("audio", "language", "prompt"))
        self.assertEqual(turn.ignored_inputs, ("keywords",))
        self.assertIsNotNone(turn.first_delta_ms)
        self.assertIsNotNone(turn.commit_to_final_ms)
        self.assertEqual((session.turn_mode, session.items_committed, session.items_failed, session.audio_bytes_in),
                         ("manual", 1, 0, 3 * 9600))
        self.assertEqual(session.status, "succeeded")
        blob = repr(turn) + repr(session)
        self.assertNotIn("CANARYPROMPT", blob)
        self.assertNotIn("word0", blob)
        self.assertNotIn(b64(200, speech=True), blob)


class ResamplerTests(unittest.TestCase):
    def test_chunked_input_gives_the_same_samples_as_the_whole_signal(self) -> None:
        import random
        rng = random.Random(7)
        from array import array
        signal = array("h", [rng.randint(-32768, 32767) for _ in range(24000)]).tobytes()
        for src, dst in ((24000, 16000), (48000, 16000), (16000, 24000), (16000, 16000)):
            whole = LinearResampler(src, dst).process(signal)
            chunked = LinearResampler(src, dst)
            pieces, position = [], 0
            while position < len(signal):
                step = rng.choice([2, 6, 100, 4800])
                pieces.append(chunked.process(signal[position:position + step]))
                position += step
            self.assertEqual(b"".join(pieces), whole, (src, dst))

    def test_the_output_count_is_the_ratio_of_the_input_count(self) -> None:
        out = LinearResampler(24000, 16000).process(pcm(2000, speech=True))
        self.assertEqual(len(out) // 2, 32000)
        self.assertEqual(len(LinearResampler(48000, 16000).process(pcm(1000, speech=True, rate=48000))) // 2, 16000)

    def test_a_constant_signal_stays_constant_and_a_ramp_is_interpolated(self) -> None:
        from array import array
        out = array("h")
        out.frombytes(LinearResampler(24000, 16000).process(pcm(100, speech=True)))
        self.assertEqual(set(out), {1000})
        ramp = array("h", range(0, 3000, 3)).tobytes()  # 1000 samples
        resampled = array("h")
        resampled.frombytes(LinearResampler(24000, 16000).process(ramp))
        self.assertEqual(list(resampled[:4]), [0, 4, 9, 13])  # positions 0, 1.5, 3, 4.5 of a slope-3 ramp


if __name__ == "__main__":
    unittest.main()
