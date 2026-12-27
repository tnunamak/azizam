"""Optional, explicitly declared service-authored human completion remarks."""
from __future__ import annotations

import unicodedata
from typing import Any, Mapping

MAX_LENGTH = 240


def plain_remark(value: Any) -> str | None:
    """Discard malformed/oversize values, paths, URLs, markup, and control characters."""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_LENGTH:
        return None
    value = value.strip()
    if not value or any(c in value for c in "/\\<>") or any(
        unicodedata.category(c).startswith("C") for c in value
    ):
        return None
    return value


def public_remark(job: Mapping[str, Any]) -> dict[str, str]:
    if job.get("status") != "succeeded":
        return {}
    metadata = job.get("metadata")
    value = job.get("remark") if "remark" in job else (
        metadata.get("completion_remark") if isinstance(metadata, Mapping) else None
    )
    remark = plain_remark(value)
    return {"remark": remark} if remark else {}
