import unittest

from gateway.protocols.ollama import (
    OllamaStreamTranslator, canonical_response_to_chat, canonical_response_to_generate,
)


class LeadingTagPresentationTest(unittest.TestCase):
    def test_leading_tag_is_not_visible_answer_text(self):
        cases = [
            (["<th", "ink>fixture omitted</th", "ink>\n", "\nvisible\n", "\nanswer"], "visible\n\nanswer", "fixture omitted"),
            (["<think>fixture omitted"], "", "fixture omitted"),
            (["<think>\n</think>answer"], "answer", ""),
            (["</think>literal"], "</think>literal", ""),
            (["literal ", "<think>example</think>"], "literal <think>example</think>", ""),
            (["<thi"], "<thi", ""),
        ]
        for endpoint, whole in (("chat", canonical_response_to_chat),
                                ("generate", canonical_response_to_generate)):
            for thinking in (False, True):
                for chunks, expected, thought in cases:
                    with self.subTest(endpoint=endpoint, thinking=thinking, expected=expected):
                        stream = OllamaStreamTranslator(endpoint=endpoint, thinking=thinking)
                        frames = []
                        for chunk in chunks:
                            frames.extend(stream.feed({"choices": [{"delta": {"content": chunk}}]}))
                        frames.extend(stream.finish())
                        response = whole({"choices": [{"message": {"content": "".join(chunks)},
                                                       "finish_reason": "length"}]}, thinking=thinking)
                        def fields(frame):
                            return frame["message"] if endpoint == "chat" else frame
                        key = "content" if endpoint == "chat" else "response"
                        with self.subTest(path="stream"):
                            self.assertEqual("".join(fields(f)[key] for f in frames), expected)
                            self.assertEqual([fields(f)["thinking"] for f in frames if "thinking" in fields(f)],
                                             [thought] if thinking and thought else [])
                        with self.subTest(path="whole"):
                            self.assertEqual(fields(response)[key], expected)
                            self.assertEqual(fields(response).get("thinking", ""), thought if thinking else "")

    def test_explicit_public_field_keeps_existing_opt_in(self):
        for thinking in (False, True):
            stream = OllamaStreamTranslator(endpoint="chat", thinking=thinking)
            delta = {"content": "visible answer", "reasoning_content": "fixture public annotation"}
            frames = stream.feed({"choices": [{"delta": delta}]}) + stream.finish()
            whole = canonical_response_to_chat({"choices": [{"message": delta}]}, thinking=thinking)
            expected = "fixture public annotation" if thinking else ""
            self.assertEqual("".join(f["message"].get("thinking", "") for f in frames), expected)
            self.assertEqual(whole["message"].get("thinking", ""), expected)
            self.assertEqual("".join(f["message"]["content"] for f in frames), "visible answer")


if __name__ == "__main__":
    unittest.main()
