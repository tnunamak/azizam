"""A workflow that replaces a person says in its manifest which nodes pick that person; no code and no setting names them.

A small new workflow is saved through the owner API and sent on both video routes. The graph the engine gets must be the one
main's frozen handler built when the same facts were a ``videos.workflows`` row (``node_roles``, ``subject_select``).
"""
from __future__ import annotations

import asyncio
import json

import pytest
import yaml

import proxy
from gateway import video_grid, video_subject
from gateway.manifests import ContractErrors, enforce_contract
from tests.support import video_main_oracle as main_video
from tests.support.access import access_context, everything
from tests.support.saved_workflows import save_once
from tests.test_frontend_mount_reload import live  # noqa: F401 - the fixture ``client`` asks for
from tests.test_frontend_shapes import json_request
from tests.test_s7_parity_video_create import await_status, submitted, terminal_job, world  # noqa: F401
from tests.test_video_person_pick import (  # noqa: F401
    GRAPH, NAME, PERSON, clip, graph_of, object_index_of, page_inputs, request_body, save, send,
)
from tests.test_video_person_pick import contract as unnamed_contract
from tests.test_video_workflow_is_its_manifest import PICTURE, ROUTES, _family, extension
from tests.test_workflow_override import client  # noqa: F401

NODES = {
    "first_frame_node": "70", "track_node": "18", "color_mask_node": "23", "probe_node": "71", "point_detect_node": "72",
    "sam_model_node": "15", "reference_raw_node": "2", "reference_text_node": "17", "reference_detect_node": "19",
    "reference_cropped_node": "6", "fit_canvas_node": "108",
}


def contract() -> dict:
    """The workflow of the refusal tests with its nodes named, without the older switch, and with a bound clip length."""
    document = unnamed_contract()
    del document["video"]["select_subject"]
    document["video"]["roles"]["source_duration"] = "clip_seconds"
    document["inputs"]["clip_seconds"] = {"type": "number", "minimum": 0, "maximum": 10}
    binding = document["bindings"]["comfyui"]
    binding["map"]["clip_seconds"] = [{"node": "4", "input": "duration"}]
    binding["graph_roles"] = {"subject": dict(NODES)}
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


@pytest.fixture(scope="session")
def published_person_workflows():
    """The saved workflow rows of each family, for one worker."""
    return {}


def _prepare_person_workflows(live, client, cache, documents):
    save_once(live, cache, [document["id"] for document in documents], lambda: save(live, client, *documents))


@pytest.fixture
def ordinary_saved(live, client, request, published_person_workflows):  # noqa: F811
    _prepare_person_workflows(live, client, published_person_workflows, [contract()])
    return request.getfixturevalue("world")


@pytest.fixture
def saved(live, client, request):  # noqa: F811
    save(live, client, contract())
    return request.getfixturevalue("world")          # the engine rig goes on top of the settings the save published


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("pick", [
    {},
    {"source_point_x": 0.4, "source_point_y": 0.6},
    {"subject_index": "1", "source_subject": "a person in blue"},
    {"reference_fit": False},
], ids=["largest", "point", "second", "no-fit"])
def test_a_saved_workflow_picks_the_person_its_manifest_says_how_to_pick(ordinary_saved, tmp_path, clip, route, pick):
    saved = ordinary_saved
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


def test_the_page_offers_the_pick_when_the_manifest_names_the_nodes(saved, monkeypatch):
    rows = page_inputs(monkeypatch)
    assert {name: rows[name]["accepted"] for name in PERSON} == dict.fromkeys(PERSON, True)


def test_a_workflow_saved_with_the_old_switch_alone_still_loads():
    """A release must not lose the workflow over it. What it answers to a pick is in ``test_video_person_pick.py``."""
    document = unnamed_contract()
    enforce_contract(document)
    assert video_grid.video_facts(document).select_subject is False


def test_a_workflow_whose_graph_takes_its_own_subject_index_is_not_the_routes_to_refuse():
    document = unnamed_contract()
    del document["video"]["select_subject"]
    assert video_subject.pick_unserved(document)                     # its points are still left to the route
    document["bindings"]["comfyui"]["edge_only_inputs"] = ["reference_fit"]
    assert not video_subject.route_picks(document)
    video_subject.refuse_unserved_pick(document, {"subject_index": "2"})


# ------------------------------------------------------------------------------------------- the workflow that really runs


def with_long(document) -> list[dict]:
    """The workflow with a long variant, which joins segments, and that variant first: it is saved before the one that names it."""
    long = _family()[-1]
    document["video"]["variants"] = {"long": long["id"]}
    return [long, document]


@pytest.fixture
def named_with_long(live, client, request, published_person_workflows):  # noqa: F811
    """A workflow that can pick a person, and whose long clips run on one that cannot."""
    _prepare_person_workflows(live, client, published_person_workflows, with_long(contract()))
    made = request.getfixturevalue("world")
    made.rig.set(proxy, "_WORKFLOW_JOB_SPOOL", None)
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


def test_the_general_run_route_runs_the_pick_when_the_manifest_names_the_nodes(saved, clip):
    saved.rig.set(proxy, "_WORKFLOW_JOB_SPOOL", None)
    assert asyncio.run(object_index_of(saved, clip, subject_index="1")) == "1"
