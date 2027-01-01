"""The words of a long video, by the kind of picture: checked movements, spares, and a film whatever the answer."""
from __future__ import annotations

import copy
import json
import shutil

import pytest

from engines import long_video_server as service
from engines import long_video_words as word_rules
from tests.support.fake_upstream.clip_gateway import ClipGateway
from tests.test_long_video_server import STILL, picture, running, submit, wait  # noqa: F401 - picture is a fixture

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="the service joins and measures with ffmpeg")

WORDS = service.load_recipes(service.RECIPES)["still-minute"]["words"]
RECIPE = {**copy.deepcopy(STILL), "words": {**copy.deepcopy(WORDS), "prompt": "{scene} | {move}"}}
ANIMAL = {"kind": "animal", "scene": "A dog sits in a garden, looking at the camera.",
          "moves": ["One ear turns a little, then back to the first pose.",
                    "The dog takes a step towards the camera, then returns to the first pose.",
                    "The dog opens its mouth wide, then rests as at the start.",
                    "The camera slowly travels around the dog.",
                    "A second person enters and waves at the dog.",
                    "Text appears over the dog.",
                    "One ear turns a little, then back to the first pose.",
                    "The chest rises with a slow breath, then rests as at the start."]}


def test_a_movement_that_breaks_its_kind_is_dropped_and_a_spare_takes_its_place():
    scene, moves = word_rules.clean(WORDS, ANIMAL, len(ANIMAL["moves"]), "")
    assert scene == ANIMAL["scene"]
    assert len(moves) == len(ANIMAL["moves"])
    assert moves[0] == ANIMAL["moves"][0] and moves[-1] == ANIMAL["moves"][-1]
    barred = ("step", "mouth", "camera slowly", "second person", "enters", "text", "appears")
    assert not any(word in move.lower() for move in moves for word in barred)
    assert all(one != other for one, other in zip(moves, moves[1:]))  # neighbours never repeat
    assert moves.count(ANIMAL["moves"][0]) == 1  # the doubled movement went too
    # The scene tells what the picture holds, a sign or a second person too; only a moving camera spoils it.
    shop = {**ANIMAL, "scene": "A dog sits by a shop sign, another person beside it appears calm."}
    assert word_rules.clean(WORDS, shop, 2, "")[0] == shop["scene"]
    assert word_rules.clean(WORDS, {**ANIMAL, "scene": "The camera pans over a dog."}, 2, "")[0] == WORDS["scene"]
    # Whole words only: a chair is not hair.
    person = {"kind": "person", "scene": "A woman sits at a table.",
              "moves": ["She sits in the chair and breathes slowly, then rests as at the start.",
                        "Her hair flies across her face, then rests as at the start."]}
    _, kept = word_rules.clean(WORDS, person, 2, "")
    assert kept[0] == person["moves"][0] and kept[1] != person["moves"][1]


def test_the_wish_wins_over_the_kind_but_never_over_what_breaks_the_loop():
    person = {"kind": "person", "scene": "A woman sits by a window.",
              "moves": ["Her hair blows gently in the wind, then rests as at the start.",
                        "She walks away from the table.",
                        "She breathes slowly, then rests as at the start."]}
    _, moves = word_rules.clean(WORDS, person, 3, "her hair blows in the wind, then she walks away")
    assert moves[0] == person["moves"][0]  # asked for by name, so hair may move
    assert moves[1] != person["moves"][1]  # leaving breaks the loop, wish or not
    assert word_rules.wish_note(WORDS, "she walks away") == WORDS["wish_refused"]["leaves"]
    assert word_rules.wish_note(WORDS, "the camera slowly travels round her") == WORDS["wish_refused"]["camera"]
    assert word_rules.wish_note(WORDS, "her hair blows in the wind") is None


FALLBACK = [f"{WORDS['scene']} | {move}" for move in WORDS["moves"][:3]]


@pytest.mark.parametrize(("said", "prompts"), [
    pytest.param("Here it is:\n```json\n" + json.dumps(ANIMAL) + "\n```\nDone.", None, id="wrapped"),
    pytest.param("not json at all {", FALLBACK, id="broken"),
    pytest.param('{"kind": "animal", "scene": "A dog", "moves": ["The dog bre', FALLBACK, id="cut"),
    pytest.param(json.dumps({**ANIMAL, "kind": "robot"}), FALLBACK, id="unknown kind"),
    pytest.param(None, FALLBACK, id="no seeing model"),
])
def test_whatever_the_seeing_model_answers_the_film_is_made(tmp_path, picture, said, prompts):
    with ClipGateway() as gateway, running(tmp_path, gateway, RECIPE) as client:
        gateway.words = said
        body = wait(client, submit(client, picture, seconds=2.5).json()["job"]["id"])
        assert body["state"] == "ready", body
        ordered = [order["prompt"] for order in gateway.orders]
        assert all(one != other for one, other in zip(ordered, ordered[1:]))
        if prompts is None:  # the wrapped animal answer was read and checked
            assert ordered[0].startswith(ANIMAL["scene"])
            assert not any(word in prompt.lower() for prompt in ordered for word in ("step", "mouth", "enters"))
            asked = json.dumps(gateway.asked[0])
            assert "landscape" in asked and "Leave alone" in asked  # the model was told the rules by kind
        else:
            assert ordered == prompts  # today's words, exactly


def test_a_wish_that_breaks_the_loop_is_left_out_and_the_report_says_so(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway, RECIPE) as client:
        gateway.words = "broken"
        wish = "the camera slowly travels round her"
        body = wait(client, submit(client, picture, seconds=2.5, prompt=wish).json()["job"]["id"])
        assert body["state"] == "ready", body
        assert body["report"]["words_note"] == WORDS["wish_refused"]["camera"]
        assert not any(wish in order["prompt"] for order in gateway.orders)


def test_a_recipe_whose_kinds_could_not_run_is_refused(tmp_path, subtests):
    shipped = service.load_recipes(service.RECIPES)
    assert all("kinds" in shipped[name]["words"] for name in ("still-minute", "still-minute-fine"))
    base = copy.deepcopy(shipped["still-minute"])

    def broken(change):
        recipe = copy.deepcopy(base)
        change(recipe["words"])
        (tmp_path / "recipes.json").write_text(json.dumps({"recipes": [recipe]}))
        return tmp_path / "recipes.json"

    refused = [
        ("words.kinds must hold exactly", lambda words: words["kinds"].pop("animal")),
        ("spares names 'mouth'", lambda words: words["kinds"]["animal"]["spares"].__setitem__(
            0, "The mouth opens wide, then rests.")),
        ("words.ask must hold", lambda words: words.__setitem__("ask", "{count} moves. {wish}")),
        ("whole words in lower case", lambda words: words["never"].__setitem__("text", ["TEXT"])),
        ("words.wish_refused must say", lambda words: words.pop("wish_refused")),
    ]
    for says, change in refused:
        with subtests.test(says=says), pytest.raises(ValueError, match=says):
            service.load_recipes(broken(change))
