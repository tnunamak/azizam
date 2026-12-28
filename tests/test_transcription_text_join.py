"""How the text and the facts of a recording that was heard in pieces are put together."""
import unittest

from gateway.stt_chunking import merge_transcription_payloads
from gateway.transcription_text import join_transcription_text


class TranscriptTextTests(unittest.TestCase):
    def test_unspaced_scripts_and_punctuation(self):
        rows = [
            (["你好", "世界"], "你好世界"),
            (["今日は世界の", "皆さん"], "今日は世界の皆さん"),
            (["สวัสดี", "ครับ"], "สวัสดีครับ"),
            (["hello", "世界"], "hello世界"),
            (["世界", "hello"], "世界hello"),
            (["Hello", ", world"], "Hello, world"),
            (["word", ")"], "word)"),
            (["日本", "。"], "日本。"),
        ]
        for pieces, expected in rows:
            with self.subTest(pieces=pieces):
                self.assertEqual(join_transcription_text(pieces), expected)

    def test_korean_and_latin_keep_spaces_and_blank_pieces_disappear(self):
        self.assertEqual(join_transcription_text(["  안녕  ", "", " 세계 ", "hello", "  world "]), "안녕 세계 hello world")
        self.assertEqual(join_transcription_text([" ", ""]), "")

    def test_chunked_text_uses_same_join(self):
        self.assertEqual(merge_transcription_payloads([{"text": "你好"}, {"text": ""}, {"text": "世界"}])["text"], "你好世界")

    def test_first_nonempty_verbose_metadata_per_field(self):
        result = merge_transcription_payloads([
            {"text": "", "language": "", "task": "transcribe", "segments": []},
            {"text": "bonjour", "language": "fr", "task": "translate", "segments": []},
            {"text": "salut", "language": "en", "task": "", "segments": []},
        ], pieces=[(0, 0.5), (0.5, 1.0), (1.0, 2.0)])
        self.assertEqual((result["language"], result["task"]), ("fr", "transcribe"))
        self.assertEqual(result["text"], "bonjour salut")

    def test_no_metadata_does_not_invent_it(self):
        result = merge_transcription_payloads([{"text": "hello", "segments": []}], pieces=[(0, 2.0)])
        self.assertNotIn("task", result)
        self.assertNotIn("language", result)
