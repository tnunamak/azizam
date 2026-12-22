"""The words that mean "out of graphics memory" are data, and an engine that words it differently needs a row only."""
from __future__ import annotations

import pytest

from gateway import memory_failure_words as words


@pytest.mark.parametrize("text, graph, plain, speech", [
    ("torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB", True, True, True),
    ("CUDA OOM on device 0", True, True, True),
    ("sampler failed: OOM", True, False, True),
    ("boom", True, False, False),            # a loose word: a retry only, and no whole word
    ("Failed to allocate tensor", False, False, True),
    ("not enough VRAM", False, False, True),
    ("bad audio", False, False, False),
    ("", False, False, False),
])
def test_the_shipped_words(text: str, graph: bool, plain: bool, speech: bool) -> None:
    assert (words.node_graph_says(text), words.node_graph_says(text, plain=True), words.speech_says(text)) == (graph, plain, speech)


def test_an_engine_with_other_words_needs_only_a_row(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = "MPS backend: heap exhausted"
    assert not words.node_graph_says(text)
    changed = tmp_path / "words.yml"
    changed.write_text(words.PATH.read_text(encoding="utf-8").replace('["out of memory", "cuda oom"]', '["Heap exhausted"]'), encoding="utf-8")
    monkeypatch.setattr(words, "_WORDS", words.load(changed))
    assert words.node_graph_says(text, plain=True)


def test_an_empty_word_is_refused(tmp_path) -> None:
    broken = tmp_path / "words.yml"
    broken.write_text(words.PATH.read_text(encoding="utf-8").replace('loose: ["oom"]', 'loose: [""]'), encoding="utf-8")
    with pytest.raises(ValueError, match="node_graph.loose must be a list of words"):
        words.load(broken)
