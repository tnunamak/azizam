"""Run existing tests with every Library file only on the owner's storage (docs/design/LIBRARY_STORAGE.md, 10).

    scripts/run-hermetic-pytest.sh -p tests.support.library_away tests/test_me_media.py …

Before each request to a gateway in the test, and when the Library is first asked about a folder during it, every media
and model file in the folder is moved to a storage in memory. A reader that asks the folder alone then finds nothing.
A file that is fetched on the event loop fails the test. A test that looks in the folder itself, or replaces a reader,
fails here for that reason only: read the failure before you believe it.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import shutil
import tempfile
import threading
import traceback
from pathlib import Path

import pytest
from fastapi import FastAPI

from gateway import library_files
from gateway.library_copies import LibraryCopies
from gateway.library_files import Connected, LibraryFiles
from gateway.library_store import StoreError
from gateway.library_sync import ALWAYS_HERE, library_files_in

ID = "away"


class Memory:
    """A storage that only this process can reach."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def fetch(self, key, target, *, size):
        if key not in self.objects:
            raise StoreError("not_there")
        target.write(self.objects[key])
        return hashlib.sha256(self.objects[key]).hexdigest()

    def read_text(self, key):
        return '{"library_id": "away"}' if key == library_files.LIBRARY_FILE else None


class Away(LibraryFiles):
    def __init__(self, folder: Path, database: Path) -> None:
        copies = LibraryCopies(database)
        super().__init__(lambda: folder, lambda: copies)
        self.store = Memory()
        self.connected = Connected(self.store, ID, True)  # type: ignore[arg-type]
        self.fetched_on_the_loop: list[str] = []

    def bring(self, name: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            if self.stored(name) is not None:
                self.fetched_on_the_loop.append(
                    name + "\n" + "".join(traceback.format_stack(limit=12)[:-2]))
        super().bring(name)

    def free(self) -> None:
        for name, info in list(library_files_in(self.folder)):
            if name.endswith(ALWAYS_HERE):
                continue
            path = self.folder / name
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            row = self.copies.plan(ID, name, digest, len(data), modified_ns=info.st_mtime_ns, clean_version=0)
            if row is not None:
                self.store.objects[row.key] = data
                assert self.copies.prove(row.key, sha256=digest, size=len(data))
            path.unlink()


class Everywhere:
    """One Library per folder, made when a test first uses the folder."""

    def __init__(self, databases: Path) -> None:
        self.databases, self.by_folder, self.freed = databases, {}, set()
        self.lock = threading.RLock()

    def at(self, folder: Path) -> Away:
        with self.lock:
            files = self.by_folder.get(folder)
            if files is None:
                files = self.by_folder[folder] = Away(folder, self.databases / f"{len(self.by_folder)}.db")
            if folder not in self.freed:
                self.freed.add(folder)
                files.free()
            return files

    def request(self) -> None:
        import proxy

        with self.lock:
            self.freed.clear()
            for folder in {*self.by_folder, Path(proxy.IMAGE_CACHE_DIR)}:
                self.at(folder)


@pytest.fixture(autouse=True)
def library_away():
    # A patcher of its own: the test's own one must be undone first, as without this plugin.
    monkeypatch = pytest.MonkeyPatch()
    # Not tmp_path: some tests compare everything in theirs.
    databases = Path(tempfile.mkdtemp(prefix="library-away-"))
    everywhere = Everywhere(databases)

    def in_its_folder(name: str, folder_of):
        original = getattr(library_files, name)

        @functools.wraps(original)
        def wrapped(first, *rest):
            if first is None:
                return original(first, *rest)
            with everywhere.lock:
                before, library_files._files = library_files._files, everywhere.at(folder_of(Path(first)))
                try:
                    return original(first, *rest)
                finally:
                    library_files._files = before
        monkeypatch.setattr(library_files, name, wrapped)

    for name in ("stat", "here", "let_go"):
        in_its_folder(name, lambda path: path.parent)
    for name in ("stored_name", "names"):
        in_its_folder(name, lambda folder: folder)

    answer = FastAPI.__call__

    async def away_then_answer(self, scope, receive, send):
        if scope["type"] == "http":
            everywhere.request()
        return await answer(self, scope, receive, send)

    monkeypatch.setattr(FastAPI, "__call__", away_then_answer)
    yield everywhere
    monkeypatch.undo()
    on_loop = [name for files in everywhere.by_folder.values() for name in files.fetched_on_the_loop]
    for files in everywhere.by_folder.values():
        files.copies.close()
    shutil.rmtree(databases)
    assert not on_loop, "fetched on the event loop, where every other request waits for it:\n" + "\n".join(on_loop)
