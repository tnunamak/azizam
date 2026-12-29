"""Silent-part handling with invented responses and a deterministic piece plan."""
import asyncio
from array import array
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from gateway import stt_chunking as stt
from gateway.stt_failure import RunSite


def refused(code="no_speech", status=400):
    return stt.UpstreamResponse(status, json.dumps({"error": {"code": code}}).encode(), {})


def spoken(text, verbose, usage=False):
    payload = {"text": text}
    if verbose:
        payload.update(segments=[{"start": 0.1, "end": 0.5, "text": text}],
                       words=[{"start": 0.1, "end": 0.5, "word": text}])
    if usage:
        payload["usage"] = {"type": "duration", "seconds": 1.0}
    return stt.UpstreamResponse(200, json.dumps(payload).encode(), {})


class SilentPieceTests(unittest.IsolatedAsyncioTestCase):
    async def run_parts(self, parts, verbose=False, priced=False):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.wav"
            source.write_bytes(b"fixture")
            n = len(parts)
            config = SimpleNamespace(chunking_enabled=True, chunk_above_seconds=0,
                target_seconds=1, search_seconds=0.1, max_segment_seconds=100,
                max_segment_declared=True, max_segments=20, max_decoded_bytes=0,
                native_long_audio_offline=False, backend_config={})
            site = RunSite()
            cleanup = SimpleNamespace(add=lambda *args: None, release=AsyncMock())
            async def decode(src, dest, **kwargs):
                dest.write_bytes(bytes(n * 32000))  # fixture byte length, no real recording
            post = AsyncMock(side_effect=parts)
            with patch.multiple(stt, _validate_media_paths=lambda *a, **kw: None,
                    request_supports_chunking=lambda *a, **kw: True,
                    probe_audio=AsyncMock(return_value=stt.ProbedAudio(n, 16000, 1)),
                    decode_planning_pcm=decode, quietest_frame_reader=lambda *a: None,
                    plan_quietest_frame_segments=lambda **kw: [(i, i + 1) for i in range(n)],
                    extract_segment=AsyncMock(), wait_for_memory=AsyncMock(),
                    engine_is_priced=lambda *a: priced, service_response_transforms=lambda *a: []):
                outcome = await stt._execute_chunking(source_path=source, source_stem="source",
                    fields=[("response_format", "verbose_json" if verbose else "json")],
                    config=config, post_file=post, cancellation_waiters=(),
                    deadline_at=asyncio.get_running_loop().time() + 10, on_cancel=None,
                    cleanup=cleanup, site=site, piece_format=(16000, 1))
            return outcome, post.await_count

    async def test_silent_first_middle_last_and_two_consecutive(self):
        for verbose in (False, True):
            for silence in ((0,), (1,), (3,), (1, 2)):
                with self.subTest(verbose=verbose, silence=silence):
                    parts = [refused() if i in silence else spoken(str(i), verbose) for i in range(4)]
                    outcome, attempts = await self.run_parts(parts, verbose)
                    self.assertEqual((outcome.mode, attempts), ("chunked", 4))
                    indexes = [i for i in range(4) if i not in silence]
                    self.assertEqual(outcome.merged_payload["text"], " ".join(map(str, indexes)))
                    if verbose:
                        self.assertEqual(outcome.merged_payload["duration"], 4)
                        for key in ("segments", "words"):
                            self.assertEqual([item["start"] for item in outcome.merged_payload[key]],
                                             [i + 0.1 for i in indexes])

    async def test_all_silent_returns_original_refusal(self):
        first = refused()
        outcome, attempts = await self.run_parts([first, refused()])
        self.assertEqual((outcome.mode, attempts), ("upstream_error", 2))
        self.assertIs(outcome.upstream_response, first)

    async def test_other_refusal_still_ends_request(self):
        other = refused("other_error")
        outcome, attempts = await self.run_parts([refused(), other, spoken("later", False)])
        self.assertEqual((outcome.mode, attempts), ("upstream_error", 2))
        self.assertIs(outcome.upstream_response, other)

    async def test_priced_and_incomplete_usage_retain_refusal(self):
        first = refused()
        outcome, attempts = await self.run_parts([first, spoken("later", False)], priced=True)
        self.assertEqual((outcome.mode, attempts), ("upstream_error", 1))
        self.assertIs(outcome.upstream_response, first)
        outcome, attempts = await self.run_parts([first, spoken("later", False, usage=True)])
        self.assertEqual((outcome.mode, attempts), ("upstream_error", 2))
        self.assertIs(outcome.upstream_response, first)


SPEECH, ROOM = 8000, 100  # sample levels: a voice, and the noise of a quiet room 38 dB below it


def recording(*parts):
    return b"".join(array("h", [level, -level] * round(seconds * 8000)).tobytes() for level, seconds in parts)


class LongSilenceTests(unittest.IsolatedAsyncioTestCase):
    """An engine can lose a sentence that is a small part of a piece, so a long silence is a piece of its own."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.usual = dict(target_seconds=30, search_seconds=10, max_segment_seconds=50, max_segments=99)

    def test_speech_and_long_silence_never_share_a_piece_and_nothing_is_left_out(self):
        pcm = self.folder / "planning.pcm"
        for parts, spoken_at in (
            (((SPEECH, 5), (ROOM, 26)), [(0, 5)]),
            (((ROOM, 26), (SPEECH, 5)), [(26, 31)]),
            (((SPEECH, 5), (0, 20), (SPEECH, 5)), [(0, 5), (25, 30)]),
            (((SPEECH, 70), (ROOM, 200), (SPEECH, 0.5), (ROOM, 9)), [(270, 270.5)]),
            (((ROOM, 20), (SPEECH, 0.4), (ROOM, 20)), [(20, 20.4)]),
        ):
            with self.subTest(parts=parts):
                pcm.write_bytes(recording(*parts))
                total = sum(seconds for _, seconds in parts)
                options = dict(self.usual, quietest_frame=stt.quietest_frame_reader(pcm), duration_seconds=total)
                pieces = stt.plan_around_silences(silences=stt.long_silences(pcm, duration_seconds=total, target_seconds=30), **options)
                self.assertEqual((pieces[0][0], pieces[-1][1]), (0, total))
                self.assertEqual([end for _, end in pieces[:-1]], [start for start, _ in pieces[1:]])
                for low, high in spoken_at:
                    [piece] = [piece for piece in pieces if piece[0] <= low and high <= piece[1]]
                    self.assertLessEqual(piece[1] - piece[0], high - low + 3.1)
                # Too many pieces for the engine's limit: the usual plan, not a refusal.
                options["max_segments"] = len(stt.plan_quietest_frame_segments(**options))
                if options["max_segments"] < len(pieces):
                    self.assertEqual(stt.plan_around_silences(silences=stt.long_silences(pcm, duration_seconds=total, target_seconds=30), **options),
                                     stt.plan_quietest_frame_segments(**options))
        # Settings at their edge: every piece keeps a length and the hard maximum, else the usual plan is taken.
        pcm.write_bytes(recording((SPEECH, 9.3), (ROOM, 3.1), (SPEECH, 31.7), (ROOM, 7), (SPEECH, 12.4)))
        for target, search, rate in ((8, 2, 16000), (8, 0, 11025), (30, 0, 11025), (5, 2.5, 44100)):
            pieces = stt.plan_around_silences(
                duration_seconds=63.5, silences=stt.long_silences(pcm, duration_seconds=63.5, target_seconds=target),
                quietest_frame=stt.quietest_frame_reader(pcm), target_seconds=target, search_seconds=search,
                max_segment_seconds=target, max_segments=99, sample_rate=rate)
            counts = [round(high * rate) - round(low * rate) for low, high in pieces]
            self.assertTrue(0 < min(counts) and max(counts) <= target * rate, (target, search, rate, pieces))
        for parts in (((SPEECH, 40), (ROOM, 5), (SPEECH, 40)), ((0, 90),), ((ROOM, 90),)):
            pcm.write_bytes(recording(*parts))   # a short pause, or no speech to tell from the silence
            total = sum(seconds for _, seconds in parts)
            self.assertEqual(stt.long_silences(pcm, duration_seconds=total, target_seconds=30), [], parts)

    async def test_a_short_recording_with_a_long_silence_is_cut_and_an_engine_that_charges_keeps_its_plan(self):
        async def run(parts, *, priced=False, native=False, refuses=(2,)):
            source, sent = self.folder / "source.wav", []
            source.write_bytes(b"fixture")
            total = sum(seconds for _, seconds in parts)
            config = SimpleNamespace(chunking_enabled=True, chunk_above_seconds=60, max_segment_declared=False,
                native_long_audio_offline=native, max_decoded_bytes=0, backend_config={}, **self.usual)

            async def decode(src, dest, **kwargs):
                dest.write_bytes(recording(*parts))

            async def post(path, name):
                sent.append(name)
                silent = len(sent) in refuses   # the engine refuses a silence or a click, and reports what the speech used
                return refused() if silent else spoken(f"part {len(sent)}", True, usage=True)

            with patch.multiple(stt, _validate_media_paths=lambda *a, **kw: None, request_supports_chunking=lambda *a, **kw: True,
                    probe_audio=AsyncMock(return_value=stt.ProbedAudio(total, 16000, 1)), decode_planning_pcm=decode,
                    extract_segment=AsyncMock(), wait_for_memory=AsyncMock(), engine_is_priced=lambda *a: priced,
                    service_response_transforms=lambda *a: []):
                return await stt._execute_chunking(source_path=source, source_stem="source",
                    fields=[("response_format", "verbose_json")], config=config, post_file=post, cancellation_waiters=(),
                    deadline_at=asyncio.get_running_loop().time() + 10, on_cancel=None,
                    cleanup=SimpleNamespace(add=lambda *args: None, release=AsyncMock()), site=RunSite(), piece_format=(16000, 1))

        paused = ((SPEECH, 5), (ROOM, 20), (SPEECH, 5))
        outcome = await run(paused)
        self.assertEqual((outcome.mode, outcome.merged_payload["text"]), ("chunked", "part 1 part 3"))
        self.assertTrue(outcome.cut_at_silences)   # the measurement of an engine's settings follows this
        first, last = (word["start"] for word in outcome.merged_payload["words"])
        self.assertEqual(first, 0.1)
        self.assertTrue(23.5 <= last <= 24.7, last)
        clicked = ((SPEECH, 5), (ROOM, 10), (SPEECH, 0.2), (ROOM, 10), (SPEECH, 5))
        outcome = await run(clicked, refuses=(2, 3, 4))
        self.assertEqual((outcome.mode, outcome.merged_payload["text"]), ("chunked", "part 1 part 5"))
        long = await run(((SPEECH, 40), (ROOM, 10), (SPEECH, 40)), priced=True, refuses=())
        self.assertEqual((long.mode, long.cut_at_silences), ("chunked", False))
        for case in ({"priced": True}, {"native": True}):
            self.assertEqual((await run(paused, **case)).mode, "passthrough", case)
        self.assertEqual((await run(((SPEECH, 30),))).mode, "passthrough")
