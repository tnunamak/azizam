"""A workflow can declare how much text its inputs take together.

ACE Music V1 Flash's encoder keeps 4096 characters of the caption and the lyrics together and drops the rest without a
word. The manifest declares that budget as data (``text_budget``): the limit, the characters the workflow adds around the
text, and a floor for an input the encoder fills with a placeholder when it is empty. The gateway refuses a request that
would overflow it and names the inputs, instead of letting the end of the lyrics go missing.
"""

from __future__ import annotations

import copy
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import proxy  # noqa: E402
from gateway import manifests  # noqa: E402

ACE = "audio.generate.ace-music-v1-flash"
ALLOWED = 4096 - 21  # the budget's limit, less the characters the encoder's labels take around the text
PLACEHOLDER = 14  # "[Instrumental]": what an empty lyrics box is counted at


def _ace_record():
    return next(item for item in proxy.GATEWAY_WORKFLOW_REGISTRY.records() if item.id == ACE)


def _ace_contract() -> dict:
    """The contract the run path validates against (``WorkflowRun._validate`` passes ``entry.contract``)."""
    return copy.deepcopy(_ace_record().contract)


def _encoder_text(tags: str, lyrics: str) -> str:
    """The text ACE's encoder reads, before its 4096-character cut (the caption and lyric labels, and the lyrics as it
    normalises them: each line stripped, and ``[Instrumental]`` when there are no words to sing)."""
    lines = "\n".join(line.strip() for line in lyrics.splitlines())
    if not re.sub(r"\[[^\]]*\]", "", lines).strip():
        lines = "[Instrumental]"
    return f"# Caption\n{tags.strip()}\n\n# Lyric\n{lines}\n"


def test_the_ace_manifest_declares_its_text_budget_as_data() -> None:
    assert _ace_record().manifest["text_budget"] == {
        "inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 21, "floors": {"lyrics": PLACEHOLDER},
    }


def test_tags_and_lyrics_that_together_fit_the_budget_are_accepted() -> None:
    tags = "pop"
    lyrics = "x" * (ALLOWED - len(tags))
    result = manifests.validate_inputs(_ace_contract(), {"tags": tags, "lyrics": lyrics})
    assert result.errors == []
    assert set(result.accepted) == {"tags", "lyrics"}
    assert len(_encoder_text(tags, lyrics)) == 4096  # read whole, to the last character


def test_one_character_over_the_budget_is_refused_and_both_inputs_are_named() -> None:
    tags = "pop"
    result = manifests.validate_inputs(_ace_contract(), {"tags": tags, "lyrics": "x" * (ALLOWED - len(tags) + 1)})
    assert set(result.rejected) == {"tags", "lyrics"}
    assert [(error.path, error.code) for error in result.errors] == [
        (("inputs", "tags"), "text_too_long"),
        (("inputs", "lyrics"), "text_too_long"),
    ]
    assert result.errors[0].message == f"tags and lyrics together take {ALLOWED + 1} characters; at most {ALLOWED} fit"


def test_a_budget_input_alone_can_overflow_the_budget_and_the_refusal_still_names_both_inputs() -> None:
    result = manifests.validate_inputs(_ace_contract(), {"tags": "x" * (ALLOWED + 1)})
    assert [(error.path, error.code) for error in result.errors] == [(("inputs", "tags"), "text_too_long")]
    assert result.errors[0].message == (
        f"tags and lyrics together take {ALLOWED + 1 + PLACEHOLDER} characters "
        f"(lyrics counts at least {PLACEHOLDER}); at most {ALLOWED} fit")


def test_an_empty_lyrics_box_is_counted_at_the_placeholder_the_encoder_gives_it() -> None:
    fits = "x" * (ALLOWED - PLACEHOLDER)
    assert manifests.validate_inputs(_ace_contract(), {"tags": fits, "lyrics": ""}).errors == []
    assert len(_encoder_text(fits, "")) == 4096

    over = "x" * (ALLOWED - PLACEHOLDER + 1)
    assert len(_encoder_text(over, "")) == 4097  # the encoder would cut the last character
    result = manifests.validate_inputs(_ace_contract(), {"tags": over, "lyrics": ""})
    assert [error.code for error in result.errors] == ["text_too_long", "text_too_long"]
    assert result.errors[0].message == (
        f"tags and lyrics together take {ALLOWED + 1} characters "
        f"(lyrics counts at least {PLACEHOLDER}); at most {ALLOWED} fit")


@pytest.mark.parametrize("lyrics", ["", "la", "x" * 13, "x" * 14, "x" * 100, "   \n  [Verse]\n", "\n\n", "la\r\nla  \n\nla"])
def test_every_request_the_budget_accepts_is_read_whole_by_the_encoder(lyrics: str) -> None:
    contract = _ace_contract()
    for size in range(ALLOWED - 40, ALLOWED + 3):
        tags = "x" * size
        if not manifests.validate_inputs(contract, {"tags": tags, "lyrics": lyrics}).errors:
            assert len(_encoder_text(tags, lyrics)) <= 4096, (size, lyrics)


def test_the_largest_accepted_request_is_read_whole_by_the_encoder() -> None:
    lyrics = "x" * 20
    tags = "x" * (ALLOWED - len(lyrics))
    assert manifests.validate_inputs(_ace_contract(), {"tags": tags, "lyrics": lyrics}).errors == []
    assert len(_encoder_text(tags, lyrics)) == 4096


def test_a_workflow_without_a_budget_takes_any_length() -> None:
    contract = _ace_contract()
    del contract["text_budget"]
    result = manifests.validate_inputs(contract, {"tags": "x" * 9000, "lyrics": "y" * 9000})
    assert result.errors == []


@pytest.mark.parametrize("budget", [
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 21, "extra": 1},          # a field it does not declare
    {"inputs": ["tags", "nope"], "limit": 4096, "reserved": 21},                        # an input the manifest does not declare
    {"inputs": ["tags", "duration"], "limit": 4096, "reserved": 21},                    # an input that is not text
    {"inputs": [], "limit": 4096, "reserved": 21},                                      # counts nothing
    {"inputs": ["tags", "tags"], "limit": 4096, "reserved": 21},                        # names an input twice
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 4096},                    # leaves nothing for the text
    {"inputs": ["tags", "lyrics"], "limit": "4096", "reserved": 21},                    # not a whole number
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 21, "floors": ["lyrics"]},          # not a mapping
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 21, "floors": {"nope": 1}},         # a floor for an uncounted input
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 21, "floors": {"lyrics": -1}},      # a negative floor
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 21, "floors": {"lyrics": "14"}},    # a floor that is not a number
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 21, "floors": {"lyrics": True}},    # a bool is not a number
    "4096",                                                                                       # not a mapping
])
def test_a_malformed_text_budget_does_not_load(budget: object) -> None:
    contract = _ace_contract()
    contract["text_budget"] = budget
    with pytest.raises(manifests.ManifestError):
        manifests.validate_manifest(contract)


def test_a_budget_cannot_count_an_input_the_route_applies() -> None:
    """A binding that applies an input by the route keeps it out of the graph, so a budget that counts it would count text
    the workflow never receives. The manifest is refused when it loads, not at the first request."""
    manifest = copy.deepcopy(_ace_record().manifest)
    manifest["bindings"]["comfyui"]["edge_only_inputs"] = ["lyrics"]
    with pytest.raises(manifests.ManifestError, match="text_budget counts input lyrics"):
        manifests.validate_manifest(manifest)


def test_the_lyrics_help_states_the_limit_the_gateway_enforces() -> None:
    """The numbers a user reads in the lyrics help are the numbers the budget enforces (no second copy to drift)."""
    contract = _ace_contract()
    budget = contract["text_budget"]
    allowed = budget["limit"] - budget["reserved"]
    floor = budget["floors"]["lyrics"]
    help_text = contract["inputs"]["lyrics"]["help"]
    assert f"Style and lyrics together can be at most {allowed} characters" in help_text
    assert f"lyrics shorter than {floor} characters, empty included, count as {floor}" in help_text
