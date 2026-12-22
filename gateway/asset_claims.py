"""When each owner last put a file here, and the name they gave it.

A stored file is found by its bytes, so two people can hold one file. Its sidecar keeps one entry per owner key under
``claims``: ``{"at": seconds, "name": text}``. A name is shown only to a viewer who holds that key, and goes when the key
is released.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any, Callable, Iterable, Mapping


_LATEST = 253402300800  # 10000-01-01 in seconds: a stored time past the last date Python can show is damage


def given_name(file_name: object) -> str | None:
    """The name a person gave an uploaded file, without its folder and type."""
    text = PurePosixPath(str(file_name or "").replace("\\", "/")).name
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    stem = PurePosixPath(text).stem if text else ""
    return stem.strip()[:120] if stem.strip(" .") else None


def record(metadata: dict[str, Any], owner_key: str | None, *, at: float, name: str | None = None) -> None:
    """Note that this owner stored the file now. A store without a name keeps the name the owner gave before."""
    if not owner_key:
        return
    claims = dict(_claims(metadata))
    name = name or claims.get(owner_key, {}).get("name")
    claims[owner_key] = {"at": float(at), **({"name": name} if name else {})}
    metadata["claims"] = claims


def keep_only(metadata: dict[str, Any], owner_keys: Iterable[str]) -> None:
    """Drop the entries of owners who no longer hold the file."""
    if "claims" in metadata:
        kept = set(owner_keys)
        metadata["claims"] = {key: claim for key, claim in _claims(metadata).items() if key in kept}


def latest(metadata: Mapping[str, Any] | None, holds: Callable[[str], bool]) -> tuple[float | None, str | None]:
    """When the viewer last stored the file and what they called it. ``holds`` says whether a key is the viewer's."""
    mine = sorted((claim for key, claim in _claims(metadata).items() if holds(key)), key=lambda claim: claim["at"])
    if not mine:
        return None, None
    return mine[-1]["at"], next((claim["name"] for claim in reversed(mine) if claim.get("name")), None)


def _claims(metadata: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    raw = (metadata or {}).get("claims")
    if not isinstance(raw, Mapping):
        return {}
    return {str(key): dict(claim) for key, claim in raw.items()
            if isinstance(claim, Mapping) and type(claim.get("at")) in (int, float) and 0 <= claim["at"] < _LATEST
            and isinstance(claim.get("name"), (str, type(None)))}
