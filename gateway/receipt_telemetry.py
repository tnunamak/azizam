"""What a request carried and what the upstream counted for it, read by shape only.

Two facts go on a receipt without reading any engine's name:

* ``input_parts``: how many parts of each kind the request had (text, image,
  audio, video, file), plus the byte size and, for images whose header gives
  it, the dimensions of each media part. Metadata only: never content, never
  a URL the user supplied.
* ``usage``: the token counts the upstream reported, in OpenAI's shape
  (``prompt_tokens``, ``completion_tokens``, ``total_tokens``,
  ``prompt_tokens_details``, ``completion_tokens_details``). An upstream that
  reports nothing leaves ``usage`` unset: unknown, never zero.

Streams: when the client did not ask for usage, the gateway asks the upstream
(``stream_options.include_usage``) and ``UsageTap`` hides everything that ask
added, so the client sees the bytes it would have seen without it.
"""

from __future__ import annotations

import base64
import binascii
import json
import struct
import weakref
from collections.abc import AsyncIterator, Mapping
from typing import Any

KINDS = ("text", "image", "audio", "video", "file")
# A closed vocabulary: an unknown part type is counted as "other", never copied onto the receipt.
_KIND_BY_TYPE = {
    "text": "text", "input_text": "text", "output_text": "text",
    "image_url": "image", "input_image": "image", "image": "image",
    "input_audio": "audio", "audio": "audio", "audio_url": "audio",
    "video_url": "video", "input_video": "video", "video": "video",
    "file": "file", "input_file": "file", "document": "file",
}
MAX_MEDIA_ENTRIES = 16
_HEADER_BYTES = 65536  # of base64 text decoded to look for picture dimensions: a header, not the picture


def _bytes_of_data_url(url: Any) -> tuple[int | None, bytes]:
    """Payload size of a base64 ``data:`` URL and its first bytes. Any other URL is not read at all."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None, b""
    head, comma, payload = url.partition(",")
    if not comma or ";base64" not in head:
        return None, b""
    return _decoded_size(payload), _decode_head(payload)


def _decoded_size(payload: str) -> int:
    padding = payload.count("=", max(0, len(payload) - 2))
    return max(0, len(payload) * 3 // 4 - padding)


def _decode_head(payload: str) -> bytes:
    chunk = payload[:_HEADER_BYTES]
    chunk = chunk[: len(chunk) - len(chunk) % 4]
    try:
        return base64.b64decode(chunk, validate=False)
    except (binascii.Error, ValueError):
        return b""


def _image_size(raw: bytes) -> tuple[int, int] | None:
    """Width and height from a PNG, GIF, JPEG or WebP header; None when the header does not say."""
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) >= 24:
        return struct.unpack(">II", raw[16:24])
    if raw[:6] in (b"GIF87a", b"GIF89a") and len(raw) >= 10:
        return struct.unpack("<HH", raw[6:10])
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" and len(raw) >= 30:
        kind = raw[12:16]
        if kind == b"VP8X":
            return (int.from_bytes(raw[24:27], "little") + 1, int.from_bytes(raw[27:30], "little") + 1)
        if kind == b"VP8L":
            bits = int.from_bytes(raw[21:25], "little")
            return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
        if kind == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            return (struct.unpack("<H", raw[26:28])[0] & 0x3FFF, struct.unpack("<H", raw[28:30])[0] & 0x3FFF)
        return None
    if raw[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(raw):
            if raw[index] != 0xFF:
                index += 1
                continue
            marker = raw[index + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = struct.unpack(">H", raw[index + 2:index + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height, width = struct.unpack(">HH", raw[index + 5:index + 9])
                return width, height
            index += 2 + length
    return None


def _media_entry(kind: str, part: Mapping[str, Any]) -> dict[str, Any] | None:
    """Size facts for one media part, from its inline payload only."""
    size: int | None = None
    head = b""
    if kind == "image":
        source = part.get("image_url") if "image_url" in part else part.get("source", part.get("image"))
        url = source.get("url", source.get("data")) if isinstance(source, Mapping) else source
        if isinstance(source, Mapping) and source.get("type") == "base64" and isinstance(source.get("data"), str):
            size, head = _decoded_size(source["data"]), _decode_head(source["data"])
        else:
            size, head = _bytes_of_data_url(url)
    elif kind == "audio":
        data = part.get("input_audio")
        if isinstance(data, Mapping) and isinstance(data.get("data"), str):
            size = _decoded_size(data["data"])
    elif kind in {"video", "file"}:
        inner = part.get("video_url") if kind == "video" else part.get("file")
        if isinstance(inner, Mapping):
            payload = inner.get("url") if kind == "video" else inner.get("file_data")
            size, _ = _bytes_of_data_url(payload)
    if size is None:
        return None
    entry: dict[str, Any] = {"kind": kind, "bytes": size}
    dimensions = _image_size(head) if kind == "image" else None
    if dimensions is not None and all(0 < value < 1_000_000 for value in dimensions):
        entry["width"], entry["height"] = dimensions
    return entry


def _walk(content: Any, counts: dict[str, int], media: list[dict[str, Any]]) -> None:
    if isinstance(content, str):
        counts["text"] = counts.get("text", 0) + 1
        return
    if isinstance(content, Mapping):
        content = [content]
    if not isinstance(content, list):
        return
    for part in content:
        if isinstance(part, str):
            counts["text"] = counts.get("text", 0) + 1
            continue
        if not isinstance(part, Mapping):
            continue
        if part.get("type") == "tool_result":
            _walk(part.get("content"), counts, media)
            continue
        part_type = part.get("type")
        kind = _KIND_BY_TYPE.get(part_type) if isinstance(part_type, str) else None
        if kind is None:
            counts["other"] = counts.get("other", 0) + 1
            continue
        counts[kind] = counts.get(kind, 0) + 1
        if len(media) < MAX_MEDIA_ENTRIES and (entry := _media_entry(kind, part)) is not None:
            media.append(entry)


def input_parts(body: Any) -> dict[str, Any] | None:
    """Counts of the request's input parts by kind, for chat, completions, Responses, Messages and embeddings bodies."""
    if not isinstance(body, Mapping):
        return None
    counts: dict[str, int] = {}
    media: list[dict[str, Any]] = []
    messages = body.get("messages")
    for message in messages if isinstance(messages, list) else []:
        if isinstance(message, Mapping):
            _walk(message.get("content"), counts, media)
    if isinstance(body.get("input"), list) and body.get("input") and all(isinstance(item, Mapping) and "role" in item for item in body["input"]):
        for item in body["input"]:
            _walk(item.get("content"), counts, media)
    else:
        for name in ("input", "prompt"):
            if name in body:
                _walk(body[name], counts, media)
    if not counts:
        return None
    out: dict[str, Any] = {"counts": {kind: counts[kind] for kind in (*KINDS, "other") if counts.get(kind)}}
    if media:
        out["media"] = media
    return out


# ---------------------------------------------------------------- usage


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _detail(source: Any, names: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(source, Mapping):
        return {}
    return {name: count for name in names if (count := _count(source.get(name))) is not None}


def usage_from_payload(usage: Any) -> dict[str, Any] | None:
    """OpenAI-shaped token counts from a ``usage`` object of any of the common shapes; None when nothing was reported.

    Reads Chat Completions (``prompt_tokens``), Responses and Messages (``input_tokens``) names. An upstream that
    reports only zeros reported nothing: a request that answered did use tokens, so zeros are unknown.
    """
    if not isinstance(usage, Mapping):
        return None
    prompt = _count(usage.get("prompt_tokens", usage.get("input_tokens")))
    completion = _count(usage.get("completion_tokens", usage.get("output_tokens")))
    total = _count(usage.get("total_tokens"))
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    if not any((prompt, completion, total)):
        return None
    out: dict[str, Any] = {}
    for name, value in (("prompt_tokens", prompt), ("completion_tokens", completion), ("total_tokens", total)):
        if value is not None:
            out[name] = value
    prompt_details = _detail(usage.get("prompt_tokens_details", usage.get("input_tokens_details")),
                             ("cached_tokens", "audio_tokens", "image_tokens"))
    if "cached_tokens" not in prompt_details and (cached := _count(usage.get("cache_read_input_tokens"))) is not None:
        prompt_details["cached_tokens"] = cached
    if prompt_details:
        out["prompt_tokens_details"] = prompt_details
    completion_details = _detail(usage.get("completion_tokens_details", usage.get("output_tokens_details")),
                                 ("reasoning_tokens", "audio_tokens", "image_tokens"))
    if completion_details:
        out["completion_tokens_details"] = completion_details
    return out


# ---------------------------------------------------------------- engine truth

# Receipts waiting for their engine's token counts, by request id. The LiteLLM reply is not the engine's word (it writes
# its own last chunk and estimates when an engine reports nothing), so the hop that talks to the engine reports them.
_AWAITING_ENGINE_USAGE: "weakref.WeakValueDictionary[str, Any]" = weakref.WeakValueDictionary()


def expect_engine_usage(receipt: Any) -> None:
    _AWAITING_ENGINE_USAGE[receipt.request_id] = receipt


def report_engine_usage(request_id: str, usage: Mapping[str, Any] | None) -> None:
    """Put what the engine reported on the receipt that is waiting for it; nothing reported leaves the receipt alone."""
    receipt = _AWAITING_ENGINE_USAGE.get(request_id) if request_id else None
    if receipt is None or not usage:
        return
    receipt.usage = dict(usage)
    parent = _AWAITING_ENGINE_USAGE.get(getattr(receipt, "parent_request_id", None) or "")
    if parent is not None:  # a Responses request answered through a chat hop is the same engine call
        parent.usage = dict(usage)


# ---------------------------------------------------------------- streams


def with_usage_requested(body: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """The body with ``stream_options.include_usage`` set, and whether the gateway (not the client) set it."""
    options = body.get("stream_options")
    if options is not None and not isinstance(options, Mapping):
        return dict(body), False  # the request is malformed; the upstream's refusal is the answer
    if isinstance(options, Mapping) and options.get("include_usage") is not None:
        return dict(body), False
    return {**body, "stream_options": {**(options or {}), "include_usage": True}}, True


class UsageTap:
    """Read the usage out of a chat-completions SSE stream, and hide what the gateway's ``include_usage`` ask added.

    ``hide`` is set when the gateway made the ask and the client did not. Then non-zero ``usage`` is removed from every
    chunk that has it, and a chunk left with no choices, or with only empty deltas and no finish reason, is dropped: that
    is the shape of the totals chunk, whether the engine sent it or the layer between wrote its own. Every other event
    (no ``usage`` key, or null or all-zero usage on a chunk with choices), and every event when ``hide`` is off, passes
    through byte for byte. ``usage`` is the last non-empty total seen.
    """

    def __init__(self, *, hide: bool, on_usage: Any = None) -> None:
        self.hide = hide
        self._on_usage = on_usage  # called with each non-empty total the moment it is read, before the event moves on
        self.usage: dict[str, Any] | None = None
        self._pending = bytearray()  # appended in place: an event spread over many wire chunks is not copied per chunk
        self._scanned = 0  # bytes of ``_pending`` already searched for an event end

    def feed(self, chunk: bytes) -> bytes:
        self._pending += chunk
        out: list[bytes] = []
        start = 0
        search = max(0, self._scanned - 3)  # an event end can straddle the previous chunk's tail
        while (boundary := _boundary(self._pending, search)) is not None:
            out.append(self._event(bytes(self._pending[start:boundary])))
            start = search = boundary
        del self._pending[:start]
        self._scanned = len(self._pending)
        return b"".join(out)

    def flush(self) -> bytes:
        rest, self._pending, self._scanned = bytes(self._pending), bytearray(), 0
        return self._event(rest) if rest else b""

    def _event(self, event: bytes) -> bytes:
        if b"usage" not in event:
            return event
        lines = event.splitlines(keepends=True)  # each line keeps its own ending: LF, CRLF or CR
        for number, line in enumerate(lines):
            stripped = line.strip()
            if not stripped.startswith(b"data:"):
                continue
            text = stripped[5:].strip()
            if not text or text == b"[DONE]":
                return event
            try:
                payload = json.loads(text)
            except ValueError:
                return event
            if not isinstance(payload, dict) or "usage" not in payload:
                return event
            reported = usage_from_payload(payload["usage"])
            if reported is not None:
                self.usage = reported
                if self._on_usage is not None:
                    self._on_usage(reported)
            if not self.hide:
                return event
            choices = payload.get("choices")
            if reported is None:
                # Null or all-zero usage is not what the ask added (LiteLLM stamps zeros on text-completion chunks asked or
                # not): such a chunk passes byte for byte, unless it carries nothing else.
                return event if choices else b""
            del payload["usage"]
            if not choices or all(isinstance(choice, dict) and not choice.get("delta") and not choice.get("text")
                                  and not choice.get("finish_reason") for choice in choices):
                return b""
            ending = line[len(line.rstrip(b"\r\n")):]
            lines[number] = b"data: " + json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + ending
            return b"".join(lines)
        return event

    async def wrap(self, source: AsyncIterator[bytes], on_done: Any = None) -> AsyncIterator[bytes]:
        """Pass ``source`` through the tap; ``on_done(usage)`` runs once the source ends or is closed."""
        try:
            async for chunk in source:
                kept = self.feed(chunk)
                if kept:
                    yield kept
            kept = self.flush()
            if kept:
                yield kept
        except Exception:
            # The upstream failed part-way through an event: the bytes held back go on first, as they did before the
            # tap existed, and then the failure is the caller's to handle.
            kept = self.flush()
            if kept:
                yield kept
            raise
        finally:
            if on_done is not None:
                on_done(self.usage)


def _boundary(data: bytes | bytearray, start: int = 0) -> int | None:
    """End of the first complete SSE event (blank-line terminated) at or after ``start``, or None."""
    ends = [position + len(mark) for mark in (b"\n\n", b"\r\n\r\n", b"\r\r") if (position := data.find(mark, start)) != -1]
    return min(ends) if ends else None
