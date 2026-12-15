"""Slice 2 of live transcription (docs/design/REALTIME_TRANSCRIPTION.md, section 10): the real engine as data.

The release defaults name no engine and no service, so the data of this slice is an owner edit: a sparse mapping the
owner applies through the config API and the service registry. ``tests/fixtures/realtime/slice2_owner_edit.yml`` is that
mapping. These tests merge it over the deployment fixture, run the real boot path and hold what a dictation app sees to
a golden. A last test holds the slice to data: its commits change no Python file outside ``tests/``.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import proxy  # noqa: E402
from gateway import stable_aliases  # noqa: E402
from tests import config_homes_golden as golden_tools  # noqa: E402

OVERLAY = ROOT / "tests" / "fixtures" / "realtime" / "slice2_owner_edit.yml"
ALIAS_GOLDEN = ROOT / "tests" / "fixtures" / "realtime" / "slice2_transcription_aliases.json"
SLICE_TRAILER = "Slice: realtime-transcription-2"
SLICE_BASE = "7aa5a151f"   # the last commit of slice 1


@pytest.fixture(scope="module")
def effective(tmp_path_factory):
    raw = golden_tools.raw_config("tracked")
    golden_tools._merge(raw, yaml.safe_load(OVERLAY.read_text(encoding="utf-8")))
    scratch = tmp_path_factory.mktemp("realtime-slice2")
    original = golden_tools.raw_config
    golden_tools.raw_config = lambda name: copy.deepcopy(raw)
    try:
        return golden_tools.effective_config(proxy, "slice2", scratch / "admin.db")
    finally:
        golden_tools.raw_config = original


def _resolve(effective, name: str):
    from unittest.mock import patch

    with patch.object(proxy, "config", effective):
        return stable_aliases.resolve_alias(effective["model_aliases"], "transcriptions", name,
                                            engine_available=proxy._alias_engine_available_for("transcriptions"))


def test_the_nemotron_service_declares_its_live_route(effective):
    live = effective["backends"]["stt-nemotron"]["live_transcription"]
    assert live == {"protocol": "live-pcm-sse", "path": "/v1/audio/transcriptions/live",
                    "model": "nemotron-3.5-asr-streaming-0.6b-stream", "input_rate": 16000, "max_sessions": 1}


def test_the_declared_protocol_is_a_shipped_description():
    description = yaml.safe_load((ROOT / "registry" / "protocols" / "live-pcm-sse.yml").read_text(encoding="utf-8"))
    assert description["id"] == "live-pcm-sse" and "stt.live" in description["operations"]


def test_gpt_live_transcribe_is_an_engine_row_on_the_nemotron_service_without_server_vad(effective):
    resolution = _resolve(effective, "gpt-live-transcribe")
    assert resolution.service == "stt-nemotron"
    assert resolution.engine_spec["realtime_turn_detection"] == "none"
    assert resolution.fallbacks == ()   # a live request never falls to an engine that cannot stream


def test_gpt_transcribe_is_the_quality_tier(effective):
    resolution = _resolve(effective, "gpt-transcribe")
    assert resolution.chain[-2:] == ("stt-quality", "parakeet-gpu")
    assert [engine for engine, _service in resolution.fallbacks] == ["parakeet", "canary"]


def test_the_older_openai_names_still_resolve_as_before(effective):
    assert _resolve(effective, "gpt-4o-mini-transcribe").chain[-2:] == ("stt-fast", "nemotron-streaming")
    assert _resolve(effective, "gpt-4o-transcribe").chain[-2:] == ("stt-quality", "parakeet-gpu")


def test_the_transcription_alias_table_is_the_golden(effective):
    rows = [row for row in golden_tools.alias_table(proxy, effective) if row["operation"] == "transcriptions"]
    actual = json.dumps(rows, indent=1, sort_keys=True, ensure_ascii=False)
    if not ALIAS_GOLDEN.exists():
        pytest.fail(f"no golden yet; the table is:\nGOLDEN-BEGIN\n{actual}\nGOLDEN-END")
    assert rows == json.loads(ALIAS_GOLDEN.read_text(encoding="utf-8")), f"the table is now:\nGOLDEN-BEGIN\n{actual}\nGOLDEN-END"


def _slice_files() -> list[str] | None:
    """The files the slice's commits change, or None when this tree has no history to read."""
    if shutil.which("git") is None:
        return None
    base = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"{SLICE_BASE}^{{commit}}"],
                          capture_output=True, text=True)
    if base.returncode != 0:
        return None
    shas = subprocess.run(["git", "-C", str(ROOT), "log", "--format=%H", f"--grep=^{SLICE_TRAILER}$", f"{SLICE_BASE}..HEAD"],
                          capture_output=True, text=True, check=True).stdout.split()
    files: list[str] = []
    for sha in shas:
        files += subprocess.run(["git", "-C", str(ROOT), "diff-tree", "--no-commit-id", "--name-only", "-r", sha],
                                capture_output=True, text=True, check=True).stdout.split()
    return files


def test_the_slice_changes_no_python_file_outside_tests():
    files = _slice_files()
    if files is None:
        pytest.skip("this tree has no git history to read")
    assert files, f"no commit carries the trailer '{SLICE_TRAILER}'"
    stray = [name for name in files if name.endswith(".py") and not name.startswith("tests/")]
    assert stray == [], f"slice 2 is data only; these Python files are outside tests/: {stray}"
