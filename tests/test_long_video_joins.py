"""The rest at a join of the long video service: measured on clips made here with ffmpeg, cut where the frames that
meet allow it, planned for, and reported. A white box rests hidden, crosses the picture and rests hidden again, so
the first and last frames are the picture, as a clip of a loop is."""
from __future__ import annotations

import copy
import json
import math
import shutil
import subprocess
from array import array
from pathlib import Path

import pytest

from engines import long_video_checks as checks
from engines import long_video_joins as joins
from engines import long_video_server as service

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="the service joins and measures with ffmpeg")

W, H, FRAMES, FPS, SHARED, LIMIT = 128, 96, 49, 24, 4, 4
N = f"round(t*{FPS})"
PATHS = {
    # Rests 10 frames, moves and returns, rests 12 frames.
    "rest": f"if(lt({N},10),-32,if(gt({N},36),-32,-32+64*sin(PI*({N}-9)/28)))",
    # Moves from the first frame to the last, out and back at a steady speed: it never rests.
    "never": f"if(lt({N},24),-32+4*{N},160-4*{N})",
    # Rests, then moves away and is still away at its last frame.
    "until": f"if(lt({N},10),-32,-32+min(80,({N}-9)*4))",
}
RECIPE = {
    "id": "loop", "name": "A loop", "sound": "none", "seconds": {"default": 62, "max": 180}, "sizes": [[W, H]],
    "words": {"scene": "A fixed camera.", "moves": ["It breathes."], "prompt": "{scene} | {move}"},
    "clip": {"workflow": "video.generate.test", "fps": FPS, "frames": [121], "picture_inputs": ["image", "last_frame"],
             "inputs": {}},
    "checks": [{"measure": "end_distance", "max": 6, "hard": True, "says": "it does not come back"}],
    "bad_clip": {"tries": 2, "then": "reuse"},
    "join": {"skip_frames": 4, "shared_frames": SHARED, "most_cut_frames": 12, "join_limit": LIMIT,
             "encode": ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-pix_fmt", "yuv420p",
                        "-c:a", "aac"]}}


@pytest.fixture(scope="module")
def picture(tmp_path_factory):
    path = tmp_path_factory.mktemp("picture") / "picture.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=0x404040:s={W}x{H}",
                    "-frames:v", "1", str(path)], check=True)
    return path


def make_clip(path: Path, kind: str = "rest", tone: int | None = None) -> Path:
    """One clip of ``FRAMES`` frames; ``wind`` is the resting clip under slow noise, ``grain`` under new noise in every
    frame, and ``tone`` is its own sound."""
    extra = {"wind": ",noise=alls=12:allf=t+u,tmix=frames=5", "grain": ",noise=alls=60:allf=t+u"}.get(kind, "")
    sound = ["-f", "lavfi", "-i", f"sine={tone}:r=48000"] if tone else []
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=0x404040:s={W}x{H}:r={FPS}",
                    "-f", "lavfi", "-i", f"color=white:s=32x{H}:r={FPS}", *sound, "-filter_complex",
                    f"[0:v][1:v]overlay=x='{PATHS['rest' if extra else kind]}':y=0:eval=frame{extra}[v]",
                    "-map", "[v]", *(["-map", "2:a"] if tone else []), "-frames:v", str(FRAMES),
                    "-t", f"{FRAMES / FPS:.6f}", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8",
                    "-pix_fmt", "yuv420p", *(["-c:a", "aac"] if tone else []), str(path)], check=True)
    return path


def measured(path: Path, picture: Path) -> tuple[checks.Clip, joins.Rest]:
    clip = checks.Clip(path, picture, W, H)
    return clip, joins.measure_rest(clip.frames, clip.picture, LIMIT)


def test_the_rest_at_each_end_is_measured_and_cut_to_nothing_at_the_join(tmp_path, picture):
    clip, rest = measured(make_clip(tmp_path / "rest.mp4"), picture)
    assert (rest.start, rest.end) == (10, 12)
    cut = joins.choose_cut(clip.frames, rest, clip.frames, rest, most_cut=12, limit=LIMIT, shared=SHARED)
    assert (cut.rest_before, cut.rest_after) == (18, 0)
    assert cut.left <= rest.end and cut.right <= rest.start  # only resting frames went; the movement is whole
    assert cut.meeting == 0  # the frames that meet are the picture itself


def test_a_clip_that_never_rests_or_moves_until_its_last_frame_is_not_cut_into(tmp_path, picture, subtests):
    resting, rest = measured(make_clip(tmp_path / "rest.mp4"), picture)
    for kind, start, end in [("never", 0, 0), ("until", 10, 0)]:
        with subtests.test(kind=kind):
            clip, found = measured(make_clip(tmp_path / f"{kind}.mp4", kind), picture)
            assert (found.start, found.end) == (start, end)
            cut = joins.choose_cut(clip.frames, found, resting.frames, rest, most_cut=12, limit=LIMIT, shared=SHARED)
            assert cut.left == 0  # its movement is whole: no resting frame of its own may go
            if kind == "until":
                # It ends away from the picture, so the frames that would meet are not alike and nothing goes.
                assert (cut.left, cut.right) == (0, 0)


@pytest.mark.parametrize("noise", ["wind", "grain"])
def test_noise_over_a_resting_picture_neither_counts_as_movement_nor_hides_the_rest(tmp_path, picture, noise):
    # Grain is what the first real film had: it changed every frame about half as much as the movement did, and a
    # measure that looked at the change from frame to frame found no movement in any clip and cut nothing.
    clip, rest = measured(make_clip(tmp_path / "noisy.mp4", noise), picture)
    assert abs(rest.start - 10) <= 1 and abs(rest.end - 12) <= 3, rest
    cut = joins.choose_cut(clip.frames, rest, clip.frames, rest, most_cut=12, limit=LIMIT, shared=SHARED)
    assert cut.left + cut.right > 0 and cut.rest_after <= SHARED, cut


def maker(folder: Path, recipe: dict, clips: int = 3, tones=(440, 660, 880)) -> tuple[service.Maker, dict]:
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for number in range(clips):
        make_clip(folder / f"clip-{number:03}-0.mp4", tone=tones[number % len(tones)])
        rows.append({"use": f"clip-{number:03}-0.mp4", "kept": FRAMES, "frames": FRAMES, "tries": []})
    plan = {"width": W, "height": H, "clips": rows}
    service.write_json(folder / "plan.json", plan)
    (folder / "request.json").write_text(json.dumps({"seconds": 62, "seed": 1, "prompt": ""}))
    config = service.Config(port=0, gateway_url="http://127.0.0.1:9", key="unused", work_dir=folder, recipes={},
                            limits=dict(service.LIMITS))
    return service.Maker(config, service.Job("job", folder, recipe["id"]), recipe, lambda: None), plan


def samples(path: Path, rate: int = 8000) -> array:
    done = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(rate),
                           "-f", "s16le", "pipe:1"], capture_output=True, check=True)
    return array("h", done.stdout)


def tone_power(heard: array, tone: int, rate: int = 8000) -> float:
    return abs(sum(value * complex(math.cos(2 * math.pi * tone * at / rate),
                                   math.sin(2 * math.pi * tone * at / rate)) for at, value in enumerate(heard)))


def test_the_join_cuts_the_rest_and_the_clips_own_sound_with_it_and_reports_both(tmp_path, picture):
    recipe = {**RECIPE, "join": {**RECIPE["join"], "skip_frames": 0}}
    work, plan = maker(tmp_path, recipe)
    shutil.copy(picture, tmp_path / "start.png")
    path = work._join(plan)
    # Each join cuts 10 frames from the left clip and 8 from the right, and blends 4: the rest a viewer saw is gone.
    assert len(checks.small_frames("ffmpeg", path, 96, 72)) == 3 * FRAMES - 2 * (SHARED + 10 + 8)
    assert work.report()["joins"] == [
        {"join": number, "rest_before": 18, "rest_after": 0, "cut": [10, 8], "meeting": 0.0} for number in (1, 2)]
    heard = samples(path)
    assert abs(len(heard) / 8000 - (3 * FRAMES - 2 * (SHARED + 10 + 8)) / FPS) < 0.06  # sound as long as picture
    # Just after the first join the second clip's tone is already heard: its sound was cut with its picture. Without
    # the cut the first clip's tone would still be playing there.
    window = heard[round(40 / FPS * 8000):round(44 / FPS * 8000)]
    assert tone_power(window, 660) > 4 * tone_power(window, 440)


def test_a_given_sound_and_a_recipe_without_the_settings_cut_nothing(tmp_path, picture, subtests):
    with subtests.test("given sound"):
        recipe = {**RECIPE, "join": {**RECIPE["join"], "skip_frames": 0}}
        work, plan = maker(tmp_path / "given", recipe)
        shutil.copy(picture, tmp_path / "given" / "start.png")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=220:r=48000", "-ac", "2",
                        "-t", f"{118 / FPS:.6f}", "-c:a", "pcm_s16le", str(tmp_path / "given" / "sound.wav")], check=True)
        path = work._join(plan)  # picture ends half a second after the given sound: 130 frames, cut or not
        frames = checks.small_frames("ffmpeg", path, 96, 72)
        assert len(frames) == 130 and "joins" not in work.report()
        still = checks.small_frames("ffmpeg", picture, 96, 72)[0]
        assert checks.distance(frames[125], still) > 10  # the third clip is still moving there: nothing was cut
    with subtests.test("no settings"):
        recipe = copy.deepcopy(RECIPE)
        recipe["join"] = {"shared_frames": SHARED, "encode": RECIPE["join"]["encode"]}
        work, plan = maker(tmp_path / "plain", recipe)
        shutil.copy(picture, tmp_path / "plain" / "start.png")
        path = work._join(plan)
        assert len(checks.small_frames("ffmpeg", path, 96, 72)) == 3 * FRAMES - 2 * SHARED
        assert "joins" not in work.report()


def test_planning_counts_the_cut_frames_so_the_ordered_length_is_still_reached(tmp_path, picture, subtests):
    # 62 seconds at 24 frames: as it was, 14 clips of 117 kept frames; counting 12 cut from each side of each join,
    # 17 are planned, and even if every join cuts the most, the ordered 1488 frames are reached.
    assert joins.clips_needed(1488, 117, SHARED, 0) == 14
    assert joins.clips_needed(1488, 117, SHARED, 12) == 17
    assert 17 * 117 - 16 * (SHARED + 24) >= 1488 > 16 * 117 - 15 * (SHARED + 24)
    assert joins.clips_needed(100, 117, SHARED, 12) == 1
    with pytest.raises(ValueError, match="adds no frames"):
        joins.clips_needed(1488, 28, SHARED, 12)
    for name, join, planned in [("cutting", RECIPE["join"], 17),
                                ("as before", {"skip_frames": 4, "shared_frames": SHARED, "encode": []}, 14)]:
        with subtests.test(name):
            folder = tmp_path / name.replace(" ", "-")
            folder.mkdir()
            shutil.copy(picture, folder / "picture")
            (folder / "request.json").write_text(json.dumps({"seconds": 62, "seed": 1, "prompt": ""}))
            config = service.Config(port=0, gateway_url="http://127.0.0.1:9", key="unused", work_dir=folder,
                                    recipes={}, limits=dict(service.LIMITS))
            work = service.Maker(config, service.Job("job", folder, "loop"), {**RECIPE, "join": join}, lambda: None)
            assert len(work._plan()["clips"]) == planned


def test_clips_the_ordered_length_does_not_need_are_left_out_the_poorest_first(tmp_path, picture, subtests):
    recipe = {**RECIPE, "join": {**RECIPE["join"], "skip_frames": 0}}
    for name, seconds, poor, left in [("a faulty one goes", 5.4, 1, [0, 2, 3, 4]), ("none is over", 6.5, 1, [0, 1, 2, 3, 4]),
                                      ("else the last", 5.4, None, [0, 1, 2, 3])]:
        with subtests.test(name):
            folder = tmp_path / name.replace(" ", "-")
            work, plan = maker(folder, recipe, clips=5)
            work.request["seconds"] = seconds
            shutil.copy(picture, folder / "start.png")
            if poor is not None:
                plan["clips"][poor]["with_faults"] = ["it does not come back"]
            path = work._join(plan)
            assert [clip["use"] for clip in plan["clips"]] == [f"clip-{number:03}-0.mp4" for number in left]
            shown = len(checks.small_frames("ffmpeg", path, 96, 72))
            assert shown == len(left) * FRAMES - (len(left) - 1) * (SHARED + 18) >= round(seconds * FPS)
            assert work.report()["parts"] == len(left) and len(work.report()["joins"]) == len(left) - 1
    same = [{"use": "a"}, {"use": "b", "stand_in": True}, {"use": "a"}, {"use": "c"}]
    assert joins.clip_to_leave_out(same) == 3  # without the second, the same clip would play twice in a row
    assert joins.clip_to_leave_out(same[:1]) is None


def test_the_join_settings_are_checked_and_only_the_recipes_without_a_given_sound_carry_them(tmp_path, subtests):
    shipped = service.load_recipes(service.RECIPES)
    assert {name for name, recipe in shipped.items() if "most_cut_frames" in recipe["join"]} == \
        {name for name, recipe in shipped.items() if recipe["sound"] == "none" and recipe.get("kind") != "shots"}

    def load(join):
        recipe = copy.deepcopy(RECIPE)
        recipe["join"] = join
        (tmp_path / "recipes.json").write_text(json.dumps({"recipes": [recipe]}))
        return service.load_recipes(tmp_path / "recipes.json")

    assert load(RECIPE["join"])["loop"]["join"]["most_cut_frames"] == 12
    refused = [({**RECIPE["join"], "most_cut_frames": most}, "most_cut_frames") for most in (-1, 1.5, True, "12")]
    refused += [({**RECIPE["join"], "join_limit": limit}, "join_limit")
                for limit in (0, -1, float("nan"), float("inf"), "4", True)]
    refused += [({key: value for key, value in RECIPE["join"].items() if key != gone}, "go together")
                for gone in ("most_cut_frames", "join_limit")]
    refused += [({**RECIPE["join"], "most_cut_frames": 60}, "clips longer than their joins")]
    for join, words in refused:
        with subtests.test(join=join), pytest.raises(ValueError, match=words):
            load(join)
