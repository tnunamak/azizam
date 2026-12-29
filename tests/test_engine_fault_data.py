"""Small invented fixtures only; no live service, model, decoding or audio generation."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from engines import audio_separate_server as audio
from engines import long_video_checks as checks
from engines import long_video_server as video


class TestEngineFaultData(unittest.TestCase):
    def test_duplicate_output_ids_are_not_overwritten(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            reply = folder / "response.json"
            reply.write_text(json.dumps({"named_audio_outputs": [
                {"id": "one", "audio": "AA=="}, {"id": "one", "audio": "AQ=="}]}))
            with self.assertRaises(audio.Refusal) as caught:
                audio.decode_outputs(reply, folder, 100)
            self.assertEqual(caught.exception.code, "duplicate_part")
            self.assertEqual(list(folder.glob("source-*")), [])

    def test_missing_converter_is_server_failure_not_bad_audio(self):
        config = SimpleNamespace(limits={"max_seconds": 5})
        with patch.object(audio, "ffmpeg", side_effect=FileNotFoundError("invented path")):
            with self.assertRaises(audio.Refusal) as caught:
                audio.to_wav(config, Path("invented"), Path("target"), 8000)
        self.assertEqual(caught.exception.status, 503)
        self.assertNotIn("invented path", caught.exception.message)

    def test_vision_words_reject_non_list_moves(self):
        recipe = {"words": {"scene": "A fixed view.", "moves": ["It rests."],
                            "model": "fixture", "ask": "{count} {wish}", "no_wish": "none"}}
        maker = SimpleNamespace(recipe=recipe, request={"prompt": "Calm."}, folder=Path("."))
        for scene, moves in [("A room.", "It breathes."), (42, ["It breathes."]),
                             ("A room.", [42]), ("A room.", ["", "It breathes."])]:
            maker.gateway = SimpleNamespace(words=lambda *args: json.dumps({"scene": scene, "moves": moves}))
            self.assertEqual(video.Maker._words(maker, 2), ("Calm. A fixed view.", ["It rests."]))
        maker.gateway = SimpleNamespace(words=lambda *args: '{"scene":"A  room.","moves":["It  breathes."]}')
        self.assertEqual(video.Maker._words(maker, 2), ("A room.", ["It breathes."]))

    def test_end_worst_place_includes_both_far_edges(self):
        for width, height in [(96, 52), (52, 96)]:
            picture = bytes(width * height * 3)
            last = bytes(60 if (y >= height - 4 if height == 52 else x >= width - 4) else 0
                         for y in range(height) for x in range(width) for _ in range(3))
            clip = SimpleNamespace(_thumb=(width, height), frames=[last], picture=picture)
            self.assertEqual(checks.end_worst_place(clip), 20)
        tiny = SimpleNamespace(_thumb=(2, 2), frames=[bytes([20] * 12)], picture=bytes(12))
        self.assertEqual(checks.end_worst_place(tiny), 20)

    def test_evening_gain_respects_peak_headroom(self):
        maker = SimpleNamespace(recipe={"join": {"even_sound_db": 6}}, folder=Path("."), skip=0, fps=24.0,
                                config=SimpleNamespace(ffmpeg="unused"))
        plan = {"width": 96, "height": 52, "clips": [{"use": str(i), "kept": 48} for i in range(5)]}
        mean = {"0": -36, "1": -20, "2": -20, "3": None, "4": -80}
        peak = {"0": -1}
        with patch.object(video.checks, "sound_mean_db", side_effect=lambda clip: mean[clip.path.name]), \
             patch.object(video.checks, "sound_peak_db", side_effect=lambda clip: peak[clip.path.name]):
            self.assertEqual(video.Maker._gains(maker, plan), [1, 0, 0, None, 0])
