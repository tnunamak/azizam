"""Pure autotile configuration contracts; no model, subprocess, or network."""

import json
import importlib.util
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from PIL import Image


RUNTIME = Path(__file__).resolve().parents[1] / "skills" / "autotile-edge-stitch" / "scripts" / "runtime.py"


def load_skill_script(name, numpy=None):
    """Load a script of the skill. The hermetic environment has no NumPy, so a stand-in takes its place by default."""
    modules = {"numpy": mock.MagicMock()} if numpy is None else {}
    with mock.patch.object(sys, "path", [str(RUNTIME.parent), *sys.path]), mock.patch.dict(sys.modules, modules):
        return runpy.run_path(str(RUNTIME.with_name(name)))


class AutotileOfflineContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = runpy.run_path(str(RUNTIME))

    def test_direct_tile_failed_encoding_does_not_publish_partial_picture(self):
        direct = load_skill_script("build_direct.py")
        empty = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
        with TemporaryDirectory() as tmp, mock.patch.object(Image, "fromarray", lambda _pixels: empty):
            root = Path(tmp)
            out = root / "tile_00.png"
            first = Image.new("RGBA", (4, 4), (1, 2, 3, 4))
            first.save(out)
            before = out.read_bytes()

            def interrupted(_image, path, *args, **kwargs):
                Path(path).write_bytes(b"partial")
                raise OSError("failed encoding")

            with mock.patch.object(Image.Image, "save", interrupted):
                with self.assertRaisesRegex(OSError, "failed encoding"):
                    direct["generate_tile"](0, 4, "fixture", 1, 1, None, None, out, root, [])
            self.assertEqual(out.read_bytes(), before)
            self.assertEqual(list(root.iterdir()), [out])
            direct["generate_tile"](0, 4, "fixture", 1, 1, None, None, out, root, [])
            with Image.open(out) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.getpixel((0, 0)), (0, 0, 0, 0))

    def test_direct_tile_failed_edge_stitch_does_not_publish_partial_picture(self):
        from types import SimpleNamespace
        direct = load_skill_script("build_direct.py")
        pictures = (Image.new("RGB", (4, 4)), Image.new("L", (4, 4)))
        with TemporaryDirectory() as tmp, mock.patch.dict(
                direct["generate_tile"].__globals__, build_tile_canvas_mask=lambda *_args: pictures):
            root = Path(tmp)
            out = root / "tile_01.png"

            def interrupted(args):
                Path(args[args.index("--output") + 1]).write_bytes(b"partial")
                return SimpleNamespace(returncode=1)

            with mock.patch.object(direct["subprocess"], "run", interrupted):
                with self.assertRaises(SystemExit):
                    direct["generate_tile"](1, 4, "fixture", 1, 1, None, None, out, root, [])
            self.assertEqual(list(root.iterdir()), [])

    def test_hard_composite_refuses_high_depth_reference_before_writing(self):
        composite = load_skill_script("edge_stitch.py")["hard_post_composite"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref, generated, mask, out = (root / name for name in ("ref.png", "generated.png", "mask.png", "out.png"))
            Image.new("I;16", (2, 2), 4096).save(ref)
            Image.new("L", (2, 2), 42).save(generated)
            Image.new("L", (2, 2), 0).save(mask)
            with self.assertRaisesRegex(SystemExit, "Convert the reference to 8 bits per channel"):
                composite(ref, generated, mask, out)
            self.assertFalse(out.exists())

    def test_hard_composite_refuses_16bit_rgb_even_when_decoder_mode_is_rgb(self):
        import struct
        import zlib

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        composite = load_skill_script("edge_stitch.py")["hard_post_composite"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref, generated, mask, out = (root / name for name in ("ref.png", "generated.png", "mask.png", "out.png"))
            ref.write_bytes(b"\x89PNG\r\n\x1a\n" +
                            chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 16, 2, 0, 0, 0)) +
                            chunk(b"IDAT", zlib.compress(b"\x00" + struct.pack(">HHH", 4096, 8192, 16384))) +
                            chunk(b"IEND", b""))
            with Image.open(ref) as image:
                self.assertEqual(image.mode, "RGB")
            Image.new("RGB", (1, 1)).save(generated)
            Image.new("L", (1, 1), 0).save(mask)
            with self.assertRaisesRegex(SystemExit, "Convert the reference to 8 bits per channel"):
                composite(ref, generated, mask, out)
            self.assertFalse(out.exists())

    def test_ordinary_references_are_not_refused(self):
        check = load_skill_script("edge_stitch.py")["require_8bit_reference"]
        with TemporaryDirectory() as tmp:
            for mode in ("1", "L", "LA", "P", "RGB", "RGBA"):
                path = Path(tmp) / f"{mode}.png"
                Image.new(mode, (2, 2)).save(path)
                with self.subTest(mode=mode), Image.open(path) as image:
                    check(image)
                    image.tile = [tuple(tile) for tile in image.tile]  # as Pillow 10 keeps them
                    check(image)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "compares pixels with NumPy")
    def test_hard_composite_keeps_ordinary_image_modes(self):
        import numpy
        composite = load_skill_script("edge_stitch.py", numpy)["hard_post_composite"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref, generated, mask, out = (root / name for name in ("ref.png", "generated.png", "mask.png", "out.png"))
            Image.new("L", (2, 2), 0).save(mask)
            for mode, color in [("L", 42), ("RGBA", (3, 10, 20, 90)), ("P", 1)]:
                image = Image.new(mode, (2, 2), color)
                if mode == "P":
                    image.putpalette([0, 0, 0, 7, 8, 9] + [0] * 762)
                image.save(ref)
                image.save(generated)
                composite(ref, generated, mask, out)
                with Image.open(out) as result:
                    self.assertEqual(result.mode, mode)
                    self.assertEqual(result.getpixel((0, 0)), color)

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


@unittest.skipUnless(importlib.util.find_spec("numpy"), "requires local NumPy for CPU fixture math")
class AutotilePixelTests(unittest.TestCase):
    def test_mixed_quadrants_sample_inpainted_regions(self):
        import numpy as np
        composite = load_skill_script("build_dualgrid.py", np)["composite_tile"]
        palette = {"filled": np.full((4, 4, 3), 10, dtype=np.uint8),
                   "empty": np.full((4, 4, 3), 20, dtype=np.uint8)}
        slices = {"TL": (slice(0, 2), slice(0, 2)), "TR": (slice(0, 2), slice(2, 4)),
                  "BL": (slice(2, 4), slice(0, 2)), "BR": (slice(2, 4), slice(2, 4))}
        opposite = {"TL": "BR", "TR": "BL", "BL": "TR", "BR": "TL"}
        for corner in slices:
            arr = np.full((4, 4, 3), 99, dtype=np.uint8)  # generated sentinel
            arr[slices[corner]] = 10
            arr[slices[opposite[corner]]] = 20
            palette["trans_" + corner] = arr
        for bits in range(16):
            out = composite(palette, bits, 4)
            for i, corner in enumerate(slices):
                a = bool(bits & (1 << i))
                b = bool(bits & (1 << (3-i)))
                expected = 99 if a != b else 10 if a else 20
                self.assertTrue(np.all(out[slices[corner]] == expected), (bits, corner))

    def test_same_color_transition_keeps_known_alpha_corners(self):
        import numpy as np
        alpha = load_skill_script("build_layered.py", np)["add_alpha_for_layer"]
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "tile.png"
            corners = {"NW": ((0, 0), (3, 3)), "NE": ((3, 0), (0, 3)),
                       "SW": ((0, 3), (3, 0)), "SE": ((3, 3), (0, 0))}
            for corner, (filled, empty) in corners.items():
                Image.new("RGB", (4, 4), (42, 42, 42)).save(p)
                alpha(p, corner, 4)
                with Image.open(p) as im:
                    self.assertEqual(im.getpixel(filled), (42, 42, 42, 255))
                    self.assertEqual(im.getpixel(empty), (42, 42, 42, 0))

    def test_palette_composite_maps_generated_colors_to_reference_palette(self):
        import numpy as np
        composite = load_skill_script("edge_stitch.py", np)["hard_post_composite"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref, generated, mask, out = (root / n for n in ("ref.png", "generated.png", "mask.png", "out.png"))
            palette = [255, 0, 0, 0, 0, 255] + [0] * 762
            image = Image.new("P", (2, 1), 0)
            image.putpalette(palette)
            image.save(ref, transparency=0)
            Image.new("RGB", (2, 1), (0, 0, 245)).save(generated)
            m = Image.new("L", (2, 1), 0); m.putpixel((1, 0), 255); m.save(mask)
            composite(ref, generated, mask, out)
            with Image.open(out) as result:
                self.assertEqual(result.mode, "P")
                self.assertEqual([result.getpixel((0, 0)), result.getpixel((1, 0))], [0, 1])
                self.assertEqual(result.getpalette(), palette)
                self.assertEqual(result.info.get("transparency"), 0)


if __name__ == "__main__":
    unittest.main()
