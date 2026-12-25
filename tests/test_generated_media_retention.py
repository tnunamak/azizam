"""Scratch-only media-retention checks."""
import fcntl
import hashlib
import io
import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from gateway import generated_media_retention as retention, media_metadata, private_io
from tests.test_adapter_differential import _png


def _staging_name(char):
    return f".azizam-atomic-write-{char * 32}.tmp"


@pytest.mark.parametrize("copy_stream", [False, True])
def test_asset_publication_leaves_only_finished_file_and_locks_pending_bytes(tmp_path, monkeypatch, copy_stream):
    library = tmp_path / ("a" * 64 + ".png")
    private_io.atomic_write_bytes(library, b"existing")
    assert [p.name for p in tmp_path.iterdir()] == [library.name]
    replace = os.replace
    seen = []

    def check_atomic_publish(source, target):
        source = Path(source)
        assert source.parent == tmp_path
        assert source.name.startswith(f".{library.name}.") and source.name.endswith(".tmp")
        assert source.read_bytes() == b"durable image"
        os.utime(source, (0, 0))
        assert retention.prune_staging(tmp_path, now=20 * 86400) == 0
        with source.open("rb") as candidate:
            with pytest.raises(BlockingIOError):
                fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert library.read_bytes() == b"existing"
        seen.append(source)
        return replace(source, target)

    monkeypatch.setattr(private_io.os, "replace", check_atomic_publish)
    if copy_stream:
        private_io.atomic_copy_stream(io.BytesIO(b"durable image"), library)
    else:
        private_io.atomic_write_bytes(library, b"durable image")
    assert len(seen) == 1
    assert list(tmp_path.iterdir()) == [library]
    assert library.read_bytes() == b"durable image"
    assert stat.S_IMODE(library.stat().st_mode) == 0o600


def test_write_asset_keeps_the_private_publication_seam(tmp_path):
    name = "a" * 64 + ".png"
    retention.write_asset(tmp_path, name, b"asset")
    assert list(tmp_path.iterdir()) == [tmp_path / name]
    assert (tmp_path / name).read_bytes() == b"asset"
    assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600
    with pytest.raises(ValueError, match="invalid asset filename"):
        retention.write_asset(tmp_path, "../not-an-asset", b"outside")
    assert not (tmp_path.parent / "not-an-asset").exists()


def test_only_old_owned_unlocked_regular_staging_is_reclaimed(tmp_path, monkeypatch):
    monkeypatch.setenv("AZIZAM_MEDIA_STAGING_DAYS", "7")
    now = 20 * 86400
    library = tmp_path / ("a" * 64 + ".png")
    private_io.atomic_write_bytes(library, b"durable image")
    os.utime(library, (0, 0))
    old, active, recent, symlink, directory, hardlink, shared = [
        tmp_path / _staging_name(char) for char in "abcdef0"
    ]
    legacy = tmp_path / (".png." + "f" * 32 + ".tmp")
    unknown = tmp_path / ".azizam-atomic-write-not-a-nonce.tmp"
    old_asset_stage = tmp_path / f".{library.name}.deadbeef.tmp"
    for p in (old, active, recent, legacy, unknown, shared, old_asset_stage):
        private_io.atomic_write_bytes(p, b"buffer")
        os.utime(p, (0, 0))
    os.utime(recent, (now, now))
    symlink.symlink_to(library)
    directory.mkdir()
    os.utime(directory, (0, 0))
    hardlink.hardlink_to(library)
    shared.chmod(0o644)

    with active.open("rb") as locked:
        fcntl.flock(locked, fcntl.LOCK_EX)
        assert retention.prune_staging(tmp_path, now=now) == 2
    assert not old.exists() and not old_asset_stage.exists()
    assert all(p.exists() for p in (recent, active, legacy, unknown, directory, hardlink, shared))
    assert symlink.is_symlink()
    assert library.read_bytes() == b"durable image"


@pytest.mark.parametrize("variant", ["leaf-link", "ancestor-link", "shared", "shared-writable"])
def test_sweep_does_not_follow_aliases_or_touch_nonprivate_directories(tmp_path, variant):
    real_parent = tmp_path / "directory"
    real_parent.mkdir(mode=0o700)
    real_cache = real_parent / "cache"
    cache = real_cache
    real_cache.mkdir(mode=0o755 if variant == "shared" else 0o700)
    old = real_cache / _staging_name("a")
    old.touch(mode=0o600)
    os.utime(old, (0, 0))
    if variant in {"leaf-link", "ancestor-link"}:
        alias = tmp_path / "alias"
        alias.symlink_to(real_parent if variant == "ancestor-link" else real_cache, target_is_directory=True)
        cache = alias / "cache" if variant == "ancestor-link" else alias
    elif variant == "shared-writable":
        real_cache.chmod(0o777)
    assert retention.prune_staging(cache, now=20 * 86400) == 0
    assert old.exists()


@pytest.mark.parametrize("name, result", [
    ("ace-music-v1-flash", "audio"), ("sa3-small-sfx", "audio"), ("yue2-song", "audio"), ("ideogram-4.6", "image"),
    ("krea2-turbo", "image"), ("qwen-image-2.1-edit", "image"), ("seedvr2-upscale", "image"),
])
def test_release_permission_uses_exact_definition_with_or_without_pin(tmp_path, name, result):
    from types import SimpleNamespace

    from gateway.engine_protocol import output_spill_policy
    from gateway.pinned_definitions import PINNED_MANIFEST_FIELDS, PinnedDefinitions

    base = Path(__file__).resolve().parents[1]
    manifest = yaml.safe_load((base / "manifests/workflows" / f"{name}.yml").read_bytes())
    binding_key, = manifest["bindings"]
    binding = manifest["bindings"][binding_key]
    graph_bytes = (base / binding["workflow"]).read_bytes()
    graph = json.loads(graph_bytes)
    sink = binding["selectors"][result]["node"]
    original = graph[sink]["inputs"]["filename_prefix"]
    pin = PinnedDefinitions(
        envelope=SimpleNamespace(source_id=manifest["id"]),
        contract={key: manifest[key] for key in PINNED_MANIFEST_FIELDS},
        binding=binding,
        template=graph_bytes,
    )
    pinned_manifest = pin.manifest(binding_key)
    output = output_spill_policy.reviewed_output(manifest["id"], binding, graph)
    assert output == result
    assert output_spill_policy.reviewed_output(
        pinned_manifest["id"], pinned_manifest["bindings"][binding_key], pin.graph(),
    ) == output
    assert output_spill_policy.reviewed_output("owner.custom", binding, graph) is None
    assert output_spill_policy.reviewed_output(manifest["id"], {**binding, "selectors": {}}, graph) is None
    altered = {**graph, sink: {**graph[sink], "inputs": {**graph[sink]["inputs"], "filename_prefix": "other"}}}
    assert output_spill_policy.reviewed_output(manifest["id"], binding, altered) is None

    assert retention.tag_spill(tmp_path, graph, binding, output=None) == (graph, None)
    assert retention.tag_spill(tmp_path, graph, {"selectors": {}}, output=output) == (graph, None)
    assert not (tmp_path / "azizam-transient").exists()
    tagged, spill = retention.tag_spill(tmp_path, graph, binding, output=output)
    assert spill is not None
    try:
        assert tagged[sink]["inputs"]["filename_prefix"] == f"azizam-transient/{spill.nonce}/output"
        assert graph[sink]["inputs"]["filename_prefix"] == original
    finally:
        spill.close()
    assert retention.local_output_root("/tmp/engine", "http://127.0.0.1:8188") == Path("/tmp/engine")
    assert retention.local_output_root("/tmp/engine", "http://192.0.2.1:8188") is None
    assert retention.local_output_root(None, "http://localhost:8188") is None


def test_reviewed_audio_root_requires_explicit_operator_setting(monkeypatch):
    from gateway.engine_protocol import output_spill_policy

    setting = "AZIZAM_COMFY_SPILL_OUTPUT_ROOT"
    monkeypatch.delenv(setting, raising=False)
    assert output_spill_policy.configured_output_root() is None
    monkeypatch.setenv(setting, "/private/output")
    assert output_spill_policy.configured_output_root() == "/private/output"


@pytest.mark.parametrize("invalid", [
    None,
    "wrong",
    "output_root_env: UNRELATED\nworkflows: {}",
    "output_root_env: AZIZAM_FAKE_OUTPUT_ROOT\nworkflows: {audio: {definition: bad, output: clip}}",
    "output_root_env: AZIZAM_FAKE_OUTPUT_ROOT\nworkflows:\n  audio: []\n  audio: {}",
    "output_root_env: AZIZAM_FAKE_OUTPUT_ROOT\nworkflows: {audio: {definition: sha256:" + "0" * 64 + ", output: true}}",
    "output_root_env: AZIZAM_FAKE_OUTPUT_ROOT\nworkflows: {audio: {definition: sha256:" + "0" * 64 + ", output: clip, other: true}}",
])
def test_missing_or_invalid_release_policy_denies_spills(tmp_path, monkeypatch, invalid):
    from gateway.engine_protocol import output_spill_policy

    source = tmp_path / "policy.yml"
    if invalid is not None:
        source.write_text(invalid, encoding="utf-8")
    monkeypatch.setattr(output_spill_policy, "_POLICY", source)
    monkeypatch.setenv("AZIZAM_FAKE_OUTPUT_ROOT", "/fixture/output")
    output_spill_policy._release_policy.cache_clear()
    try:
        assert output_spill_policy._release_policy() == (None, {})
        assert output_spill_policy.configured_output_root() is None
        assert output_spill_policy.reviewed_output("audio", {}, {}) is None
    finally:
        output_spill_policy._release_policy.cache_clear()


def test_only_the_exact_shipped_graph_adapter_owns_local_layout():
    from types import SimpleNamespace

    from gateway.engine_protocol import node_graph
    from gateway.engine_protocol.adapter import AdapterOrigin
    from gateway.engine_protocol.description import shipped_for_implementation

    origin = AdapterOrigin.of(shipped_for_implementation("graph_submission"))
    assert node_graph.owns_shipped_output_layout(SimpleNamespace(built_from=origin))
    assert not node_graph.owns_shipped_output_layout(SimpleNamespace(built_from=origin._replace(protocol_revision="other")))
    assert not node_graph.owns_shipped_output_layout(SimpleNamespace())


PICTURE = _png()


def _held(tmp_path):
    """The Library's file of PICTURE, by digest, as the sweep asks for it."""
    clean = media_metadata.strip_metadata(PICTURE, ".png")
    digest = hashlib.sha256(clean).hexdigest()
    file = tmp_path / f"{digest}.png"
    file.write_bytes(clean)
    return {digest: file}.get


def _scratch(tmp_path):
    graph = {"8": {"class_type": "SaveAudio", "inputs": {"filename_prefix": "test"}}}
    binding = {"selectors": {"clip": {"node": "8", "from": "output_dir"}}}
    _, spill = retention.tag_spill(tmp_path, graph, binding, output="clip")
    assert spill is not None
    return spill, tmp_path / "azizam-transient" / spill.nonce


def test_spill_sweep_ages_out_only_reserved_unlocked_abandoned_outputs(tmp_path):
    now = 20 * 86400
    entries = [_scratch(tmp_path) for _ in range(5)]
    names = [folder / "output_00001_.png" for _, folder in entries]
    library = _held(tmp_path)
    for (spill, folder), output in zip(entries, names):
        output.write_bytes(PICTURE)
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

    sweep = retention.OutputSpillSweep()
    try:
        assert sweep.prune(tmp_path, library=library, now=now, max_remove=1) == 1
        assert sweep.prune(tmp_path, library=library, now=now, max_remove=1) == 1
        # Complete the pass and verify recent, locked and unclassified files remain.
        assert sweep.prune(tmp_path, library=library, now=now) == 0
        assert not names[0].exists() and not names[1].exists()
        assert names[2].exists() and names[3].exists() and names[4].is_symlink()
        assert unrelated.read_bytes() == b"unmarked"
    finally:
        entries[2][0].close()


def test_an_output_folder_others_can_write_to_is_refused_and_said_once(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(retention, "_UNUSABLE_ROOTS", set())
    root = tmp_path / "engine"
    root.mkdir()
    root.chmod(0o775)
    graph = {"8": {"class_type": "SaveAudio", "inputs": {"filename_prefix": "test"}}}
    binding = {"selectors": {"clip": {"node": "8", "from": "output_dir"}}}
    for _ in range(2):
        assert retention.tag_spill(root, graph, binding, output="clip") == (graph, None)
    said = [record.getMessage() for record in caplog.records]
    assert len(said) == 1 and "not shared-writable" in said[0]
    assert list(root.iterdir()) == []


def test_spill_sweep_resumes_a_small_scan_budget(tmp_path):
    a, first = _scratch(tmp_path)
    b, second = _scratch(tmp_path)
    for spill, folder in [(a, first), (b, second)]:
        spill.close()
        os.utime(folder / ".azizam-owner", (0, 0))
        out = folder / "output_00001_.png"
        out.write_bytes(PICTURE)
        os.utime(out, (0, 0))
    library = _held(tmp_path)
    sweep = retention.OutputSpillSweep()
    assert sweep.prune(tmp_path, library=library, now=20 * 86400, max_scan=1) == 1
    assert sweep.prune(tmp_path, library=library, now=20 * 86400, max_scan=1) == 1
    assert sweep.prune(tmp_path, library=library, now=20 * 86400, max_scan=1) == 0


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
    clean = b"the same sound without the engine's embedded prompt"
    options = {"raw_digest": hashlib.sha256(raw).hexdigest(), "raw_size": len(raw),
               "durable_digest": hashlib.sha256(clean).hexdigest()}

    assert not retention.remove_copied_output(root, nonce, descriptor, durable, **options)
    for damaged in (b"", clean[:-1], b"some other file"):  # an empty, cut short or different Library file proves nothing
        durable.write_bytes(damaged)
        assert not retention.remove_copied_output(root, nonce, descriptor, durable, **options)
    durable.write_bytes(clean)
    original.write_bytes(raw + b"!")  # not what the gateway fetched
    assert not retention.remove_copied_output(root, nonce, descriptor, durable, **options)
    original.write_bytes(raw)
    assert not retention.remove_copied_output(root, nonce, {**descriptor, "filename": "../other"}, durable, **options)
    assert not retention.remove_copied_output(root, nonce, {**descriptor, "type": "temp"}, durable, **options)
    other = spill / "output_00002_.flac"
    other.write_bytes(b"unselected")
    assert retention.remove_copied_output(root, nonce, descriptor, durable, **options)
    assert not original.exists()
    assert other.read_bytes() == b"unselected" and durable.read_bytes() == clean
