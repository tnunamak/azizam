"""The language a text is in, by its letters, and the language of a speech request (gateway/text_language.py)."""
import pytest

from gateway.speech_voices import speaks
from gateway.text_language import spoken_language, text_language


def test_the_letters_name_the_language_or_give_no_answer():
    texts = {
        "لطفاً در را ببند، بچه تازه خوابیده است.": "fa", "سلام مادر": "fa", "ساعت 9:30 با iPhone زنگ می‌زنم": "fa",
        "إلى أين تذهب هذه السيارة؟": "ar", "السلام عليكم": "ar", "آپ کیسے ہیں؟": "ur",
        "שלום לכולם": "he", "Καλημέρα": "el", "สวัสดี": "th", "안녕하세요": "ko", "日本語を話します": "ja", "今天天气很好": "zh",
        "Good morning": None, "Привет": None, "नमस्ते": None, "12:30!": None, "": None,
        "The word for tea is چای in that language": None,
    }
    assert {text: text_language(text) for text in texts} == texts


@pytest.mark.parametrize("body,language", [
    ({"input": "سلام مادر", "language": "en-US"}, "en"), ({"input": "سلام مادر", "language": "Persian (Iran)"}, "fa"),
    ({"input": "سلام مادر", "language": None}, "fa"), ({"input": "Hello", "language": "FA"}, "fa"), ({"input": 5}, None), ({}, None),
])
def test_a_code_the_caller_names_wins_over_the_letters(body, language):
    assert spoken_language(body) == language


def test_an_engine_without_a_list_speaks_every_language():
    assert speaks({}, "fa") and speaks({"languages": []}, "fa") and speaks({"languages": ["en"]}, None)
    assert speaks({"languages": ["EN", "ar"]}, "en") and not speaks({"languages": ["en", "ar"]}, "fa")
