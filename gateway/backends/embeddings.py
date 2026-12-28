"""OpenAI-compatible embeddings backend adapter helpers.

This module intentionally contains pure request/response shaping helpers.
Proxy route ownership stays in ``proxy.py`` until the backend execution path is
large enough to extract without changing behavior.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

from gateway import run_tag


def embedding_input_error(body: Mapping[str, Any], *, path: str, translated: bool = False) -> str | None:
    """Check only the missing/empty cases defined by these two wire paths.

    ``translated``: the request is an Ollama one the gateway sends to itself,
    where empty input remains meaningful. No other shape is interpreted or changed here.
    """
    if path not in {"/openai/v1/embeddings", "/v1/embeddings"}:
        return None
    value = body.get("input")
    if value is None:
        return "input is required; send text or a list of text or token IDs."
    if not translated and (
        (isinstance(value, str) and not value) or (isinstance(value, list) and not value)
    ):
        return "input must not be empty; send text or a list of text or token IDs."
    return None


@dataclass(frozen=True)
class EmbeddingsLoopbackRequest:
    """HTTP request contract for in-process embeddings forwarding."""

    url: str
    headers: dict[str, str]
    body: bytes
    timeout: httpx.Timeout


def build_embeddings_loopback_request(
    *,
    proxy_port: int,
    body: Mapping[str, Any],
    internal_forward_header: str,
    internal_forward_secret: str,
    source_headers: Mapping[str, str],
    read_timeout: float,
) -> EmbeddingsLoopbackRequest:
    """Build the loopback request used by protocol frontends for embeddings.

    The output mirrors the historical ``proxy._forward_embeddings`` wire
    contract: JSON is encoded with ``json.dumps(...).encode("utf-8")`` and only
    proxy auth headers are forwarded.
    """

    headers = {
        "content-type": "application/json",
        internal_forward_header: internal_forward_secret,
    }
    auth_header = _get_header(source_headers, "authorization")
    if auth_header:
        headers["authorization"] = auth_header
    api_key_header = _get_header(source_headers, "x-api-key")
    if api_key_header:
        headers["x-api-key"] = api_key_header
    # This request makes the caller's own record in Activity, so it carries their label.
    if tag := _get_header(source_headers, run_tag.TAG_HEADER):
        headers[run_tag.TAG_HEADER] = tag

    return EmbeddingsLoopbackRequest(
        url=f"http://127.0.0.1:{proxy_port}/v1/embeddings",
        headers=headers,
        body=json.dumps(body).encode("utf-8"),
        timeout=httpx.Timeout(
            connect=10.0,
            read=read_timeout,
            write=60.0,
            pool=None,
        ),
    )


def _get_header(headers: Mapping[str, str], name: str) -> str | None:
    value = headers.get(name)
    if value is not None:
        return value
    lower_name = name.lower()
    for key, candidate in headers.items():
        if key.lower() == lower_name:
            return candidate
    return None
