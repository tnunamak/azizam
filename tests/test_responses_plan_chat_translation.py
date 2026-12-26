"""Invented wire events only; no model or tool calls are executed."""
import json
from gateway.protocols.responses_plan import _ChatStream, _responses_to_chat


def item(identity, status, arguments):
    return {"type": "function_call", "id": identity, "call_id": identity,
            "name": "fictional", "status": status, "arguments": arguments}


def choice(body):
    return body["choices"][0]


def chunks(encoded):
    return [choice(json.loads(line[6:])) for line in encoded]


def test_incomplete_answer_retains_only_complete_valid_calls():
    response = {"status": "incomplete", "output": [
        item("complete", "completed", '{"number":1}'),
        item("unfinished", "incomplete", '{"number":'),
        item("bad", "completed", "{"),
    ]}
    result = choice(_responses_to_chat(response, model="invented"))
    assert result["finish_reason"] == "length"
    assert [call["id"] for call in result["message"]["tool_calls"]] == ["complete"]


def test_incomplete_stream_reports_length_when_call_is_unfinished():
    stream = _ChatStream(model="invented", include_usage=False)
    stream.translate("response.output_item.added", {"item": item("unfinished", "in_progress", "")})
    stream.translate("response.function_call_arguments.delta", {"item_id": "unfinished", "delta": "{"})
    final = stream.translate("response.incomplete", {"response": {"status": "incomplete", "output": [
        item("unfinished", "incomplete", "{"),
    ]}})
    assert chunks(final)[-1]["finish_reason"] == "length"


def test_completed_call_before_cut_remains_usable():
    response = {"status": "incomplete", "output": [item("done", "completed", "{}")]}
    result = choice(_responses_to_chat(response, model="invented"))
    assert result["message"]["tool_calls"][0]["id"] == "done"
    assert result["finish_reason"] == "tool_calls"


def test_refusal_message_and_stream_are_not_lost_or_duplicated():
    response = {"status": "completed", "output": [{"type": "message", "content": [
        {"type": "refusal", "refusal": "Unable to answer."},
    ]}]}
    result = choice(_responses_to_chat(response, model="invented"))
    assert result["message"]["refusal"] == "Unable to answer."
    stream = _ChatStream(model="invented", include_usage=False)
    seen = []
    for typ, data in (
        ("response.refusal.delta", {"delta": "Unable "}),
        ("response.refusal.delta", {"delta": "to answer."}),
        ("response.refusal.done", {"refusal": "Unable to answer."}),
    ):
        seen += stream.translate(typ, {"item_id": "ref", "content_index": 0, **data})
    assert "".join(c["delta"].get("refusal", "") for c in chunks(seen)) == "Unable to answer."


def test_refusal_done_without_deltas_arrives():
    stream = _ChatStream(model="invented", include_usage=False)
    seen = stream.translate("response.refusal.done", {"item_id": "ref", "content_index": 0,
                                                     "refusal": "Unable to answer."})
    assert "".join(c["delta"].get("refusal", "") for c in chunks(seen)) == "Unable to answer."


def test_complete_stream_call_before_cut_requires_delivered_valid_arguments():
    stream = _ChatStream(model="invented", include_usage=False)
    stream.translate("response.output_item.added", {"item": item("done", "in_progress", "")})
    stream.translate("response.function_call_arguments.delta", {"item_id": "done", "delta": "{}"})
    completed = item("done", "completed", "{}")
    stream.translate("response.output_item.done", {"item": completed})
    final = stream.translate("response.incomplete", {"response": {"status": "incomplete", "output": [completed]}})
    assert chunks(final)[-1]["finish_reason"] == "tool_calls"

    stream = _ChatStream(model="invented", include_usage=False)
    stream.translate("response.output_item.added", {"item": item("done", "in_progress", "")})
    final = stream.translate("response.incomplete", {"response": {"status": "incomplete", "output": [completed]}})
    assert chunks(final)[-1]["finish_reason"] == "length"
