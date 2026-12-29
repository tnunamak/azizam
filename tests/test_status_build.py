"""Status polling must leave the request loop free and reuse work in flight."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import unittest
from collections import OrderedDict
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import yaml

import status_endpoint as status
from gateway import status_words


class _WorkerGate:
    """Prove loop progress while a worker is blocked, with independent cleanup."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.loop_thread = threading.get_ident()
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.expired = threading.Event()
        self.worker_threads = []
        self.watchdog = threading.Timer(5, self._expire)
        self.watchdog.daemon = True

    def _expire(self):
        self.expired.set()
        self.release.set()
        self.loop.call_soon_threadsafe(self.entered.set)

    def __enter__(self):
        self.watchdog.start()
        return self

    def block(self):
        self.worker_threads.append(threading.get_ident())
        self.loop.call_soon_threadsafe(self.entered.set)
        self.release.wait()

    async def assert_loop_progress(self, case, task):
        await asyncio.wait_for(self.entered.wait(), timeout=10)
        case.assertFalse(self.expired.is_set(), "Worker watchdog expired before loop progress")
        case.assertTrue(self.worker_threads, "The blocked worker must actually execute")
        case.assertTrue(all(t != self.loop_thread for t in self.worker_threads))
        case.assertFalse(self.release.is_set())
        case.assertFalse(task.done(), "The loop must run before the worker is released")

    def __exit__(self, *_exc):
        self.release.set()
        self.watchdog.cancel()
        self.watchdog.join()


class StatusBuildTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(status, "_SNAPSHOT", {}))

    def isolate_sections(self):
        """Exercise the actual builder without host, service or filesystem probes."""
        proxy = SimpleNamespace(_video_progress={}, VOICE_MAP={})
        self.patches.enter_context(patch.dict(sys.modules, {"__main__": proxy, "proxy": proxy}))
        for name, result in {
            "_backend_grid": [{"key": "test", "name": "Test", "role": "required", "live_status": "up"}],
            "_graph_queue_and_stats": (None, None),
            "_chat_props_and_slots": (None, None),
            "_enriched_aux_health": {},
        }.items():
            self.patches.enter_context(patch.object(status, name, AsyncMock(return_value=result)))
        for name, result in {
            "_run": (1, "", "unavailable"), "_gpus_raw": [],
            "_vram_attribution": {}, "_ram_attribution": {}, "_repo_state": {},
            "_graph_custom_nodes": [], "_disk_partitions": [], "_dir_summary": {},
            "_read_sensors": {}, "_cpu_usage_quick": {}, "_recent_renders_videos": [],
            "_recent_renders_images": [], "_read_vram_estimates": {}, "_read_gpu_budget": {},
            "_record_backend_health_samples": None, "_metrics_section": {},
            "_workflow_drift_status": {},
        }.items():
            self.patches.enter_context(patch.object(status, name, return_value=result))
        return proxy

    async def test_image_cache_summary_is_scanned_once_and_retains_both_names(self):
        self.isolate_sections()
        with TemporaryDirectory() as directory:
            cache = Path(directory)
            summary = {"path": str(cache), "exists": True, "size_bytes": 7, "file_count": 2}
            self.patches.enter_context(patch.object(status, "_IMAGE_CACHE_DIR", cache))
            self.patches.enter_context(patch.object(status, "_HOTSPOT_DIRS", [("openai_image_cache", cache)]))
            scan = self.patches.enter_context(patch.object(status, "_dir_summary", side_effect=lambda name, _path: {"name": name, **summary}))
            payload = await status.build_status_payload({})
            self.assertEqual(scan.call_count, 1, "image cache must be scanned once")
            self.assertEqual(payload["image_cache"], {"name": "image_cache", **summary})
            self.assertEqual(payload["disk"]["hotspots"], [{"name": "openai_image_cache", **summary}])
            self.assertEqual(payload["disk"]["hotspots_total_non_overlapping_bytes"], 7)

    async def test_recent_video_aliases_follow_the_engine_filename_pattern(self):
        scan = status._recent_renders_videos
        self.isolate_sections()
        self.patches.enter_context(patch.object(status, "_recent_renders_videos", scan))
        self.patches.enter_context(patch.object(status, "_FFPROBE_CACHE", OrderedDict()))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.patches.enter_context(patch.object(status, "_VIDEO_DIR", root))
            old_name = "first-workflow_00001_.mp4"
            new_name = "render--second-workflow--12.mp4"
            for name in (old_name, new_name):
                (root / name).touch()
            shipped = await status.build_status_payload({})
            self.assertEqual({row["filename"]: row["alias"] for row in shipped["recent_videos"]},
                             {old_name: "first-workflow", new_name: None})

            document = yaml.safe_load(status_words.BUNDLED_PATH.read_text(encoding="utf-8"))
            words_file = root / "status_words.yml"
            for pattern, new_alias in ((r"^render--(?P<alias>.+?)--", "second-workflow"), (None, None)):
                document["status_words"]["images"]["video_alias_pattern"] = pattern
                words_file.write_text(yaml.safe_dump(document), encoding="utf-8")
                with patch.object(status, "_GRAPH_WORDS", status_words.words("images", words_file)):
                    payload = await status.build_status_payload({})
                self.assertEqual(payload["recent_videos"], [
                    {**row, "alias": new_alias if row["filename"] == new_name else None}
                    for row in shipped["recent_videos"]
                ])

    async def test_blocking_section_does_not_delay_loop(self):
        self.isolate_sections()
        with _WorkerGate() as gate:
            def blocking_metrics(*_args):
                gate.block()
                return {"available": True}

            self.patches.enter_context(patch.object(status, "_metrics_section", blocking_metrics))
            build = asyncio.create_task(status.build_status_payload({}))
            try:
                await gate.assert_loop_progress(self, build)
            finally:
                gate.release.set()
                payload = await asyncio.wait_for(build, timeout=10)
        self.assertEqual(payload["metrics"], {"available": True})

    async def test_chat_gpu_status_uses_service_evidence_when_slots_are_missing(self):
        self.isolate_sections()
        config = {"backends": {"custom-chat": {
            "capabilities": ["chat"], "lifecycle": {"driver": "systemd"},
            "host": "127.0.0.1", "port": 9020,
        }}}
        rows = [{"service_id": "unrelated-service", "live_status": "stopped"}]
        gpu = next(row for row in status.gpu_observation.status_devices(status._GRAPH_WORDS)
                   if row.get("workload") == "slots")
        label = next(role["label"] for role in gpu["roles"] if role["key"] == gpu["workload_role"])
        with patch.object(status, "_gpus_raw", return_value=[{"index": gpu["index"], "memory_used_mb": 512}]), \
                patch.object(status, "_backend_grid", AsyncMock(return_value=rows)), \
                patch.object(status, "_chat_props_and_slots", AsyncMock(
                    side_effect=[({"model_path": "/models/fixture"}, None), (None, None), (None, None)])):
            loaded = await status.build_status_payload(config)
            unknown = await status.build_status_payload(config)
            rows.append({"service_id": "custom-chat", "live_status": "stopped"})
            stopped = await status.build_status_payload(config)
        for payload, message in ((loaded, "chat service reports a loaded model; "),
                                 (unknown, ""), (stopped, "chat service stopped; ")):
            workload = payload["gpus"][0]["active_workload"]
            self.assertEqual(workload["label"], "unknown")
            self.assertEqual(workload["detail"],
                             f"{label}: {message}GPU residency unknown, 512 MiB in use on this card")

    async def test_worker_uses_detached_config_and_live_jobs_stay_on_loop(self):
        proxy = self.isolate_sections()
        proxy._video_progress = {"test": {"status": "running", "percent": 50}}
        config = {"images": {"default_model": "original"}}
        loop_thread = threading.get_ident()
        with _WorkerGate() as gate:
            def models(worker_config, *_args, **_kwargs):
                self.assertNotEqual(threading.get_ident(), loop_thread)
                gate.block()
                return {"model": worker_config["images"]["default_model"]}

            live_jobs = status._live_video_jobs

            def jobs(*args):
                self.assertEqual(threading.get_ident(), loop_thread)
                return live_jobs(*args)

            self.patches.enter_context(patch.object(status, "_build_models", models))
            self.patches.enter_context(patch.object(status, "_live_video_jobs", jobs))
            build = asyncio.create_task(status.build_status_payload(config))
            try:
                await gate.assert_loop_progress(self, build)
                config["images"]["default_model"] = "edited"
                proxy._video_progress["test"]["percent"] = 75
            finally:
                gate.release.set()
                payload = await asyncio.wait_for(build, timeout=10)
        self.assertEqual(payload["models"], {"model": "original"})
        self.assertEqual(payload["video_jobs"][0]["percent"], 75)

    async def test_disk_pressure_stat_does_not_delay_loop(self):
        self.isolate_sections()
        with _WorkerGate() as gate:
            def stat():
                gate.block()
                return SimpleNamespace(st_dev=1)

            def path(value):
                if value in ("/test-models", "/test-disk"):
                    return SimpleNamespace(stat=stat)
                return Path(value)

            self.patches.enter_context(patch.object(status, "Path", side_effect=path))
            self.patches.enter_context(patch.object(status, "_disk_partitions", return_value=[
                {"target": "/test-disk", "pct_used": 90}
            ]))
            build = asyncio.create_task(status.build_status_payload({
                "model_routing": {"model_dir": "/test-models"}
            }))
            try:
                await gate.assert_loop_progress(self, build)
            finally:
                gate.release.set()
                payload = await asyncio.wait_for(build, timeout=10)
        self.assertIn("models", " ".join(payload["system_health_reasons"]).lower())


    async def test_graph_observation_preserves_serialized_status_sections(self):
        """Literal legacy output, including ordering, partial failures and first device."""
        original = status._graph_queue_and_stats
        self.isolate_sections()
        self.patches.enter_context(patch.object(status, "_graph_queue_and_stats", original))
        self.patches.enter_context(patch.object(status, "_graph_record", return_value={}))
        self.patches.enter_context(patch.object(status, "_configured_engine_base", return_value="http://fixture.test"))
        from gateway.engine_protocol.node_graph import NodeGraphAdapter
        self.patches.enter_context(patch.object(status.reviewed_adapters, "adapter_for_backend", return_value=NodeGraphAdapter()))
        self.patches.enter_context(patch.object(status, "tls_context", return_value=True))
        full_queue = {"queue_running": [[0, 7], [1, None]], "queue_pending": [[2, "p"]]}
        full_stats = {"system": {status._GRAPH_WORDS["version_key"]: "v", "python_version": "p",
                      "pytorch_version": "t", "ram_total": 9, "ram_free": 4, "argv": ["run"]},
                      "devices": [{"name": "first"}, {"name": "second"}]}
        # These literals are the old public projection, not produced by the adapter under test.
        q = '{"running": 2, "pending": 1, "running_ids": [7, null], "pending_ids": ["p"]}'
        v = '{"VERSION": "v", "python_version": "p", "pytorch_version": "t", "ram_total_bytes": 9, "ram_free_bytes": 4, "argv": ["run"], "device": {"name": "first"}}'
        v = v.replace('"VERSION"', json.dumps(status._GRAPH_WORDS["version_key"]))
        cases = [
            ("full", full_queue, full_stats, q, v),
            ("empty", {}, {}, '{"running": 0, "pending": 0, "running_ids": [], "pending_ids": []}', 'null'),
            ("queue-non200", 503, full_stats, 'null', v),
            ("stats-non200", full_queue, 503, q, 'null'),
            ("queue-timeout", TimeoutError(), full_stats, 'null', v),
            ("stats-timeout", full_queue, TimeoutError(), q, 'null'),
            ("both-non200", 503, 503, 'null', 'null'),
            ("both-timeout", TimeoutError(), TimeoutError(), 'null', 'null'),
        ]
        for name, queue, stats, expected_queue, expected_view in cases:
            calls = []
            class Client:
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *_args):
                    pass
                async def get(self, url, **kwargs):
                    calls.append((url, kwargs))
                    answer = queue if url.endswith("/queue") else stats
                    if isinstance(answer, Exception):
                        raise answer
                    return SimpleNamespace(status_code=answer if isinstance(answer, int) else 200,
                                           json=lambda: answer)
            with self.subTest(name=name), patch.object(status.engine_egress, "async_client", return_value=Client()):
                payload = await status.build_status_payload({})
                section = {"queue": payload[status._GRAPH_WORDS["queue_key"]],
                           "view": payload[status._GRAPH_WORDS["view_key"]]}
                self.assertEqual(json.dumps(section), '{"queue": ' + expected_queue + ', "view": ' + expected_view + '}')
                self.assertEqual([url for url, _ in calls], ["http://fixture.test/queue", "http://fixture.test/system_stats"])
                self.assertTrue(all(kwargs == {"extensions": status.engine_egress.probe()} for _, kwargs in calls))


class LifecycleProbeLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_docker_preflight_does_not_delay_loop(self):
        started = threading.Event()
        inspect_threads = []
        driver = status.lifecycle_drivers.DockerDriver()

        def inspect(*_args, **_kwargs):
            inspect_threads.append(threading.get_ident())
            started.set()
            time.sleep(1.0)
            return SimpleNamespace(returncode=0, stderr=b"", stdout=b"/test")

        target = {"key": "test", "name": "Test", "role": "optional", "service": {
            "lifecycle": {"driver": "docker", "driver_config": {"container": "test"}}
        }}
        with patch.object(status.lifecycle_drivers, "driver_for_service", return_value=driver), patch.object(
            status.lifecycle_drivers.subprocess, "run", side_effect=inspect
        ), patch.object(driver, "status", AsyncMock(return_value="stopped")):
            probe = asyncio.create_task(status._lifecycle_probe(target, {}))
            deadline = time.monotonic() + 5
            while not started.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.001)
            self.assertTrue(started.is_set())
            self.assertNotIn(threading.get_ident(), inspect_threads, "Docker inspect ran on the event loop thread")
            self.assertFalse(probe.done(), "Docker inspect blocked the loop until completion")
            self.assertEqual((await probe)["live_status"], "stopped")


class VideoProbeCacheTests(unittest.TestCase):
    def test_unchanged_file_hits_and_nanosecond_mtime_or_size_invalidates(self):
        with TemporaryDirectory() as directory, patch.object(status, "_FFPROBE_CACHE", OrderedDict()):
            video = Path(directory) / "test_0001_.mp4"
            video.write_bytes(b"video")
            probe_json = json.dumps({"format": {"duration": "1"}, "streams": []})
            with patch.object(status, "_VIDEO_DIR", Path(directory)), patch.object(
                status, "_run", return_value=(0, probe_json, "")
            ) as run:
                first = status._recent_renders_videos()
                self.assertEqual(first, status._recent_renders_videos())
                self.assertEqual(run.call_count, 1)
                old_stat = video.stat()
                os.utime(video, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1))
                status._recent_renders_videos()
                self.assertEqual(run.call_count, 2)
                video.write_bytes(b"longer video")
                os.utime(video, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1))
                status._recent_renders_videos()
                self.assertEqual(run.call_count, 3)

    def test_cache_is_bounded_and_recent_hits_survive_eviction(self):
        with patch.object(status, "_FFPROBE_CACHE", OrderedDict()), patch.object(
            status, "_FFPROBE_CACHE_MAX", 3
        ), patch.object(status, "_run", return_value=(0, '{"streams": []}', "")) as run:
            for index in range(3):
                status._ffprobe_video(Path(str(index)), size=1, mtime_ns=1)
            status._ffprobe_video(Path("0"), size=1, mtime_ns=1)
            status._ffprobe_video(Path("3"), size=1, mtime_ns=1)
            self.assertEqual(len(status._FFPROBE_CACHE), 3)
            status._ffprobe_video(Path("0"), size=1, mtime_ns=1)
            self.assertEqual(run.call_count, 4)
            status._ffprobe_video(Path("1"), size=1, mtime_ns=1)
            self.assertEqual(run.call_count, 5)

    def test_recent_video_render_rows_do_not_join_prompt_text(self):
        secret = "SECRET video prompt should not reach status"
        with TemporaryDirectory() as directory, patch.object(status, "_FFPROBE_CACHE", OrderedDict()):
            video = Path(directory) / "ltx-2.5_00001_.mp4"
            video.write_bytes(b"video")
            mtime = int(time.time())
            os.utime(video, (mtime, mtime))
            with patch.object(status, "_VIDEO_DIR", Path(directory)), patch.object(
                status, "_run", return_value=(0, '{"streams": []}', "")
            ):
                rows = status._recent_renders_videos(
                    video_meta={"pid-1": {"prompt_truncated": secret}},
                    recent_events=[
                        {
                            "type": "video_submit",
                            "alias": "ltx-2.5",
                            "prompt_id": "pid-1",
                            "ts": mtime,
                        }
                    ],
                )
        self.assertEqual(len(rows), 1)
        self.assertNotIn("prompt", rows[0])
        self.assertNotIn(secret, json.dumps(rows))

    def test_live_video_jobs_do_not_include_prompt_text(self):
        secret = "SECRET live video prompt should not reach status"
        proxy = SimpleNamespace(_video_progress={"pid-1": {"status": "running", "percent": 50}})

        jobs = status._live_video_jobs(
            proxy,
            {"pid-1": {"submitted_at": time.time(), "prompt_truncated": secret}},
        )

        self.assertEqual(len(jobs), 1)
        self.assertNotIn("prompt_truncated", jobs[0])
        self.assertNotIn(secret, json.dumps(jobs))

    def test_recent_image_render_rows_do_not_extract_prompt_metadata(self):
        secret = "SECRET embedded image prompt should not reach status"
        with TemporaryDirectory() as directory, patch.object(status, "_IMG_DIMS_CACHE", OrderedDict()):
            image = Path(directory) / "image.png"
            image.write_bytes(b"not really an image")
            image.with_suffix(".png.json").write_text(json.dumps({"prompt": secret}), encoding="utf-8")
            with patch.object(status, "_IMAGE_DIR", Path(directory)), patch.object(
                status, "_run", return_value=(1, "", "identify unavailable")
            ):
                rows = status._recent_renders_images()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("prompt", rows[0])
        self.assertNotIn(secret, json.dumps(rows))


if __name__ == "__main__":
    unittest.main()
