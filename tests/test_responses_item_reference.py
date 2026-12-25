"""``item_reference`` on /v1/responses brings back the caller's own saved item.

The request shape is what the Vercel AI SDK (``@ai-sdk/openai``,
``convert-to-openai-responses-input.ts``) sends for earlier turns when ``store``
is not false: ``{"type": "item_reference", "id": ...}`` for assistant text and
reasoning (older releases also for tool calls), and ``function_call_output`` in
full.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy
import responses_store
from tests.support.access import auth_identity

TOOLS = [{"type": "function", "name": "get_weather", "parameters": {"type": "object"}}]
CALL = {"index": 0, "id": "call_w", "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city":"Paris"}'}}


def user(text):
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


def reference(item_id):
    return {"type": "item_reference", "id": item_id}


class _Client:
    async def aclose(self):
        return None


class Gateway:
    def __init__(self):
        self.client = TestClient(proxy.app)
        self.sent: list[dict] = []

    def create(self, message: dict, body: dict, *, finish="stop", who="first") -> httpx.Response:
        stream = bool(body.get("stream"))

        async def forward(request, auth_context, cc_body, *, stream):
            self.sent.append(cc_body)
            if stream:
                lines = [{"choices": [{"index": 0, "delta": message}]},
                         {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}]
                text = "".join(f"data: {json.dumps(line)}\n\n" for line in lines) + "data: [DONE]\n\n"
                return _Client(), httpx.Response(200, content=text.encode())
            return httpx.Response(
                200, json={"choices": [{"message": {"role": "assistant", **message}, "finish_reason": finish}]},
                request=httpx.Request("POST", "http://gateway/v1/chat/completions"))

        context = proxy.AuthContext(identity=auth_identity(name=who, key_hash=f"sha256:item-reference-{who}"))
        with patch.object(proxy, "authenticate_request", return_value=context), \
                patch.object(proxy, "_forward_chat_completions", forward):
            return self.client.post("/v1/responses", json={"model": "default", "store": True, **body})

    def answer(self, message, body, **kwargs) -> dict:
        """The finished response object; a stream's item ids must be the final ones."""
        reply = self.create(message, body, **kwargs)
        assert reply.status_code == 200, reply.text
        if not body.get("stream"):
            return reply.json()
        seen = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: {")]
        response = seen[-1]["response"]
        done = [e["item"]["id"] for e in seen if e["type"] == "response.output_item.done"]
        assert done == [item["id"] for item in response["output"]]
        return response


@pytest.fixture
def gateway():
    responses_store.init_db()
    return Gateway()


@pytest.mark.parametrize("stream", [False, True])
def test_earlier_answers_come_back_in_place_and_in_order(gateway, stream):
    first = gateway.answer({"content": "Seven."}, {"input": [user("Pick a number")], "stream": stream})
    seven = first["output"][0]["id"]
    second = gateway.answer({"content": "Fourteen."}, {
        "input": [user("Pick a number"), reference(seven), user("Double it")], "stream": stream})
    history = [{"role": "user", "content": "Pick a number"}, {"role": "assistant", "content": "Seven."},
               {"role": "user", "content": "Double it"}]
    assert gateway.sent[-1]["messages"] == history

    # The third turn refers to both answers; a reference may leave out its type.
    gateway.answer({"content": "Twenty-one."}, {"stream": stream, "input": [
        user("Pick a number"), {"id": seven}, user("Double it"),
        reference(second["output"][0]["id"]), user("Add seven")]})
    assert gateway.sent[-1]["messages"] == [
        *history, {"role": "assistant", "content": "Fourteen."}, {"role": "user", "content": "Add seven"}]

    # What is saved holds the items, not the references.
    saved = responses_store.get(second["id"])["request_json"]["input"]
    assert [item.get("type") for item in saved] == [None, "message", None]
    assert saved[1]["id"] == seven
    gateway.answer({"content": "ok"}, {"previous_response_id": second["id"], "input": "and?"})
    assert gateway.sent[-1]["messages"][:4] == [*history, {"role": "assistant", "content": "Fourteen."}]


@pytest.mark.parametrize("stream", [False, True])
def test_a_referenced_tool_call_still_matches_its_output(gateway, stream):
    first = gateway.answer(
        {"reasoning_content": "Look it up.", "tool_calls": [CALL]},
        {"input": [user("Weather?")], "tools": TOOLS, "stream": stream}, finish="tool_calls")
    reasoning, call = first["output"]
    gateway.answer({"content": "Sunny."}, {"tools": TOOLS, "stream": stream, "input": [
        user("Weather?"), reference(reasoning["id"]), reference(call["id"]),
        {"type": "function_call_output", "call_id": call["call_id"], "output": "20C"}]})
    asked, called, result = gateway.sent[-1]["messages"]
    assert asked == {"role": "user", "content": "Weather?"}
    assert called["tool_calls"][0]["id"] == result["tool_call_id"] == "call_w"
    assert called["tool_calls"][0]["function"] == CALL["function"]
    assert result["content"] == "20C"


def test_an_unknown_item_and_another_persons_item_get_the_same_answer(gateway):
    mine = gateway.answer({"content": "Seven."}, {"input": "Pick"})["output"][0]["id"]
    calls = len(gateway.sent)
    replies = []
    for item_id, who in (("msg_nothing", "second"), (mine, "second"), ("msg_nothing", "first")):
        reply = gateway.create({"content": "no"}, {"input": [reference(item_id), user("go on")]}, who=who)
        assert reply.status_code == 404, reply.text
        error = reply.json()["error"]
        assert error["param"] == "input[0].id" and item_id in error["message"]
        replies.append({**error, "message": error["message"].replace(item_id, "ID")})
    assert replies[0] == replies[1] == replies[2]
    assert len(gateway.sent) == calls  # nothing ran


def test_a_reference_to_a_deleted_or_unsaved_response_is_an_error(gateway):
    unsaved = gateway.answer({"content": "a"}, {"input": "x", "store": False})["output"][0]["id"]
    kept = gateway.answer({"content": "b"}, {"input": "x"})
    responses_store.delete(kept["id"])
    for item_id in (unsaved, kept["output"][0]["id"]):
        reply = gateway.create({"content": "no"}, {"input": [reference(item_id)]})
        assert reply.status_code == 404, reply.text


def test_saved_input_items_can_be_referenced_and_the_index_follows_the_rows(tmp_path):
    path = tmp_path / "responses.db"
    responses_store.init_db(path)

    def save(response_id, request, created_at=1):
        responses_store.save(
            response_id, created_at=created_at, model="m", previous_response_id=None, request_json=request,
            response_json={"output": [{"id": "msg_out", "type": "message", "content": []}]},
            app_id="app", path=path)

    def find(item_id):
        return responses_store.find_item(item_id, lambda row: row["app_id"] == "app", path=path)

    def indexed():
        with sqlite3.connect(path) as conn:
            return conn.execute("SELECT COUNT(*) FROM response_items").fetchone()[0]

    save("resp_a", {"input": [{"id": "mine", "role": "user", "content": "hello"}]})
    assert find("mine")["content"] == [{"type": "input_text", "text": "hello"}]
    # A reference saved by an older version is not the item.
    save("resp_old", {"input": [{"type": "item_reference", "id": "msg_out"}]}, created_at=2)
    assert find("msg_out")["type"] == "message"
    assert responses_store.find_item("mine", lambda row: False, path=path) is None

    # A store from before the index is indexed when it is opened.
    with sqlite3.connect(path) as conn:
        conn.executescript("DROP TRIGGER responses_drop_items; DROP TABLE response_items; "
                           "UPDATE schema_version SET version = 2;")
    responses_store.init_db(path)
    assert find("mine") and find("msg_out")

    save("resp_a", {"input": "replaced"})
    assert find("mine") is None
    responses_store.delete_all(path=path)
    assert indexed() == 0
