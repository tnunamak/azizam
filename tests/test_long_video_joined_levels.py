"""Joined-film integrated loudness, measured on invented test signals and solid-color frames only."""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from array import array
from pathlib import Path

from engines import long_video_server as service

FPS, FRAMES = 24, 121
LEVEL = {"to_lufs": -22, "most_db": 26, "from_lufs": -60, "peak_db": -1}
RECIPE = service.load_recipes(service.RECIPES)["film-with-cuts"]


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", *map(str, args)],
                          capture_output=True, check=True)


def clip(path: Path, tone: str | None) -> None:
    length = FRAMES / FPS
    audio_in = ["-f", "lavfi", "-i", f"aevalsrc='{tone}|{tone}':s=48000:d={length:.6f}"] if tone else []
    ffmpeg("-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=gray:s=64x32:r={FPS}:d={(FRAMES-.5)/FPS:.6f}",
           *audio_in, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           *(["-c:a", "pcm_s16le"] if tone else []), path)


def measured(path: Path) -> tuple[float, float]:
    result = ffmpeg("-v", "info", "-i", path, "-map", "0:a:0", "-vn",
                    "-af", "ebur128=framelog=verbose:peak=sample", "-f", "null", "-").stderr.decode()
    return (float(re.findall(r"I:\s*([-\d.]+) LUFS", result)[-1]),
            float(re.findall(r"Peak:\s*([-\d.]+|-inf) dBFS", result)[-1]))


def samples(path: Path) -> array:
    return array("h", ffmpeg("-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                             "-f", "s16le", "-").stdout)


def video_packets(path: Path) -> list[str]:
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
                             "-show_entries", "packet=data_hash", "-show_data_hash", "sha256",
                             "-of", "json", str(path)], capture_output=True, check=True)
    return [packet["data_hash"] for packet in json.loads(result.stdout)["packets"]]


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg and ffprobe")
class TestJoinedLevels(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.folder = Path(self.scratch.name)

    def movie(self, tones: list[str | None]) -> tuple[service.Maker, dict]:
        recipe = copy.deepcopy(RECIPE)
        recipe["join"]["level_sound"] = LEVEL.copy()
        plan = {"width": 64, "height": 32, "clips": []}
        for index, tone in enumerate(tones):
            name = f"clip-{index:03}-0.mkv"
            clip(self.folder / name, tone)
            plan["clips"].append({"use": name, "kept": FRAMES - recipe["join"]["skip_frames"], "frames": FRAMES})
        service.write_json(self.folder / "request.json", {"seconds": 10, "prompt": "", "seed": 1})
        config = service.Config(port=0, gateway_url="http://127.0.0.1:9", key="unused", work_dir=self.folder,
                                recipes={}, limits=dict(service.LIMITS))
        return service._maker(config, service.Job("test", self.folder, recipe["id"]), recipe, lambda: None), plan

    def base_and_level(self, work, plan):
        # Same exact shots and per-shot evening: the only difference is joined sound correction.
        setting = work.recipe["join"].pop("level_sound")
        base = work._join_shots(plan)
        before = self.folder / "before.mp4"
        base.replace(before)
        work.recipe["join"]["level_sound"] = setting
        after = work._join_shots(plan)
        return before, after

    def test_quiet_film_with_click_uses_target_not_loudest_peak(self):
        tone = "0.009*sin(2*PI*440*t)"
        work, plan = self.movie([tone + "+0.7*between(t,2,2.001)", tone])
        before, after = self.base_and_level(work, plan)
        old_lufs, old_peak = measured(before)
        new_lufs, new_peak = measured(after)
        print(f"measured before/after: {old_lufs=}, {old_peak=}, {new_lufs=}, {new_peak=}")
        # Limiting one brief click must not prevent an audible film. The cap is respected.
        self.assertGreater(new_lufs, old_lufs + 8)
        self.assertAlmostEqual(new_lufs, min(LEVEL["to_lufs"], old_lufs + LEVEL["most_db"]), delta=2)
        self.assertLessEqual(new_peak, LEVEL["peak_db"] + .5)
        self.assertEqual(video_packets(before), video_packets(after))
        self.assertEqual(len(video_packets(after)), 2 * (FRAMES - RECIPE["join"]["skip_frames"]))
        old, new = samples(before), samples(after)
        self.assertLessEqual(abs(len(new) / 48000 - 2 * (FRAMES - RECIPE["join"]["skip_frames"]) / FPS), .1)
        # Check the prominent click's position, not merely total duration; look-ahead must not delay it.
        center = round((2 - RECIPE["join"]["skip_frames"] / FPS) * 48000)
        span = range(center - 600, center + 600)
        old_at = max(span, key=lambda i: abs(old[i]))
        new_at = max(span, key=lambda i: abs(new[i]))
        self.assertLessEqual(abs(new_at - old_at), 96)
        print(f"quiet click: {old_lufs:.1f} -> {new_lufs:.1f} LUFS, {old_peak:.1f} -> {new_peak:.1f} dBFS; "
              f"click shift {(new_at-old_at)/48:.2f} ms; video packet hashes identical")

    def test_click_dominant_measurement_still_improves_body_without_extra_gain(self):
        # A very short click can contribute disproportionately to the integrated measurement itself.
        # The prescribed one gain, followed by limiting, need not hit the exact target on every waveform.
        tone = "0.006*sin(2*PI*440*t)"
        work, plan = self.movie([tone + "+0.7*between(t,2,2.001)", tone])
        before, after = self.base_and_level(work, plan)
        old_lufs, old_peak = measured(before)
        new_lufs, new_peak = measured(after)
        self.assertGreater(new_lufs, old_lufs + 8)
        self.assertLessEqual(new_lufs - old_lufs, LEVEL["most_db"] + .5)
        self.assertLessEqual(new_peak, LEVEL["peak_db"] + .5)
        print(f"click-dominant stress: {old_lufs:.1f} -> {new_lufs:.1f} LUFS; {old_peak:.1f} -> {new_peak:.1f} dBFS")

    def test_the_original_loop_gain_is_unchanged(self):
        work, plan = self.movie(["0.014142*sin(2*PI*440*t)", "0.014142*sin(2*PI*440*t)"])
        recipe = copy.deepcopy(service.load_recipes(service.RECIPES)["still-minute"])
        loop = service.Maker(work.config, service.Job("loop", self.folder, recipe["id"]), recipe, lambda: None)
        self.assertTrue(all(abs(gain - 14) < .3 for gain in loop._gains(plan)))

    def test_a_very_quiet_audible_film_gets_no_more_than_the_cap(self):
        work, plan = self.movie(["0.0016*sin(2*PI*440*t)"])
        before, after = self.base_and_level(work, plan)
        old_lufs, _ = measured(before)
        new_lufs, peak = measured(after)
        self.assertGreaterEqual(old_lufs, LEVEL["from_lufs"])
        self.assertGreater(LEVEL["to_lufs"] - old_lufs, LEVEL["most_db"])
        self.assertAlmostEqual(new_lufs - old_lufs, LEVEL["most_db"], delta=.6)
        self.assertLessEqual(peak, LEVEL["peak_db"] + .5)
        self.assertEqual(video_packets(before), video_packets(after))
        print(f"capped film: {old_lufs:.1f} -> {new_lufs:.1f} LUFS, applied {new_lufs-old_lufs:.1f} LU")

    def test_below_floor_stays_bit_identical(self):
        work, plan = self.movie(["0.00045*sin(2*PI*440*t)"])
        before, after = self.base_and_level(work, plan)
        self.assertLess(measured(before)[0], LEVEL["from_lufs"])
        self.assertEqual(before.read_bytes(), after.read_bytes())

    def test_silent_film_still_joins(self):
        work, plan = self.movie([None, None])
        before, after = self.base_and_level(work, plan)
        self.assertEqual(before.read_bytes(), after.read_bytes())
        self.assertLessEqual(max(map(abs, samples(after))), 1)
        self.assertLessEqual(abs(len(samples(after)) / 48000 - 2 * (FRAMES - RECIPE["join"]["skip_frames"]) / FPS), .1)


class TestLevelRecipe(unittest.TestCase):
    def test_only_cut_recipe_uses_new_setting_and_it_is_exclusive(self):
        recipes = service.load_recipes(service.RECIPES)
        self.assertEqual(recipes["film-with-cuts"]["join"]["level_sound"], LEVEL)
        self.assertNotIn("lift_sound", recipes["film-with-cuts"]["join"])
        self.assertEqual(recipes["still-minute"]["join"]["lift_sound"], {"from_db": -50, "to_db": -26, "most_db": 18})
        self.assertTrue(all("level_sound" not in v["join"] for k, v in recipes.items() if k != "film-with-cuts"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recipe.json"
            bad_settings = [dict(LEVEL, most_db=0), dict(LEVEL, peak_db=-25), dict(LEVEL, peak_db=True),
                            dict(LEVEL, from_lufs=-20), dict(LEVEL, to_lufs=1), dict(LEVEL, most_db=float("nan")),
                            dict(LEVEL, extra=1), 2]
            for bad in bad_settings:
                recipe = copy.deepcopy(RECIPE)
                recipe["join"]["level_sound"] = bad
                path.write_text(json.dumps({"recipes": [recipe]}))
                with self.subTest(setting=bad), self.assertRaisesRegex(ValueError, "join.level_sound"):
                    service.load_recipes(path)
            recipe = copy.deepcopy(RECIPE)
            recipe["join"]["lift_sound"] = {"from_db": -50, "to_db": -26, "most_db": 18}
            path.write_text(json.dumps({"recipes": [recipe]}))
            with self.assertRaisesRegex(ValueError, "cannot be used together"):
                service.load_recipes(path)


if __name__ == "__main__":
    unittest.main()
