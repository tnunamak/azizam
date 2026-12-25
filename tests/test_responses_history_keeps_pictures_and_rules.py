"""A Responses conversation keeps a tool's picture and the caller's own earlier rules."""
import json

import pytest

import responses_translator as rt

PICTURE = "data:image/png;base64,iVBORw0KGgo="


@pytest.mark.parametrize("kind", ["function_call_output", "custom_tool_call_output"])
def test_a_screenshot_from_a_tool_reaches_the_model_as_a_picture(kind):
    output = [{"type": "input_text", "text": "the page"},
              {"type": "input_image", "image_url": PICTURE, "detail": "high"}]
    item = {"type": kind, "call_id": "c1", "output": output}
    want = {"role": "tool", "tool_call_id": "c1", "content": [
        {"type": "text", "text": "the page"},
        {"type": "image_url", "image_url": {"url": PICTURE, "detail": "high"}}]}
    assert rt.to_chat_completions({"input": [item]})["messages"] == [want]
    # Also when it comes back from a stored conversation.
    assert rt.stored_chain_to_messages([{"request_json": {"input": [item]}, "response_json": {}}]) == [want]


@pytest.mark.parametrize("output", [
    [{"type": "input_text", "text": "only text"}],
    [{"type": "input_image", "image_url": PICTURE}, {"result": 42}],
    [{"type": "image", "url": "https://example.test/a.png"}],
    {"type": "input_image", "image_url": PICTURE},
])
def test_a_tools_own_data_stays_json(output):
    item = {"type": "function_call_output", "call_id": "c1", "output": output}
    assert json.loads(rt.to_chat_completions({"input": [item]})["messages"][0]["content"]) == output


@pytest.mark.parametrize("instructions", ["be short", [{"type": "input_text", "text": "be short"}]])
def test_new_instructions_do_not_remove_an_earlier_developer_message(instructions):
    chain = [{"request_json": {"instructions": "an old rule of one call", "input": [
                 {"role": "developer", "content": "always answer in French"}, {"role": "user", "content": "hi"}]},
              "response_json": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "salut"}]}]}}]
    sent = rt.to_chat_completions({"instructions": instructions, "input": "and now?"},
                                  prior_messages=rt.stored_chain_to_messages(chain))
    assert sent["messages"] == [
        {"role": "system", "content": "be short"},
        {"role": "system", "content": "always answer in French"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "salut"},
        {"role": "user", "content": "and now?"},
    ]
