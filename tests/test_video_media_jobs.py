from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway import media_jobs, video_media_jobs  # noqa: E402


class VideoMediaJobMetadataTests(unittest.TestCase):
    def test_builds_prompt_free_video_generate_job(self) -> None:
        spec = video_media_jobs.VideoJobSpec(
            model="sora-local",
            workflow="video-ltx-13b-q8",
            size="1280x720",
            seconds=5,
            actual_seconds=4.96,
            seed=123,
            request_hash="abc123",
            idempotency="seeded",
        )

        job = video_media_jobs.new_video_generate_job(
            spec,
            backend="comfyui",
            request_id="req_123",
            app_profile="video-agent",
            api_key_name="agent-key",
        )

        self.assertEqual(job.intent, "video.generate")
        self.assertEqual(job.status, media_jobs.STATUS_QUEUED)
        self.assertEqual(job.progress, 0)
        self.assertEqual(job.workflow, "video-ltx-13b-q8")
        self.assertEqual(job.backend, "comfyui")
        self.assertEqual(job.metadata["mode"], "async_video_generation")
        self.assertEqual(job.metadata["model"], "sora-local")
        self.assertEqual(job.metadata["actual_seconds"], 4.96)
        self.assertNotIn("prompt", job.metadata)
        self.assertNotIn("raw_body", job.metadata)

    def test_metadata_uses_media_job_safety_guard(self) -> None:
        spec = video_media_jobs.VideoJobSpec(
            model="sora-local",
            workflow="video-ltx-13b-q8",
            size="1280x720",
            seconds=5,
            request_hash="abc123",
        )
        metadata = video_media_jobs.video_job_metadata(spec)

        self.assertEqual(metadata["request_hash"], "abc123")
        with self.assertRaises(ValueError):
            media_jobs.MediaJob(
                intent="video.generate",
                workflow=spec.workflow,
                metadata={**metadata, "api_key": "secret"},
            )


class VideoAssetExtractionTests(unittest.TestCase):
    def test_normalized_asset_rejects_empty_filename(self) -> None:
        with self.assertRaises(ValueError):
            video_media_jobs.normalize_video_asset(filename="")


class VideoStatusShapeTests(unittest.TestCase):
    def test_status_event_uses_client_visible_progress_keys(self) -> None:
        event = video_media_jobs.video_status_event(
            status=media_jobs.STATUS_RUNNING,
            progress=42,
            step=12,
            total=30,
            phase="sampling",
            asset_count=0,
        )

        self.assertEqual(
            event,
            {
                "status": "running",
                "progress": 42,
                "step": 12,
                "total": 30,
                "phase": "sampling",
                "asset_count": 0,
            },
        )

    def test_progress_validation_rejects_out_of_range_values(self) -> None:
        with self.assertRaises(ValueError):
            video_media_jobs.video_status_event(
                status=media_jobs.STATUS_RUNNING,
                progress=101,
            )


if __name__ == "__main__":
    unittest.main()
