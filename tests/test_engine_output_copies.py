"""The engine's own copy of a finished result: it goes once the Library holds the result whole, and in every other case it stays.

Pictures of the old image route and every file of the node-graph runner (videos, results of workflows the owner added) take
the same path: a folder of the round, then ``release_copies``. Songs have their own test in ``test_audio_route_selectors``."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import time
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest

import proxy
from gateway import admin_store, generated_media_retention as retention, me_media, media_jobs, media_metadata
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
    """While nobody says that the run finished, not even an old file that the Library holds is touched."""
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


def clean_up(saved: Saved, library, sweep=None, **facts) -> tuple[int, tuple[int, int, int]]:
    """One pass eight days later: how many files went, and (files, bytes, files with text) that stayed."""
    sweep = sweep or retention.OutputSpillSweep()
    removed = sweep.prune(saved.root, library=library, now=time.time() + 8 * 86400, **facts)
    return removed, tuple(sweep.kept)


def without_text(saved: Saved) -> bytes:
    return media_metadata.strip_metadata(saved.raw, saved.file.suffix)


def names(saved: Saved) -> list[str]:
    return sorted(file.name for file in saved.file.parent.iterdir() if file.name != ".azizam-owner")


def test_the_clean_up_removes_an_old_file_that_the_library_holds(left: Saved):
    assert clean_up(left, left.stored.get) == (1, (0, 0, 0))
    assert not left.file.parent.exists() and left.library.exists()


def unreadable(digest):
    raise PermissionError("the Library cannot be read")


@pytest.mark.parametrize("break_it, library", [
    (not_stored, None), (library_file_gone, None), (library_file_cut_short, None), (library_file_empty, None),
    (library_file_other_bytes, None), (lambda saved: None, unreadable)],
    ids=["not held", "file gone", "cut short", "empty", "other bytes", "unreadable"])
def test_an_old_file_without_the_proof_stays_and_only_loses_its_text(left: Saved, break_it, library):
    break_it(left)
    clean = without_text(left)
    assert clean_up(left, library or left.stored.get) == (0, (1, len(clean), 0))
    assert left.file.read_bytes() == clean and b"red barn" not in clean


def test_the_clean_up_without_a_library_removes_nothing(left: Saved):
    assert retention.OutputSpillSweep().prune(left.root, now=time.time() + 8 * 86400) == 0
    assert left.file.exists()


def test_a_file_that_stayed_goes_when_the_library_has_it_later(left: Saved):
    sweep = retention.OutputSpillSweep()
    assert clean_up(left, {}.get, sweep) == (0, (1, len(without_text(left)), 0))
    assert clean_up(left, left.stored.get, sweep) == (1, (0, 0, 0))


# ---- a result the person deleted


def test_a_result_that_the_person_deleted_leaves_the_engines_folder(left: Saved):
    assert clean_up(left, {}.get, deleted={left.digest: left.file.stat().st_mtime + 1}) == (1, (0, 0, 0))


@pytest.mark.parametrize("deleted", [
    lambda saved: {saved.digest: saved.file.stat().st_mtime - 1}, lambda saved: {"0" * 64: math.inf}],
    ids=["the same result was made again later", "another result"])
def test_a_deletion_that_does_not_name_this_file_keeps_it(left: Saved, deleted):
    assert clean_up(left, {}.get, deleted=deleted(left))[0] == 0
    assert left.file.read_bytes() == without_text(left)


def test_a_deletion_after_the_text_went_still_takes_the_file(left: Saved):
    made = left.file.stat().st_mtime
    sweep = retention.OutputSpillSweep()
    assert clean_up(left, {}.get, sweep)[0] == 0
    assert clean_up(left, {}.get, sweep, deleted={left.digest: made + 1})[0] == 1


def test_only_a_deletion_that_removed_the_file_counts(tmp_path: Path):
    path = tmp_path / "admin.db"
    admin_store.init_db(path)
    for digest, gone, when in (("a" * 64, True, 10), ("a" * 64, True, 20), ("b" * 64, False, 10)):
        admin_store.record_audit("media.asset.delete", target_kind="media_asset", target_id=f"img_{digest}",
                                 metadata={"physical_removed": gone}, now=when, path=path)
    assert me_media.deleted_files(path) == {"a" * 64: 20.0}


# ---- every other file: the picture stays, its text goes


def picture_of(kind: str) -> bytes:
    from PIL import Image

    out, exif = io.BytesIO(), Image.Exif()
    exif[0x010E] = "a red barn"
    Image.radial_gradient("L").convert("RGB").save(out, format=kind, exif=exif)
    return out.getvalue()


def seen(content: bytes) -> bytes:
    """What a person sees and hears: the decoded pixels, or every decoded frame and sample."""
    from PIL import Image

    if media_metadata.sniff_metadata_type(content) != "bmff":
        return Image.open(io.BytesIO(content)).convert("RGB").tobytes()
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", "pipe:0", "-map", "0", "-f", "streamhash", "pipe:1"],
                          input=content, capture_output=True, check=True).stdout


def old_file(saved: Saved, raw: bytes, suffix: str) -> None:
    """Put this file in the finished round's own folder, in the place of the picture."""
    saved.file.unlink()
    saved.raw, saved.file = raw, saved.file.with_suffix(suffix)
    saved.file.write_bytes(raw)


@pytest.mark.parametrize("make, suffix", [
    (picture, ".png"), (lambda: picture_of("JPEG"), ".jpg"), (lambda: picture_of("WEBP"), ".webp"),
    (lambda: clip_with_sound(), ".mp4")], ids=["png", "jpeg", "webp", "mp4"])
def test_the_text_goes_and_the_picture_does_not_change(saved: Saved, make, suffix):
    old_file(saved, make(), suffix)
    made = saved.file.stat().st_mtime_ns
    assert b"a red barn" in saved.raw
    sweep = retention.OutputSpillSweep()
    assert clean_up(saved, {}.get, sweep, finished_before=math.inf)[0] == 0
    clean = saved.file.read_bytes()
    assert b"red barn" not in clean and seen(clean) == seen(saved.raw)
    assert (sweep.cleaned, sweep.kept) == (1, (1, len(clean), 0))
    after = retention._identity(saved.file.stat())
    assert saved.file.stat().st_mtime_ns == made and names(saved) == [saved.file.name]
    for again in (sweep, retention.OutputSpillSweep()):     # the same gateway, and one that started again
        assert clean_up(saved, {}.get, again, finished_before=math.inf) == (0, (1, len(clean), 0))
        assert again.cleaned == 0 and retention._identity(saved.file.stat()) == after


def test_a_file_of_a_run_that_may_not_have_finished_is_only_counted(saved: Saved):
    made = saved.file.stat().st_mtime
    for facts in ({}, {"finished_before": made - 1}):
        assert clean_up(saved, saved.stored.get, **facts) == (0, (1, len(saved.raw), 1))
        assert saved.file.read_bytes() == saved.raw
    assert clean_up(saved, saved.stored.get, finished_before=made + 1) == (1, (0, 0, 0))


def test_a_recent_file_is_not_touched(saved: Saved):
    retention.OutputSpillSweep().prune(saved.root, library=saved.stored.get, finished_before=math.inf, now=time.time() + 6 * 86400)
    assert saved.file.read_bytes() == saved.raw


def no_strip(rig, saved):
    def broken(*args, **kwargs):
        raise media_metadata.MediaMetadataError("the text cannot be removed")
    rig.setattr(media_metadata, "strip_metadata", broken)


def another_picture(rig, saved):
    other = media_metadata.strip_metadata(picture_of("PNG"), ".png")
    rig.setattr(media_metadata, "strip_metadata", lambda *args, **kwargs: other)


def cut_short(rig, saved):
    whole = without_text(saved)
    rig.setattr(media_metadata, "strip_metadata", lambda *args, **kwargs: whole[:-20])


def full_disk(rig, saved): rig.setattr(retention.os, "fsync", refuse)
def replace_refused(rig, saved): rig.setattr(retention.os, "replace", refuse)
def unknown_kind(rig, saved): old_file(saved, b"notes about a red barn", ".txt")
def unsupported_kind(rig, saved): old_file(saved, b"II*\x00 a red barn", ".tiff")
def second_name(rig, saved): engine_file_has_a_second_name(saved)


def changed_meanwhile(rig, saved):
    """The file gets other bytes after it was read and before it would be replaced."""
    measure = media_metadata.media_shape

    def measure_and_write(content):
        saved.raw = picture() + b"new"
        saved.file.write_bytes(saved.raw)
        return measure(content)
    rig.setattr(media_metadata, "media_shape", measure_and_write)


@pytest.mark.parametrize("break_it", [
    no_strip, another_picture, cut_short, full_disk, replace_refused, unknown_kind, unsupported_kind, second_name, changed_meanwhile])
def test_a_file_whose_text_cannot_be_removed_stays_as_it_is_and_is_counted_apart(saved: Saved, monkeypatch, break_it):
    break_it(monkeypatch, saved)
    sweep = retention.OutputSpillSweep()
    assert clean_up(saved, {}.get, sweep, finished_before=math.inf) == (0, (1, len(saved.raw), 1))
    assert saved.file.read_bytes() == saved.raw and names(saved) == [saved.file.name] and sweep.cleaned == 0


def test_a_link_is_not_followed(saved: Saved, tmp_path: Path):
    elsewhere = tmp_path / "elsewhere.png"
    saved.file.rename(elsewhere)
    saved.file.symlink_to(elsewhere)
    assert clean_up(saved, {}.get, finished_before=math.inf) == (0, (0, 0, 0))
    assert saved.file.is_symlink() and elsewhere.read_bytes() == saved.raw


def test_a_crash_before_the_replace_leaves_the_original_and_the_next_pass_tidies_up(saved: Saved):
    crash = ("import math, os, sys, time; from pathlib import Path; from gateway import generated_media_retention as retention\n"
             "retention.os.replace = lambda *args, **kwargs: os._exit(9)\n"
             "retention.OutputSpillSweep().prune(Path(sys.argv[1]), finished_before=math.inf, now=time.time() + 8 * 86400)")
    ended = subprocess.run([sys.executable, "-c", crash, str(saved.root)], cwd=Path(__file__).parents[1], check=False)
    assert ended.returncode == 9
    assert saved.file.read_bytes() == saved.raw and len(names(saved)) == 2
    clean = without_text(saved)
    assert clean_up(saved, {}.get, finished_before=math.inf) == (0, (1, len(clean), 0))
    assert names(saved) == [saved.file.name] and saved.file.read_bytes() == clean


# ---- the gateway's own pass


@pytest.fixture
def pass_of_the_gateway(tmp_path: Path, monkeypatch):
    """Run the gateway's pass on this result, with its real job and deletion records in empty databases."""
    monkeypatch.setattr(proxy, "ADMIN_DB_PATH", tmp_path / "admin.db")
    monkeypatch.setattr(media_jobs, "DB_PATH", tmp_path / "jobs.db")
    admin_store.init_db(proxy.ADMIN_DB_PATH)
    media_jobs.init_db(media_jobs.DB_PATH)
    cache = tmp_path / "library"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", cache)
    monkeypatch.setattr(proxy, "_OUTPUT_SPILL_SWEEP", retention.OutputSpillSweep())

    def run(saved: Saved) -> None:
        monkeypatch.setattr(proxy, "_managed_spill_root", lambda adapter, *, endpoint, capability: saved.root)
        monkeypatch.setenv("AZIZAM_COMFY_SPILL_OUTPUT_ROOT", str(saved.root))
        for path in saved.file.parent.iterdir():
            os.utime(path, (1000, 1000))
        for _ in range(2):
            asyncio.run(proxy._prune_media_staging(cache))
    return run


@pytest.mark.parametrize("held", [True, False])
def test_the_gateways_clean_up_asks_the_library_and_says_what_stays(left: Saved, pass_of_the_gateway, capsys, held):
    if held:
        left.library.rename(proxy.IMAGE_CACHE_DIR / left.library.name)
    pass_of_the_gateway(left)
    said = [line for line in capsys.readouterr().out.splitlines() if "engine output" in line]
    assert left.file.exists() is not held
    starts = ["[proxy] reclaimed 1 "] if held else ["[proxy] took the embedded text out of 1 ", "[proxy] kept 1 "]
    assert len(said) == len(starts), "the same count is not said again at every pass"
    assert all(line.startswith(start) for line, start in zip(said, starts))
    assert held or said[-1].endswith("0 of them can still hold embedded text")


def test_the_gateways_clean_up_takes_a_result_the_person_deleted(left: Saved, pass_of_the_gateway):
    admin_store.record_audit("media.asset.delete", target_kind="media_asset", target_id=f"img_{left.digest}",
                             metadata={"physical_removed": True, "job_id": None}, path=proxy.ADMIN_DB_PATH)
    pass_of_the_gateway(left)
    assert not left.file.exists()


@pytest.mark.parametrize("status, created, touched", [
    ("running", 900, False), ("queued", 900, False), ("running", 1100, True), ("succeeded", 900, True), ("failed", 900, True)])
def test_the_gateway_leaves_a_file_that_an_unfinished_job_may_still_need(saved: Saved, pass_of_the_gateway, status, created, touched):
    media_jobs.create(media_jobs.MediaJob(job_id="job_1", intent="video.generate", status=status, created_at=created),
                      path=media_jobs.DB_PATH)
    pass_of_the_gateway(saved)
    assert (saved.file.read_bytes() == without_text(saved)) is touched
    assert touched or saved.file.read_bytes() == saved.raw


def test_unreadable_job_records_stop_the_whole_pass(left: Saved, pass_of_the_gateway, monkeypatch, capsys):
    monkeypatch.setattr(media_jobs, "unfinished", refuse)
    pass_of_the_gateway(left)
    assert left.file.read_bytes() == left.raw and "engine output cleanup skipped: OSError" in capsys.readouterr().out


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
