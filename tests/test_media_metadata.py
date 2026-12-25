"""Hermetic tests for gateway.media_metadata (lossless strip/embed).

Real PNG/JPEG/WebP bytes come from Pillow; audio/video from ffmpeg lavfi.
ffmpeg-dependent tests skip when ffmpeg/ffprobe/the codec is missing.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest
from PIL import Image, ImageOps, features  # noqa: E402

from gateway import media_metadata as mm  # noqa: E402
from gateway import media_delivery
from tests.test_adapter_differential_s7_mesh_rows import rig as mesh_rig

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
SKIP_FF = "ffmpeg/ffprobe not installed"
BIG = json.dumps({"k": "x" * 30000, "n": [1, 2, 3]})


def _image(size=(32, 24)) -> Image.Image:
    img = Image.new("RGB", size)
    img.putdata([((x * 7) % 256, (y * 11) % 256, (x * y) % 256)
                 for y in range(size[1]) for x in range(size[0])])
    return img


def _png_with_text() -> bytes:
    from PIL.PngImagePlugin import PngInfo
    info = PngInfo()
    info.add_text("prompt", '{"1": {}}')
    info.add_text("workflow", '{"nodes": []}')
    info.add_itxt("note", "café")
    info.add_text("z", "zipped", zip=True)
    buf = io.BytesIO()
    _image().save(buf, "PNG", pnginfo=info)
    return buf.getvalue()


def _chunks(png: bytes):
    pos = 8
    while pos < len(png):
        length = struct.unpack(">I", png[pos:pos + 4])[0]
        yield png[pos + 4:pos + 8], png[pos + 8:pos + 8 + length]
        pos += 12 + length


def _idat(png: bytes) -> bytes:
    return b"".join(d for t, d in _chunks(png) if t == b"IDAT")


def _px(data: bytes):
    img = Image.open(io.BytesIO(data))
    img.load()
    return img.mode, img.size, list(img.convert("RGBA").getdata())


def _jpeg_segments(data: bytes):
    """Return ([(marker, payload)], scan_bytes_list)."""
    segs, scans, pos = [], [], 2
    while pos < len(data):
        assert data[pos] == 0xFF
        m = data[pos + 1]
        pos += 2
        if m == 0xD9:
            break
        ln = struct.unpack(">H", data[pos:pos + 2])[0]
        segs.append((m, data[pos + 2:pos + ln]))
        pos += ln
        if m == 0xDA:
            start = pos
            while not (data[pos] == 0xFF and data[pos + 1] not in (0, 0xFF)
                       and not 0xD0 <= data[pos + 1] <= 0xD7):
                pos += 1
            scans.append(data[start:pos])
    return segs, scans


def _riff_chunks(data: bytes):
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    assert struct.unpack("<I", data[4:8])[0] == len(data) - 8
    pos, out = 12, []
    while pos < len(data):
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        out.append((data[pos:pos + 4], data[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    return out


class KindTests(unittest.TestCase):
    def test_media_kind(self):
        cases = {
            ".png": "png", "image/png": "png", "PNG": "png", ".jpg": "jpeg",
            ".jpeg": "jpeg", "image/jpeg": "jpeg", ".webp": "webp",
            "image/webp": "webp", ".mp4": "video", "video/webm": "video",
            ".mov": "video", ".mkv": "video", ".webm": "video", ".wav": "audio",
            ".flac": "audio", ".mp3": "audio", ".ogg": "audio", ".m4a": "audio",
            "audio/mpeg": "audio", ".txt": None, "": None, "text/plain": None,
        }
        for key, want in cases.items():
            self.assertEqual(mm.media_kind(key), want, key)

    def test_unknown_refused(self):
        # A .txt holding "abc" is a File and passes unchanged (test_a_file_that_is_not_media_passes_unchanged).
        for suffix in (".png", ".jpg", ".webp"):
            with self.assertRaises(mm.MediaMetadataError):
                mm.strip_metadata(b"abc", suffix)


class PngTests(unittest.TestCase):
    def test_strip_keeps_pixels_and_idat(self):
        src = _png_with_text()
        self.assertIn("prompt", mm.png_text_chunks(src))
        out = mm.strip_metadata(src, ".png")
        self.assertEqual(mm.png_text_chunks(out), {})
        self.assertEqual(_idat(out), _idat(src))
        self.assertEqual(_px(out), _px(src))
        types = {t for t, _ in _chunks(out)}
        self.assertFalse(types & {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"})
        self.assertTrue({b"IHDR", b"IDAT", b"IEND"} <= types)

    def test_strip_keeps_ancillary_non_metadata(self):
        src = _png_with_text()
        extra = mm._png_chunk(b"gAMA", struct.pack(">I", 45455)) + \
            mm._png_chunk(b"tIME", b"\x07\xe9\x01\x01\x00\x00\x00") + \
            mm._png_chunk(b"pHYs", struct.pack(">IIB", 1, 1, 1))
        first_idat = src.index(b"IDAT") - 4
        src = src[:first_idat] + extra + src[first_idat:]
        out = mm.strip_metadata(src, "image/png")
        types = [t for t, _ in _chunks(out)]
        self.assertIn(b"gAMA", types)
        self.assertIn(b"pHYs", types)
        self.assertNotIn(b"tIME", types)

    def test_embed_roundtrip_and_replace(self):
        src = _png_with_text()
        out = mm.embed_png_text(src, {"prompt": "new", "azizam": BIG, "u": "café ☃"})
        got = mm.png_text_chunks(out)
        self.assertEqual(got["prompt"], "new")
        self.assertEqual(got["azizam"], BIG)
        self.assertEqual(got["u"], "café ☃")
        self.assertEqual(got["workflow"], '{"nodes": []}')  # kept
        self.assertEqual(_idat(out), _idat(src))
        self.assertEqual(_px(out), _px(src))
        types = [t for t, _ in _chunks(out)]
        self.assertEqual(sum(1 for t, d in _chunks(out)
                             if t == b"tEXt" and d.startswith(b"prompt\x00")), 1)
        first_idat = types.index(b"IDAT")
        text_idx = [i for i, t in enumerate(types) if t in (b"tEXt", b"iTXt")]
        self.assertTrue(all(i < first_idat for i in text_idx if
                            _chunks_list(out)[i][1].startswith((b"azizam", b"u\x00"))))
        # PIL agrees
        self.assertEqual(Image.open(io.BytesIO(out)).text["azizam"], BIG)

    def test_embed_on_stripped(self):
        out = mm.embed_png_text(mm.strip_metadata(_png_with_text(), ".png"), {"a": "b"})
        self.assertEqual(mm.png_text_chunks(out), {"a": "b"})


def _chunks_list(png):
    return list(_chunks(png))


class JpegTests(unittest.TestCase):
    def _src(self, **kw) -> bytes:
        img = _image((48, 40))
        exif = mm.exif_bytes({"prompt": "{}", "workflow": "{}"})
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85, exif=exif, comment=b"secret comment",
                 icc_profile=_icc(), **kw)
        return buf.getvalue()

    def _check(self, src):
        self.assertTrue(len(Image.open(io.BytesIO(src)).getexif()) > 0)
        segs_in, scans_in = _jpeg_segments(src)
        self.assertIn(0xE1, [m for m, _ in segs_in])
        self.assertIn(0xFE, [m for m, _ in segs_in])
        out = mm.strip_metadata(src, ".jpg")
        segs, scans = _jpeg_segments(out)
        markers = [m for m, _ in segs]
        self.assertNotIn(0xE1, markers)
        self.assertNotIn(0xFE, markers)
        self.assertNotIn(0xED, markers)
        self.assertIn(0xE0, markers)  # JFIF
        self.assertIn(0xE2, markers)  # ICC
        self.assertEqual(len(Image.open(io.BytesIO(out)).getexif()), 0)
        self.assertEqual(scans, scans_in)
        self.assertEqual(_px(out), _px(src))
        self.assertNotIn(b"secret comment", out)
        return out

    def test_strip_baseline(self):
        self._check(self._src())

    def test_strip_progressive_multi_scan(self):
        src = self._src(progressive=True)
        _, scans = _jpeg_segments(src)
        self.assertGreater(len(scans), 1)
        self._check(src)

    def test_strip_with_restart_markers_and_adobe(self):
        src = self._src()
        # inject APP14 Adobe + APP13 before SOS to prove keep / drop
        adobe = b"\xff\xee" + struct.pack(">H", 14) + b"Adobe\x00\x64\x00\x00\x00\x00\x01"
        ps = b"\xff\xed" + struct.pack(">H", 11) + b"Photoshop"
        pos = src.index(b"\xff\xda")
        src = src[:pos] + adobe + ps + src[pos:]
        out = mm.strip_metadata(src, "image/jpeg")
        markers = [m for m, _ in _jpeg_segments(out)[0]]
        self.assertIn(0xEE, markers)
        self.assertNotIn(0xED, markers)

    def test_stuffing_in_scan_preserved(self):
        # noisy image produces many 0xFF00 stuffed bytes
        import random
        rnd = random.Random(3)
        img = Image.new("RGB", (64, 64))
        img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                     for _ in range(64 * 64)])
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=95, comment=b"c")
        src = buf.getvalue()
        self.assertIn(b"\xff\x00", src)
        out = mm.strip_metadata(src, ".jpeg")
        self.assertEqual(_jpeg_segments(out)[1], _jpeg_segments(src)[1])
        self.assertEqual(_px(out), _px(src))


def _icc() -> bytes:
    from PIL import ImageCms
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


class WebpTests(unittest.TestCase):
    XMP = b'<x:xmpmeta xmlns:x="adobe:ns:meta/">odd</x:xmpmeta>'  # odd length on purpose

    def _src(self, **kw) -> bytes:
        buf = io.BytesIO()
        _image((33, 21)).save(buf, "WEBP", exif=mm.exif_bytes({"prompt": "{}"}),
                              xmp=self.XMP + b"!" * (len(self.XMP) % 2 == 0), **kw)
        return buf.getvalue()

    def _check(self, src, lossless):
        kinds_in = [t for t, _ in _riff_chunks(src)]
        self.assertIn(b"EXIF", kinds_in)
        self.assertIn(b"XMP ", kinds_in)
        out = mm.strip_metadata(src, ".webp")
        kinds = [t for t, _ in _riff_chunks(out)]  # also asserts RIFF size
        self.assertNotIn(b"EXIF", kinds)
        self.assertNotIn(b"XMP ", kinds)
        vp8x = dict(_riff_chunks(out))[b"VP8X"]
        self.assertEqual(vp8x[0] & 0x0C, 0)
        self.assertEqual(len(Image.open(io.BytesIO(out)).getexif()), 0)
        self.assertEqual(_px(out), _px(src))
        for t, d in _riff_chunks(src):
            if t in (b"VP8 ", b"VP8L"):
                self.assertEqual(dict(_riff_chunks(out))[t], d)
        if lossless:
            self.assertIn(b"VP8L", kinds)
        return out

    def test_lossless(self):
        self._check(self._src(lossless=True), True)

    def test_lossy(self):
        self._check(self._src(quality=80), False)

    def test_animated(self):
        frames = [_image((16, 16)), Image.new("RGB", (16, 16), (200, 10, 10))]
        buf = io.BytesIO()
        frames[0].save(buf, "WEBP", save_all=True, append_images=frames[1:],
                       duration=50, lossless=True, exif=mm.exif_bytes({"prompt": "{}"}),
                       xmp=b"<x/>")
        src = buf.getvalue()
        out = mm.strip_metadata(src, "image/webp")
        kinds = [t for t, _ in _riff_chunks(out)]
        self.assertIn(b"ANIM", kinds)
        self.assertIn(b"ANMF", kinds)
        self.assertNotIn(b"EXIF", kinds)
        im_in, im_out = Image.open(io.BytesIO(src)), Image.open(io.BytesIO(out))
        self.assertEqual(im_out.n_frames, 2)
        for i in range(2):
            im_in.seek(i)
            im_out.seek(i)
            self.assertEqual(list(im_in.convert("RGBA").getdata()),
                             list(im_out.convert("RGBA").getdata()))


class RotationTests(unittest.TestCase):
    """The strip keeps how a phone photo must be turned, and nothing else of what the camera wrote."""

    def _photo(self, fmt: str, turn: int | None, **save) -> bytes:
        exif = Image.Exif()
        if turn is not None:
            exif[0x0112] = turn
        exif[0x010F] = "Camera Maker"
        exif[0x0132] = "2026:01:02 03:04:05"
        exif.get_ifd(0x8825)[1] = "N"   # where it was taken
        buf = io.BytesIO()
        _image((48, 32)).save(buf, fmt, exif=exif, **save)
        return buf.getvalue()

    def test_only_the_rotation_is_kept(self):
        for fmt, save in (("JPEG", {}), ("PNG", {}), ("WEBP", {"lossless": True}), ("WEBP", {"quality": 80})):
            for turn in range(2, 9):
                with self.subTest(fmt=fmt, turn=turn, **save):
                    src = self._photo(fmt, turn, **save)
                    out = mm.strip_metadata(src, "." + fmt.lower())
                    exif = Image.open(io.BytesIO(out)).getexif()
                    self.assertEqual((dict(exif), dict(exif.get_ifd(0x8825))), ({0x0112: turn}, {}))
                    self.assertNotIn(b"Camera Maker", out)
                    self.assertNotIn(b"2026:01:02", out)
                    self.assertEqual(ImageOps.exif_transpose(Image.open(io.BytesIO(out))).convert("RGB").tobytes(),
                                     ImageOps.exif_transpose(Image.open(io.BytesIO(src))).convert("RGB").tobytes())
                    self.assertEqual(mm.strip_metadata(out, "." + fmt.lower()), out)
                    self.assertEqual(mm.seen_size(out), (32, 48) if turn >= 5 else (48, 32))

    def test_a_picture_that_needs_no_turn_keeps_no_exif(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            for turn in (None, 1, 9):
                with self.subTest(fmt=fmt, turn=turn):
                    out = mm.strip_metadata(self._photo(fmt, turn), "." + fmt.lower())
                    self.assertEqual(len(Image.open(io.BytesIO(out)).getexif()), 0)

    def test_an_unreadable_exif_block_is_dropped(self):
        src = self._photo("JPEG", 6)
        start = src.index(b"Exif\x00\x00") + 6
        broken = src[:start] + b"XX\x00\x00" + src[start + 4:]
        self.assertNotIn(0xE1, [m for m, _ in _jpeg_segments(mm.strip_metadata(broken, ".jpg"))[0]])

    def test_new_entries_do_not_lose_the_rotation(self):
        for fmt in ("JPEG", "WEBP"):
            with self.subTest(fmt=fmt):
                suffix = "." + fmt.lower()
                out = mm.embed_image_metadata(mm.strip_metadata(self._photo(fmt, 6), suffix), suffix, {"prompt": "P"})
                self.assertEqual(dict(Image.open(io.BytesIO(out)).getexif()), {0x0112: 6, 0x0110: "prompt:P"})


class ExifTests(unittest.TestCase):
    def test_exif_layout(self):
        exif = Image.Exif()
        exif.load(mm.exif_bytes({"workflow": "W", "prompt": "P", "a": "1", "b": "2"}))
        self.assertEqual(exif[0x010F], "workflow:W")
        self.assertEqual(exif[0x0110], "prompt:P")
        self.assertEqual(exif[0x010E], "a:1\nb:2")

    def test_roundtrip_jpeg_webp(self):
        entries = {"workflow": BIG, "prompt": "{\"a\": 1}", "vivid": "v"}
        blob = mm.exif_bytes(entries)
        for fmt in ("JPEG", "WEBP"):
            buf = io.BytesIO()
            _image().save(buf, fmt, exif=blob)
            got = Image.open(io.BytesIO(buf.getvalue())).getexif()
            self.assertEqual(got[0x010F], "workflow:" + BIG, fmt)
            self.assertEqual(got[0x0110], 'prompt:{"a": 1}', fmt)
            self.assertEqual(got[0x010E], "vivid:v", fmt)


# ------------------------------------------------------------------ ffmpeg

def _ff(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args],
                          capture_output=True)


def _has_encoder(name: str) -> bool:
    if not HAVE_FFMPEG:
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return any(line.split()[1:2] == [name] for line in out.splitlines() if line.startswith(" "))


TAGS = ["-metadata", 'prompt={"1": {}}', "-metadata", 'workflow={"nodes": []}']


def test_missing_ffmpeg_fails_closed_even_when_no_codec_is_installed():
    from unittest.mock import patch

    with patch.object(mm.shutil, "which", return_value=None), patch.object(
        mm, "_media_buffers",
        side_effect=AssertionError("must reject before allocating media buffers"),
    ):
        try:
            mm.strip_metadata(b"\x00\x00\x00\x18ftypisom", ".mp4")
        except mm.MediaMetadataError as exc:
            assert str(exc) == "ffmpeg not found"
        else:
            raise AssertionError("missing ffmpeg must never return unstripped bytes")


class MetadataArgumentTests(unittest.TestCase):
    def test_argument_path_bytes_and_order_unchanged(self):
        from unittest.mock import patch

        tags = {"prompt": "first\rsecond", "workflow": "café=;#\\\nlast"}
        with patch.object(mm, "_ffmpeg_rewrite", return_value=b"out") as rewrite, \
                patch.object(mm, "_format_tags") as read:
            self.assertEqual(mm.embed_media_tags(b"src", ".mp4", tags), b"out")
        rewrite.assert_called_once_with(
            b"src", ".mp4", None,
            ["-metadata", "prompt=first\rsecond", "-metadata",
             "workflow=café=;#\\\nlast", "-movflags", "+use_metadata_tags"],
        )
        read.assert_not_called()

    def test_total_argument_budget_counts_utf8_flags_and_terminators(self):
        from unittest.mock import patch

        tags = {"a": "é" * 5, "b": "é" * 5}
        # Each UTF-8 key=value is 12 bytes, plus 9 flag bytes and two NULs.
        for limit, file_path in ((45, True), (46, False)):
            with self.subTest(limit=limit), \
                    patch.object(mm, "_TOTAL_ARG_LIMIT", limit, create=True), \
                    patch.object(mm, "_format_tags", return_value={}) as read, \
                    patch.object(mm, "_ffmpeg_rewrite", return_value=b"out") as rewrite:
                self.assertEqual(mm.embed_media_tags(b"src", ".mp4", tags), b"out")
                self.assertEqual("metadata_file" in rewrite.call_args.kwargs, file_path)
                self.assertEqual(read.call_count, int(file_path))

    def test_long_control_keys_and_values_fail_closed_including_wav(self):
        from unittest.mock import patch

        for suffix in (".mp4", ".wav"):
            for control, cause in (("\r", "carriage return"), ("\x00", "NUL")):
                for in_key in (False, True):
                    tags = {
                        "tag" + (control + "tail" if in_key else ""):
                        "x" * mm._ARG_LIMIT + ("" if in_key else control + "tail")
                    }
                    with self.subTest(suffix=suffix, cause=cause, in_key=in_key), \
                            patch.object(mm, "_format_tags", return_value={}), \
                            patch.object(mm, "_ffmpeg_rewrite") as rewrite:
                        with self.assertRaisesRegex(mm.MediaMetadataError, cause):
                            mm.embed_media_tags(b"src", suffix, tags)
                        rewrite.assert_not_called()

    def test_file_path_rejects_unrepresentable_existing_tags(self):
        from unittest.mock import patch

        for control, cause in (("\r", "carriage return"), ("\x00", "NUL")):
            with self.subTest(cause=cause), \
                    patch.object(mm, "_format_tags", return_value={"kept": "a" + control + "b"}), \
                    patch.object(mm, "_ffmpeg_rewrite") as rewrite:
                with self.assertRaisesRegex(mm.MediaMetadataError, cause):
                    mm.embed_media_tags(b"src", ".mp4", {"long": "x" * mm._ARG_LIMIT})
                rewrite.assert_not_called()

    def test_short_nul_is_a_metadata_error_not_a_subprocess_value_error(self):
        from unittest.mock import patch

        for suffix in (".mp4", ".wav"):
            with self.subTest(suffix=suffix), patch.object(mm, "_ffmpeg_rewrite") as rewrite:
                with self.assertRaisesRegex(mm.MediaMetadataError, "NUL"):
                    mm.embed_media_tags(b"src", suffix, {"tag": "a\x00b"})
                rewrite.assert_not_called()

@unittest.skipUnless(HAVE_FFMPEG, SKIP_FF)
class FfmpegTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(dir=Path.home() / ".tmp" if (Path.home() / ".tmp").is_dir() else None)
        cls.tmp = Path(cls._tmp.name)
        cls.work = cls.tmp / "work"
        cls.work.mkdir()   # each test checks it is left empty; a test may run first on its worker

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def make(self, name: str, inputs: list[str], codecs: list[str], tags=True) -> bytes:
        path = self.tmp / name
        movflags = ["-movflags", "+use_metadata_tags"] if path.suffix in (".mp4", ".mov", ".m4a") else []
        proc = _ff(*inputs, *codecs, *(TAGS if tags else []), *movflags, str(path))
        if proc.returncode != 0:
            self.skipTest(f"cannot build {name}: {proc.stderr.decode()[-200:]}")
        return path.read_bytes()

    VIDEO = ["-f", "lavfi", "-i", "testsrc=d=0.5:s=64x64:r=10"]
    AUDIO = ["-f", "lavfi", "-i", "sine=d=0.5:r=22050"]

    def md5(self, data: bytes, suffix: str, selector: str) -> str:
        p = self.tmp / ("h" + mm._suffix(suffix))
        p.write_bytes(data)
        out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(p), "-map", selector,
                              "-c", "copy", "-f", "md5", "-"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()

    def assert_stripped(self, src: bytes, suffix: str, selectors: list[str]):
        before = mm.read_media_tags(src, suffix, workdir=self.work)
        self.assertIn("prompt", before)
        self.assertIn("workflow", before)
        out = mm.strip_metadata(src, suffix, workdir=self.work)
        after = mm.read_media_tags(out, suffix, workdir=self.work)
        self.assertNotIn("prompt", after)
        self.assertNotIn("workflow", after)
        self.assertIn(after.get("encoder"), (None, "Lavf"))  # bitexact: no version
        for sel in selectors:
            if sel.endswith("v"):
                # Codec user-data units intentionally change; decoded pixels must not.
                def pixels(data):
                    path = self.tmp / ("pixels" + mm._suffix(suffix))
                    path.write_bytes(data)
                    return _ff("-i", str(path), "-map", sel, "-threads", "1",
                               "-f", "rawvideo", "-pix_fmt", "rgb24", "-").stdout
                self.assertEqual(pixels(out), pixels(src), sel)
            else:
                self.assertEqual(self.md5(out, suffix, sel), self.md5(src, suffix, sel), sel)
        self.assertEqual(list(self.work.iterdir()), [])  # temp files cleaned
        return out

    def test_mp4_av(self):
        src = self.make("a.mp4", self.VIDEO + self.AUDIO,
                        ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"])
        self.assert_stripped(src, ".mp4", ["0:v", "0:a"])
        self.assert_stripped(src, "video/mp4", ["0:v"])

    def test_mov(self):
        src = self.make("a.mov", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"])
        self.assert_stripped(src, ".mov", ["0:v"])

    def test_webm(self):
        if not _has_encoder("libvpx-vp9"):
            self.skipTest("libvpx-vp9 not available")
        src = self.make("a.webm", self.VIDEO, ["-c:v", "libvpx-vp9", "-b:v", "200k"])
        self.assert_stripped(src, ".webm", ["0:v"])

    def test_mkv(self):
        src = self.make("a.mkv", self.VIDEO + self.AUDIO,
                        ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "flac", "-shortest"])
        self.assert_stripped(src, ".mkv", ["0:v", "0:a"])

    def test_flac_and_stream_tags(self):
        src = self.make("a.flac", self.AUDIO, ["-c:a", "flac"])
        self.assert_stripped(src, ".flac", ["0:a"])

    def test_wav(self):
        src = self.make("a.wav", self.AUDIO, ["-c:a", "pcm_s16le"])
        out = mm.strip_metadata(src, ".wav", workdir=self.work)
        tags = mm.read_media_tags(out, ".wav", workdir=self.work)
        self.assertEqual(tags, {})
        self.assertEqual(self.md5(out, ".wav", "0:a"), self.md5(src, ".wav", "0:a"))
        # wav carries INFO tags (comment) in source
        src2 = self.make("b.wav", self.AUDIO, ["-c:a", "pcm_s16le", "-metadata", "comment=hello"], tags=False)
        self.assertEqual(mm.read_media_tags(src2, ".wav", workdir=self.work).get("comment"), "hello")
        self.assertNotIn("comment", mm.read_media_tags(
            mm.strip_metadata(src2, ".wav", workdir=self.work), ".wav", workdir=self.work))

    def test_mp3(self):
        if not _has_encoder("libmp3lame"):
            self.skipTest("libmp3lame not available")
        src = self.make("a.mp3", self.AUDIO, ["-c:a", "libmp3lame"])
        self.assert_stripped(src, ".mp3", ["0:a"])

    def test_ogg(self):
        if not _has_encoder("libvorbis"):
            self.skipTest("libvorbis not available")
        src = self.make("a.ogg", self.AUDIO, ["-c:a", "libvorbis"])
        self.assert_stripped(src, ".ogg", ["0:a"])

    def test_m4a(self):
        src = self.make("a.m4a", self.AUDIO, ["-c:a", "aac"])
        self.assert_stripped(src, ".m4a", ["0:a"])

    def test_failure_raises(self):
        with self.assertRaises(mm.MediaMetadataError):
            mm.strip_metadata(b"not a media file", ".mp4", workdir=self.work)
        self.assertEqual(list(self.work.iterdir()), [])

    def test_missing_ffmpeg_raises(self):
        real = mm.shutil.which
        mm.shutil.which = lambda name: None
        try:
            with self.assertRaises(mm.MediaMetadataError):
                mm.strip_metadata(b"x", ".mp4", workdir=self.work)
        finally:
            mm.shutil.which = real

    def test_pcm_unchanged(self):
        self.assertEqual(mm.strip_metadata(b"\x00\x01", ".pcm"), b"\x00\x01")

    def test_embed_roundtrip(self):
        cases = [
            (".mp4", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"], "0:v", True),
            (".mov", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"], "0:v", True),
            (".mkv", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"], "0:v", True),
            (".flac", self.AUDIO, ["-c:a", "flac"], "0:a", True),
            (".m4a", self.AUDIO, ["-c:a", "aac"], "0:a", True),
        ]
        if _has_encoder("libvpx-vp9"):
            cases.append((".webm", self.VIDEO, ["-c:v", "libvpx-vp9", "-b:v", "200k"], "0:v", True))
        if _has_encoder("libmp3lame"):
            cases.append((".mp3", self.AUDIO, ["-c:a", "libmp3lame"], "0:a", True))
        for suffix, inp, codec, sel, custom in cases:
            with self.subTest(suffix=suffix):
                src = self.make("e" + suffix, inp, codec)
                out = mm.embed_media_tags(src, suffix, {"azizam_provenance": BIG}, workdir=self.work)
                tags = mm.read_media_tags(out, suffix, workdir=self.work)
                self.assertEqual(tags.get("azizam_provenance"), BIG)
                self.assertEqual(tags.get("prompt"), '{"1": {}}')  # preserved
                self.assertEqual(tags.get("workflow"), '{"nodes": []}')
                self.assertEqual(self.md5(out, suffix, sel), self.md5(src, suffix, sel))

    def test_embed_value_larger_than_one_command_line_argument(self):
        # A 60 s chained clip carries a ComfyUI workflow tag above 128 KiB, the
        # kernel's limit for one argument. The restore of that tag must not fail.
        huge = json.dumps({"nodes": ["n" * 100] * 1500})  # about 150 KB
        self.assertGreater(len(huge), 131072)
        src = self.make("big.mp4", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"])
        out = mm.embed_media_tags(src, ".mp4", {"workflow": huge, "azizam_provenance": BIG}, workdir=self.work)
        tags = mm.read_media_tags(out, ".mp4", workdir=self.work)
        self.assertEqual(tags.get("workflow"), huge)
        self.assertEqual(tags.get("azizam_provenance"), BIG)
        self.assertEqual(tags.get("prompt"), '{"1": {}}')  # kept
        self.assertEqual(self.md5(out, ".mp4", "0:v"), self.md5(src, ".mp4", "0:v"))

    def test_embed_many_tags_exceeding_total_command_line_limit(self):
        values = {f"tag{i}": f"{i:02d}" + "x" * 89_998 for i in range(25)}
        self.assertTrue(all(len(f"{k}={v}".encode("utf-8")) <= mm._ARG_LIMIT
                            for k, v in values.items()))
        self.assertGreater(sum(len(f"{k}={v}") for k, v in values.items()), 2 * 1024 * 1024)
        src = self.make("many.mp4", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"])
        out = mm.embed_media_tags(src, ".mp4", values, workdir=self.work)
        got = mm.read_media_tags(out, ".mp4", workdir=self.work)
        for key, value in values.items():
            self.assertEqual(got.get(key), value, key)
        self.assertEqual(got.get("prompt"), '{"1": {}}')
        self.assertEqual(got.get("workflow"), '{"nodes": []}')
        self.assertEqual(self.md5(out, ".mp4", "0:v"), self.md5(src, ".mp4", "0:v"))

    def test_embed_long_carriage_return_round_trip_or_explicit_error(self):
        self._assert_long_control_safe("\r", "carriage return")

    def test_embed_long_nul_round_trip_or_explicit_error(self):
        self._assert_long_control_safe("\x00", "NUL")

    def _assert_long_control_safe(self, control, cause):
        value = "before" + control + "after" + "x" * mm._ARG_LIMIT
        for suffix, inputs, codecs in (
            (".mp4", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"]),
            (".wav", self.AUDIO, ["-c:a", "pcm_s16le"]),
        ):
            with self.subTest(suffix=suffix):
                src = self.make("control" + suffix, inputs, codecs, tags=False)
                try:
                    out = mm.embed_media_tags(src, suffix, {"tag": value}, workdir=self.work)
                except mm.MediaMetadataError as exc:
                    self.assertIn(cause, str(exc))
                else:
                    got = mm.read_media_tags(out, suffix, workdir=self.work)
                    key = "comment" if suffix == ".wav" else "tag"
                    expected = "tag=" + value if suffix == ".wav" else value
                    self.assertEqual(got.get(key), expected)

    def test_embed_short_carriage_return_round_trip_including_wav(self):
        value = "first\rsecond"
        for suffix, inputs, codecs in (
            (".mp4", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"]),
            (".wav", self.AUDIO, ["-c:a", "pcm_s16le"]),
        ):
            with self.subTest(suffix=suffix):
                src = self.make("short-cr" + suffix, inputs, codecs, tags=False)
                out = mm.embed_media_tags(src, suffix, {"tag": value}, workdir=self.work)
                got = mm.read_media_tags(out, suffix, workdir=self.work)
                key = "comment" if suffix == ".wav" else "tag"
                self.assertEqual(got.get(key), "tag=" + value if suffix == ".wav" else value)

    def test_embed_file_path_escapes_all_metadata_syntax(self):
        value = 'equals=;semicolon;#hash\\backslash\nnewline\n' * 4000
        self.assertGreater(len(value.encode("utf-8")), mm._ARG_LIMIT)
        src = self.make("long-syntax.mp4", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"])
        out = mm.embed_media_tags(src, ".mp4", {"tag": value}, workdir=self.work)
        got = mm.read_media_tags(out, ".mp4", workdir=self.work)
        self.assertEqual(got.get("tag"), value)
        self.assertEqual(got.get("workflow"), '{"nodes": []}')

    def test_embed_values_with_metadata_file_syntax_round_trip(self):
        tricky = 'a=b;c#d\\e\nline two {"q": "=;#"}'
        src = self.make("tricky.mp4", self.VIDEO, ["-c:v", "libx264", "-pix_fmt", "yuv420p"])
        out = mm.embed_media_tags(src, ".mp4", {"azizam_provenance": tricky}, workdir=self.work)
        tags = mm.read_media_tags(out, ".mp4", workdir=self.work)
        self.assertEqual(tags.get("azizam_provenance"), tricky)
        self.assertEqual(tags.get("workflow"), '{"nodes": []}')

    def test_embed_wav_falls_back_to_comment(self):
        src = self.make("e.wav", self.AUDIO, ["-c:a", "pcm_s16le"], tags=False)
        out = mm.embed_media_tags(src, ".wav", {"azizam_provenance": BIG}, workdir=self.work)
        tags = mm.read_media_tags(out, ".wav", workdir=self.work)
        self.assertNotIn("azizam_provenance", tags)  # custom keys do not survive in WAV
        self.assertEqual(tags.get("comment"), "azizam_provenance=" + BIG)
        self.assertEqual(self.md5(out, ".wav", "0:a"), self.md5(src, ".wav", "0:a"))

    def test_embed_image_delegation(self):
        png = _png_with_text()
        out = mm.embed_media_tags(png, "image/png", {"a": "b"})
        self.assertEqual(mm.png_text_chunks(out)["a"], "b")
        buf = io.BytesIO()
        _image().save(buf, "JPEG")
        self.assertEqual(mm.embed_media_tags(buf.getvalue(), ".jpg", {"a": "b"}), buf.getvalue())


def test_missing_ffmpeg_fails_closed_even_when_no_codec_is_installed():
    from unittest.mock import patch

    with (
        patch.object(mm.shutil, "which", return_value=None),
        patch.object(
            mm, "_media_buffers",
            side_effect=AssertionError("must reject before allocating media buffers"),
        ),
    ):
        try:
            mm.strip_metadata(b"\x00\x00\x00\x18ftypisom", ".mp4")
        except mm.MediaMetadataError as exc:
            assert str(exc) == "ffmpeg not found"
        else:
            raise AssertionError("missing ffmpeg must never return unstripped bytes")


if __name__ == "__main__":
    unittest.main()


class AnonymousBufferTests(unittest.TestCase):
    """Media bytes stay in anonymous RAM files even on Python builds without os.memfd_create."""

    def _assert_anonymous(self):
        import os
        from gateway.media_metadata import _media_buffers
        with _media_buffers(b"prompt-bearing bytes") as (src, dst):
            for handle in (src, dst):
                target = os.readlink(f"/proc/self/fd/{handle.fileno()}")
                self.assertTrue(target.startswith("/memfd:"), target)
            self.assertEqual(src.read(), b"prompt-bearing bytes")

    def test_buffers_are_memfd_backed(self):
        self._assert_anonymous()

    def test_buffers_fall_back_to_libc_when_python_omits_memfd_create(self):
        from unittest import mock
        import os
        # patch.dict restores the module namespace whether or not this Python has the function.
        with mock.patch.dict(os.__dict__):
            os.__dict__.pop("memfd_create", None)
            self.assertFalse(hasattr(os, "memfd_create"))
            self._assert_anonymous()

# Fail-closed regressions: all fixtures are synthetic.


@pytest.mark.parametrize("declared", [".png", ".jpg", ".webp", ".gif", ".bin"])
@pytest.mark.parametrize("actual", ["PNG", "JPEG", "WEBP"])
def test_real_bytes_choose_image_handler(tmp_path, declared, actual):
    path = tmp_path / "synthetic"
    _image().save(path, actual, exif=mm.exif_bytes({"prompt": "PRIVATE_MARKER"}))
    source = path.read_bytes()
    if actual == "PNG":
        source = mm.embed_png_text(source, {"prompt": "PRIVATE_MARKER"})
    clean = mm.strip_metadata(source, declared)
    assert b"PRIVATE_MARKER" not in clean
    assert _px(clean) == _px(source)


@pytest.mark.parametrize("declared", [".png", ".jpg", ".webp", ".gif", ".glb", ".mp4", ".mp3", "image/png", "video/mp4"])
def test_declared_media_with_unknown_bytes_is_refused(declared):
    with pytest.raises(mm.MediaMetadataError):
        mm.strip_metadata(b"unknown private bytes", declared)


@pytest.mark.parametrize("declared", [".bin", ".zzunknown", "", "application/octet-stream", "application/json", "text/csv"])
def test_a_file_that_is_not_media_passes_unchanged(declared):
    # A File (an upload or an engine result that is not media) keeps its bytes:
    # the gateway knows no metadata channel in them, and says so where it is shown.
    molecule = b'{"smiles": "CCO", "odour": ["alcohol"]}'
    assert mm.strip_metadata(molecule, declared) == molecule
    assert mm.metadata_handling(molecule, declared) == mm.METADATA_UNCHANGED


def _avif_bytes(brand: bytes = b"avif") -> bytes:
    if not features.check("avif"):
        pytest.skip("Pillow has no AVIF encoder")
    out = io.BytesIO()
    _image().save(out, "AVIF", exif=mm.exif_bytes({"prompt": "PRIVATE_MARKER"}))
    data = out.getvalue()
    assert data[4:12] == b"ftypavif"
    # HEIC is the same item-based HEIF container with the brand an iPhone writes;
    # only the brands decide what the bytes are.
    return data if brand == b"avif" else data[:8] + brand + data[12:].replace(b"avif", b"heic")


def _tiff_bytes() -> bytes:
    out = io.BytesIO()
    _image().save(out, "TIFF", exif=mm.exif_bytes({"prompt": "PRIVATE_MARKER"}))
    return out.getvalue()


def _pdf_bytes() -> bytes:
    out = io.BytesIO()
    _image().save(out, "PDF", author="PRIVATE_MARKER")
    return out.getvalue()


@pytest.mark.parametrize("make", [_tiff_bytes, _pdf_bytes, _avif_bytes, lambda: _avif_bytes(b"heic")],
                         ids=["tiff", "pdf", "avif", "heic"])
@pytest.mark.parametrize("declared", [".bin", ".zzunknown", "application/octet-stream", ".png"])
def test_metadata_bearing_formats_with_no_handler_never_pass_as_files(make, declared):
    # An iPhone photo (HEIC) carries GPS; a TIFF or PDF carries author and EXIF.
    # Uploaded under a non-media name they are refused, never kept as a File.
    source = make()
    assert b"PRIVATE_MARKER" in source or "PRIVATE_MARKER".encode("utf-16-be") in source
    with pytest.raises(mm.MediaMetadataError):
        mm.strip_metadata(source, declared)
    assert mm.metadata_handling(source[:4096], declared) == mm.METADATA_REFUSED


def test_media_that_is_stripped_says_removed(tmp_path):
    path = tmp_path / "synthetic.png"
    _image().save(path, "PNG")
    assert mm.metadata_handling(path.read_bytes(), ".bin") == mm.METADATA_REMOVED


def test_jpeg_app_allowlist(tmp_path):
    path = tmp_path / "synthetic.jpg"
    _image().save(path, "JPEG")
    original = path.read_bytes()
    def segment(marker, value):
        return bytes([255, marker]) + struct.pack(">H", len(value) + 2) + value
    discarded = b"".join(segment(0xe0 + i, b"PRIVATE_MARKER") for i in range(16))
    kept = segment(0xe2, b"ICC_PROFILE\x00\x01\x01profile") + segment(0xee, b"Adobe\x00\x64\x00\x00\x00\x00\x00")
    clean = mm.strip_metadata(original[:2] + discarded + kept + original[2:], ".jpg")
    assert b"PRIVATE_MARKER" not in clean
    assert kept in clean
    assert _px(clean) == _px(original)


def test_jpeg_kept_segments_carry_only_their_fixed_fields(tmp_path):
    path = tmp_path / "synthetic.jpg"
    _image().save(path, "JPEG")
    original = path.read_bytes()
    assert original[2:4] == b"\xff\xe0"
    app0_end = 4 + struct.unpack(">H", original[4:6])[0]
    def segment(marker, value):
        return bytes([255, marker]) + struct.pack(">H", len(value) + 2) + value
    # A JFIF thumbnail and a JFXX extension are images of their own: neither leaves.
    thumbnail = b"PRIVATE_MARKER\x00"  # 5 x 1 RGB pixels
    jfif = original[6:app0_end][:12] + bytes([5, 1]) + thumbnail
    source = original[:2] + segment(0xe0, jfif) + segment(0xe0, b"JFXX\x00\x10PRIVATE_MARKER") + original[app0_end:]
    clean = mm.strip_metadata(source, ".jpg")
    assert b"PRIVATE_MARKER" not in clean
    assert clean == mm.strip_metadata(original, ".jpg")
    assert _px(clean) == _px(original)
    # The Adobe segment has a fixed length; dropping it would recolour CMYK, so a longer one is refused.
    adobe = segment(0xee, b"Adobe\x00\x64\x00\x00\x00\x00\x00PRIVATE_MARKER")
    with pytest.raises(mm.MediaMetadataError):
        mm.strip_metadata(original[:2] + adobe + original[2:], ".jpg")


def test_gif_plain_text_leaves_with_its_graphic_control(tmp_path):
    path = tmp_path / "synthetic.gif"
    frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
    frames[0].save(path, "GIF", save_all=True, append_images=frames[1:], loop=2)
    original = path.read_bytes()
    first = original.index(b"\x21\xf9")
    control = b"\x21\xf9\x04\x00\xf4\x01\x00\x00"
    text = b"\x21\x01\x0c" + bytes(12) + b"\x0ePRIVATE_MARKER\x00"
    source = original[:first] + control + text + original[first:]
    clean = mm.strip_metadata(source, ".gif")
    # The control block governs the plain text it precedes, not the next frame.
    assert clean == mm.strip_metadata(original, ".gif")


def test_gif_extensions_and_frames(tmp_path):
    path = tmp_path / "synthetic.gif"
    frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
    frames[0].save(path, "GIF", save_all=True, append_images=frames[1:], loop=2, comment=b"PRIVATE_MARKER")
    original = path.read_bytes()
    source = original[:-1] + b"\x21\xff\x0bXMP DataXMP\x0ePRIVATE_MARKER\x00" + b"\x3b"
    clean = mm.strip_metadata(source, ".gif")
    assert b"PRIVATE_MARKER" not in clean
    assert b"NETSCAPE2.0" in clean
    def pixels(data):
        from PIL import ImageSequence
        return [frame.convert("RGBA").tobytes() for frame in ImageSequence.Iterator(Image.open(io.BytesIO(data)))]
    assert pixels(clean) == pixels(original)


def test_glb_json_and_bin_preserved(tmp_path):
    value = {"asset": {"version": "2.0", "generator": "PRIVATE_MARKER", "copyright": "PRIVATE_MARKER"},
             "extras": {"secret": 1}, "nodes": [{"extras": {"private": 1}, "name": "mesh"}],
             "buffers": [{"byteLength": 4}]}
    raw = json.dumps(value).encode()
    raw += b" " * (-len(raw) % 4)
    binary = b"\x00\x01\x02\x03"
    body = struct.pack("<I4s", len(raw), b"JSON") + raw + struct.pack("<I4s", 4, b"BIN\x00") + binary
    source = b"glTF" + struct.pack("<II", 2, len(body) + 12) + body
    path = tmp_path / "mesh.glb"
    path.write_bytes(media_delivery.deliver_bytes(source, ".glb", "none"))
    clean = path.read_bytes()
    assert struct.unpack_from("<I", clean, 8)[0] == len(clean)
    size = struct.unpack_from("<I", clean, 12)[0]
    decoded = json.loads(clean[20:20 + size])
    assert decoded == {"asset": {"version": "2.0"}, "nodes": [{"name": "mesh"}], "buffers": [{"byteLength": 4}]}
    assert clean[20 + size:] == struct.pack("<I4s", 4, b"BIN\x00") + binary


@pytest.mark.parametrize("mode", [None, "", "ful", "provenance"])
def test_invalid_delivery_mode(mode):
    with pytest.raises(ValueError, match="invalid media metadata mode"):
        media_delivery.deliver_bytes(b"private", ".png", mode)


@pytest.mark.parametrize("codec", ["libx264", "libx265", "mpeg4"])
@pytest.mark.skipif(not HAVE_FFMPEG, reason=SKIP_FF)
def test_codec_userdata_removed_or_codec_refused(tmp_path, codec):
    path = tmp_path / "tagged.mp4"
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True).stdout
    if codec.encode() not in encoders:
        pytest.skip(f"{codec} encoder unavailable")
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=size=16x16:rate=1",
               "-f", "lavfi", "-i", "sine=duration=0.1", "-c:a", "aac",
               "-frames:v", "1", "-threads", "1", "-c:v", codec]
    if codec == "libx264":
        command += ["-bsf:v", "h264_metadata=sei_user_data=00112233-4455-6677-8899-aabbccddeeff+SYNTHETIC_CAMERA_LOCATION"]
    if codec == "libx265":
        command += ["-x265-params", "pools=none:frame-threads=1"]
    subprocess.run(command + [str(path)], check=True, capture_output=True)
    source = path.read_bytes()
    if codec == "mpeg4":
        with pytest.raises(mm.MediaMetadataError, match="codec"):
            mm.strip_metadata(source, ".mp4")
        return
    marker = b"SYNTHETIC_CAMERA_LOCATION" if codec == "libx264" else b"x265 (build"
    assert marker in source
    clean = mm.strip_metadata(source, ".mp4")
    assert marker not in clean
    assert mm._probe_streams(clean) == mm._probe_streams(source)
    stripped = tmp_path / "stripped.mp4"
    stripped.write_bytes(clean)
    def pixels(filename):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(filename), "-frames:v", "1",
                               "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout
    assert pixels(path) == pixels(stripped)


@pytest.mark.parametrize("suffix", [".mp4", ".mov", ".m4a"])
@pytest.mark.skipif(not HAVE_FFMPEG, reason=SKIP_FF)
def test_a_clean_file_with_sound_is_not_changed_again(suffix):
    """The sound's header names a nominal bitrate far above the real one, which a copy does not repeat: silence at 320k."""
    picture = [] if suffix == ".m4a" else ["-f", "lavfi", "-i", "color=size=16x16:rate=5:duration=0.5", "-c:v", "libx264", "-threads", "1"]
    source = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "anullsrc=d=0.5", *picture, "-shortest", "-c:a", "aac", "-b:a", "320k",
         "-metadata", "comment=SYNTHETIC", "-movflags", "frag_keyframe+empty_moov+use_metadata_tags",
         "-f", "mov" if suffix == ".mov" else "mp4", "pipe:1"], check=True, capture_output=True).stdout
    clean = mm.strip_metadata(source, suffix)
    assert b"SYNTHETIC" in source and b"SYNTHETIC" not in clean
    assert mm.strip_metadata(clean, suffix) == clean and mm.media_shape(clean) == mm.media_shape(source)


@pytest.mark.parametrize("source,declared", [
    (b"RIFF\x04\x00\x00\x00WAVE", ".mp4"),
    (b"\x00\x00\x00\x18ftypisom", ".wav"),
    (b"\x1a\x45\xdf\xa3", ".mp4"),
    (b"OggS", ".flac"),
    (b"fLaC", ".mp3"),
    (b"\xff\xf1\x50\x80", ".mp3"),
    (b"ID3\x04\x00\x00\x00\x00\x00\x00", ".aac"),
    (b"RIFF\x04\x00\x00\x00AVI ", ".webm"),
])
def test_container_family_mismatch_refused(source, declared):
    with pytest.raises(mm.MediaMetadataError, match="container"):
        mm.strip_metadata(source, declared)


def test_missing_ffprobe_refused(monkeypatch):
    original = mm.shutil.which
    monkeypatch.setattr(mm.shutil, "which", lambda name: None if name == "ffprobe" else original(name))
    with pytest.raises(mm.MediaMetadataError, match="ffprobe"):
        mm.strip_metadata(b"\x00\x00\x00\x18ftypisom", ".mp4")


@pytest.mark.parametrize("source,suffix", [
    (b"GIF89a", ".gif"),
    (b"GIF89a" + b"\x00" * 7, ".gif"),
    (b"GIF89a" + b"\x00" * 7 + b"\x21\xfe\x05abc", ".gif"),
    (b"glTF", ".glb"),
    (b"glTF" + struct.pack("<II", 2, 12), ".glb"),
    (b"glTF" + struct.pack("<II", 2, 24) + b"\x00" * 4, ".glb"),
])
def test_malformed_new_containers_refused(source, suffix):
    with pytest.raises(mm.MediaMetadataError):
        mm.strip_metadata(source, suffix)


def test_pcm_row_cannot_hide_known_metadata():
    source = _png_with_text()
    clean = mm.strip_metadata(source, "audio/pcm")
    assert mm.png_text_chunks(clean) == {}
    assert _px(clean) == _px(source)
    assert mm.strip_metadata(b"\x00\x01\x02\x03", "audio/pcm") == b"\x00\x01\x02\x03"




def test_owner_mesh_glb_job_download_still_loads(mesh_rig, monkeypatch):
    from tests import test_adapter_differential_s7_mesh_rows as journey
    from tests.support import mesh_harness
    source_json = {"asset": {"version": "2.0", "generator": "PRIVATE_MARKER", "copyright": "PRIVATE_MARKER"},
                   "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0, "extras": {"secret": 1}}],
                   "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                   "buffers": [{"byteLength": 36}], "bufferViews": [{"buffer": 0, "byteLength": 36}],
                   "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3",
                                  "min": [0, 0, 0], "max": [1, 1, 0]}]}
    raw = json.dumps(source_json).encode()
    raw += b" " * (-len(raw) % 4)
    binary = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    body = struct.pack("<I4s", len(raw), b"JSON") + raw + struct.pack("<I4s", len(binary), b"BIN\x00") + binary
    source = b"glTF" + struct.pack("<II", 2, len(body) + 12) + body
    monkeypatch.setattr(mesh_harness, "GLB", source)
    monkeypatch.setattr(journey, "PNG", _png_with_text())

    async def go(client):
        created = await client.post(journey.SYNC, headers=journey.ASYNC, data={"model": "mesh.generate.owner-demo"},
                                    files=journey.form()["files"])
        assert created.status_code == 202, created.text
        finished = await journey.settle(client, journey.job_id_of(created))
        assert finished["status"] == "succeeded", finished
        content = await client.get(created.json()["content_url"])
        assert content.status_code == 200, content.text
        clean = content.content
        assert b"PRIVATE_MARKER" not in clean and b'"extras"' not in clean
        size = struct.unpack_from("<I", clean, 12)[0]
        value = json.loads(clean[20:20 + size])
        assert value["meshes"][0]["primitives"][0]["attributes"]["POSITION"] == 0
        assert value["accessors"][0]["count"] == 3
        assert clean[28 + size:] == binary
        return {"status": content.status_code}
    assert journey.run(mesh_rig, go)["status"] == 200


@pytest.mark.skipif(not HAVE_FFMPEG, reason=SKIP_FF)
def test_av1_metadata_obu_removed_with_pixels_intact(tmp_path):
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True).stdout
    if b"libaom-av1" not in encoders:
        pytest.skip("libaom-av1 encoder unavailable")
    ivf = tmp_path / "synthetic.ivf"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=size=16x16:rate=1",
                    "-frames:v", "1", "-c:v", "libaom-av1", "-cpu-used", "8", "-threads", "1", str(ivf)],
                   check=True, capture_output=True)
    original = ivf.read_bytes()
    frame_size = struct.unpack_from("<I", original, 32)[0]
    packet = original[44:44 + frame_size]
    # Insert a registered ITU-T T.35 metadata OBU immediately after the sequence header.
    pos = 0
    while pos < len(packet):
        header = packet[pos]
        end = pos + 1 + bool(header & 4)
        size, shift = 0, 0
        while True:
            byte = packet[end]
            end += 1
            size |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                break
        end += size
        if (header >> 3) & 15 == 1:
            break
        pos = end
    else:
        pytest.fail("synthetic AV1 frame lacks a sequence header")
    marker = b"SYNTHETIC_CAMERA_LOCATION"
    metadata = b"\x04\xb5\x00\x3c" + marker + b"\x80"
    obu = b"\x2a" + bytes([len(metadata)]) + metadata
    packet = packet[:end] + obu + packet[end:]
    ivf.write_bytes(original[:32] + struct.pack("<I", len(packet)) + original[36:44] + packet)
    path = tmp_path / "tagged.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(ivf), "-c", "copy", str(path)],
                   check=True, capture_output=True)
    source = path.read_bytes()
    assert marker in source
    clean = mm.strip_metadata(source, ".mp4")
    assert marker not in clean
    output = tmp_path / "clean.mp4"
    output.write_bytes(clean)
    def pixels(filename):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(filename), "-frames:v", "1",
                               "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                              check=True, capture_output=True).stdout
    assert pixels(output) == pixels(path)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_h264_strip_is_a_fixed_point():
    # A clean file stays byte-identical when stripped again: the startup migration
    # and every md=none download re-strip stored files, and a Library listing's size
    # must match the download. The bitrate hint box is recomputed after the SEI
    # units go, so it is left out rather than carried from the source.
    source = Path("scripts/ui/fixtures/household/garden-breeze.mp4").read_bytes()
    clean = mm.strip_metadata(source, ".mp4")
    assert mm.strip_metadata(clean, ".mp4") == clean
    assert b"btrt" not in clean


def _decision_samples():
    from tests.media_test_bytes import glb_bytes, png_bytes, wav_bytes
    return {"png": png_bytes(), "glb": glb_bytes(), "wav": wav_bytes(), "plain": b"hello",
            "bmff": b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp42" + b"\x00" * 64,
            "tiff": _tiff_bytes(), "pdf": _pdf_bytes()}


@pytest.mark.parametrize("declared", [".png", ".bin", ".zzunknown", ".wav", ".mp3", ".glb", ".pcm", "text/plain"])
def test_the_label_agrees_with_what_strip_does(declared):
    # The Library and the download header read metadata_handling; it must never disagree with strip_metadata.
    for name, sample in _decision_samples().items():
        label = mm.metadata_handling(sample[:4096], declared)
        if label == mm.METADATA_REFUSED:
            with pytest.raises(mm.MediaMetadataError):
                mm.strip_metadata(sample, declared)
        elif label == mm.METADATA_UNCHANGED:
            assert mm.strip_metadata(sample, declared) == sample, (name, declared)
        elif name != "bmff":  # The stub MP4 would reach ffmpeg; every other sample is a valid file.
            mm.strip_metadata(sample, declared)


@pytest.mark.parametrize("sample", [
    b"\n\r\n%PDF-1.7\n",  # a header after leading junk
    b"8BPS\x00\x01" + b"\x00" * 32,  # Photoshop
    b"\x00\x00\x00\x0cjP  \r\n\x87\n" + b"\x00" * 32,  # JPEG 2000
    b"\xff\x4f\xff\x51" + b"\x00" * 32,  # JPEG 2000 codestream
    b"IIRO\x08\x00\x00\x00" + b"\x00" * 32,  # Olympus raw
    b"\x00\x00\x00\x00ftypisom\x00\x00\x00\x00mp41heic" + b"\x00" * 16,  # ftyp running to the end
    b"\x00\x00\x00\x01ftyp" + (32).to_bytes(8, "big") + b"isom\x00\x00\x00\x00mif1" + b"\x00" * 16,  # 64-bit ftyp
    b"\x00\x00\x00\x14ftypavci\x00\x00\x00\x00avci",  # HEIF holding AVC
], ids=["pdf-junk", "psd", "jp2", "j2k", "orf", "ftyp-size0", "ftyp-size1", "avci"])
def test_more_metadata_bearing_headers_are_refused_as_files(sample):
    with pytest.raises(mm.MediaMetadataError):
        mm.strip_metadata(sample, ".bin")
    assert mm.metadata_handling(sample, ".bin") == mm.METADATA_REFUSED
