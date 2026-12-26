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
from gateway import admin_store
from gateway.frontend_shapes.media_job import JOB_FAILURE_COPY
from tests.media_test_bytes import png_bytes
from tests.registry_test_helpers import deployment_config, seed_registry_from_backends
from tests.support import video_main_oracle as main_video
from tests.support.access import access_context, authenticated, everything, identity, plan_for
from tests.support.config_snapshot import publish_section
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
        {}, {"input_reference": PICTURE}, {"seconds": 3.2}, {"seconds": 16}, {"size": "600x700"}, {"size": "4000x4000"},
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
    *((model, case) for model in LONG for case in ({}, {"seconds": 24}, {"seconds": 24, "size": "600x700"})),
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

    async def answer(create, body=body):
        prompts, calls = len(world.engine.prompts), len(world.engine.calls)
        response = await create(json_request(body), caller, body_override=body)
        payload = json.loads(response.body)
        for own in ("id", "created_at", "expires_at"):
            payload.pop(own, None)
        return {"status": response.status_code, "body": payload, "adjusted": response.headers.get("x-duration-adjusted"),
                "prompts": json.dumps(list(world.engine.prompts.values())[prompts:]),
                "calls": [(method, path) for method, path, _ in world.engine.calls[calls:]]}

    async def drive():
        new = await answer(proxy.proxy_graph_video_create)
        # The old route cut each side of a size alone; it is asked for the size that keeps the shape.
        old = await answer(main_video.create, {**body, "size": new["body"]["size"]} if "size" in case else body)
        assert new == old
        assert (old["status"] == 200) == (old["prompts"] != "[]"), old

    asyncio.run(drive())


@pytest.mark.parametrize("model,extra", [
    ("video-ltx-2.5-t2v", {}),
    ("video-ltx-2.5-i2v", {"input_reference": PICTURE}),
])
def test_an_upright_request_reaches_the_engine_in_the_turned_size(world, model, extra):  # noqa: F811
    body = {"model": model, "prompt": "a paper kite", "size": "720x1280", "seconds": 3, "seed": 7, **extra}
    caller = access_context(everything(media_metadata="none", receipt_detail="full"))

    async def drive():
        made = await proxy.proxy_graph_video_create(json_request(body), caller, body_override=body)
        assert made.status_code == 200, made.body
        assert json.loads(made.body)["size"] == "704x1280"
        graph, = (prompt["prompt"] for prompt in world.engine.prompts.values())
        assert [graph[node]["inputs"]["value"] for node in ("20", "21")] == [704, 1280]

    asyncio.run(drive())


# ------------------------------------------------------------------------------------------- a new family, as data only


def _family(chain=None) -> list[dict]:
    """Three new workflows as an owner writes them: a text one, the one it uses for a picture, and the one for long clips.
    ``chain`` replaces what the last one says about joining segments."""
    contracts = []
    for role, source in (("text", "ltx-2.5-t2v"), ("picture", "ltx-2.5-i2v"), ("long", "ltx-2.5-long")):
        contract = yaml.safe_load((ROOT / f"manifests/workflows/video-{source}.yml").read_text(encoding="utf-8"))
        binding = contract["bindings"]["comfyui"]
        binding["workflow"] = {"inline": json.loads((ROOT / binding["workflow"]).read_text(encoding="utf-8"))}
        contract.update(id=f"video.generate.paper-kite-{role}", display_name=f"Paper Kite {role}")
        contract["video"]["size"] = {"default": "640x384", "max": "768x448", "multiple": 64}
        if role == "long":
            contract["video"]["chain"] = chain or {**contract["video"]["chain"], "segment_seconds": 5}
        else:
            # The unrelated synthetic family retains its pre-turn input constraints.
            contract["inputs"]["height"]["maximum"] = 704
            for side in ("width", "height"):
                contract["inputs"][side].pop("default", None)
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
def saved_family(live, client, request):  # noqa: F811
    seed_registry_from_backends(live, deployment_config())      # a gateway with the suite's engines, and no workflow of its own
    proxy.reload_runtime_config()
    for contract in reversed(_family(getattr(request, "param", None))):     # a variant is saved before the workflow that names it
        saved = client.post("/admin/api/workflows", json={"contract": contract, "facts": FACTS})
        assert saved.status_code == 201, saved.text
        _run_control(live, client, contract["id"], "publish", {"published": True})


@pytest.fixture
def family(saved_family, request):
    made = request.getfixturevalue("world")         # the engine rig goes on top of the settings the saves published
    made.rig.set(proxy, "_WORKFLOW_JOB_SPOOL", None)
    return made


@pytest.fixture(scope="module")
def published_family_document():
    # Immutable JSON of the synthetic workflow rows only, not services, a
    # database, client, rig, or runtime snapshot. Each xdist worker owns its cache.
    return {}


@pytest.fixture
def ordinary_family(live, client, request, published_family_document):  # noqa: F811
    """Reuse the result of the common owner setup, not the behavior being tested.

    The first ordinary case executes the real save/publish sequence (including
    every setup assertion). Later cases replay its persisted registry document
    into their own freshly seeded test store and reload it once. The other cases keep
    the original fixture, in particular the permission, disabled-variant and
    legacy-chain cases. Every case still has a fresh engine, job spool, client,
    config snapshot and database.
    """
    if "json" not in published_family_document:
        request.getfixturevalue("saved_family")
        stored = admin_store.get_service_registry_json_with_generation(path=live)
        assert stored is not None
        workflows = json.loads(stored["value_json"])["workflows"]
        family_ids = [f"video.generate.paper-kite-{role}" for role in ("text", "picture", "long")]
        published_family_document["json"] = json.dumps({name: workflows[name] for name in family_ids})
    else:
        # Seed this case normally, including its own services; re-use only
        # the three synthetic workflows, not other registry or database state.
        seed_registry_from_backends(live, deployment_config())
        current = admin_store.get_service_registry_json_with_generation(path=live)
        assert current is not None
        registry = json.loads(current["value_json"])
        workflows = json.loads(published_family_document["json"])
        registry["workflows"] = {**registry.get("workflows", {}), **workflows}
        admin_store.write_service_registry(
            registry, path=live, updated_by="test",
            expected_generation=current["operator_settings_generation"],
            stored_form=True,
        )
        replayed = admin_store.get_service_registry_json_with_generation(path=live)
        assert replayed is not None
        persisted = json.loads(replayed["value_json"])["workflows"]
        assert {name: persisted[name] for name in workflows} == workflows
        proxy.reload_runtime_config()
    made = request.getfixturevalue("world")
    made.rig.set(proxy, "_WORKFLOW_JOB_SPOOL", None)
    return made


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("asked,size,frames,segments", [
    ({}, [640, 384], 121, 0),
    ({"input_reference": PICTURE}, [640, 384], 121, 0),
    ({"seconds": 12}, [640, 384], None, 3),
    ({"size": "4000x4000"}, [448, 448], 121, 0),
], ids=["text", "picture", "long", "size"])
def test_a_new_workflow_family_runs_from_its_manifests_alone(ordinary_family, route, asked, size, frames, segments):
    world = ordinary_family  # noqa: F811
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


def test_a_new_family_publishes_its_limits_and_its_long_variant(ordinary_family, client):  # noqa: F811
    from gateway.workflow_openapi import ROOT_EXTENSION

    catalog = {row["id"]: row for row in client.get("/openapi.json").json()[ROOT_EXTENSION]}
    limits = catalog["video.generate.paper-kite-text"]["limits"]
    assert (limits["max_seconds"], limits["max_size"], limits["chain_workflow"]) == (6, "768x448", "paper-kite-long")
    assert (limits["segment_seconds"], limits["max_total_seconds"]) == (5, proxy._video_max_total_seconds())


# ------------------------------------------------------------------------------------------------- the limits of its owner


def _limit(world, **rows):  # noqa: F811
    """The rows an owner wrote in the video settings, by the name of a workflow."""
    publish_section(world.rig.monkeypatch, "videos", {
        **proxy.config["videos"], "workflows": {name: {"file": "paper-kite.json", **row} for name, row in rows.items()}})


async def _graph(world, route, **asked) -> dict:  # noqa: F811
    """The graph that reached the engine for one request."""
    before = len(world.engine.prompts)
    assert (await _outcome(world, route, "paper-kite-text", **asked))[0] in (200, "succeeded")
    return list(world.engine.prompts.values())[before]["prompt"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("row,asked,size,frames", [
    ({"max_seconds": 3}, {"seconds": 3}, [640, 384], 73),
    ({"max_seconds": 3}, {"seconds": 5}, [640, 384], None),             # beyond it now, so the long variant runs
    ({"max_seconds": 3}, {"seconds": None}, [640, 384], 73),
    ({"default_seconds": 2}, {"seconds": None}, [640, 384], 49),
    ({"max_size": "512x320"}, {"size": "4000x4000"}, [320, 320], 121),
    ({"default_size": "512x320"}, {}, [512, 320], 121),
    ({"max_seconds": 10}, {"seconds": 10}, [640, 384], 241),            # more than the manifest's 6
    ({"max_seconds": 900}, {"seconds": 12}, [640, 384], None),          # more than the length input takes
    ({"max_size": "9000x9000"}, {"size": "9000x9000"}, [704, 704], 121),
], ids=["shorter", "shorter-long", "shorter-default", "default-seconds", "smaller", "default-size", "longer", "beyond", "beyond-size"])
def test_the_limit_an_owner_sets_wins_on_both_routes(ordinary_family, route, row, asked, size, frames):
    family = ordinary_family

    async def drive():
        _limit(family, **{"paper-kite-text": row})
        graph = await _graph(family, route, **asked)
        if frames is None:
            assert [graph["s0_vlat"]["inputs"][side] for side in ("width", "height")] == size
        else:
            assert [graph[node]["inputs"]["value"] for node in ("20", "21", "22")] == [*size, frames]

    asyncio.run(drive())


@pytest.mark.parametrize("name", ["paper-kite-text", "video-paper-kite-text", "video.generate.paper-kite-text"])
def test_the_limits_an_owner_sets_are_the_published_ones(ordinary_family, client, name):  # noqa: F811
    from gateway.workflow_openapi import ROOT_EXTENSION

    _limit(ordinary_family, **{name: {"max_seconds": 900, "max_size": "512x320", "node_roles": {"prompt_node": "9"}}})
    limits, = (row["limits"] for row in client.get("/openapi.json").json()[ROOT_EXTENSION] if row["id"] == "video.generate.paper-kite-text")
    assert (limits["max_size"], limits["chain_workflow"]) == ("512x320", "paper-kite-long")
    assert limits["max_seconds"] == 10.04                               # 241 frames, the most the length input takes, at 24 a second


def test_settings_say_which_part_of_a_row_does_not_count():
    from gateway import config_layers, config_rules

    section = config_rules.config_home().sections["videos"]
    contract, = (contract for contract in _family() if contract["id"].endswith("text"))
    rows = {"paper-kite-text": {"file": "a.json", "max_seconds": 900, "size_multiple": 8, "max_size": "512x320"},
            "paper-ghost": {"file": "a.json", "max_seconds": 4}}
    stored = [config_layers.Override(f"/workflows/{name}", config_layers.OP_SET, row) for name, row in rows.items()]
    built = config_layers.build_section(section, stored, {"registry": {"workflows": {contract["id"]: {"manifest": contract}}}})
    assert built.rejected == () and set(built.effective["workflows"]) == set(rows)
    told = {(problem.code, problem.pointer): problem.message for problem in built.problems}
    decided = " ".join(problem.message for problem in built.problems if problem.code == "workflow_decides")
    assert {problem.severity for problem in built.problems} == {config_layers.DANGLING}
    assert len(built.problems) == 3 and set(told) == {("workflow_decides", "/workflows/paper-kite-text"),
                                                      ("workflow_gone", "/workflows/paper-ghost")}
    assert "max_seconds is 900 here, but 10.04 counts" in decided
    assert "size_multiple is 8 here, but 64 counts" in decided
    assert "under Workflows" in told["workflow_gone", "/workflows/paper-ghost"]


@pytest.mark.parametrize("route", ROUTES)
def test_a_row_that_belongs_to_no_workflow_runs_nothing(family, route):
    _limit(family, **{"paper-ghost": {"max_seconds": 4}})
    refused = {"/v1/videos": (404, "model_not_found", False)}.get(route, ("failed", JOB_FAILURE_COPY["invalid_input"][1], False))
    assert asyncio.run(_outcome(family, route, "paper-ghost", seconds=3)) == refused


@pytest.mark.parametrize("saved_family", [True], indirect=True)
@pytest.mark.parametrize("route", ROUTES)
def test_a_long_workflow_saved_in_the_older_form_loads_and_runs_once_its_row_names_a_template(family, route):
    """``chain: true`` names no template. It spoils nothing: the short clips run, and a long one says it cannot."""
    words = {"paper-kite-text": "This model cannot render shots or clips longer than 6 s",
             "paper-kite-long": "This model makes one clip from several segments, but its manifest does not name the template that joins them"}
    template = yaml.safe_load((ROOT / "manifests/workflows/video-ltx-2.5-long.yml").read_text(encoding="utf-8"))["video"]["chain"]["template"]

    async def drive():
        assert (await _graph(family, route, seconds=5))["22"]["inputs"]["value"] == 121
        for model, message in words.items():
            refused = (400, "long_video_not_supported", False) if route == "/v1/videos" else ("failed", message, False)
            assert await _outcome(family, route, model, seconds=12) == refused, model
        _limit(family, **{"paper-kite-long": {"builder": template}})
        assert "s0_vlat" in await _graph(family, route, seconds=12)

    asyncio.run(drive())


# --------------------------------------------------------------------------------------------------- who may run it


async def _outcome(world, route, model, **asked):  # noqa: F811
    """What the caller gets, and whether the engine was asked for anything."""
    before = len(world.engine.calls)
    body = {"model": model, "prompt": "a paper kite", "seconds": 5, **asked}
    body = {key: value for key, value in body.items() if value is not None}
    if route == "/v1/videos":
        made = await world.rig.call("POST", route, json_body=body)
        if made.status_code == 200:
            await await_status(world, made.json()["id"])
    else:
        made = await world.rig.call("POST", route, json_body={"intent": "video.generate", "request": body}, unordered_json=True)
        if made.status_code == 202:
            done = await terminal_job(world, made.json()["job_id"])
            return done["status"], done.get("error"), len(world.engine.calls) > before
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
