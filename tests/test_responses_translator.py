from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import responses_translator as rt


def _event_names(frames: list[bytes]) -> list[str]:
    names: list[str] = []
    for frame in frames:
        for line in frame.decode("utf-8").splitlines():
            if line.startswith("event: "):
                names.append(line.removeprefix("event: "))
    return names


def _event_payloads(frames: list[bytes]) -> list[dict]:
    payloads: list[dict] = []
    for frame in frames:
        for line in frame.decode("utf-8").splitlines():
            if line.startswith("data: "):
                payloads.append(json.loads(line.removeprefix("data: ")))
    return payloads


class ResponsesTranslatorTests(unittest.TestCase):
    def test_no_reasoning_body_preserves_current_shape(self):
        for effort in ("none", "minimal"):
            with self.subTest(effort=effort):
                self.assertEqual(
                    rt.to_chat_completions({"model": "local", "input": "hi",
                                            "reasoning": {"effort": effort}}),
                    {"model": "local",
                     "messages": [{"role": "user", "content": "hi"}],
                     "chat_template_kwargs": {"enable_thinking": False}},
                )

    def test_no_reasoning_body_uses_renamed_registry_fields(self):
        from gateway import transforms
        registry = (
            "schema_version: 1\n"
            "container_field: request_options\n"
            "switch_field: reason_enabled\n"
            'open_marker: "<thought>"\n'
            'close_marker: "</thought>"\n'
        )
        # Exercise the real registry reader, not a stub suppression function.
        with patch.object(transforms.Path, "read_text", return_value=registry):
            controls = transforms._read_thinking_controls()
        with patch.object(transforms, "_THINKING_CONTROLS", controls), patch.object(
            transforms, "ENABLE_THINKING_KEY", controls["switch_field"]
        ):
            for effort in ("none", "minimal"):
                with self.subTest(effort=effort):
                    self.assertEqual(
                        rt.to_chat_completions({"model": "local", "input": "hi",
                                                "reasoning": {"effort": effort}}),
                        {"model": "local",
                         "messages": [{"role": "user", "content": "hi"}],
                         "request_options": {"reason_enabled": False}},
                    )

    def test_every_level_of_thinking_reaches_the_model_policy(self):
        sent = {effort: rt.to_chat_completions({"model": "m", "input": "hi", "reasoning": {"effort": effort}}).get("reasoning_effort")
                for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "unknown")}
        self.assertEqual(sent, {"none": None, "minimal": None, "low": "low", "medium": "medium", "high": "high",
                                "xhigh": "xhigh", "unknown": None})

    def test_reasoning_kwargs_preserve_explicit_values_and_non_suppressed_body(self):
        from contextlib import nullcontext
        from gateway import transforms

        registry = (
            "schema_version: 1\n"
            "container_field: request_options\n"
            "switch_field: reason_enabled\n"
            'open_marker: "<thought>"\n'
            'close_marker: "</thought>"\n'
        )
        # Literal input/output pairs: no expected value comes from the controls.
        variants = (
            ("default", (
                ("absent", {}, {"chat_template_kwargs": {"enable_thinking": False}}),
                ("empty", {"chat_template_kwargs": {}},
                 {"chat_template_kwargs": {"enable_thinking": False}}),
                ("true", {"chat_template_kwargs": {"enable_thinking": True, "other": 7}},
                 {"chat_template_kwargs": {"enable_thinking": True, "other": 7}}),
                ("false", {"chat_template_kwargs": {"enable_thinking": False, "other": 7}},
                 {"chat_template_kwargs": {"enable_thinking": False, "other": 7}}),
                ("non-dict", {"chat_template_kwargs": "opaque"}, {"chat_template_kwargs": "opaque"}),
                ("null", {"chat_template_kwargs": None}, {"chat_template_kwargs": None}),
                ("sibling", {"unchanged": {"items": [0, False, None]}, "chat_template_kwargs": {"other": 7}},
                 {"unchanged": {"items": [0, False, None]},
                  "chat_template_kwargs": {"other": 7, "enable_thinking": False}}),
            )),
            ("renamed", (
                ("absent", {}, {"request_options": {"reason_enabled": False}}),
                ("empty", {"request_options": {}}, {"request_options": {"reason_enabled": False}}),
                ("true", {"request_options": {"reason_enabled": True, "other": 7}},
                 {"request_options": {"reason_enabled": True, "other": 7}}),
                ("false", {"request_options": {"reason_enabled": False, "other": 7}},
                 {"request_options": {"reason_enabled": False, "other": 7}}),
                ("non-dict", {"request_options": "opaque"}, {"request_options": "opaque"}),
                ("null", {"request_options": None}, {"request_options": None}),
                ("sibling", {"unchanged": {"items": [0, False, None]}, "request_options": {"other": 7}},
                 {"unchanged": {"items": [0, False, None]},
                  "request_options": {"other": 7, "reason_enabled": False}}),
            )),
        )
        for variant, cases in variants:
            # Default uses the shipped controls; renamed uses the real registry reader.
            with patch.object(transforms.Path, "read_text", return_value=registry):
                controls = transforms._read_thinking_controls()
            context = (patch.object(transforms, "_THINKING_CONTROLS", controls)
                       if variant == "renamed" else nullcontext())
            switch_context = (patch.object(transforms, "ENABLE_THINKING_KEY", controls["switch_field"])
                              if variant == "renamed" else nullcontext())
            with context, switch_context:
                for case, original, expected in cases:
                    for effort in ("none", "minimal"):
                        with self.subTest(controls=variant, case=case, effort=effort):
                            body = json.loads(json.dumps(original))
                            rt._apply_reasoning_effort_kwargs(body, {"effort": effort})
                            self.assertEqual(body, expected)
                    for reasoning in (None, {}, {"effort": "high"}, "none"):
                        with self.subTest(controls=variant, case=case, reasoning=reasoning):
                            body = json.loads(json.dumps(original))
                            rt._apply_reasoning_effort_kwargs(body, reasoning)
                            self.assertEqual(body, original)

    def translator(self):
        return rt.StreamTranslator(response_id="resp_test", created_at=123, original_request={"input": "hi"})

    def wire(self, delta, finish=None, newline="\n"):
        choice = {"delta": delta, "finish_reason": finish}
        return ("data: " + json.dumps({"choices": [choice]}, ensure_ascii=False) + newline * 2).encode()

    def test_upstream_error_fails_instead_of_completing(self):
        tr = self.translator()
        frames = tr.start() + tr.feed(self.wire({"content": "partial"}))
        frames += tr.feed(b'data: {"error":{"message":"backend failed","code":"backend_error"}}\n\n')
        frames += tr.feed(self.wire({"content": "ignored"}, "stop")) + tr.finish()
        payloads = _event_payloads(frames)
        self.assertEqual(payloads[-1]["type"], "response.failed")
        self.assertEqual(payloads[-1]["response"]["status"], "failed")
        # our sentence, not the engine's words (decision D45)
        self.assertEqual(payloads[-1]["response"]["error"]["message"], "The engine failed while handling the request.")
        self.assertNotIn("backend failed", json.dumps(payloads))
        self.assertEqual(payloads[-1]["response"]["output_text"], "partial")
        self.assertNotIn("response.completed", _event_names(frames))

    def test_eof_and_done_without_finish_reason_fail(self):
        for trailer in (b"", b"data: [DONE]\n\n"):
            with self.subTest(trailer=trailer):
                tr = self.translator()
                frames = tr.start() + tr.feed(self.wire({"content": "partial"}) + trailer) + tr.finish()
                final = _event_payloads(frames)[-1]
                self.assertEqual(final["type"], "response.failed")
                self.assertIn("finish_reason", final["response"]["error"]["message"])

    def test_utf8_text_and_tool_arguments_survive_every_byte_split(self):
        text = "سلام دنیا 🌍🙂"
        args = json.dumps({"text": text}, ensure_ascii=False)
        payload = self.wire({"content": text, "tool_calls": [{"index": 0, "id": "call_test",
                             "function": {"name": "echo", "arguments": args}}]}) + self.wire({}, "tool_calls")
        for boundary in range(1, len(payload)):
            with self.subTest(boundary=boundary):
                tr = self.translator()
                frames = tr.start() + tr.feed(payload[:boundary]) + tr.feed(payload[boundary:]) + tr.finish()
                final = _event_payloads(frames)[-1]["response"]
                self.assertEqual(final["output_text"], text)
                self.assertEqual(final["output"][1]["arguments"], args)
        tr = self.translator()
        for byte in payload:
            tr.feed(bytes([byte]))
        tr.finish()
        self.assertEqual(tr.build_final_response()["output_text"], text)

    def test_sse_newlines_survive_every_byte_split(self):
        for newline in ("\n", "\r", "\r\n"):
            payload = self.wire({"content": "hello"}, newline=newline) + self.wire({}, "stop", newline)
            for boundary in range(1, len(payload)):
                with self.subTest(newline=repr(newline), boundary=boundary):
                    tr = self.translator()
                    frames = tr.start() + tr.feed(payload[:boundary]) + tr.feed(payload[boundary:]) + tr.finish()
                    final = _event_payloads(frames)[-1]["response"]
                    self.assertEqual(final["status"], "completed")
                    self.assertEqual(final["output_text"], "hello")

    def test_allowed_tools_is_rejected_without_widening_access(self):
        for mode in ("auto", "required"):
            with self.subTest(mode=mode), self.assertRaises(rt.ResponsesTranslationError) as raised:
                rt.to_chat_completions({"input": "hi", "tools": [
                    {"type": "function", "name": "allowed"}, {"type": "function", "name": "excluded"}],
                    "tool_choice": {"type": "allowed_tools", "mode": mode,
                                    "tools": [{"type": "function", "name": "allowed"}]}})
            self.assertEqual(raised.exception.param, "tool_choice")
            self.assertEqual(raised.exception.code, "unsupported_operation")

    def test_unsupported_attachments_are_rejected_at_the_content_parameter(self):
        for part in ({"type": "input_file", "file_id": "file_test"},
                     {"type": "input_file", "file_data": "data:application/pdf;base64,AA==", "filename": "test.pdf"},
                     {"type": "input_file", "file_url": "https://example.test/test.pdf"},
                     {"type": "input_image", "file_id": "file_test"}):
            with self.subTest(part=part), self.assertRaises(rt.ResponsesTranslationError) as raised:
                rt.to_chat_completions({"input": [{"role": "user", "content": [
                    {"type": "input_text", "text": "describe"}, part]}]})
            self.assertEqual(raised.exception.param, "input[0].content[1]")
            self.assertEqual(raised.exception.code, "unsupported_operation" if part.get("file_id") else "files_not_accepted")

    def test_another_fault_beside_a_file_is_the_one_that_is_told(self):
        # files_not_accepted sends the request to a backup model, where the other fault would only fail again.
        asked = {"input": [{"role": "user", "content": [{"type": "input_file", "file_data": "data:application/pdf;base64,AA=="}]}]}
        with self.assertRaises(rt.ResponsesTranslationError) as raised:
            rt.to_chat_completions({**asked, "tool_choice": {"type": "function", "name": "look", "namespace": ""}})
        self.assertEqual(raised.exception.param, "tool_choice.namespace")
        with self.assertRaises(rt.ResponsesTranslationError) as raised:
            rt.to_chat_completions(asked)
        self.assertEqual(raised.exception.code, "files_not_accepted")

    def test_a_file_id_in_the_chat_spelling_stays_with_its_account(self):
        for kind in ("input_file", "file"):
            with self.subTest(kind=kind), self.assertRaises(rt.ResponsesTranslationError) as raised:
                rt.to_chat_completions({"input": [{"role": "user", "content": [
                    {"type": kind, "file": {"file_id": "file_test"}}]}]})
            self.assertEqual(raised.exception.code, "unsupported_operation")

    def test_a_file_in_the_chat_spelling_is_never_left_out_without_a_word(self):
        file = {"type": "file", "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,AA=="}}
        asked = {"role": "user", "content": [{"type": "input_text", "text": "read"}, file]}
        with self.assertRaises(rt.ResponsesTranslationError) as raised:
            rt.to_chat_completions({"input": [asked]})
        self.assertEqual((raised.exception.code, raised.exception.param), ("files_not_accepted", "input[0].content[1]"))
        messages = rt.to_chat_completions({"input": [asked, {"role": "user", "content": "and now?"}]})["messages"]
        self.assertEqual(messages[0]["content"], "read" + rt.UNREAD_FILE_MARK)

    def test_a_saved_turn_with_a_file_can_be_built_again(self):
        for file in ({"type": "file", "file": {"file_data": "data:application/pdf;base64,AA=="}},
                     {"type": "input_file", "file_data": "data:application/pdf;base64,AA=="}):
            with self.subTest(file=file):
                saved = [{"role": "user", "content": [{"type": "input_text", "text": "read"}, file]}]
                messages = rt.stored_chain_to_messages([{"request_json": {"input": saved}, "response_json": {"output": []}}])
                self.assertEqual(messages, [{"role": "user", "content": "read" + rt.UNREAD_FILE_MARK}])

    def test_another_fault_beside_a_file_keeps_its_own_code(self):
        file = {"role": "user", "content": [{"type": "input_file", "file_data": "data:application/pdf;base64,AA=="}]}
        with self.assertRaises(rt.ResponsesTranslationError) as raised:
            rt.to_chat_completions({"input": [{"type": "additional_tools", "tools": []}, file]})
        self.assertEqual(raised.exception.code, "unsupported_operation")

    def test_a_file_from_earlier_in_the_chat_becomes_a_mark(self):
        file = {"type": "input_file", "file_data": "data:application/pdf;base64,AA=="}
        items = [{"role": "user", "content": [{"type": "input_text", "text": "read"}, file]},
                 {"type": "function_call", "call_id": "c", "name": "f", "arguments": "{}"},
                 {"type": "function_call_output", "call_id": "c", "output": [file]},
                 {"role": "assistant", "content": "done"}, {"role": "user", "content": "and now?"}]
        messages = rt.to_chat_completions({"input": items})["messages"]
        self.assertEqual(messages[0]["content"], "read" + rt.UNREAD_FILE_MARK)
        self.assertIn(rt.UNREAD_FILE_MARK, messages[2]["content"])
        self.assertEqual(messages[-1]["content"], "and now?")
        self.assertEqual(items[0]["content"][1], file)

    def test_custom_tools_and_custom_outputs_map_to_chat(self):
        for tool_format in ({"type": "text"}, {"type": "grammar", "syntax": "lark", "definition": 'start: "hi"'}):
            with self.subTest(format=tool_format):
                cc = rt.to_chat_completions({"input": "hi", "tools": [
                    {"type": "custom", "name": "custom", "format": tool_format}]})
                fn = cc["tools"][0]["function"]
                self.assertEqual(fn["name"], "custom")
                self.assertEqual(fn["parameters"]["properties"], {"input": {"type": "string"}})
        cc = rt.to_chat_completions({"input": [{"type": "custom_tool_call_output", "call_id": "call_test", "output": "hi"}]})
        self.assertEqual(cc["messages"], [{"role": "tool", "tool_call_id": "call_test", "content": "hi"}])

    def test_buffered_refusal_is_response_content(self):
        out = rt.from_chat_completions({"choices": [{"message": {"content": None, "refusal": "Cannot help."},
                                                     "finish_reason": "stop"}]},
                                      response_id="resp_test", created_at=123, original_request={})
        self.assertEqual(out["output"][0]["content"], [{"type": "refusal", "refusal": "Cannot help."}])
        self.assertEqual(out["output_text"], "")

    def test_stream_refusal_content_indexes_and_lifecycle(self):
        for text_first in (False, True):
            with self.subTest(text_first=text_first):
                tr = self.translator()
                frames = tr.start()
                if text_first:
                    frames += tr.feed(self.wire({"content": "Intro."}))
                frames += tr.feed(self.wire({"refusal": "Cannot "}))
                frames += tr.feed(self.wire({"refusal": "help."}, "stop")) + tr.finish()
                payloads = _event_payloads(frames)
                deltas = [p for p in payloads if p["type"] == "response.refusal.delta"]
                self.assertEqual("".join(p["delta"] for p in deltas), "Cannot help.")
                self.assertEqual([p["content_index"] for p in deltas], [int(text_first)] * 2)
                done = next(p for p in payloads if p["type"] == "response.refusal.done")
                self.assertEqual(done["refusal"], "Cannot help.")
                content = payloads[-1]["response"]["output"][0]["content"]
                self.assertEqual(content[int(text_first)], {"type": "refusal", "refusal": "Cannot help."})

    def test_input_item_ids_are_stable_across_reads(self):
        request = {"input": [{"role": "user", "content": "one"}, {"role": "user", "content": "two"}]}
        self.assertEqual(rt.input_items_from_request(request), rt.input_items_from_request(request))

    def test_tools_and_json_schema_map_to_chat_completions_shape(self) -> None:
        out = rt.to_chat_completions(
            {
                "model": "local",
                "input": "extract weather",
                "tools": [
                    {
                        "type": "function",
                        "name": "get_weather",
                        "description": "Fetch weather",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                        "strict": True,
                    }
                ],
                "tool_choice": {"type": "function", "name": "get_weather"},
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "weather_answer",
                        "schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
                        "strict": True,
                    }
                },
            }
        )

        self.assertEqual(
            out["tools"],
            [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Fetch weather",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                        "strict": True,
                    },
                }
            ],
        )
        self.assertEqual(out["tool_choice"], {"type": "function", "function": {"name": "get_weather"}})
        self.assertEqual(out["response_format"]["type"], "json_schema")
        self.assertEqual(out["response_format"]["json_schema"]["name"], "weather_answer")
        self.assertTrue(out["response_format"]["json_schema"]["strict"])

    def test_function_call_output_shape_from_chat_response(self) -> None:
        out = rt.from_chat_completions(
            {
                "model": "local",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_123",
                                    "type": "function",
                                    "function": {"name": "lookup", "arguments": "{\"q\":\"x\"}"},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            },
            response_id="resp_test",
            created_at=123,
            original_request={"model": "local", "input": "x"},
        )

        self.assertEqual(out["output_text"], "")
        self.assertEqual(out["output"][0]["type"], "function_call")
        self.assertEqual(out["output"][0]["call_id"], "call_123")
        self.assertEqual(out["output"][0]["name"], "lookup")
        self.assertEqual(out["output"][0]["arguments"], "{\"q\":\"x\"}")

    def test_streaming_text_event_sequence_and_final_response(self) -> None:
        tr = rt.StreamTranslator(
            response_id="resp_stream",
            created_at=123,
            original_request={"model": "local", "input": "hi", "stream": True},
        )
        frames = tr.start()
        frames.extend(
            tr.feed(
                b'data: {"id":"chatcmpl","model":"local","choices":[{"index":0,"delta":{"content":"he"}}]}\n\n'
                b'data: {"id":"chatcmpl","model":"local","choices":[{"index":0,"delta":{"content":"llo"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}\n\n'
                b"data: [DONE]\n\n"
            )
        )
        frames.extend(tr.finish())

        self.assertEqual(
            _event_names(frames),
            [
                "response.created",
                "response.in_progress",
                "response.output_item.added",
                "response.content_part.added",
                "response.output_text.delta",
                "response.output_text.delta",
                "response.output_text.done",
                "response.content_part.done",
                "response.output_item.done",
                "response.completed",
            ],
        )
        self.assertEqual([p["sequence_number"] for p in _event_payloads(frames)], list(range(1, 11)))
        self.assertEqual(_event_payloads(frames)[-1]["response"]["output_text"], "hello")

    def test_previous_response_chain_replays_input_assistant_call_and_tool_output(self) -> None:
        messages = rt.stored_chain_to_messages(
            [
                {
                    "request_json": {"input": "what should I call?"},
                    "response_json": {
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_lookup",
                                "name": "lookup",
                                "arguments": "{\"q\":\"abc\"}",
                            }
                        ]
                    },
                },
                {
                    "request_json": {
                        "input": [
                            {
                                "type": "function_call_output",
                                "call_id": "call_lookup",
                                "output": {"answer": 42},
                            }
                        ]
                    },
                    "response_json": {
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "The answer is 42."}],
                            }
                        ]
                    },
                },
            ]
        )

        self.assertEqual(messages[0], {"role": "user", "content": "what should I call?"})
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["tool_calls"][0]["id"], "call_lookup")
        self.assertEqual(messages[2], {"role": "tool", "tool_call_id": "call_lookup", "content": "{\"answer\": 42}"})
        self.assertEqual(messages[3], {"role": "assistant", "content": "The answer is 42."})

    def test_the_calls_of_one_turn_are_one_assistant_message(self) -> None:
        def call(name):
            return {"type": "function_call", "call_id": f"call_{name}", "name": name, "arguments": "{}"}

        def result(name):
            return {"type": "function_call_output", "call_id": f"call_{name}", "output": name}

        def shape(messages):
            return [[c["id"] for c in m["tool_calls"]] if m.get("tool_calls") else m.get("tool_call_id", m["role"])
                    for m in messages]

        expected = ["user", ["call_a", "call_b"], "call_a", "call_b", ["call_c"], "call_c"]
        tail = [result("a"), result("b"), call("c"), result("c")]
        sent = rt.to_chat_completions({"input": [{"role": "user", "content": "go"}, call("a"), call("b"), *tail]})
        self.assertEqual(shape(sent["messages"]), expected)

        # The same when the calls come from the saved turn before.
        prior = rt.stored_chain_to_messages([{"request_json": {"input": "go"}, "response_json": {"output": [call("a"), call("b")]}}])
        sent = rt.to_chat_completions({"input": tail}, prior_messages=prior)
        self.assertEqual(shape(sent["messages"]), expected)

    def test_text_between_the_calls_of_one_turn_goes_in_front_of_them(self) -> None:
        def call(name):
            return {"type": "function_call", "call_id": f"call_{name}", "name": name, "arguments": "{}"}

        def result(name):
            return {"type": "function_call_output", "call_id": f"call_{name}", "output": name}

        def text(words):
            return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": words}]}

        turn = [call("a"), text("Now b."), call("b"), text("Both asked.")]
        tail = [result("a"), result("b"), text("Then c."), call("c"), result("c"), text("Done."), {"role": "user", "content": "more"}]
        body = {"input": [{"role": "user", "content": "go"}, *turn, *tail]}
        sent = rt.to_chat_completions(body)["messages"]

        self.assertEqual([m["role"] for m in sent],
                         ["user", "assistant", "tool", "tool", "assistant", "assistant", "tool", "assistant", "user"])
        self.assertEqual([c["id"] for c in sent[1]["tool_calls"]], ["call_a", "call_b"])
        self.assertEqual(sent[1]["content"], "Now b.\n\nBoth asked.")
        # Never across a result: the next step keeps its own words and its own call.
        self.assertEqual(sent[4], {"role": "assistant", "content": "Then c."})
        self.assertEqual([c["id"] for c in sent[5]["tool_calls"]], ["call_c"])
        self.assertIsNone(sent[5]["content"])
        self.assertEqual(sent[7]["content"], "Done.")

        # The same bytes each time, and from the saved turn before, or a provider's prompt cache is lost.
        prior = rt.stored_chain_to_messages([{"request_json": {"input": "go"}, "response_json": {"output": turn}}])
        for again in (rt.to_chat_completions(body), rt.to_chat_completions({"input": tail}, prior_messages=prior)):
            self.assertEqual(json.dumps(again["messages"]), json.dumps(sent))

    def test_multimodal_input_image_maps_to_chat_content_parts(self) -> None:
        out = rt.to_chat_completions(
            {
                "model": "vision-local",
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "describe"},
                            {
                                "type": "input_image",
                                "image_url": "data:image/png;base64,aGVsbG8=",
                                "detail": "low",
                            },
                        ],
                    }
                ],
            }
        )

        self.assertEqual(
            out["messages"],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,aGVsbG8=",
                                "detail": "low",
                            },
                        },
                    ],
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
