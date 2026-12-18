"""Exercise both the ordinary song and the optional compose/edit/record path."""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

import proxy
from gateway.engine_protocol import audio_graph, node_graph
from gateway.manifests import load_workflow_manifest
from gateway.result_bundle import ResultLimits
from tests.support.access import access_context
from tests.support.config_snapshot import derived_patch
from tests.support.fake_upstream import HandlerTransport, fake_upstreams  # noqa: F401

NAME = "ace-music-v1-flash"
ROOT = Path(__file__).resolve().parents[1]
MANIFEST = load_workflow_manifest(ROOT / "manifests/workflows" / (NAME + ".yml"))
BINDING = MANIFEST["bindings"]["comfyui"]
TEMPLATE = json.loads((ROOT / BINDING["workflow"]).read_text())


def compile_song(**controls):
    body = {"tags": "pop", "seed": 7, "lyrics": "one two", "extensions": {"com.azizam.workflow": controls}}
    inputs = audio_graph.manifest_inputs(body, manifest=MANIFEST)
    return node_graph.compile_workflow(MANIFEST, "comfyui", TEMPLATE, inputs)


def test_legacy_defaults_and_independent_seeds():
    graph = compile_song()
    assert [graph[k]["inputs"]["seed"] for k in ("8", "2", "5")] == [7, 7, 7]
    assert graph["2"]["inputs"]["abc"] == ["8", 0]
    assert graph["8"]["inputs"]["plan_mode"] == "generate"
    new = compile_song(music_seed=0, render_seed=19, plan_top_k=13, abc_temperature=.5, music_depth=3, steps=25)
    assert [new[k]["inputs"]["seed"] for k in ("8", "2", "5")] == [7, 0, 19]
    assert new["8"]["inputs"]["plan_mode.plan_top_k"] == 13
    assert new["8"]["inputs"]["abc_temperature"] == .5
    assert new["2"]["inputs"]["loop_depth"] == 3
    assert new["5"]["inputs"]["steps"] == 25


def test_recompose_and_replay():
    plan = "bpm: 94"
    graph = compile_song(plan=plan)
    assert graph["8"]["inputs"]["plan_mode"] == "use supplied plan"
    assert graph["8"]["inputs"]["plan_mode.plan"] == plan
    assert not any(k.startswith("plan_mode.plan_") for k in graph["8"]["inputs"])
    assert graph["2"]["inputs"]["abc"] == ["8", 0]
    for abc in ("", "K:C\nCDEF|"):
        replay = compile_song(plan=plan, abc=abc)["2"]["inputs"]
        assert replay["abc"] == abc and replay["plan_mode.plan"] == plan
    assert compile_song()["8"]["inputs"]["plan_mode"] == "generate"


@pytest.mark.parametrize("values", [{"abc": ["8", 1]}, {"abc": "a" * 32769}, {"plan": ""},
                                  {"steps": True}, {"music_top_p": 2}, {"render_seed": -1}, {"preview_nodes": []}])
def test_invalid_fields(values):
    with pytest.raises(audio_graph.InvalidAudioRequest):
        compile_song(**values)


def test_refuse_incomplete_or_undeclared_preview():
    with pytest.raises(ValueError):
        audio_graph.preview_graph({}, TEMPLATE)
    with pytest.raises(ValueError):
        audio_graph.preview_result(BINDING, {"outputs": {}}, 1, 30, 1, ResultLimits())
    with pytest.raises(ValueError):
        audio_graph.preview_result(BINDING, {}, 1, 30, 1024, ResultLimits(max_history_bytes=128))


def test_preview_route(fake_upstreams):
    class Request:
        headers = {"accept": audio_graph.PREVIEW_MEDIA_TYPE}

        async def json(self):
            return {"model": NAME, "tags": "pop", "duration": 30, "seed": 3}

    def answer(request):
        if request.url.path == "/prompt":
            graph = json.loads(request.content)["prompt"]
            assert set(graph) == {"1", "8", "preview_0", "preview_1"}
            assert graph["preview_1"]["inputs"]["source"] == ["8", 0]
            return httpx.Response(200, json={"prompt_id": "studio"})
        assert request.url.path == "/history/studio"
        return httpx.Response(200, json={"studio": {"status": {"status_str": "success"}, "outputs": {
            "preview_0": {"text": ["bpm: 94"]}, "preview_1": {"text": ["K:C"]}, "private": {"text": ["omit"]}}}})

    fake_upstreams.router.add_transport("preview.test:8199", HandlerTransport(answer))
    with derived_patch("GRAPH_ENABLED", True), derived_patch("GRAPH_HOST", "http://preview.test:8199"), \
            patch.object(proxy, "_service_availability_response", return_value=None), \
            patch.object(proxy, "_derive_ui_workflow", return_value=None), \
            patch.object(proxy, "configured_downstream_headers", return_value={}):
        result = asyncio.run(proxy.proxy_audio_generate(Request(), access_context()))
    assert result.status_code == 200
    assert json.loads(result.body) == {"seed": 3, "duration": 30, "inputs": {"plan": "bpm: 94", "abc": "K:C"}}


def test_branch_conflict_is_a_client_error_in_either_order():
    for opts in (dict(plan="bpm: 94", plan_top_k=20), dict(plan_top_k=20, plan="bpm: 94")):
        with pytest.raises(node_graph.InputRefused, match="inactive"):
            compile_song(**opts)
