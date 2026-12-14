"""A workflow can declare how much text its inputs take together.

ACE Music V1 Flash's encoder keeps 4096 characters of the caption and the lyrics together and drops the rest without a
word. The manifest declares that budget as data (``text_budget``). The gateway refuses a request that would overflow it
and names the inputs, instead of letting the end of the lyrics go missing.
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
ALLOWED = 4096 - 35  # the budget's limit, less the characters the workflow adds around the text itself


def _ace_contract() -> dict:
    """The contract the run path validates against (``WorkflowRun._validate`` passes ``entry.contract``)."""
    record = next(item for item in proxy.GATEWAY_WORKFLOW_REGISTRY.records() if item.id == ACE)
    return copy.deepcopy(record.contract)


def _encoder_text(tags: str, lyrics: str) -> str:
    """The text ACE's encoder reads, before its 4096-character cut (the caption and lyric labels, and the lyrics as it
    normalises them: each line stripped, and ``[Instrumental]`` when there are no words to sing)."""
    lines = "\n".join(line.strip() for line in lyrics.splitlines())
    if not re.sub(r"\[[^\]]*\]", "", lines).strip():
        lines = "[Instrumental]"
    return f"# Caption\n{tags.strip()}\n\n# Lyric\n{lines}\n"


def test_the_ace_manifest_declares_its_text_budget_as_data() -> None:
    record = next(item for item in proxy.GATEWAY_WORKFLOW_REGISTRY.records() if item.id == ACE)
    assert record.manifest["text_budget"] == {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 35}


def test_tags_and_lyrics_that_together_fit_the_budget_are_accepted() -> None:
    tags = "pop"
    result = manifests.validate_inputs(_ace_contract(), {"tags": tags, "lyrics": "x" * (ALLOWED - len(tags))})
    assert result.errors == []
    assert set(result.accepted) == {"tags", "lyrics"}


def test_one_character_over_the_budget_is_refused_and_both_inputs_are_named() -> None:
    tags = "pop"
    result = manifests.validate_inputs(_ace_contract(), {"tags": tags, "lyrics": "x" * (ALLOWED - len(tags) + 1)})
    assert set(result.rejected) == {"tags", "lyrics"}
    assert [(error.path, error.code) for error in result.errors] == [
        (("inputs", "tags"), "text_too_long"),
        (("inputs", "lyrics"), "text_too_long"),
    ]
    assert result.errors[0].message == f"tags and lyrics together take {ALLOWED + 1} characters; at most {ALLOWED} fit"


def test_a_budget_input_alone_can_overflow_the_budget() -> None:
    result = manifests.validate_inputs(_ace_contract(), {"tags": "x" * (ALLOWED + 1)})
    assert "tags" in result.rejected
    assert [error.code for error in result.errors] == ["text_too_long"]


@pytest.mark.parametrize("lyrics", ["", "   \n  [Verse]\n", "la\r\nla  \n\nla"])
def test_the_largest_accepted_request_is_read_whole_by_the_encoder(lyrics: str) -> None:
    tags = "x" * (ALLOWED - len(lyrics))
    result = manifests.validate_inputs(_ace_contract(), {"tags": tags, "lyrics": lyrics})
    assert result.errors == []
    assert len(_encoder_text(tags, lyrics)) <= 4096


def test_a_workflow_without_a_budget_takes_any_length() -> None:
    contract = _ace_contract()
    del contract["text_budget"]
    result = manifests.validate_inputs(contract, {"tags": "x" * 9000, "lyrics": "y" * 9000})
    assert result.errors == []


@pytest.mark.parametrize("budget", [
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 35, "extra": 1},  # a field it does not declare
    {"inputs": ["tags", "nope"], "limit": 4096, "reserved": 35},                # an input the manifest does not declare
    {"inputs": ["tags", "duration"], "limit": 4096, "reserved": 35},            # an input that is not text
    {"inputs": [], "limit": 4096, "reserved": 35},                              # counts nothing
    {"inputs": ["tags", "tags"], "limit": 4096, "reserved": 35},                # names an input twice
    {"inputs": ["tags", "lyrics"], "limit": 4096, "reserved": 4096},            # leaves nothing for the text
    {"inputs": ["tags", "lyrics"], "limit": "4096", "reserved": 35},            # not a whole number
    "4096",                                                                     # not a mapping
])
def test_a_malformed_text_budget_does_not_load(budget: object) -> None:
    contract = _ace_contract()
    contract["text_budget"] = budget
    with pytest.raises(manifests.ManifestError):
        manifests.validate_manifest(contract)


def test_the_lyrics_help_states_the_limit_the_gateway_enforces() -> None:
    """The number a user reads in the lyrics help is the number the budget refuses above (no second copy to drift)."""
    contract = _ace_contract()
    budget = contract["text_budget"]
    allowed = budget["limit"] - budget["reserved"]
    assert f"Style and lyrics together can be at most {allowed} characters." in contract["inputs"]["lyrics"]["help"]
