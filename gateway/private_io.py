"""Create private content files and same-directory replacements."""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO


# Keep recognizing abandoned stages from the previous writer.
_STAGE_PREFIX = ".azizam-atomic-write-"
ATOMIC_STAGE_NAME = re.compile(re.escape(_STAGE_PREFIX) + r"[0-9a-f]{32}\.tmp\Z")


def ensure_private_dir(path: Path | str) -> Path:
    """Create ``path`` with mode 0700 and tighten that directory if it exists."""
    path = Path(path)
    original = path
    # Resolve deployment aliases (for example a symlinked home), but never the leaf.
    path = Path(os.path.realpath(path.parent)) / path.name
    if path.is_symlink():
        raise NotADirectoryError(path)
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        _set_private_directory_mode(directory)
    if path.exists():
        _set_private_directory_mode(path)
    return original


def _set_private_directory_mode(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def create_private_file(path: Path | str) -> Path:
    """Exclusively create an empty mode-0600 file for writers such as SQLite."""
    path = Path(path)
    ensure_private_dir(path.parent)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return path


def prepare_private_database(path: Path | str) -> Path:
    """Privately precreate a new SQLite database; leave existing database modes alone."""
    path = Path(path)
    ensure_private_dir(path.parent)
    if path.exists():
        return path
    try:
        return create_private_file(path)
    except FileExistsError:
        # Another initializer won the create race. This was absent at entry, so
        # validate and tighten only the newly-created concurrent result.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileExistsError(path)
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        return path


def _stage(path: Path) -> tuple[int, Path]:
    ensure_private_dir(path.parent)
    while True:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.fchmod(fd, 0o600)
            # A writer suspended between create and lock may wake after the janitor
            # reaped the still-empty stage. Never write to a vanished pathname.
            if os.fstat(fd).st_nlink == 1:
                return fd, temporary
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            finally:
                os.close(fd)
            raise
        os.close(fd)


def sync_directory(path: Path | str) -> None:
    """Make the names in a directory survive a power cut."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def staged(path: Path | str) -> Iterator[tuple[BinaryIO, Path]]:
    """A private, locked temporary file beside ``path``. The caller renames it, or it is removed at the end."""
    fd, temporary = _stage(Path(path))
    try:
        with os.fdopen(fd, "wb") as handle:
            yield handle, temporary
    finally:
        temporary.unlink(missing_ok=True)


def atomic_write_bytes(path: Path | str, content: bytes, *, durable: bool = False) -> Path:
    """Atomically replace ``path`` with bytes in a private same-directory file. ``durable``: when this returns, the bytes
    and the name survive a power cut."""
    path = Path(path)
    with staged(path) as (handle, temporary):
        handle.write(content)
        handle.flush()
        if durable:
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    if durable:
        sync_directory(path.parent)
    return path


def atomic_write_text(path: Path | str, content: str, *, encoding: str = "utf-8", durable: bool = False) -> Path:
    return atomic_write_bytes(path, content.encode(encoding), durable=durable)


def atomic_copy_stream(source: BinaryIO, target: Path | str, *, durable: bool = False) -> Path:
    """Copy an open binary stream, from its start, into a private atomic replacement of ``target``."""
    target = Path(target)
    with staged(target) as (target_file, temporary):
        source.seek(0)
        shutil.copyfileobj(source, target_file)
        target_file.flush()
        if durable:
            os.fsync(target_file.fileno())
        os.replace(temporary, target)
    if durable:
        sync_directory(target.parent)
    return target


def atomic_copy_file(source: Path | str, target: Path | str) -> Path:
    """Copy a file into a private atomic replacement without preserving its mode."""
    with Path(source).open("rb") as source_file:
        return atomic_copy_stream(source_file, target)


def copy_private_tree(source: Path | str, target: Path | str) -> Path:
    """Copy regular files and directories without following symlinks or source modes."""
    source, target = Path(source), Path(target)
    ensure_private_dir(target)
    for current, dirnames, filenames in os.walk(source, topdown=True, followlinks=False):
        current_path = Path(current)
        relative = current_path.relative_to(source)
        destination_dir = target / relative
        ensure_private_dir(destination_dir)
        dirnames[:] = [name for name in dirnames if not (current_path / name).is_symlink()]
        for name in filenames:
            source_file = current_path / name
            if source_file.is_symlink() or not source_file.is_file():
                continue
            atomic_copy_file(source_file, destination_dir / name)
    return target
