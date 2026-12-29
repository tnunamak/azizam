"""File facts only. Ownership and visibility are decided afresh by each reader."""
from __future__ import annotations

import json
import os
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any


def version(info: os.stat_result) -> tuple[int, ...]:
    # Writers replace the file. Include ctime as well for an in-place edit with restored mtime.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _size(value: Any) -> int:
    """Charge shared strings and integers each time, conservatively."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(sys.getsizeof(k) + _size(v) for k, v in value.items())
    elif isinstance(value, (list, tuple)):
        size += sum(map(_size, value))
    return size


class FileMemo:
    """One version per path, oldest insertion evicted first. Charge the parsed tree, not just file bytes."""

    def __init__(self, budget: int):
        self._budget = budget
        self._used = 0
        self._lock = threading.Lock()
        self._files: OrderedDict[str, tuple[tuple[int, ...], dict, int]] = OrderedDict()

    def get(self, path: str, stamp: tuple[int, ...]) -> dict | None:
        hit = self._files.get(path)
        return hit[1] if hit is not None and hit[0] == stamp else None

    def put(self, path: str, stamp: tuple[int, ...], data: dict) -> None:
        try:
            # Include the entry tuple, counter and allowance for the ordered dictionary slot.
            cost = _size(path) + _size(stamp) + _size(data) + 256
        except RecursionError:
            return
        if cost > self._budget:
            return
        with self._lock:
            old = self._files.pop(path, None)
            if old is not None:
                self._used -= old[2]
            while self._used + cost > self._budget:
                self._used -= self._files.popitem(last=False)[1][2]
            self._files[path] = (stamp, data, cost)
            self._used += cost

    def clear(self) -> None:
        with self._lock:
            self._files.clear()
            self._used = 0


_SIDECARS = FileMemo(96 * 1024 * 1024)


def _sidecar(path: str) -> dict:
    try:
        stamp = version(os.stat(path))
        hit = _SIDECARS.get(path, stamp)
        if hit is not None:
            return hit
        with Path(path).open(encoding="utf-8") as handle:
            data = json.load(handle)
            if not isinstance(data, dict):
                return {}
            # A concurrent replacement can put a different file behind this path between
            # stat and open. Never remember its contents under the first file's version.
            if version(os.fstat(handle.fileno())) == stamp:
                _SIDECARS.put(path, stamp, data)
        return data
    except (OSError, ValueError, RecursionError):
        return {}


def _own(note: dict) -> dict:
    """A separate copy. The note came from JSON, so JSON copies it whole, also when it is nested too deep for deepcopy."""
    try:
        return json.loads(json.dumps(note))
    except RecursionError:
        return {}


@dataclass(frozen=True, slots=True)
class CatalogNote:
    """One file version. Copy its full contents only if the viewer may read the item."""

    fields: dict
    copy: Callable[[], dict]


def catalog_note(
    path: str, select: Callable[[tuple[str, ...], tuple[str, ...]], bool] | None = None,
) -> tuple[str | None, CatalogNote | None]:
    """Read the declared id and copy only the records the caller selects."""
    note = _sidecar(path)
    ident = note.get("asset_id")
    ident = ident if isinstance(ident, str) else None
    if select is None:
        return ident, None

    def strings(value):
        if not value or not isinstance(value, (list, str, dict)):
            return ()
        return tuple(v for v in value if isinstance(v, str))

    makers, owners = strings(note.get("maker_person_ids")), strings(note.get("owner_key_hashes"))
    if select(makers, owners):
        origin = note.get("origin")
        request_id = origin.get("request_id") if isinstance(origin, dict) else None
        fields = {"maker_person_ids": makers, "owner_key_hashes": owners,
                  "origin": {"request_id": request_id if isinstance(request_id, str) else None}}
        return ident, CatalogNote(fields, partial(_own, note))
    return ident, None


def read(path: Path) -> dict[str, Any]:
    """Return the caller's own copy. Writers edit nested claims, owners and origins."""
    return _own(_sidecar(str(path)))
