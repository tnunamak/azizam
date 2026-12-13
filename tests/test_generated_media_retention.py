"""Scratch-only media-retention checks."""
import fcntl
import hashlib
import os
from pathlib import Path

import pytest

from gateway import generated_media_retention as retention


def test_old_abandoned_stage_ages_out_but_active_recent_and_library_stay(tmp_path, monkeypatch):
    monkeypatch.setenv("AZIZAM_MEDIA_STAGING_DAYS", "7")
    now = 20 * 86400
    library = tmp_path / ("a" * 64 + ".png")
    retention.write_asset(tmp_path, library.name, b"durable image")
    os.utime(library, (0, 0))
    stage = tmp_path / ".azizam-media-staging"
    old, active, recent = [stage / ("stage-" + s * 32 + ".part") for s in ("a", "b", "c")]
    for p in (old, active, recent):
        p.write_bytes(b"buffer")
        os.utime(p, (0, 0))
    os.utime(recent, (now, now))
    unknown = stage / "owner.notes"
    unknown.write_bytes(b"keep")
    symlink = stage / ("stage-" + "d" * 32 + ".part")
    symlink.symlink_to(library)
    with active.open("r+b") as locked:
        fcntl.flock(locked, fcntl.LOCK_EX)
        assert retention.prune_staging(tmp_path, now=now) == 1
    assert not old.exists()
    assert recent.exists() and active.exists() and unknown.exists() and symlink.is_symlink()
    assert library.read_bytes() == b"durable image"


@pytest.mark.parametrize("kind,prefix", [
    ("SaveAudioAdvanced", "audio/ace-music-v1-flash"),
    ("SaveAudio", "audio/sa3-sfx"),
    ("SaveAudioMP3", "audio/yue2-song"),
])
def test_builtin_audio_outputs_are_tagged_without_overwriting_original_graph(kind, prefix):
    graph = {"8": {"class_type": kind, "inputs": {"filename_prefix": prefix}}}
    tagged, nonce = retention.tag_audio_spill(graph)
    assert nonce and tagged["8"]["inputs"]["filename_prefix"] == f"azizam-transient/{nonce}/output"
    assert graph["8"]["inputs"]["filename_prefix"] == prefix
    assert retention.local_audio_root("/tmp/engine", "http://127.0.0.1:8188", "ComfyUI") == Path("/tmp/engine")
    assert retention.local_audio_root("/tmp/engine", "http://192.0.2.1:8188", "ComfyUI") is None
    assert retention.local_audio_root(None, "http://localhost:8188", "ComfyUI") is None


def test_copied_output_cleanup_only_with_exact_durable_copy_and_returned_descriptor(tmp_path):
    nonce = "a" * 32
    key = f"azizam-transient/{nonce}"
    root = tmp_path / "engine"
    spill = root / key
    spill.mkdir(parents=True)
    raw = b"actual engine audio"
    original = spill / "output_00001_.flac"
    original.write_bytes(raw)
    durable = tmp_path / "durable.flac"
    descriptor = {"type": "output", "subfolder": key, "filename": original.name}
    options = {"raw_digest": hashlib.sha256(raw).hexdigest(), "raw_size": len(raw)}

    assert not retention.remove_copied_audio(root, nonce, descriptor, durable, **options)
    durable.write_bytes(b"converted output")
    assert not retention.remove_copied_audio(root, nonce, descriptor, durable, **options)
    durable.write_bytes(raw)
    assert not retention.remove_copied_audio(root, nonce, {**descriptor, "filename": "../other"}, durable, **options)
    assert not retention.remove_copied_audio(root, nonce, {**descriptor, "type": "temp"}, durable, **options)
    other = spill / "output_00002_.flac"
    other.write_bytes(b"unselected")
    assert retention.remove_copied_audio(root, nonce, descriptor, durable, **options)
    assert not original.exists()
    assert other.read_bytes() == b"unselected" and durable.read_bytes() == raw
