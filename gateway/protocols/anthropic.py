"""Anthropic Messages <-> canonical chat-completions translator.

This module is intentionally pure. It does not import FastAPI, httpx, or
``proxy.py``. It exposes:

* :func:`messages_request_to_canonical` — turn an Anthropic ``/v1/messages``
  request body into an OpenAI chat-completions-shaped canonical request.
* :func:`canonical_response_to_messages` — turn an OpenAI chat-completions
  response into an Anthropic Messages response.
* :func:`unsupported_feature_error` — Anthropic SDK-shaped error envelope.
* :func:`invalid_request_error` — Anthropic SDK-shaped validation error.

The canonical request shape is the subset of OpenAI chat-completions that
the gateway already speaks internally::

    {
      "model": str,
      "messages": [{"role": str, "content": str | list[block]}, ...],
      "max_tokens": int | None,
      "temperature": float | None,
      "top_p": float | None,
      "stop": list[str] | None,
      "stream": bool,
      "reasoning_effort": "minimal",
      "tools": list[...] | None,
      "tool_choice": ... | None,
      "metadata": dict | None,
    }

Conservative posture for unsupported features:

* Anthropic image content blocks are translated into OpenAI-compatible
  multimodal chat content blocks and routed by the normal chat path.
* Tool use is translated structurally; we do not invent shapes the
  underlying chat-completions backend does not accept.
* Anthropic-only knobs (``top_k``, ``thinking`` blocks, ``cache_control``)
  are recorded as ignored fields and surfaced via
  :func:`unsupported_feature_error` when the caller asked for them
  explicitly.
"""

from __future__ import annotations

import json
import time
import uuid
from math import ceil
from typing import Any, Iterable, Mapping

from gateway import frontend_loss
from gateway.reasoning_efforts import EFFORTS, client_effort, effort_for_budget
from gateway.transforms import LeadingThinkSplitter, begins_leaked_reasoning

ANTHROPIC_DEFAULT_STOP_REASON = "end_turn"
_TOOL_USE_STOP_REASON = "tool_use"
_MAX_TOKENS_STOP_REASON = "max_tokens"
_STOP_SEQUENCE_STOP_REASON = "stop_sequence"
_UNFINISHED_REASONING = (
    "The model stopped before it finished its private reasoning, so there is no answer. Try again."
)

_UNSUPPORTED_BLOCK_TYPES = frozenset({"document"})
# Prior-turn reasoning that clients echo back. Local models cannot use a
# signed thinking block, so the translator drops it.
_DROPPED_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


class AnthropicTranslationError(ValueError):
    """Raised when an Anthropic request cannot be translated.

    Carries an ``error_body`` mapping shaped like the Anthropic SDK's
    error envelope so the calling route can pass it straight back to the
    client without extra wrapping.
    """

    def __init__(
        self,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        http_status: int = 400,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.http_status = http_status

    @property
    def error_body(self) -> dict[str, Any]:
        return {
            "type": "error",
            "error": {"type": self.error_type, "message": str(self)},
        }


def unsupported_feature_error(
    feature: str, *, detail: str | None = None
) -> dict[str, Any]:
    """SDK-shaped Anthropic error envelope for an unsupported feature.

    The Anthropic SDK validates errors against a small enum of types;
    ``invalid_request_error`` is the safest mapping for "we don't support
    this".
    """
    message = f"Unsupported Anthropic feature: {feature}"
    if detail:
        message = f"{message}: {detail}"
    return {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": message},
    }


def invalid_request_error(message: str) -> dict[str, Any]:
    return {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": message},
    }


def thinking_requested(body: Any) -> bool:
    """True when the caller asked for visible ``thinking`` blocks.

    ``display: "omitted"`` (sent by Claude Code) asks the model to think but
    not return the text, so no thinking block is produced.
    """
    thinking = body.get("thinking") if isinstance(body, dict) else None
    return (
        isinstance(thinking, dict)
        and thinking.get("type") in ("enabled", "adaptive")
        and thinking.get("display") != "omitted"
    )


def thinking_off(body: dict[str, Any]) -> bool:
    """True when the caller named no thinking or turned it off, so the translated effort is only the word for "off"."""
    thinking = body.get("thinking")
    return not isinstance(thinking, dict) or thinking.get("type") == "disabled"


def _reasoning_effort_for_thinking(
    thinking: Any, output_config: Any = None, reasoning: Mapping[str, Any] | None = None,
) -> str:
    """Map the Anthropic ``thinking`` parameter to a chat ``reasoning_effort``, by the owner's ``reasoning`` section."""
    if thinking is None:
        return client_effort("thinking_off", reasoning)
    if not isinstance(thinking, dict):
        raise AnthropicTranslationError("'thinking' must be an object")
    kind = thinking.get("type")
    if kind == "disabled":
        return client_effort("thinking_off", reasoning)
    if kind == "adaptive":
        if not isinstance(output_config, dict) or "effort" not in output_config:
            return client_effort("adaptive", reasoning)
        effort = output_config["effort"]
        if effort == "max":
            return client_effort("max", reasoning)
        if effort not in EFFORTS:
            raise AnthropicTranslationError("'output_config.effort' must name a supported effort")
        return effort
    if kind == "enabled":
        budget = thinking.get("budget_tokens")
        if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
            raise AnthropicTranslationError(
                "'thinking.budget_tokens' must be a positive integer when "
                "thinking is enabled"
            )
        return effort_for_budget(budget, reasoning)
    raise AnthropicTranslationError(
        "'thinking.type' must be 'enabled', 'disabled' or 'adaptive'"
    )


# 1,600 tokens at the four chars per token below.
_IMAGE_CHARS = 1600 * 4
# A PDF page costs about what an image does. Its pages are not counted here: this much base64 stands for one.
_PDF_PAGE_CHARS = 70_000


def estimate_count_tokens(body: dict[str, Any]) -> dict[str, Any]:
    """Return an Anthropic-shaped best-effort token count for a Messages body."""
    canonical = messages_request_to_canonical(
        {**body, "max_tokens": body.get("max_tokens") or 1}
    )
    total_chars = 0
    for message in canonical.get("messages") or []:
        if not isinstance(message, dict):
            continue
        total_chars += len(str(message.get("role") or ""))
        content = message.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            # An image costs what Anthropic bills for it (width*height/750, at most about 1,600 tokens once the
            # API resizes it), not the length of its base64 data.
            images = [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]
            files = [p for p in content if isinstance(p, dict) and p.get("type") == "file"]
            rest = [p for p in content if not (isinstance(p, dict) and p.get("type") in ("image_url", "file"))]
            total_chars += _IMAGE_CHARS * len(images)
            total_chars += sum(_IMAGE_CHARS * max(1, len(p["file"].get("file_data", "")) // _PDF_PAGE_CHARS) for p in files)
            total_chars += len(json.dumps(rest, separators=(",", ":"), sort_keys=True))
        else:
            total_chars += len(
                json.dumps(content, separators=(",", ":"), sort_keys=True)
            )
        # tool_use blocks become tool_calls; their arguments are prompt tokens on the next turn.
        tool_calls = message.get("tool_calls")
        if tool_calls:
            total_chars += len(
                json.dumps(tool_calls, separators=(",", ":"), sort_keys=True)
            )

    tools = canonical.get("tools")
    if tools:
        total_chars += len(json.dumps(tools, separators=(",", ":"), sort_keys=True))

    # Four chars/token is a conservative, tokenizer-free approximation commonly
    # used for English text. Keep a non-empty request at one token.
    return {"input_tokens": max(1, ceil(total_chars / 4))}


def messages_request_to_canonical(
    body: dict[str, Any], *, reasoning: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate an Anthropic Messages request to the canonical shape.

    ``reasoning`` is the owner's reasoning section; without it the release's values apply.

    Raises :class:`AnthropicTranslationError` for malformed inputs or for
    features we deliberately refuse to fake.
    """
    if not isinstance(body, dict):
        raise AnthropicTranslationError("request body must be a JSON object")

    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise AnthropicTranslationError("'model' is required")

    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise AnthropicTranslationError("'messages' must be a non-empty list")

    max_tokens = body.get("max_tokens")
    if max_tokens is None:
        raise AnthropicTranslationError(
            "'max_tokens' is required by the Anthropic Messages API"
        )
    if not isinstance(max_tokens, int) or max_tokens <= 0:
        raise AnthropicTranslationError(
            "'max_tokens' must be a positive integer"
        )
    reasoning_effort = _reasoning_effort_for_thinking(
        body.get("thinking"), body.get("output_config"), reasoning
    )

    canonical_messages: list[dict[str, Any]] = []

    system_parts: list[str] = []
    system = body.get("system")
    if isinstance(system, str) and system:
        system_parts.append(system)
    elif isinstance(system, list):
        merged = _flatten_text_blocks(system, where="system")
        if merged:
            system_parts.append(merged)

    for index, msg in enumerate(raw_messages):
        if isinstance(msg, dict) and msg.get("role") == "system":
            # Current Claude Code sends system-role entries inside ``messages``.
            # Chat templates only allow a system message first, so they join
            # the system prompt.
            content = msg.get("content")
            text = (
                content
                if isinstance(content, str)
                else _flatten_text_blocks(content, where=f"messages[{index}].content")
                if isinstance(content, list)
                else ""
            )
            if text:
                system_parts.append(text)
            continue
        canonical_messages.extend(_translate_message(msg, index=index))
    if system_parts:
        canonical_messages.insert(
            0, {"role": "system", "content": "\n\n".join(system_parts)}
        )
    if not any(m["role"] != "system" for m in canonical_messages):
        raise AnthropicTranslationError("'messages' needs at least one user message")

    canonical: dict[str, Any] = {
        "model": model,
        "messages": canonical_messages,
        "max_tokens": max_tokens,
        "stream": bool(body.get("stream", False)),
        # Anthropic Messages does not expose local chain-of-thought unless the
        # caller enables ``thinking``. Otherwise ask the gateway chat path to
        # suppress local reasoning-model chatter.
        "reasoning_effort": reasoning_effort,
    }

    if canonical["stream"]:
        # Ask for the usage chunk so message_delta can report token counts.
        canonical["stream_options"] = {"include_usage": True}
    if "temperature" in body:
        canonical["temperature"] = body["temperature"]
    if "top_p" in body:
        canonical["top_p"] = body["top_p"]
    if isinstance(body.get("top_k"), int) and not isinstance(body["top_k"], bool):
        canonical["top_k"] = body["top_k"]
    stop_sequences = body.get("stop_sequences")
    if isinstance(stop_sequences, list) and stop_sequences:
        canonical["stop"] = list(stop_sequences)

    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        canonical["tools"] = [_translate_tool_decl(t) for t in tools]

    tool_choice = body.get("tool_choice")
    if tool_choice is not None:
        canonical["tool_choice"] = _translate_tool_choice(tool_choice)
        if (
            isinstance(tool_choice, dict)
            and tool_choice.get("disable_parallel_tool_use") is True
        ):
            canonical["parallel_tool_calls"] = False

    metadata = body.get("metadata")
    if isinstance(metadata, dict) and metadata:
        # Anthropic only documents `user_id` here today. Carry through only
        # the safe subset; do NOT echo raw prompt content into metadata.
        user_id = metadata.get("user_id")
        if isinstance(user_id, str) and user_id:
            canonical["user"] = user_id

    output_config = body.get("output_config")
    if isinstance(output_config, dict) and output_config.get("format") is not None:
        fmt = output_config["format"]
        if not isinstance(fmt, dict):
            raise AnthropicTranslationError("'output_config.format' must be an object")
        if fmt.get("type") != "json_schema":
            raise AnthropicTranslationError("'output_config.format.type' must be 'json_schema'")
        schema = fmt.get("schema")
        if not isinstance(schema, dict):
            raise AnthropicTranslationError("'output_config.format.schema' must be an object")
        canonical["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "output_format", "schema": schema, "strict": True},
        }

    return canonical


def _messages_usage(
    usage: dict[str, Any], *, include_missing_prompt: bool
) -> dict[str, int]:
    # Key order is part of the wire bytes that response snapshots pin: a reply puts input first, the stream's final
    # message_delta puts output first.
    output = int(usage.get("completion_tokens") or 0)
    prompt = usage.get("prompt_tokens")
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    cached_count = cached if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0 else None
    creation = details.get("cache_creation_tokens") if isinstance(details, dict) else None
    creation_count = creation if type(creation) is int and creation >= 0 else None
    result: dict[str, int] = {} if include_missing_prompt else {"output_tokens": output}
    if cached_count is not None or creation_count is not None:
        result["input_tokens"] = max(0, int(prompt or 0) - (cached_count or 0) - (creation_count or 0))
    elif prompt is not None or include_missing_prompt:
        result["input_tokens"] = int(prompt or 0)
    if include_missing_prompt:
        result["output_tokens"] = output
    if cached_count is not None:
        result["cache_read_input_tokens"] = cached_count
    if cached_count is not None or creation_count is not None:
        result["cache_creation_input_tokens"] = creation_count or 0
    return result


def canonical_response_to_messages(
    canonical: dict[str, Any],
    *,
    request_model: str | None = None,
    thinking: bool = False,
) -> dict[str, Any]:
    """Translate an OpenAI chat-completions response to Anthropic Messages.

    ``canonical`` is expected to follow the OpenAI chat-completions
    response envelope. Missing optional fields are tolerated; missing
    required fields produce a best-effort response with empty content.
    ``thinking`` is true when the caller enabled extended thinking; local
    reasoning is then returned as a ``thinking`` block. Otherwise it is not
    shown to the caller.
    """
    if not isinstance(canonical, dict):
        raise AnthropicTranslationError(
            "canonical response must be a JSON object",
            error_type="api_error",
            http_status=502,
        )

    choices = canonical.get("choices") or []
    first = choices[0] if choices else {}
    message = first.get("message") or {}
    finish_reason = first.get("finish_reason")

    content_blocks: list[dict[str, Any]] = []
    reasoning = message.get("reasoning_content")
    if thinking and isinstance(reasoning, str) and reasoning.strip():
        content_blocks.append(
            {"type": "thinking", "thinking": reasoning, "signature": ""}
        )
    splitter = LeadingThinkSplitter()
    content = message.get("content")
    text = splitter.feed(content) + splitter.finish() if isinstance(content, str) else None
    if splitter.opened:
        text = text.lstrip()  # the empty lines after a think block are not part of the answer
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal:
        text = (text or "") + refusal
    if (
        not text
        and not splitter.opened
        and not thinking
        and not message.get("tool_calls")
        and isinstance(reasoning, str)
        and finish_reason in (None, "stop")
    ):
        # Some local backends put the whole answer in reasoning_content. Use
        # it only when the model finished on its own; a length stop means the
        # reasoning was cut off and is not an answer.
        text = _visible_text_from_local_reasoning(reasoning)
    if thinking and splitter.reasoning.strip():
        # Reasoning in tags before the answer is thinking too, closed or not.
        content_blocks.append(
            {"type": "thinking", "thinking": splitter.reasoning.strip(), "signature": ""}
        )
    elif splitter.unclosed and finish_reason in (None, "stop") and not text and not message.get("tool_calls"):
        # The answer is reasoning that never closed. A cut-off reply says so
        # in stop_reason; a reply the model ended itself must not look like an
        # empty success.
        raise AnthropicTranslationError(
            _UNFINISHED_REASONING, error_type="api_error", http_status=502
        )
    if isinstance(text, str) and text:
        content_blocks.append({"type": "text", "text": text})

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for call in tool_calls:
            block = _translate_tool_call_to_block(call)
            if block is not None:
                content_blocks.append(block)

    stop_reason = _finish_reason_to_stop_reason(finish_reason, content_blocks)

    anthropic_usage = _messages_usage(
        canonical.get("usage") or {}, include_missing_prompt=True
    )

    response_id = canonical.get("id") or f"msg_{uuid.uuid4().hex}"
    if not str(response_id).startswith("msg_"):
        response_id = f"msg_{response_id}"

    return {
        "id": response_id,
        "type": "message",
        "role": "assistant",
        "model": canonical.get("model") or request_model or "",
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": anthropic_usage,
    }


def canonical_stream_to_messages_sse(
    canonical_stream: Iterable[Any],
    *,
    request_model: str | None = None,
    thinking: bool = False,
) -> list[str]:
    """Translate OpenAI chat-completions stream chunks to Anthropic SSE frames.

    Accepts either decoded ``chat.completion.chunk`` dictionaries or raw
    OpenAI SSE ``data: ...`` lines. Transport code can pass each upstream
    event through this pure helper without depending on FastAPI/httpx.
    """

    translator = MessagesStreamTranslator(
        request_model=request_model, thinking=thinking
    )
    frames: list[str] = []

    for raw_event in canonical_stream:
        frames.extend(translator.feed(raw_event))
    frames.extend(translator.finish())

    return frames


class MessagesStreamTranslator:
    """Stateful OpenAI chat stream -> Anthropic Messages SSE translator.

    Transport code feeds decoded OpenAI chat-completions chunks (or raw
    ``data: ...`` lines) as they arrive and yields the returned frames
    immediately. It calls ``finish()`` once the upstream stream ends. The
    closing frames wait for ``finish()`` so that the usage chunk, which
    OpenAI-style streams send after the finish chunk, reaches ``message_delta``.
    ``finish()`` is idempotent.
    """

    def __init__(
        self, *, request_model: str | None = None, thinking: bool = False
    ) -> None:
        self.response_id: str | None = None
        self.model = request_model or ""
        self.thinking = thinking
        self.finished = False
        self._splitter = LeadingThinkSplitter()
        self._tagged_shown = False
        self._answer_begun = False
        self._next_index = 0
        self._open_kind: str | None = None
        # Anthropic tool blocks must be contiguous (start, deltas, stop). The
        # first tool call streams live; a later call that starts while it is
        # open is buffered whole and sent after it, so arguments that arrive
        # interleaved by upstream index stay with their own call.
        self._live_tool_key: Any = None
        self._pending_tools: dict[Any, dict[str, Any]] = {}
        self._sent_tool_keys: set[Any] = set()
        self._emitted_text = False
        self._emitted_tool = False
        self._reasoning_buffer: list[str] = []
        # Hold text and thinking just after the tools already seen.
        self._held: dict[int, list[tuple[str, str]]] = {}
        self._finish_reason: Any = None
        self._usage: dict[str, Any] = {}

    # -- frame helpers -----------------------------------------------------

    def _message_start(self) -> str:
        return _anthropic_sse_frame(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": self.response_id,
                    "type": "message",
                    "role": "assistant",
                    "model": self.model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        )

    def _close_block(self) -> list[str]:
        if self._open_kind is None:
            return []
        if self._open_kind == "tool_use":
            self._sent_tool_keys.add(self._live_tool_key)
            self._live_tool_key = None
        frames: list[str] = []
        index = self._next_index - 1
        if self._open_kind == "thinking":
            frames.append(
                _anthropic_sse_frame(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "signature_delta", "signature": ""},
                    },
                )
            )
        frames.append(
            _anthropic_sse_frame(
                "content_block_stop",
                {"type": "content_block_stop", "index": index},
            )
        )
        self._open_kind = None
        return frames

    def _hold(self, kind: str, content: str) -> None:
        self._held.setdefault(len(self._pending_tools), []).append((kind, content))

    def _held_frames(self, pieces: list[tuple[str, str]]) -> list[str]:
        frames: list[str] = []
        for kind, content in pieces:
            frames.extend(
                self._thinking_frames(content)
                if kind == "thinking"
                else self._text_frames(content)
            )
        return frames

    def _close_and_flush_tools(self) -> list[str]:
        frames = self._close_block()
        # Detach the queues before opening held content, which closes blocks too.
        pending_tools, self._pending_tools = self._pending_tools, {}
        held, self._held = self._held, {}
        for position, (key, pending) in enumerate(pending_tools.items()):
            frames.extend(self._held_frames(held.get(position, [])))
            frames.extend(self._open_block("tool_use", pending["block"]))
            if pending["arguments"]:
                frames.append(
                    self._delta(
                        {
                            "type": "input_json_delta",
                            "partial_json": "".join(pending["arguments"]),
                        }
                    )
                )
            self._live_tool_key = key
            frames.extend(self._close_block())
        frames.extend(self._held_frames(held.get(len(pending_tools), [])))
        frames.extend(self._close_block())
        return frames

    def _open_block(self, kind: str, block: dict[str, Any]) -> list[str]:
        frames = (
            self._close_block() if kind == "tool_use" else self._close_and_flush_tools()
        )
        frames.append(
            _anthropic_sse_frame(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": self._next_index,
                    "content_block": block,
                },
            )
        )
        self._next_index += 1
        self._open_kind = kind
        return frames

    def _delta(self, delta: dict[str, Any]) -> str:
        return _anthropic_sse_frame(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": self._next_index - 1,
                "delta": delta,
            },
        )

    def _text_frames(self, text: str) -> list[str]:
        frames: list[str] = []
        if self._open_kind != "text":
            frames.extend(self._open_block("text", {"type": "text", "text": ""}))
        frames.append(self._delta({"type": "text_delta", "text": text}))
        self._emitted_text = True
        return frames

    def _thinking_frames(self, reasoning: str) -> list[str]:
        frames: list[str] = []
        if self._open_kind != "thinking":
            frames.extend(
                self._open_block(
                    "thinking", {"type": "thinking", "thinking": "", "signature": ""}
                )
            )
        frames.append(self._delta({"type": "thinking_delta", "thinking": reasoning}))
        return frames

    def _tagged_thinking_frames(self) -> list[str]:
        """The reasoning that stood in tags before the answer, once and whole, for a caller who asked for thinking."""
        reasoning = self._splitter.reasoning.strip()
        if self._tagged_shown or not self.thinking or not reasoning:
            return []
        self._tagged_shown = True
        if self._open_kind == "tool_use":
            self._hold("thinking", reasoning)
            return []
        return self._thinking_frames(reasoning)

    # -- upstream chunks ---------------------------------------------------

    def feed(self, raw_event: Any) -> list[str]:
        if self.finished:
            return []

        chunk = _coerce_openai_stream_chunk(raw_event)
        if chunk is None:
            return []

        frames: list[str] = []
        if self.response_id is None:
            self.response_id = _messages_response_id(chunk.get("id"))
            self.model = chunk.get("model") or self.model
            frames.append(self._message_start())

        if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
            # An adapter may send prompt and completion counts in separate chunks; keep both.
            self._usage = {**self._usage, **chunk["usage"]}

        choices = chunk.get("choices") or []
        first = choices[0] if choices else {}
        delta = first.get("delta") or {}

        # Opening a text or thinking block would stop the open tool blocks, and
        # an upstream may still send their arguments; hold it until they stop.
        holding = self._open_kind == "tool_use"
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            if not self.thinking:
                self._reasoning_buffer.append(reasoning)
            elif holding:
                self._hold("thinking", reasoning)
            else:
                frames.extend(self._thinking_frames(reasoning))

        content = delta.get("content")
        text = self._splitter.feed(content) if isinstance(content, str) else ""
        if self._splitter.opened and not self._splitter.unclosed:
            frames.extend(self._tagged_thinking_frames())
            if not self._answer_begun:
                text = text.lstrip()  # the empty lines after a think block are not part of the answer
        self._answer_begun = self._answer_begun or bool(text)
        refusal = delta.get("refusal")
        if isinstance(refusal, str) and refusal:
            text += self._splitter.finish() + refusal
        if text:
            if holding:
                self._hold("text", text)
            else:
                frames.extend(self._text_frames(text))

        tool_calls = delta.get("tool_calls")
        if isinstance(tool_calls, list):
            for call in tool_calls:
                frames.extend(self._tool_call_frames(call))

        if first.get("finish_reason") is not None:
            self._finish_reason = first["finish_reason"]
        return frames

    def _tool_call_frames(self, call: Any) -> list[str]:
        if not isinstance(call, dict):
            return []
        key = call.get("index", 0)
        fn = call.get("function") or {}
        arguments = fn.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, separators=(",", ":"))
        if not isinstance(arguments, str):
            arguments = ""
        frames: list[str] = []
        if key in self._sent_tool_keys:
            # The block already stopped and an Anthropic block cannot reopen.
            # Only an upstream that resumes a call after later content does this.
            return []
        if key in self._pending_tools:
            pending = self._pending_tools[key]
            # A buffered call is not sent yet, so an id or name on a later fragment still counts.
            if call.get("id") and pending["synthetic_id"]:
                pending["block"]["id"] = call["id"]
                pending["synthetic_id"] = False
            if fn.get("name") and not pending["block"]["name"]:
                pending["block"]["name"] = fn["name"]
            if arguments:
                pending["arguments"].append(arguments)
            return []
        if key != self._live_tool_key:
            block = {
                "type": "tool_use",
                "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:16]}",
                "name": fn.get("name") or "",
                "input": {},
            }
            self._emitted_tool = True
            if self._open_kind == "tool_use":
                self._pending_tools[key] = {
                    "block": block,
                    "synthetic_id": not call.get("id"),
                    "arguments": [arguments] if arguments else [],
                }
                return []
            frames.extend(self._close_and_flush_tools())
            frames.extend(self._open_block("tool_use", block))
            self._live_tool_key = key
        if arguments:
            frames.append(
                self._delta({"type": "input_json_delta", "partial_json": arguments})
            )
        return frames

    def finish(self, *, finish_reason: Any = None) -> list[str]:
        if self.finished:
            return []
        self.finished = True
        if finish_reason is not None:
            self._finish_reason = finish_reason
        frames: list[str] = []
        if self.response_id is None:
            self.response_id = _messages_response_id(None)
            frames.append(self._message_start())

        # An upstream EOF without its terminal reason does not confirm that
        # streamed tool arguments are complete. Do not publish a clean stop.
        if self._emitted_tool and self._finish_reason is None:
            error = {"type": "api_error", "message": "The upstream stream ended before confirming the tool call."}
            frames.append(_anthropic_sse_frame("error", {"type": "error", "error": error}))
            return frames

        held = self._splitter.finish()
        if held:
            if self._open_kind == "tool_use":
                self._hold("text", held)
            else:
                frames.extend(self._text_frames(held))
        if self._splitter.unclosed:
            # Same rule as the non-streaming path.
            if self.thinking and self._splitter.reasoning.strip():
                frames.extend(self._tagged_thinking_frames())
            elif self._finish_reason in (None, "stop") and not self._emitted_tool and not self._emitted_text:
                error = {"type": "api_error", "message": _UNFINISHED_REASONING}
                frames.append(_anthropic_sse_frame("error", {"type": "error", "error": error}))
                return frames

        if (
            self._reasoning_buffer
            and not self._splitter.opened
            and not self._emitted_text
            and not self._emitted_tool
            and self._finish_reason in (None, "stop")
        ):
            # Same rule as the non-streaming path: reasoning is an answer only
            # when the model stopped on its own and said nothing else.
            fallback = _visible_text_from_local_reasoning(
                "".join(self._reasoning_buffer)
            )
            if fallback:
                frames.extend(self._text_frames(fallback))

        frames.extend(self._close_and_flush_tools())
        stop_reason = _finish_reason_to_stop_reason(
            self._finish_reason,
            [{"type": "tool_use"}] if self._emitted_tool else [],
        )
        usage = _messages_usage(self._usage, include_missing_prompt=False)
        frames.append(
            _anthropic_sse_frame(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": usage,
                },
            )
        )
        frames.append(_anthropic_sse_frame("message_stop", {"type": "message_stop"}))
        return frames


def _coerce_openai_stream_chunk(raw_event: Any) -> dict[str, Any] | None:
    if isinstance(raw_event, dict):
        return raw_event
    if isinstance(raw_event, bytes):
        raw_event = raw_event.decode("utf-8")
    if not isinstance(raw_event, str):
        return None

    line = raw_event.strip()
    if not line:
        return None
    if line.startswith("data:"):
        line = line.removeprefix("data:").strip()
    if line == "[DONE]":
        return None
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _messages_response_id(raw_id: Any) -> str:
    response_id = raw_id or f"msg_{uuid.uuid4().hex}"
    if not str(response_id).startswith("msg_"):
        return f"msg_{response_id}"
    return str(response_id)


def _anthropic_sse_frame(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


def _visible_text_from_local_reasoning(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    lower = text.lower()
    has_think_marker = begins_leaked_reasoning(text) or "</think>" in lower
    close = lower.rfind("</think>")
    if close >= 0:
        visible = text[close + len("</think>") :].strip()
        if visible:
            return visible
    if has_think_marker:
        return ""
    return text


def _translate_message(msg: Any, *, index: int) -> list[dict[str, Any]]:
    if not isinstance(msg, dict):
        raise AnthropicTranslationError(
            f"messages[{index}] must be an object"
        )
    role = msg.get("role")
    if role not in ("user", "assistant"):
        raise AnthropicTranslationError(
            f"messages[{index}].role must be 'user' or 'assistant'"
        )
    content = msg.get("content")

    if isinstance(content, str):
        return [{"role": role, "content": content}]

    if not isinstance(content, list):
        raise AnthropicTranslationError(
            f"messages[{index}].content must be a string or a list of blocks"
        )

    text_parts: list[str] = []
    content_parts: list[dict[str, Any]] = []
    tool_use_messages: list[dict[str, Any]] = []
    tool_result_messages: list[dict[str, Any]] = []

    for block_index, block in enumerate(content):
        if not isinstance(block, dict):
            raise AnthropicTranslationError(
                f"messages[{index}].content[{block_index}] must be an object"
            )
        btype = block.get("type")
        if not isinstance(btype, str):
            raise AnthropicTranslationError(
                f"messages[{index}].content[{block_index}].type must be a string"
            )
        if btype in _DROPPED_BLOCK_TYPES:
            frontend_loss.approximated("messages[].content", f"{btype} blocks are not sent to the model")
            continue
        if btype == "document":
            for part in _document_parts(block, f"messages[{index}].content[{block_index}]", images=role == "user",
                                        files=role == "user"):
                if part["type"] == "text":
                    text_parts.append(part["text"])
                content_parts.append(part)
            continue
        if btype == "search_result":
            text = _search_result_text(block, f"messages[{index}].content[{block_index}]")
            text_parts.append(text)
            content_parts.append({"type": "text", "text": text})
            continue
        if btype == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise AnthropicTranslationError(
                    f"messages[{index}].content[{block_index}].text must be a string"
                )
            text_parts.append(text)
            content_parts.append({"type": "text", "text": text})
        elif btype == "image":
            if role != "user":
                raise AnthropicTranslationError(
                    "image content blocks are only supported on user messages"
                )
            content_parts.append(
                _anthropic_image_to_openai(block, index, block_index)
            )
        elif btype == "tool_use":
            tool_use_messages.append(_anthropic_tool_use_to_openai(block, index, block_index))
        elif btype == "tool_result":
            tool_result_messages.append(
                _anthropic_tool_result_to_openai(block, index, block_index)
            )
        else:
            raise AnthropicTranslationError(
                f"unsupported content block type '{btype}' at "
                f"messages[{index}].content[{block_index}]",
            )

    out: list[dict[str, Any]] = []
    joined_text = "\n".join(p for p in text_parts if p)
    # OpenAI requires each ``tool`` message to directly follow the assistant
    # turn that made the call, so tool results go before any user text.
    out.extend(tool_result_messages)
    if role == "assistant" and tool_use_messages:
        assistant_msg: dict[str, Any] = {"role": "assistant"}
        assistant_msg["content"] = joined_text if joined_text else None
        assistant_msg["tool_calls"] = [
            tu["__tool_call__"] for tu in tool_use_messages
        ]
        out.append(assistant_msg)
    elif role == "user" and tool_result_messages and not content_parts:
        # A user turn made entirely of tool_result blocks becomes the
        # OpenAI tool messages above; no empty user message after them.
        pass
    elif role == "user" and any(
        part.get("type") in ("image_url", "file") for part in content_parts
    ):
        out.append({"role": role, "content": content_parts})
    elif joined_text or role == "user":
        out.append({"role": role, "content": joined_text})
    return out


def _anthropic_image_to_openai(
    block: dict[str, Any], index: int, block_index: int
) -> dict[str, Any]:
    return _image_part(block, f"messages[{index}].content[{block_index}]")


def _image_part(block: dict[str, Any], block_where: str) -> dict[str, Any]:
    source = block.get("source")
    where = f"{block_where}.source"
    if not isinstance(source, dict):
        raise AnthropicTranslationError(f"{where} must be an object")

    source_type = source.get("type")
    if source_type == "base64":
        media_type = source.get("media_type")
        data = source.get("data")
        if not isinstance(media_type, str) or not media_type:
            raise AnthropicTranslationError(f"{where}.media_type is required")
        if not isinstance(data, str) or not data:
            raise AnthropicTranslationError(f"{where}.data is required")
        url = f"data:{media_type};base64,{data}"
    elif source_type == "url":
        url = source.get("url")
        if not isinstance(url, str) or not url:
            raise AnthropicTranslationError(f"{where}.url is required")
    else:
        raise AnthropicTranslationError(
            f"{where}.type must be 'base64' or 'url'"
        )

    return {"type": "image_url", "image_url": {"url": url}}


def _anthropic_tool_use_to_openai(
    block: dict[str, Any], index: int, block_index: int
) -> dict[str, Any]:
    call_id = block.get("id")
    name = block.get("name")
    arguments = block.get("input")
    if not isinstance(call_id, str) or not call_id:
        raise AnthropicTranslationError(
            f"messages[{index}].content[{block_index}].id is required for tool_use"
        )
    if not isinstance(name, str) or not name:
        raise AnthropicTranslationError(
            f"messages[{index}].content[{block_index}].name is required for tool_use"
        )
    import json

    return {
        "__tool_call__": {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(arguments or {}, sort_keys=True),
            },
        }
    }


def _anthropic_tool_result_to_openai(
    block: dict[str, Any], index: int, block_index: int
) -> dict[str, Any]:
    tool_use_id = block.get("tool_use_id")
    if not isinstance(tool_use_id, str) or not tool_use_id:
        raise AnthropicTranslationError(
            f"messages[{index}].content[{block_index}].tool_use_id is required"
        )
    raw = block.get("content")
    failed = block.get("is_error") is True
    content: str | list[dict[str, Any]]
    if isinstance(raw, list) and any(_carries_media(b) for b in raw):
        # Keep the same ordered text, picture and file parts a Chat caller sends.
        content = _tool_result_parts(raw, index, block_index)
        if failed:
            content.insert(0, {"type": "text", "text": "Error"})
        return {"role": "tool", "tool_call_id": tool_use_id, "content": content}
    if isinstance(raw, str):
        content = raw
    elif isinstance(raw, list):
        content = _flatten_text_blocks(
            raw, where=f"messages[{index}].content[{block_index}].content", documents=True
        )
    else:
        content = ""
    if failed:
        # Chat tool messages have no error flag; say it in the text so the
        # model does not read a failed call as a result.
        content = f"Error: {content}" if content else "Error"
    return {
        "role": "tool",
        "tool_call_id": tool_use_id,
        "content": content,
    }


def _tool_result_parts(
    blocks: list[Any], index: int, block_index: int
) -> list[dict[str, Any]]:
    where = f"messages[{index}].content[{block_index}].content"
    parts: list[dict[str, Any]] = []
    for i, block in enumerate(blocks):
        if isinstance(block, dict) and block.get("type") == "image":
            image = _anthropic_image_to_openai(block, index, block_index)
            parts.append(image)
        elif isinstance(block, dict) and block.get("type") == "document":
            parts.extend(_document_parts(block, f"{where}[{i}]", images=True, files=True))
        elif isinstance(block, dict) and block.get("type") == "search_result":
            parts.append({"type": "text", "text": _search_result_text(block, f"{where}[{i}]")})
        else:
            text = _flatten_text_blocks([block], where=where, start_index=i)
            parts.append({"type": "text", "text": text})
    return parts


def _carries_media(block: Any) -> bool:
    """A picture, a PDF, or a content-source document with pictures."""
    if not isinstance(block, dict):
        return False
    if block.get("type") == "image":
        return True
    source = block.get("source")
    if block.get("type") == "document" and isinstance(source, dict) and source.get("type") in ("base64", "url"):
        return True
    return (block.get("type") == "document" and isinstance(source, dict) and source.get("type") == "content"
            and isinstance(source.get("content"), list) and any(_carries_media(b) for b in source["content"]))


def _search_result_text(block: dict[str, Any], where: str) -> str:
    """A search_result block as one text: its title, its source, then its content texts. citations is ignored."""
    for name in ("source", "title"):
        if not isinstance(block.get(name), str):
            raise AnthropicTranslationError(f"{where}.{name} must be a string")
    content = block.get("content")
    if not isinstance(content, list) or not content:
        raise AnthropicTranslationError(f"{where}.content must be a non-empty list of text blocks")
    texts = []
    for i, item in enumerate(content):
        if not isinstance(item, dict) or item.get("type") != "text":
            raise AnthropicTranslationError(f"{where}.content[{i}] must be a text block")
        if not isinstance(item.get("text"), str):
            raise AnthropicTranslationError(f"{where}.content[{i}].text must be a string")
        texts.append(item["text"])
    return "\n".join([block["title"], block["source"], *texts])


def _document_parts(block: dict[str, Any], where: str, *, images: bool, files: bool = False) -> list[dict[str, Any]]:
    """A text- or content-source document as Chat parts: its text, and its images where images are allowed.

    A title comes first as "Title: <title>". Where files are allowed, a PDF (base64 or URL) is the file part a Chat caller
    sends. A model that cannot read files refuses it later, by name.
    """
    source = block.get("source")
    kind = source.get("type") if isinstance(source, dict) else None
    title = block.get("title")
    if title is not None and not isinstance(title, str):
        raise AnthropicTranslationError(f"{where}.title must be a string")
    heading = f"Title: {title}" if title else ""
    if files and ((kind == "base64" and source.get("media_type") == "application/pdf") or kind == "url"):
        field = "url" if kind == "url" else "data"
        data = source.get(field)
        if not isinstance(data, str) or not data:
            raise AnthropicTranslationError(f"{where}.source.{field} is required")
        name = title or "document"
        pdf = {"filename": name if name.lower().endswith(".pdf") else f"{name}.pdf"}
        pdf["file_" + field] = data if kind == "url" else f"data:application/pdf;base64,{data}"
        return [*([{"type": "text", "text": heading}] if heading else []), {"type": "file", "file": pdf}]
    if kind == "text":
        data = source.get("data")
        if not isinstance(data, str):
            raise AnthropicTranslationError(f"{where}.source.data must be a string")
        return [{"type": "text", "text": "\n".join(p for p in (heading, data) if p)}]
    if kind == "content" and isinstance(source.get("content"), list):
        if not source["content"]:
            raise AnthropicTranslationError(f"{where}.source.content must be a non-empty list of blocks")
        parts: list[dict[str, Any]] = [{"type": "text", "text": heading}] if heading else []
        for i, inner in enumerate(source["content"]):
            if isinstance(inner, dict) and inner.get("type") == "image":
                if not images:
                    raise AnthropicTranslationError(
                        f"image content blocks are only supported on user messages (at {where}.source.content[{i}])")
                parts.append(_image_part(inner, f"{where}.source.content[{i}]"))
            else:
                text = _flatten_text_blocks([inner], where=f"{where}.source.content", start_index=i)
                parts.append({"type": "text", "text": text})
        return parts
    raise AnthropicTranslationError(f"unsupported content block type 'document' at {where}")


def _flatten_text_blocks(blocks: Iterable[Any], *, where: str, start_index: int = 0, documents: bool = False) -> str:
    parts: list[str] = []
    for i, block in enumerate(blocks, start_index):
        if not isinstance(block, dict):
            raise AnthropicTranslationError(
                f"{where}[{i}] must be an object"
            )
        btype = block.get("type")
        if not isinstance(btype, str):
            raise AnthropicTranslationError(f"{where}[{i}].type must be a string")
        if btype == "document" and documents:
            parts.append("\n".join(part["text"] for part in _document_parts(block, f"{where}[{i}]", images=False)))
            continue
        if btype == "search_result" and documents:
            parts.append(_search_result_text(block, f"{where}[{i}]"))
            continue
        if btype in _UNSUPPORTED_BLOCK_TYPES:
            raise AnthropicTranslationError(
                f"unsupported content block type '{btype}' at {where}[{i}]"
            )
        if btype != "text":
            raise AnthropicTranslationError(
                f"only 'text' blocks are supported at {where}[{i}]"
            )
        text = block.get("text")
        if not isinstance(text, str):
            raise AnthropicTranslationError(
                f"{where}[{i}].text must be a string"
            )
        parts.append(text)
    return "\n".join(parts)


def _translate_tool_decl(tool: Any) -> dict[str, Any]:
    if not isinstance(tool, dict):
        raise AnthropicTranslationError("each tool must be an object")
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        raise AnthropicTranslationError("tool.name is required")
    if tool.get("type") not in (None, "custom"):
        raise AnthropicTranslationError(
            f"unsupported tool type '{tool.get('type')}' for tool '{name}'; "
            "only custom (client-side) tools are available",
        )
    description = tool.get("description") or ""
    schema = tool.get("input_schema") or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": schema,
            **({"strict": tool["strict"]} if "strict" in tool else {}),
        },
    }


def _translate_tool_choice(choice: Any) -> Any:
    if isinstance(choice, dict):
        ctype = choice.get("type")
        if ctype == "auto":
            return "auto"
        if ctype == "any":
            return "required"
        if ctype == "none":
            return "none"
        if ctype == "tool":
            name = choice.get("name")
            if not isinstance(name, str) or not name:
                raise AnthropicTranslationError(
                    "tool_choice.name is required when type='tool'"
                )
            return {"type": "function", "function": {"name": name}}
    raise AnthropicTranslationError("unsupported tool_choice shape")


def _translate_tool_call_to_block(call: Any) -> dict[str, Any] | None:
    if not isinstance(call, dict):
        return None
    fn = call.get("function") or {}
    name = fn.get("name")
    if not isinstance(name, str) or not name:
        return None
    raw_args = fn.get("arguments")
    parsed_args: Any = {}
    if isinstance(raw_args, str) and raw_args:
        import json

        try:
            parsed_args = json.loads(raw_args)
        except json.JSONDecodeError:
            parsed_args = {"__raw__": raw_args}
    elif isinstance(raw_args, dict):
        parsed_args = raw_args

    call_id = call.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"
    return {
        "type": "tool_use",
        "id": call_id,
        "name": name,
        "input": parsed_args,
    }


def _finish_reason_to_stop_reason(
    finish_reason: Any, content_blocks: list[dict[str, Any]]
) -> str:
    # A length stop wins: a tool call cut off by the token limit is not a
    # finished call the agent should run.
    if finish_reason == "length":
        return _MAX_TOKENS_STOP_REASON
    if any(b.get("type") == "tool_use" for b in content_blocks):
        return _TOOL_USE_STOP_REASON
    if finish_reason == "stop":
        return ANTHROPIC_DEFAULT_STOP_REASON
    if finish_reason == "tool_calls":
        return _TOOL_USE_STOP_REASON
    if finish_reason == "content_filter":
        return ANTHROPIC_DEFAULT_STOP_REASON
    if finish_reason == "stop_sequence":
        return _STOP_SEQUENCE_STOP_REASON
    return ANTHROPIC_DEFAULT_STOP_REASON


def safe_request_summary(body: dict[str, Any]) -> dict[str, Any]:
    """Return a metadata-only summary safe to log.

    Deliberately omits message content, system prompts, tool inputs, and
    tool results so receipts/diagnostics can't accidentally leak prompts.
    """
    if not isinstance(body, dict):
        return {"valid": False}
    messages = body.get("messages") or []
    tools = body.get("tools") or []
    return {
        "model": body.get("model"),
        "message_count": len(messages) if isinstance(messages, list) else 0,
        "tool_count": len(tools) if isinstance(tools, list) else 0,
        "max_tokens": body.get("max_tokens"),
        "stream": bool(body.get("stream", False)),
        "has_system": bool(body.get("system")),
        "received_at": int(time.time()),
    }
