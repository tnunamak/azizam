"""A video's progress phase comes from the engine adapter's data, or from a mark on the graph node itself."""
import asyncio
from types import SimpleNamespace

import yaml

import proxy
from gateway import media_jobs, node_graph_runner
from gateway.engine_protocol import description
from gateway.engine_protocol.types import JobRef, JobState, JobStatus


def _percent_after(graph, events, prompt_id):
    async def run():
        proxy._video_workflows[prompt_id] = graph
        for event in events:
            await proxy._record_event({"type": event[0], "data": {"prompt_id": prompt_id, **event[1]}})
        return dict(proxy._video_progress[prompt_id])
    try:
        return asyncio.run(run())
    finally:
        proxy._video_workflows.pop(prompt_id, None)
        proxy._video_progress.pop(prompt_id, None)


def test_the_release_words_are_the_adapters_and_a_marked_node_needs_none():
    shipped = yaml.safe_load((description.REGISTRY_DIR / "node-graph.yml").read_text(encoding="utf-8"))
    assert shipped["progress_phases"] == {
        "sampling": ["sampler", "ksampler"], "decoding": ["vaedecode", "savevideo", "videocombine", "save_video", "save"]}

    graph = {"1": {"class_type": "Denoise", "_meta": {"azizam_phase": "sampling"}},
             "2": {"class_type": "WriteMovie", "_meta": {"azizam_phase": "decoding"}},
             "3": {"class_type": "KSampler"}, "4": {"class_type": "Unfamiliar"}}
    sampling = _percent_after(graph, [("progress", {"node": "1", "value": 5, "max": 10})], "p-mark")
    assert (sampling["phase"], sampling["percent"]) == ("sampling", 48)
    assert _percent_after(graph, [("executing", {"node": "2"})], "p-decode")["percent"] == 92
    assert _percent_after(graph, [("executing", {"node": "4"})], "p-other")["phase"] == "encoding"
    # Of two running nodes the sampler is shown, whatever its class name's letter case.
    both = {"3": {"state": "running", "value": 1, "max": 10}, "4": {"state": "running", "value": 9, "max": 10}}
    assert _percent_after(graph, [("progress_state", {"nodes": both})], "p-both")["node"] == "3"


def test_a_start_mark_is_no_reading_and_a_sampling_step_is_one():
    try:
        proxy._video_progress["p-live"] = {"status": "running", "percent": 5}
        assert proxy._live_video_percent("p-live") is None
        proxy._video_progress["p-live"]["percent"] = 48
        assert proxy._live_video_percent("p-live") == 48
        proxy._video_progress["p-live"].update(status="succeeded", percent=100)
        assert proxy._live_video_percent("p-live") is None and proxy._live_video_percent("p-unknown") is None
    finally:
        proxy._video_progress.pop("p-live", None)


def test_an_event_about_a_waiting_prompt_says_that_it_runs():
    proxy._video_progress["p-wait"] = {"status": "queued", "percent": 0, "step": 0, "total": 0, "phase": "encoding"}
    entry = _percent_after({"1": {"class_type": "KSampler"}}, [("progress", {"node": "1", "value": 5, "max": 10})], "p-wait")
    assert (entry["status"], entry["percent"]) == ("running", 48)


def test_what_the_engine_tells_the_gateways_listener_reaches_the_kept_job(tmp_path, monkeypatch):
    """A run is submitted under the listener's own id, and only what the engine said becomes the job's progress."""
    monkeypatch.setattr(media_jobs, "DB_PATH", tmp_path / "jobs.db")
    media_jobs.init_db(media_jobs.DB_PATH)
    job = media_jobs.create(media_jobs.MediaJob(intent="video.generate", metadata={node_graph_runner.ENGINE_PROGRESS_FLAG: True}),
                            path=media_jobs.DB_PATH)
    listeners, told = [], []
    monkeypatch.setattr(proxy.reviewed_adapters, "adapter_for_backend", lambda *_a, **_k: SimpleNamespace(push_to=listeners.append))
    ctx = SimpleNamespace(job_id=job.job_id, request_id="r", caller=None, payload={}, pin=SimpleNamespace(contract={}, binding={}),
                          record_making=lambda: told.append("making"), record_progress=told.append)
    host = proxy._graph_runner_host()
    host.adapter({}, SimpleNamespace(serves={"video": {}}), ctx)
    assert listeners == [proxy.GRAPH_CLIENT_ID]

    graph = {"1": {"class_type": "KSampler"}}
    status = JobStatus(JobRef("video", "p-kept"), JobState.running)
    try:
        host.submitted(ctx, "p-kept", graph)
        host.observed(ctx, status, graph)
        assert told == []                       # handed over: the engine has said nothing yet
        asyncio.run(proxy._record_event({"type": "progress", "data": {"prompt_id": "p-kept", "node": "1", "value": 5, "max": 10}}))
        host.observed(ctx, status, graph)
        assert told == ["making", 48]
    finally:
        proxy._video_workflows.pop("p-kept", None)
        proxy._video_progress.pop("p-kept", None)
