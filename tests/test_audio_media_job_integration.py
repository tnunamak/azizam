from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from unittest.mock import patch

import pytest
from fastapi import Response

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import proxy  # noqa: E402
from tests.support.config_snapshot import derived_patch
from tests.support.graph_service import graph_record
from tests.support.access import authenticated, access_context  # noqa: E402
from gateway import media_jobs, request_source  # noqa: E402
from tests.support.config_snapshot import derived_patch  # noqa: E402


class _StubJsonRequest:
    method = "POST"
    # The auth context the middleware would have put on the request.
    scope: dict[str, Any] = {"auth_context": access_context()}
    query_params: dict[str, str] = {}

    def __init__(
        self,
        body: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self._body = dict(body)
        self.headers = dict(headers or {"host": "gateway.test"})
        self.url = SimpleNamespace(scheme="http", netloc="gateway.test")

    async def json(self) -> dict[str, Any]:
        return dict(self._body)


@pytest.mark.usefixtures("isolated_receipts")
class AudioMediaJobIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "media_jobs.db"
        self.payload_dir = self.root / "payloads"
        media_jobs.init_db(self.db)

        self.patches = [
            patch.object(media_jobs, "DB_PATH", self.db),
            patch.object(proxy, "IMAGE_CACHE_DIR", self.root / "images"),
            patch.object(proxy, "IMAGE_MEDIA_JOB_PAYLOAD_DIR", self.payload_dir),
            authenticated(),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        # The audio family selects its service by capability: the base config's graph record declares it.
        engine = derived_patch("GRAPH_ENABLED", True)
        engine.__enter__()
        self.addCleanup(engine.__exit__, None, None, None)

    async def test_generic_submit_creates_audio_job_without_prompt_or_lyrics_metadata(self) -> None:
        body = {
            "model": "ace-music-v1-flash",
            "prompt": "private prompt",
            "lyrics": "private lyrics",
            "duration": 8,
            # The one container the wire takes; any other is refused at submit (delta submit_validation).
            "response_format": "native",
        }
        scheduled: list[str] = []

        with patch.object(
            proxy,
            "_schedule_audio_media_job",
            lambda job_id: scheduled.append(job_id) or True,
        ), patch.object(proxy.receipt_store, "record") as record_receipt:
            response = await proxy._dispatch_gateway_media_job_submission(
                request=_StubJsonRequest({}),  # type: ignore[arg-type]
                payload={"intent": "music.generate", "parameters": body},
                audience="client",
            )
        record_receipt.assert_not_called()  # audio submission has a job record, no content receipt yet

        assert response is not None
        self.assertEqual(response.status_code, 202)
        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(scheduled, [payload["job_id"]])
        stored = media_jobs.get(payload["job_id"], audience="internal", path=self.db)
        assert stored is not None
        self.assertEqual(stored["intent"], "music.generate")
        self.assertEqual(stored["status"], media_jobs.STATUS_QUEUED)
        self.assertNotIn("private prompt", json.dumps(stored["metadata"]))
        self.assertNotIn("private lyrics", json.dumps(stored["metadata"]))

        private_payload = proxy._load_audio_media_job_payload(payload["job_id"])
        assert private_payload is not None
        self.assertEqual(private_payload["body"]["prompt"], "private prompt")
        self.assertEqual(private_payload["body"]["lyrics"], "private lyrics")

    async def test_generic_submit_rejects_unknown_audio_model(self) -> None:
        response = await proxy._dispatch_gateway_media_job_submission(
            request=_StubJsonRequest({}),  # type: ignore[arg-type]
            payload={
                "intent": "audio.generate",
                "request": {"model": "not-a-real-audio-model", "prompt": "tone"},
            },
            audience="client",
        )

        assert response is not None
        self.assertEqual(response.status_code, 404)
        body = json.loads(response.body.decode("utf-8"))
        self.assertEqual(body["error"]["type"], "invalid_request_error")
        self.assertEqual(body["error"]["code"], "model_not_found")
        self.assertEqual(body["error"]["param"], "model")

    async def test_an_over_budget_music_request_is_refused_before_any_job_exists(self) -> None:
        # The worker would refuse this text once it compiled the request; the route refuses it at submit instead, so no
        # job, payload or schedule is made for it.
        body = {
            "model": "ace-music-v1-flash",
            "tags": "pop",
            "lyrics": "x" * 4080,
            "duration": 8,
            "response_format": "native",
        }
        scheduled: list[str] = []

        with patch.object(
            proxy,
            "_schedule_audio_media_job",
            lambda job_id: scheduled.append(job_id) or True,
        ):
            response = await proxy._dispatch_gateway_media_job_submission(
                request=_StubJsonRequest({}),  # type: ignore[arg-type]
                payload={"intent": "music.generate", "parameters": body},
                audience="client",
            )

        assert response is not None
        self.assertEqual(response.status_code, 400)
        error = json.loads(response.body.decode("utf-8"))["error"]
        self.assertEqual((error["code"], error["param"]), ("text_too_long", "tags"))
        self.assertIn("together take", error["message"])
        self.assertEqual(scheduled, [])
        self.assertEqual(media_jobs.recent(path=self.db), [])
        self.assertFalse(self.payload_dir.exists() and any(self.payload_dir.iterdir()))

    async def test_an_over_budget_music_request_is_a_bad_body_even_while_admission_refuses(self) -> None:
        # Body validation comes before the service state: a full queue or a stopped service does not turn an over-budget
        # request into a retryable refusal.
        body = {
            "model": "ace-music-v1-flash",
            "tags": "pop",
            "lyrics": "x" * 4080,
            "duration": 8,
            "response_format": "native",
        }
        scheduled: list[str] = []
        refused = proxy.Response(
            content=json.dumps({"error": {"message": "Media jobs are paused.", "type": "service_unavailable"}}),
            status_code=503,
            media_type="application/json",
        )

        with patch.object(proxy, "_media_job_admission_response", lambda *_a, **_k: refused), patch.object(
            proxy,
            "_schedule_audio_media_job",
            lambda job_id: scheduled.append(job_id) or True,
        ):
            response = await proxy._dispatch_gateway_media_job_submission(
                request=_StubJsonRequest({}),  # type: ignore[arg-type]
                payload={"intent": "music.generate", "parameters": body},
                audience="client",
            )

        assert response is not None
        self.assertEqual(response.status_code, 400)
        error = json.loads(response.body.decode("utf-8"))["error"]
        self.assertEqual((error["code"], error["param"]), ("text_too_long", "tags"))
        self.assertEqual(scheduled, [])
        self.assertEqual(media_jobs.recent(path=self.db), [])
        self.assertFalse(self.payload_dir.exists() and any(self.payload_dir.iterdir()))

    async def test_direct_audio_submit_uses_resource_admission(self) -> None:
        body = {
            "model": "sa3-small-sfx",
            "prompt": "private prompt",
            "duration": 8,
        }

        with derived_patch("GRAPH_ENABLED", False):
            response = await proxy._submit_audio_media_job(
                request=_StubJsonRequest(body),  # type: ignore[arg-type]
                intent="audio.generate",
                body=body,
            )

        self.assertEqual(response.status_code, 503)
        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(
            payload["error"]["code"],
            "resource_admission_denied",
        )
        self.assertEqual(media_jobs.recent(path=self.db), [])

    async def test_a_graph_record_that_does_not_declare_audio_refuses_the_audio_routes_without_a_job(self) -> None:
        body = {"model": "sa3-small-sfx", "prompt": "private prompt", "duration": 8}
        record = graph_record(host="203.0.113.7", port=7001, capabilities=["images", "generations", "videos"])
        derived = proxy._derive_backend_constants({"backends": {"pictures": record}})
        self.assertEqual(derived["GRAPH_SERVICES"]["audio.generate"].service_id, "")
        with patch.dict(proxy.runtime().derived, {"GRAPH_SERVICES": derived["GRAPH_SERVICES"]}):
            submitted = await proxy._submit_audio_media_job(
                request=_StubJsonRequest(body),  # type: ignore[arg-type]
                intent="audio.generate",
                body=body,
            )
            direct = await proxy.proxy_audio_generate(
                _StubJsonRequest(body),  # type: ignore[arg-type]
                access_context(),
            )

        for response in (submitted, direct):
            self.assertEqual(response.status_code, 503)
            self.assertIn("error", json.loads(response.body.decode("utf-8")))
        self.assertEqual(media_jobs.recent(path=self.db), [])

    async def test_direct_audio_submit_uses_media_job_admission_overrides(self) -> None:
        body = {
            "model": "sa3-small-sfx",
            "prompt": "private prompt",
            "duration": 8,
        }
        overrides = {
            "service_availability": {},
            "media_job_admission": {
                "disabled_intents": ["audio.generate"],
                "retry_after_seconds": 17,
            },
        }

        with patch.object(
            proxy.ADMIN_STORE,
            "operator_overrides",
            return_value=overrides,
        ):
            response = await proxy._submit_audio_media_job(
                request=_StubJsonRequest(body),  # type: ignore[arg-type]
                intent="audio.generate",
                body=body,
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["retry-after"], "17")
        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(
            payload["error"]["code"],
            "resource_admission_denied",
        )
        self.assertEqual(media_jobs.recent(path=self.db), [])

    async def test_direct_audio_submit_uses_service_availability_overrides(self) -> None:
        body = {
            "model": "sa3-small-sfx",
            "prompt": "private prompt",
            "duration": 8,
        }
        overrides = {
            "service_availability": {
                "comfyui": {
                    "state": "maintenance",
                    "reason": "reserved for audio maintenance",
                    "retry_after_seconds": 45,
                }
            },
            "media_job_admission": {},
        }

        with derived_patch("GRAPH_ENABLED", True), patch.object(
            proxy.ADMIN_STORE,
            "operator_overrides",
            return_value=overrides,
        ):
            response = await proxy._submit_audio_media_job(
                request=_StubJsonRequest(body),  # type: ignore[arg-type]
                intent="audio.generate",
                body=body,
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["retry-after"], "45")
        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(payload["error"]["message"], "This service is not available right now.")
        self.assertEqual(media_jobs.recent(path=self.db), [])

    async def test_executor_uses_audio_route_and_stores_returned_bytes_as_audio_asset(self) -> None:
        import io
        import wave

        from tests import test_adapter_differential as base
        from tests.support.adapter_differential_rig import GatewayRig, comfy_exchanges, history_done

        with GatewayRig('executor-stores-audio', self.root / 'real-route') as rig:
            base._comfy(rig, comfy_exchanges(
                history=history_done("audio", "tone.wav", node="8"), views=[(base._wav(), "audio/wav")],
            ))
            rig.set(proxy, '_schedule_audio_media_job', lambda _job_id: True)
            stored_bytes = []
            store = proxy.store_asset_bytes

            def record_store(content, **options):
                stored_bytes.append((content, options))
                return store(content, **options)

            rig.set(proxy, 'store_asset_bytes', record_store)
            response = await rig.call('POST', '/gateway/v1/media/jobs', json_body={
                'intent': 'sfx.generate', 'request': {'model': 'sa3-small-sfx', 'prompt': 'a door creaks',
                                                     'type': 'sfx', 'response_format': 'native'}})
            self.assertEqual(response.status_code, 202)
            job_id = response.json()['job_id']
            self.assertEqual(stored_bytes, [])
            self.assertEqual(media_jobs.get(job_id, path=media_jobs.DB_PATH)['assets'], [])
            await proxy._run_audio_media_job(job_id)
            job = media_jobs.get(job_id, path=media_jobs.DB_PATH)
            self.assertEqual(job['status'], 'succeeded', job.get('error'))
            self.assertEqual(len(stored_bytes), 1)
            content, options = stored_bytes[0]
            self.assertEqual(options['kind'], 'aud')
            self.assertEqual(options['suffix'], '.wav')
            asset, = job['assets']
            cached = proxy.IMAGE_CACHE_DIR / (asset['asset_id'].removeprefix('aud_') + '.wav')
            self.assertTrue(cached.is_file())
            for audio in (content, cached.read_bytes()):
                with wave.open(io.BytesIO(audio)) as actual, wave.open(io.BytesIO(base._wav())) as expected:
                    self.assertEqual(actual.getparams(), expected.getparams())
                    self.assertEqual(actual.readframes(actual.getnframes()), expected.readframes(expected.getnframes()))
            self.assertEqual(asset['size_bytes'], len(content))
            self.assertIsNone(proxy._load_audio_media_job_payload(job_id))
            events = media_jobs.events(job_id, audience='internal', path=media_jobs.DB_PATH)
            self.assertIn('completed', [event['event_type'] for event in events])

    async def test_content_route_returns_signed_audio_asset_payload(self) -> None:
        from urllib.parse import parse_qs, urlsplit

        asset_id = "aud_" + "b" * 64
        proxy.IMAGE_CACHE_DIR.mkdir(exist_ok=True)
        (proxy.IMAGE_CACHE_DIR / ("b" * 64 + ".mp3")).write_bytes(b"fixture media")
        job = media_jobs.MediaJob(
            app_id="app_test",  # the App the test key belongs to
            intent="music.generate",
            request_id="aud_done",
            status=media_jobs.STATUS_SUCCEEDED,
            progress=100,
            assets=[{
                "asset_id": asset_id,
                "media_type": "audio/mpeg",
                "size_bytes": 11,
                "index": 0,
            }],
            metadata={"mode": "async_audio_generation"},
        )
        with request_source.acting_as(app_id="app_test", credential_id="sha256:test"):
            media_jobs.create(job, path=self.db)
        request = _StubJsonRequest(
            {},
            headers={
                "host": "internal.test",
                "x-forwarded-proto": "https",
                "x-forwarded-host": "audio.example.test",
            },
        )

        with (
            patch.object(proxy.time, "time", return_value=1700000000),
            patch.object(proxy, "image_signed_url_ttl", lambda: 60),
            patch.object(
                proxy, "_sign_asset_token", return_value="fake-signature"
            ) as sign,
        ):
            response = await proxy.gateway_media_job_content(
                job.job_id, request
            )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.body)
        self.assertEqual(payload["object"], "audio.generation")
        self.assertEqual(payload["job_id"], job.job_id)
        self.assertEqual(len(payload["data"]), 1)
        item = payload["data"][0]
        expected_url = (
            f"https://audio.example.test/v1/assets/{asset_id}/content"
            "?expires=1700000060&md=none&sig=fake-signature"
        )
        self.assertEqual(
            item,
            {
                "asset_id": asset_id,
                "media_type": "audio/mpeg",
                "size_bytes": 11,
                "index": 0,
                "url": expected_url,
                "asset_url": expected_url,
                "content_url": expected_url,
            },
        )
        sign.assert_called_once_with(asset_id, 1700000060, "none")
        parsed = urlsplit(item["url"])
        self.assertEqual((parsed.scheme, parsed.netloc),
                         ("https", "audio.example.test"))
        self.assertEqual(
            parse_qs(parsed.query),
            {
                "expires": ["1700000060"],
                "md": ["none"],
                "sig": ["fake-signature"],
            },
        )

    def test_resume_pending_audio_jobs_reschedules_jobs_with_payloads(self) -> None:
        body = {"model": "sa3-small-sfx", "prompt": "private prompt"}
        job = media_jobs.MediaJob(
            intent="audio.generate",
            request_id="aud_resume",
            status=media_jobs.STATUS_QUEUED,
            metadata={"mode": "async_audio_generation"},
        )
        media_jobs.create(job, path=self.db)
        proxy._persist_audio_media_job_payload(
            job.job_id,
            body=body,
            request=_StubJsonRequest(body),  # type: ignore[arg-type]
            auth_context=access_context(),
        )
        scheduled: list[str] = []

        with patch.object(
            proxy,
            "_schedule_audio_media_job",
            lambda job_id: scheduled.append(job_id) or True,
        ):
            resumed = proxy._resume_pending_audio_media_jobs()

        self.assertEqual(resumed, 1)
        self.assertEqual(scheduled, [job.job_id])

    def test_resume_pending_audio_jobs_marks_missing_payload_failed(self) -> None:
        job = media_jobs.MediaJob(
            intent="sfx.generate",
            request_id="aud_missing_payload",
            status=media_jobs.STATUS_RUNNING,
            metadata={"mode": "async_audio_generation"},
        )
        media_jobs.create(job, path=self.db)

        resumed = proxy._resume_pending_audio_media_jobs()

        self.assertEqual(resumed, 0)
        stored = media_jobs.get(job.job_id, audience="internal", path=self.db)
        assert stored is not None
        self.assertEqual(stored["status"], media_jobs.STATUS_FAILED)
        self.assertEqual(
            stored["error"],
            "Audio media job payload missing after proxy restart",
        )


    def test_restart_never_replays_started_cancelled_or_disabled_audio_jobs(self) -> None:
        cases = (
            (
                "running",
                media_jobs.STATUS_RUNNING,
                {},
                True,
                "The gateway restarted before completion could be confirmed; this job was not run again",
            ),
            (
                "cancelled",
                media_jobs.STATUS_RUNNING,
                {"cancel_requested_at": 123},
                True,
                "The gateway restarted before cancellation could be confirmed",
            ),
            (
                "recovery_disabled",
                media_jobs.STATUS_QUEUED,
                {},
                False,
                "The gateway restarted with job recovery turned off",
            ),
        )
        for name, status, extra_metadata, resume_enabled, error in cases:
            with self.subTest(case=name):
                body = {"model": "sa3-small-sfx", "prompt": "private recovery fixture"}
                job = media_jobs.MediaJob(
                    intent="audio.generate",
                    request_id="audio_restart_" + name,
                    status=status,
                    metadata={
                        "mode": "async_audio_generation",
                        **extra_metadata,
                    },
                )
                media_jobs.create(job, path=self.db)
                proxy._persist_audio_media_job_payload(
                    job.job_id,
                    body=body,
                    request=_StubJsonRequest(body),
                    auth_context=access_context(),
                )
                self.assertIsNotNone(
                    proxy._load_audio_media_job_payload(job.job_id)
                )

                with (
                    derived_patch("GRAPH_ENABLED", True),
                    patch.object(
                        proxy, "_image_media_job_resume_on_start", lambda: resume_enabled
                    ),
                    patch.object(
                        proxy, "_schedule_audio_media_job", return_value=True
                    ) as schedule,
                ):
                    self.assertEqual(proxy._resume_pending_audio_media_jobs(), 0)

                schedule.assert_not_called()
                stored = media_jobs.get(
                    job.job_id, audience="internal", path=self.db
                )
                self.assertIsNotNone(stored)
                self.assertEqual(stored["status"], media_jobs.STATUS_FAILED)
                self.assertEqual(stored["error"], error)
                self.assertIsNone(
                    proxy._load_audio_media_job_payload(job.job_id)
                )
                events = media_jobs.events(
                    job.job_id, audience="internal", path=self.db
                )
                self.assertEqual(
                    sum(event["event_type"] == "failed" for event in events), 1
                )


if __name__ == "__main__":
    unittest.main()
