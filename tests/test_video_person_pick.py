"""A workflow that says it can pick a person, and names no nodes to do it with, refuses the pick on every route.

The route finds and follows the person outside the workflow's own graph. Without the nodes it cannot, and a video with the
wrong person replaced looks like an answer. A request that picks nobody runs the workflow's own graph. The workflow that
answers is the one that runs: a long clip can run on another one than the request names.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import proxy
from gateway import adapter_choices
from gateway.capabilities import Capability
from gateway.workflows_catalog import create_workflows_catalog_router
from tests.registry_test_helpers import deployment_config, seed_registry_from_backends
from tests.support.config_snapshot import publish_section
from tests.test_frontend_mount_reload import live  # noqa: F401 - the fixture ``client`` asks for
from tests.test_s7_parity_video_create import await_status, submitted, terminal_job, world  # noqa: F401
from tests.test_video_workflow_is_its_manifest import FACTS, PICTURE, ROUTES, _family, _run_control, extension
from tests.test_workflow_override import client  # noqa: F401

NAME = "paper-moon-swap"
WORKFLOW_ID = f"video.generate.{NAME}"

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
  roles: {width: width, height: height, length: length, source: source_video}
  size: {default: 640x384, max: 768x448, multiple: 64}
  length: {min_seconds: 1, max_seconds: 4, default_seconds: 4}
  grid: {fps: 24, step: 4, offset: 1, max_frames: 81}
  requires: [extensions, source]
  select_subject: true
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
  seed: {type: integer, minimum: 0, generate: {generator: random_integer, minimum: 0, maximum: 4294967295}}
outputs:
  video: {media_type: video/mp4}
bindings:
  comfyui:
    selectors:
      video: {node: '60', key: images, from: output_dir, decode: none, take: first}
    edge_only_inputs: [reference_fit, source_point_x, source_point_y]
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
      seed: [{node: '30', input: value}]
"""


# The nodes of GRAPH that pick a person, as the fit and the point need them.
NODES = {
    "first_frame_node": "70", "track_node": "18", "color_mask_node": "23", "probe_node": "71", "point_detect_node": "72",
    "sam_model_node": "15", "reference_raw_node": "2", "reference_text_node": "17", "reference_detect_node": "19",
    "reference_cropped_node": "6", "fit_canvas_node": "108",
}


def contract() -> dict:
    """The switch is on and nothing names the nodes."""
    document = yaml.safe_load(MANIFEST)
    document["bindings"]["comfyui"]["workflow"] = {"inline": copy.deepcopy(GRAPH)}
    return document


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> str:
    """Two seconds at 24 frames a second."""
    path = tmp_path_factory.mktemp("clip") / "source.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=2:r=24",
                    "-c:v", "libx264", "-threads", "1", str(path)], check=True)
    return "data:video/mp4;base64," + base64.b64encode(path.read_bytes()).decode()


def save(live, client, *documents):  # noqa: F811
    seed_registry_from_backends(live, deployment_config())
    proxy.reload_runtime_config()
    for document in documents:
        answer = client.post("/admin/api/workflows", json={"contract": document, "facts": FACTS})
        assert answer.status_code == 201, answer.text
        _run_control(live, client, document["id"], "publish", {"published": True})


@pytest.fixture
def unnamed(live, client, request):  # noqa: F811
    save(live, client, contract())
    made = request.getfixturevalue("world")          # the engine rig goes on top of the settings the save published
    made.rig.set(proxy, "_WORKFLOW_JOB_SPOOL", None)
    return made


def name_the_nodes(world, **more):  # noqa: F811
    row = {"subject_select": True, "node_roles": {**NODES, "size_node": ["20", "21"]}, **more}
    publish_section(world.rig.monkeypatch, "videos", {**(proxy.config.get("videos") or {}), "workflows": {NAME: row}})


def request_body(clip, **pick) -> dict:
    return {"model": NAME, "prompt": "a paper moon", "seed": 7, **extension(reference_image=PICTURE, source_video=clip, **pick)}


async def send(world, route, body):  # noqa: F811
    sent = body if route == "/v1/videos" else {"intent": "video.generate", "request": body}
    return await world.rig.call("POST", route, json_body=sent, unordered_json=True)


async def graph_of(world, route, body) -> dict:  # noqa: F811
    """The graph the engine got for a request that must succeed."""
    before = len(world.engine.prompts)
    made = await send(world, route, body)
    if route == "/v1/videos":
        assert made.status_code == 200, made.text
        await submitted(world, before + 1)
        await await_status(world, made.json()["id"])
    else:
        assert made.status_code == 202, made.text
        done = await terminal_job(world, made.json()["job_id"])
        assert done["status"] == "succeeded", done
    return list(world.engine.prompts.values())[before]["prompt"]


def page_inputs(monkeypatch) -> dict[str, dict]:
    """The inputs the Try page reads for the saved workflow, by name."""
    offered = [Capability(intent="video.generate", backend="comfyui", workflow=WORKFLOW_ID)]
    for name, value in {
        "_oidc_session_from_request": lambda *_a, **_k: SimpleNamespace(subject="person"),
        "build_user_portal_snapshot": lambda *_a, **_k: {"authenticated": True, "apps": []},
        "_session_catalog_auth_contexts": lambda *_a, **_k: [object()],
        "_gateway_capabilities_for_auth_context": lambda *_a, **_k: offered,
        "build_user_activity_snapshot": lambda *_a, **_k: {"receipts": []},
        "_capabilities_availability_evidence": AsyncMock(return_value={}),
    }.items():
        monkeypatch.setattr(proxy, name, value)
    monkeypatch.setattr(adapter_choices, "default_list_files", lambda origin, node_type, input_name: [])
    app = FastAPI()
    app.include_router(create_workflows_catalog_router(proxy._user_workflows_catalog_payload))
    answer = TestClient(app).get("/me/api/workflows")
    assert answer.status_code == 200, answer.text
    row, = answer.json()["workflows"]
    return {item["name"]: item for item in row["inputs"]}


PERSON = ("subject_index", "source_point_x", "source_point_y", "reference_fit")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("pick,param", [
    ({"source_point_x": 0.4, "source_point_y": 0.6}, "source_point_x"),
    ({"source_point_y": 0.6}, "source_point_y"),
    ({"subject_index": "1"}, "subject_index"),
], ids=["point", "half-a-point", "second"])
@pytest.mark.parametrize("spelling", ["extensions", "inputs"])
def test_a_pick_the_workflow_cannot_carry_out_is_refused_before_the_engine(unnamed, clip, route, pick, param, spelling):
    body = request_body(clip, **pick)
    if spelling == "inputs":
        body["inputs"] = body.pop("extensions")["com.azizam.workflow"]
    before = len(unnamed.engine.calls)
    answer = asyncio.run(send(unnamed, route, body))
    assert answer.status_code == 400, answer.text
    error = answer.json()["error"]
    assert (error["code"], error["param"]) == ("invalid_workflow_extension", f"extensions.com.azizam.workflow.{param}")
    assert error["message"].startswith("This workflow cannot pick a person") and "ask the owner" in error["message"]
    assert unnamed.engine.calls[before:] == []


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("asked", [{}, {"subject_index": "0", "reference_fit": True}], ids=["nothing", "the-defaults"])
def test_a_request_that_picks_nobody_runs_the_workflows_own_graph(unnamed, clip, route, asked):
    graph = asyncio.run(graph_of(unnamed, route, request_body(clip, **asked)))
    assert graph.keys() == GRAPH.keys()
    assert {node: spec["class_type"] for node, spec in graph.items()} == {node: spec["class_type"] for node, spec in GRAPH.items()}
    assert graph["23"]["inputs"] == GRAPH["23"]["inputs"] and graph["40"]["inputs"] == GRAPH["40"]["inputs"]


def test_the_page_offers_the_person_pick_only_when_the_workflow_can_do_it(unnamed, monkeypatch):
    rows = page_inputs(monkeypatch)
    assert {name: rows[name]["accepted"] for name in PERSON} == dict.fromkeys(PERSON, False)
    assert rows["reference_image"]["accepted"] and rows["source_subject"]["accepted"]
    name_the_nodes(unnamed)
    rows = page_inputs(monkeypatch)
    assert {name: rows[name]["accepted"] for name in PERSON} == dict.fromkeys(PERSON, True)


@pytest.mark.parametrize("pick", [{}, {"source_point_x": 0.4, "source_point_y": 0.6}, {"subject_index": "1"}],
                         ids=["largest", "point", "second"])
def test_both_routes_pick_the_person_once_the_owner_names_the_nodes(unnamed, clip, pick):
    name_the_nodes(unnamed)

    async def drive():
        return [await graph_of(unnamed, route, request_body(clip, **pick)) for route in ROUTES]

    direct, job = asyncio.run(drive())
    assert direct == job
    assert direct["40"]["inputs"]["source"] == ["108", 0]                     # the reference is fitted to the person
    assert direct["23"]["inputs"]["object_indices"] == pick.get("subject_index", "0")
    assert ("72" in direct) is ("source_point_x" in pick)


# ------------------------------------------------------------------------------------------- the workflow that really runs


def with_long(document) -> list[dict]:
    """The workflow with a long variant, which joins segments, and that variant first: it is saved before the one that names it."""
    long = _family()[-1]
    document["video"]["variants"] = {"long": long["id"]}
    return [long, document]


@pytest.fixture
def named_with_long(live, client, request):  # noqa: F811
    """A workflow that can pick a person, and whose long clips run on one that cannot."""
    save(live, client, *with_long(contract()))
    made = request.getfixturevalue("world")
    made.rig.set(proxy, "_WORKFLOW_JOB_SPOOL", None)
    name_the_nodes(made, chain_workflow="paper-kite-long", max_seconds=4)
    return made


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("pick,param", [({"source_point_x": 0.4, "source_point_y": 0.6}, "source_point_x"),
                                        ({"subject_index": "1"}, "subject_index")], ids=["point", "second"])
@pytest.mark.parametrize("asked", [{"seconds": 12}, {"shots": [{"prompt": "a", "seconds": 4}, {"prompt": "b", "seconds": 4}]}],
                         ids=["long", "shots"])
def test_a_pick_is_refused_when_the_long_variant_that_runs_cannot_carry_it_out(named_with_long, clip, route, pick, param, asked):
    world = named_with_long  # noqa: F811

    async def drive():
        before = len(world.engine.calls)
        answer = await send(world, route, {**request_body(clip, **pick), **asked})
        assert answer.status_code == 400, answer.text                      # on the job route too: no job was made
        error = answer.json()["error"]
        assert (error["code"], error["param"]) == ("invalid_workflow_extension", f"extensions.com.azizam.workflow.{param}")
        assert error["message"].startswith("This workflow cannot pick a person in a clip that is joined from segments")
        assert world.engine.calls[before:] == []
        # The same pick in a short clip runs, so it is the variant that was asked.
        assert "108" in await graph_of(world, route, request_body(clip, **pick))

    asyncio.run(drive())


# ------------------------------------------------------------------------------------------- the general run route


async def run_by_id(world, clip, **pick):  # noqa: F811
    def file(name, uri):
        head, data = uri.split(",", 1)
        return name, base64.b64decode(data), head.removeprefix("data:").removesuffix(";base64")

    inputs = {"prompt": "a paper moon", "seed": 7, "width": 640, "height": 384, "length": 45, **pick}
    return await world.rig.call(
        "POST", f"/gateway/v1/workflows/{WORKFLOW_ID}/run", data={"inputs": json.dumps(inputs)}, unordered_json=True,
        files={"reference_image": file("person.png", PICTURE), "source_video": file("clip.mp4", clip)})


@pytest.mark.parametrize("pick,param", [({"subject_index": "1"}, "subject_index"),
                                        ({"source_point_x": 0.4, "source_point_y": 0.6}, "source_point_x")], ids=["second", "point"])
def test_the_general_run_route_refuses_the_pick_with_the_same_sentence(unnamed, clip, pick, param):
    async def drive():
        before = len(unnamed.engine.calls)
        answer = await run_by_id(unnamed, clip, **pick)
        assert answer.status_code == 422, answer.text                       # this route's status for an input it refuses
        error = answer.json()["error"]
        assert error["code"] == "invalid_inputs" and [row["path"] for row in error["problems"]] == [f"/inputs/{param}"]
        assert unnamed.engine.calls[before:] == []
        video = await send(unnamed, "/v1/videos", request_body(clip, **pick))
        assert error["message"] == video.json()["error"]["message"]

    asyncio.run(drive())


@pytest.mark.parametrize("named,pick", [(False, {}), (False, {"subject_index": "0"}), (True, {"subject_index": "1"})],
                         ids=["nobody", "the-default", "named"])
def test_the_general_run_route_runs_every_other_request(unnamed, clip, named, pick):
    if named:
        name_the_nodes(unnamed)

    async def drive():
        before = len(unnamed.engine.prompts)
        made = await run_by_id(unnamed, clip, **pick)
        assert made.status_code == 202, made.text
        done = await terminal_job(unnamed, made.json()["job_id"])
        assert done["status"] == "succeeded", done
        graph = list(unnamed.engine.prompts.values())[before]["prompt"]
        assert graph["23"]["inputs"]["object_indices"] == pick.get("subject_index", "0")

    asyncio.run(drive())
