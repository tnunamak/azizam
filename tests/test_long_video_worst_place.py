"""``end_worst_place`` of ``engines/long_video_checks.py`` on invented pictures: no ffmpeg, no video file, no graphics card.

A hand or a cup that did not come back at the join must read the same wherever it lands, also across the lines of a grid of
tiles: there the old measure, which looked only at tiles spaced a tile apart, read a quarter of the change."""
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from engines import long_video_checks as checks

RECIPES = json.loads(Path(checks.__file__).with_name("long_video_recipes.json").read_text())["recipes"]
LIMIT = next(rule["max"] for recipe in RECIPES if recipe["id"] == "still-minute"
             for rule in recipe["checks"] if rule["measure"] == "end_worst_place")


class Given(checks.Clip):
    """A clip of which only the last frame (``path``) and the picture (``still``) are given, at a thumbnail of ``width`` x
    ``height``."""

    @property
    def _thumb(self):
        return self.width, self.height

    @property
    def frames(self):
        return [self.picture, self.picture, self.path]

    @property
    def picture(self):
        return self.still


def picture(width, height, level=100) -> bytes:
    return bytes([level]) * (width * height * 3)


def painted(width, height, left, top, side_w, side_h, *, change=80, base=None) -> bytes:
    """``base`` (an even picture of 100 if not given) with every colour of one rectangle ``change`` levels brighter."""
    frame = bytearray(base or picture(width, height))
    for y in range(top, top + side_h):
        for x in range(left, left + side_w):
            for channel in range(3):
                frame[(y * width + x) * 3 + channel] += change
    return bytes(frame)


def direct(last: bytes, given: bytes, width: int, height: int) -> float:
    """The worst mean colour difference of any tile, every tile read on its own: slow, and plainly right."""
    tile_w, tile_h = min(checks.TILE, width), min(checks.TILE, height)

    def mean(left, top):
        values = [abs(last[(y * width + x) * 3 + channel] - given[(y * width + x) * 3 + channel])
                  for y in range(top, top + tile_h) for x in range(left, left + tile_w) for channel in range(3)]
        return sum(values) / len(values)

    return max(mean(left, top) for top in range(height - tile_h + 1) for left in range(width - tile_w + 1))


def worst(last: bytes, width: int, height: int, given: bytes | None = None) -> float:
    return checks.end_worst_place(Given(last, given or picture(width, height), width, height))


def test_the_thumbnails_of_the_cases_below_are_those_of_real_canvases():
    sizes = {size: checks.Clip(Path("unused"), Path("unused"), *size)._thumb for size in ((960, 960), (512, 960), (100, 960))}
    assert sizes == {(960, 960): (96, 96), (512, 960): (52, 96), (100, 960): (10, 96)}
    assert LIMIT == 30


# (width, height) of a thumbnail, and where a patch of a tile (or of the whole narrow side) lands: across both lines of the grid
# in the middle, at an origin of the grid, and flush with the far edges.
PLACES = {
    (96, 96): {"across": (42, 42), "aligned": (48, 48), "edge": (84, 84)},
    (52, 96): {"across": (18, 42), "aligned": (24, 48), "edge": (40, 84)},
    (10, 96): {"across": (0, 42), "aligned": (0, 48), "edge": (0, 84)},
}


def a_patch_that_did_not_come_back_reads_its_whole_change_wherever_it_lands_case(size, where):
    width, height = size
    left, top = PLACES[size][where]
    side_w, side_h = min(checks.TILE, width), min(checks.TILE, height)
    last = painted(width, height, left, top, side_w, side_h)
    assert worst(last, width, height) == pytest.approx(80)  # the old grid read 20 "across" on 96 x 96
    assert worst(last, width, height) > LIMIT
    whole = checks.end_distance(Given(last, picture(width, height), width, height))
    assert whole == pytest.approx(80 * side_w * side_h / (width * height))  # 1.25 on 96 x 96: the whole picture sees too little


def test_a_patch_that_did_not_come_back_reads_its_whole_change_wherever_it_lands(subtests):
    for size, where in [(size, where) for size in PLACES for where in PLACES[size]]:
        with subtests.test(size=size, where=where):
            a_patch_that_did_not_come_back_reads_its_whole_change_wherever_it_lands_case(size, where)


def a_change_of_the_whole_picture_reads_its_own_size_case(size):
    width, height = size
    assert worst(picture(width, height, 105), width, height) == pytest.approx(5)
    assert worst(picture(width, height, 95), width, height) == pytest.approx(5)


def test_a_change_of_the_whole_picture_reads_its_own_size(subtests):
    for size in PLACES:
        with subtests.test(size=size):
            a_change_of_the_whole_picture_reads_its_own_size_case(size)


def a_small_mark_whose_tile_stays_below_the_limit_passes_case(size):
    width, height = size
    last = painted(width, height, 3, 50, 3, 3)  # 9 pixels of 80 in a tile of 144 (or of 120 when narrow)
    assert worst(last, width, height) == pytest.approx(80 * 9 / (min(checks.TILE, width) * min(checks.TILE, height)))
    assert worst(last, width, height) < LIMIT


def test_a_small_mark_whose_tile_stays_below_the_limit_passes(subtests):
    for size in PLACES:
        with subtests.test(size=size):
            a_small_mark_whose_tile_stays_below_the_limit_passes_case(size)


def the_measure_is_the_worst_of_every_tile_read_on_its_own_case(width, height):
    tiles = random.Random(width * 100 + height)
    given = bytes(tiles.randrange(256) for _ in range(width * height * 3))
    noisy = bytes(min(255, max(0, value + tiles.randrange(-20, 21))) for value in given)
    assert worst(noisy, width, height, given) == pytest.approx(direct(noisy, given, width, height))
    tile_w, tile_h = min(checks.TILE, width), min(checks.TILE, height)
    darker = bytes(max(0, value - 90) for value in given)
    for left, top in ((width - tile_w, height - tile_h), (width - tile_w, 0), (0, height - tile_h)):  # the last legal places
        last = bytearray(noisy)
        for y in range(top, top + tile_h):
            at = (y * width + left) * 3
            last[at:at + tile_w * 3] = darker[at:at + tile_w * 3]
        assert worst(bytes(last), width, height, given) == pytest.approx(direct(bytes(last), given, width, height))


def test_the_measure_is_the_worst_of_every_tile_read_on_its_own(subtests):
    for width, height in [(12, 12), (20, 15), (15, 20), (7, 30), (30, 7), (25, 13)]:
        with subtests.test(width=width, height=height):
            the_measure_is_the_worst_of_every_tile_read_on_its_own_case(width, height)
