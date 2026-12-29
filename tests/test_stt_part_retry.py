"""A long transcription sends the one part that failed again, when that is safe, and never twice on a priced engine."""

from __future__ import annotations

import asyncio
import contextlib
import io
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from gateway import stt_chunking, stt_failure
from gateway.engine_protocol.chunked_stt import _RunWire
from tests.support.stt_pcm import planning_pcm
from tests.test_stt_chunking import _config

NO_WAIT = (0, 0)


def _record(root: Path, **extra):
    base = _config(root, spool_dir=str(root.parent))
    return stt_chunking.SttExecutionConfig.from_service(
        service_id="stt-test", config_directory=root, service_config={**base.backend_config, **extra})


def _reply(text: str):
    return stt_chunking.UpstreamResponse(200, ('{"text":"%s"}' % text).encode(), {})


async def _drive(root: Path, post, *, config=None, site=None, deadline_s=30.0, waiters=(), on_cancel=None):
    """Run the piece loop over a 75 s recording cut into four parts. Returns (outcome, site, extractions)."""
    source = root / "source.wav"
    source.write_bytes(b"source")
    site = site if site is not None else stt_failure.RunSite()
    extractions: list[str] = []

    async def extract(_source, destination, **_kwargs):
        extractions.append(Path(destination).name)
        Path(destination).write_bytes(b"RIFF-part-" + Path(destination).stem.encode())

    with (
        patch.object(stt_chunking, "probe_audio", new=AsyncMock(return_value=stt_chunking.ProbedAudio(75, 8000, 1))),
        planning_pcm(75, [20.0, 40.0, 60.0]),
        patch.object(stt_chunking, "extract_segment", new=AsyncMock(side_effect=extract)),
    ):
        try:
            outcome = await stt_chunking.execute_chunking(
                source_path=source, source_stem="source", fields=[("response_format", "json")],
                config=config or _record(root), post_file=post, cancellation_waiters=waiters,
                deadline_at=asyncio.get_running_loop().time() + deadline_s, on_cancel=on_cancel, site=site)
        except Exception as error:  # noqa: BLE001 - the tests read what was raised
            return error, site, extractions
    return outcome, site, extractions


def _scripted(plan: dict[int, list[Exception | None]]):
    """A post that follows ``plan``: for a part number, one entry per try (an error to raise, or None to succeed)."""
    calls: list[tuple[int, bytes]] = []
    tries: dict[int, int] = {}

    async def post(path: Path, filename: str):
        part = int(filename.split("chunk")[1][:3]) + 1
        calls.append((part, path.read_bytes()))
        step = tries.get(part, 0)
        tries[part] = step + 1
        script = plan.get(part, [])
        if step < len(script) and script[step] is not None:
            raise script[step]
        return _reply(f"p{part}")

    post.calls = calls  # type: ignore[attr-defined]
    return post


def _lost():
    return stt_chunking.SttBackendConnectionLost("dropped")


class PartRetryTests(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        patcher = patch.object(stt_failure, "RETRY_DELAYS_S", NO_WAIT)
        patcher.start()
        self.addCleanup(patcher.stop)
    async def test_a_part_that_failed_once_on_a_local_engine_is_sent_again_and_the_text_matches_a_clean_run(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            clean, _, clean_extractions = await _drive(root, _scripted({}))
            post = _scripted({3: [_lost()]})
            with contextlib.redirect_stdout(io.StringIO()) as journal:
                outcome, site, extractions = await _drive(root, post)
            self.assertEqual(outcome.mode, "chunked")
            self.assertEqual(outcome.merged_payload, clean.merged_payload)
            self.assertEqual(outcome.merged_payload["text"], "p1 p2 p3 p4")  # each part's text once, in order
            self.assertEqual([part for part, _ in post.calls], [1, 2, 3, 3, 4])
            self.assertEqual(post.calls[2][1], post.calls[3][1])  # the same extracted file was sent again
            self.assertEqual(extractions, clean_extractions)  # and nothing was cut a second time
            self.assertEqual(site.receipt_facts()["progress"]["retries"], 1)
            self.assertEqual(site.pieces_done, 4)
            line = [row for row in journal.getvalue().splitlines() if "retrying" in row]
            self.assertEqual(len(line), 1)
            for word in ("cause=engine_connection_lost", "stage=send", "piece=3/4", "try=2/3"):
                self.assertIn(word, line[0])

    async def test_busy_local_service_gets_only_the_refused_piece_again_after_its_wait(self):
        for status in (429, 503):
            for priced in (False, True):
                with self.subTest(status=status, priced=priced), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    calls = []

                    async def post(path, filename):
                        calls.append(filename)
                        if len(calls) == 2:
                            return stt_chunking.UpstreamResponse(status, b"busy", {"Retry-After": "7"})
                        return _reply("ok")

                    waits = []
                    original_sleep = asyncio.sleep
                    async def sleep(seconds):
                        waits.append(seconds)
                        if seconds != 7:
                            await original_sleep(seconds)

                    with patch.object(asyncio, "sleep", side_effect=sleep):
                        outcome, site, _ = await _drive(root, post, config=_record(root, remote_provider=priced))
                    if priced:
                        self.assertEqual(outcome.upstream_response.status_code, status)
                        self.assertEqual(len(calls), 2)
                        self.assertEqual(site.retries, 0)
                    else:
                        self.assertEqual(outcome.merged_payload, {"text": "ok ok ok ok"})
                        self.assertEqual(len(calls), 5)
                        self.assertEqual(calls[1], calls[2])
                        self.assertIn(7, waits)
                        self.assertEqual(site.retries, 1)

    async def test_a_clean_run_records_no_retries(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            _, site, _ = await _drive(Path(temp_dir), _scripted({}))
            self.assertNotIn("retries", site.receipt_facts()["progress"])

    async def test_three_failures_on_one_part_fail_the_request_with_the_last_cause(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            post = _scripted({3: [_lost(), stt_chunking.SttBackendTimeout("slow"), stt_chunking.SttBackendUnavailable("down")]})
            with contextlib.redirect_stdout(io.StringIO()):
                error, site, _ = await _drive(Path(temp_dir), post)
            self.assertIsInstance(error, stt_chunking.SttBackendUnavailable)
            self.assertEqual(stt_failure.classify(error, site).cause, "engine_unavailable")
            self.assertEqual([part for part, _ in post.calls], [1, 2, 3, 3, 3])  # three tries, then it fails as before
            self.assertEqual(site.retries, 2)

    async def test_retries_across_parts_stop_at_six(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            plan = {1: [_lost(), _lost()], 2: [_lost(), _lost()], 3: [_lost(), _lost()], 4: [_lost()]}
            post = _scripted(plan)
            with contextlib.redirect_stdout(io.StringIO()):
                error, site, _ = await _drive(Path(temp_dir), post)
            self.assertIsInstance(error, stt_chunking.SttBackendConnectionLost)
            self.assertEqual(site.retries, stt_failure.MAX_RETRIES_PER_REQUEST)
            self.assertEqual([part for part, _ in post.calls].count(4), 1)  # the seventh was not sent

    async def test_a_priced_engine_is_not_sent_a_part_again_after_the_audio_went_out(self):
        for record in ({"cost_class": "paid-remote"}, {"remote_provider": True}, {"host": "198.51.100.50"}):
            with self.subTest(record=record), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                post = _scripted({3: [_lost()]})
                site = stt_failure.RunSite()

                async def dropped(path, filename, inner=post):
                    try:
                        return await inner(path, filename)
                    finally:
                        site.at("read")

                error, site, _ = await _drive(root, dropped, config=_record(root, **record), site=site)
                self.assertIsInstance(error, stt_chunking.SttBackendConnectionLost)
                self.assertEqual([part for part, _ in post.calls], [1, 2, 3])
                self.assertEqual(site.retries, 0)

    async def test_a_priced_engine_is_sent_a_part_again_when_the_connection_was_refused_before_any_audio(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            post = _scripted({3: [stt_chunking.SttBackendUnavailable("refused")]})
            with contextlib.redirect_stdout(io.StringIO()):
                outcome, site, _ = await _drive(root, post, config=_record(root, cost_class="paid-remote"))
            self.assertEqual(outcome.mode, "chunked")
            self.assertEqual(site.retries, 1)

    async def test_memory_is_never_a_reason_to_send_a_part_again(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            post = _scripted({2: [stt_chunking.SttChunkAttemptError("memory", cause="low_memory", retryable=True)]})
            error, site, _ = await _drive(Path(temp_dir), post)
            self.assertIsInstance(error, stt_chunking.SttChunkAttemptError)
            self.assertEqual([part for part, _ in post.calls], [1, 2])
            self.assertEqual(site.retries, 0)

    async def test_the_deadline_during_a_retry_wait_fails_with_deadline(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(stt_failure, "RETRY_DELAYS_S", (30.0, 30.0)):
            post = _scripted({3: [_lost()]})
            started = time.monotonic()
            with contextlib.redirect_stdout(io.StringIO()) as journal:
                error, site, _ = await _drive(Path(temp_dir), post, deadline_s=0.3)
            self.assertLess(time.monotonic() - started, 5)
            self.assertIsInstance(error, stt_chunking.SttDeadlineExceeded)
            self.assertEqual(stt_failure.classify(error, site).cause, "deadline")
            self.assertEqual(site.retries, 0)
            self.assertNotIn("retrying", journal.getvalue())
            self.assertEqual([part for part, _ in post.calls], [1, 2, 3])  # the retry was never started

    async def test_cancellation_during_a_retry_wait_cancels_the_request(self):
        async def disconnect():
            await asyncio.sleep(0.1)

        cancelled: list[bool] = []
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(stt_failure, "RETRY_DELAYS_S", (30.0, 30.0)):
            post = _scripted({3: [_lost()]})
            with contextlib.redirect_stdout(io.StringIO()) as journal:
                error, site, _ = await _drive(Path(temp_dir), post, deadline_s=20, waiters=(disconnect,),
                                           on_cancel=lambda: cancelled.append(True))
            self.assertIsInstance(error, stt_chunking.SttCancelled)
            self.assertEqual(cancelled, [True])
            self.assertEqual(site.retries, 0)
            self.assertNotIn("retrying", journal.getvalue())
            self.assertEqual([part for part, _ in post.calls], [1, 2, 3])


class StageOfARealWireFailureTests(unittest.IsolatedAsyncioTestCase):
    """The likeliest-wrong assumption: the errors the loop sees name whether the audio had gone out."""

    def setUp(self):
        patcher = patch.object(stt_failure, "RETRY_DELAYS_S", NO_WAIT)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _run(self, failure, *, record=None):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = _record(root, **(record or {}))
            site = stt_failure.RunSite()
            cleanup = stt_chunking.SttCleanupOwner()
            requests: list[int] = []

            class Wire(httpx.AsyncBaseTransport):
                """Hands the failure the request before its body is read, as a real connection does."""

                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    number = len(requests) + 1
                    requests.append(number)
                    if number == 3:  # the third request of the run is part 3 of 4 (every earlier part answered at once)
                        await failure(request)
                    await request.aread()
                    return httpx.Response(200, json={"text": f"r{number}"})

            run = SimpleNamespace(
                cleanup=cleanup, execution=config, cancellation_waiters=(), deadline_at=asyncio.get_running_loop().time() + 30,
                on_cancel=None, site=site, headers={}, multipart_fields={})
            async with httpx.AsyncClient(transport=Wire()) as client:
                wire = _RunWire("test", client, "http://engine.test/v1/audio/transcriptions", run)

                async def post(path, filename):
                    return await wire.post_file(path, filename, "audio/wav")

                with contextlib.redirect_stdout(io.StringIO()):
                    result, site, _ = await _drive(root, post, config=config, site=site)
            await cleanup.aclose()
            return result, site, len(requests)

    async def test_the_stage_a_failure_records_says_whether_the_audio_had_gone_out(self):
        async def refused(request):
            raise httpx.ConnectError("refused", request=request)

        async def dropped_after_send(request):
            await request.aread()  # the whole body was written
            raise httpx.ReadError("reset", request=request)

        async def timed_out_after_send(request):
            await request.aread()
            raise httpx.ReadTimeout("slow", request=request)

        cases = (
            (refused, "send", "engine_unavailable", stt_chunking.SttBackendUnavailable),
            (dropped_after_send, "read", "engine_connection_lost", stt_chunking.SttBackendConnectionLost),
            (timed_out_after_send, "read", "engine_timeout", stt_chunking.SttBackendTimeout),
        )
        for failure, stage, cause, kind in cases:
            with self.subTest(cause=cause):
                # The first three requests all fail on this scripted wire for part 3 only: it raises on request 3 and
                # every later try is request 4, 5, which answer. So read the first failure through a one-try run.
                with patch.object(stt_failure, "MAX_TRIES_PER_PART", 1):
                    error, site, _ = await self._run(failure, record={"cost_class": "paid-remote"})
                self.assertIsInstance(error, kind)
                recorded = stt_failure.classify(error, site)
                self.assertEqual((recorded.stage, recorded.cause, recorded.piece, recorded.pieces), (stage, cause, 3, 4))
                self.assertEqual(recorded.retryable, stage == "send")

    async def test_through_the_real_wire_a_drop_after_send_is_sent_again_on_a_local_engine_only(self):
        async def dropped_after_send(request):
            await request.aread()
            raise httpx.ReadError("reset", request=request)

        local, site, sent = await self._run(dropped_after_send)
        self.assertEqual(local.mode, "chunked")
        self.assertEqual((site.retries, sent), (1, 5))
        priced, site, sent = await self._run(dropped_after_send, record={"cost_class": "paid-remote"})
        self.assertIsInstance(priced, stt_chunking.SttBackendConnectionLost)
        self.assertEqual((site.retries, sent), (0, 3))


class WhoMayRetryTests(unittest.TestCase):
    def test_the_rule_for_each_stage_and_cause(self):
        site = stt_failure.RunSite()
        site.planned(4, 20.0)
        site.at("send", 3)

        def failure(cause, stage, **kwargs):
            return stt_failure.make(cause, site, stage=stage, **kwargs)

        expected = {
            # (cause, stage, priced) -> retried
            ("engine_unavailable", "send", True): True,
            ("engine_connection_lost", "send", True): True,
            ("engine_timeout", "send", False): True,
            ("engine_connection_lost", "read", False): True,
            ("engine_timeout", "read", False): True,
            ("engine_unavailable", "read", False): True,
            ("engine_connection_lost", "read", True): False,
            ("engine_timeout", "read", True): False,
            ("engine_unavailable", "read", True): False,
            ("engine_refused", "send", False): False,
            ("engine_refused", "read", False): False,
            ("low_memory", "send", False): False,
            ("low_memory", "read", False): False,
            ("disk_full", "send", False): False,
            ("invalid_backend_payload", "read", False): False,
            ("deadline", "send", False): False,
            ("cancelled", "send", False): False,
            ("internal_error", "read", False): False,
        }
        for (cause, stage, priced), want in expected.items():
            with self.subTest(cause=cause, stage=stage, priced=priced):
                self.assertEqual(stt_failure.may_retry(failure(cause, stage), engine_is_priced=priced), want)
        # a cause a record marks retryable is still held back by memory
        self.assertFalse(stt_failure.may_retry(failure("low_memory", "send", retryable=True), engine_is_priced=False))


class PricedSignalTests(unittest.TestCase):
    def test_only_a_record_that_says_it_costs_nothing_or_sits_on_this_machine_is_free(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            expected = (
                ({}, False),  # an address on this machine
                ({"cost_class": "free-local"}, False),
                ({"host": "198.51.100.50"}, True),  # a LAN host proves nothing about cost
                ({"host": "198.51.100.50", "cost_class": "free-local"}, False),
                ({"host": "api.example.test"}, True),
                ({"cost_class": "paid-remote"}, True),
                ({"provider_type": "cloud"}, True),
                ({"remote_provider": True}, True),
                ({"paid_remote": True, "cost_class": "free-local"}, True),
                # The shape the live speech engines use: a connection address on this machine, no cost class.
                ({"connection": {"address": "http://127.0.0.1:8012", "control_address": "http://127.0.0.1:8012"}}, False),
            )
            for extra, priced in expected:
                with self.subTest(extra=extra):
                    self.assertEqual(stt_chunking.engine_is_priced(_record(root, **extra)), priced)


class ReceiptWordsTests(unittest.TestCase):
    def _stt(self, retries):
        return {
            "plan": {"pieces": 4, "target_s": 20.0, "total_s": 75.0},
            "progress": {"pieces_done": 2, "seconds_done": 40.0, "retries": retries},
            "failure": {"cause": "engine_connection_lost", "stage": "read", "piece": 3, "pieces": 4, "retryable": False, "detail": {}},
        }

    def test_the_count_is_an_integer_from_one_to_six(self):
        for retries, kept in ((1, 1), (6, 6), (0, None), (7, None), (-1, None), (True, None), ("3", None), (2.0, None)):
            with self.subTest(retries=retries):
                progress = stt_failure.sanitize_receipt_facts(self._stt(retries))["progress"]
                self.assertEqual(progress.get("retries"), kept)

    def test_only_the_owner_is_told_and_only_when_a_part_was_sent_again(self):
        owner = stt_failure.reader_facts(self._stt(3), owner=True)
        self.assertEqual(owner["failure"]["retried"], "It sent a part again 3 times.")
        self.assertEqual(stt_failure.reader_facts(self._stt(1), owner=True)["failure"]["retried"], "It sent a part again 1 time.")
        self.assertNotIn("retried", stt_failure.reader_facts(self._stt(0), owner=True)["failure"])
        member = stt_failure.reader_facts(self._stt(3), owner=False)
        self.assertEqual(set(member), {"failure", "position"})
        self.assertNotIn("retried", member["failure"])
        self.assertNotIn("retries", str(member))

    def test_the_failure_keeps_the_last_cause_and_a_run_reports_the_count(self):
        site = stt_failure.RunSite()
        site.planned(4, 20.0, total_s=75.0)
        site.at("send", 3)
        with contextlib.redirect_stdout(io.StringIO()):
            site.retried(stt_failure.make("engine_timeout", site, stage="read"), 2)
        self.assertEqual(site.receipt_facts()["progress"]["retries"], 1)
        site.unplanned()
        self.assertEqual(site.retries, 0)
