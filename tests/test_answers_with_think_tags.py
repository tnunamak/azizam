"""An answer that mentions think tags arrives whole.

Only an exact ``<think>`` tag at the very start of an answer is leaked
reasoning. Every case is run whole, and streamed with the text cut at every
place into two and three pieces, and one character at a time.
"""

from __future__ import annotations

import json
from itertools import combinations

import pytest

import proxy
from gateway.protocols import anthropic as anthro
from gateway.protocols.ollama import OllamaStreamTranslator
from gateway.transforms import normalize_chat_completion_payload

ORDINARY = [
    "Use <thinking> tags.",
    "<thinking>\nplan\n</thinking>\nThat is the prompt.",
    "Write <think> before and </think> after.",
    "<think and more",
    "The closing tag is </think> and no more.",
    "a <think>b</think> c",
    "  <th",
    "<thin air>",
    "\n<p>hi</p>",
]
LEAKED = [
    ("<think>why</think>answer", "answer"),
    ("\n <THINK>why</Think>\n\nanswer", "answer"),
    ("<think>a</think>Use <think> and </think>, <thinking> too.", "Use <think> and </think>, <thinking> too."),
]


def cuts(text: str):
    yield [text]
    yield list(text)
    for count in (1, 2):
        for places in combinations(range(1, len(text)), count):
            edges = (0, *places, len(text))
            yield [text[a:b] for a, b in zip(edges, edges[1:])]


def chunk(delta: dict, finish: str | None = None) -> dict:
    choice = {"index": 0, "delta": delta}
    if finish:
        choice["finish_reason"] = finish
    return {"id": "chatcmpl-1", "model": "default", "choices": [choice]}


def events(chunks: list, *, thinking: bool = False) -> list[dict]:
    frames = anthro.canonical_stream_to_messages_sse(chunks, thinking=thinking)
    return [json.loads(frame.split("data: ", 1)[1]) for frame in frames]


def streamed(pieces, finish: str = "stop", *, thinking: bool = False) -> list[dict]:
    return events([*(chunk({"content": p}) for p in pieces), chunk({}, finish)], thinking=thinking)


def joined(found: list[dict], field: str = "text") -> str:
    return "".join(e["delta"][field] for e in found
                   if e["type"] == "content_block_delta" and field in e["delta"])


def whole(content, finish: str = "stop", *, thinking: bool = False, **message) -> dict:
    return anthro.canonical_response_to_messages(
        {"choices": [{"message": {"content": content, **message}, "finish_reason": finish}]},
        thinking=thinking,
    )


@pytest.mark.parametrize("answer", ORDINARY)
def test_other_tags_are_answer_text(answer):
    assert whole(answer)["content"] == [{"type": "text", "text": answer}]
    for pieces in cuts(answer):
        assert joined(streamed(pieces)) == answer, pieces
    payload = {"choices": [{"message": {"content": answer}}]}
    assert normalize_chat_completion_payload(payload) is False
    assert payload["choices"][0]["message"]["content"] == answer


@pytest.mark.parametrize("content, answer", LEAKED)
def test_a_leading_think_block_is_taken_out(content, answer):
    assert whole(content)["content"] == [{"type": "text", "text": answer}]
    for pieces in cuts(content):
        assert joined(streamed(pieces)) == answer, pieces


@pytest.mark.parametrize("content, answer", LEAKED)
def test_a_caller_who_asked_for_thinking_gets_the_leading_block_as_thinking(content, answer):
    thought = "a" if content.startswith("<think>a<") else "why"
    assert whole(content, thinking=True)["content"] == [
        {"type": "thinking", "thinking": thought, "signature": ""}, {"type": "text", "text": answer}]
    for pieces in cuts(content):
        found = streamed(pieces, thinking=True)
        assert (joined(found, "thinking"), joined(found)) == (thought, answer), pieces
        assert [e["content_block"]["type"] for e in found if e["type"] == "content_block_start"] == ["thinking", "text"]


@pytest.mark.parametrize("answer", ORDINARY + [a for _, a in LEAKED])
def test_the_chat_stream_repair_leaves_the_answer_for_the_messages_stream(answer):
    content = "<think>why</think>" + answer
    for pieces in cuts(content):
        repair = proxy._ChatCompletionSseRepair()
        wire = b"".join(
            repair.feed(f"data: {json.dumps(chunk({'content': p}))}\n\n".encode()) for p in pieces
        ) + repair.flush()
        chunks = [json.loads(line[6:]) for line in wire.decode().splitlines() if line.startswith("data: ")]
        assert joined(events([*chunks, chunk({}, "stop")])).strip() == answer.strip(), pieces
        # However the engine cut its answer, an app that asked for the thinking gets it, in both forms.
        found = events([*chunks, chunk({}, "stop")], thinking=True)
        assert (joined(found, "thinking"), joined(found).strip()) == ("why", answer.strip()), pieces
        stream = OllamaStreamTranslator(endpoint="chat", thinking=True)
        lines = [line["message"] for c in [*chunks, chunk({}, "stop")] for line in stream.feed(c)]
        lines += [line["message"] for line in stream.finish()]
        assert "".join(line.get("thinking", "") for line in lines) == "why", pieces


@pytest.mark.parametrize("content", ["<think>secret plan", "<think>secret </thin"])
def test_reasoning_that_never_closes_is_not_an_answer_and_not_an_empty_success(content):
    for extra in ({}, {"reasoning_content": "other private text"}):
        with pytest.raises(anthro.AnthropicTranslationError) as error:
            whole(content, **extra)
        assert error.value.http_status == 502 and "secret" not in str(error.value)
    for pieces in cuts(content):
        found = streamed(pieces)
        assert [e["type"] for e in found] == ["message_start", "error"], pieces
        assert "secret" not in json.dumps(found)

    # Cut off by the length limit: the stop reason already says so.
    cut = whole(content, "length")
    assert (cut["content"], cut["stop_reason"]) == ([], "max_tokens")
    assert joined(streamed([content], "length")) == ""
    assert streamed([content], "length")[-1]["type"] == "message_stop"

    # A caller who asked for thinking gets it, as thinking.
    reasoning = content[len("<think>"):]
    assert whole(content, thinking=True)["content"] == [
        {"type": "thinking", "thinking": reasoning, "signature": ""}]
    found = streamed(list(content), thinking=True)
    assert joined(found, "thinking") == reasoning and joined(found) == ""
    assert found[-1]["type"] == "message_stop"


def test_private_reasoning_is_not_the_answer_when_the_content_was_a_closed_block():
    assert whole("<think>a</think>", reasoning_content="private")["content"] == []
    found = events([chunk({"reasoning_content": "private"}), chunk({"content": "<think>a</think>"}),
                    chunk({}, "stop")])
    assert joined(found) == ""


def test_an_answer_kept_in_reasoning_content_may_mention_thinking_tags():
    assert whole("", reasoning_content="Use <thinking> tags.")["content"] == [
        {"type": "text", "text": "Use <thinking> tags."}]


def test_each_choice_of_a_stream_has_its_own_start():
    answered: set = set()
    first = {"choices": [{"index": 0, "delta": {"content": "one"}}]}
    second = {"choices": [{"index": 1, "delta": {"content": "<think>why</think>two"}}]}
    normalize_chat_completion_payload(first, answered)
    assert normalize_chat_completion_payload(second, answered)
    assert second["choices"][0]["delta"] == {"content": "two", "reasoning_content": "why"}


def test_chat_stream_repairs_interleaved_choices_before_the_protocol_translators():
    repair = proxy._ChatCompletionSseRepair()
    pairs = [("one ", " <th"), ("<think>", "ink>why</thi"), ("literal", "nk>"), ("</think>", "\n two")]
    wire = b""
    for pair in pairs:
        choices = [{"index": index, "delta": {"content": text}} for index, text in enumerate(pair)]
        wire += repair.feed(f"data: {json.dumps({'choices': choices})}\n\n".encode())
    wire += repair.feed(b"data: [DONE]\n\n") + repair.flush()
    deltas = [json.loads(line[6:])["choices"] for line in wire.splitlines() if line.startswith(b"data: {")]
    def joined_field(index, key):
        return "".join(row[index]["delta"].get(key, "") for row in deltas)
    assert joined_field(0, "content") == "one <think>literal</think>"
    assert joined_field(0, "reasoning_content") == ""
    assert joined_field(1, "content") == "two"
    assert joined_field(1, "reasoning_content") == "why"


@pytest.mark.parametrize("end", [b"", b"data: [DONE]\n\n", b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'])
def test_chat_stream_keeps_a_literal_prefix_at_the_end(end):
    repair = proxy._ChatCompletionSseRepair()
    wire = repair.feed(b'data: {"choices":[{"delta":{"content":" <th"}}]}\n\n' + end) + repair.flush()
    assert wire.count(b' <th') == 1
    if b"[DONE]" in end:
        assert wire.endswith(end)


def repaired(*payloads, end: bytes = b"") -> list[dict]:
    repair = proxy._ChatCompletionSseRepair()
    wire = b"".join(repair.feed(f"data: {json.dumps(p)}\n\n".encode()) for p in payloads)
    wire += repair.feed(end) + repair.flush()
    return [json.loads(event[6:]) for event in wire.decode().split("\n\n") if event.startswith("data: {")]


CALL = {"index": 0, "id": "t", "function": {"name": "f", "arguments": "{}"}}


def test_text_before_a_tool_call_stays_before_it():
    found = repaired(chunk({"content": "<think>why</think>"}), chunk({"tool_calls": [CALL]}), chunk({}, "tool_calls"))
    deltas = [c["choices"][0]["delta"] for c in found]
    assert deltas == [{"content": ""}, {"tool_calls": [CALL], "content": "<think>why</think>"}, {}]


def test_a_tool_call_with_nothing_before_it_leaves_the_repair_on():
    found = repaired(chunk({"tool_calls": [CALL]}), chunk({"content": "<think>why</think>answer"}))
    assert found[1]["choices"][0]["delta"] == {"content": "answer", "reasoning_content": "why"}


@pytest.mark.parametrize("last", [{"finish_reason": "stop"}, {"index": None, "delta": None, "finish_reason": "stop"}])
def test_an_end_without_a_delta_carries_the_held_text(last):
    found = repaired(chunk({"content": " <th"}), {"choices": [last]}, end=b"data: [DONE]\n\n")
    assert [c["choices"][0].get("delta") for c in found] == [{"content": ""}, {"content": " <th"}]


def test_a_choice_without_a_number_is_repaired():
    found = repaired({"choices": [{"index": None, "delta": {"content": "<think>why</think>Hi"}},
                                  {"index": None, "delta": {"content": "hello"}}]})
    assert [c["delta"] for c in found[0]["choices"]] == [{"content": "Hi", "reasoning_content": "why"}, {"content": "hello"}]


def test_held_text_goes_before_an_error_and_names_its_answer():
    found = repaired(chunk({"role": "assistant"}), {"choices": [{"index": 0, "delta": {"content": " <th"}}]},
                     {"error": {"message": "x"}}, end=b"data: [DONE]\n\n")
    assert ["error" in c for c in found] == [False, False, False, True]
    assert found[2]["choices"][0]["delta"]["content"] == " <th" and found[2]["id"] == "chatcmpl-1"


@pytest.mark.parametrize("end", [b"", b"\n", b"\r\n"])
def test_held_text_is_not_lost_when_the_error_itself_breaks_off(end):
    found = repaired(chunk({"content": " <th"}), end=b'data: {"error":{"message":"x"}}' + end)
    assert [c["choices"][0]["delta"]["content"] if "choices" in c else "error" for c in found] == ["", " <th", "error"]


def test_held_text_is_its_own_event_when_the_stream_stops_short():
    found = repaired(end=b'data: {"choices":[{"delta":{"content":" <th"}}]}\n')
    assert [c["choices"][0]["delta"]["content"] for c in found] == ["", " <th"]


def test_a_tool_call_before_the_tag_does_not_show_the_thinking():
    call = {"index": 0, "id": "t", "function": {"name": "f", "arguments": "{}"}}
    for pieces in cuts("<think>why</think>answer"):
        found = events([chunk({"tool_calls": [call]}), *(chunk({"content": p}) for p in pieces), chunk({}, "stop")])
        assert joined(found) == "answer", pieces


def test_private_reasoning_is_not_shown_beside_a_tool_call():
    call = {"id": "t", "function": {"name": "f", "arguments": "{}"}}
    found = whole("", reasoning_content="private", tool_calls=[call])["content"]
    assert [block["type"] for block in found] == ["tool_use"]


def test_text_held_for_a_tag_goes_before_the_refusal_that_follows_it():
    assert joined(events([chunk({"content": "<th"}), chunk({"refusal": "No."}), chunk({}, "stop")])) == "<thNo."
