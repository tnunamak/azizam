from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway import video_media_job_http, video_media_jobs  # noqa: E402


class VideoMediaJobHttpAdapterTests(unittest.TestCase):
    def test_request_body_builds_prompt_free_durable_job(self) -> None:
        body = {
            "model": "sora-local",
            "prompt": "private prompt",
            "size": "1024x576",
            "seconds": 6,
            "seed": 42,
        }

        job = video_media_job_http.job_from_openai_video_request(
            body,
            video_media_job_http.VideoRequestContext(
                workflow="video-ltx-2.3-distilled",
                backend="comfyui",
                request_id="req_video_1",
                idempotency_key="idem-1",
                app_profile="video-agent",
                api_key_name="agent-key",
            ),
        )

        self.assertEqual(job.intent, video_media_jobs.INTENT_VIDEO_GENERATE)
        self.assertEqual(job.request_id, "req_video_1")
        self.assertEqual(job.workflow, "video-ltx-2.3-distilled")
        self.assertEqual(job.backend, "comfyui")
        self.assertEqual(job.metadata["model"], "sora-local")
        self.assertEqual(job.metadata["size"], "1024x576")
        self.assertEqual(job.metadata["seconds"], 6.0)
        self.assertEqual(job.metadata["seed"], 42)
        self.assertEqual(job.metadata["idempotency"], "header")
        self.assertRegex(job.metadata["request_hash"], r"^[0-9a-f]{64}$")
        self.assertNotIn("prompt", job.metadata)
        self.assertNotIn("raw_body", job.metadata)

    def test_completed_asset_from_stored_video_requires_vid_handle_and_url(self) -> None:
        asset = video_media_job_http.completed_asset_from_stored_video(
            filename="outputs/run/clip.webm",
            asset_id="vid_def",
            content_url="https://gateway.example/v1/assets/vid_def/content?expires=2&sig=def",
        )

        self.assertEqual(
            asset,
            {
                "kind": "video",
                "filename": "clip.webm",
                "media_type": "video/webm",
                "asset_id": "vid_def",
                "content_url": "https://gateway.example/v1/assets/vid_def/content?expires=2&sig=def",
            },
        )
        with self.assertRaises(ValueError):
            video_media_job_http.completed_asset_from_stored_video(
                filename="clip.mp4",
                asset_id="img_not_video",
                content_url="https://gateway.example/v1/assets/img_not_video/content?expires=2&sig=def",
            )
        with self.assertRaises(ValueError):
            video_media_job_http.completed_asset_from_stored_video(
                filename="clip.mp4",
                asset_id="vid_missing_url",
                content_url="",
            )

if __name__ == "__main__":
    unittest.main()
