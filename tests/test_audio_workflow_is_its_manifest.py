"""An audio workflow is its manifest: no second table says its lengths, its default length or its output level.

The first group replays what the release answered while it still kept a row per workflow: the reply, the graph the engine
got and the level the file was brought to, for each shipped workflow on both audio routes. ``capture()`` made the fixture
from the code at cc607f3d5 (``scripts/generate_workflow_parity_fixtures.py --audio-rows``). The second group saves a new
workflow through the owner API, with no code and no other setting, and reads what reaches the engine. The third keeps an
owner's own row in charge.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import yaml

import proxy
from gateway import engine_inventory, generated_defaults
from tests.registry_test_helpers import seed_registry_document, write_service_registry_for_test
from tests.support.adapter_differential_rig import GatewayRig, comfy_exchanges, history_done
from tests.support.config_snapshot import publish_section
from tests.support.graph_service import GRAPH_SERVICE_ID, graph_record
from tests.support.stems_engine import stem_wav
from tests.test_adapter_differential import GRAPH_HOST, _comfy, _wav
from tests.test_frontend_mount_reload import live  # noqa: F401 - the fixture ``client`` asks for
from tests.test_workflow_override import _generation, client  # noqa: F401
from tests.test_workflow_run_contracts import FACTS, FakeGraphEngine, call, publish, serve_engine, world  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
RECORDED = ROOT / "tests/fixtures/audio_rows_cc607f3d5.json"
SYNC, JOBS = "/v1/audio/generate", "/gateway/v1/media/jobs"
SAVER = {"ace-music-v1-flash": "7", "sa3-small-sfx": "8", "yue2-song": "10"}
LENGTHS = {"ace-music-v1-flash": (0.5, 1, 600, 601), "sa3-small-sfx": (0.5, 1, 120, 121),
           "yue2-song": (9, 10, 240, 241, 360, 361)}
CASES = [(model, case) for model, lengths in LENGTHS.items() for case in (
    {}, {"seed": 7}, {"tags": "folk", "lyrics": "la la"}, {"duration": 12.5}, {"duration": "long"},
    *({"duration": length} for length in lengths))]
NAMES = ["", "music", "song", "sfx", "ambient", "ACE-Flash", "ace-music", "sa3", "yue", "audio.generate.yue2-song",
         "ace-step-1.5-xl-turbo", "nobody"]
CASES += [(name, {}) for name in NAMES]


def _key(model: str, case: dict) -> str:
    return json.dumps([model, case])


def _play(rig: GatewayRig, route: str, body: dict, *, node: str) -> dict:
    """One request on one audio route: the reply, the graphs the engine received and the output level asked for."""
    levels: list[float] = []
    rig.set(proxy, "_peak_normalize_audio", lambda data, _type, target: levels.append(target) or data)
    rig.set(generated_defaults, "secure_source", lambda low, high: 4242)
    rig.set(proxy, "_schedule_audio_media_job", lambda job_id: rig.scheduled.append(job_id) or True)
    _comfy(rig, comfy_exchanges(history=history_done("audio", "tone_00001_.wav", node=node),
                                views=[(_wav(), "audio/wav")], strict=False))

    async def drive() -> dict:
        if route == SYNC:
            answer = await rig.call("POST", route, json_body=body)
            reply = answer.json()["error"] if answer.status_code != 200 else answer.headers["x-audio-model"]
        else:
            answer = await rig.call("POST", route, json_body={"intent": "audio.generate", "request": body}, unordered_json=True)
            reply = answer.json().get("error")
            if answer.status_code == 202:
                job_id = answer.json()["job_id"]
                await proxy._run_audio_media_job(job_id)
                done = (await rig.call("GET", f"{route}/{job_id}")).json()
                reply = {name: done.get(name) for name in ("status", "workflow", "error")}
        return {"status": answer.status_code, "reply": reply, "levels": levels,
                "graphs": [json.loads(entry["body"]["text"])["prompt"] for entry in rig.recorder.engine
                           if entry["path"] == "/prompt"]}

    return asyncio.run(drive())


def _answer(tmp_path: Path, model: str, case: dict, route: str) -> dict:
    with GatewayRig("audio-manifest", tmp_path) as rig:
        name = proxy._resolve_audio_workflow(model)[0]
        body = {"prompt": "a door creaks", **({"model": model} if model else {}), **case}
        return json.loads(json.dumps(_play(rig, route, body, node=SAVER.get(name, "7"))))


@pytest.mark.parametrize("route", [SYNC, JOBS], ids=["route", "job"])
@pytest.mark.parametrize("model,case", CASES, ids=[_key(*case) for case in CASES])
def test_the_manifest_answers_as_the_old_row_did(tmp_path, model, case, route):
    assert "workflows" not in proxy.config["audio"]
    assert _answer(tmp_path, model, case, route) == json.loads(RECORDED.read_text())[route][_key(model, case)]


def capture() -> dict:
    """What the code of this checkout answers, for the fixture."""
    out: dict = {SYNC: {}, JOBS: {}}
    for route, answers in out.items():
        for model, case in CASES:
            with tempfile.TemporaryDirectory() as scratch:
                answers[_key(model, case)] = _answer(Path(scratch), model, case, route)
    return out


# ------------------------------------------------------------------------------------------ a new workflow, as data only


def _paper_kite(intent: str = "audio.generate") -> dict:
    """A new sound effect workflow as an owner writes it: a manifest with its graph inside, and nothing else."""
    contract = yaml.safe_load((ROOT / "manifests/workflows/sa3-small-sfx.yml").read_text(encoding="utf-8"))
    binding = contract["bindings"]["comfyui"]
    binding["workflow"] = {"inline": json.loads((ROOT / binding["workflow"]).read_text(encoding="utf-8"))}
    contract.update(id=f"{intent}.paper-kite", intent=intent, display_name="Paper Kite")
    contract["inputs"]["duration"].update(minimum=2, maximum=9, default=4)
    contract["outputs"]["audio"]["peak_db"] = -3
    return contract


@pytest.fixture
def paper_kite(live, client, tmp_path):  # noqa: F811
    contract = _paper_kite()
    engine = graph_record(name="Engine", host=GRAPH_HOST, port=80)
    write_service_registry_for_test(seed_registry_document({"backends": {GRAPH_SERVICE_ID: engine}}), path=live)
    facts = {"exposure": "default", "trust_tier": "stable", "resource_tier": "batch", "resource_class": "audio", "tags": []}
    saved = client.post("/admin/api/workflows", json={"contract": contract, "facts": facts})
    assert saved.status_code == 201, saved.text
    shown = client.post(f"/admin/api/workflows/{contract['id']}/publish", json={"published": True},
                        headers={"If-Match": f'"os-{_generation(live)}"'})
    assert shown.status_code == 200, shown.text
    with GatewayRig("paper-kite", tmp_path) as rig:        # the engine rig goes on top of the settings the save published
        yield rig


@pytest.mark.parametrize("route", [SYNC, JOBS], ids=["route", "job"])
@pytest.mark.parametrize("case,seconds", [({}, 4), ({"duration": 9}, 9), ({"duration": 10}, None), ({"duration": 1}, None)])
def test_a_new_workflow_runs_from_its_manifest_and_graph_alone(paper_kite, route, case, seconds):
    seen = _play(paper_kite, route, {"model": "paper-kite", "prompt": "a paper kite", **case}, node="8")
    if seconds is None:
        assert seen["graphs"] == [] and "duration" in json.dumps(seen["reply"]), seen
        return
    assert len(seen["graphs"]) == 1, seen
    graph, = seen["graphs"]
    assert (graph["5"]["inputs"]["seconds"], graph["3"]["inputs"]["text"]) == (seconds, "a paper kite")
    assert seen["levels"] == [-3.0]


def test_a_new_workflow_is_listed_with_its_lengths(paper_kite):
    listed = asyncio.run(paper_kite.call("GET", "/v1/audio/models")).json()["data"]
    row = next(row for row in listed if row["id"] == "paper-kite")
    assert (row["min_seconds"], row["max_seconds"]) == (2, 9)


@pytest.mark.parametrize("missing", [False, True], ids=["ready", "model-missing"])
def test_a_workflow_is_listed_only_while_the_engine_has_its_model_files(paper_kite, missing):
    wanted = _paper_kite()["bindings"]["comfyui"]["requires"]["models"]
    held = [Path(model["path"]).name for model in wanted][int(missing):]
    source = engine_inventory.Source("http://engine.invalid/nodes")
    paper_kite.monkeypatch.setattr(proxy, "_engine_inventory_sources", lambda: {GRAPH_SERVICE_ID: source})
    engine_inventory.store(GRAPH_SERVICE_ID, engine_inventory.from_node_list(
        {"Loader": {"input": {"required": {"name": [held, {}]}}}}, fetched_at=time.time(), url=source.url))
    try:
        listed = asyncio.run(paper_kite.call("GET", "/v1/audio/models")).json()["data"]
    finally:
        engine_inventory.reset()
    # ``sa3-small-sfx`` needs the same files; the other shipped workflows need files this engine does not have.
    assert {row["id"] for row in listed} == (set() if missing else {"paper-kite", "sa3-small-sfx"})


def test_a_draft_is_not_listed(paper_kite):
    snapshot, draft = proxy.GATEWAY_REGISTRY_PROVIDER.current(), _paper_kite()["id"]
    paper_kite.monkeypatch.setattr(proxy.GATEWAY_REGISTRY_PROVIDER, "_snapshot", replace(
        snapshot, workflows={**snapshot.workflows, draft: replace(snapshot.get(draft), published=False)}))
    listed = asyncio.run(paper_kite.call("GET", "/v1/audio/models")).json()["data"]
    assert {row["id"] for row in listed} == {"ace-music-v1-flash", "sa3-small-sfx", "yue2-song"}


@pytest.mark.parametrize("intent", ["audio.generate", "sfx.generate", "music.generate", "audio.separate"])
def test_a_new_workflow_of_any_sound_kind_runs_on_the_run_route(world, intent):  # noqa: F811
    contract = _paper_kite(intent)
    publish(world.db, {contract["id"]: {"manifest": contract, "policy": {**FACTS, "resource_class": "audio"}, "published": True}})
    levels: list[float] = []
    world.monkeypatch.setattr(proxy, "_peak_normalize_audio", lambda data, _type, target: levels.append(target) or data)
    engine = serve_engine(world, FakeGraphEngine(contract, _wav(), "audio/wav", "tone.wav"))
    answer = call("post", f"/gateway/v1/workflows/{contract['id']}/run", json={"inputs": {"prompt": "a paper kite"}},
                  headers={"Prefer": "wait=20"})
    assert (answer.status_code, answer.json().get("status")) == (200, "succeeded"), answer.text
    graph, = [prompt["prompt"] for prompt in engine.prompts]
    assert (graph["5"]["inputs"]["seconds"], graph["3"]["inputs"]["text"], levels) == (4, "a paper kite", [-3.0])


SPLIT = {
    "1": {"class_type": "LoadAudio", "inputs": {"audio": "input.wav"}},
    "2": {"class_type": "SplitSong", "inputs": {"audio": ["1", 0]}},
    "3": {"class_type": "SaveAudio", "inputs": {"audio": ["2", 0], "filename_prefix": "vocals"}},
    "4": {"class_type": "SaveAudio", "inputs": {"audio": ["2", 1], "filename_prefix": "accompaniment"}},
}
STEMS = {"vocals": ("3", stem_wav(0)), "accompaniment": ("4", stem_wav(1))}


class SplittingEngine(FakeGraphEngine):
    """Gives each save node its own file, and keeps what was uploaded."""

    def __init__(self, contract: dict) -> None:
        super().__init__(contract, b"", "audio/wav", "")
        self.uploads: list[bytes] = []
        self._outputs = {node: {"audio": [{"filename": f"{name}.wav", "subfolder": "", "type": "output"}]}
                         for name, (node, _) in STEMS.items()}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/upload/image":
            self.uploads.append(request.content)
        if request.url.path == "/view":
            self._media = STEMS[request.url.params["filename"].removesuffix(".wav")][1]
        return super().__call__(request)


def test_a_new_stem_workflow_takes_a_song_and_gives_each_stem_by_name(world):  # noqa: F811
    contract = _paper_kite("audio.separate")
    contract.update(
        capability="music", inputs={"song": {"type": "asset", "accepts": ["audio/*"], "required": True, "label": "Song"}},
        outputs={"vocals": {"media_type": "audio/wav", "peak_db": -2}, "accompaniment": {"media_type": "audio/wav"}},
        bindings={"comfyui": {
            "workflow": {"inline": SPLIT}, "map": {"song": [{"node": "1", "input": "audio"}]},
            "selectors": {name: {"node": node, "key": "audio", "from": "output_dir", "decode": "none", "take": "first"}
                          for name, (node, _) in STEMS.items()}}})
    publish(world.db, {contract["id"]: {"manifest": contract, "policy": {**FACTS, "resource_class": "audio"}, "published": True}})
    levels: list[tuple[bytes, float]] = []
    world.monkeypatch.setattr(proxy, "_peak_normalize_audio", lambda data, _type, target: levels.append((data, target)) or data)
    engine = serve_engine(world, SplittingEngine(contract))
    answer = call("post", f"/gateway/v1/workflows/{contract['id']}/run", data={"inputs": "{}"},
                  files={"song": ("song.wav", _wav(), "audio/wav")}, headers={"Prefer": "wait=20"})
    assert (answer.status_code, answer.json().get("status")) == (200, "succeeded"), answer.text
    upload, = engine.uploads
    assert _wav() in upload
    graph, = [prompt["prompt"] for prompt in engine.prompts]
    assert graph["1"]["inputs"]["audio"] == "staged-input.png"      # the name the stand-in engine gave the upload
    assert {row["output"]: row["size"] for row in answer.json()["results"]} == {
        name: len(data) for name, (_, data) in STEMS.items()}
    assert levels == [(STEMS["vocals"][1], -2.0)]                   # only the stem that declares a level


# ------------------------------------------------------------------------------------------------- an owner's own row


@pytest.mark.parametrize("model,row,asked,seconds,levels", [
    ("sa3-small-sfx", {"max_seconds": 30, "default_duration": 6, "normalize_peak_db": -2.0}, {}, 6, [-2.0]),
    ("sa3-small-sfx", {"max_seconds": 30}, {"duration": 31}, None, []),
    ("sa3-small-sfx", {"max_seconds": 30}, {}, 10, []),                    # the row is read whole: it names no level
    ("yue2-song", {"min_seconds": 5, "max_seconds": 300}, {"duration": 300}, 300, []),
    ("yue2-song", {"min_seconds": 5, "max_seconds": 300}, {"duration": 5}, 5, []),
], ids=["row", "tighter", "no-level", "longer", "shorter"])
@pytest.mark.parametrize("route", [SYNC, JOBS], ids=["route", "job"])
def test_an_owners_row_wins_over_the_manifest(tmp_path, route, model, row, asked, seconds, levels):
    with GatewayRig("audio-owner-row", tmp_path) as rig:
        rows = {model: {"file": f"workflows/audio/{model}.json", **row}}
        publish_section(rig.monkeypatch, "audio", {**proxy.config["audio"], "workflows": rows})
        listed = {entry["id"]: entry for entry in asyncio.run(rig.call("GET", "/v1/audio/models")).json()["data"]}
        assert listed[model]["max_seconds"] == row["max_seconds"]
        seen = _play(rig, route, {"model": model, "prompt": "a paper kite", **asked}, node=SAVER[model])
        node, field = ("5", "seconds") if model == "sa3-small-sfx" else ("5", "max_duration")
        assert [graph[node]["inputs"][field] for graph in seen["graphs"]] == ([] if seconds is None else [seconds])
        assert seen["levels"] == levels

