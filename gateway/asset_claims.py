"""When each owner last put a file here, and the name they gave it.

A stored file is found by its bytes, so two people can hold one file. Its sidecar keeps one entry per owner key under
``claims``: ``{"at": seconds, "name": text, "keep": bool}``. A name is shown only to a viewer who holds that key, and goes when the key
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
    previous = claims.get(owner_key, {})
    name = name or previous.get("name")
    claims[owner_key] = {"at": float(at), **({"name": name} if name else {}),
                         **({"keep": previous["keep"]} if "keep" in previous else {})}
    metadata["claims"] = claims


def set_keep(metadata: dict[str, Any], owner_key: str, keep: bool) -> bool:
    """Set this owner's mark only for an existing owner. Do not invent a store time."""
    if type(keep) is not bool:
        raise ValueError("keep must be true or false")
    claims = _claims(metadata)
    owners = metadata.get("owner_key_hashes")
    if not isinstance(owner_key, str) or not owner_key or (owner_key not in claims and
                         not (isinstance(owners, (list, tuple)) and owner_key in owners)):
        return False
    claims[owner_key] = {**claims.get(owner_key, {}), "keep": keep}
    metadata["claims"] = claims
    return True


def kept(metadata: Mapping[str, Any] | None) -> bool:
    """Whether an owner marked it to keep. A mark that is not exactly false counts; no mark is neither (``thrown_away``)."""
    return any("keep" in claim and claim["keep"] is not False for claim in _claims(metadata).values())


def thrown_away(metadata: Mapping[str, Any] | None) -> frozenset[str]:
    """The owners that said "do not keep". An owner without a mark is not one of them."""
    return frozenset(key for key, claim in _claims(metadata).items() if claim.get("keep") is False)


def keep_only(metadata: dict[str, Any], owner_keys: Iterable[str]) -> None:
    """Drop the entries of owners who no longer hold the file."""
    if "claims" in metadata:
        kept = set(owner_keys)
        metadata["claims"] = {key: claim for key, claim in _claims(metadata).items() if key in kept}


def latest(metadata: Mapping[str, Any] | None, holds: Callable[[str], bool]) -> tuple[float | None, str | None]:
    """When the viewer last stored the file and what they called it. ``holds`` says whether a key is the viewer's."""
    mine = sorted((claim for key, claim in _claims(metadata).items() if "at" in claim and holds(key)), key=lambda claim: claim["at"])
    if not mine:
        return None, None
    return mine[-1]["at"], next((claim["name"] for claim in reversed(mine) if claim.get("name")), None)


def _claims(metadata: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    raw = (metadata or {}).get("claims")
    if not isinstance(raw, Mapping):
        return {}
    result = {}
    for key, claim in raw.items():
        if not isinstance(claim, Mapping):
            continue
        if (type(claim.get("at")) in (int, float) and 0 <= claim["at"] < _LATEST
                and isinstance(claim.get("name"), (str, type(None)))):
            result[str(key)] = dict(claim)
        elif "keep" in claim:
            # An unreadable time cannot erase an owner's mark or become a known store time.
            result[str(key)] = {"keep": claim["keep"]}
    return result
