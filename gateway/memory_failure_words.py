"""Whether an engine's error text says that it ran out of graphics memory. The words are data: registry/memory_failure_words.yml."""
from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

PATH = Path(__file__).resolve().parents[1] / "registry" / "memory_failure_words.yml"
_LISTS = {"node_graph": ("phrases", "loose"), "speech": ("phrases", "words")}


def load(path: Path = PATH) -> dict[str, dict[str, tuple[str, ...]]]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, Mapping) or set(document) != {"schema_version", *_LISTS} or document["schema_version"] != 1:
        raise ValueError(f"{path}: expected schema_version 1 and the sections {', '.join(_LISTS)}")
    loaded = {}
    for section, names in _LISTS.items():
        rows = document[section]
        if not isinstance(rows, Mapping) or set(rows) != set(names):
            raise ValueError(f"{path}: {section} must hold exactly {' and '.join(names)}")
        for name in names:
            # An empty word is in every text, so every failure would read as one of memory.
            if not isinstance(rows[name], list) or not all(isinstance(word, str) and word.strip() for word in rows[name]):
                raise ValueError(f"{path}: {section}.{name} must be a list of words")
        loaded[section] = {name: tuple(word.lower() for word in rows[name]) for name in names}
    return loaded


# Read once; a damaged file stops the start.
_WORDS = load()


def node_graph_says(text: Any, *, plain: bool = False) -> bool:
    """``plain`` leaves out the loose words: a retry accepts them, the sentence to the caller does not."""
    lowered, words = str(text or "").lower(), _WORDS["node_graph"]
    return any(word in lowered for word in (*words["phrases"], *(() if plain else words["loose"])))


def speech_says(text: str) -> bool:
    lowered, words = text.lower(), _WORDS["speech"]
    return (any(phrase in lowered for phrase in words["phrases"])
            or any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in words["words"]))
