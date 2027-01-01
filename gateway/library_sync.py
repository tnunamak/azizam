"""Keeps the owner's storage in step with the media folder (docs/design/LIBRARY_STORAGE.md, 4.4 and 4.5).

One background thread. Each pass sends what is new, proves it, removes the copies of deleted files, brings back what must
be on this computer, writes the manifest, and frees the files that were not used for longest. Making things never waits
for it: a new file is in the folder, and the next pass finds it there. When the storage fails, the pass ends and is tried
again later; nothing here is lost by that.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from gateway import directory_index, log_scrub, prompt_metadata_migration
from gateway.library_copies import LATE_S, Copy
from gateway.library_files import FREE_BYTES_KEPT, Connected, FileAway, LibraryFiles, holds, library_id
from gateway.library_store import MAX_OBJECT_BYTES, Nowhere, StoreError

MANIFEST_FILE = "manifest.json"
MANIFEST_EVERY_S = 300
IDLE_S = 30
FIRST_RETRY_S, LONGEST_RETRY_S = 15, 300
DAMAGED_AGAIN_S = 3600
UNUSED_S = 86400        # a file that somebody used in this time is not freed
WORK_S = 60             # how long one pass brings files back, and how long it frees them, so that new files never wait long
PASSING_BYTES = 10 ** 9     # how far files that are only back to be cleaned may go over the owner's limit
PASSING_ROOM = MAX_OBJECT_BYTES + FREE_BYTES_KEPT     # the free space that they leave: the largest file still opens
_BATCH = 50
ALWAYS_HERE = ".safetensors"       # uploaded model files: an engine opens them by path


@dataclass(frozen=True)
class Trouble:
    """Why the last pass ended early. ``code`` is that of a ``StoreError``, ``wrong_place`` when the storage holds no Library
    or another one, or ``restore_first`` when it lists files that are not known here."""

    code: str
    since: float


@dataclass(frozen=True)
class Held:
    """Files that are not copied, by name, and why. They are safe here."""

    too_large: frozenset[str] = frozenset()
    unreadable: frozenset[str] = frozenset()     # damaged: their metadata cannot be removed, so they may still hold a prompt


@dataclass(frozen=True)
class Manifest:
    of: Connected
    text: str
    keys: frozenset[str]
    sidecars: dict[str, dict[str, Any]]     # by key: a file that was deleted and made again can be another person's
    at: float


class LibrarySync:
    def __init__(self, files: LibraryFiles, clean_state: Callable[[], Path], *, clock: Callable[[], float] = time.time) -> None:
        self._files, self._clean_state, self._clock = files, clean_state, clock
        self._wake, self._stopping = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None
        self._manifest: Manifest | None = None      # as last read or written; None: not known what the storage holds
        self._damaged: dict[str, tuple[int, int, float]] = {}      # size, time and when it was last tried
        self.trouble: Trouble | None = None
        self._not_back: dict[str, float] = {}       # a file that could not be brought back: when to try again
        self._not_freed: dict[str, float] = {}      # the same for a file whose stored copy was not whole
        self.no_room = False        # the disk here is too full to bring back what should be here
        self.held = Held()

    # ---- the thread

    def start(self) -> None:
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="library-sync", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        """Ask the thread to end. An upload that is under way is not waited for longer than ``timeout``: the next start
        looks whether it arrived."""
        self._stopping.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def wake(self) -> None:
        """The connection changed: look at it now."""
        self.trouble = None
        self._wake.set()

    def _run(self) -> None:
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except OSError:
            pass
        retry = FIRST_RETRY_S
        while not self._stopping.is_set():
            self._wake.clear()
            wait, now = IDLE_S, self._files.connected
            if now is not None:
                try:
                    self.run_once(now)
                    retry = FIRST_RETRY_S
                except StoreError as exc:
                    self._note(now, exc.code)
                    wait, retry = retry, min(retry * 2, LONGEST_RETRY_S)
                except Exception as exc:  # noqa: BLE001 - the thread must outlive a full disk or a locked database
                    print(f"[library-storage] a pass failed: {log_scrub.describe_error(exc)}", flush=True)
                    self._note(now, "other")
                    wait, retry = retry, min(retry * 2, LONGEST_RETRY_S)
            self._wake.wait(wait)

    def _note(self, now: Connected, code: str) -> None:
        if self._files.connected is now and (self.trouble is None or self.trouble.code != code):
            self.trouble = Trouble(code, self._clock())

    def _goes_on(self, now: Connected) -> bool:
        return not self._stopping.is_set() and self._files.connected is now

    # ---- one pass

    def run_once(self, now: Connected) -> None:
        # Before anything is written or deleted there: a bucket that was emptied, replaced or not mounted looks healthy.
        if library_id(now.store) != now.library_id:
            raise StoreError("wrong_place")
        if self._manifest is None or self._manifest.of is not now:
            self._manifest = self._read_manifest(now)
        # Each step is safe without the ones before it. So a storage that takes no more files still loses the deleted ones,
        # which is what makes room there, and the disk here is still freed.
        failed: StoreError | None = None
        for step in (self._copy_files, self._remove_deleted, self._bring_home, self._write_manifest, self._free):
            try:
                step(now)
            except StoreError as exc:
                failed = failed or exc
        if failed is not None:
            raise failed
        if self._goes_on(now):
            self.trouble = None

    def _copy_files(self, now: Connected) -> None:
        for copy in self._due(now, "sending"):
            self._send(now, copy)
        for copy in self._new(now):
            self._send(now, copy)
            self._write_manifest(now)

    def _remove_deleted(self, now: Connected) -> None:
        for copy in self._due(now, "retiring"):
            self._remove(now, copy)

    def _due(self, now: Connected, state: str) -> Iterator[Copy]:
        """Every row that is due, a batch at a time. Handling a row makes it not due, so this ends."""
        while self._goes_on(now) and (batch := self._files.copies.due(now.library_id, state, limit=_BATCH)):
            for copy in batch:
                if not self._goes_on(now):
                    return
                yield copy

    # ---- new files

    def _new(self, now: Connected) -> Iterator[Copy]:
        """A row for every file whose present bytes are not copied yet. A file is taken only when the metadata cleaner
        passed exactly these bytes, so no copy ever holds a prompt."""
        folder, copies = self._files.folder, self._files.copies
        known = copies.current(now.library_id)
        waiting: list[str] = []
        too_large: set[str] = set()
        unreadable: set[str] = set()
        for name, info in library_files_in(folder):
            copy = known.get(name)
            if info.st_size > MAX_OBJECT_BYTES:
                too_large.add(name)
            elif (seen := self._damaged.get(name)) is not None and seen[:2] == (info.st_size, info.st_mtime_ns) and (
                    self._clock() < seen[2] + DAMAGED_AGAIN_S):
                unreadable.add(name)
            elif copy is None or not is_copy_of(copy, info):
                waiting.append(name)
        for at in range(0, len(waiting), _BATCH):
            batch = waiting[at:at + _BATCH]
            prompt_metadata_migration.strip_cached_assets(
                folder, self._clean_state(), asset_ids=[f"img_{directory_index.stored_digest(name)}" for name in batch],
                stop_event=self._stopping)
            for name in batch:
                if not self._goes_on(now):
                    return
                path = folder / name
                try:
                    before = path.stat()
                except FileNotFoundError:
                    continue
                try:
                    digest = sha256_of(path)
                    after = path.stat()
                    clean = prompt_metadata_migration.passed(self._clean_state(), path)
                except FileNotFoundError:
                    continue        # deleted since
                except OSError:
                    clean = False
                if not clean:
                    unreadable.add(name)
                    self._damaged[name] = (before.st_size, before.st_mtime_ns, self._clock())
                elif _same(before, after):
                    copy = copies.plan(now.library_id, name, digest, after.st_size, modified_ns=after.st_mtime_ns,
                                       clean_version=prompt_metadata_migration.VERSION)
                    if copy is not None:
                        yield copy
        self.held = Held(frozenset(too_large), frozenset(unreadable))

    def _send(self, now: Connected, copy: Copy) -> None:
        copies, path = self._files.copies, self._files.folder / copy.name
        try:
            info = path.stat()
        except FileNotFoundError:
            info = None
        if info is not None and (info.st_size, info.st_mtime_ns) != (copy.size, copy.modified_ns):
            copies.give_up(copy.key)        # other bytes are here now; the next pass sends those
            return
        try:
            if info is None:
                self._missing(now, copy)
                return
            # An earlier try may have arrived although its answer did not.
            if copy.last_sent_at is None or not self._arrived(now, copy):
                if not copies.sent(copy.key):
                    return      # deleted since
                now.store.put(copy.key, path, sha256=copy.sha256, size=copy.size)
                if not self._arrived(now, copy):
                    raise StoreError("wrong_bytes")
        except FileNotFoundError:
            copies.failed(copy.key, None, retry_after=60)       # gone since; the next try looks what the storage has
            return
        except StoreError as exc:
            # This file waits a while in any case, so that one file that never gets through does not stop the others.
            only_this = exc.code in ("wrong_bytes", "too_large")
            copies.failed(copy.key, exc.code, retry_after=min(60 * 2 ** min(copy.tries, 10), 6 * 3600 if only_this else 600))
            if only_this:
                return
            raise
        copies.prove(copy.key, sha256=copy.sha256, size=copy.size)
        self.trouble = None

    def _missing(self, now: Connected, copy: Copy) -> None:
        """The file is not here, and the Library did not delete it (that retires the row): a disk failed, or the folder is
        not mounted. An upload whose answer was lost can then be the only copy there is."""
        copies = self._files.copies
        if copy.last_sent_at is not None and self._arrived(now, copy):
            copies.prove(copy.key, sha256=copy.sha256, size=copy.size)
        elif copy.last_sent_at is None or (
                self._clock() >= copy.last_sent_at + LATE_S and now.store.stat(copy.key) is None):
            copies.give_up(copy.key)
        else:       # it may still arrive; or something else is there, and no better copy exists to replace it with
            copies.failed(copy.key, None, retry_after=600 if self._clock() < copy.last_sent_at + LATE_S else 6 * 3600)

    def _arrived(self, now: Connected, copy: Copy) -> bool:
        return holds(now.store, copy, checks_bytes=now.checks_bytes)

    # ---- deleted files

    def _remove(self, now: Connected, copy: Copy) -> None:
        # First, for a restore must not look for a file that was deleted. But a full storage can refuse the shorter list too,
        # and only the delete makes room for it.
        unlisted = self._unlist(now, copy)
        copies = self._files.copies
        if copy.last_sent_at is not None:
            now.store.delete(copy.key)
            if now.store.stat(copy.key) is not None:
                copies.failed(copy.key, "other", retry_after=3600)
                return
        if not unlisted and not self._unlist(now, copy):
            # The row stays as long as the list there has the key. Without it, the next start would take the list for the
            # newer of the two and ask for a restore.
            copies.failed(copy.key, "full", retry_after=60)
            return
        if not copies.forget(copy.key):
            # Its last upload may still arrive. The row stays until that is over, and the object is deleted once more then.
            copies.failed(copy.key, None, retry_after=max(copy.last_sent_at + LATE_S - self._clock(), 0) + 60
                          if copy.last_sent_at is not None else 3600)

    def _unlist(self, now: Connected, copy: Copy) -> bool:
        """Whether the list on the storage is without this copy now."""
        assert self._manifest is not None
        if copy.key in self._manifest.keys:
            try:
                self._write_manifest(now, at_once=True)
            except StoreError:
                return False
        return True

    # ---- files that must be here

    def _bring_home(self, now: Connected) -> None:
        """Everything, when the owner keeps everything here too. Else only model files, and for a moment the files that an
        older cleaner passed: the next pass cleans and copies those again. Only a little over the owner's limit at a time, or
        they fill the disk before they can go again."""
        until = time.monotonic() + WORK_S
        self.no_room = False
        present = {name: info.st_size for name, info in library_files_in(self._files.folder)}
        size = sum(size for name, size in present.items() if not name.endswith(ALWAYS_HERE))
        for name, copy in self._files.copies.stored_names(now.library_id).items():
            stays = now.keep_here is None or name.endswith(ALWAYS_HERE)
            if name in present or not (stays or copy.clean_version < prompt_metadata_migration.VERSION):
                continue
            if not self._goes_on(now) or time.monotonic() > until:
                return
            if self._clock() < self._not_back.get(name, 0):
                continue
            # Twice its size: the cleaner may write the file anew beside the old one.
            if now.keep_here is not None and not stays and (
                    size >= now.keep_here + PASSING_BYTES
                    or shutil.disk_usage(self._files.folder).free < 2 * copy.size + PASSING_ROOM):
                continue
            try:
                if stays:
                    self._files.bring(name)
                else:
                    self._files.bring_unused(name)
                    size += copy.size
            except FileAway as exc:
                if exc.code == "library_storage_unreachable":
                    raise StoreError("unreachable") from exc       # that is not about this file
                if exc.code == "library_no_room":
                    self.no_room = True
                    continue        # a smaller one may still fit
                self._not_back[name] = self._clock() + DAMAGED_AGAIN_S
                print(f"[library-storage] {name[:12]} could not be brought back: {exc.code}", flush=True)

    # ---- files that need not be here

    def _free(self, now: Connected) -> None:
        """Remove the files that were not used for longest, until the rest is as small as the owner wants. From then on the
        storage has the only copy, so the whole of it is read back first, and a new installation must be able to find it."""
        if now.keep_here is None:
            return
        assert self._manifest is not None
        until = time.monotonic() + WORK_S
        here = {name: info for name, info in library_files_in(self._files.folder) if not name.endswith(ALWAYS_HERE)}
        over = sum(info.st_size for info in here.values()) - now.keep_here
        if over <= 0:
            return
        stored = self._files.copies.stored_names(now.library_id)
        unused_since = self._clock() - UNUSED_S
        used = {name: self._files.last_used(name, info) for name, info in here.items()}
        for name in sorted(here, key=used.__getitem__):
            if over <= 0 or used[name] >= unused_since or not self._goes_on(now) or time.monotonic() > until:
                return
            copy, info = stored.get(name), here[name]
            if (copy is None or not is_copy_of(copy, info) or copy.key not in self._manifest.keys
                    or self._clock() < self._not_freed.get(name, 0)):
                continue
            if not self._whole(now, copy):
                self._repair(now, copy)
            elif self._files.free(now, copy, info, unused_since=unused_since):
                over -= info.st_size

    def _whole(self, now: Connected, copy: Copy) -> bool:
        try:
            return now.store.fetch(copy.key, Nowhere(), size=copy.size) == copy.sha256
        except StoreError as exc:
            if exc.code in ("not_there", "wrong_bytes"):
                return False
            raise

    def _repair(self, now: Connected, copy: Copy) -> None:
        """The storage lost or damaged a copy, and the file is still here: send the same bytes again, to the same key. The
        next try to free the file looks whether that helped."""
        path = self._files.folder / copy.name
        print(f"[library-storage] the copy of {copy.name[:12]} was not whole; it is sent again", flush=True)
        self._not_freed[copy.name] = self._clock() + DAMAGED_AGAIN_S
        try:
            if (sha256_of(path) == copy.sha256 and library_id(now.store) == now.library_id
                    and self._files.copies.sent(copy.key)):
                now.store.put(copy.key, path, sha256=copy.sha256, size=copy.size)
        except FileNotFoundError:
            pass        # deleted since

    # ---- the manifest

    def _read_manifest(self, now: Connected) -> Manifest:
        """What the storage lists, before this process writes a list of its own."""
        text = now.store.read_text(MANIFEST_FILE)
        rows, damaged = listed_in(text, now.library_id) if text is not None else ([], 0)
        keys = frozenset(row["key"] for row in rows)
        if not keys <= self._files.copies.by_key(now.library_id).keys():
            # The databases here are older than the storage, or lost. A new list would make those files unfindable.
            raise StoreError("restore_first")
        if damaged:
            now.store.write_text(f"manifest-unreadable-{int(self._clock())}.json", text or "")      # for whoever repairs it
        return Manifest(now, text or "", keys, {row["key"]: row["sidecar"] for row in rows if row["sidecar"] is not None}, 0)

    def _write_manifest(self, now: Connected, *, at_once: bool = False) -> None:
        """What a new installation needs to have the Library again (gateway/library_restore.py). No prompts, no keys."""
        last = self._manifest
        assert last is not None and last.of is now      # read at the start of the pass
        if not at_once and (not self._goes_on(now) or self._clock() < last.at + MANIFEST_EVERY_S):
            return
        stored = self._files.copies.stored_names(now.library_id)
        # A record that is not here (the folder was lost) stays in the list: it may be the only one that says whose file it is.
        sidecars = {copy.key: found for name, copy in stored.items()
                    if (found := sidecar_in(self._files.folder, name) or last.sidecars.get(copy.key)) is not None}
        text = json.dumps({"version": 1, "library_id": now.library_id, "files": [
            {**{key: value for key, value in asdict(copy).items() if key in MANIFEST_FIELDS},
             "sidecar": sidecars.get(copy.key)} for name, copy in sorted(stored.items())]}, separators=(",", ":"))
        if text != last.text:
            now.store.write_text(MANIFEST_FILE, text)
        self._manifest = Manifest(now, text, frozenset(copy.key for copy in stored.values()), sidecars, self._clock())


# Without the version of the metadata cleaner: whoever restores lets its own cleaner look at every file again.
MANIFEST_FIELDS = ("name", "key", "sha256", "size", "modified_ns")


def listed_in(text: str, library_id: str) -> tuple[list[dict[str, Any]], int]:
    """The rows of a manifest, and how many of its entries are damaged (1 when it cannot be read at all). An entry with only
    a damaged record of the maker is a row without one. It comes from outside. The copier and the restore both read it
    here, so that one never waits for a file that the other cannot see."""
    try:
        found = json.loads(text)
        entries = found["files"]
        if found["version"] != 1 or found["library_id"] != library_id or not isinstance(entries, list):
            return [], 1
    except (ValueError, KeyError, TypeError):
        return [], 1
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    damaged = 0
    for entry in entries:
        if not _good(entry) or seen & {entry["name"], entry["key"]}:
            damaged += 1
            continue
        seen |= {entry["name"], entry["key"]}
        if entry["sidecar"] is not None and owners_of(entry["sidecar"]) is None:
            damaged += 1
            entry = {**entry, "sidecar": None}
        rows.append(entry)
    return rows, damaged


def _good(row: Any) -> bool:
    try:
        return (directory_index.stored_digest(row["name"]) is not None
                and not set("/\0") & set(row["name"] + row["key"].removeprefix("files/"))      # else it could name a file elsewhere
                and re.fullmatch(r"files/[0-9a-f]{32}(\..+)?", row["key"]) is not None
                and re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) is not None
                and type(row["size"]) is int and 0 <= row["size"] <= MAX_OBJECT_BYTES
                and type(row["modified_ns"]) is int and 0 <= row["modified_ns"] < 2 ** 63
                and "sidecar" in row)
    except (KeyError, TypeError, AttributeError):
        return False


def owners_of(record: Any) -> list[str] | None:
    """Who made a file and who may see it, or None when its record is missing or damaged."""
    if not isinstance(record, dict):
        return None
    keys, makers = record.get("owner_key_hashes") or [], record.get("maker_person_ids") or []
    if not all(isinstance(field, list) and all(isinstance(value, str) for value in field) for field in (keys, makers)):
        return None
    return [*keys, *(f"user:{maker}" for maker in makers)]


def is_copy_of(copy: Copy, info: os.stat_result) -> bool:
    """Whether the row is about the bytes that are in the folder now, passed by today's cleaner."""
    return (copy.size, copy.modified_ns, copy.clean_version) == (info.st_size, info.st_mtime_ns, prompt_metadata_migration.VERSION)


def library_files_in(folder: Path) -> Iterator[tuple[str, os.stat_result]]:
    """The media and model files in the folder. A missing folder has none."""
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if directory_index.stored_digest(entry.name) is not None:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            yield entry.name, entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
    except FileNotFoundError:
        return


def _same(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_ino, a.st_size, a.st_mtime_ns) == (b.st_ino, b.st_size, b.st_mtime_ns)


def sha256_of(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def sidecar_in(folder: Path, name: str) -> dict[str, Any] | None:
    """The record of who made the file, or None when there is none here or it is damaged."""
    try:
        found = json.loads((folder / f"{directory_index.stored_digest(name)}.meta.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return found if owners_of(found) is not None else None
