"""C0 goldens of the config-homes program: what the three inputs mean today (docs/design/CONFIG_HOMES.md, 10.1).

Every later slice must leave these unchanged unless it changes a setting on purpose and says so. A failure names the
input, the section whose digest moved and the first alias or model rows that differ. To accept a change on purpose,
regenerate with ``python tests/config_homes_golden.py --write`` (see that module) and review the diff.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import proxy  # noqa: E402
from tests.config_homes_golden import INPUT_FILES, capture, effective_config, load_golden, raw_config  # noqa: E402


RELEASE_WORKFLOW_EXECUTION = {"max_wait_s": 60, "history_depth": 20, "max_images_per_request": 10,
                              "bounds": {"max_template_bytes": 524288, "max_nodes": 2000, "max_depth": 32}}


@pytest.fixture(scope="module")
def captured(tmp_path_factory):
    return capture(proxy, tmp_path_factory.mktemp("config-homes-goldens"))


def _first_differences(expected: list, actual: list, limit: int = 3) -> list:
    differing = [{"expected": want, "actual": got} for want, got in zip(expected, actual) if want != got]
    return differing[:limit] or [{"expected_len": len(expected), "actual_len": len(actual)}]


# 2026-12-11: ACE Music V1 Flash is the music default and ACE 1.5 XL Turbo is retired (its manifest stays, closed by
# policy). Ideogram 4.6 joins the catalog. The goldens stay the pre-C10 capture, so the intended moves are written here:
# every string that names the retired music target reads the Flash id, and the two new ids join the model list.
# 2026-12-25: so do the two video workflows that follow a given sound.
RETIRED_MUSIC_TARGET = "ace-step-1.5-xl-turbo"
FLASH_MUSIC_TARGET = "ace-music-v1-flash"
NEW_MODEL_IDS = ("ace-music-v1-flash", "ideogram-4.6", "video-ltx-2.5-keyframes-sound", "video-minimax-h3-keyframes-sound")


def _retargeted(value: Any) -> Any:
    if isinstance(value, str):
        return FLASH_MUSIC_TARGET if value == RETIRED_MUSIC_TARGET else value
    if isinstance(value, list):
        return [_retargeted(item) for item in value]
    if isinstance(value, dict):
        return {key: _retargeted(item) for key, item in value.items()}
    return value


def _golden_after_2026_12_11(name: str) -> dict:
    """The aliases and models of one golden input with the 2026-12-11 moves applied.

    The retired workflow stays in ``ids`` (closed by policy, not deleted), so only the alias rows and targets move.
    """
    entry = load_golden()["inputs"][name]
    models = entry["models"]
    return {
        "aliases": _retargeted(entry["aliases"]),
        "models": {
            "roles": models["roles"],
            "ids": sorted({*models["ids"], *NEW_MODEL_IDS}),
            "alias_targets": _retargeted(models["alias_targets"]),
        },
    }


# C10 acceptance 8: the effective config of an install whose sections were imported is what it was before C10, except
# these top-level entries, each changed on purpose (docs/design/CONFIG_HOMES.md, "C10 as built"). The goldens are the
# pre-C10 capture, not regenerated.
# M8 adds only the declared identity profile to effective config; the C0 capture remains frozen.
ENTRIES_CHANGED_ON_PURPOSE = {
    # metrics is a new section (the chart history windows that were constants in metrics_store).
    # models is its own section now (a mapping, was a list); a deployment's list was empty. workflow_execution is a
    # section: the deployment's block is the same, a first run gains the empty release section. routing was read by no
    # code and is gone. admin.brand.product is the instance section's name, not a startup key. workflow_execution
    # (tracked and live_like) lost compile_from_pin and shows the release defaults of the S4 to S8 train (I7).
    # videos: the release ships no workflow row; each workflow's manifest holds its limits and names its nodes.
    # backends: the deployment fixture's graph engine record declares audio.generate, so the audio family selects it
    # by capability (train 47, 0764cb8b6); the golden is not regenerated.
    # images: background_removal gained decision_parameters, the request the cut-out decision sends.
    # backends, first run only: the shipped LiteLLM service record gained health_success_path (train 102, "the status
    # page reads LiteLLM up from the first health probe"). The tracked and live-like inputs already list backends.
    # model_aliases: the deployment's OmniVoice speech engine declares custom_voice_transcript (train 59: whether an
    # engine takes a custom voice's reference transcript is data, not an engine name in code; set on live 2026-11-13).
    # client_programs (2026-12-21): a new release section, the client programs a receipt can name.
    # reasoning (2026-12-21): the release section gained client_thinking, the efforts for thinking a client names its own way.
    # resource_admission (2026-12-23): the release section gained card_rules, the switch of the shared card check (off).
    # engine_modes (2026-12-23): a new section, the owner's modes; the release default has none.
    # audio (2026-12-11): ACE Music V1 Flash is the music default; the moves are in _golden_after_2026_12_11.
    # model_routing (2026-12-26): switch_timeout is gone; no code read it.
    "tracked": {"models", "model_routing", "routing", "admin", "workflow_execution", "videos", "images", "backends", "model_aliases", "identity", "audio", "metrics", "reasoning", "client_programs", "resource_admission", "engine_modes"},
    "live_like": {"models", "model_routing", "routing", "admin", "workflow_execution", "videos", "images", "backends", "model_aliases", "identity", "audio", "metrics", "reasoning", "client_programs", "resource_admission", "engine_modes"},
    "first_run": {"models", "model_routing", "workflow_execution", "videos", "images", "backends", "identity", "audio", "metrics", "reasoning", "client_programs", "resource_admission", "engine_modes"},
}


@pytest.mark.parametrize("name", sorted(INPUT_FILES))
def test_effective_config_digest_is_unchanged_except_what_c10_changes_on_purpose(captured, name):
    want = load_golden()["inputs"][name]
    got = captured["inputs"][name]
    moved = {
        key for key in {*want["section_digests"], *got["section_digests"]}
        if want["section_digests"].get(key) != got["section_digests"].get(key)
    }
    assert moved == ENTRIES_CHANGED_ON_PURPOSE[name], f"{name}: entries that moved: {sorted(moved)}"


@pytest.mark.parametrize("name", ["tracked", "live_like"])
def test_the_entries_c10_changes_are_these_and_no_others(name, tmp_path):
    raw = raw_config(name)
    effective = effective_config(proxy, name, tmp_path / "admin.db")
    assert effective["models"] == {} and raw["models"] == []
    assert "routing" not in effective and "routing" in raw
    assert effective["admin"] == {key: value for key, value in raw["admin"].items() if key != "brand"}
    assert raw["admin"]["brand"] == {"product": "Azizam"}
    assert "workflow_execution" not in raw
    assert effective["workflow_execution"] == RELEASE_WORKFLOW_EXECUTION


def test_a_first_run_gains_the_two_empty_sections(tmp_path):
    effective = effective_config(proxy, "first_run", tmp_path / "admin.db")
    assert effective["models"] == {} and effective["workflow_execution"] == RELEASE_WORKFLOW_EXECUTION


@pytest.mark.parametrize("name", sorted(INPUT_FILES))
def test_alias_resolution_table_is_unchanged(captured, name):
    want = _golden_after_2026_12_11(name)["aliases"]
    got = captured["inputs"][name]["aliases"]
    assert got == want, _first_differences(want, got)


@pytest.mark.parametrize("name", sorted(INPUT_FILES))
def test_models_and_roles_are_unchanged(captured, name):
    want = _golden_after_2026_12_11(name)["models"]
    got = captured["inputs"][name]["models"]
    assert got["roles"] == want["roles"]
    assert got["ids"] == want["ids"]
    assert got["alias_targets"] == want["alias_targets"]


def test_the_live_like_input_differs_from_the_tracked_file_in_the_chat_aliases_only():
    tracked, live_like = raw_config("tracked"), raw_config("live_like")
    assert {key for key in tracked if tracked[key] != live_like[key]} == {"model_aliases"}
    assert {key for key in tracked["model_aliases"]
            if tracked["model_aliases"][key] != live_like["model_aliases"][key]} == {"chat"}
    stable_t, stable_l = tracked["model_aliases"]["chat"]["stable"], live_like["model_aliases"]["chat"]["stable"]
    assert {key for key in {*stable_t, *stable_l} if stable_t.get(key) != stable_l.get(key)} == {
        "default", "fast", "default-fast",
    }
    assert live_like["model_aliases"]["chat"]["openai"] == tracked["model_aliases"]["chat"]["openai"]


def test_the_effective_config_does_not_depend_on_the_scratch_database_path(tmp_path):
    (tmp_path / "one").mkdir()
    one = effective_config(proxy, "tracked", tmp_path / "one" / "admin.db")
    two = effective_config(proxy, "tracked", tmp_path / "two.db")
    assert one == two


def test_first_run_has_no_aliases_or_roles_and_the_goldens_say_so():
    first_run = load_golden()["inputs"]["first_run"]
    # C3: the release ships the alias names with no target, so each one answers "not configured"; no engine, no pattern.
    assert first_run["aliases"] and {(row["kind"], row.get("error")) for row in first_run["aliases"]} == {
        ("stable", "alias_not_configured")}
    assert first_run["models"]["roles"] == []


@pytest.mark.parametrize("name", sorted(INPUT_FILES))
def test_identity_release_change_is_only_the_declared_profile(name, tmp_path):
    import yaml
    release = yaml.safe_load((ROOT / "registry/defaults/identity.yml").read_text())
    before = raw_config(name).get("identity") or {}
    effective = effective_config(proxy, name, tmp_path / "admin.db")
    assert effective["identity"] == {**release, **before}
