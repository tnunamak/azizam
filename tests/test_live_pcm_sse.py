"""The ``live-pcm-sse`` adapter against a real local HTTP/1.1 engine (tests/support/fake_upstream/live_engine.py).

The first test is the one the whole shape rests on: a delta must reach the caller while the request body is still
being sent. httpx cannot do that (it writes the whole body before it reads), so the adapter speaks HTTP/1.1 itself.
"""
from __future__ import annotations

import asyncio
import time
import unittest
from unittest import mock

from gateway import engine_egress, stt_chunking
from gateway.engine_protocol import reviewed
from gateway.engine_protocol.errors import ProtocolError, UnknownOperation
from gateway.engine_protocol.live_stt import (
    Delta, Failure, Final, LivePcmSseAdapter, LiveTurnRequest, Partial,
)
from gateway.engine_protocol.types import Connection, Timeouts
from tests.support.fake_upstream.live_engine import FakeLiveEngine

CHUNK = b"\x01\x02" * 3200  # 200 ms of mono s16le at 16 kHz


def connection(engine: FakeLiveEngine, **timeouts) -> Connection:
    return Connection(address=engine.base_url, timeouts=Timeouts(**timeouts) if timeouts else Timeouts())


def request(**fields) -> LiveTurnRequest:
    return LiveTurnRequest(op="stt.live", model="stream-model", **fields)


async def collect(turn) -> list:
    return [event async for event in turn.events()]


async def until(condition, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not become true")
        await asyncio.sleep(0.005)


class FullDuplexTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_slow_reader_gets_bounded_revisions_and_the_complete_final(self) -> None:
        async with FakeLiveEngine(mode="partials", bytes_per_word=64) as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            await turn.send(CHUNK * 2)
            await turn.finish()
            await until(lambda: turn._closed)
            events = await collect(turn)
            self.assertLess(len(events), 100)
            self.assertEqual(events[-1], Final(" ".join(f"word{i}" for i in range(200))))

    async def test_a_burst_of_settled_words_waits_for_the_reader(self) -> None:
        async with FakeLiveEngine(bytes_per_word=64) as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            await turn.send(CHUNK * 2)
            await turn.finish()
            await until(lambda: turn._queue.qsize() >= 64)
            events = await asyncio.wait_for(collect(turn), 3)
            words = " ".join(f"word{i}" for i in range(200))
            self.assertEqual("".join(event.text for event in events if isinstance(event, Delta)), words)
            self.assertEqual(events[-1], Final(words))

    async def test_a_slow_reader_who_misses_settled_text_gets_a_failure(self) -> None:
        async with FakeLiveEngine(bytes_per_word=64) as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live",
                                                     request(deadline_at=time.monotonic() + 0.5))
            await turn.send(CHUNK * 2)
            await turn.finish()
            await until(lambda: turn._closed)
            events = await collect(turn)
            self.assertLess(len(events), 100)
            self.assertIsInstance(events[-1], Failure)

    async def test_a_delta_arrives_while_the_request_body_is_still_open(self) -> None:
        async with FakeLiveEngine(bytes_per_word=2 * len(CHUNK)) as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            events = turn.events()
            first = asyncio.ensure_future(events.__anext__())
            sent = 0
            for _ in range(10):
                await turn.send(CHUNK)
                sent += 1
                await asyncio.sleep(0.02)
                if first.done():
                    break
            self.assertTrue(first.done(), "no delta arrived although the engine had seen two chunks")
            self.assertEqual(first.result(), Delta("word0"))
            self.assertLess(sent, 10, "the delta arrived only after the body was sent")
            self.assertFalse(engine.requests[0].terminated, "the body was still open when the delta arrived")
            await turn.abort()

    async def test_finish_ends_the_body_with_the_terminating_chunk_and_the_final_follows(self) -> None:
        async with FakeLiveEngine(bytes_per_word=2 * len(CHUNK)) as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            for _ in range(5):
                await turn.send(CHUNK)
            await turn.finish()
            events = await asyncio.wait_for(collect(turn), 3)
            seen = engine.requests[0]
            self.assertEqual(events, [Delta("word0"), Delta(" word1"), Final("word0 word1")])
            self.assertEqual(bytes(seen.body), CHUNK * 5)
            self.assertTrue(seen.terminated)
            self.assertFalse(seen.cut)

    async def test_the_request_names_the_model_rate_and_format(self) -> None:
        async with FakeLiveEngine() as engine:
            turn = await LivePcmSseAdapter().invoke(
                connection(engine), "stt.live",
                request(input_rate=16000, language="en", prompt="Dictation.", query={"extra": "1", "model": "ignored"}))
            await turn.finish()
            await asyncio.wait_for(collect(turn), 3)
            seen = engine.requests[0]
            self.assertEqual(seen.path, "/v1/audio/transcriptions/live")
            self.assertEqual(seen.query, {
                "model": "stream-model", "sample_rate": "16000", "channels": "1", "sample_format": "s16le",
                "language": "en", "prompt": "Dictation.", "extra": "1"})
            self.assertEqual(seen.headers["transfer-encoding"], "chunked")
            self.assertNotIn("authorization", seen.headers)


class EndingTests(unittest.IsolatedAsyncioTestCase):
    async def test_abort_cuts_the_connection_without_the_terminating_chunk(self) -> None:
        async with FakeLiveEngine() as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            await turn.send(CHUNK)
            await turn.abort()
            self.assertEqual(await asyncio.wait_for(collect(turn), 3), [])
            await until(lambda: engine.requests and engine.requests[0].finished)
            self.assertTrue(engine.requests[0].cut)
            self.assertFalse(engine.requests[0].terminated)

    async def test_abort_is_safe_to_repeat_and_send_after_it_is_dropped(self) -> None:
        async with FakeLiveEngine() as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            await turn.abort()
            await turn.abort()
            await turn.send(CHUNK)
            await turn.finish()
            self.assertEqual(await asyncio.wait_for(collect(turn), 3), [])

    async def test_partials_come_back_as_partials(self) -> None:
        async with FakeLiveEngine(mode="partials", bytes_per_word=len(CHUNK)) as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            await turn.send(CHUNK * 2)
            await turn.finish()
            events = await asyncio.wait_for(collect(turn), 3)
            self.assertEqual(events[:2], [Partial("word0"), Partial("word0 word1")])
            self.assertEqual(events[-1], Final("word0 word1"))

    async def test_an_engine_error_after_a_delta_is_a_failure_that_names_nothing(self) -> None:
        async with FakeLiveEngine(mode="fail_after_first_delta", bytes_per_word=len(CHUNK),
                                  fail_text="CUDA out of memory in /srv/engine/model.gguf") as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            await turn.send(CHUNK)
            await turn.send(CHUNK)
            await turn.finish()
            events = await asyncio.wait_for(collect(turn), 3)
            self.assertEqual(events[0], Delta("word0"))
            self.assertIsInstance(events[-1], Failure)
            self.assertEqual(len([e for e in events if isinstance(e, Failure)]), 1)
            text = f"{events[-1].code} {events[-1].message}"
            for leaked in ("CUDA", "/srv", "127.0.0.1", str(engine.port)):
                self.assertNotIn(leaked, text)

    async def test_an_http_error_before_the_stream_is_a_failure_by_status(self) -> None:
        for status, code in ((503, "engine_unavailable"), (504, "engine_timeout"), (422, "engine_rejected"), (500, "engine_error")):
            with self.subTest(status=status):
                async with FakeLiveEngine(mode="status", status_code=status, fail_text="secret engine text") as engine:
                    turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
                    await turn.send(CHUNK)
                    events = await asyncio.wait_for(collect(turn), 3)
                    self.assertEqual([type(e) for e in events], [Failure])
                    self.assertEqual(events[0].code, code)
                    self.assertNotIn("secret", events[0].message)

    async def test_an_engine_that_ends_without_a_final_is_a_failure(self) -> None:
        async with FakeLiveEngine(mode="truncated") as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            await turn.finish()
            events = await asyncio.wait_for(collect(turn), 3)
            self.assertEqual([e.code for e in events], ["engine_ended_early"])

    async def test_the_deadline_ends_a_silent_engine_with_a_timeout_failure(self) -> None:
        async with FakeLiveEngine() as engine:  # it answers only once audio arrives, and none is sent
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request(deadline_at=time.monotonic() + 0.2))
            events = await asyncio.wait_for(collect(turn), 3)
            self.assertEqual([e.code for e in events], ["engine_timeout"])

    async def test_the_deadline_ends_an_engine_that_only_sends_keepalives(self) -> None:
        async def serve(reader, writer) -> None:
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n")
            try:
                while True:
                    writer.write(b": keepalive\n\n" * 64)
                    await writer.drain()
                    await asyncio.sleep(0)
            except ConnectionError:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        async with server:
            target = Connection(address=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", timeouts=Timeouts())
            turn = await LivePcmSseAdapter().invoke(target, "stt.live", request(deadline_at=time.monotonic() + 0.2))
            try:
                events = await asyncio.wait_for(collect(turn), 3)
            finally:
                await turn.abort()  # an open turn would keep the server from closing
            self.assertEqual([e.code for e in events], ["engine_timeout"])


class OpeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_refused_connection_is_the_gateways_backend_unavailable_error(self) -> None:
        async with FakeLiveEngine() as engine:
            port = engine.port
        with self.assertRaises(stt_chunking.SttBackendUnavailable):
            await LivePcmSseAdapter().invoke(Connection(address=f"http://127.0.0.1:{port}"), "stt.live", request())

    async def test_an_unknown_operation_is_refused(self) -> None:
        async with FakeLiveEngine() as engine:
            with self.assertRaises(UnknownOperation):
                await LivePcmSseAdapter().invoke(connection(engine), "stt.transcribe", request())

    async def test_a_connection_marked_remote_opens_no_socket(self) -> None:
        async with FakeLiveEngine() as engine:
            conn = connection(engine)
            with mock.patch.object(engine_egress, "is_remote_destination", return_value=True):
                with self.assertRaises(ProtocolError):
                    await LivePcmSseAdapter().invoke(conn, "stt.live", request())
            self.assertEqual(engine.requests, [])

    async def test_an_open_request_is_counted_in_flight_until_it_ends(self) -> None:
        async with FakeLiveEngine() as engine:
            key = engine_egress.destination_key("127.0.0.1", engine.port, "http")
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            self.assertEqual(engine_egress._IN_FLIGHT.get(key), 1)
            await turn.abort()
            self.assertIsNone(engine_egress._IN_FLIGHT.get(key))


    async def test_an_invoke_cancelled_while_the_request_head_is_sent_closes_its_socket_and_its_count(self) -> None:
        async with FakeLiveEngine() as engine:
            key = engine_egress.destination_key("127.0.0.1", engine.port, "http")
            stuck, writers = asyncio.Event(), []

            async def drain(self_writer) -> None:
                writers.append(self_writer)
                stuck.set()
                await asyncio.sleep(60)
            with mock.patch.object(asyncio.StreamWriter, "drain", drain):
                task = asyncio.ensure_future(LivePcmSseAdapter().invoke(connection(engine), "stt.live", request()))
                await asyncio.wait_for(stuck.wait(), 3)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(writers[0].is_closing())              # closed at once, not left to the garbage collector
            await until(lambda: engine.requests and engine.requests[0].finished)
            self.assertTrue(engine.requests[0].cut)               # the engine saw the socket close
            self.assertIsNone(engine_egress._IN_FLIGHT.get(key))  # and the in-flight count was released

    async def test_cancelling_the_task_that_closes_a_turn_is_not_swallowed(self) -> None:
        async with FakeLiveEngine() as engine:
            turn = await LivePcmSseAdapter().invoke(connection(engine), "stt.live", request())
            real = turn._writer.wait_closed

            async def slow() -> None:
                await asyncio.sleep(60)
            turn._writer.wait_closed = slow
            task = asyncio.ensure_future(turn.abort())
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            turn._writer.wait_closed = real


class SelectionTests(unittest.TestCase):
    def test_a_record_selects_the_adapter_by_its_protocol_name(self) -> None:
        adapter = reviewed.adapter_for_backend({"protocol": "live-pcm-sse"}, "transcriptions.live")
        self.assertIsInstance(adapter, LivePcmSseAdapter)
        self.assertEqual(getattr(adapter, "adapter_id"), "live-pcm-sse")


if __name__ == "__main__":
    unittest.main()
