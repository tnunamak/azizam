"""The picture check of a long video sees a flash of two frames, and takes neither a fade nor a lasting change of light for one.

Each clip here is a row of invented even grey frames, one brightness each, fed into the real measure
(``engines/long_video_checks.py``) and into the service's own rule with the limit of the shipped recipe. No ffmpeg, no video
engine and no graphics card take part. This proves what the check detects; it says nothing about how good a video looks.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from engines import long_video_server as service

checks = service.checks  # the very module the service measures with: it imports its sibling file by path
RECIPE = service.load_recipes(service.RECIPES)["still-minute"]
LIMIT = next(rule["max"] for rule in RECIPE["checks"] if rule["measure"] == "flash")


class Grey(checks.Clip):
    """A clip whose frames are even grey pictures, their brightness given in ``path``; the picture is its first frame."""

    @property
    def all_frames(self):
        width, height = self._thumb
        return [bytes([value]) * (width * height * 3) for value in self.path]

    @property
    def picture(self):
        return self.all_frames[0]


def calm(*middle: int) -> tuple[int, ...]:
    """``middle`` with five calm frames of brightness 100 on either side."""
    return (100,) * 5 + middle + (100,) * 5


EASED_FADE = (100, 100, 100, 103, 109, 118, 130, 145, 163)  # ever faster lighter: each step 3 levels more than the last
EASED_STEP = (100, 100, 100, 103, 109, 118, 124, 127, 127, 127)  # slow, fast, slow, and it stays at the new level
# (name, frames, a pulse of two frames, the score of the measure before this change, the score now)
SEQUENCES = [
    ("flat", (100,) * 12, False, 0.0, 0.0),
    ("one bright frame", calm(103), False, 3.0, 3.0),
    ("one dark frame, small", calm(99), False, 1.0, 1.0),
    ("two bright frames", calm(104, 104), True, 2.0, 4.0),
    ("two dark frames", calm(96, 96), True, 2.0, 4.0),
    ("two bright frames, small", calm(101, 101), True, 0.5, 1.0),
    ("two dark frames, small", calm(99, 99), True, 0.5, 1.0),
    ("a step that stays", (100,) * 6 + (103,) * 6, False, 1.5, 1.5),
    ("a larger step down that stays", (100,) * 6 + (94,) * 6, False, 3.0, 3.0),
    ("an eased step that stays", EASED_STEP, False, 1.5, 1.5),
    ("an even fade", tuple(range(100, 134, 3)), False, 0.0, 0.0),
    ("an eased fade lighter", EASED_FADE, False, 1.5, 1.5),
    ("an eased fade darker", EASED_FADE[::-1], False, 1.5, 1.5),
]


def one_frame(frames: tuple[int, ...]) -> float:
    """The measure as it was before it saw two frames: each frame against the mean of its two neighbours."""
    return max(abs(frames[i] - (frames[i - 1] + frames[i + 1]) / 2) for i in range(1, len(frames) - 1))


@pytest.mark.parametrize(("frames", "two", "before", "now"), [case[1:] for case in SEQUENCES],
                         ids=[case[0] for case in SEQUENCES])
def test_the_flash_measure_scores_one_and_two_frame_pulses_and_nothing_else(frames, two, before, now):
    assert one_frame(frames) == pytest.approx(before)
    assert checks.flash(Grey(frames, Path("unused"), 960, 512)) == pytest.approx(now)
    assert (now > before) == two  # only a pulse of two frames reads differently from before


def faults(frames: tuple[int, ...], tmp_path: Path, monkeypatch) -> tuple[float, set[str]]:
    """The flash score the service records for a clip of these kept frames, and the measures it calls faults."""
    monkeypatch.setattr(checks, "Clip", Grey)  # the service builds its clip itself; this one is read from the given frames
    config = service.Config(port=0, gateway_url="http://unused", key="unused", work_dir=tmp_path,
                            recipes={RECIPE["id"]: RECIPE}, limits=dict(service.LIMITS))
    maker = service.Maker(config, service.Job("job", tmp_path, RECIPE["id"]), RECIPE, lambda: None)
    width, height = RECIPE["sizes"][0]
    clip = {"frames": maker.skip + len(frames)}
    found = maker._faults({"width": width, "height": height}, clip, (frames[0],) * maker.skip + frames)
    return clip["measured"]["flash"], {fault["measure"] for fault in found}


@pytest.mark.parametrize(("frames", "flashes"), [(frames, now > LIMIT) for _, frames, _, _, now in SEQUENCES],
                         ids=[case[0] for case in SEQUENCES])
def test_a_clip_over_the_recipes_flash_limit_is_a_bad_clip_and_one_under_it_is_not(frames, flashes, tmp_path, monkeypatch):
    score, found = faults(frames, tmp_path, monkeypatch)
    assert score == pytest.approx(checks.flash(Grey(frames, Path("unused"), 960, 512)))
    assert (score > LIMIT) == flashes == ("flash" in found), (score, found)


def test_a_flash_of_two_frames_that_passed_the_old_measure_is_now_a_fault(tmp_path, monkeypatch):
    """Two frames 4 levels lighter read 2 on the one-frame measure alone, which is the recipe's limit, so such a flash passed."""
    frames = calm(104, 104)
    assert one_frame(frames) == LIMIT == 2
    score, found = faults(frames, tmp_path, monkeypatch)
    assert score == 4 and "flash" in found


def test_a_clip_too_short_for_a_pair_keeps_its_one_frame_score():
    assert checks.flash(Grey((100, 104, 100), Path("unused"), 960, 512)) == 4
    assert checks.flash(Grey((100, 100, 100), Path("unused"), 960, 512)) == 0
