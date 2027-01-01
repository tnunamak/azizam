"""Answers for one Library file: is it kept, how large is it, give me the real file (docs/design/LIBRARY_STORAGE.md, 4.3).

A Library file is in the media folder, or on the owner's storage, or both. Code that asks the folder alone takes a file
that is only on the storage for a deleted one, so it asks here instead. ``path`` is always the file's place in the media
folder. For a path outside that folder, or with no storage connected, each function does what the folder alone says.

Nothing here decides who may read a file.
"""

from __future__ import annotations

import json
import os
import shutil
import stat as stat_module
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from gateway import directory_index, private_io
from gateway.library_copies import Copy, LibraryCopies
from gateway.library_store import LibraryStore, Nowhere, StoreError
from gateway.prompt_metadata_migration import CACHE_MUTATION_LOCK
from gateway.public_failure import PublicFailure

LIBRARY_FILE = "library.json"
FREE_BYTES_KEPT = 1024 ** 3     # a fetch never takes the last of the disk
SILENT_S = 30       # after no connection could be made, readers are told so at once for this long


class FileAway(PublicFailure):
    """The file is in the Library, but it cannot be opened now."""


@dataclass(frozen=True)
class Kept:
    size: int
    modified_ns: int
    changed_ns: int     # when it got its present bytes in the folder; for a file that is not there, when they were made
    here: bool


@dataclass(frozen=True)
class Connected:
    """The storage in use. ``library_id`` is what its ``library.json`` says; copies under another id are not in it.
    ``keep_here`` is how many bytes of the Library may stay in the folder as well; None: all of it."""

    store: LibraryStore
    library_id: str
    checks_bytes: bool
    keep_here: int | None = None


class LibraryFiles:
    def __init__(self, folder: Callable[[], Path], copies: Callable[[], LibraryCopies]) -> None:
        self._folder, self._copies = folder, copies
        self._fetching = [threading.Lock() for _ in range(64)]      # one fetch per file, however many ask
        self._using = threading.Lock()
        self._used: dict[str, float] = {}       # when a reader last asked for a file, by name
        self._brought: set[str] = set()         # files that the copier fetched for itself: nobody asked for those yet
        self.staying = threading.Lock()     # held while a change of the connection counts on the files that are here
        self.connected: Connected | None = None
        self._silent: tuple[Connected, float] | None = None     # the storage that could not be reached, and until when

    @property
    def folder(self) -> Path:
        return self._folder()

    @property
    def copies(self) -> LibraryCopies:
        return self._copies()

    def stored(self, name: str) -> Copy | None:
        now = self.connected
        return None if now is None else self.copies.stored_names(now.library_id).get(name)

    def stored_name(self, digest: str) -> str | None:
        now = self.connected
        return None if now is None else self.copies.stored_digests(now.library_id).get(digest)

    def bring(self, name: str, *, somebody_waits: bool = False) -> None:
        """Put the stored copy back in the folder. Nothing happens when the file is here, or when no copy exists. When
        ``somebody_waits``, a storage that could not be reached a moment ago is not tried again: each try takes up to 15
        seconds and a thread, and one page can ask for dozens of files."""
        path = self.folder / name
        with self._fetching[hash(name) % len(self._fetching)]:
            for _ in range(3):      # a newer copy can take this one's place while it is on its way
                copy, now = self.stored(name), self.connected
                if copy is None or now is None or path.exists():
                    return
                if somebody_waits and self._silent is not None and self._silent[0] is now and time.monotonic() < self._silent[1]:
                    raise FileAway("library_storage_unreachable", 503, retry_after=SILENT_S)
                if self._fetch(now, copy, path):
                    return
        raise FileAway("library_storage_unreachable", 503, retry_after=5)

    def ready(self, name: str) -> bool:
        """Whether the file can be opened: it is here, or the storage has exactly its bytes. False when no copy is known."""
        copy, now = self.stored(name), self.connected
        if copy is None or now is None or (self.folder / name).exists():
            return (self.folder / name).exists()
        try:
            whole = holds(now.store, copy, checks_bytes=now.checks_bytes)
            if not whole and now.store.stat(copy.key) is None:
                raise StoreError("not_there")
        except StoreError as exc:
            raise self._failure(now, exc) from exc
        if not whole:
            raise FileAway("library_file_damaged", 502)
        return True

    def asked_for(self, name: str) -> bool:
        """Whether the file is here. Whoever asks is about to open it, so it stays for a while."""
        with self._using:
            self._used[name] = time.time()
            self._brought.discard(name)
            return (self.folder / name).exists()

    def bring_unused(self, name: str) -> None:
        """Bring a file for the copier. That is no use of it, so it is the first to go again, also after the cleaner wrote it
        anew."""
        with self._using:
            self._brought.add(name)
        self.bring(name)

    def last_used(self, name: str, info: os.stat_result) -> float:
        """When a reader last asked for the file, or else since when its present bytes are in the folder."""
        since = 0 if name in self._brought else info.st_ctime
        return max(since, self._used.get(name, 0))

    def free(self, now: Connected, copy: Copy, info: os.stat_result, *, unused_since: float) -> bool:
        """Remove a file from the folder and leave it on the storage. The caller just read the whole stored copy back.
        Nothing happens when anything changed since ``info`` was taken: the file, its copy, the storage, or its last use."""
        path = self.folder / copy.name
        with self.staying, CACHE_MUTATION_LOCK, self._using:
            try:
                here = path.stat()
            except FileNotFoundError:
                return False
            stored = self.copies.stored(now.library_id, copy.name)
            if (self.connected is not now or stored is None or stored.key != copy.key
                    or (here.st_ino, here.st_size, here.st_ctime_ns) != (info.st_ino, info.st_size, info.st_ctime_ns)
                    or self.last_used(copy.name, here) >= unused_since):
                return False
            path.unlink()
            self._used.pop(copy.name, None)
            self._brought.discard(copy.name)
            return True

    def _fetch(self, now: Connected, copy: Copy, path: Path) -> bool:
        if shutil.disk_usage(self.folder).free < copy.size + FREE_BYTES_KEPT:
            raise FileAway("library_no_room", 507)
        with private_io.staged(path) as (handle, temporary):
            self._read(now, copy, handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.utime(temporary, ns=(copy.modified_ns, copy.modified_ns))
            with CACHE_MUTATION_LOCK:
                # A delete may have come between. Then this file must not come back.
                current = self.copies.stored(now.library_id, copy.name)
                if current is None or current.key != copy.key:
                    return current is None
                if not path.exists():
                    os.replace(temporary, path)
        private_io.sync_directory(path.parent)
        return True

    def _read(self, now: Connected, copy: Copy, target: BinaryIO) -> None:
        try:
            found = now.store.fetch(copy.key, target, size=copy.size)
        except StoreError as exc:
            raise self._failure(now, exc) from exc
        if found != copy.sha256:
            raise FileAway("library_file_damaged", 502)

    def _failure(self, now: Connected, exc: StoreError) -> FileAway:
        if exc.no_connection:
            self._silent = (now, time.monotonic() + SILENT_S)
        if exc.code == "wrong_bytes":
            return FileAway("library_file_damaged", 502)
        if exc.code == "not_there":
            # Only the right place can say that a file is lost: a bucket that was replaced, or that is not mounted,
            # answers "not there" for everything.
            try:
                if library_id(now.store) == now.library_id:
                    return FileAway("library_file_lost", 410)
            except StoreError:
                pass
        return FileAway("library_storage_unreachable", 503, retry_after=30)


def library_id(store: LibraryStore) -> str | None:
    """The id of the Library a storage holds, or None when it holds none."""
    text = store.read_text(LIBRARY_FILE)
    if text is None:
        return None
    try:
        found = json.loads(text)["library_id"]
    except (ValueError, KeyError, TypeError):
        raise StoreError("other") from None
    if not isinstance(found, str) or not found:
        raise StoreError("other")
    return found


def holds(store: LibraryStore, copy: Copy, *, checks_bytes: bool) -> bool:
    """Whether the storage holds exactly these bytes: by its own checksum when it can be trusted to check one, else by
    reading them back."""
    found = store.stat(copy.key)
    if found is None or found.size != copy.size:
        return False
    if checks_bytes and found.sha256 is not None:
        return found.sha256 == copy.sha256
    return store.fetch(copy.key, Nowhere(), size=copy.size) == copy.sha256


# The Library of this gateway. None until it starts, and in a test that has no Library.
_files: LibraryFiles | None = None


def use(files: LibraryFiles | None) -> None:
    global _files
    _files = files


def _of(path: Path) -> LibraryFiles | None:
    files = _files
    return files if files is not None and files.connected is not None and path.parent == files.folder else None


def stat(path: Path | None) -> Kept | None:
    """What is known of the file without opening it; None when it is not kept anywhere."""
    if path is None:
        return None
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        files = _of(path)
        copy = files.stored(path.name) if files is not None else None
        return Kept(copy.size, copy.modified_ns, copy.modified_ns, False) if copy is not None else None
    return Kept(info.st_size, info.st_mtime_ns, info.st_ctime_ns, True) if stat_module.S_ISREG(info.st_mode) else None


def kept(path: Path | None) -> bool:
    return stat(path) is not None


def here(path: Path) -> Path:
    """The same path, with the file in the folder. It is fetched first when it is only on the storage, which can take
    seconds: never call this on the event loop. A file that is kept nowhere is left for the caller's own open to refuse."""
    files = _files
    if files is not None and path.parent == files.folder and not files.asked_for(path.name) and files.connected is not None:
        files.bring(path.name, somebody_waits=True)
    return path


def read(path: Path) -> bytes:
    return here(path).read_bytes()


def stored_name(folder: Path, digest: str) -> str | None:
    """The name of the file with this public digest when the storage has it, whatever its ending."""
    files = _files
    return files.stored_name(digest) if files is not None and files.connected is not None and folder == files.folder else None


def names(folder: Path, listed: frozenset[str] | list[str]) -> frozenset[str]:
    """``listed``, the names in the folder, with the names of the files that are only on the storage."""
    files = _files
    if files is None or files.connected is None or folder != files.folder:
        return frozenset(listed)
    return frozenset(listed).union(files.copies.stored_names(files.connected.library_id))


def let_go(path: Path) -> None:
    """The Library is deleting this file, under its lock. Its copies are marked first, so that a crash after this line
    still removes them. With no storage connected they are marked too: they go when it is connected again."""
    files = _files
    if files is not None and path.parent == files.folder and directory_index.stored_digest(path.name) is not None:
        files.copies.retire_name(path.name)
