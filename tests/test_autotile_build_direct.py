"""Published tilesets must survive an attempted in-place rebuild."""
import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest


def fixture_builder(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "skills/autotile-edge-stitch/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    # The CLI guard needs no pixel operations; these optional packages are
    # deliberately inert so the test also runs in the gateway-only environment.
    monkeypatch.setitem(sys.modules, "numpy", types.ModuleType("numpy"))
    pil = types.ModuleType("PIL")
    pil.Image = types.ModuleType("PIL.Image")
    monkeypatch.setitem(sys.modules, "PIL", pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", pil.Image)
    spec = importlib.util.spec_from_file_location("published_test_build_direct", scripts / "build_direct.py")
    builder = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, builder)
    spec.loader.exec_module(builder)
    monkeypatch.setattr(builder, "GatewayImageClient", types.SimpleNamespace(from_args=lambda args: object()))
    monkeypatch.setattr(builder, "add_gateway_args", lambda parser: None)
    monkeypatch.setattr(builder, "add_comfy_args",
                        lambda parser: parser.set_defaults(comfy_input_dir=tmp_path / "input"))
    monkeypatch.setattr(builder, "comfy_cli_args", lambda args: [])
    return builder


def test_refuses_to_overwrite_published_tileset(tmp_path, monkeypatch):
    builder = fixture_builder(tmp_path, monkeypatch)
    out_dir = tmp_path / "published"
    (out_dir / "base").mkdir(parents=True)
    originals = {
        "manifest.json": b'{"published": true}\n',
        "base/tile_00.png": b"original tile zero",
        "base/tile_01.png": b"original tile one",
    }
    for name, data in originals.items():
        (out_dir / name).write_bytes(data)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps({
        "size": 2, "steps": 1,
        "layers": [{"id": "base", "filled_prompt": "base texture"}],
    }))
    entered = []

    def build_layer_direct(**kwargs):
        entered.append(kwargs["layer_id"])
        (out_dir / "base/tile_00.png").write_bytes(b"replacement tile")
        return {"id": kwargs["layer_id"], "is_base": True}

    monkeypatch.setattr(builder, "build_layer_direct", build_layer_direct)
    monkeypatch.setattr(sys, "argv", [
        "build_direct.py", "--out-dir", str(out_dir), "--spec", str(spec_path),
        "--texture-model", "fixture-texture",
    ])

    with pytest.raises(SystemExit) as exit_info:
        builder.main()
    assert exit_info.value.code == 2
    assert entered == []
    assert {name: (out_dir / name).read_bytes() for name in originals} == originals


def fixture_build_args(tmp_path, monkeypatch, out_dir):
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps({
        "size": 2, "steps": 1,
        "layers": [{"id": "base", "filled_prompt": "base texture"}],
    }))
    argv = ["build_direct.py", "--out-dir", str(out_dir), "--spec", str(spec_path),
            "--texture-model", "fixture-texture"]
    monkeypatch.setattr(sys, "argv", argv)
    return argv


def test_failed_gate_leaves_diagnostic_and_can_resume_existing_tiles(tmp_path, monkeypatch):
    builder = fixture_builder(tmp_path, monkeypatch)
    out_dir = tmp_path / "resumable"
    argv = fixture_build_args(tmp_path, monkeypatch, out_dir)
    tile = out_dir / "tile_00.png"

    def build_layer_direct(**kwargs):
        if kwargs["reuse_existing"]:
            assert tile.read_bytes() == b"fixture tile"
            return {"id": "base", "gate1_pass": True}
        tile.write_bytes(b"fixture tile")
        return {"id": "base", "gate1_pass": False, "gate1_fails": [[0, False, "fixture gate failed"]]}

    monkeypatch.setattr(builder, "build_layer_direct", build_layer_direct)
    assert builder.main() == 1
    assert not (out_dir / "manifest.json").exists()
    assert json.loads((out_dir / "manifest.failed.json").read_text())["layers"][0]["gate1_pass"] is False
    monkeypatch.setattr(sys, "argv", [*argv, "--reuse-existing"])
    assert builder.main() == 0
    assert json.loads((out_dir / "manifest.json").read_text())["layers"][0]["gate1_pass"] is True
    assert not (out_dir / "manifest.failed.json").exists()


def test_partial_manifest_write_does_not_block_rerun(tmp_path, monkeypatch):
    builder = fixture_builder(tmp_path, monkeypatch)
    out_dir = tmp_path / "interrupted"
    fixture_build_args(tmp_path, monkeypatch, out_dir)
    manifest = out_dir / "manifest.json"
    monkeypatch.setattr(builder, "build_layer_direct", lambda **kw: {"id": kw["layer_id"], "gate1_pass": True})
    real_open = Path.open

    class InterruptedWriter:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def write(self, content):
            self.stream.write(content[:8])
            self.stream.flush()
            raise OSError("fixture interrupted manifest write")

    def interrupted_open(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if mode == "x" and (path == manifest or path.name.startswith(".manifest.")):
            return InterruptedWriter(stream)
        return stream

    with monkeypatch.context() as interrupted:
        interrupted.setattr(Path, "open", interrupted_open)
        with pytest.raises(OSError, match="interrupted manifest write"):
            builder.main()

    assert not manifest.exists()
    assert not list(out_dir.glob(".manifest.*.tmp"))
    assert builder.main() == 0
    assert json.loads(manifest.read_text())["layers"][0]["gate1_pass"] is True


def test_manifest_published_during_build_is_not_replaced(tmp_path, monkeypatch):
    builder = fixture_builder(tmp_path, monkeypatch)
    out_dir = tmp_path / "racing-publish"
    fixture_build_args(tmp_path, monkeypatch, out_dir)
    manifest = out_dir / "manifest.json"
    competing = b'{"published":"other build"}\n'

    def build_layer_direct(**kwargs):
        manifest.write_bytes(competing)
        return {"id": kwargs["layer_id"], "gate1_pass": True}

    monkeypatch.setattr(builder, "build_layer_direct", build_layer_direct)
    assert builder.main() == 1
    assert manifest.read_bytes() == competing
