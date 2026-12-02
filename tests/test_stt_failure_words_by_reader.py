"""What each reader of a failed transcription's receipt is told: the person's words for the maker, more for the owner."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway import stt_failure  # noqa: E402
from gateway.receipts import serialize_receipt_for_audience  # noqa: E402

PLAN = {"pieces": 18, "target_s": 60.0}
PROGRESS = {"pieces_done": 2, "seconds_done": 120.0}
DETAIL = {"status": 502}


def receipt(cause, *, plan=True, stage="send", detail=None):
    stt = {"field_count": 1, "file_count": 1, "attempts_started": 3,
           "failure": {"cause": cause, "stage": stage, "piece": 3 if plan else None, "pieces": 18 if plan else None,
                       "retryable": True, "detail": detail or DETAIL}}
    if plan:
        stt.update(plan=PLAN, progress=PROGRESS)
    return {"request_id": "req_1", "status": "failed", "metadata": {"stt": stt}}


def client(data):
    return serialize_receipt_for_audience(data, "client")


def admin(data):
    return serialize_receipt_for_audience(data, "admin")


@pytest.mark.parametrize("cause", stt_failure.CAUSES)
def test_the_maker_reads_the_person_words_and_never_the_owner_words_stage_or_detail(cause):
    out = client(receipt(cause))
    assert out["stt"]["failure"] == {"cause": cause, "person": stt_failure.person_sentence(cause)}
    wire = json.dumps(out)
    assert stt_failure.owner_sentence(cause) not in wire
    for secret in ('"stage"', '"detail"', '"retryable"', '"piece"', "502"):
        assert secret not in wire


@pytest.mark.parametrize("cause", stt_failure.CAUSES)
def test_the_owner_reads_the_owner_words_stage_piece_and_detail_too(cause):
    failure = admin(receipt(cause))["stt"]["failure"]
    assert failure["person"] == stt_failure.person_sentence(cause)
    assert failure["owner"] == stt_failure.owner_sentence(cause)
    assert failure["stage"] == "send" and failure["piece"] == 3 and failure["detail"] == DETAIL
    assert failure["where"] == "It failed while sending audio to the speech engine, on part 3 of 18."


def test_every_cause_has_a_person_and_an_owner_sentence():
    for cause in stt_failure.CAUSES:
        assert stt_failure.person_sentence(cause).strip() and stt_failure.owner_sentence(cause).strip()


def test_both_readers_are_told_where_a_long_recording_stopped():
    expected = "It stopped at 2:00, after 2 of 18 parts."
    assert client(receipt("engine_refused"))["stt"]["position"] == expected
    assert admin(receipt("engine_refused"))["stt"]["position"] == expected


def test_a_recording_sent_whole_has_no_position():
    assert "position" not in client(receipt("engine_refused", plan=False))["stt"]
    assert "position" not in admin(receipt("engine_refused", plan=False))["stt"]


@pytest.mark.parametrize("done, seconds, sentence", [
    (0, 0, "It stopped in the first of 18 parts."),
    (7, 4215.4, "It stopped at 1:10:15, after 7 of 18 parts."),
])
def test_the_position_words_the_edges(done, seconds, sentence):
    assert stt_failure.position_sentence({"plan": PLAN, "progress": {"pieces_done": done, "seconds_done": seconds}}) == sentence


def test_a_failed_receipt_with_no_failure_record_says_nothing_extra():
    data = {"request_id": "req_1", "status": "failed", "metadata": {"stt": {"field_count": 1, "file_count": 1, "attempts_started": 1}}}
    assert "stt" not in client(data)
    assert "failure" not in admin(data)["stt"]


def test_a_malformed_failure_record_is_dropped_for_both_readers():
    data = receipt("not_a_cause")
    assert "stt" not in client(data)
    assert "failure" not in admin(data).get("stt", {})


def test_a_member_reads_no_stt_facts_from_a_receipt_with_only_counts_and_a_plan():
    data = {"request_id": "req_1", "status": "ok", "metadata": {"stt": {"plan": PLAN, "progress": PROGRESS}}}
    assert "stt" not in client(data)


@pytest.mark.parametrize(("done", "seconds", "sentence"), [
    (0, 0, "It stopped in the first of 18 parts of a 17:31 recording."),
    (2, 120.0, "It stopped at 2:00 of 17:31, after 2 of 18 parts."),
])
def test_a_plan_that_knows_the_recording_length_says_it(done, seconds, sentence):
    stt = {"plan": {**PLAN, "total_s": 1051.4}, "progress": {"pieces_done": done, "seconds_done": seconds}}
    assert stt_failure.position_sentence(stt_failure.sanitize_receipt_facts(stt)) == sentence


@pytest.mark.parametrize("stage", stt_failure.STAGES)
def test_the_owner_is_told_where_in_words_for_every_stage_and_the_maker_is_not(stage):
    where = admin(receipt("internal_error", stage=stage))["stt"]["failure"]["where"]
    assert where.startswith("It failed while ") or where.startswith("It failed after ")
    assert f" {stage} " not in f" {where} ", "the owner reads words, not the stage's code name"
    assert where not in json.dumps(client(receipt("internal_error", stage=stage)))
