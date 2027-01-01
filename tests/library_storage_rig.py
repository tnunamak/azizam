"""A media folder, a storage on this computer, and the copier between them, for tests."""
from __future__ import annotations

import hashlib
import io
import json
import struct
from contextlib import contextmanager
from pathlib import Path

from PIL import Image
from PIL.PngImagePlugin import PngInfo

from gateway import library_files
from gateway.library_copies import LibraryCopies
from gateway.library_files import LIBRARY_FILE, Connected, LibraryFiles
from gateway.library_store import Place, S3Store
from gateway.library_sync import LibrarySync
from tests.support.fake_upstream.object_storage import FakeObjectStorage

PROMPT = "a prompt nobody may read"


def png(shade: int = 0, prompt: str | None = None) -> bytes:
    out, text = io.BytesIO(), PngInfo()
    if prompt:
        text.add_text("prompt", prompt)
    Image.new("RGB", (8, 8), (shade, 0, 0)).save(out, "PNG", pnginfo=text)
    return out.getvalue()


def jpg(shade: int = 0) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (shade, 0, 0)).save(out, "JPEG")
    return out.getvalue()


def flac(tail: bytes = b"sound") -> bytes:
    return b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(34) + b"\xff\xf8" + tail


def glb(name: str = "a") -> bytes:
    text = json.dumps({"asset": {"version": "2.0"}, "scenes": [{"name": name}]}).encode()
    text += b" " * (-len(text) % 4)
    return struct.pack("<4sII", b"glTF", 2, 20 + len(text)) + struct.pack("<I4s", len(text), b"JSON") + text


class Clock:
    now = 2_000_000_000.0

    def __call__(self) -> float:
        return self.now


class Rig:
    def __init__(self, root: Path, storage: FakeObjectStorage) -> None:
        self.folder, self.storage, self.clock = root / "media", storage, Clock()
        self.folder.mkdir()
        self.copies = LibraryCopies(root / "library_copies.db", clock=self.clock)
        self.files = LibraryFiles(lambda: self.folder, lambda: self.copies)
        self.sync = LibrarySync(self.files, lambda: root / "clean.db", clock=self.clock)
        self.store = S3Store(Place(storage.endpoint, storage.bucket, "library"), storage.access_key, storage.secret_key,
                             connect_s=1, read_s=2, attempts=1)
        self.now = Connected(self.store, "library-1", True, keep_here=10 ** 12)

    def connect(self) -> None:
        self.store.write_text(LIBRARY_FILE, json.dumps({"library_id": "library-1"}))
        self.files.connected = self.now

    def add(self, content: bytes, ending: str) -> Path:
        path = self.folder / f"{hashlib.sha256(content).hexdigest()}{ending}"
        path.write_bytes(content)
        return path

    def run(self) -> None:
        self.sync.run_once(self.now)

    def stored(self) -> dict[str, bytes]:
        """What the storage holds of files, by its key there."""
        return {key.removeprefix("library/"): data for key, data in self.storage.objects.items() if "/files/" in key}

    def names(self) -> set[str]:
        return set(self.copies.stored_names("library-1"))

    def leave_only_there(self, *paths: Path) -> None:
        for path in paths:
            assert path.name in self.names()
            path.unlink()


@contextmanager
def rig(root: Path):
    with FakeObjectStorage() as storage:
        made, before = Rig(root, storage), library_files._files
        library_files.use(made.files)
        try:
            yield made
        finally:
            library_files.use(before)       # the gateway's own, when an earlier test loaded it
            made.copies.close()
