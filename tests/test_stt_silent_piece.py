"""Silent-part handling with invented responses and a deterministic piece plan."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from gateway import stt_chunking as stt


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
                backend_config={})
            site = SimpleNamespace(at=lambda *args: None, planned=lambda *args, **kwargs: None,
                                   piece_done=lambda *args: None)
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
