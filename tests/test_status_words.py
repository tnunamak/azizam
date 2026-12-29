"""The status page names no engine in code: keys, labels and series come from registry/status_words.yml, and the graph
engine's service is the record selected by capability (slice 2 of the engine-names work).

The shipped words equal the strings the code held before, so the /v1/status JSON and the page keep their bytes.
"""

from __future__ import annotations

import asyncio

import jsonschema
import pytest
import yaml

import firehose_render
import metrics_sampler
import status_endpoint
from gateway import status_words

SHIPPED_IMAGES = {
    "label": "ComfyUI", "short_label": "Comfy", "backend_names": ["comfyui", "comfy"], "queue_key": "comfy_queue",
    "custom_nodes_key": "comfy_custom_nodes", "view_key": "comfy_view", "ws_state_key": "comfy_ws_state",
    "version_key": "comfyui_version", "stats_error_key": "comfy_stats", "gpu_budget_key": "comfyui_gb",
    "gpu_budget_var": "GPU0_COMFYUI", "output_root_key": "comfy_output_root", "output_video_key": "comfy_output_video",
    "video_alias_pattern": r"^(?P<alias>[A-Za-z0-9.\-]+?)_\d{4,}_",
    "queue_running_series": "comfy_queue_running", "queue_pending_series": "comfy_queue_pending",
    "dir_env": "AZIZAM_COMFY_DIR", "output_dir_env": "AZIZAM_COMFY_OUTPUT_DIR",
    "custom_nodes_env": "AZIZAM_COMFY_CUSTOM_NODES_DIR", "baseline_field": "comfy_baseline_bytes",
    "disabled_reason": "comfy_disabled", "operator_mode_reason": "comfy_operator_mode",
    "client_id_attr": "GRAPH_CLIENT_ID",
}


def test_the_shipped_words_are_the_strings_the_code_held():
    assert status_words.words("images") == SHIPPED_IMAGES
    chat = status_words.words("chat")
    assert (chat["card_name"], chat["props_section"], chat["crash_event"], chat["crash_title"]) == (
        "llama-turbo", "llama_props_slots", "llama_crash", "llama crash")
    assert (chat["slots_active_series"], chat["slots_total_series"]) == ("llama_slots_active", "llama_slots_total")
    assert (chat["aux_path_key"], chat["aux_path_label"]) == ("mmproj_path", "mmproj path")
    speech = status_words.words("audio.speech")
    assert speech["unit_candidates"] == ["voxtral-int4-tts.service", "voxtral-tts.service", "tts.service"]
    assert [(row["contains"], row["label"]) for row in speech["exec_labels"]] == [
        ("vllm", "vLLM"), ("voxtral-int4", "voxtral-int4 (custom serve.py, flow-matching)"),
        ("voxtral", "Voxtral (vLLM-Omni)"), ("tts", "tts (custom)")]


def test_the_words_file_is_closed_a_missing_or_extra_word_is_an_error():
    schema = yaml.safe_load(status_words.SCHEMA_PATH.read_text())
    document = yaml.safe_load(status_words.BUNDLED_PATH.read_text())
    validator = jsonschema.Draft202012Validator(schema)
    validator.validate(document)
    del document["status_words"]["images"]["queue_key"]
    with pytest.raises(jsonschema.ValidationError):
        validator.validate(document)
    document = yaml.safe_load(status_words.BUNDLED_PATH.read_text())
    document["status_words"]["chat"]["extra"] = "x"
    with pytest.raises(jsonschema.ValidationError):
        validator.validate(document)


# --- the graph engine is the record selected by capability, whatever its id ---------------------------------------

def _graph_record_config(**records):
    return {"backends": records}


def test_the_graph_service_is_selected_by_capability_not_by_id():
    config = _graph_record_config(
        comfyui={"capabilities": ["chat"], "host": "203.0.113.9", "port": 1},
        render={"capabilities": ["images"], "host": "203.0.113.7", "port": 8188},
    )
    assert status_endpoint._graph_record(config) is config["backends"]["render"]
    assert status_endpoint._graph_record({"backends": {}}) == {}
    assert status_endpoint._graph_record(None) == {}


def test_the_queue_probe_reads_the_selected_records_address(monkeypatch):
    seen: list[str] = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def get(self, url, **_kw):
            seen.append(url)

            class R:
                status_code = 200

                def json(self_inner):
                    return {"queue_running": [[0, "a"]], "queue_pending": []} if url.endswith("/queue") else {"system": {}}
            return R()

    monkeypatch.setattr(status_endpoint.engine_egress, "async_client", lambda **_kw: Client())
    config = _graph_record_config(render={"capabilities": ["images"], "host": "203.0.113.7", "port": 8188})
    queue, stats = asyncio.run(status_endpoint._graph_queue_and_stats(config))
    assert queue == {"running": 1, "pending": 0, "running_ids": ["a"], "pending_ids": []}
    assert stats["raw_stats"] == {"system": {}}  # the adapter observation carries the raw stats reply
    assert any("203.0.113.7:8188/queue" in url for url in seen)


# --- the speech engine's unit and framework come from data -----------------------------------------------------------

def _fake_run(active_unit: str, exec_start: str):
    def run(cmd, timeout=None):
        if "is-active" in cmd:
            return (0, "active\n", "") if cmd[-1] == active_unit else (3, "inactive\n", "")
        return 0, "{ path=/x ; argv[]=" + exec_start + " ; ignore_errors=no }\n", ""
    return run


def test_the_speech_unit_and_framework_are_read_from_the_words(monkeypatch):
    monkeypatch.setattr(status_endpoint, "_run", _fake_run("voxtral-tts.service", "/opt/VLLM/bin/serve --port 1"))
    assert status_endpoint._resolve_tts_engine(None, {"model": "m"}) == {
        "unit": "voxtral-tts", "engine": "vLLM", "model": "m", "exec_start": "/opt/VLLM/bin/serve --port 1"}
    monkeypatch.setattr(status_endpoint, "_run", _fake_run("tts.service", "/srv/voxtral-int4/serve.py"))
    assert status_endpoint._resolve_tts_engine(None, None)["engine"] == "voxtral-int4 (custom serve.py, flow-matching)"
    monkeypatch.setattr(status_endpoint, "_run", _fake_run("tts.service", "/srv/other-tts/run"))
    assert status_endpoint._resolve_tts_engine(None, None)["engine"] == "tts (custom)"


def test_other_speech_words_change_what_is_tried_and_how_it_is_named(monkeypatch):
    words = {**status_endpoint._SPEECH_WORDS, "unit_candidates": ["speak.service"],
             "exec_labels": [{"contains": "zzz", "label": "Zed"}]}
    monkeypatch.setattr(status_endpoint, "_SPEECH_WORDS", words)
    monkeypatch.setattr(status_endpoint, "_run", _fake_run("speak.service", "/bin/ZZZ-server"))
    assert status_endpoint._resolve_tts_engine(None, None)["unit"] == "speak"
    assert status_endpoint._resolve_tts_engine(None, None)["engine"] == "Zed"
    monkeypatch.setattr(status_endpoint, "_run", _fake_run("voxtral-tts.service", "/bin/vllm"))
    assert status_endpoint._resolve_tts_engine(None, None)["unit"] is None


def test_the_unit_an_owner_gave_the_speech_engine_is_tried_first(monkeypatch):
    monkeypatch.setattr(status_endpoint, "_run", _fake_run("my-voice.service", "/srv/my-voice/run"))
    config = {"backends": {"my-voice": {"enabled": True, "capabilities": [status_endpoint._SPEECH_ROLE], "host": "http://127.0.0.1:9",
                                        "lifecycle": {"driver_config": {"unit": "my-voice.service"}}}}}
    assert status_endpoint._speech_unit(config) == "my-voice.service"
    assert status_endpoint._speech_unit({"backends": {}}) == ""
    assert status_endpoint._resolve_tts_engine(None, None, "my-voice.service")["unit"] == "my-voice"
    assert status_endpoint._resolve_tts_engine(None, None)["unit"] is None


def test_inactive_selected_speech_unit_does_not_report_a_different_active_unit(monkeypatch):
    monkeypatch.setattr(status_endpoint, "_run", _fake_run("voxtral-tts.service", "/opt/VLLM/bin/serve"))
    assert status_endpoint._resolve_tts_engine(None, None, "my-voice.service")["unit"] is None


def test_the_page_reads_the_memory_estimates_from_the_file_the_gateway_writes(monkeypatch, tmp_path):
    from types import SimpleNamespace

    moved = tmp_path / "moved.json"
    monkeypatch.delenv("AZIZAM_VRAM_ESTIMATES_PATH", raising=False)
    assert status_endpoint._vram_estimates_path(SimpleNamespace(VRAM_ESTIMATES_FILE=moved)) == moved
    assert status_endpoint._vram_estimates_path(None) == status_endpoint._VRAM_ESTIMATES_PATH
    monkeypatch.setenv("AZIZAM_VRAM_ESTIMATES_PATH", str(tmp_path / "named.json"))
    assert status_endpoint._vram_estimates_path(SimpleNamespace(VRAM_ESTIMATES_FILE=moved)) == status_endpoint._VRAM_ESTIMATES_PATH
    moved.write_text('{"version": 1, "fixture-model": 1024}')
    assert status_endpoint._read_vram_estimates(moved) is not None


# --- the page reads the payload keys and labels from the words ------------------------------------------------------

QUEUE = {"running": 1, "pending": 2, "running_ids": ["a"], "pending_ids": []}
QUEUE_HTML = (
    '<div><span class="pill ok">1 running</span> <span class="pill">2 pending</span></div>'
    '<div class="mono small muted">running_ids=[&#x27;a&#x27;] pending_ids=[]</div>'
)


def test_the_queue_panel_keeps_its_bytes_and_follows_the_queue_key(monkeypatch):
    assert firehose_render._render_graph_queue({"comfy_queue": QUEUE}) == QUEUE_HTML
    assert firehose_render._render_graph_queue({"other_queue": QUEUE}) == '<div class="muted">unavailable</div>'
    monkeypatch.setattr(firehose_render, "_GRAPH_WORDS", {**firehose_render._GRAPH_WORDS, "queue_key": "other_queue"})
    assert firehose_render._render_graph_queue({"other_queue": QUEUE}) == QUEUE_HTML
    assert firehose_render._render_graph_queue({"comfy_queue": QUEUE}) == '<div class="muted">unavailable</div>'


def test_the_websocket_panel_keeps_its_bytes_and_names_the_engine_from_the_words(monkeypatch):
    payload = {"swap_state": {}, "comfy_ws_state": {"connected": True, "client_id": "abcdefghijklmnop"}}
    quiet = ('<div><span class="pill ok">all swap locks idle, ComfyUI ws connected</span>'
             ' <span class="muted small" title="ComfyUI client_id">(ws client abcdefghijkl…)</span></div>')
    assert firehose_render._render_swap_state(payload) == quiet
    down = firehose_render._render_swap_state({"swap_state": {}, "comfy_ws_state": {"connected": False, "client_id": "c"}})
    assert "ComfyUI websocket" in down and "ComfyUI client_id" in down
    monkeypatch.setattr(firehose_render, "_GRAPH_WORDS", {**firehose_render._GRAPH_WORDS, "label": "Graphy"})
    assert firehose_render._render_swap_state(payload) == quiet.replace("ComfyUI", "Graphy")


def test_the_view_panel_keeps_its_labels_and_reads_the_version_key(monkeypatch):
    view = {"comfyui_version": "1.2", "device": {"name": "d", "vram_free": 1}}
    html_out = firehose_render._render_graph_view(view)
    assert "ComfyUI version" in html_out and "1.2" in html_out and "device[0] vram_free (Comfy view)" in html_out
    monkeypatch.setattr(firehose_render, "_GRAPH_WORDS", {**firehose_render._GRAPH_WORDS, "version_key": "v", "short_label": "G"})
    assert "device[0] vram_free (G view)" in firehose_render._render_graph_view({"v": "9", "device": {}})


def test_a_backend_row_named_by_the_words_makes_the_graph_card(monkeypatch):
    card_function = firehose_render._render_backend_readiness
    payload = {"backends": [{"name": "comfy", "live_status": "up"}], "models": {}}
    assert "ComfyUI" in card_function(payload) and "responding to /system_stats" in card_function(payload)
    assert 'pill ok">up<' in card_function(payload)  # it answers; nothing here says that a model is loaded
    monkeypatch.setattr(firehose_render, "_GRAPH_WORDS",
                        {**firehose_render._GRAPH_WORDS, "backend_names": ["render"], "label": "Graphy"})
    assert "responding to /system_stats" not in card_function(payload)
    payload["backends"] = [{"name": "render", "live_status": "up"}]
    assert "Graphy" in card_function(payload)


# --- the sampler stores the series the words name --------------------------------------------------------------------

def test_the_sampler_stores_the_series_the_words_name(monkeypatch):
    recorded: list[str] = []

    class Writer:
        def record_sample(self, _now, name, _value, *_a, **_kw):
            recorded.append(name)

    async def queue(_cfg):
        return {"running": 1, "pending": 0}, None

    chat_calls = []

    async def slots(_cfg):
        chat_calls.append(_cfg)
        return {"model": "fixture"}, None

    monkeypatch.setattr(status_endpoint, "_graph_queue_and_stats", queue)
    monkeypatch.setattr(status_endpoint, "_chat_props_and_slots", slots)
    asyncio.run(metrics_sampler._emit_fast_async(Writer(), 1))
    assert recorded == ["comfy_queue_running", "comfy_queue_pending"]
    assert chat_calls == [], "sampler must not fetch discarded props"
    recorded.clear()
    monkeypatch.setattr(status_endpoint, "_GRAPH_WORDS", {**status_endpoint._GRAPH_WORDS, "queue_running_series": "q_run"})
    asyncio.run(metrics_sampler._emit_fast_async(Writer(), 1))
    assert recorded[0] == "q_run"


def test_proxy_persists_and_normalizes_the_baseline_field_from_data(monkeypatch, tmp_path):
    import json
    import proxy

    path = tmp_path / "estimates.json"
    monkeypatch.setattr(proxy, "VRAM_ESTIMATES_FILE", path)
    monkeypatch.setattr(proxy, "_vram_estimates_loaded", True)
    monkeypatch.setattr(proxy, "_vram_estimates_cache", {})
    for field in (SHIPPED_IMAGES["baseline_field"], "operator_baseline"):
        monkeypatch.setattr(proxy, "_GRAPH_WORDS", {**proxy._GRAPH_WORDS, "baseline_field": field})
        proxy.record_vram_estimate("fixture", 64, 64, 1024, trusted=False, graph_baseline_bytes=123)
        entry = next(iter(json.loads(path.read_text())["entries"].values()))
        assert entry[field] == 123
        assert proxy._normalize_vram_entry(entry)[field] == 123
        assert proxy._normalize_vram_entry(1024)[field] == 0


def test_video_grid_reasons_keep_the_published_values_and_read_data(monkeypatch):
    from gateway import video_grid

    assert video_grid.stride_reason(8) == "ltx_latent_8np1_stride"
    for step in (1, 4, 17):
        assert video_grid.stride_reason(step) == "frame_count_stride"
    monkeypatch.setattr(video_grid, "_STRIDE_REASONS", {"default": "generic", "by_step": {8: "selected"}})
    assert video_grid.stride_reason(8) == "selected"
    assert video_grid.stride_reason(17) == "generic"


# --- cached parsing follows file contents and never lends mutable state to callers ----------------------------------

@pytest.fixture
def local_words_file(tmp_path):
    path = tmp_path / "words.yml"
    document = yaml.safe_load(status_words.BUNDLED_PATH.read_text(encoding="utf-8"))
    document["status_words"]["images"]["label"] = "Before"
    document["status_words"]["images"]["backend_names"] = ["sample"]
    document["status_words"]["audio.speech"]["exec_labels"] = [{"contains": "sample", "label": "Sample"}]
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path, document


def test_words_observe_content_changes_with_preserved_mtime(local_words_file):
    import os

    path, document = local_words_file
    before = path.stat()
    assert status_words.words("images", path)["label"] == "Before"
    document["status_words"]["images"]["label"] = "After"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert status_words.words("images", path)["label"] == "After"


def test_words_isolate_top_level_lists_and_nested_dicts(local_words_file):
    path, document = local_words_file
    answer = status_words.words("images", path)
    answer["label"] = "Changed by caller"
    answer["backend_names"].append("caller")
    speech = status_words.words("audio.speech", path)
    speech["exec_labels"][0]["label"] = "Changed nested label"
    speech["exec_labels"].append({"contains": "caller", "label": "Caller"})
    assert status_words.words("images", path) == document["status_words"]["images"]
    assert status_words.words("audio.speech", path) == document["status_words"]["audio.speech"]


def test_words_revalidate_invalid_content_with_preserved_mtime(local_words_file):
    import os

    path, document = local_words_file
    before = path.stat()
    assert status_words.words("images", path)["label"] == "Before"
    del document["status_words"]["images"]["label"]
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    with pytest.raises(jsonschema.ValidationError):
        status_words.words("images", path)


def test_words_revalidate_schema_content_at_same_path(local_words_file, tmp_path, monkeypatch):
    import json
    import os

    path, _ = local_words_file
    schema_path = tmp_path / "schema.json"
    schema = json.loads(status_words.SCHEMA_PATH.read_text(encoding="utf-8"))
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    monkeypatch.setattr(status_words, "SCHEMA_PATH", schema_path)
    before = schema_path.stat()
    assert status_words.words("images", path)["label"] == "Before"
    schema["properties"]["status_words"]["properties"]["images"]["properties"]["label"]["const"] = "Required"
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    os.utime(schema_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert schema_path.stat().st_mtime_ns == before.st_mtime_ns
    with pytest.raises(jsonschema.ValidationError):
        status_words.words("images", path)


def test_words_unknown_role_still_raises_key_error(local_words_file):
    path, _ = local_words_file
    with pytest.raises(KeyError, match="absent"):
        status_words.words("absent", path)
