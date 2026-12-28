"""The copies of input files the gateway hands to a graph engine, and their end.

An engine takes an input file by an upload and has no call to remove it again, so the gateway removes the file itself when
the engine's folder is on this computer (``host_memory_admission.engine_dir``). Two facts make that safe:

* Every upload gets a name only this module makes, a new one each time (``own_name``). An engine that keeps one file for two
  equal uploads of one name therefore never shares a copy between two jobs, and a file somebody else put there never
  has such a name. Only a plain file with such a name, directly in the folder, is ever removed.
* A copy goes only when the engine's queue has been read and no prompt in it names the copy.

A job that ends lets its copies go at once (``let_go``). What no job lets go of (a request without a job, a gateway that
stopped) goes when nothing has used it for ``IDLE_S``: longer than a job may wait for memory between its upload and its prompt.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections.abc import Iterable
from pathlib import Path

IDLE_S = 6 * 3600.0
SWEEP_EVERY_S = 600.0

_NAME = re.compile(r"azizam-input-[0-9a-f]{32}(?:\.[a-z0-9]{1,8})?")
_SUFFIX = re.compile(r"\.[a-z0-9]{1,8}")

_LOCK = threading.Lock()
_OF_JOB: dict[str, set[str]] = {}       # job -> the copies it was given
_FREE: dict[str, float] = {}            # copy -> when it was let go of; it waits only for the engine's queue
_USED: dict[str, float] = {}            # copy -> when a prompt last named it


def own_name(filename: object) -> str:
    """A new name for one upload. It keeps the ending of ``filename``: an engine tells the kind of file by it."""
    suffix = Path(str(filename or "")).suffix.lower()
    return f"azizam-input-{uuid.uuid4().hex}{suffix if _SUFFIX.fullmatch(suffix) else ''}"


def _forget_old(now: float) -> None:
    """What is older than ``IDLE_S`` needs no note: the file's own age says the same. The caller holds the lock."""
    for notes in (_FREE, _USED):
        for name in [name for name, at in notes.items() if now - at > IDLE_S]:
            del notes[name]


def names_in(text: str) -> set[str]:
    return set(_NAME.findall(text))


def keep_for(job_id: str, names: Iterable[str]) -> None:
    """Record that the job was given these copies, until ``let_go(job_id)``."""
    own = {name for name in names if _NAME.fullmatch(name)}
    if own:
        with _LOCK:
            _OF_JOB.setdefault(job_id, set()).update(own)


def used(text: str) -> None:
    """A prompt is on its way to the engine: the copies it names are in use now."""
    names = names_in(text)
    with _LOCK:
        now = time.time()
        _forget_old(now)
        _USED.update(dict.fromkeys(names, now))


def let_go(job_id: str) -> bool:
    """The job is over. True when it had copies, which can go as soon as the engine's queue does not name them."""
    with _LOCK:
        names = _OF_JOB.pop(job_id, set())
        now = time.time()
        _forget_old(now)
        _FREE.update(dict.fromkeys(names, now))
        return bool(names)


def remove_unused(folder: Path, queue: str, *, now: float | None = None) -> list[str]:
    """Remove the copies in ``folder`` that are free or idle and that ``queue``, the engine's answer about its queue read
    just before, does not name. Returns their names."""
    if folder.is_symlink() or not folder.is_dir():
        return []
    now = time.time() if now is None else now
    busy = names_in(queue)
    removed: list[str] = []
    with _LOCK:
        kept = set().union(*_OF_JOB.values())
        for path in folder.iterdir():
            name = path.name
            if not _NAME.fullmatch(name) or path.is_symlink() or not path.is_file():
                continue
            if name in busy or name in kept:
                continue
            if name in _FREE or now - max(path.stat().st_mtime, _USED.get(name, 0.0)) > IDLE_S:
                path.unlink(missing_ok=True)
                removed.append(name)
                _FREE.pop(name, None)
                _USED.pop(name, None)
    return sorted(removed)
