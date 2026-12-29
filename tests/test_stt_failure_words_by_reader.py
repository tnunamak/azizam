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
ADVICE = "Try again in a few minutes."
# The causes where waiting and sending again can work.
TRANSIENT = {"engine_unavailable", "engine_connection_lost", "engine_timeout", "engine_not_admitted", "engine_refused", "capacity_busy",
             "low_memory"}
# The causes that lie in the request itself, so they say nothing about the service.
OF_REQUEST = {"invalid_audio", "no_speech", "too_long", "too_many_segments", "upload_rejected", "cancelled"}


def receipt(cause, *, plan=True, stage="send", detail=None, retryable=True):
    stt = {"field_count": 1, "file_count": 1, "attempts_started": 3,
           "failure": {"cause": cause, "stage": stage, "piece": 3 if plan else None, "pieces": 18 if plan else None,
                       "retryable": retryable, "detail": detail or DETAIL}}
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
    expected = {"cause": cause, "person": stt_failure.person_sentence(cause)}
    if cause in TRANSIENT:
        expected["advice"] = ADVICE
    if cause in OF_REQUEST:
        expected["of_request"] = True
    assert out["stt"]["failure"] == expected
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
    (0, 0, "No part of the recording was transcribed."),
    (7, 4215.4, "It stopped at 1:10:15, after 7 of 18 parts."),
    (18, 1080, "All 18 parts were transcribed, then it failed."),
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
    (0, 0, "No part of the recording was transcribed."),
    (2, 120.0, "It stopped at 2:00 of 17:31, after 2 of 18 parts."),
    (18, 1051.4, "All 18 parts were transcribed, then it failed."),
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


# -- retry advice comes from the facts, never from a cause's sentence ---------------------------------------------------


@pytest.mark.parametrize("cause", stt_failure.CAUSES)
def test_no_cause_sentence_advises_trying_again(cause):
    for sentence in (stt_failure.person_sentence(cause), stt_failure.owner_sentence(cause)):
        assert "again" not in sentence.lower() and "retry" not in sentence.lower()


@pytest.mark.parametrize("cause", stt_failure.CAUSES)
@pytest.mark.parametrize("retryable", [True, False])
def test_advice_follows_a_retryable_transient_failure_for_both_readers(cause, retryable):
    want = retryable and cause in TRANSIENT
    for out in (client(receipt(cause, retryable=retryable)), admin(receipt(cause, retryable=retryable))):
        assert out["stt"]["failure"].get("advice") == (ADVICE if want else None)


def test_an_operator_turned_off_refusal_gets_no_advice_and_the_member_never_sees_the_flag():
    out = client(receipt("engine_unavailable", retryable=False))
    assert "advice" not in out["stt"]["failure"]
    assert "retryable" not in json.dumps(out)


def test_an_engine_without_room_now_gets_the_advice_and_an_engine_error_does_not():
    advice = "Try again in a few minutes."
    assert client(receipt("engine_refused", retryable=True))["stt"]["failure"]["advice"] == advice
    assert "advice" not in client(receipt("engine_refused", retryable=False))["stt"]["failure"]


# -- wording that holds for every way a cause can happen ----------------------------------------------------------------


def test_the_words_hold_for_every_input_of_the_cause():
    assert stt_failure.owner_sentence("engine_refused") == (
        "The speech engine answered with an error. The detail has its status code when it sent one.")
    assert stt_failure.person_sentence("too_long") == "This recording is longer or larger than the server accepts."
    assert stt_failure.person_sentence("response_too_large") == (
        "A reply during transcription was larger than the server accepts.")
    assert stt_failure._STAGE_WORDS["read"] == (
        "after the audio was sent, while waiting for or reading the speech engine's answer")
    assert stt_failure.person_sentence("engine_refused") == "The speech engine answered with an error."
    assert stt_failure.person_sentence("engine_not_admitted") == (
        "The server did not let this request use the speech engine just now.")
    assert stt_failure.person_sentence("split_incompatible") == (
        "The server could not cut this recording into parts to fit the speech engine.")
    assert stt_failure.person_sentence("configuration_refused") == (
        "The selected speech service could not accept this request as it was asked.")
    assert stt_failure.person_sentence("upload_rejected") == (
        "The upload was not accepted. It may be malformed, missing its file or too large.")


# -- the position of a failure, and what is believed of a receipt's numbers ---------------------------------------------


def _progress(**over):
    return {"plan": {**PLAN, **over.pop("plan", {})}, "progress": {**PROGRESS, **over}}


def test_progress_that_claims_more_parts_than_the_plan_has_is_dropped():
    facts = stt_failure.sanitize_receipt_facts(_progress(pieces_done=19))
    assert "progress" not in facts
    assert stt_failure.position_sentence(facts) is None


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf"), 604800.5, 10**400, True])
def test_a_seconds_value_that_is_not_a_plausible_length_is_dropped_and_never_raises(seconds):
    assert "progress" not in stt_failure.sanitize_receipt_facts(_progress(seconds_done=seconds))
    assert "plan" not in stt_failure.sanitize_receipt_facts(_progress(plan={"target_s": seconds}))
    facts = stt_failure.sanitize_receipt_facts(_progress(plan={"total_s": seconds}))
    assert "total_s" not in facts["plan"] and facts["progress"] == PROGRESS


def test_a_progress_beyond_the_recording_length_is_dropped_but_a_second_of_slack_is_kept():
    assert "progress" not in stt_failure.sanitize_receipt_facts(_progress(plan={"total_s": 100.0}, seconds_done=101.5))
    assert "progress" in stt_failure.sanitize_receipt_facts(_progress(plan={"total_s": 119.5}, seconds_done=120.0))


def test_a_week_is_the_longest_length_believed():
    assert stt_failure.sanitize_receipt_facts(_progress(plan={"total_s": 604800}, seconds_done=1))["plan"]["total_s"] == 604800
