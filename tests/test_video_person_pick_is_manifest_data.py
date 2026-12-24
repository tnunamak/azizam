"""A workflow that replaces a person says in its manifest which nodes pick that person; no code and no setting names them.

A small new workflow is saved through the owner API and sent on both video routes. The graph the engine gets must be the one
main's frozen handler built when the same facts were a ``videos.workflows`` row (``node_roles``, ``subject_select``).
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import subprocess

import pytest
import yaml

import proxy
from gateway import video_grid
from gateway.manifests import ContractErrors, enforce_contract
from tests.registry_test_helpers import deployment_config, seed_registry_from_backends
from tests.support import video_main_oracle as main_video
from tests.support.access import access_context, everything
from tests.test_frontend_mount_reload import live  # noqa: F401 - the fixture ``client`` asks for
from tests.test_frontend_shapes import json_request
from tests.test_s7_parity_video_create import await_status, submitted, terminal_job, world  # noqa: F401
from tests.test_video_workflow_is_its_manifest import FACTS, PICTURE, ROUTES, _run_control, extension
from tests.test_workflow_override import client  # noqa: F401

NAME = "paper-moon-swap"

GRAPH = {
    "1": {"class_type": "LoadVideo", "inputs": {"file": "clip.mp4"}},
    "2": {"class_type": "LoadImage", "inputs": {"image": "person.png"}},
    "4": {"class_type": "Video Slice", "inputs": {"video": ["1", 0], "start_time": 0.0, "duration": 1.0, "strict_duration": False}},
    "3": {"class_type": "GetVideoComponents", "inputs": {"video": ["4", 0]}},
    "20": {"class_type": "PrimitiveInt", "inputs": {"value": 64}},
    "21": {"class_type": "PrimitiveInt", "inputs": {"value": 64}},
    "22": {"class_type": "PrimitiveInt", "inputs": {"value": 5}},
    "30": {"class_type": "PrimitiveInt", "inputs": {"value": 1}},
    "5": {"class_type": "ImageScale", "inputs": {"image": ["3", 0], "upscale_method": "area", "width": ["20", 0], "height": ["21", 0], "crop": "center"}},
    "6": {"class_type": "ImageScale", "inputs": {"image": ["2", 0], "upscale_method": "area", "width": ["20", 0], "height": ["21", 0], "crop": "center"}},
    "10": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "placeholder"}},
    "15": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "paper-moon.safetensors"}},
    "11": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["15", 1], "text": ["10", 0]}},
    "16": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["15", 1], "text": "person"}},
    "17": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["15", 1], "text": "person"}},
    "18": {"class_type": "SAM3_VideoTrack", "inputs": {"images": ["5", 0], "model": ["15", 0], "detection_threshold": 0.5,
                                                       "max_objects": 4, "detect_interval": 1, "conditioning": ["16", 0]}},
    "19": {"class_type": "SAM3_Detect", "inputs": {"model": ["15", 0], "image": ["6", 0], "threshold": 0.5, "refine_iterations": 2,
                                                   "individual_masks": False, "conditioning": ["17", 0]}},
    "23": {"class_type": "SCAIL2ColoredMask", "inputs": {"driving_track_data": ["18", 0], "object_indices": "0", "sort_by": "area",
                                                         "replacement_mode": True, "ref_track_data": ["19", 0]}},
    "41": {"class_type": "ImageToMask", "inputs": {"image": ["23", 0], "channel": "red"}},
    "40": {"class_type": "ImageCompositeMasked", "inputs": {"destination": ["5", 0], "source": ["6", 0], "x": 0, "y": 0,
                                                            "resize_source": False, "mask": ["41", 0]}},
    "42": {"class_type": "VAEEncode", "inputs": {"pixels": ["40", 0], "vae": ["15", 2]}},
    "32": {"class_type": "KSampler", "inputs": {"model": ["15", 0], "seed": ["30", 0], "steps": 4, "cfg": 1.0, "sampler_name": "euler",
                                                "scheduler": "simple", "positive": ["11", 0], "negative": ["11", 0],
                                                "latent_image": ["42", 0], "denoise": 0.8}},
    "50": {"class_type": "VAEDecode", "inputs": {"samples": ["32", 0], "vae": ["15", 2]}},
    "58": {"class_type": "CreateVideo", "inputs": {"images": ["50", 0], "fps": ["3", 2]}},
    "60": {"class_type": "SaveVideo", "inputs": {"video": ["58", 0], "filename_prefix": "video/paper-moon", "format": "mp4", "codec": "auto"}},
    "70": {"class_type": "ImageFromBatch", "inputs": {"image": ["5", 0], "batch_index": 0, "length": 1}},
    "71": {"class_type": "PreviewAny", "inputs": {"source": ["18", 0]}},
}

MANIFEST = """
schema_version: 2
min_gateway_version: '0.1'
version: 0.1.0
id: video.generate.paper-moon-swap
intent: video.generate
capability: video
display_name: Paper Moon swap
purpose: Put another person into a clip
description: Replace a person in a clip with the person of a picture.
video:
  roles: {width: width, height: height, length: length, source: source_video, source_duration: clip_seconds}
  size: {default: 640x384, max: 768x448, multiple: 64}
  length: {min_seconds: 1, max_seconds: 4, default_seconds: 4}
  grid: {fps: 24, step: 4, offset: 1, max_frames: 81}
  requires: [extensions, source]
inputs:
  reference_image: {type: asset, accepts: [image/*], required: true}
  source_video: {type: asset, accepts: [video/*], required: true}
  source_subject: {type: string, default: person}
  reference_subject: {type: string, default: person}
  subject_index: {type: string, default: "0"}
  reference_fit: {type: boolean, default: true}
  source_point_x: {type: number, minimum: 0, maximum: 1}
  source_point_y: {type: number, minimum: 0, maximum: 1}
  prompt: {type: string, required: true}
  width: {type: integer, minimum: 64, maximum: 768}
  height: {type: integer, minimum: 64, maximum: 448}
  length: {type: integer, minimum: 5, maximum: 81}
  clip_seconds: {type: number, minimum: 0, maximum: 10}
  seed: {type: integer, minimum: 0, generate: {generator: random_integer, minimum: 0, maximum: 4294967295}}
outputs:
  video: {media_type: video/mp4}
bindings:
  comfyui:
    selectors:
      video: {node: '60', key: images, from: output_dir, decode: none, take: first}
    edge_only_inputs: [reference_fit, source_point_x, source_point_y]
    graph_roles:
      subject:
        first_frame_node: '70'
        track_node: '18'
        color_mask_node: '23'
        probe_node: '71'
        point_detect_node: '72'
        sam_model_node: '15'
        reference_raw_node: '2'
        reference_text_node: '17'
        reference_detect_node: '19'
        reference_cropped_node: '6'
        fit_canvas_node: '108'
    map:
      reference_image: [{node: '2', input: image}]
      source_video: [{node: '1', input: file}]
      source_subject: [{node: '16', input: text}]
      reference_subject: [{node: '17', input: text}]
      subject_index: [{node: '23', input: object_indices}]
      prompt: [{node: '10', input: value}]
      width: [{node: '20', input: value}]
      height: [{node: '21', input: value}]
      length: [{node: '22', input: value}]
      clip_seconds: [{node: '4', input: duration}]
      seed: [{node: '30', input: value}]
"""


def contract() -> dict:
    document = yaml.safe_load(MANIFEST)
    document["bindings"]["comfyui"]["workflow"] = {"inline": copy.deepcopy(GRAPH)}
    return document


def subject(document: dict) -> dict:
    return document["bindings"]["comfyui"]["graph_roles"]["subject"]


def old_row(folder) -> dict:
    """The same facts as an owner wrote them for main: a graph file, its node roles and its limits."""
    (folder / "graph.json").write_text(json.dumps(GRAPH), encoding="utf-8")
    (folder / "manifest.yml").write_text(yaml.safe_dump(contract()), encoding="utf-8")
    return {
        "file": str(folder / "graph.json"), "manifest": str(folder / "manifest.yml"), "subject_select": True,
        "requires_extensions": True, "source_video_input": "source_video", "frame_rate": 24,
        "min_seconds": 1, "max_seconds": 4, "default_seconds": 4, "default_size": "640x384", "max_size": "768x448",
        "size_multiple": 64, "length_step": 4, "length_offset": 1, "max_length": 81,
        "node_roles": {**subject(contract()), "prompt_node": "10", "prompt_field": "value", "size_node": ["20", "21"],
                       "length_nodes": ["22"], "duration_node": "4", "seed_nodes": ["30"], "save_node": "60"},
    }


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> str:
    """Two seconds at 24 frames a second."""
    path = tmp_path_factory.mktemp("clip") / "source.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=2:r=24",
                    "-c:v", "libx264", "-threads", "1", str(path)], check=True)
    return "data:video/mp4;base64," + base64.b64encode(path.read_bytes()).decode()


@pytest.fixture
def saved(live, client, request):  # noqa: F811
    seed_registry_from_backends(live, deployment_config())
    proxy.reload_runtime_config()
    answer = client.post("/admin/api/workflows", json={"contract": contract(), "facts": FACTS})
    assert answer.status_code == 201, answer.text
    _run_control(live, client, f"video.generate.{NAME}", "publish", {"published": True})
    return request.getfixturevalue("world")          # the engine rig goes on top of the settings the save published


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("pick", [
    {},
    {"source_point_x": 0.4, "source_point_y": 0.6},
    {"subject_index": "1", "source_subject": "a person in blue"},
    {"reference_fit": False},
], ids=["largest", "point", "second", "no-fit"])
def test_a_saved_workflow_picks_the_person_its_manifest_says_how_to_pick(saved, tmp_path, clip, route, pick):
    saved.rig.set(proxy, "_WORKFLOW_JOB_SPOOL", None)
    body = {"model": NAME, "prompt": "a paper moon", "seed": 7,
            **extension(reference_image=PICTURE, source_video=clip, **pick)}
    caller = access_context(everything(media_metadata="none", receipt_detail="full"))

    async def drive():
        old = await main_video.create(json_request(body), caller, body_override=body, rows={NAME: old_row(tmp_path)})
        assert old.status_code == 200, old.body
        if route == "/v1/videos":
            made = await saved.rig.call("POST", route, json_body=body)
            assert made.status_code == 200, made.text
            await submitted(saved, 2)
            await await_status(saved, made.json()["id"])
        else:
            made = await saved.rig.call("POST", route, json_body={"intent": "video.generate", "request": body}, unordered_json=True)
            assert made.status_code == 202, made.text
            done = await terminal_job(saved, made.json()["job_id"])
            assert done["status"] == "succeeded", done

    asyncio.run(drive())
    before, graph = (sent["prompt"] for sent in saved.engine.prompts.values())
    assert graph == before

    # And not only equal: 48 frames of source give 45 on the 4k+1 grid, read with half a frame of slack.
    assert [graph[node]["inputs"]["value"] for node in ("20", "21", "22")] == [640, 384, 45]
    assert graph["4"]["inputs"]["duration"] == 1.8958
    track, index = graph["18"]["inputs"], pick.get("subject_index", "0")
    if "source_point_x" in pick:
        assert json.loads(graph["72"]["inputs"]["positive_coords"]) == [{"x": 256, "y": 230}]
        assert (track["initial_mask"], track["max_objects"], "conditioning" in track) == (["72", 0], 1, False)
    else:
        assert "72" not in graph and "initial_mask" not in track
        assert graph["16"]["inputs"]["text"] == pick.get("source_subject", "person")
    assert graph["23"]["inputs"]["object_indices"] == index
    fitted = pick.get("reference_fit", True)
    assert ("108" in graph) is fitted
    assert graph["40"]["inputs"]["source"] == graph["19"]["inputs"]["image"] == (["108", 0] if fitted else ["6", 0])
    if fitted:
        assert graph["95"]["inputs"]["object_indices"] == index


@pytest.mark.parametrize("break_it,told", [
    (lambda document: subject(document).pop("probe_node"), "needs the node roles ['probe_node']"),
    (lambda document: subject(document).update(track_node="999"), "['track_node'] name no node of the graph"),
    (lambda document: subject(document).update(fit_canvas_node="60"), "['fit_canvas_node'] name one that exists"),
    (lambda document: subject(document).update(probe="71"), "unknown key ['probe']"),
    (lambda document: document["bindings"]["comfyui"]["map"].pop("width"), "needs a width and a height input"),
], ids=["missing", "no-such-node", "node-taken", "unknown", "size-unbound"])
def test_a_manifest_that_cannot_pick_a_person_is_refused_when_it_is_saved(break_it, told):
    document = contract()
    enforce_contract(document)
    assert video_grid.video_facts(document).select_subject is True
    break_it(document)
    with pytest.raises(ContractErrors) as refused:
        enforce_contract(document)
    assert any(error.code == "graph_roles_invalid" and told in error.message for error in refused.value.errors), refused.value.errors


def test_a_workflow_saved_with_the_old_switch_still_loads_and_picks_nobody():
    """The switch alone names no nodes, so it picks nobody; a release must not lose the workflow over it."""
    document = contract()
    document["video"]["select_subject"] = True
    del document["bindings"]["comfyui"]["graph_roles"]
    enforce_contract(document)
    assert video_grid.video_facts(document).select_subject is False
