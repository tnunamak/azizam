"""The audio route reads its result through the workflow's selectors (code-to-data S2.4, D5 and D6).

The rig is the adapter-differential one: the real app and a fake engine. The engine's answer holds a temp preview and an
echo of an input ahead of the result, which the old collection took first.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import proxy
from gateway import media_jobs, output_selectors, result_bundle
from tests.support.adapter_differential_rig import GatewayRig, comfy_exchanges, scenario
from tests.support.config_snapshot import publish_section
from tests.test_adapter_differential import _wav

GRAPH_HOST = "comfy.fk.test"
BODY = {"prompt": "a door creaks", "model": "sa3-small-sfx", "duration": 4}


def entry(name: str, kind: str) -> dict[str, str]:
    return {"filename": name, "subfolder": "", "type": kind}


def history(outputs: dict[str, Any]) -> dict[str, Any]:
    return {"p1": {"status": {"status_str": "success", "completed": True, "messages": []}, "outputs": outputs}}


NOISY = history({
    "0": {"audio": [entry("peek.flac", "temp")]},
    "1": {"audios": [entry("echo_input.wav", "input")]},
    "8": {"audio": [entry("tone_00001_.wav", "output")]},
})


def build(tmp_path: Path, answer: dict[str, Any], **settings: Any):
    rig = GatewayRig("audio-route-selectors", tmp_path)
    made = rig.__enter__()
    fake = made.engine("comfy", scenario("comfyui", "audio-route-selectors", comfy_exchanges(
        history=answer, views=[(_wav(), "audio/wav")], strict=False)), host=GRAPH_HOST)
    made.set(proxy, "GRAPH_HOST", fake.base_url)
    if settings:
        publish_section(made.monkeypatch, "workflow_execution", settings)
    return rig, made


def viewed(made: GatewayRig) -> list[list[list[str]]]:
    return [item["query"] for item in made.recorder.engine if item["path"] == "/view"]


def generate(tmp_path: Path, answer: dict[str, Any], **settings: Any) -> tuple[Any, list[list[list[str]]]]:
    rig, made = build(tmp_path, answer, **settings)
    try:
        response = asyncio.run(made.call("POST", "/v1/audio/generate", label="generate", json_body=BODY))
        return response, viewed(made)
    finally:
        rig.__exit__(None, None, None)


def test_the_route_takes_the_file_the_selector_names_not_an_earlier_preview_or_echo(tmp_path: Path):
    response, views = generate(tmp_path, NOISY)
    assert response.status_code == 200, response.text
    assert views == [[["filename", "tone_00001_.wav"], ["type", "output"]]]


def test_an_answer_with_no_file_for_the_selector_is_the_old_no_output_refusal(tmp_path: Path):
    only_noise = history({"0": {"audio": [entry("peek.flac", "temp")]}})
    response, views = generate(tmp_path, only_noise)
    assert response.status_code == 502 and "No audio output found" in response.text
    assert views == [], "a preview is never fetched in place of the result"


def test_an_engine_answer_over_the_history_limit_is_refused_and_no_file_is_fetched(tmp_path: Path):
    response, views = generate(tmp_path, NOISY, result_limits={"max_history_bytes": 50})
    assert response.status_code == 502
    assert json.loads(response.text)["error"]["code"] == "history_too_large"
    assert views == []


def test_a_fetch_that_waits_past_the_time_limit_is_refused(tmp_path: Path):
    rig, made = build(tmp_path, NOISY, result_limits={"max_concurrent_fetches": 1, "fetch_timeout_s": 1})

    async def go():
        limits = result_bundle.ResultLimits(max_concurrent_fetches=1, fetch_timeout_s=30)

        # The rig shortens sleeps, so the slot is held on an event nothing sets, not on a sleep.
        async def hold():
            async with output_selectors.FETCH_GATE.slot(limits):
                await asyncio.Event().wait()

        task = asyncio.create_task(hold())
        await asyncio.sleep(0)
        try:
            return await made.call("POST", "/v1/audio/generate", label="generate", json_body=BODY)
        finally:
            task.cancel()

    try:
        response = asyncio.run(go())
    finally:
        rig.__exit__(None, None, None)
    assert response.status_code == 504
    assert json.loads(response.text)["error"]["code"] == "fetch_timeout"
    assert viewed(made) == []


def test_the_job_names_its_bundle_result_for_the_declared_output(tmp_path: Path):
    rig, made = build(tmp_path, NOISY)
    made.set(proxy, "_schedule_audio_media_job", lambda job_id: made.scheduled.append(job_id) or True)
    try:
        async def go() -> str:
            submit = await made.call("POST", "/gateway/v1/media/jobs", label="submit", unordered_json=True,
                                     json_body={"intent": "audio.generate", "request": BODY})
            await proxy._run_audio_media_job(submit.json()["job_id"])
            return submit.json()["job_id"]

        job_id = asyncio.run(go())
        done = media_jobs.get(job_id, audience="internal", path=media_jobs.DB_PATH)
        assert done["status"] == media_jobs.STATUS_SUCCEEDED, done.get("error")
        summary = result_bundle.bundle_summary(job_id, path=media_jobs.DB_PATH)
        assert [result["name"] for result in summary["results"]] == ["audio"]
    finally:
        rig.__exit__(None, None, None)


def test_audio_number_input_keeps_a_json_integer_in_the_engine_submission(tmp_path: Path):
    rig, made = build(tmp_path, NOISY)
    try:
        response = asyncio.run(made.call("POST", "/v1/audio/generate", label="generate", json_body=BODY))
        assert response.status_code == 200, response.text
        posts = [call for call in made.recorder.engine if call["method"] == "POST" and call["path"] == "/prompt"]
        assert len(posts) == 1
        graph = json.loads(posts[0]["body"]["text"])["prompt"]
        # The sound-effect graph's length constant is a float, so the engine sees 4.0; the integer input is the seed.
        assert graph["5"]["inputs"]["seconds"] == 4
        seed = graph["6"]["inputs"]["seed"]
        assert type(seed) is int
    finally:
        rig.__exit__(None, None, None)


NONCE = "a" * 32


def _wav_with_embedded_prompt() -> bytes:
    """The engine writes the whole graph, prompt included, into the file it saves."""
    note = b'{"prompt": "a door creaks"}\0'
    info = b"INFO" + b"ICMT" + len(note).to_bytes(4, "little") + note
    body = _wav()[8:] + b"LIST" + len(info).to_bytes(4, "little") + info
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def _song_with_scratch(tmp_path: Path, *, as_job: bool, on_disk: bytes | None = None, store: Any = None):
    """One generated sound whose engine saves into the gateway's scratch folder. Gives the answer and both folders."""
    engine_root, raw = tmp_path / "engine-output", _wav_with_embedded_prompt()
    engine_root.mkdir(mode=0o700)
    spill = f"azizam-transient/{NONCE}"
    answer = history({"8": {"audio": [{**entry("output_00001_.wav", "output"), "subfolder": spill}]}})
    rig = GatewayRig("audio-route-scratch", tmp_path)
    made = rig.__enter__()
    try:
        fake = made.engine("comfy", scenario("comfyui", "audio-route-scratch", comfy_exchanges(
            history=answer, views=[(raw, "audio/wav")], strict=False)), host=GRAPH_HOST)
        made.set(proxy, "GRAPH_HOST", fake.base_url)
        made.set(proxy, "_managed_audio_spill_root", lambda adapter, *, endpoint: engine_root)
        made.monkeypatch.setenv("AZIZAM_COMFY_AUDIO_OUTPUT_ROOT", str(engine_root))
        retention = proxy.generated_media_retention
        made.set(retention, "uuid4", lambda: SimpleNamespace(hex=NONCE))
        tag = retention.tag_audio_spill

        def tag_and_save(*args: Any, **kwargs: Any):
            graph, lease = tag(*args, **kwargs)
            (engine_root / spill / "output_00001_.wav").write_bytes(raw if on_disk is None else on_disk)
            return graph, lease

        made.set(retention, "tag_audio_spill", tag_and_save)
        if store is not None:
            made.set(proxy, "store_asset_bytes", store)

        async def go():
            if not as_job:
                return await made.call("POST", "/v1/audio/generate", label="generate", json_body=BODY)
            made.set(proxy, "_schedule_audio_media_job", lambda job_id: made.scheduled.append(job_id) or True)
            submit = await made.call("POST", "/gateway/v1/media/jobs", label="submit", unordered_json=True,
                                     json_body={"intent": "audio.generate", "request": BODY})
            await proxy._run_audio_media_job(submit.json()["job_id"])
            return submit

        asyncio.run(go())
        kept = [path.read_bytes() for path in Path(proxy.IMAGE_CACHE_DIR).glob("*.wav")]
        return engine_root / spill / "output_00001_.wav", kept, raw
    finally:
        rig.__exit__(None, None, None)


@pytest.mark.parametrize("as_job", [False, True])
def test_the_engine_copy_goes_once_the_library_has_the_sound(tmp_path: Path, as_job: bool):
    engine_file, kept, raw = _song_with_scratch(tmp_path, as_job=as_job)
    assert len(kept) == 1 and kept[0] != raw and b"a door creaks" not in kept[0], "the Library file has no embedded prompt"
    assert not engine_file.exists()


def test_the_engine_copy_stays_when_it_is_not_what_was_fetched(tmp_path: Path):
    engine_file, kept, _ = _song_with_scratch(tmp_path, as_job=True, on_disk=b"written again since")
    assert len(kept) == 1
    assert engine_file.read_bytes() == b"written again since"


def test_the_engine_copy_stays_when_the_library_could_not_store_the_sound(tmp_path: Path):
    def full_disk(*args: Any, **kwargs: Any) -> str:
        raise OSError(28, "No space left on device")

    engine_file, kept, raw = _song_with_scratch(tmp_path, as_job=True, store=full_disk)
    assert kept == []
    assert engine_file.read_bytes() == raw
