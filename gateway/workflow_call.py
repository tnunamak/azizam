"""Shared plumbing for adapters that run a catalog workflow from typed inputs.

Both the MCP server and the A1111 facade need the same few steps: check inputs
against the manifest-derived schema, turn them into the request the core route
expects (using the ``fields`` map from ``x-azizam-workflows``), and turn a
core error into something the adapter can report. Nothing here talks HTTP or
knows a vendor protocol.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

import httpx

from gateway import asset_types, media_fetch
from gateway.discovery_metadata import frontend_request_fields
from gateway.public_failure import describe
from gateway.workflow_openapi import WORKFLOW_EXTENSION_NAMESPACE

ASSET_ID_RE = re.compile(r"\b((?:img|aud|vid)_[0-9a-f]{64})\b")

# (request, auth, asset_id) -> bytes, or None when missing or not the caller's
ReadAsset = Callable[[Any, Any, str], "bytes | None"]
# (request, auth, url) -> (bytes, media type); the gateway's safe media fetcher.
FetchUrl = Callable[[Any, Any, str], Awaitable[tuple[bytes, str]]]


class CallError(Exception):
    """A failure the model can act on. Becomes ``isError: true``, not a protocol error."""

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details

    @classmethod
    def public(cls, key: str, **details: Any) -> "CallError":
        """A failure told with the shared copy: its layer and one next action."""
        layer, message = describe(key, audience="api", **details)
        return cls(message, layer=layer, **details)



# ------------------------------------------------------------- input handling


def _type_error(name: str, value: Any, spec: Mapping[str, Any]) -> str | None:
    kind = spec.get("type")
    if kind == "string":
        if not isinstance(value, str):
            return f"input {name!r} must be a string"
    elif kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return f"input {name!r} must be an integer"
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"input {name!r} must be a number"
    elif kind == "boolean":
        if not isinstance(value, bool):
            return f"input {name!r} must be a boolean"
    if "enum" in spec and value not in spec["enum"]:
        return f"input {name!r} must be one of {spec['enum']}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in spec and value < spec["minimum"]:
            return f"input {name!r} must be at least {spec['minimum']}"
        if "maximum" in spec and value > spec["maximum"]:
            return f"input {name!r} must be at most {spec['maximum']}"
    return None


def validate_inputs(schema: Mapping[str, Any], inputs: Mapping[str, Any]) -> None:
    """Check ``inputs`` against a flat manifest-derived schema. Raises CallError."""
    props = schema.get("properties") or {}
    problems = [f"unknown input {name!r}" for name in inputs if name not in props]
    problems += [f"missing required input {name!r}" for name in schema.get("required") or [] if name not in inputs]
    for name, value in inputs.items():
        if name in props:
            problem = _type_error(name, value, props[name])
            if problem:
                problems.append(problem)
    if problems:
        raise CallError("; ".join(problems), invalid_inputs=problems, valid_inputs=sorted(props))


def effective_schema(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Manifest inputs plus the route-owned fields (``n``, ``size``, ``seconds``)."""
    base = entry.get("inputs") or {"type": "object", "properties": {}}
    props = dict(base.get("properties") or {})
    for extra in entry.get("route_inputs") or []:
        spec = {k: v for k, v in extra.items() if k in ("type", "minimum", "maximum", "description", "enum")}
        props.setdefault(extra["name"], spec)
    schema = {k: v for k, v in base.items() if k not in ("x-azizam-workflow-id", "description")}
    schema["properties"] = props
    return schema


# The media types ``sniff`` names from magic bytes alone. A workflow input may accept only types in this set, or a whole
# top-level type of one of them (workflow_contract, ``accepts_unknown_type``). A test keeps it equal to what ``sniff`` returns.
SNIFFED_MEDIA_TYPES = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "video/mp4", "audio/mp4",
    "audio/wav", "audio/mpeg", "audio/flac", "audio/ogg", "model/gltf-binary",
})


_MP4_BOXES_READ = 4096  # far more than a real file needs before its tracks are known; a crafted one stops here
# Tracks that carry no picture and no sound of their own: subtitles, chapters, time codes, the phone's own notes.
_MP4_QUIET_TRACKS = frozenset({b"text", b"sbtl", b"subt", b"hint", b"meta", b"tmcd"})


def _mp4_has_only_sound(data: bytes) -> bool:
    """Whether an MP4 file declares a sound track and nothing to look at, read from its boxes (a size, then a name).
    False when that is not known: a cut or damaged file, or one with more boxes than a real file needs."""
    left = _MP4_BOXES_READ

    def boxes(at: int, end: int):
        nonlocal left
        while at + 8 <= end:
            left -= 1
            size, name, head = int.from_bytes(data[at:at + 4], "big"), data[at + 4:at + 8], 8
            if size == 1:  # a long box: its size follows the name
                size, head = int.from_bytes(data[at + 8:at + 16], "big"), 16
            elif size == 0:  # the last box runs to the end
                size = end - at
            if left < 0 or size < head or at + size > end:
                raise ValueError
            yield name, at + head, at + size
            at += size

    def inside(name: bytes, at: int, end: int) -> tuple[int, int]:
        return next(((start, stop) for found, start, stop in boxes(at, end) if found == name), (end, end))

    kinds = set()
    try:
        for name, start, stop in boxes(*inside(b"moov", 0, len(data))):
            if name == b"trak":
                at, end = inside(b"hdlr", *inside(b"mdia", start, stop))
                kinds.add(data[at + 8:min(at + 12, end)])  # after version, flags and a reserved word: the track's kind
    except ValueError:
        return False
    return b"soun" in kinds and kinds <= _MP4_QUIET_TRACKS | {b"soun"}


def sniff(data: bytes, hint: str | None = None) -> tuple[str, str]:
    """(media type, suffix) from magic bytes, falling back to ``hint``."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if data[4:8] == b"ftyp":
        if data[8:12] in (b"M4A ", b"M4B ") or _mp4_has_only_sound(data):  # the brands of a file that holds only sound
            return "audio/mp4", ".m4a"
        return "video/mp4", ".mp4"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    # An MP3 with no tag starts at a frame: 11 sync bits, then any MPEG version with layer III, with or without a checksum.
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE6 == 0xE2):
        return "audio/mpeg", ".mp3"
    if data[:4] == b"fLaC":
        return "audio/flac", ".flac"
    if data[:4] == b"OggS":
        return "audio/ogg", ".ogg"
    if data[:4] == b"glTF" and data[4:8] == b"\x02\x00\x00\x00":      # a binary glTF 2 file starts with its magic and version
        return "model/gltf-binary", ".glb"
    hint = (hint or "").split(";")[0].strip().lower()
    return hint or "application/octet-stream", {
        "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp", "video/mp4": ".mp4",
        "video/webm": ".webm", "audio/wav": ".wav", "audio/mpeg": ".mp3", "audio/flac": ".flac",
        "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/opus": ".ogg",
    }.get(hint, ".bin")


def kind_for(media_type: str) -> str:
    return asset_types.ASSET_PREFIX_BY_TOP_TYPE.get(media_type.split("/")[0], "")


def asset_id_in(value: str) -> str | None:
    match = ASSET_ID_RE.search(value)
    return match.group(1) if match else None


async def asset_bytes(read_asset: ReadAsset, request: Any, auth: Any, name: str, value: Any,
                      fetch_url: FetchUrl | None = None) -> tuple[bytes, str]:
    """Bytes for an asset input: a data URI, a gateway asset id or signed URL, or (with ``fetch_url``) a public http(s) URL."""
    if not isinstance(value, str) or not value:
        raise CallError(f"input {name!r} must be a data URI, an asset id from an earlier result, or a public https URL")
    if value.startswith("data:"):
        head, _, payload = value.partition(",")
        try:
            raw = base64.b64decode(payload, validate=True) if ";base64" in head else payload.encode()
        except (binascii.Error, ValueError):
            raise CallError(f"input {name!r} is not a valid base64 data URI") from None
        return raw, head[5:].split(";")[0]
    asset_id = asset_id_in(value)
    if asset_id is None:
        if fetch_url is not None and value.lower().startswith(("http://", "https://")):
            try:
                return await fetch_url(request, auth, value)
            except (media_fetch.MediaFetchError, httpx.HTTPError, OSError):
                raise CallError(
                    f"input {name!r}: the URL could not be fetched; it must be a public http(s) address "
                    "that answers with a file of a supported type within the size limit"
                ) from None
        raise CallError(
            f"input {name!r}: only data URIs, gateway asset ids or signed asset URLs"
            + (", and public http(s) URLs" if fetch_url is not None else "") + " are accepted"
        )
    content = await asyncio.to_thread(read_asset, request, auth, asset_id)
    if content is None:
        raise CallError.public("input_file_unavailable", input=name, asset_id=asset_id,
                               reason="not found for this key")
    return content, ""


# ------------------------------------------------------------ request building


@dataclass
class BuiltRequest:
    method: str
    path: str
    json: dict[str, Any] | None = None
    data: dict[str, str] | None = None
    # httpx accepts a list, which is what keeps repeated part names (the edit
    # route's `image[]`, one per picture) from collapsing into one.
    files: list[tuple[str, tuple[str, bytes, str]]] | None = None
    # Headers the route asks for (``Prefer: respond-async``), on top of the caller's own.
    headers: dict[str, str] | None = None


def _combine_size(inputs: Mapping[str, Any], mapping: Mapping[str, Any], body: dict[str, Any]) -> None:
    groups: dict[str, tuple[str, list[str]]] = {}
    for name, m in mapping.items():
        if m.get("combine") and name in inputs:
            groups[m["field"]] = (m["field"], list(m["combine"]))
    for field, (_, parts) in groups.items():
        missing = [p for p in parts if p not in inputs]
        if missing:
            raise CallError(f"give {' and '.join(parts)} together; missing {missing}")
        body[field] = "x".join(str(int(inputs[p])) for p in parts)


async def build_request(
    read_asset: ReadAsset, request: Any, auth: Any, entry: Mapping[str, Any], route: Mapping[str, Any],
    inputs: Mapping[str, Any], *, wrap_intent: str | None, response_format: str | None = "url",
    fetch_url: FetchUrl | None = None,
) -> BuiltRequest:
    """Turn typed inputs into the request the core route expects, per the manifest field map."""
    mapping: dict[str, Any] = dict(route.get("fields") or {})
    for extra in entry.get("route_inputs") or []:
        mapping.setdefault(extra["name"], {"in": extra.get("in", "body"), "field": extra.get("field", extra["name"])})
    multipart = route.get("content_type", "").startswith("multipart")
    body: dict[str, Any] = {}
    ext: dict[str, Any] = {}
    parts: list[tuple[int, str, tuple[str, bytes, str]]] = []
    consumed: set[str] = set()
    order = {name: index for index, name in enumerate(mapping)}
    for name, value in inputs.items():
        m = mapping.get(name)
        if m is None:
            raise CallError.public("input_not_accepted", input=name,
                                   route=f"{route.get('method', 'POST')} {route.get('path')}")
        where = m.get("in")
        if where == "none":
            raise CallError.public("input_set_by_gateway", input=name)
        if m.get("combine"):
            consumed.add(name)
            continue
        if where in ("file", "file+extension"):
            raw, hint = await asset_bytes(read_asset, request, auth, name, value, fetch_url)
            media_type, suffix = sniff(raw, hint)
            part = m["field"] if where == "file" else name
            # Keep the request's part order matching the manifest's: the edit
            # route binds pictures to workflow slots by submission order.
            parts.append((order.get(name, len(order)), part, (f"{name}{suffix}", raw, media_type)))
            if where == "file+extension":
                ext[m["field"]] = {"multipart_field": part}
        elif where == "extension":
            ext[m["field"]] = value
        elif where in ("body", "form"):
            if isinstance(value, str) and m["field"] == "input_reference":
                value = asset_id_in(value) or value
            body[m["field"]] = value
        else:
            raise CallError.public("input_mapping_invalid", input=name, mapping=where)
    _combine_size(inputs, mapping, body)
    model = route.get("model")
    if model:
        body = {"model": model, **body}
    carries_response_format = any(
        field.get("in") in {"body", "form"} and field.get("field") == "response_format"
        for field in mapping.values()
    ) or "response_format" in frontend_request_fields(route.get("method", "POST"), route["path"])
    if response_format and carries_response_format:
        body.setdefault("response_format", response_format)
    if ext:
        body["extensions"] = {WORKFLOW_EXTENSION_NAMESPACE: ext}

    files = [(part, payload) for _, part, payload in sorted(parts, key=lambda item: item[0])]

    headers = dict(route["headers"]) if route.get("headers") else None
    if wrap_intent:  # media-job submit
        return BuiltRequest("POST", route["path"], json={"intent": wrap_intent, "request": body})
    if multipart:
        data = {k: v if isinstance(v, str) else json.dumps(v) for k, v in body.items()}
        return BuiltRequest(route.get("method", "POST"), route["path"], data=data, files=files, headers=headers)
    return BuiltRequest(route.get("method", "POST"), route["path"], json=body, headers=headers)


def error_from(resp: Any) -> CallError:
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        payload = {}
    err = payload.get("error") if isinstance(payload, Mapping) else None
    if isinstance(err, Mapping):
        details = {"http_status": resp.status_code, "code": err.get("code"), "type": err.get("type")}
        if isinstance(err.get("decision"), Mapping):
            # The core route already projected this for the caller's credential.
            details["decision"] = dict(err["decision"])
        if not err.get("message"):  # A code is not a sentence; the cause is unknown.
            return CallError.public("unknown", **details)
        return CallError(str(err["message"]), **details)
    detail = payload.get("detail") if isinstance(payload, Mapping) else None
    if detail:
        return CallError(str(detail), http_status=resp.status_code)
    return CallError.public("unknown", http_status=resp.status_code)


