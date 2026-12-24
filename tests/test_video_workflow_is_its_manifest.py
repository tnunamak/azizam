"""A video workflow is its manifest: no second table says its sizes, lengths, picture variant or long variant.

The first group sends each shipped workflow through the handler the job and remix routes call, and through main's frozen
handler with the rows the release used to ship, and compares the engine's bytes. The second saves a new family of
workflows through the owner API, with no code and no other setting, and reads what reaches the engine.
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import proxy
from tests.media_test_bytes import png_bytes
from tests.registry_test_helpers import deployment_config, seed_registry_from_backends
from tests.support import video_main_oracle as main_video
from tests.support.access import access_context, authenticated, everything, identity, plan_for
from tests.test_frontend_mount_reload import live  # noqa: F401 - the fixture ``client`` asks for
from tests.test_frontend_shapes import json_request
from tests.test_s7_parity_video_create import await_status, submit_job, submitted, terminal_job, world  # noqa: F401
from tests.test_workflow_override import _generation, client  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
PICTURE = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
ROUTES = ["/v1/videos", "/gateway/v1/media/jobs"]
FACTS = {"exposure": "default", "trust_tier": "stable", "resource_tier": "batch", "resource_class": "video", "tags": []}


def extension(**inputs):
    return {"extensions": {"com.azizam.workflow": inputs}}


TEXT = ("video-ltx-2.5-t2v", "video-minimax-h3-t2v")
FROM_PICTURE = ("video-ltx-2.5-i2v", "video-minimax-h3-i2v")
KEYFRAMES = ("video-ltx-2.5-keyframes", "video-minimax-h3-keyframes")
KEYFRAMES_MID = (("video-ltx-2.5-keyframes-mid", "mid_frame"), ("video-minimax-h3-keyframes-mid", "middle_frame"))
LONG = ("video-ltx-2.5-long", "video-minimax-h3-long")
CASES = [
    *((model, case) for model in TEXT for case in (
        {}, {"input_reference": PICTURE}, {"seconds": 3.2}, {"seconds": 16}, {"size": "720x1280"}, {"size": "4000x4000"},
        {"negative_prompt": ""}, {"negative_prompt": "blur"}, {"seconds": 0.1}, {"seconds": 900},
        {"shots": [{"prompt": "first", "seconds": 4}, {"prompt": "second", "seconds": 4}]})),
    *((model, {"input_reference": PICTURE, **case}) for model in FROM_PICTURE for case in (
        {}, {"image_strength": 0.4}, {"image_strength": 3}, {"image_strength": -1}, {"seconds": 16})),
    *((model, {}) for model in FROM_PICTURE),
    *((model, {"input_reference": PICTURE, **extension(last_frame=PICTURE, **more)}) for model in KEYFRAMES
      for more in ({}, {"frames": 73})),
    *((model, {"input_reference": PICTURE}) for model in KEYFRAMES),
    *((model, {"input_reference": PICTURE, "seconds": 16, **extension(last_frame=PICTURE)}) for model in KEYFRAMES),
    *((model, {"input_reference": PICTURE, **extension(last_frame=PICTURE, **{middle: PICTURE})}) for model, middle in KEYFRAMES_MID),
    *((model, case) for model in LONG for case in ({}, {"seconds": 24}, {"seconds": 24, "size": "720x1280"})),
]


def _case_id(case) -> str:
    if isinstance(case, str):
        return case.removeprefix("video-")
    return "-".join(f"{key}={value}" if isinstance(value, (int, float)) else f"{key}:{len(str(value))}"
                    for key, value in case.items()) or "plain"


@pytest.mark.parametrize("model,case", CASES, ids=_case_id)
def test_the_manifest_gives_the_engine_what_the_old_row_gave_it(world, model, case):  # noqa: F811
    assert not proxy.config["videos"].get("workflows")
    body = {"model": model, "prompt": "a lantern on dark water", "seed": 7, **case}
    caller = access_context(everything(media_metadata="none", receipt_detail="full"))

    async def answer(create):
        prompts, calls = len(world.engine.prompts), len(world.engine.calls)
        response = await create(json_request(body), caller, body_override=body)
        payload = json.loads(response.body)
        for own in ("id", "created_at", "expires_at"):
            payload.pop(own, None)
        return {"status": response.status_code, "body": payload, "adjusted": response.headers.get("x-duration-adjusted"),
                "prompts": json.dumps(list(world.engine.prompts.values())[prompts:]),
                "calls": [(method, path) for method, path, _ in world.engine.calls[calls:]]}

    async def drive():
        old = await answer(main_video.create)
        assert await answer(proxy.proxy_graph_video_create) == old
        assert (old["status"] == 200) == (old["prompts"] != "[]"), old

    asyncio.run(drive())


# ------------------------------------------------------------------------------------------- a new family, as data only


def _family() -> list[dict]:
    """Three new workflows as an owner writes them: a text one, the one it uses for a picture, and the one for long clips."""
    contracts = []
    for role, source in (("text", "ltx-2.5-t2v"), ("picture", "ltx-2.5-i2v"), ("long", "ltx-2.5-long")):
        contract = yaml.safe_load((ROOT / f"manifests/workflows/video-{source}.yml").read_text(encoding="utf-8"))
        binding = contract["bindings"]["comfyui"]
        binding["workflow"] = {"inline": json.loads((ROOT / binding["workflow"]).read_text(encoding="utf-8"))}
        contract.update(id=f"video.generate.paper-kite-{role}", display_name=f"Paper Kite {role}")
        contract["video"]["size"] = {"default": "640x384", "max": "768x448", "multiple": 64}
        if role == "long":
            contract["video"]["chain"]["segment_seconds"] = 5
        else:
            contract["video"]["length"] = {"min_seconds": 1, "max_seconds": 6}
            contract["video"]["variants"] = {"long": "video.generate.paper-kite-long"}
        if role == "text":
            contract["video"]["variants"]["image"] = "video.generate.paper-kite-picture"
        contracts.append(contract)
    return contracts


def _run_control(live, client, workflow_id, action, body):  # noqa: F811
    done = client.post(f"/admin/api/workflows/{workflow_id}/{action}", json=body,
                       headers={"If-Match": f'"os-{_generation(live)}"'})
    assert done.status_code == 200, done.text


@pytest.fixture
def saved_family(live, client):  # noqa: F811
    seed_registry_from_backends(live, deployment_config())      # a gateway with the suite's engines, and no workflow of its own
    proxy.reload_runtime_config()
    for contract in reversed(_family()):            # a variant is saved before the workflow that names it
        saved = client.post("/admin/api/workflows", json={"contract": contract, "facts": FACTS})
        assert saved.status_code == 201, saved.text
        _run_control(live, client, contract["id"], "publish", {"published": True})


@pytest.fixture
def family(saved_family, request):
    return request.getfixturevalue("world")         # the engine rig goes on top of the settings the saves published


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("asked,size,frames,segments", [
    ({}, [640, 384], 121, 0),
    ({"input_reference": PICTURE}, [640, 384], 121, 0),
    ({"seconds": 12}, [640, 384], None, 3),
    ({"size": "4000x4000"}, [768, 448], 121, 0),
], ids=["text", "picture", "long", "size"])
def test_a_new_workflow_family_runs_from_its_manifests_alone(family, route, asked, size, frames, segments):
    world = family  # noqa: F811
    body = {"model": "paper-kite-text", "prompt": "a paper kite", "seed": 7, "seconds": 5, **asked}

    async def drive():
        if route == "/v1/videos":
            made = await world.rig.call("POST", route, json_body=body)
            assert made.status_code == 200, made.text
            await submitted(world, 1)
            await await_status(world, made.json()["id"])
        else:
            made = await submit_job(world, **body)
            done = await terminal_job(world, made.json()["job_id"])
            assert done["status"] == "succeeded", done
        graph, = (prompt["prompt"] for prompt in world.engine.prompts.values())
        if segments:
            assert [graph["s0_vlat"]["inputs"][side] for side in ("width", "height")] == size
            assert sum(key.endswith("_vlat") for key in graph) == segments
        else:
            assert [graph[node]["inputs"]["value"] for node in ("20", "21")] == size
            assert graph["22"]["inputs"]["value"] == frames
            assert ("70" in graph) == ("input_reference" in body)
        assert any("a paper kite" in str(node["inputs"].get("text")) for node in graph.values())

    asyncio.run(drive())


def test_a_new_family_publishes_its_limits_and_its_long_variant(family, client):  # noqa: F811
    from gateway.workflow_openapi import ROOT_EXTENSION

    catalog = {row["id"]: row for row in client.get("/openapi.json").json()[ROOT_EXTENSION]}
    limits = catalog["video.generate.paper-kite-text"]["limits"]
    assert (limits["max_seconds"], limits["max_size"], limits["chain_workflow"]) == (6, "768x448", "paper-kite-long")
    assert (limits["segment_seconds"], limits["max_total_seconds"]) == (5, proxy._video_max_total_seconds())


# --------------------------------------------------------------------------------------------------- who may run it


async def _outcome(world, route, model, **asked):  # noqa: F811
    """What the caller gets, and whether the engine was asked for anything."""
    before = len(world.engine.calls)
    body = {"model": model, "prompt": "a paper kite", "seconds": 5, **asked}
    if route == "/v1/videos":
        made = await world.rig.call("POST", route, json_body=body)
        if made.status_code == 200:
            await await_status(world, made.json()["id"])
    else:
        made = await world.rig.call("POST", route, json_body={"intent": "video.generate", "request": body}, unordered_json=True)
        if made.status_code == 202:
            done = await terminal_job(world, made.json()["job_id"])
            return done["status"], (done.get("error") or {}).get("code"), len(world.engine.calls) > before
    return made.status_code, (made.json().get("error") or {}).get("code"), len(world.engine.calls) > before


@pytest.mark.parametrize("route", ROUTES)
def test_a_turned_off_variant_is_refused_before_the_engine(saved_family, live, client, request, route):  # noqa: F811
    _run_control(live, client, "video.generate.paper-kite-picture", "state", {"state": "disabled"})
    world = request.getfixturevalue("world")  # noqa: F811

    async def drive():
        assert await _outcome(world, route, "paper-kite-text", input_reference=PICTURE) == (409, "workflow_disabled", False)
        assert (await _outcome(world, route, "paper-kite-text"))[2]

    asyncio.run(drive())


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("listed", [("text",), ("picture",), ("text", "picture"), ("long",), ()], ids="+".join)
def test_a_plan_answers_for_a_new_workflow_as_for_a_shipped_one(family, route, listed):
    world = family  # noqa: F811
    shipped = {"text": "video.generate.ltx-2.5-t2v", "picture": "video.generate.ltx-2.5-i2v", "long": "video.generate.ltx-2.5-long"}
    owned = {role: f"video.generate.paper-kite-{role}" for role in shipped}

    async def drive():
        for asked in ({}, {"input_reference": PICTURE}, {"seconds": 12}):
            answers = []
            for model, ids in (("video-ltx-2.5-t2v", shipped), ("paper-kite-text", owned)):
                with authenticated(identity(plan_for(caps=("video",), workflows=[ids[role] for role in listed]))):
                    answers.append(await _outcome(world, route, model, **asked))
            assert answers[0] == answers[1], asked

    asyncio.run(drive())


@pytest.mark.parametrize("listed,visible", [("paper-kite-text", True), ("paper-kite-long", False)])
def test_a_plan_lists_a_new_workflow_when_it_may_run_it(family, listed, visible):
    caller = access_context(plan_for(caps=("video",), workflows=[f"video.generate.{listed}"]))
    assert proxy._category_entry_visible(caller, {"id": "paper-kite-text", "operation": "videos"}) is visible


def test_every_workflow_that_shares_a_graph_file_is_checked_for_turned_off(monkeypatch):
    """The first of two such records runs, but the caller's name does not say which was meant: one turned off refuses."""
    contract = {"intent": "video.generate", "capability": "video", "video": {}, "bindings": {"comfyui": {"workflow": "workflows/videos/paper-kite.json"}}}
    records = [SimpleNamespace(id=f"video.generate.kite-{side}", intent="video.generate",
                               contract={**contract, "id": f"video.generate.kite-{side}"},
                               manifest={**contract, "id": f"video.generate.kite-{side}"}) for side in ("a", "b")]
    monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", SimpleNamespace(records=lambda: records))
    assert "paper-kite" in proxy._video_workflow_table()
    assert proxy._video_closure_workflow_ids("paper-kite") == ("video.generate.kite-a", "video.generate.kite-b")
