"""Retention for gateway-owned media scratch, never for Library assets."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
from itertools import islice
import logging
import os
from pathlib import Path
import re
import stat
from threading import Lock
import time
from typing import Any, Iterator
from urllib.parse import urlsplit
from uuid import uuid4

from gateway import private_io
from gateway.compat import positive_int_env

_STAGE_DIR = ".azizam-media-staging"
_ENGINE_DIR = "azizam-transient"
_STAGE_NAME = re.compile(r"stage-[0-9a-f]{32}\.part\Z")
_NONCE = re.compile(r"[0-9a-f]{32}\Z")
_SAFE_AUDIO_SINKS = frozenset({"SaveAudioAdvanced", "SaveAudio", "SaveAudioMP3"})
_SPILL_MARKER = ".azizam-owner"
_SPILL_NAME = re.compile(r"output_[0-9]+_?\.(?:wav|flac|opus|ogg|mp3|m4a)\Z")
_SPILL_ANNOTATION = "azizam.dev/transient-engine-output"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
_LOG = logging.getLogger(__name__)


@contextmanager
def _dir(path: Path | str, *, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, _DIR_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _name(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 255
            and value not in {".", ".."} and "/" not in value and "\\" not in value and "\0" not in value)


def _private_stage(root: int) -> None:
    try:
        os.mkdir(_STAGE_DIR, 0o700, dir_fd=root)
    except FileExistsError:
        pass


def _require_private(fd: int) -> None:
    fs = os.fstat(fd)
    if fs.st_uid != os.geteuid() or fs.st_mode & 0o077:
        raise PermissionError("media staging directory is not private")


@contextmanager
def _publication_root(cache: Path) -> Iterator[tuple[int, bool]]:
    """Honor the configured cache alias for publishing, never for sweeping."""
    if not cache.exists() and not cache.is_symlink():
        private_io.ensure_private_dir(cache)
    with ExitStack() as stack:
        try:
            root = stack.enter_context(_dir(cache))
        except OSError:
            if not cache.is_symlink():
                raise
            yield stack.enter_context(_dir(cache.resolve(strict=True))), False
            return
        yield root, True


def _atomic_write(root: int, stage: int, name: str, content: bytes) -> None:
    temporary = f"stage-{uuid4().hex}.part" if stage != root else f".media-{uuid4().hex}.part"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=stage)
    try:
        with os.fdopen(fd, "wb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, name, src_dir_fd=stage, dst_dir_fd=root)
            os.fsync(root)
    finally:
        try:
            os.unlink(temporary, dir_fd=stage)
        except FileNotFoundError:
            pass


def write_asset(cache: Path, name: str, content: bytes, *, owner_directory: bool = False) -> None:
    """Cleanup eligibility never decides whether a writable cache can publish."""
    if not _name(name):
        raise ValueError("invalid asset filename")
    with _publication_root(cache) as (root, use_stage), ExitStack() as stack:
        existing = os.fstat(root)
        if existing.st_mode & 0o022:
            # A shared-writable directory cannot protect an atomic file name.
            # Keep the prior owner's cache-hardening behavior, but never let a
            # permission repair make this write eligible for a cleanup pass.
            if existing.st_uid != os.geteuid():
                raise PermissionError("cannot publish in a shared-writable directory owned by another user")
            os.fchmod(root, stat.S_IMODE(existing.st_mode) & ~0o022)
            use_stage = False
        if owner_directory:
            _require_owned_root(root)
        stage = root
        if use_stage:
            try:
                _require_private(root)
                _private_stage(root)
                candidate = stack.enter_context(_dir(_STAGE_DIR, parent=root))
                _require_private(candidate)
                stage = candidate
            except OSError as error:
                _LOG.debug("Private media staging unavailable: %s", type(error).__name__)
        _atomic_write(root, stage, name, content)


def _same_entry(parent: int, name: str, expected: os.stat_result) -> bool:
    actual = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return (
        stat.S_ISREG(actual.st_mode)
        and (actual.st_dev, actual.st_ino, actual.st_nlink, actual.st_size, actual.st_mtime_ns, actual.st_ctime_ns)
        == (expected.st_dev, expected.st_ino, expected.st_nlink, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns)
    )


def prune_staging(cache: Path, *, now: float | None = None, max_remove: int = 256) -> int:
    """Only unlink old unlocked files we created in the private staging namespace."""
    cutoff = (time.time() if now is None else now) - positive_int_env("AZIZAM_MEDIA_STAGING_DAYS", 7) * 86400
    removed = 0
    try:
        with _dir(cache) as root, _dir(_STAGE_DIR, parent=root) as stage:
            _require_private(root)
            _require_private(stage)
            for name in os.listdir(stage):
                if removed >= max_remove:
                    break
                if not _STAGE_NAME.fullmatch(name):
                    continue
                try:
                    fd = os.open(name, _FILE_FLAGS, dir_fd=stage)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        entry = os.fstat(fd)
                        if (stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid()
                                and entry.st_nlink == 1 and entry.st_mtime < cutoff
                                and _same_entry(stage, name, entry)):
                            os.unlink(name, dir_fd=stage)
                            removed += 1
                    finally:
                        os.close(fd)
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def local_audio_root(configured: str | None, endpoint: str) -> Path | None:
    """An explicitly mapped same-host output directory, not an engine label."""
    if not configured or not Path(configured).is_absolute():
        return None
    try:
        url = urlsplit(endpoint)
        return Path(configured) if url.scheme in {"http", "https"} and url.hostname in {"127.0.0.1", "::1", "localhost"} else None
    except ValueError:
        return None


def _declared_sink(workflow: Mapping[str, Any], manifest: Mapping[str, Any], binding: Mapping[str, Any]) -> str | None:
    annotations, selectors = manifest.get("annotations"), binding.get("selectors")
    if not isinstance(annotations, Mapping) or not isinstance(selectors, Mapping):
        return None
    result = annotations.get(_SPILL_ANNOTATION)
    selector = selectors.get(result) if isinstance(result, str) else None
    if not isinstance(selector, Mapping) or selector.get("from") != "output_dir":
        return None
    key = selector.get("node")
    node = workflow.get(key) if isinstance(key, str) else None
    if not isinstance(node, Mapping) or not isinstance(node.get("class_type"), str):
        return None
    inputs = node.get("inputs")
    prefix = inputs.get("filename_prefix") if isinstance(inputs, Mapping) else None
    return key if node["class_type"] in _SAFE_AUDIO_SINKS and isinstance(prefix, str) and prefix else None


def _require_owned_root(root: int) -> None:
    st = os.fstat(root)
    if st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise PermissionError("storage root must be owned by this process and not shared-writable")


@contextmanager
def _spill_namespace(root: Path, *, create: bool = False) -> Iterator[int]:
    with _dir(root) as root_fd:
        _require_owned_root(root_fd)
        if create:
            try:
                os.mkdir(_ENGINE_DIR, 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
        with _dir(_ENGINE_DIR, parent=root_fd) as ns:
            _require_private(ns)
            yield ns


@dataclass
class AudioSpill:
    root: Path
    nonce: str
    marker: int

    def close(self) -> None:
        if self.marker < 0:
            return
        try:
            os.utime(self.marker)
        except OSError:
            pass
        finally:
            os.close(self.marker)
            self.marker = -1


def tag_audio_spill(
    root: Path, workflow: Mapping[str, Any], manifest: Mapping[str, Any], binding: Mapping[str, Any],
) -> tuple[Mapping[str, Any], AudioSpill | None]:
    """Reserve and lock only the manifest's explicitly disposable output."""
    key = _declared_sink(workflow, manifest, binding)
    if key is None:
        return workflow, None
    marker = -1
    try:
        with _spill_namespace(root, create=True) as ns:
            nonce = uuid4().hex
            os.mkdir(nonce, 0o700, dir_fd=ns)
            with _dir(nonce, parent=ns) as spill:
                marker = os.open(_SPILL_MARKER, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=spill)
                fcntl.flock(marker, fcntl.LOCK_EX)
    except OSError as error:
        if marker >= 0:
            os.close(marker)
        _LOG.debug("Engine scratch unavailable: %s", type(error).__name__)
        return workflow, None
    node = workflow[key]
    result = dict(workflow)
    result[key] = {**node, "inputs": {**node["inputs"], "filename_prefix": f"{_ENGINE_DIR}/{nonce}/output"}}
    return result, AudioSpill(root, nonce, marker)


def _owned_file(entry: os.stat_result) -> bool:
    return stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid() and entry.st_nlink == 1


def _prune_spill(spill: int, *, cutoff: float, max_remove: int) -> tuple[int, bool]:
    _require_private(spill)
    marker = os.open(_SPILL_MARKER, _FILE_FLAGS, dir_fd=spill)
    removed = 0
    try:
        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lease = os.fstat(marker)
        if not _owned_file(lease) or lease.st_mode & 0o077 or lease.st_mtime >= cutoff:
            return 0, False
        # Never recurse or touch unknown names, unclaimed folders, link targets or
        # a recently written file from a job the caller has abandoned.
        with os.scandir(spill) as entries:
            for entry in islice(entries, 64):
                if removed >= max_remove:
                    break
                if not _SPILL_NAME.fullmatch(entry.name):
                    continue
                try:
                    fd = os.open(entry.name, _FILE_FLAGS, dir_fd=spill)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        before = os.fstat(fd)
                        if _owned_file(before) and before.st_mtime < cutoff and _same_entry(spill, entry.name, before):
                            os.unlink(entry.name, dir_fd=spill)
                            removed += 1
                    finally:
                        os.close(fd)
                except OSError:
                    continue
        with os.scandir(spill) as entries:
            empty = all(entry.name == _SPILL_MARKER for entry in islice(entries, 2))
        if empty and _same_entry(spill, _SPILL_MARKER, lease):
            os.unlink(_SPILL_MARKER, dir_fd=spill)
            return removed, True
        return removed, False
    finally:
        os.close(marker)


class AudioSpillSweep:
    """Resume a bounded namespace scan so recent or unsafe entries cannot starve later ones."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._identity: tuple[int, int] | None = None
        self._entries: Any = None

    def _reset(self) -> None:
        if self._entries is not None:
            self._entries.close()
        self._entries = None
        self._identity = None

    def prune(self, root: Path, *, now: float | None = None, max_remove: int = 256, max_scan: int = 1024) -> int:
        cutoff = (time.time() if now is None else now) - positive_int_env("AZIZAM_MEDIA_SPILL_DAYS", 7) * 86400
        removed = 0
        with self._lock:
            try:
                with _spill_namespace(root) as ns:
                    opened = os.fstat(ns)
                    identity = (opened.st_dev, opened.st_ino)
                    if self._identity != identity:
                        self._reset()
                        self._entries = os.scandir(ns)
                        self._identity = identity
                    for _ in range(max_scan):
                        if removed >= max_remove:
                            break
                        entry = next(self._entries, None)
                        if entry is None:
                            self._reset()
                            break
                        if not _NONCE.fullmatch(entry.name):
                            continue
                        try:
                            with _dir(entry.name, parent=ns) as spill:
                                count, empty = _prune_spill(spill, cutoff=cutoff, max_remove=max_remove - removed)
                                removed += count
                                if empty:
                                    try:
                                        os.rmdir(entry.name, dir_fd=ns)
                                    except OSError:
                                        pass
                        except OSError:
                            continue
            except OSError:
                self._reset()
        return removed


def _read_exact(fd: int, expected_len: int, expected_digest: str, *, owned: bool) -> os.stat_result | None:
    before = os.fstat(fd)
    if (not stat.S_ISREG(before.st_mode) or before.st_size != expected_len
            or (owned and (before.st_uid != os.geteuid() or before.st_nlink != 1))):
        return None
    digest = hashlib.sha256()
    remaining = expected_len
    while remaining:
        block = os.read(fd, min(1024 * 1024, remaining))
        if not block:
            return None
        remaining -= len(block)
        digest.update(block)
    after = os.fstat(fd)
    if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            or digest.hexdigest() != expected_digest):
        return None
    return after


def remove_copied_audio(
    root: Path, nonce: str, descriptor: Mapping[str, Any], durable: Path,
    *, raw_digest: str, raw_size: int,
) -> bool:
    """Remove only this published job's proven byte-for-byte local duplicate."""
    name = descriptor.get("filename")
    if (not _NONCE.fullmatch(nonce) or descriptor.get("type") != "output"
            or descriptor.get("subfolder") != f"{_ENGINE_DIR}/{nonce}"
            or not _name(name) or not name.startswith("output_") or raw_size <= 0):
        return False
    try:
        with _dir(durable.parent) as dest_dir, _spill_namespace(root) as namespace:
            with _dir(nonce, parent=namespace) as spill:
                safe = os.open(durable.name, _FILE_FLAGS, dir_fd=dest_dir)
                try:
                    saved = _read_exact(safe, raw_size, raw_digest, owned=False)
                    if saved is None:
                        return False
                    fd = os.open(name, _FILE_FLAGS, dir_fd=spill)
                    try:
                        found = _read_exact(fd, raw_size, raw_digest, owned=True)
                        if (found is None or (saved.st_dev, saved.st_ino) == (found.st_dev, found.st_ino)
                                or not _same_entry(dest_dir, durable.name, saved)
                                or not _same_entry(spill, name, found)):
                            return False
                        os.fsync(safe)
                        os.fsync(dest_dir)
                        if not _same_entry(dest_dir, durable.name, saved) or not _same_entry(spill, name, found):
                            return False
                        os.unlink(name, dir_fd=spill)
                    finally:
                        os.close(fd)
                finally:
                    os.close(safe)
            try:
                os.rmdir(nonce, dir_fd=namespace)
            except OSError:
                pass  # Other files from the graph were never authorized by this result.
        return True
    except OSError as error:
        _LOG.info("Engine output duplicate kept: %s", type(error).__name__)
        return False
