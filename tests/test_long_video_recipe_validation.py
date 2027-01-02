"""The recipe parser of the long video service refuses a recipe that would fail later. No video, sound tools or model needed."""
from __future__ import annotations

import copy
import json
import math

import pytest

from engines import long_video_server as service

VALID = {
    "id": "invented-loop", "name": "An invented loop", "sound": "none", "seconds": {"default": 2.5, "max": 8},
    "sizes": [[128, 96]],
    "words": {"model": "vision", "ask": "{count} moves. {wish}", "no_wish": "no wish", "scene": "A fixed camera.",
              "moves": ["It breathes."], "prompt": "{scene} | {move}"},
    "clip": {"workflow": "video.generate.test", "fps": 24, "frames": [25], "picture_inputs": ["image", "last_frame"],
             "inputs": {"steps": 2}},
    "checks": [{"measure": "end_distance", "max": 6, "hard": True, "says": "it does not come back"},
               {"measure": "farthest", "min": 5.0, "says": "nothing moves"}],
    "bad_clip": {"tries": 2, "then": "reuse"},
    "join": {"skip_frames": 2, "shared_frames": 3, "encode": []}}


def recipe(**parts):
    """VALID with some parts changed; a part given as None is left out."""
    made = copy.deepcopy(VALID)
    for where, value in parts.items():
        *path, last = where.split("__")
        place = made
        for step in path:
            place = place[step]
        if value is None:
            place.pop(last, None)
        else:
            place[last] = value
    return made


def load(tmp_path, *recipes):
    # allow_nan: JSON written by people may hold NaN or Infinity, and Python's reader takes them
    (tmp_path / "recipes.json").write_text(json.dumps({"recipes": list(recipes)}, allow_nan=True))
    return service.load_recipes(tmp_path / "recipes.json")


def test_the_shipped_recipes_still_load():
    recipes = service.load_recipes(service.RECIPES)
    assert set(recipes) == {"still-minute", "still-minute-fine", "voice-minute", "voice-minute-fine", "film-with-cuts"}


def nulled(place, key):
    """The invented recipe with a JSON null, which is not the same as a part that is left out."""
    made = copy.deepcopy(VALID)
    (made[place] if place else made)[key] = None
    return made


def limited(**limits):
    """The invented recipe with one check of its own: ``limits`` are its bounds."""
    return recipe(checks=[{"measure": "flash", "says": "it flashes", **limits}])


def test_a_recipe_that_works_is_taken_as_it_is(tmp_path, subtests):
    taken = [VALID, recipe(join__level_sound={"from_lufs": -60, "to_lufs": -22, "most_db": 26, "peak_db": -1}), *(recipe(clip__fps=fps) for fps in (23.976, 29.97, 0.5)),
             *(limited(**limits) for limits in ({"min": 5.0}, {"max": 6}, {"min": 5, "max": 5}, {"min": 0.5, "max": 7.25},
                                                {"min": -1, "max": 0}))]
    for given in taken:
        with subtests.test(fps=given["clip"]["fps"], checks=given["checks"]):
            assert load(tmp_path, given) == {"invented-loop": given}
    assert set(load(tmp_path, VALID, recipe(id="invented-loop-2"))) == {"invented-loop", "invented-loop-2"}


def test_a_recipe_that_would_fail_later_is_refused_with_its_name_and_the_field(tmp_path, subtests):
    named = r"recipe 'invented-loop': "
    refused = [
        (named + "id is used by more than one recipe", [[VALID, recipe(name="Another loop")]]),
        ("recipe number 2: id must be a name", [[VALID, recipe(id=ident)] for ident in (None, "", "   ", 7, True)] + [[VALID, nulled(None, "id")]]),
        (named + r"clip\.fps must be a positive finite number",
         [[recipe(clip__fps=fps)] for fps in (0, 0.0, -24, "24", None, True, math.nan, math.inf)]
         + [[nulled("clip", "fps")]]),
        (named + r"join\.skip_frames must be a whole number", [[recipe(join__skip_frames=skip)] for skip in (-1, 1.5, True, "2")]),
        (named + r"clip\.frames must be a list of whole numbers",
         [[recipe(clip__frames=frames)] for frames in ([25.5], [True], [25, 24.0], ["25"])]),
        (named + r"join\.shared_frames must be a whole number", [[recipe(join__shared_frames=shared)] for shared in (2.5, True, "3")]),
        (named + r"join\.even_sound_db must be a finite number",
         [[recipe(join__even_sound_db=even)] for even in (math.nan, math.inf, -6, "6", True)]),
        (named + r"join\.lift_sound holds from_db",
         [[recipe(join__lift_sound=lift)] for lift in (6, {"to_db": -26}, {"from_db": -20, "to_db": -26, "most_db": 18},
                                                       {"from_db": -50, "to_db": -26, "most_db": 0}, {"from_db": math.nan, "to_db": -26, "most_db": 18})]),
        (named + r"join\.level_sound holds from_lufs",
         [[recipe(join__level_sound=level)] for level in (6, {"to_lufs": -22},
                                                        {"from_lufs": -20, "to_lufs": -22, "most_db": 26, "peak_db": -1},
                                                        {"from_lufs": -60, "to_lufs": -22, "most_db": 26, "peak_db": -25},
                                                        {"from_lufs": -60, "to_lufs": -22, "most_db": math.nan, "peak_db": -1})]),
        (named + r"join\.lift_sound and join\.level_sound cannot be used together",
         [[recipe(join__lift_sound={"from_db": -50, "to_db": -26, "most_db": 18},
                  join__level_sound={"from_lufs": -60, "to_lufs": -22, "most_db": 26, "peak_db": -1})]]),
        (named + "needs sizes, and clips longer than their joins",
         [[recipe(clip__frames=[8], join__skip_frames=2, join__shared_frames=3)]]),
        (named + r"checks\[0\]\.min of the check 'flash' is greater than its max",
         [[limited(min=6, max=5)], [limited(min=0.01, max=0)]]),
        *((named + rf"checks\[0\]\.{bound} of the check 'flash' must be a finite number", [[limited(**{"max": 2, bound: value})]])
          for bound, value in (("min", "1"), ("max", None), ("max", True), ("min", math.nan), ("max", math.inf), ("min", -math.inf))),
    ]
    for says, given in refused:
        for number, recipes in enumerate(given):
            with subtests.test(says=says, number=number), pytest.raises(ValueError, match=says):
                load(tmp_path, *recipes)
