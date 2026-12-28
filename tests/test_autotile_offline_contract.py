"""Pure autotile configuration contracts; no model, subprocess, or network."""

import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from PIL import Image


RUNTIME = Path(__file__).resolve().parents[1] / "skills" / "autotile-edge-stitch" / "scripts" / "runtime.py"


class AutotileOfflineContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = runpy.run_path(str(RUNTIME))

    def test_portable_ids_keep_display_spelling_but_share_canonical_key(self):
        validate_id = self.runtime["safe_spec_id"]
        key = self.runtime["spec_id_key"]
        composed, decomposed = "Café", "CAFE\u0301"
        self.assertEqual(validate_id(composed, "layer id"), composed)
        self.assertEqual(validate_id(decomposed, "layer id"), decomposed)
        self.assertEqual(key(composed), key(decomposed))
        self.assertNotEqual(key(composed), key("Cafe"))

    def test_required_value_preserves_the_original_path_and_names_missing_option(self):
        require = self.runtime["require"]
        supplied = Path("generated images")
        self.assertIs(require(supplied, "--output"), supplied)
        with self.assertRaisesRegex(ValueError, "--output is required"):
            require("  ", "--output")

    def test_workflow_output_resolves_nested_encoded_spaces_without_creating_files(self):
        output_path = self.runtime["comfy_output_path"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(
                output_path(root, "tiles/grass%20edge.png"),
                (root / "tiles" / "grass edge.png").resolve(),
            )
            self.assertEqual(list(root.iterdir()), [])

    def test_a_tile_may_carry_the_name_of_another_tiles_scratch_file(self):
        """The mask of ``b`` was once written to ``_b_mask.png`` in the output folder, over the tile ``_b_mask``."""
        # The pixel work is not under test, so the script gets a stand-in for numpy, which the test environment lacks.
        with TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, {"numpy": mock.MagicMock()}), \
                mock.patch.object(sys, "path", [str(RUNTIME.parent), *sys.path]):
            root, out = Path(tmp), Path(tmp) / "tiles"
            out.mkdir()
            earlier = [f"_b_{part}" for part in ("canvas", "mask", "big")]
            for tid in earlier:  # seed tiles that exist already are kept as they are
                Image.new("RGB", (4, 4), (10, 20, 30)).save(out / f"{tid}.png")
            before = {tid: (out / f"{tid}.png").read_bytes() for tid in earlier}
            spec = root / "spec.json"
            spec.write_text(json.dumps({"tile_size": 4, "edge_width": 1, "default_prompt": "grass", "tiles": [
                *({"id": tid, "seed_only": True} for tid in earlier),
                {"id": "b", "neighbors": {"W": "_b_mask"}}]}), encoding="utf-8")
            main = runpy.run_path(str(RUNTIME.with_name("build_set.py")))["main"]

            def stitch(reference, mask, prompt, output, **_options):
                Image.open(reference).save(output)

            argv = ["build_set.py", "--spec", str(spec), "--out-dir", str(out), "--seed-model", "fixture", "--skip-verify"]
            blank = Image.new("RGB", (4, 4))
            replaced = {"run_edge_stitch": stitch, "build_constraint_canvas": lambda *_args: (blank, blank),
                        "Image": mock.Mock(open=Image.open, fromarray=lambda _pixels: blank), "GatewayImageClient": mock.Mock(), "comfy_cli_args": lambda _args: []}
            with mock.patch.dict(main.__globals__, replaced), mock.patch.object(sys, "argv", argv):
                self.assertEqual(main(), 0)
            self.assertEqual({tid: (out / f"{tid}.png").read_bytes() for tid in earlier}, before)
            self.assertEqual({path.stem for path in out.iterdir()}, {*earlier, "b"})


if __name__ == "__main__":
    unittest.main()
