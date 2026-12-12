import importlib.util
import sys
from pathlib import Path

import yaml

GRID_PATH = Path(__file__).resolve().parents[1] / "gateway" / "video_grid.py"


def _grid_with_release_multiple(patch, multiple):
    """A private copy of the video grid module that reads the release's size multiple as ``multiple``.

    It is loaded under its own name, not through ``importlib.reload(gateway.video_grid)``: a reload replaces the classes
    that other modules and tests already hold, so a later ``isinstance`` check against them fails.
    """
    original = yaml.safe_load

    def load(text):
        doc = original(text)
        if isinstance(doc, dict) and 'workflow_fact_source' in doc:
            doc['workflow_fact_source']['facts']['size']['multiple']['default'] = multiple
        return doc

    patch.setattr(yaml, 'safe_load', load)
    spec = importlib.util.spec_from_file_location('_video_grid_release_multiple', GRID_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves the copy's string annotations through sys.modules, so the copy is registered while it loads;
    # the patch removes the entry again when the test's context ends.
    patch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_direct_size_uses_release_multiple(monkeypatch):
    from gateway import video_grid as grid
    assert grid.SizeSpec('128x128','256x256').multiple == 32
    with monkeypatch.context() as patch:
        release = _grid_with_release_multiple(patch, 16)
        assert release.SizeSpec('128x128','256x256').multiple == 16
        assert release.configured_facts({}, {}).size.multiple == 16
        assert release.video_facts({'capability':'sample','sample':{'size':{'default':'128x128','max':'256x256'}}}).size.multiple == 16
    assert grid.SizeSpec('128x128','256x256').multiple == 32
