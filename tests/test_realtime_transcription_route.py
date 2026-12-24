"""``GET /v1/realtime?intent=transcription`` through the real route, auth, model table, adapter and receipts.

The fixture's sequences are replayed over a real (Starlette test) WebSocket; the engine is the fake live engine on a loopback
port (its own thread, because the gateway's loop is the test client's). The relay's own tests stay in ``test_realtime_proxy.py``.
"""
from __future__ import annotations

import asyncio
import copy
import json
import queue
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Response

import proxy
from tests.speech_tier_helpers import RouteCase
from tests.support.fake_upstream.live_engine import ThreadedFakeLiveEngine
from tests.support.realtime_transcription import (
    DELTA, PLACEHOLDERS, TERMINAL, MarkedVad, check_global_invariants, b64, load_sequences, match_expected, replay,
)

SEQUENCES = load_sequences()
COMPLETED = "conversation.item.input_audio_transcription.completed"
LIVE_ENGINE_ROW = {"service": "stt-nemotron", "model": "nemotron-3.5-asr-streaming-0.6b", "realtime_turn_detection": "none"}


class Socket:
    """A test WebSocket with a reader thread, so a missing event is a timeout and not a hang."""

    def __init__(self, ws) -> None:
        self.ws, self.events, self.closed = ws, [], False
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        try:
            while True:
                message = self.ws.receive()
                if message["type"] == "websocket.close":
                    self.closed = True
                    return
                if message.get("text") is not None:
                    self.events.append(json.loads(message["text"]))
        except Exception:  # noqa: BLE001 - the socket ended under the reader
            self.closed = True

    def send(self, event: dict | str) -> None:
        self.ws.send_text(event if isinstance(event, str) else json.dumps(event))

    def wait(self, condition, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            if condition(self.events):
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out; saw {[e['type'] for e in self.events]}")
            time.sleep(0.003)

    def types(self) -> list[str]:
        return [event["type"] for event in self.events]

    def of(self, kind: str) -> list[dict]:
        return [event for event in self.events if event["type"] == kind]

    def settled(self) -> bool:
        committed = {e["item_id"] for e in self.events if e["type"] == "input_audio_buffer.committed"}
        return committed <= {e["item_id"] for e in self.events if e["type"] in TERMINAL}


class RealtimeTranscriptionCase(RouteCase):
    def setUp(self) -> None:
        super().setUp()
        self.engine = ThreadedFakeLiveEngine().start()
        self.addCleanup(self.engine.stop)
        nemotron = self.cfg["backends"]["stt-nemotron"]
        nemotron["port"] = self.engine.port
        nemotron["live_transcription"] = {"protocol": "live-pcm-sse", "model": "stream-model", "input_rate": 16000}
        engines = self.cfg["model_aliases"]["transcriptions"]["engines"]
        engines["gpt-live-transcribe"] = dict(LIVE_ENGINE_ROW)
        self.finalized: list = []
        proxy.receipt_store.finalize.side_effect = lambda receipt, *a, **k: self.finalized.append(copy.deepcopy(receipt)) or True
        self.sockets: list[Socket] = []

    def connect(self, url: str = "/v1/realtime?intent=transcription", **kwargs) -> Socket:
        context = self.client.websocket_connect(url, **kwargs)
        ws = context.__enter__()
        sock = Socket(ws)
        self.addCleanup(lambda: self._leave(context, sock))
        self.sockets.append(sock)
        sock.wait(lambda events: events)  # session.created arrives before anything is read
        return sock

    def _leave(self, context, sock: Socket) -> None:
        """Close from the client and let the gateway finish its receipts: leaving the block at once cancels the app mid-write."""
        wanted = self._left = getattr(self, "_left", 0) + 1
        with __import__("contextlib").suppress(Exception):
            sock.ws.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(self.receipts("realtime.session")) < wanted:
            time.sleep(0.01)
        context.__exit__(None, None, None)

    def receipts(self, intent: str) -> list:
        return [receipt for receipt in self.finalized if receipt.intent == intent]

    def replay(self, letter: str, sock: Socket) -> None:
        async def run() -> None:
            async def send(text: str) -> None:
                sock.send(text)

            async def wait(kind, timeout) -> None:
                if callable(kind):
                    await asyncio.to_thread(sock.wait, lambda events: kind(), timeout)
                else:
                    await asyncio.to_thread(sock.wait, lambda events: any(e["type"] == kind for e in events), timeout)

            async def close() -> None:
                sock.ws.close()
            await replay(SEQUENCES[letter], send, events=lambda: sock.events, wait=wait, close=close)
        asyncio.run(run())
        if letter not in "H":
            sock.wait(lambda events: sock.settled())


class SequencesThroughTheSocket(RealtimeTranscriptionCase):
    def check(self, letter: str, sock: Socket) -> None:
        # The last answer can come after the last item has settled (K ends with a refused second delete).
        with __import__("contextlib").suppress(AssertionError):
            sock.wait(lambda events: match_expected([e["type"] for e in events], SEQUENCES[letter]["expect"]))
        self.assertTrue(match_expected(sock.types(), SEQUENCES[letter]["expect"]), f"{letter}: {sock.types()}")
        check_global_invariants(sock.events)

    def test_A_manual_commit(self) -> None:
        sock = self.connect()
        self.replay("A", sock)
        self.check("A", sock)
        completed = sock.of(COMPLETED)[0]
        self.assertEqual("".join(d["delta"] for d in sock.of(DELTA)), completed["transcript"])
        self.assertAlmostEqual(completed["usage"]["seconds"], 2.0, delta=0.01)
        self.assertEqual(len(self.engine.requests), 1)
        self.assertTrue(self.engine.requests[0].terminated)
        self.assertEqual(self.engine.requests[0].query["model"], "stream-model")

    def test_C_openwhispr_live(self) -> None:
        sock = self.connect()
        self.replay("C", sock)
        self.check("C", sock)
        self.assertEqual(len(sock.of(COMPLETED)[0]["transcript"].split()), 25)

    def test_E_F_G_K(self) -> None:
        for letter in "EFGK":
            with self.subTest(sequence=letter):
                sock = self.connect()
                self.replay(letter, sock)
                self.check(letter, sock)

    def test_I_engine_failure_names_nothing(self) -> None:
        self.engine.engine.mode, self.engine.engine.fail_text = "fail_after_first_delta", "CUDA OOM in /srv/engine"
        sock = self.connect()
        self.replay("I", sock)
        self.check("I", sock)
        self.assertNotIn("CUDA", json.dumps(sock.events))
        self.assertNotIn(str(self.engine.port), json.dumps(sock.events))

    def test_B_and_D_server_vad_with_a_scripted_detector(self) -> None:
        with patch.object(proxy, "_realtime_vad_factory", return_value=MarkedVad):
            for letter in "BD":
                with self.subTest(sequence=letter):
                    sock = self.connect()
                    self.replay(letter, sock)
                    self.check(letter, sock)

    def test_H_disconnect_cuts_the_engine_request_and_the_session_receipt_says_cancelled(self) -> None:
        sock = self.connect()
        self.replay("H", sock)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (self.engine.requests and self.engine.requests[0].finished):
            time.sleep(0.01)
        seen = self.engine.requests[0]
        self.assertTrue(seen.cut)
        self.assertFalse(seen.terminated)
        while time.monotonic() < deadline and not self.receipts("realtime.session"):
            time.sleep(0.01)
        self.assertEqual(self.receipts("realtime.session")[0].status, "cancelled")
        self.assertEqual([r for r in self.receipts("audio.transcriptions") if r.status == "succeeded"], [])


class HandshakeTests(RealtimeTranscriptionCase):
    def test_a_missing_key_is_http_401_before_the_upgrade(self) -> None:
        with patch.object(proxy, "authenticate_request", return_value=Response(status_code=401, content=b'{"error":{"code":"invalid_api_key"}}')):
            with self.assertRaises(Exception) as caught:
                with self.client.websocket_connect("/v1/realtime?intent=transcription"):
                    self.fail("the upgrade was accepted")
        self.assertEqual(caught.exception.status_code, 401)

    def test_a_transcription_only_key_works_here_and_is_a_403_on_the_relay(self) -> None:
        def policy(auth_context, path):
            return None if path == "/v1/audio/transcriptions" else Response(status_code=403, content=b'{"error":{"code":"policy_denied"}}')
        with patch.object(proxy, "_enforce_runtime_route_policy", side_effect=policy):
            self.connect()
            with self.assertRaises(Exception) as caught:
                with self.client.websocket_connect("/v1/realtime"):
                    self.fail("the relay accepted a key without chat and speech")
            self.assertEqual(caught.exception.status_code, 403)
        with patch.object(proxy, "_enforce_runtime_route_policy", return_value=Response(status_code=403, content=b"{}")):
            with self.assertRaises(Exception) as caught:
                with self.client.websocket_connect("/v1/realtime?intent=transcription"):
                    self.fail("a key without transcription was accepted")
            self.assertEqual(caught.exception.status_code, 403)

    def test_L_the_key_in_a_subprotocol_is_used_and_never_echoed(self) -> None:
        seen = []
        real = proxy.authenticate_request

        def spy(request, path, *args, **kwargs):
            seen.append(request.headers.get("authorization"))
            return real(request, path, *args, **kwargs)
        with patch.object(proxy, "authenticate_request", side_effect=spy):
            context = self.client.websocket_connect(
                "/v1/realtime?intent=transcription", subprotocols=["realtime", "openai-insecure-api-key.sk-secret"])
            with context as ws:
                self.assertEqual(ws.accepted_subprotocol, "realtime")
                first = json.loads(ws.receive_text())
        self.assertEqual(first["type"], "session.created")
        self.assertNotIn("sk-secret", json.dumps(first))
        self.assertEqual(seen, ["Bearer sk-secret"])

    def test_without_the_intent_the_connection_goes_to_the_relay_and_not_here(self) -> None:
        cfg = proxy.config
        cfg["backends"] = {**cfg["backends"], "realtime": {"host": "127.0.0.1", "port": 8765, "capabilities": ["realtime"]}}
        upstream = MagicMock()
        upstream.__aiter__ = lambda self: self
        upstream.__anext__ = AsyncMock(side_effect=StopAsyncIteration)
        upstream.send, upstream.close, upstream.close_code = AsyncMock(), AsyncMock(), 1000
        connect = AsyncMock(return_value=upstream)
        with patch.object(proxy, "ws_connect", connect), patch.object(proxy, "_ensure_speech_service_ready", AsyncMock(return_value=None)):
            for url in ("/v1/realtime", "/v1/realtime?intent=conversation"):
                with self.client.websocket_connect(url) as ws:
                    ws.close()
            self.assertEqual(connect.await_count, 2)
            self.assertEqual(connect.await_args.args[0], "ws://127.0.0.1:8765/v1/realtime?intent=conversation")
            connect.reset_mock()
            self.connect()  # a transcription session opens no relay connection
            connect.assert_not_called()

    def test_a_gateway_without_the_relay_service_still_serves_transcription_sessions(self) -> None:
        self.cfg["backends"].pop("realtime", None)
        sock = self.connect()
        self.assertEqual(sock.events[0]["type"], "session.created")


class ModelTests(RealtimeTranscriptionCase):
    def send_update(self, sock: Socket, model: str, **audio) -> dict:
        before = len(sock.events)
        sock.send({"type": "session.update", "event_id": "evt_m", "session": {"type": "transcription", "audio": {"input": {
            "transcription": {"model": model}, **audio}}}})
        sock.wait(lambda events: len(events) > before)
        return sock.events[-1]

    def test_the_default_model_has_no_live_engine_and_the_session_still_opens_in_manual_mode(self) -> None:
        sock = self.connect()
        session = sock.events[0]["session"]
        self.assertIsNone(session["audio"]["input"]["turn_detection"])  # no detector ships yet: manual commit is the default
        self.assertEqual(session["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})

    def test_a_model_whose_service_has_no_live_data_is_refused_with_a_code(self) -> None:
        event = self.send_update(self.connect(), "whisper-1")
        self.assertEqual(event["error"]["code"], "model_unavailable")
        self.assertEqual(event["error"]["param"], "session.audio.input.transcription.model")
        self.assertNotIn("stt", json.dumps(event["error"]["message"]).replace("model", ""))

    def test_an_unknown_model_is_model_not_found(self) -> None:
        self.assertEqual(self.send_update(self.connect(), "no-such-model")["error"]["code"], "model_not_found")

    def test_an_openai_name_reaches_the_live_service_and_takes_that_engine_rows_turn_default(self) -> None:
        sock = self.connect()
        event = self.send_update(sock, "gpt-4o-mini-transcribe")
        self.assertEqual(event["type"], "session.updated")
        self.assertIsNone(event["session"]["audio"]["input"]["turn_detection"])  # server_vad is the row's default, no detector yet

    def test_server_vad_is_refused_until_a_detector_ships(self) -> None:
        event = self.send_update(self.connect(), "gpt-live-transcribe", turn_detection={"type": "server_vad"})
        self.assertEqual(event["error"]["code"], "server_vad_unavailable")

    def test_the_model_level_policy_is_judged_at_each_session_update_not_only_at_the_first(self) -> None:
        """Covers ``session.update`` only: a refused update changes nothing and a later one is judged again.

        The session's default model never passes through an update; its judgement is in the next test."""
        sock = self.connect()
        denied = MagicMock(denied=True)
        with patch.object(proxy, "_apply_selected_stt_policy", return_value=denied):
            event = self.send_update(sock, "gpt-live-transcribe")
        self.assertEqual(event["error"]["code"], "model_not_allowed")
        self.assertEqual(self.send_update(sock, "gpt-live-transcribe")["type"], "session.updated")

    def test_the_default_model_is_judged_by_the_policy_when_its_audio_reaches_an_engine(self) -> None:
        """No ``session.update``: the session runs on its default model. A policy that denies every model must still stop it,
        and no engine request is made."""
        real = proxy.domain_rows.route_request_default

        def default(path, field):
            return "gpt-live-transcribe" if field == "model" else real(path, field)
        with patch.object(proxy.domain_rows, "route_request_default", side_effect=default), \
                patch.object(proxy, "_apply_selected_stt_policy", return_value=MagicMock(denied=True)):
            sock = self.connect()
            self.assertEqual(sock.events[0]["session"]["audio"]["input"]["transcription"]["model"], "gpt-live-transcribe")
            sock.send({"type": "input_audio_buffer.append", "audio": PLACEHOLDERS["SPEECH_200MS"]})
            sock.send({"type": "input_audio_buffer.commit"})
            sock.wait(lambda events: sock.settled() and sock.of("input_audio_buffer.committed"))
        failed = sock.of("conversation.item.input_audio_transcription.failed")[0]
        self.assertEqual(failed["error"]["code"], "model_not_allowed")
        self.assertEqual(sock.of(COMPLETED), [])
        self.assertEqual(sock.of(DELTA), [])
        self.assertEqual(self.engine.requests, [])
        self.assertFalse(sock.closed)

    def test_the_same_default_model_runs_when_the_policy_allows_it(self) -> None:
        """The control for the test above: only the policy differs."""
        real = proxy.domain_rows.route_request_default

        def default(path, field):
            return "gpt-live-transcribe" if field == "model" else real(path, field)
        with patch.object(proxy.domain_rows, "route_request_default", side_effect=default):
            sock = self.connect()
            sock.send({"type": "input_audio_buffer.append", "audio": PLACEHOLDERS["SPEECH_200MS"]})
            sock.send({"type": "input_audio_buffer.commit"})
            sock.wait(lambda events: sock.settled() and sock.of(COMPLETED))
        self.assertEqual(len(self.engine.requests), 1)

    def test_an_engine_that_is_not_ready_fails_the_item_and_the_session_goes_on(self) -> None:
        sock = self.connect()
        self.send_update(sock, "gpt-live-transcribe", turn_detection=None)
        with patch.object(proxy, "_ensure_speech_service_ready", AsyncMock(return_value=Response(status_code=503))):
            sock.send({"type": "input_audio_buffer.append", "audio": PLACEHOLDERS["SPEECH_200MS"]})
            sock.send({"type": "input_audio_buffer.commit"})
            sock.wait(lambda events: sock.settled() and any(e["type"] == "input_audio_buffer.committed" for e in events))
        failed = sock.of("conversation.item.input_audio_transcription.failed")[0]
        self.assertEqual(failed["error"]["code"], "engine_unavailable")
        self.assertEqual(self.engine.requests, [])
        self.assertFalse(sock.closed)


class ReceiptTests(RealtimeTranscriptionCase):
    def test_one_session_receipt_and_one_turn_receipt_per_committed_item_with_no_audio_or_text(self) -> None:
        sock = self.connect()
        sock.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
            "transcription": {"model": "gpt-live-transcribe", "prompt": "CANARYPROMPT"}, "turn_detection": None}}}})
        audio = b64(200, speech=True)
        for _ in range(3):
            sock.send({"type": "input_audio_buffer.append", "audio": audio})
        sock.send({"type": "input_audio_buffer.commit"})
        sock.wait(lambda events: sock.settled() and sock.of(COMPLETED))
        sock.ws.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (self.receipts("realtime.session") and self.receipts("audio.transcriptions")):
            time.sleep(0.01)
        (session,), (turn,) = self.receipts("realtime.session"), self.receipts("audio.transcriptions")
        self.assertEqual((session.protocol, session.status, session.path, session.stream), ("openai.realtime", "succeeded", "/v1/realtime", True))
        realtime = session.metadata["realtime"]
        self.assertEqual((realtime["kind"], realtime["turn_mode"], realtime["items_committed"], realtime["items_failed"]),
                         ("transcription", "manual", 1, 0))
        self.assertEqual(realtime["audio_bytes_in"], 3 * 9600)
        self.assertEqual((turn.protocol, turn.status, turn.parent_request_id), ("openai.audio", "succeeded", session.request_id))
        self.assertEqual(turn.requested_model, "gpt-live-transcribe")
        self.assertEqual(turn.resolved_model, "stream-model")
        self.assertEqual(turn.backend, "stt-nemotron")
        self.assertEqual(turn.usage["type"], "duration")
        self.assertAlmostEqual(turn.usage["seconds"], 0.6, delta=0.01)
        self.assertIn("prompt", turn.accepted_inputs)
        self.assertIsNotNone(turn.started_at_ms)
        self.assertIsNotNone(turn.first_output_at_ms)
        self.assertEqual(turn.metadata["realtime"]["shape"], "live-pcm-sse")
        blob = json.dumps([session.to_dict(), turn.to_dict()], default=str)
        for canary in ("CANARYPROMPT", "word0", audio, "sk-"):
            self.assertNotIn(canary, blob)


class LimitTests(RealtimeTranscriptionCase):
    def limited(self, **limits):
        real = proxy.realtime_transcription.SessionDeps
        return patch.object(proxy.realtime_transcription, "SessionDeps", lambda **fields: real(**{**fields, **limits}))

    def ends(self, sock: Socket) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (sock.closed and self.receipts("realtime.session")):
            time.sleep(0.01)
        self.assertTrue(sock.closed, "the gateway left the socket open")

    def test_a_forgotten_dictation_ends_by_itself_with_its_text_and_the_next_one_works(self) -> None:
        with self.limited(session_seconds=1.5):
            sock = self.connect()
            sock.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
                "transcription": {"model": "gpt-live-transcribe"}, "turn_detection": None}}}})
            for _ in range(3):
                sock.send({"type": "input_audio_buffer.append", "audio": b64(200, speech=True)})
            self.ends(sock)
        self.assertEqual(sock.types()[-2:], [COMPLETED, "error"])
        self.assertEqual(sock.events[-1]["error"]["code"], "session_expired")
        (receipt,) = self.receipts("realtime.session")
        self.assertEqual((receipt.status, receipt.metadata["realtime"]["close_reason"]), ("succeeded", "session_expired"))
        self.assertTrue(all(request.terminated for request in self.engine.requests))
        again = self.connect()
        self.replay("A", again)
        self.assertTrue(again.of(COMPLETED))

    def test_a_silent_socket_is_closed(self) -> None:
        with self.limited(idle_close_s=0.2):
            sock = self.connect()
            self.ends(sock)
        self.assertEqual(sock.types(), ["session.created"])
        self.assertEqual(self.receipts("realtime.session")[0].metadata["realtime"]["close_reason"], "idle")
