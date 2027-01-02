"""The copies of input files the gateway hands to a graph engine, and their end.

An engine takes an input file by an upload and has no call to remove it again, so the gateway removes the file itself when
the engine's folder is on this computer (``host_memory_admission.engine_dir``). Two facts make that safe:

* Every upload gets a name only this module makes, a new one each time (``own_name``). An engine that keeps one file for two
  equal uploads of one name therefore never shares a copy between two jobs, and a file somebody else put there never
  has such a name. Only a plain file with such a name, directly in the folder, is ever removed.
* A copy goes only when the engine's queue has been read, and neither a prompt in it nor an unfinished job names the copy.

A request that keeps the engine's name in its job (a long video's plan) uses ``shared_name``: equal content gives an equal
name, so that a repeated request is still the same request. Two jobs may then share a copy; it goes only by its age.

A job that ends lets its copies go at once (``let_go``). What no job lets go of (a request without a job, a worker that was
cancelled, a gateway that stopped) goes by its age: ``DONE_S`` after a prompt that named it was last sent or seen in the
queue, else ``IDLE_S`` after the upload, which is longer than a job may wait for memory between its upload and its prompt.
A file deleted from the Library takes its copies with it (``let_go_equal``).
"""

from __future__ import annotations

import filecmp
import hashlib
import re
import threading
import time
import uuid
from collections.abc import Collection, Iterable
from pathlib import Path

IDLE_S = 6 * 3600.0
DONE_S = 1800.0         # longer than the pause between two prompts of one request
SWEEP_EVERY_S = 600.0

_NAME = re.compile(r"azizam-input-[0-9a-f]{32}(?:\.[a-z0-9]{1,8})?")
_SUFFIX = re.compile(r"\.[a-z0-9]{1,8}")

_LOCK = threading.Lock()
_OF_JOB: dict[str, set[str]] = {}       # job -> the copies it was given
_FREE: dict[str, float] = {}            # copy -> when it was let go of; it waits only for the engine's queue
_USED: dict[str, float] = {}            # copy -> when a request or a prompt last named it
_SENT: dict[str, float] = {}            # copy -> when a prompt that names it was last sent, or seen in the queue


class _Shared(str):
    """A name ``shared_name`` made: ``own_name`` leaves it as it is. The same text sent by a caller is not one."""


def _name(token: str, filename: object) -> str:
    suffix = Path(str(filename or "")).suffix.lower()
    return f"azizam-input-{token}{suffix if _SUFFIX.fullmatch(suffix) else ''}"


def own_name(filename: object) -> str:
    """A new name for one upload. It keeps the ending of ``filename``: an engine tells the kind of file by it."""
    return filename if isinstance(filename, _Shared) else _name(uuid.uuid4().hex, filename)


def shared_name(filename: object, content: bytes) -> str:
    """The name of every upload of this content, for a request that stores the engine's name. It counts as used now."""
    name = _Shared(_name(hashlib.sha256(content).hexdigest()[:32], filename))
    used(name)
    return name


def _forget_old(now: float) -> None:
    """What is older than ``IDLE_S`` needs no note: the file's own age says the same. The caller holds the lock."""
    for notes in (_FREE, _USED, _SENT):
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


def sent(prompt: str) -> None:
    """A prompt is on its way to the engine: the copies it names are in use now, and may go soon after it."""
    used(prompt)
    with _LOCK:
        _SENT.update(dict.fromkeys(names_in(prompt), time.time()))


def used(text: str) -> None:
    """The copies this text names are in use now."""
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


def let_go_equal(folder: Path, source: Path) -> bool:
    """``source`` is being deleted from the Library: its copies in ``folder`` are free, whoever asked for them. True when
    there are any. ``remove_unused`` still keeps one that a job or the engine's queue names. A fresh copy that no prompt
    named yet belongs to a request on its way; that one goes by its age."""
    if folder.is_symlink() or not folder.is_dir() or not source.is_file():
        return False
    size, now = source.stat().st_size, time.time()
    equal = []
    for path in folder.iterdir():
        try:
            if (_NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file() and path.stat().st_size == size
                    and filecmp.cmp(path, source, shallow=False)):
                equal.append((path.name, path.stat().st_mtime))
        except FileNotFoundError:       # a pass removed it meanwhile
            continue
    with _LOCK:
        free = [name for name, written in equal if name in _SENT or now - max(written, _USED.get(name, 0.0)) > DONE_S]
        _FREE.update(dict.fromkeys(free, now))
    return bool(free)


def holders() -> set[str]:
    """The jobs that have not let go of their copies. Read it before the list of unfinished jobs: a job that starts
    between the two is then not taken for one that has ended."""
    with _LOCK:
        return set(_OF_JOB)


def remove_unused(folder: Path, queue: str, ended: Collection[str] = (), *, now: float | None = None) -> list[str]:
    """Remove the copies in ``folder`` that are free or idle and that nothing still needs. Returns their names. ``queue`` is
    the text that may name copies in use: the engine's answer about its queue, read just before, and what the unfinished
    jobs keep. ``ended`` names jobs that are over without having let go (``holders``)."""
    if folder.is_symlink() or not folder.is_dir():
        return []
    now = time.time() if now is None else now
    busy = names_in(queue)
    removed: list[str] = []
    with _LOCK:
        for job_id in ended:
            _FREE.update(dict.fromkeys(_OF_JOB.pop(job_id, ()), now))
        busy.update(*_OF_JOB.values())
        for path in folder.iterdir():
            name = path.name
            if not _NAME.fullmatch(name) or path.is_symlink() or not path.is_file():
                continue
            if name in busy:
                if name in _SENT:
                    _SENT[name] = now
                continue
            last = max(path.stat().st_mtime, _USED.get(name, 0.0), _SENT.get(name, 0.0))
            if name in _FREE or now - last > (DONE_S if name in _SENT else IDLE_S):
                path.unlink(missing_ok=True)
                removed.append(name)
                for notes in (_FREE, _USED, _SENT):
                    notes.pop(name, None)
    return sorted(removed)
