"""How the join of the long video service (``engines/long_video_server.py``) levels the clips' own sound, on tiny clips made
here with ffmpeg on the processor: a grey picture and invented tones, clicks and silences."""
from __future__ import annotations

import math
import shutil
import subprocess
from array import array
from pathlib import Path

import pytest

from engines import long_video_server as service

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="the service joins and measures with ffmpeg")

RECIPE = service.load_recipes(service.RECIPES)["still-minute"]  # the shipped one: four frames dropped, 6 dB at most
FPS, FRAMES = 24, 121
SKIP, KEPT = 4, 117
CLICK = f"0.9*sin(2*PI*3000*t)*lt(t,{SKIP}/{FPS})"     # loud, and only in the frames the join drops
QUIET = f"0.05*sin(2*PI*440*t)*gte(t,{SKIP}/{FPS})"    # about -29 dB mean, only where the join keeps the clip
LOUD = "0.2*sin(2*PI*440*t)"                           # about -17 dB mean, all along


def make_clip(path: Path, sound: str | None, frames: int = FRAMES, sound_frames: int | None = None) -> Path:
    """``frames`` grey frames at 24 a second with ``sound`` (an aevalsrc expression of ``t``, 48 kHz, the same in both
    channels) as long as ``sound_frames`` frames, or as the picture; or with no sound."""
    length = (sound_frames or frames) / FPS
    sound_in = ["-f", "lavfi", "-i", f"aevalsrc='{sound}|{sound}':s=48000:d={length:.6f}"] if sound else []  # stereo
    sound_out = ["-c:a", "pcm_s16le"] if sound else []
    picture = f"color=c=gray:s=64x32:r={FPS}:d={(frames - 0.5) / FPS:.6f}"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", picture, *sound_in, "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", *sound_out, str(path)], check=True)
    return path  # no -frames:v, which would cut a longer sound at the last frame


def maker(folder: Path, sounds: list[str | None], recipe: dict = RECIPE) -> tuple[service.Maker, dict]:
    """A Maker over a job folder whose plan holds one finished clip for each sound, as ``_plan`` and ``_clip`` leave it."""
    folder.mkdir(parents=True, exist_ok=True)
    skip = int(recipe["join"].get("skip_frames", 0))
    clips = []
    for number, sound in enumerate(sounds):
        make_clip(folder / f"clip-{number:03}-0.mkv", sound)
        clips.append({"use": f"clip-{number:03}-0.mkv", "kept": FRAMES - skip, "frames": FRAMES, "tries": []})
    plan = {"width": 64, "height": 32, "clips": clips}
    service.write_json(folder / "plan.json", plan)
    config = service.Config(port=0, gateway_url="http://127.0.0.1:9", key="unused", work_dir=folder, recipes={},
                            limits=dict(service.LIMITS))
    service.write_json(folder / "request.json", {"seconds": 62, "seed": 1, "prompt": ""})
    return service.Maker(config, service.Job("job", folder, recipe["id"]), recipe, lambda: None), plan


def measured(monkeypatch) -> list:
    """The clips ``_gains`` measures, as it measures them."""
    seen, real = [], service.checks.sound_mean_db
    monkeypatch.setattr(service.checks, "sound_mean_db", lambda clip: seen.append(clip) or real(clip))
    return seen


def samples(path: Path, rate: int = 8000) -> array:
    done = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(rate), "-f", "s16le",
                           "pipe:1"], capture_output=True, check=True)
    return array("h", done.stdout)


def level(values) -> float:
    """The mean level in dB of 16-bit samples."""
    values = list(values)
    return 10 * math.log10(max(sum(value * value for value in values) / len(values), 1e-9) / 32768 ** 2)


def test_a_click_in_the_frames_the_join_drops_does_not_change_the_level_of_the_clip(tmp_path, monkeypatch):
    """Two clips keep the same quiet tone and differ only in their first four frames: a click in one, a low hum in the other.
    Measured over the whole clip they read -18.4 and -25.7 dB, so the join left the first one as it was and gave the second
    6 dB: the same tone 6 dB apart at a join. Measured where the join keeps them, both read -29.0 dB."""
    assert (RECIPE["join"]["skip_frames"], RECIPE["join"]["even_sound_db"], RECIPE["clip"]["fps"]) == (SKIP, 6, FPS)  # as shipped
    seen = measured(monkeypatch)
    work, plan = maker(tmp_path, [f"{CLICK}+{QUIET}", f"0.3*sin(2*PI*200*t)*lt(t,{SKIP}/{FPS})+{QUIET}", LOUD],
                       {**RECIPE, "join": {**RECIPE["join"], "lift_sound": None}})
    gains = work._gains(plan)
    assert gains[0] == pytest.approx(gains[1], abs=0.01), gains
    assert gains[0] == pytest.approx(0.0, abs=0.05) and gains[2] == -6.0, gains  # the loud one moves by the limit, no more
    click, other, loud = (clip.loudness for clip in seen)
    assert click == pytest.approx(other, abs=0.05)
    assert -30 < click["mean"] < -28 and -27 < click["max"] < -25 and -18 < loud["mean"] < -16, (click, loud)


def test_a_video_that_nobody_would_hear_is_made_louder_and_room_noise_is_not(tmp_path, monkeypatch):
    """1 January 2027: the first video of a mountain stream came out at -64 dB, and at -42 dB after the words were repaired."""
    measured(monkeypatch)
    lift = RECIPE["join"]["lift_sound"]
    def tone(db): return f"{math.sqrt(2) * 10 ** (db / 20):.6f}*sin(2*PI*440*t)"
    def gains(name, *sounds):
        (tmp_path / name).mkdir()
        work, plan = maker(tmp_path / name, list(sounds))
        return work._gains(plan)
    assert gains("stream", tone(-40), tone(-40)) == pytest.approx([lift["to_db"] + 40] * 2, abs=0.3)
    assert gains("far", tone(-48), tone(-48)) == pytest.approx([lift["most_db"]] * 2, abs=0.01)
    assert gains("noise", tone(-57), tone(-57)) == pytest.approx([0, 0], abs=0.01)
    assert gains("peak", f"{tone(-40)}+0.5*between(t,2,2.01)", tone(-40))[0] == pytest.approx(5, abs=0.5)  # its click, at -6 dB, stops at -1


def the_level_is_measured_on_the_very_sound_the_join_keeps_case(tmp_path, monkeypatch, skip, sound_frames):
    """The volume check hears what ``_merge`` encodes of a clip, the same samples: with frames dropped and without, and with
    a sound that goes on after the last frame (a loud tail the join cuts off) or ends before it (the join adds silence)."""
    recipe = {**RECIPE, "join": {**RECIPE["join"], "skip_frames": skip}}
    seen = measured(monkeypatch)
    rising = (f"{CLICK}+(0.02+0.3*t/{FRAMES / FPS:.6f})*sin(2*PI*440*t)*gte(t,{SKIP}/{FPS})"  # a wrong span reads differently
              f"+0.9*sin(2*PI*1000*t)*gte(t,{FRAMES}/{FPS})")
    work, plan = maker(tmp_path, [rising], recipe)
    clip = plan["clips"][0]
    make_clip(tmp_path / clip["use"], rising, sound_frames=sound_frames)
    work._gains(plan)
    kept = work._merge(plan, [service.Part(tmp_path / clip["use"], skip, clip["kept"], 0.0)], tmp_path / "kept.mkv",
                       ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-c:a", "pcm_s16le"])
    assert kept.frames == FRAMES - skip
    encoded = service.checks.Clip(tmp_path / "kept.mkv", tmp_path / "start.png", 64, 32).loudness
    whole = service.checks.Clip(tmp_path / clip["use"], tmp_path / "start.png", 64, 32).loudness
    assert seen[0].loudness == pytest.approx(encoded, abs=0.1), (seen[0].loudness, encoded)
    if sound_frames == FRAMES and skip:  # the click is in what was dropped
        assert encoded["max"] < whole["max"] - 3, (encoded, whole)
    elif sound_frames == FRAMES:
        assert encoded == pytest.approx(whole, abs=0.1), (encoded, whole)


def test_the_level_is_measured_on_the_very_sound_the_join_keeps(subtests, tmp_path, monkeypatch):
    for skip, sound_frames in [(SKIP, FRAMES), (0, FRAMES), (SKIP, FRAMES + 8), (SKIP, FRAMES - 30)]:
        with subtests.test(skip=skip, sound_frames=sound_frames):
            folder = tmp_path / f"{skip}-{sound_frames}"
            folder.mkdir()
            with monkeypatch.context() as patch:
                the_level_is_measured_on_the_very_sound_the_join_keeps_case(folder, patch, skip, sound_frames)


def test_a_check_of_the_sound_hears_only_what_the_join_keeps(tmp_path):
    """A click in the four dropped frames is no reason to make a clip again."""
    loud = {"measure": "sound_peak_db", "max": -12.0, "says": "too loud"}
    work, plan = maker(tmp_path, [f"{CLICK}+{QUIET}", LOUD.replace("0.2", "0.9")], {**RECIPE, "checks": [loud]})
    found = [[fault["measure"] for fault in work._faults(plan, clip, tmp_path / clip["use"])] for clip in plan["clips"]]
    assert found == [[], ["sound_peak_db"]]


def test_a_clip_without_sound_gets_silence_and_one_silent_where_it_is_kept_stays_so_and_pulls_no_neighbour(tmp_path, monkeypatch):
    """A clip with no sound at all is silence in the video. A clip whose sound is only a click in the dropped frames is
    silence too, and it is not counted, so the two clips with a sound are levelled between themselves, as if it were not there."""
    work, plan = maker(tmp_path / "four", [QUIET, None, CLICK, LOUD])
    gains = work._gains(plan)
    alone, pair = maker(tmp_path / "two", [QUIET, LOUD])
    assert gains[1] is None and gains[2] == 0.0, gains  # no sound, and a sound that is silent where it is kept
    assert [gains[0], gains[3]] == pytest.approx(alone._gains(pair), abs=0.01) == [6.0, -6.0]
    heard = samples(work._join(plan))
    step = (KEPT - RECIPE["join"]["shared_frames"]) / FPS  # each clip begins this much after the one before
    middles = [level(heard[round((at * step + KEPT / FPS / 2 - 0.5) * 8000):round((at * step + KEPT / FPS / 2 + 0.5) * 8000)])
               for at in range(4)]
    assert middles[1] < -70 and middles[2] < -70, middles
    assert middles[0] == pytest.approx(middles[3], abs=1.0) and middles[0] > -30, middles  # 0.05 up 6 dB, 0.2 down 6 dB


def a_given_sound_is_all_that_is_heard_and_the_clips_own_sound_is_never_measured_case(tmp_path, monkeypatch, at_once, merges):
    """Also when the clips are joined in groups first: the groups carry no sound of the clips, and the video the given one."""
    monkeypatch.setattr(service, "JOIN_AT_ONCE", at_once)
    monkeypatch.setattr(service.checks.Clip, "loudness", property(lambda clip: pytest.fail(f"measured {clip.path.name}")))
    groups = []
    real = service.Maker._merge
    monkeypatch.setattr(service.Maker, "_merge", lambda self, plan, parts, *rest: groups.append([part.gain for part in parts])
                        or real(self, plan, parts, *rest))
    work, plan = maker(tmp_path, ["0.5*sin(2*PI*2000*t)"] * 3)
    beeps = "aevalsrc='0.4*sin(2*PI*300*t)*lt(mod(t,1.2),0.8)':s=48000:d=6"  # 0.8 s of a tone, 0.4 s of silence
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", beeps, "-ac", "2", "-c:a", "pcm_s16le", str(tmp_path / "sound.wav")],
                   check=True)
    path = work._join(plan)
    assert groups == merges, groups  # with 2 at once two groups come first, and no clip's sound is in them
    assert not list(tmp_path.glob("joined-*"))
    heard, given = samples(path), samples(tmp_path / "sound.wav")
    assert abs(len(heard) / 8000 - round(6.5 * FPS) / FPS) < 0.06  # half a second after the given sound, as before
    windows = range(0, len(given) - 800, 800)
    loud = [level(heard[at:at + 800]) > -40 for at in windows]
    want = [level(given[at:at + 800]) > -40 for at in windows]
    assert sum(a != b for a, b in zip(loud, want)) <= 4, (loud, want)  # the 2 kHz of the clips would fill every pause
    pauses = [level(heard[at + 100:at + 700]) for at in windows if not any(want[max(0, at // 800 - 1):at // 800 + 2])]
    assert pauses and max(pauses) < -60, pauses


def test_a_given_sound_is_all_that_is_heard_and_the_clips_own_sound_is_never_measured(subtests, tmp_path, monkeypatch):
    for at_once, merges in [(2, [[None, None], [None], [0.0, 0.0]]), (12, [[None, None, None]])]:
        with subtests.test(at_once=at_once):
            folder = tmp_path / str(at_once)
            folder.mkdir()
            with monkeypatch.context() as patch:
                a_given_sound_is_all_that_is_heard_and_the_clips_own_sound_is_never_measured_case(folder, patch, at_once, merges)
