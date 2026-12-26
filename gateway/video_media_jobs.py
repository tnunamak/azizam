"""Helpers for durable ``video.generate`` media jobs.

This module owns only shape decisions that are useful before route wiring:
safe metadata, normalized video assets, and OpenAI/Sora-shaped status payloads.
It deliberately avoids scheduling, persistence, and backend calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Mapping

from gateway.discovery_metadata import operation_intent
from gateway import asset_types, domain_rows, media_jobs

INTENT_VIDEO_GENERATE = operation_intent("videos")


@dataclass(frozen=True)
class VideoJobSpec:
    """Safe, prompt-free parameters for a durable video job record."""

    model: str
    workflow: str
    size: str
    seconds: float
    actual_seconds: float | None = None
    seed: int | None = None
    request_hash: str | None = None
    idempotency: str | None = None


def video_job_metadata(spec: VideoJobSpec) -> dict[str, Any]:
    """Return metadata safe to store on ``media_jobs.MediaJob``.

    Do not include raw prompts, request bodies, input images, or backend
    responses here; ``media_jobs`` will enforce the same safety vocabulary.
    """

    metadata: dict[str, Any] = {
        "mode": "async_video_generation",
        "model": spec.model,
        "size": spec.size,
        "seconds": float(spec.seconds),
    }
    if spec.actual_seconds is not None:
        metadata["actual_seconds"] = round(float(spec.actual_seconds), 4)
    if spec.seed is not None:
        metadata["seed"] = int(spec.seed)
    if spec.request_hash:
        metadata["request_hash"] = spec.request_hash
    if spec.idempotency:
        metadata["idempotency"] = spec.idempotency
    media_jobs.MediaJob(
        intent=INTENT_VIDEO_GENERATE,
        workflow=spec.workflow,
        metadata=metadata,
    )
    return metadata


def new_video_generate_job(
    spec: VideoJobSpec,
    *,
    backend: str | None = None,
    request_id: str = "",
    app_profile: str | None = None,
    api_key_name: str | None = None,
    parent_request_id: str | None = None,
) -> media_jobs.MediaJob:
    """Build a queued durable job for a ``video.generate`` request."""

    return media_jobs.MediaJob(
        intent=INTENT_VIDEO_GENERATE,
        workflow=spec.workflow,
        backend=backend,
        request_id=request_id,
        app_profile=app_profile,
        api_key_name=api_key_name,
        parent_request_id=parent_request_id,
        metadata=video_job_metadata(spec),
    )


def media_type_for_video_filename(filename: str) -> str:
    suffix = PurePosixPath(filename).suffix.lower()
    return asset_types.suffix_types(domain_rows.VIDEO).get(suffix, "application/octet-stream")


def normalize_video_asset(
    *,
    filename: str,
    asset_id: str | None = None,
    url: str | None = None,
    content_url: str | None = None,
    media_type: str | None = None,
    source: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the safe asset shape stored on a durable video job."""

    name = str(filename or "").strip()
    if not name:
        raise ValueError("filename is required")
    normalized: dict[str, Any] = {
        "kind": "video",
        "filename": PurePosixPath(name).name,
        "media_type": media_type or media_type_for_video_filename(name),
    }
    if asset_id:
        normalized["asset_id"] = str(asset_id)
    if url:
        normalized["url"] = str(url)
    if content_url:
        normalized["content_url"] = str(content_url)
    if source:
        source_payload = {
            key: str(value)
            for key, value in source.items()
            if value is not None and key in {"node_id", "output_key", "type", "subfolder"}
        }
        if source_payload:
            normalized["source"] = source_payload
    media_jobs.MediaJob(intent=INTENT_VIDEO_GENERATE, assets=[normalized])
    return normalized


def video_status_event(
    *,
    status: str,
    progress: int,
    step: int | None = None,
    total: int | None = None,
    phase: str | None = None,
    asset_count: int | None = None,
) -> dict[str, Any]:
    """Build the safe event payload appended for visible job progress."""

    if status not in media_jobs.ALL_STATUSES:
        raise ValueError(f"status must be one of {sorted(media_jobs.ALL_STATUSES)}")
    payload: dict[str, Any] = {
        "status": status,
        "progress": _progress(progress),
    }
    if step is not None:
        payload["step"] = max(0, int(step))
    if total is not None:
        payload["total"] = max(0, int(total))
    if phase:
        payload["phase"] = str(phase)
    if asset_count is not None:
        payload["asset_count"] = max(0, int(asset_count))
    return payload


def _progress(value: Any) -> int:
    try:
        progress = int(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"progress must be an int 0..100, got {value!r}") from e
    if progress < 0 or progress > 100:
        raise ValueError(f"progress must be an int 0..100, got {value!r}")
    return progress
