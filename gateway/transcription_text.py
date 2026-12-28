"""Ordinary transcript text joining, independent of audio and service state."""
from collections.abc import Iterable
import unicodedata


def _unspaced_script(char: str) -> bool:
    name = unicodedata.name(char, "")
    return name.startswith(("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH", "HIRAGANA", "KATAKANA", "THAI")) or char in "々〆"


def _closing_punctuation(char: str) -> bool:
    return unicodedata.category(char) in ("Pe", "Pf") or char in ",.!?:;%…，。！？：；、％"


def join_transcription_text(pieces: Iterable[str]) -> str:
    """Strip empty pieces and join without inserting spaces across unspaced-script boundaries."""
    result: list[str] = []
    previous = ""
    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        if previous:
            if not (_unspaced_script(previous[-1]) or _unspaced_script(piece[0]) or _closing_punctuation(piece[0])):
                result.append(" ")
        result.append(piece)
        previous = piece
    return "".join(result)
