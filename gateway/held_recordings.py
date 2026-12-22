"""The recording of a transcription that failed, kept beside the person's request history so it can be run again.

A held recording belongs to one request history record: it is written only when the record is, read only through the
record, and gone when the record is (docs/design/STT_FAILURE_CAUSE_AND_HOLD.md 4.3). So the person's own history choice,
its period, "delete all" and the household's switch decide about the recording too, and no second setting does.

On disk it is a directory named after the record, with the audio (a hard link to the upload, so no bytes are copied) and
what the request asked for. A failed request first stages one (``stage``); the history writer gives it the record's name
(``place``) or drops it. ``sweep`` removes what a crash left, what expired and what lost its record.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from gateway import private_io, retention

_STAGED = ".staged-"
_AUDIO, _REQUEST = "recording", "request.json"
_RECORD_ID = re.compile(r"kr_[0-9a-f]{32}")
#: A directory younger than this may belong to a request that is still ending, so the sweep leaves it.
_SETTLING_SECONDS = 600


@dataclass(frozen=True)
class Held:
    directory: Path
    bytes: int
    #: Unix seconds. A person who shortens their history period shortens the record, and the record's end is the recording's.
    until: int
    filename: str
    media_type: str
    operation: str
    fields: tuple[tuple[str, str], ...]
    #: The receipt of the attempt that failed last, whose page says where the recording is.
    receipt_id: str | None = None

    @property
    def audio(self) -> Path:
        return self.directory / _AUDIO


def rules() -> dict[str, Any]:
    """The bundled period and limits (registry/retention.yml)."""
    return retention.bundled().data["kinds"][retention.REQUEST_HISTORY]["failed_recording"]


def root(media_path: Path) -> Path:
    return Path(media_path).parent / "held-recordings"


def stage(source: Path, *, person_id: str, filename: str, media_type: str, operation: str,
          fields: Sequence[tuple[str, str]], receipt_id: str | None, media_path: Path, kept_until: int | None = None, now: int | None = None) -> Held | None:
    """Link ``source`` into the store, not yet under a record. None when a limit is reached or the disk cannot link it:
    the request that failed is answered the same either way. ``kept_until`` is when the record it will belong to expires."""
    limits, base = rules(), root(media_path)
    directory: Path | None = None
    try:
        size = source.stat().st_size
        mine = everyone = 0
        for held, owner in _all(base):
            everyone += held.bytes
            mine += held.bytes if owner == person_id else 0
        if mine + size > limits["max_bytes_per_person"] or everyone + size > limits["max_bytes"]:
            print("[stt] failed recording not kept: the space for failed recordings is full", flush=True)
            return None
        private_io.ensure_private_dir(base)
        directory = Path(tempfile.mkdtemp(prefix=_STAGED, dir=base))
        os.link(source, directory / _AUDIO)
        until = (int(time.time()) if now is None else now) + int(retention.seconds_map()[limits["retention"]] or 0)
        until = until if kept_until is None else min(until, kept_until)
        private_io.atomic_write_text(directory / _REQUEST, json.dumps({
            "person_id": person_id, "bytes": size, "until": until, "filename": filename, "media_type": media_type,
            "operation": operation, "fields": [list(pair) for pair in fields], "receipt_id": receipt_id}))
        return _read(directory)
    except OSError as error:
        print(f"[stt] failed recording not kept: {type(error).__name__} {error.errno}", flush=True)
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
        return None


def place(held: Held, record_id: str) -> None:
    """Give a staged recording its record's name. Called before the record is written, so a reader of the record finds it."""
    os.rename(held.directory, held.directory.parent / _name(record_id))


def discard(held: Held) -> None:
    shutil.rmtree(held.directory, ignore_errors=True)


def find(record_id: str, *, media_path: Path, now: int) -> Held | None:
    """The recording of a record the caller may already read, or None when there is none or it expired."""
    held = _read(root(media_path) / _name(record_id))
    return held if held is not None and held.until > now else None


def delete(record_ids: Iterable[str], *, media_path: Path) -> None:
    for record_id in record_ids:
        shutil.rmtree(root(media_path) / _name(record_id), ignore_errors=True)


def sweep(*, media_path: Path, now: int, live: Callable[[list[str]], set[str]]) -> int:
    """Remove every recording that expired or has no record (``live`` answers which records exist). Returns how many."""
    base = root(media_path)
    if not base.is_dir():
        return 0
    old: list[Path] = []
    named: list[Path] = []
    for directory in base.iterdir():
        try:
            settling = now - directory.stat().st_mtime < _SETTLING_SECONDS
        except FileNotFoundError:
            continue
        if _RECORD_ID.fullmatch(directory.name):
            held = _read(directory)
            if held is not None and held.until <= now:
                old.append(directory)
            elif not settling:
                old.append(directory) if held is None else named.append(directory)
        elif directory.name.startswith(_STAGED) and not settling:
            old.append(directory)
    kept = live([directory.name for directory in named]) if named else set()
    old += [directory for directory in named if directory.name not in kept]
    for directory in old:
        shutil.rmtree(directory, ignore_errors=True)
    return len(old)


def _name(record_id: str) -> str:
    if not _RECORD_ID.fullmatch(record_id):
        raise ValueError("not a request history record id")
    return record_id


def _load(directory: Path) -> tuple[Held, str] | None:
    try:
        data = json.loads((directory / _REQUEST).read_text(encoding="utf-8"))
        return Held(directory, int(data["bytes"]), int(data["until"]), str(data["filename"]), str(data["media_type"]),
                    str(data["operation"]), tuple((str(name), str(value)) for name, value in data["fields"]),
                    data.get("receipt_id")), str(data["person_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _read(directory: Path) -> Held | None:
    loaded = _load(directory)
    return loaded[0] if loaded is not None else None


def _all(base: Path) -> Iterable[tuple[Held, str]]:
    if base.is_dir():
        for directory in base.iterdir():
            loaded = _load(directory)
            if loaded is not None:
                yield loaded
