"""A chat keeps every message, says so when an answer was cut, and stops when nobody waits for it."""

from __future__ import annotations

import pytest

import responses_store
from tests.test_responses_item_reference import Gateway


@pytest.fixture
def gateway():
    responses_store.init_db()
    return Gateway()


def _continue_long_chat(gateway, name: str, *, turns: int) -> tuple[dict, str]:
    """Save a chat of ``turns`` turns as its caller, and return the body that asks for the next one and the first id."""
    first = gateway.answer({"content": "answer 0"}, {"input": "question 0"})
    row = responses_store.get(first["id"])
    previous = first["id"]
    for number in range(1, turns):
        response_id = f"resp_{name}_{number}"
        responses_store.save(
            response_id, created_at=row["created_at"] + number, model="m", previous_response_id=previous,
            request_json={"input": f"question {number}"},
            response_json={"output": [{"type": "message", "content": [{"type": "output_text", "text": f"answer {number}"}]}]},
            person_id=row["person_id"], app_id=row["app_id"], owner_key_hash=row["owner_key_hash"])
        previous = response_id
    return {"previous_response_id": previous, "input": "and now?"}, first["id"]


def test_a_chat_of_more_than_a_hundred_saved_turns_keeps_its_first_message(gateway):
    body, _ = _continue_long_chat(gateway, "long", turns=105)
    gateway.answer({"content": "ok"}, body)
    messages = gateway.sent[-1]["messages"]
    assert len(messages) == 2 * 105 + 1
    assert messages[0] == {"role": "user", "content": "question 0"}


def test_a_chat_whose_oldest_part_is_gone_is_an_error_and_nothing_runs(gateway):
    body, first_id = _continue_long_chat(gateway, "cut", turns=3)
    responses_store.delete(first_id)
    calls = len(gateway.sent)
    reply = gateway.create({"content": "no"}, body)
    assert reply.status_code == 404
    assert reply.json()["error"]["code"] == "previous_response_not_found"
    assert len(gateway.sent) == calls
