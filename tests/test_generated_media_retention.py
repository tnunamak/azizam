"""Scratch-only media-retention checks."""
import fcntl
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest
import yaml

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


@pytest.mark.parametrize("alias", ["cache-link", "cache-shared", "cache-writable", "stage-link", "stage-shared"])
def test_cache_keeps_publishing_when_private_staging_cannot_be_used(tmp_path, alias):
    real_cache = tmp_path / "real"
    real_cache.mkdir(mode=0o755 if alias == "cache-shared" else 0o700)
    if alias == "cache-writable":
        real_cache.chmod(0o777)
    stage = real_cache / ".azizam-media-staging"
    other = tmp_path / "other"
    other.mkdir()
    marker = other / ("stage-" + "d" * 32 + ".part")
    marker.write_bytes(b"do not touch")
    os.utime(marker, (0, 0))
    cache = real_cache
    if alias == "cache-link":
        cache = tmp_path / "cache-link"
        cache.symlink_to(real_cache, target_is_directory=True)
        stage.mkdir(mode=0o700)
    elif alias == "stage-link":
        stage.symlink_to(other, target_is_directory=True)
    else:
        stage.mkdir(mode=0o755 if alias == "stage-shared" else 0o700)
    if not stage.is_symlink():
        staged = stage / marker.name
        staged.write_bytes(b"must stay")
        os.utime(staged, (0, 0))

    name = "a" * 64 + ".png"
    retention.write_asset(cache, name, b"first complete asset")
    retention.write_asset(cache, name, b"replacement")
    assert (real_cache / name).read_bytes() == b"replacement"
    assert stat.S_IMODE((real_cache / name).stat().st_mode) == 0o600
    if alias == "cache-writable":
        assert stat.S_IMODE(real_cache.stat().st_mode) == 0o755
    assert not list(real_cache.glob(".media-*.part"))
    assert retention.prune_staging(cache, now=20 * 86400) == 0
    assert marker.read_bytes() == b"do not touch"
    if not stage.is_symlink():
        assert staged.read_bytes() == b"must stay"


@pytest.mark.parametrize("name", ["ace-music-v1-flash", "sa3-small-sfx", "yue2-song"])
def test_builtin_audio_outputs_are_declared_in_manifests(tmp_path, name):
    base = Path(__file__).resolve().parents[1]
    manifest = yaml.safe_load((base / "manifests/workflows" / f"{name}.yml").read_bytes())
    binding, = manifest["bindings"].values()
    graph = json.loads((base / binding["workflow"]).read_bytes())
    sink = binding["selectors"]["audio"]["node"]
    original = graph[sink]["inputs"]["filename_prefix"]

    assert retention.tag_audio_spill(tmp_path, graph, {}, binding) == (graph, None)
    assert retention.tag_audio_spill(tmp_path, graph, manifest, {"selectors": {}}) == (graph, None)
    tagged, spill = retention.tag_audio_spill(tmp_path, graph, manifest, binding)
    assert spill is not None
    try:
        assert tagged[sink]["inputs"]["filename_prefix"] == f"azizam-transient/{spill.nonce}/output"
        assert graph[sink]["inputs"]["filename_prefix"] == original
    finally:
        spill.close()
    assert retention.local_audio_root("/tmp/engine", "http://127.0.0.1:8188") == Path("/tmp/engine")
    assert retention.local_audio_root("/tmp/engine", "http://192.0.2.1:8188") is None
    assert retention.local_audio_root(None, "http://localhost:8188") is None


def _scratch(tmp_path):
    graph = {"8": {"class_type": "SaveAudio", "inputs": {"filename_prefix": "test"}}}
    manifest = {"annotations": {"azizam.dev/transient-engine-output": "clip"}}
    binding = {"selectors": {"clip": {"node": "8", "from": "output_dir"}}}
    _, spill = retention.tag_audio_spill(tmp_path, graph, manifest, binding)
    assert spill is not None
    return spill, tmp_path / "azizam-transient" / spill.nonce


def test_spill_sweep_ages_out_only_reserved_unlocked_abandoned_outputs(tmp_path):
    now = 20 * 86400
    entries = [_scratch(tmp_path) for _ in range(5)]
    names = [folder / "output_00001_.flac" for _, folder in entries]
    for (spill, folder), output in zip(entries, names):
        output.write_bytes(b"scratch")
        if output != names[2]:
            spill.close()
        os.utime(folder / ".azizam-owner", (0, 0))
        os.utime(output, (0, 0))
    os.utime(names[3], (now, now))
    unmarked = tmp_path / "azizam-transient" / ("f" * 32)
    unmarked.mkdir(mode=0o700)
    unrelated = unmarked / names[0].name
    unrelated.write_bytes(b"unmarked")
    os.utime(unrelated, (0, 0))
    # Do not follow a link or remove an unrelated file in an otherwise reserved directory.
    names[4].unlink()
    names[4].symlink_to(unrelated)

    sweep = retention.AudioSpillSweep()
    try:
        assert sweep.prune(tmp_path, now=now, max_remove=1) == 1
        assert sweep.prune(tmp_path, now=now, max_remove=1) == 1
        # Complete the pass and verify recent, locked and unclassified files remain.
        assert sweep.prune(tmp_path, now=now) == 0
        assert not names[0].exists() and not names[1].exists()
        assert names[2].exists() and names[3].exists() and names[4].is_symlink()
        assert unrelated.read_bytes() == b"unmarked"
    finally:
        entries[2][0].close()


def test_spill_sweep_resumes_a_small_scan_budget(tmp_path):
    a, first = _scratch(tmp_path)
    b, second = _scratch(tmp_path)
    for spill, folder in [(a, first), (b, second)]:
        spill.close()
        os.utime(folder / ".azizam-owner", (0, 0))
        out = folder / "output_00001_.flac"
        out.touch()
        os.utime(out, (0, 0))
    sweep = retention.AudioSpillSweep()
    assert sweep.prune(tmp_path, now=20 * 86400, max_scan=1) == 1
    assert sweep.prune(tmp_path, now=20 * 86400, max_scan=1) == 1
    assert sweep.prune(tmp_path, now=20 * 86400, max_scan=1) == 0


def test_copied_output_cleanup_only_with_exact_durable_copy_and_returned_descriptor(tmp_path):
    root = tmp_path / "engine"
    root.mkdir(mode=0o700)
    lease, spill = _scratch(root)
    nonce = lease.nonce
    key = f"azizam-transient/{nonce}"
    lease.close()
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
