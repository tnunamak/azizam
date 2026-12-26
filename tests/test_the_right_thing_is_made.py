"""What a person asks for is what the engine is asked to make, or the answer says that it is not.

Each request goes through its public route on the golden rig; the fake engine records what it was asked for."""
from __future__ import annotations

import asyncio
import base64
import json
import struct

import pytest
import yaml

import proxy
from gateway import frontend_shapes, media_jobs, video_grid
from gateway.manifests import validate_inputs
from tests.support.adapter_differential_rig import GatewayRig, comfy_exchanges, history_done
from tests.support.graph_service import set_derived
from tests.support.s7_parity_images_facts import doc, engine_without_probes, failure, header, status
from tests.support.s7_parity_images_rig import observe
from tests.test_adapter_differential import _capture_scheduling, _comfy, _wav
from tests.test_s7_parity_images import EDIT, GEN, JOB, edit_masked, edit_ok, ok, with_alpha_mask
from tests.test_video_workflow_is_its_manifest import ROOT

SOUND, JOBS = "/v1/audio/generate", "/gateway/v1/media/jobs"
SHIPPED_VIDEO = [contract for path in sorted((ROOT / "manifests/workflows").glob("video-*.yml"))
                 if (contract := yaml.safe_load(path.read_text(encoding="utf-8"))).get("video", {}).get("size")]


# ------------------------------------------------------------------------------------------------- the shape of a video


@pytest.mark.parametrize("contract", SHIPPED_VIDEO, ids=lambda contract: contract["id"])
def test_a_shipped_video_workflow_makes_the_shape_that_was_asked_for(contract):
    size = video_grid.SizeSpec(**contract["video"]["size"])
    portrait, tall, wide, square = (video_grid.resolve_size(text, size) for text in ("720x1280", "1024x1792", "1280x720", "1024x1024"))
    assert portrait[0] / portrait[1] == pytest.approx(720 / 1280, rel=0.05)
    assert tall[0] / tall[1] == pytest.approx(1024 / 1792, rel=0.05)
    assert wide == (1280, 704)
    assert square[0] == square[1]
    if size.may_turn:
        long, short = video_grid.parse_size(size.max)
        assert portrait == (704, 1280)
        assert video_grid.resolve_size("1080x1920", size) == (short, long)
        assert square == (short, short)


@pytest.mark.parametrize("contract", SHIPPED_VIDEO, ids=lambda contract: contract["id"])
def test_a_shipped_video_workflow_accepts_every_size_it_is_given(contract):
    """The size rule and the input limits of a workflow are two pieces of data. A size the rule gives must pass the limits,
    or the public video route refuses a request that it adjusted itself."""
    size, roles = video_grid.SizeSpec(**contract["video"]["size"]), contract["video"].get("roles") or {}
    for text in (None, "auto", "720x1280", "1080x1920", "1024x1792", "600x960", "512x704", "1280x720", "1920x1080", "1024x1024",
                 "9000x10", "10x9000", "1x1"):
        supplied = {roles.get(role, role): side
                    for role, side in zip(("width", "height"), video_grid.resolve_size(text, size))}
        checked = validate_inputs(contract, supplied)
        # The complete validator checks the pair together; unrelated required inputs are not part of this size test.
        assert all(checked.accepted.get(name) == side and name not in checked.rejected
                   for name, side in supplied.items()), (text, supplied, checked.rejected)


@pytest.mark.parametrize("contract", [c for c in SHIPPED_VIDEO if c["video"]["size"].get("may_turn")],
                         ids=lambda contract: contract["id"])
@pytest.mark.parametrize("supplied,allowed", [
    ({"width": 704, "height": 1280}, True),
    ({"width": 1280, "height": 704}, True),
    ({"width": 1280, "height": 1280}, False),
    ({"width": 1280}, True),  # the declared height default is 512 or 544
    ({"height": 1280}, False),  # declared width default is 960
])
def test_turned_video_dimensions_are_validated_together(contract, supplied, allowed):
    result = validate_inputs(contract, supplied)
    rejected = {"width", "height"} & result.rejected.keys()
    assert bool(rejected) is not allowed
    if not allowed:
        long, short = video_grid.parse_size(contract["video"]["size"]["max"])
        assert any(f"{long}x{short} or {short}x{long}" in result.rejected[name] for name in rejected)


# ------------------------------------------------------------------------------------------------------------ pictures


def _picture(**fields):
    return {"json_body": {"prompt": "a red fox", "model": "krea2-turbo", "background": "opaque", **fields}}


def test_a_streamed_picture_is_refused_before_the_engine_is_asked(tmp_path):
    for name, path, request, setup in (("new", GEN, _picture(stream=True), ok),
                                       ("edit", EDIT, edit_masked(stream="true"), with_alpha_mask(edit_ok))):
        seen = observe(tmp_path / name, path, request, setup, row=False)
        assert status(seen) == 400, doc(seen)
        assert (failure(seen)["param"], failure(seen)["code"]) == ("stream", "unsupported_parameter")
        assert engine_without_probes(seen) == []


def test_a_picture_request_that_says_not_to_stream_is_made(tmp_path):
    for name, path, request, setup in (("new", GEN, _picture(stream=False), ok),
                                       ("edit", EDIT, edit_masked(stream="false"), with_alpha_mask(edit_ok))):
        assert status(observe(tmp_path / name, path, request, setup, row=False)) == 200


def test_an_edit_says_the_size_that_was_made_and_that_it_is_not_the_one_asked_for(tmp_path):
    asked = observe(tmp_path / "asked", EDIT, edit_masked(size="1024x1024"), with_alpha_mask(edit_ok), row=False)
    assert (status(asked), doc(asked)["size"]) == (200, "8x8")        # the engine answers with a picture of 8 by 8
    assert header(asked, "x-azizam-size-adjusted") == "1024x1024->8x8"
    same = observe(tmp_path / "same", EDIT, edit_masked(size="8x8"), with_alpha_mask(edit_ok), row=False)
    assert (status(same), doc(same)["size"], header(same, "x-azizam-size-adjusted")) == (200, "8x8", None)


def test_a_finished_edit_that_cannot_be_measured_keeps_the_planned_size():
    assert proxy._finished_edit_size(None, None, "640x480", b"not a picture") == ("640x480", {})


def test_a_picture_request_without_a_model_runs_the_owners_default(tmp_path):
    def setup(rig):
        ok(rig)
        _capture_scheduling(rig)
        rig.set(proxy, "model_compat_defaults", lambda: {"images": "owners-choice"})

    for name, path in (("route", GEN), ("job", JOB)):
        seen = observe(tmp_path / name, path, {"json_body": {"prompt": "a red fox"}}, setup, row=False)
        assert "owners-choice" in json.dumps(doc(seen)), doc(seen)
        assert (status(seen), failure(seen)["code"]) == (404, "model_not_found")


def test_the_picture_rows_read_the_owners_default_and_then_the_engines(monkeypatch):
    shapes = frontend_shapes.shapes
    rows = (shapes.OpenAIImagesJson.shape_id, shapes.ImageJobs.shape_id)
    set_derived(monkeypatch, "GRAPH_DEFAULT_MODEL", "engines-choice")
    monkeypatch.setattr(proxy, "model_compat_defaults", lambda: {"images": "owners-choice"})
    assert [shapes.DEFAULT_WORKFLOWS[row]() for row in rows] == ["owners-choice"] * 2
    monkeypatch.setattr(proxy, "model_compat_defaults", lambda: {})
    assert [shapes.DEFAULT_WORKFLOWS[row]() for row in rows] == ["engines-choice"] * 2


# --------------------------------------------------------------------------------------------------------------- sounds


@pytest.fixture
def sound(tmp_path):
    with GatewayRig("right-sound", tmp_path) as rig:
        _capture_scheduling(rig)
        _comfy(rig, comfy_exchanges(history=history_done("audio", "tone_00001_.wav", node="8"),
                                    views=[(_wav(), "audio/wav")], strict=False))
        rig.set(proxy, "_audio_default_workflow", lambda: "ace-music-v1-flash")
        rig.set(proxy, "AUDIO_ALIASES", {"sfx": "sa3-small-sfx", "ambient": "sa3-small-sfx"})
        yield rig


@pytest.mark.parametrize("kind", ["sfx", "ambient"])
@pytest.mark.parametrize("model", [{}, {"model": None}, {"model": " "}], ids=["absent", "null", "blank"])
def test_a_sound_without_a_model_is_made_by_the_workflow_of_its_kind(sound, kind, model):
    made = asyncio.run(sound.call("POST", SOUND, json_body={"prompt": "a door creaks", "type": kind, "duration": 4, **model}))
    assert (made.status_code, made.headers.get("x-audio-model")) == (200, "sa3-small-sfx"), made.text


@pytest.mark.parametrize("body, model", [
    ({}, "ace-music-v1-flash"), ({"type": "music"}, "ace-music-v1-flash"), ({"type": "sfx", "model": "yue2-song"}, "yue2-song")])
def test_music_and_a_named_model_are_chosen_as_before(body, model):
    assert proxy._resolve_audio_workflow(proxy._audio_model_for(body))[0] == model


def test_a_kind_of_sound_with_no_workflow_is_refused_and_not_made_as_music(sound):
    sound.set(proxy, "AUDIO_ALIASES", {})
    for path, body in ((SOUND, {"prompt": "a door creaks", "type": "sfx"}),
                       (JOBS, {"intent": "sfx.generate", "request": {"prompt": "a door creaks"}})):
        refused = asyncio.run(sound.call("POST", path, json_body=body, unordered_json=True))
        assert (refused.status_code, refused.json()["error"]["code"]) == (404, "model_not_found"), refused.text


@pytest.mark.parametrize("intent, request_body", [
    ("sfx.generate", {}), ("audio.generate", {"type": "sfx"}), ("audio.generate", {"type": "ambient"})])
def test_a_sound_job_keeps_the_model_that_was_chosen(sound, intent, request_body):
    async def drive():
        made = await sound.call("POST", JOBS, unordered_json=True, json_body={
            "intent": intent, "request": {"prompt": "a door creaks", "duration": 4, **request_body}})
        assert made.status_code == 202, made.text
        job_id = made.json()["job_id"]
        # The owner changes the defaults while the job waits: it still runs what was chosen.
        sound.set(proxy, "AUDIO_ALIASES", {"sfx": "yue2-song", "ambient": "yue2-song"})
        await proxy._run_audio_media_job(job_id)
        return media_jobs.get(job_id, audience="internal", path=media_jobs.DB_PATH)

    job = asyncio.run(drive())
    assert (job["status"], job["workflow"], job["metadata"]["model"]) == (
        "succeeded", "audio.generate.sa3-small-sfx", "sa3-small-sfx"), job


def test_the_release_names_a_workflow_for_each_kind_of_sound_but_music():
    released = yaml.safe_load((ROOT / "registry/defaults/audio.yml").read_text(encoding="utf-8"))
    assert set(proxy.audio_graph.AUDIO_TYPES[1:]) <= set(released["aliases"])


# ---------------------------------------------------------------------------------------------------------- embeddings


def _packed(*values: float) -> str:
    return base64.b64encode(struct.pack(f"<{len(values)}f", *values)).decode("ascii")


def test_base64_embeddings_are_cut_to_the_length_that_was_asked_for():
    reply = {"data": [{"embedding": _packed(3.0, 4.0, 12.0)}, {"embedding": [3.0, 4.0, 12.0]}]}
    assert proxy._apply_embedding_dimensions(reply, 2) is None
    packed, plain = (item["embedding"] for item in reply["data"])
    assert struct.unpack("<2f", base64.b64decode(packed)) == pytest.approx((0.6, 0.8))
    assert plain == [0.6, 0.8]


def test_base64_embeddings_shorter_than_the_length_asked_for_are_refused():
    refused = proxy._apply_embedding_dimensions({"data": [{"embedding": _packed(3.0, 4.0)}]}, 3)
    assert refused is not None and refused.status_code == 400
