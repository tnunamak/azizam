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
        entry = _media_entry(kind, part)
        if entry is not None and len(media) < MAX_MEDIA_ENTRIES:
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
    """Read the usage out of a chat-completions SSE stream, and hide what ``include_usage`` added when asked to.

    ``hide`` is set when the gateway asked the upstream for usage and the client did not. Then the usage-only chunk is
    dropped and the ``"usage": null`` that ``include_usage`` puts on every other chunk is removed, so the client sees
    what it would have seen without the ask. Totals an engine sends unasked on a chunk with choices pass unchanged.
    Events pass through byte for byte unless one of those edits applies to them.
    """

    def __init__(self, *, hide: bool) -> None:
        self.hide = hide
        self.usage: dict[str, Any] | None = None
        self._pending = b""

    def feed(self, chunk: bytes) -> bytes:
        data = self._pending + chunk
        out: list[bytes] = []
        while True:
            boundary = _boundary(data)
            if boundary is None:
                break
            event, data = data[:boundary], data[boundary:]
            kept = self._event(event)
            if kept:
                out.append(kept)
        self._pending = data
        return b"".join(out)

    def flush(self) -> bytes:
        rest, self._pending = self._pending, b""
        return self._event(rest) if rest else b""

    def _event(self, event: bytes) -> bytes:
        if b"usage" not in event:
            return event
        lines = event.split(b"\n")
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
            if not self.hide:
                return event
            if not payload.get("choices"):
                return b""  # the chunk include_usage added: no choices, only the totals
            if payload["usage"] is not None:
                return event  # totals the engine sends on its own on a content chunk: the client saw these before the ask
            del payload["usage"]
            ending = b"\r" if line.endswith(b"\r") else b""
            lines[number] = b"data: " + json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + ending
            return b"\n".join(lines)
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
        finally:
            if on_done is not None:
                on_done(self.usage)


def _boundary(data: bytes) -> int | None:
    """End of the first complete SSE event in ``data`` (blank-line terminated), or None."""
    ends = [position + len(mark) for mark in (b"\n\n", b"\r\n\r\n") if (position := data.find(mark)) != -1]
    return min(ends) if ends else None
