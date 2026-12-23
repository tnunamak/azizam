"""A try that a backup model took over from is filed under the request that answered."""
import time

import pytest

from gateway import model_fallbacks, receipt_store
from gateway.availability import evidence_from_receipt_store
from gateway.receipts import RouteReceipt


def request(path, number, status, *, usd=None, remote=None, end=True):
    token = model_fallbacks._attempt.set(model_fallbacks.Attempt("assistant", f"model-{number}", number, 3))
    try:
        receipt = RouteReceipt(protocol="openai.chat", path="/v1/chat/completions", intent="chat.completions",
                               app_id="app_one", backend=f"engine-{number}")
    finally:
        model_fallbacks._attempt.reset(token)
    receipt_store.begin(receipt, path=path)
    receipt.finish(status)
    if usd is not None:
        receipt.cost = {"usd": usd}
    if remote is not None:
        receipt.remote = remote
    if end:
        receipt_store.finalize(receipt, path=path)
    return receipt


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "receipts.db"
    receipt_store.init_db(path)
    return path


def listed(path):
    return {row["request_id"] for row in receipt_store.recent(limit=20, audience="internal", outer_only=True, path=path)}


def test_one_question_is_one_request_in_lists_and_totals(store):
    first, second = request(store, 1, "failed"), request(store, 2, "cancelled", end=False)
    answer = request(store, 3, "succeeded")
    tries = [first.request_id, second.request_id]
    assert receipt_store.file_under(tries, answer.request_id, path=store) == 1
    assert listed(store) == {second.request_id, answer.request_id}
    receipt_store.finalize(second, path=store)  # its stream was still being closed
    assert receipt_store.file_under(tries, answer.request_id, path=store) == 0
    assert listed(store) == {answer.request_id}
    assert [item for _, item, _ in receipt_store.usage_facts(0, path=store)] == [answer.request_id]
    kept = receipt_store.get(second.request_id, audience="internal", path=store)
    assert (kept["status"], kept["parent_request_id"]) == ("cancelled", answer.request_id)


def test_an_answer_or_a_cost_never_leaves_the_totals(store):
    paid, done = request(store, 1, "failed", usd=0.02), request(store, 2, "succeeded")
    may_cost = request(store, 1, "failed", remote=True)  # its provider can still report a cost
    answer = request(store, 3, "succeeded")
    every = {item.request_id for item in (paid, done, may_cost, answer)}
    assert receipt_store.file_under(every, answer.request_id, path=store) == 0
    assert listed(store) == every


def test_an_answer_that_was_not_stored_takes_nothing_with_it(store):
    first = request(store, 1, "failed")
    assert receipt_store.file_under([first.request_id], "req_unknown", path=store) == 0
    assert listed(store) == {first.request_id}


def test_a_filed_try_still_tells_about_its_engine(store):
    first, answer = request(store, 1, "failed"), request(store, 2, "succeeded")
    before = evidence_from_receipt_store(store, now_s=int(time.time()) + 1)
    receipt_store.file_under([first.request_id], answer.request_id, path=store)
    assert before and evidence_from_receipt_store(store, now_s=int(time.time()) + 1) == before


def test_filing_waits_for_a_closing_try_and_never_raises(monkeypatch):
    import asyncio
    monkeypatch.setattr(model_fallbacks, "_FILE_AFTER_SECONDS", (0.0, 0.0, 0.0, 0.0))
    calls, left = [], [1, 0, 0]
    monkeypatch.setattr(receipt_store, "file_under", lambda tries, answer: calls.append((tries, answer)) or left.pop(0))
    asyncio.run(model_fallbacks._file_tries(["req_a"], "req_b"))
    assert calls == [(["req_a"], "req_b")] * 2

    def locked(*_):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(receipt_store, "file_under", locked)
    asyncio.run(model_fallbacks._file_tries(["req_a"], "req_b"))
