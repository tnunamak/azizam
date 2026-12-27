"""Pure input checks for the two OpenAI embeddings paths."""
from __future__ import annotations

import copy

import pytest

from gateway.backends import embeddings


STRICT = "/openai/v1/embeddings"
COMPAT = "/v1/embeddings"


@pytest.mark.parametrize("path", [STRICT, COMPAT])
@pytest.mark.parametrize("body", [{"model": "fixture"}, {"model": "fixture", "input": None}])
def test_embedding_input_required(path, body):
    original = copy.deepcopy(body)
    message = embeddings.embedding_input_error(body, path=path)
    assert message == "input is required; send text or a list of text or token IDs."
    assert body == original


@pytest.mark.parametrize("value", ["", []])
def test_empty_embeddings_input_is_only_refused_on_openai_path(value):
    body = {"input": value}
    assert embeddings.embedding_input_error(body, path=STRICT) == (
        "input must not be empty; send text or a list of text or token IDs."
    )
    assert embeddings.embedding_input_error(body, path=COMPAT) is None
    assert body == {"input": value}


@pytest.mark.parametrize("path", [STRICT, COMPAT])
@pytest.mark.parametrize("value", [
    "a sentence", " ", "\t\n", ["one", "two"], [1, 2, 3], [[1, 2], [3]],
    [""], ["one", ""], [[]], 0, False, {"unchanged": True},
])
def test_other_embeddings_inputs_are_not_changed(path, value):
    body = {"model": "fixture", "input": value, "dimensions": 3}
    original = copy.deepcopy(body)
    assert embeddings.embedding_input_error(body, path=path) is None
    assert body == original


@pytest.mark.parametrize("path", ["/other/embeddings", "/openai/v1/embeddings/"])
def test_no_validation_on_other_paths(path):
    assert embeddings.embedding_input_error({}, path=path) is None
