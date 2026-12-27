"""Small pure-boundary regressions for the engine facts moved to data."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from engines import long_video_server as video
from gateway import likeness
from gateway.workflows_catalog import _example_value
from firehose_render import _render_backend_readiness
from tests.test_likeness import face, A, A_NEAR


def test_video_recipe_minimum_is_validated_and_used(tmp_path):
    data = json.loads(video.RECIPES.read_text())
    recipe = data["recipes"][0]
    recipe["seconds"]["min"] = 2
    recipe["seconds"]["default"] = max(2, recipe["seconds"]["default"])
    recipe["sound"] = "none"
    path = tmp_path / "recipes.json"
    path.write_text(json.dumps(data))
    recipes = video.load_recipes(path)
    (tmp_path / "picture").write_bytes(b"fixture")
    with pytest.raises(video.Refusal) as error:
        video.accept(SimpleNamespace(recipes=recipes), {"model": recipe["id"], "seconds": "1.5"}, tmp_path)
    assert error.value.status == 413 and "2 to " in error.value.message
    recipe["seconds"]["min"] = recipe["seconds"]["max"] + 1
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="seconds.min"):
        video.load_recipes(path)


def test_readiness_reports_observed_residency_and_no_unmeasured_model_state():
    def markup(health):
        return _render_backend_readiness({"aux_panels": [{"kind": "health_json", "output_key": "fixture", "title": "Fixture"}],
                                          "aux_health": {"fixture": health}})
    resident = markup({"status": "ok", "vram_gb": 0.5})
    assert "0.5 GB VRAM resident" in resident
    healthy = markup({"status": "ok"})
    assert "service up" in healthy and "model not resident" not in healthy and "TTS" not in healthy
    assert "fixture-loaded" in markup({"status": "ok", "loaded_model": "fixture-loaded"})


def test_example_asset_type_and_size_come_from_the_row():
    assert _example_value({"name": "sample", "type": "asset", "media_type": "audio/wav"}) == "data:audio/wav;base64,..."
    assert _example_value({"name": "size", "type": "string", "paired_size": {"max_width": 640, "max_height": 480}}) == "640x480"
    assert _example_value({"name": "size", "type": "string", "maximum": "800x400"}) == "800x400"


def test_infant_advice_is_from_the_recogniser_profile():
    ref = likeness.Person("fixture", (face(A, age=1),))
    rules = deepcopy(likeness.DEFAULT_RECOGNISER)
    rules["infant_advice"] = "fixture-specific caution"
    result = likeness.check_likeness([ref], [face(A_NEAR)], recogniser=rules)
    assert "fixture-specific caution" in result["people"][0]["notes"]
    rules.pop("infant_advice")
    result = likeness.check_likeness([ref], [face(A_NEAR)], recogniser=rules)
    assert any("infant" in note and "rank candidates" in note for note in result["people"][0]["notes"])
