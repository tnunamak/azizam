"""The language of a text, as far as its letters tell it. No model, no network.

A script that one language owns names that language; Arabic script is told apart by the letters and small words of
Persian, Urdu and Arabic. Latin, Cyrillic and Devanagari are shared by many languages, so they give no answer: the
caller of this module then does what it did without a language.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

_READ_CHARS = 4000  # the start of a long text tells its language
_CODE_RE = re.compile(r"([a-z]{2,3})(?:[-_][a-z0-9]+)*")
# First and last code point of a script, and the language it stands for.
_SCRIPTS = (
    (0x0370, 0x03FF, "el"), (0x0530, 0x058F, "hy"), (0x0590, 0x05FF, "he"), (0x0600, 0x06FF, "arabic"),
    (0x0750, 0x077F, "arabic"), (0xFB50, 0xFDFF, "arabic"), (0xFE70, 0xFEFC, "arabic"), (0x0E00, 0x0E7F, "th"),
    (0x10A0, 0x10FF, "ka"), (0x1100, 0x11FF, "ko"), (0xAC00, 0xD7AF, "ko"), (0x3040, 0x30FF, "ja"), (0x4E00, 0x9FFF, "zh"),
)
_URDU = frozenset("ٹڈڑںےہھ")
_PERSIAN = frozenset("پچژگیک")
_ARABIC = frozenset("ةىيكأإؤ")
_PERSIAN_WORDS = frozenset("است می را در به از که این برای با هم شد بود دارد من شما نیست شود کرد".split())
_ARABIC_WORDS = frozenset("في من على أن لا هو هي كان هذا هذه مع عن بعد كل لم لن قد".split())


def _of_arabic_script(text: str) -> str:
    letters, words = Counter(text), re.findall(r"[\u0600-\u06ff]+", text)
    if sum(letters[c] for c in _URDU):
        return "ur"
    persian = sum(letters[c] for c in _PERSIAN) + 2 * sum(w in _PERSIAN_WORDS for w in words)
    arabic = (sum(letters[c] for c in _ARABIC) + 2 * sum(w in _ARABIC_WORDS for w in words)
              + 2 * sum(w.startswith("ال") and len(w) > 4 for w in words))
    return "ar" if arabic > persian else "fa"


def text_language(text: str) -> str | None:
    """The language code of ``text``, or None when its letters do not say: most of them must be of one such script."""
    text, counts = text[:_READ_CHARS], Counter()
    for char in text:
        if char.isalpha():
            point = ord(char)
            counts[next((name for first, last, name in _SCRIPTS if first <= point <= last), None)] += 1
    if counts["ja"]:  # Japanese writes Chinese characters between its own
        counts["ja"] += counts.pop("zh", 0)
    if not counts:
        return None
    language, count = counts.most_common(1)[0]
    if language is None or count * 2 <= counts.total():
        return None
    return _of_arabic_script(text) if language == "arabic" else language


def spoken_language(body: Mapping[str, Any]) -> str | None:
    """The language of a speech request: the code the caller names in ``language``, else that of its ``input``."""
    named = body.get("language")
    code = _CODE_RE.fullmatch(named.strip().lower()) if isinstance(named, str) else None
    if code:
        return code[1]
    text = body.get("input")
    return text_language(text) if isinstance(text, str) else None
