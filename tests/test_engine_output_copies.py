"""The engine's own copy of a finished result: it goes once the Library holds the result whole, and in every other case it stays.

Pictures of the old image route and every file of the node-graph runner (videos, results of workflows the owner added) take
the same path: a folder of the round, then ``release_copies``. Songs have their own test in ``test_audio_route_selectors``."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest

import proxy
from gateway import generated_media_retention as retention, media_metadata
from gateway.engine_protocol import jobs as protocol_jobs
from tests.support.video_rig import World, drive, run as run_video, settled
from tests.test_adapter_differential import _png
from tests.test_image_video_route_selectors import IMAGE_BODY, build, entry, history

NONCE = "c" * 32
YEAR = 365 * 86400
GRAPH = {"7": {"class_type": "Decode", "inputs": {}}, "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "mine/red barn"}}}
BINDING = {"selectors": {"picture": {"node": "9", "key": "images", "from": "output_dir"}}}


def picture() -> bytes:
    """What the engine saves: the picture with the graph, prompt included, in its text chunks."""
    return media_metadata.embed_png_text(_png(), {"prompt": '{"6": "a red barn"}'})


# ------------------------------------------------------------------------------------------------ the proof before a removal


class Saved:
    """One finished round: the engine's file in the round's folder, and the Library's file."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "engine"
        self.root.mkdir(mode=0o700)
        graph = retention.private_outputs(self.root, GRAPH, BINDING)
        prefix = graph["9"]["inputs"]["filename_prefix"]
        self.raw = picture()
        self.file = self.root / f"{prefix}_00001_.png"
        self.file.write_bytes(self.raw)
        self.entry = {"filename": self.file.name, "subfolder": prefix.rpartition("/")[0], "type": "output"}
        clean = media_metadata.strip_metadata(self.raw, ".png")
        self.digest = hashlib.sha256(clean).hexdigest()
        self.library = tmp_path / f"{self.digest}.png"
        self.library.write_bytes(clean)
        self.stored = {self.digest: self.library}

    def release(self, *entries: dict) -> int:
        copies = [retention.EngineCopy(self.root, item, self.raw) for item in entries or (self.entry,)]
        return retention.release_copies(copies, self.stored, lock=nullcontext())


@pytest.fixture
def saved(tmp_path: Path) -> Saved:
    return Saved(tmp_path)


def test_a_result_the_library_holds_whole_leaves_the_engines_folder(saved: Saved):
    assert saved.raw != saved.library.read_bytes(), "the stored file has no embedded prompt, so the two files differ"
    assert saved.release() == 1
    assert not saved.file.parent.exists() and saved.library.exists()


def test_only_the_named_file_goes(saved: Saved):
    beside = saved.file.with_name("notes from another program.png")
    beside.write_bytes(saved.raw)
    in_the_open = saved.root / "red barn_00001_.png"
    in_the_open.write_bytes(saved.raw)
    assert saved.release() == 1
    assert beside.exists() and in_the_open.exists() and not saved.file.exists()


def not_stored(saved): saved.stored.clear()
def library_file_gone(saved): saved.library.unlink()
def library_file_cut_short(saved): saved.library.write_bytes(saved.library.read_bytes()[:-1])
def library_file_empty(saved): saved.library.write_bytes(b"")
def library_file_other_bytes(saved): saved.library.write_bytes(b"x" * saved.library.stat().st_size)
def engine_file_changed(saved): saved.file.write_bytes(saved.raw + b"!")
def engine_file_written_over(saved): saved.file.write_bytes(b"y" * len(saved.raw))
def fetched_file_unreadable(saved): saved.raw = b"not a picture"


def stored_in_another_form(saved):
    saved.stored = {hashlib.sha256(b"webp").hexdigest(): saved.library}


def engine_file_is_a_link(saved):
    real = saved.root / "real.png"
    saved.file.rename(real)
    saved.file.symlink_to(real)


def engine_file_has_a_second_name(saved): (saved.root / "second.png").hardlink_to(saved.file)


def library_file_is_the_engines_file(saved):
    saved.raw = saved.library.read_bytes()
    saved.file.unlink()
    saved.file.symlink_to(saved.library)


def folder_open_to_others(saved): saved.root.chmod(0o777)


@pytest.mark.parametrize("break_it", [
    not_stored, library_file_gone, library_file_cut_short, library_file_empty, library_file_other_bytes, engine_file_changed,
    engine_file_written_over, fetched_file_unreadable, stored_in_another_form, engine_file_is_a_link,
    engine_file_has_a_second_name, library_file_is_the_engines_file, folder_open_to_others], ids=lambda case: case.__name__)
def test_without_the_whole_proof_the_engines_file_stays(saved: Saved, break_it):
    break_it(saved)
    assert saved.release() == 0
    assert saved.file.exists()


def test_a_file_that_several_outputs_name_stays(saved: Saved):
    assert saved.release(saved.entry, dict(saved.entry)) == 0
    assert saved.file.exists()


@pytest.mark.parametrize("change", [{"type": "temp"}, {"subfolder": ""}, {"subfolder": "mine"}, {"subfolder": None},
                                    {"subfolder": "azizam-transient/../azizam-transient/" + NONCE}, {"filename": "../red barn_00001_.png"},
                                    {"filename": None}])
def test_an_entry_that_is_not_a_file_of_the_rounds_own_folder_removes_nothing(saved: Saved, change):
    by_hand = saved.root / saved.file.name
    by_hand.write_bytes(saved.raw)
    assert saved.release({**saved.entry, **change}) == 0
    assert saved.file.exists() and by_hand.exists()


def test_a_folder_that_is_not_there_removes_nothing(saved: Saved, tmp_path: Path):
    copy = retention.EngineCopy(tmp_path / "elsewhere", saved.entry, saved.raw)
    assert retention.release_copies([copy], saved.stored, lock=nullcontext()) == 0
    assert saved.file.exists()


def test_the_sweep_never_removes_a_result_nobody_released(saved: Saved):
    """A run that stopped between its steps leaves the file; no later clean-up may take it for scratch."""
    os.utime(saved.file, (0, 0))
    os.utime(saved.file.parent, (0, 0))
    assert retention.OutputSpillSweep().prune(saved.root, library=saved.stored.get, now=saved.library.stat().st_mtime + YEAR) == 0
    assert saved.file.read_bytes() == saved.raw


def test_the_sweep_takes_the_empty_folder_of_an_old_round(tmp_path: Path):
    retention.private_outputs(tmp_path, GRAPH, BINDING)
    folder, = (tmp_path / "azizam-transient").iterdir()
    made = folder.stat().st_mtime
    retention.OutputSpillSweep().prune(tmp_path, now=made + 6 * 86400)
    assert folder.exists()
    retention.OutputSpillSweep().prune(tmp_path, now=made + 8 * 86400)
    assert not folder.exists()


# ------------------------------------------------------------------------------------------------ the clean-up after seven days


@pytest.fixture
def left(tmp_path: Path) -> Saved:
    """A result of a built-in workflow that is still in the engine's marked folder when its grace ends."""
    saved = Saved(tmp_path)
    saved.file.unlink()
    saved.file.parent.rmdir()
    graph, spill = retention.tag_spill(saved.root, GRAPH, BINDING, output="picture")
    spill.close()
    saved.file = saved.root / f"{graph['9']['inputs']['filename_prefix']}_00001_.png"
    saved.file.write_bytes(saved.raw)
    return saved


def clean_up(saved: Saved, library, sweep=None) -> tuple[int, tuple[int, int]]:
    sweep = sweep or retention.OutputSpillSweep()
    removed = sweep.prune(saved.root, library=library, now=time.time() + 8 * 86400)
    return removed, sweep.kept


def test_the_clean_up_removes_an_old_file_that_the_library_holds(left: Saved):
    assert clean_up(left, left.stored.get) == (1, (0, 0))
    assert not left.file.parent.exists() and left.library.exists()


def unreadable(digest):
    raise PermissionError("the Library cannot be read")


@pytest.mark.parametrize("break_it, library", [
    (not_stored, None), (library_file_gone, None), (library_file_cut_short, None), (library_file_empty, None),
    (library_file_other_bytes, None), (lambda saved: None, unreadable)],
    ids=["not held", "file gone", "cut short", "empty", "other bytes", "unreadable"])
def test_the_clean_up_keeps_and_counts_an_old_file_without_the_proof(left: Saved, break_it, library):
    break_it(left)
    assert clean_up(left, library or left.stored.get) == (0, (1, len(left.raw)))
    assert left.file.read_bytes() == left.raw


def test_the_clean_up_without_a_library_removes_nothing(left: Saved):
    assert retention.OutputSpillSweep().prune(left.root, now=time.time() + 8 * 86400) == 0
    assert left.file.exists()


def test_a_file_that_stayed_goes_when_the_library_has_it_later(left: Saved):
    sweep = retention.OutputSpillSweep()
    assert clean_up(left, {}.get, sweep) == (0, (1, len(left.raw)))
    assert clean_up(left, left.stored.get, sweep) == (1, (0, 0))


def test_the_count_includes_old_files_of_the_other_rounds(saved: Saved):
    assert clean_up(saved, saved.stored.get) == (0, (1, len(saved.raw)))


@pytest.mark.parametrize("held", [True, False])
def test_the_gateways_clean_up_asks_the_library_and_says_what_stays(left: Saved, monkeypatch, capsys, held):
    cache = left.library.parent / "library"
    cache.mkdir(mode=0o700)
    if held:
        left.library.rename(cache / left.library.name)
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", cache)
    monkeypatch.setattr(proxy, "_OUTPUT_SPILL_SWEEP", retention.OutputSpillSweep())
    monkeypatch.setattr(proxy, "_managed_spill_root", lambda adapter, *, endpoint, capability: left.root)
    monkeypatch.setenv("AZIZAM_COMFY_SPILL_OUTPUT_ROOT", str(left.root))
    for path in (left.file, left.file.with_name(".azizam-owner")):
        os.utime(path, (0, 0))
    for _ in range(2):
        asyncio.run(proxy._prune_media_staging(cache))
    said = [line for line in capsys.readouterr().out.splitlines() if "engine output files" in line]
    assert left.file.exists() is not held
    assert len(said) == 1, "the same count is not said again at every pass"
    assert said[0].startswith("[proxy] reclaimed 1 " if held else "[proxy] kept 1 ")


# ------------------------------------------------------------------------------------------------ the folder of one round


def test_each_round_has_its_own_folder_and_the_file_keeps_its_name(tmp_path: Path):
    prefixes = [retention.private_outputs(tmp_path, GRAPH, BINDING)["9"]["inputs"]["filename_prefix"] for _ in range(2)]
    assert len(set(prefixes)) == 2
    assert all(prefix.startswith("azizam-transient/") and prefix.endswith("/red barn") for prefix in prefixes)
    assert GRAPH["9"]["inputs"]["filename_prefix"] == "mine/red barn", "the caller's graph is not changed"


@pytest.mark.parametrize("prefix", ["", "mine/", "..", ".hidden", "a\nb"])
def test_a_name_that_is_no_plain_file_name_never_leaves_the_rounds_folder(tmp_path: Path, prefix):
    graph = {**GRAPH, "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": prefix}}}
    made = retention.private_outputs(tmp_path, graph, BINDING)
    assert made is graph if not prefix else made["9"]["inputs"]["filename_prefix"].endswith("/output")


@pytest.mark.parametrize("graph, binding", [
    ({**GRAPH, "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": ["7", 0]}}}, BINDING),
    ({"7": GRAPH["7"]}, BINDING), (GRAPH, {}),
    (GRAPH, {"selectors": {"picture": {"node": "9", "key": "images", "from": "temp_dir"}}})])
def test_a_graph_whose_output_name_is_not_spelled_out_runs_as_it_is(tmp_path: Path, graph, binding):
    assert retention.private_outputs(tmp_path, graph, binding) is graph
    assert list(tmp_path.iterdir()) == []


def test_a_folder_the_gateway_may_not_use_leaves_the_graph_as_it_is(tmp_path: Path):
    assert retention.private_outputs(tmp_path / "missing", GRAPH, BINDING) is GRAPH


# ------------------------------------------------------------------------------------------------ videos, through the runner


@lru_cache(maxsize=1)
def clip_with_sound() -> bytes:
    """A small video as an engine saves it: sound, and the prompt in a container tag."""
    made = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=16x16:d=0.4:r=5", "-f", "lavfi", "-i",
         "sine=duration=0.4", "-shortest", "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-metadata", "comment=a red barn",
         "-movflags", "frag_keyframe+empty_moov+use_metadata_tags", "-f", "mp4", "pipe:1"], capture_output=True, check=True)
    return made.stdout


def make_video(tmp_path: Path, *, prepare=None, end: str = "succeeded", **body) -> Path:
    """Make one video whose engine really writes the file where the submitted graph says. Returns that file's path."""
    root = tmp_path / "engine-output"
    root.mkdir(mode=0o700)
    written: list[Path] = []
    asked: list[int] = []
    release = retention.release_copies

    def noted(*args, **kwargs):
        try:
            return release(*args, **kwargs)
        finally:
            asked.append(1)

    async def exercise(world: World):
        world.rig.set(proxy, "_local_engine_output", lambda adapter, endpoint: root)
        world.rig.set(retention, "release_copies", noted)
        world.engine.clip = clip_with_sound()
        if prepare is not None:
            prepare(world.rig)
        video = await world.create(**body)
        prefix = json.loads(world.engine.calls("POST", "/prompt")[0].content)["prompt"]["60"]["inputs"]["filename_prefix"]
        written.append(root / f"{prefix}_00001_.mp4")
        written[0].write_bytes(world.engine.clip)
        written[0].with_name("preview.png").write_bytes(b"an intermediate file")
        world.engine.outputs = {"60": {"images": [
            {"filename": written[0].name, "subfolder": prefix.rpartition("/")[0], "type": "output"}]}}
        await drive(world, video, "completed", wait=False)
        assert (await settled(world, video)).status == end
        if end != "succeeded":
            assert asked == []
            return
        deadline = time.monotonic() + 10
        while not asked:        # the removal comes after the commit that ended the job
            assert time.monotonic() < deadline, "the finished run never asked for the removal"
            await asyncio.sleep(0.005)
        assert (await world.content(video)).status_code == 200 and len(world.video_files()) == 1

    run_video(tmp_path, exercise)
    assert written[0].with_name("preview.png").exists(), "a file the run did not return is never touched"
    return written[0]


def test_a_stored_video_leaves_the_engines_folder(tmp_path: Path):
    assert not make_video(tmp_path).exists()


def test_a_video_stored_without_its_sound_keeps_the_engines_file(tmp_path: Path):
    assert make_video(tmp_path, extensions={"com.azizam.video": {"audio": False}}).read_bytes() == clip_with_sound()


def refuse(*args, **kwargs):
    raise OSError("no space left on the disk")


@pytest.mark.parametrize("module, step", [(proxy, "store_asset_bytes"), (protocol_jobs, "_commit_bundle")], ids=["store", "commit"])
def test_a_video_whose_store_or_commit_failed_keeps_the_engines_file(tmp_path: Path, module, step):
    kept = make_video(tmp_path, end="failed", prepare=lambda rig: rig.set(module, step, refuse))
    assert kept.read_bytes() == clip_with_sound()


def test_a_removal_that_breaks_never_fails_a_finished_video(tmp_path: Path):
    kept = make_video(tmp_path, prepare=lambda rig: rig.set(retention, "remove_copied_output", refuse))
    assert kept.read_bytes() == clip_with_sound()


# ------------------------------------------------------------------------------------------------ pictures, through the old route


def make_picture(tmp_path: Path, *, reviewed: bool, prepare=None, status: int = 200, **body) -> Path:
    """Make one picture by a workflow the release reviewed, or by one the owner added. Returns the engine's file."""
    root, raw, folder = tmp_path / "engine-output", picture(), f"azizam-transient/{NONCE}"
    root.mkdir(mode=0o700)
    file = root / folder / "output_00001_.png"
    answer = history({"9": {"images": [{**entry(file.name, "output"), "subfolder": folder}]}})
    rig, made = build(tmp_path, answer, (raw, "image/png"))
    try:
        made.set(proxy, "_managed_spill_root", lambda adapter, *, endpoint, capability: root)
        made.set(retention, "uuid4", lambda: SimpleNamespace(hex=NONCE))
        if not reviewed:
            made.set(proxy, "_picture_spill_output", lambda manifest, capability: None)
        used = "tag_spill" if reviewed else "private_outputs"
        tag = getattr(retention, used)

        def tag_and_save(*args, **kwargs):
            graph = tag(*args, **kwargs)
            file.write_bytes(raw)
            return graph

        made.set(retention, used, tag_and_save)
        if prepare is not None:
            prepare(made)
        if reviewed:
            made.monkeypatch.setenv("AZIZAM_COMFY_SPILL_OUTPUT_ROOT", str(root))
        answered = asyncio.run(made.call("POST", "/v1/images/generations", label="generate", json_body={**IMAGE_BODY, **body}))
        assert answered.status_code == status, answered.text
    finally:
        rig.__exit__(None, None, None)
    return file


@pytest.mark.parametrize("reviewed", [True, False], ids=["built-in", "added"])
def test_a_stored_picture_leaves_the_engines_folder(tmp_path: Path, reviewed):
    assert not make_picture(tmp_path, reviewed=reviewed).exists()


@pytest.mark.parametrize("reviewed", [True, False], ids=["built-in", "added"])
def test_a_picture_delivered_in_another_format_keeps_the_engines_file(tmp_path: Path, reviewed):
    assert make_picture(tmp_path, reviewed=reviewed, output_format="webp").read_bytes() == picture()


def test_a_picture_that_was_not_stored_keeps_the_engines_file(tmp_path: Path):
    kept = make_picture(tmp_path, reviewed=False, status=502, prepare=lambda made: made.set(proxy, "store_workflow_output", refuse))
    assert kept.read_bytes() == picture()


def test_no_setting_means_no_folder_and_no_removal(monkeypatch):
    adapter = proxy._graph_adapter(proxy._GRAPH_CAPABILITY)
    monkeypatch.delenv("AZIZAM_COMFY_SPILL_OUTPUT_ROOT", raising=False)
    assert proxy._local_engine_output(adapter, "http://127.0.0.1:8188") is None
    monkeypatch.setenv("AZIZAM_COMFY_SPILL_OUTPUT_ROOT", "/srv/engine/output")
    assert proxy._local_engine_output(adapter, "http://127.0.0.1:8188") == Path("/srv/engine/output")
    assert proxy._local_engine_output(adapter, "http://192.0.2.1:8188") is None, "the engine of another computer"
    assert proxy._local_engine_output(SimpleNamespace(), "http://127.0.0.1:8188") is None, "an engine with another layout"
