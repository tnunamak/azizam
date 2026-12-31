"""Resolve public media in plan inputs before either protocol builds its wire payload."""
from __future__ import annotations

import asyncio
import base64
import io
from collections.abc import Mapping

import httpx
from PIL import Image

from gateway import client_errors, media_fetch
from gateway.provider_protocols import RequestError


def _image_type(data: bytes) -> str:
    with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "GIF", "WEBP")) as picture:
        picture.verify()
        return Image.MIME[picture.format]


async def inline_media(body: dict, surface: str) -> None:
    """Edit only the selected route's private copy. Never walk schemas, arguments or free-form JSON."""
    items = body.get("input" if surface == "responses" else "messages")
    if not isinstance(items, list):
        return
    remaining = 15 * 1024 * 1024  # 20 MiB after base64 encoding
    count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        if surface == "responses" and item.get("type") == "function_call_output":
            parts = item.get("output")
        elif item.get("role") == "user" or (surface == "chat" and item.get("role") == "tool"):
            parts = item.get("content")
        else:
            continue
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind in ("image_url", "input_image") and item.get("role") != "user":
                field = "image_url"
                target = part
                url = part.get(field)
                if isinstance(url, Mapping):
                    url = url.get("url")
                if isinstance(url, str) and url.strip().lower().startswith("data:"):
                    continue
            elif kind in ("file", "input_file"):
                field = "file_url"
                target = part.get("file") if kind == "file" else part
                if not isinstance(target, dict) or field not in target:
                    continue
                url = target[field]
            else:
                continue
            try:
                count += 1
                if count > 20 or remaining <= 0 or not isinstance(url, str) or (
                        field == "file_url" and ("file_data" in target or "file_id" in target)):
                    raise ValueError
                fetched = await media_fetch.safe_fetch_media(
                    url, public_only=True, timeout=15, limit=min(6 * 1024 * 1024, remaining, media_fetch.max_bytes()))
                remaining -= len(fetched.data)
                if field == "file_url":
                    if not fetched.data.startswith(b"%PDF-"):
                        raise ValueError
                    mime = "application/pdf"
                else:
                    mime = await asyncio.to_thread(_image_type, fetched.data)
            except (ValueError, OSError, TimeoutError, httpx.HTTPError, httpx.InvalidURL, Image.DecompressionBombError,
                    SyntaxError, KeyError):
                code = "plan_invalid_" + field
                raise RequestError(code, client_errors.CODE_REASONS[code], param=field) from None
            data = f"data:{mime};base64," + base64.b64encode(fetched.data).decode("ascii")
            if field == "file_url":
                del target[field]
                target.setdefault("filename", fetched.filename if fetched.filename.lower().endswith(".pdf") else "file.pdf")
                target["file_data"] = data
            elif isinstance(part[field], dict):
                part[field]["url"] = data
            else:
                part[field] = data
