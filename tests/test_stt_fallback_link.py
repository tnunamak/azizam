"""An attempt a later speech engine took over says so, and reads as moved on, not as a lost transcription.

The later attempt's receipt names the earlier one when it is written; the earlier receipt is never written again. The
store joins the two when it reads, on every path that reads a receipt.
"""
from __future__ import annotations

import pytest

from gateway import receipt_store, stt_failure
from gateway.receipts import RouteReceipt

MOVED = "This attempt failed, so Azizam sent the recording to another speech engine."
ADVICE = "Try again in a few minutes."
FAILURE = {"cause": "engine_unavailable", "stage": "send", "piece": None, "pieces": None, "retryable": True, "detail": {}}
MAKER, OTHER = "person-maker", "person-other"
FIRST, SECOND, LONE = "req_first1", "req_second2", "req_lone3"


def stored(request_id, *, failure=True, fallback_from=None, status="failed", maker=MAKER, notes=()):
    stt = {"field_count": 1, "file_count": 1, "attempts_started": 1}
    if failure:
        stt["failure"] = dict(FAILURE)
    if fallback_from:
        stt["fallback_from"] = fallback_from
    return {"request_id": request_id, "protocol": "openai", "intent": "audio.transcriptions", "path": "/v1/audio/transcriptions",
            "status": status, "accepted_at_ms": 1, "maker_person_id": maker, "fallback_reasons": list(notes),
            "metadata": {"stt": stt}}


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "receipts.db"
    receipt_store.init_db(path)
    return path


@pytest.fixture
def moved(db):
    """A first attempt that failed, a second that served it, and a failed request nobody took over."""
    receipt_store.record(stored(FIRST, notes=["a->b (connect_error@chunk3)"]), path=db)
    receipt_store.record(stored(SECOND, failure=False, status="succeeded", fallback_from=FIRST), path=db)
    receipt_store.record(stored(LONE), path=db)
    return db


def reads(db, audience, request_id, *, viewer=MAKER):
    """The same receipt through every path that reads one for a page."""
    one = receipt_store.get(request_id, audience=audience, viewer_person_id=viewer, path=db)
    many = receipt_store.get_many([request_id], audience=audience, viewer_person_id=viewer, path=db)[request_id]
    listed = next(row for row in receipt_store.recent(audience=audience, viewer_person_id=viewer, path=db)
                  if row["request_id"] == request_id)
    with_created = receipt_store.get_with_created_at(request_id, audience=audience, viewer_person_id=viewer, path=db)[0]
    return [one, many, listed, with_created]


def failure_of(receipt):
    return receipt["stt"]["failure"]


def test_the_attempt_a_later_one_took_over_says_so_on_every_read_path_and_gives_no_advice(moved):
    for audience in ("admin", "client"):
        for receipt in reads(moved, audience, FIRST):
            failure = failure_of(receipt)
            assert failure["person"] == stt_failure.person_sentence("engine_unavailable")
            assert failure["moved"] == MOVED
            assert "advice" not in failure


def test_the_owner_reads_which_request_it_moved_to_and_the_member_never_does(moved):
    for receipt in reads(moved, "admin", FIRST):
        assert failure_of(receipt)["moved_to"] == SECOND
    for receipt in reads(moved, "client", FIRST):
        assert SECOND not in repr(receipt)
        assert "moved_to" not in failure_of(receipt)


def test_a_failure_nobody_took_over_keeps_its_advice_and_has_no_moved_line(moved):
    for audience in ("admin", "client"):
        for receipt in reads(moved, audience, LONE):
            assert failure_of(receipt)["advice"] == ADVICE
            assert "moved" not in failure_of(receipt)


def test_the_member_reads_the_marker_only_on_a_receipt_the_maker_gate_lets_them_see(moved):
    for receipt in reads(moved, "client", FIRST, viewer=OTHER):
        assert "stt" not in receipt  # not the maker: no failure words, so no marker either


def test_a_page_reads_the_marker_for_every_row_with_one_look_up(moved, monkeypatch):
    calls = []
    real = receipt_store._followers
    monkeypatch.setattr(receipt_store, "_followers", lambda *a: (calls.append(1), real(*a))[1])
    rows = receipt_store.recent(audience="admin", path=moved)
    assert calls == [1]
    assert {row["request_id"]: bool(row["stt"]["failure"].get("moved")) for row in rows if "failure" in row["stt"]} == {
        FIRST: True, LONE: False}


def test_the_last_attempt_keeps_its_own_failure_words_when_it_also_failed(db):
    receipt_store.record(stored(FIRST), path=db)
    receipt_store.record(stored(SECOND, fallback_from=FIRST), path=db)
    last = receipt_store.get(SECOND, audience="client", viewer_person_id=MAKER, path=db)
    assert failure_of(last)["advice"] == ADVICE and "moved" not in failure_of(last)
    assert failure_of(receipt_store.get(FIRST, audience="client", viewer_person_id=MAKER, path=db))["moved"] == MOVED


def test_the_earlier_receipt_is_not_written_again_to_say_it_was_taken_over(moved):
    import sqlite3
    with sqlite3.connect(moved) as conn:
        text = conn.execute("SELECT receipt_json FROM receipts WHERE request_id = ?", (FIRST,)).fetchone()[0]
    assert "fallback_to" not in text and SECOND not in text


def test_a_link_that_is_not_a_request_id_is_dropped(db):
    receipt_store.record(stored(FIRST), path=db)
    receipt_store.record(stored(SECOND, failure=False, status="succeeded", fallback_from=FIRST), path=db)
    bad = stored("req_bad4", failure=False, status="succeeded", fallback_from=FIRST)
    bad["metadata"]["stt"]["fallback_from"] = "https://x/../secret"
    assert "fallback_from" not in stt_failure.sanitize_receipt_facts(bad["metadata"]["stt"])


def test_the_client_note_drops_how_far_into_the_recording_the_engine_got_and_the_owner_keeps_it(moved):
    assert reads(moved, "client", FIRST)[0]["fallback_reasons"] == ["a->b (connect_error)"]
    assert reads(moved, "admin", FIRST)[0]["fallback_reasons"] == ["a->b (connect_error@chunk3)"]


def test_looking_up_the_attempt_that_took_over_uses_the_index_not_a_scan(db):
    import sqlite3
    with sqlite3.connect(db) as conn:
        plan = " ".join(row[3] for row in conn.execute(
            f"EXPLAIN QUERY PLAN SELECT {receipt_store._FALLBACK_FROM}, request_id FROM receipts "
            f"WHERE created_at >= 0 AND {receipt_store._FALLBACK_FROM} IN (?, ?)", ["a", "b"]))
    assert "receipts_fallback_from" in plan
