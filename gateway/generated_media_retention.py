"""Retention for gateway-owned media scratch, never for Library assets."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import stat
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
_SAFE_AUDIO_SINK = {
    ("SaveAudioAdvanced", "audio/ace-music-v1-flash"),
    ("SaveAudio", "audio/sa3-sfx"),
    ("SaveAudioMP3", "audio/yue2-song"),
}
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


def write_asset(cache: Path, name: str, content: bytes) -> None:
    """Publish a complete asset atomically; staging names are never served."""
    if not _name(name):
        raise ValueError("invalid asset filename")
    private_io.ensure_private_dir(cache)
    with _dir(cache) as root:
        _private_stage(root)
        with _dir(_STAGE_DIR, parent=root) as stage:
            _require_private(stage)
            temporary = f"stage-{uuid4().hex}.part"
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
    except FileNotFoundError:
        pass
    return removed


def local_audio_root(configured: str | None, endpoint: str, adapter_label: str) -> Path | None:
    """The opt-in mapping is for an explicitly identified same-host ComfyUI only."""
    if not configured or not Path(configured).is_absolute() or "comfyui" not in adapter_label.casefold():
        return None
    try:
        url = urlsplit(endpoint)
        return Path(configured) if url.scheme in {"http", "https"} and url.hostname in {"127.0.0.1", "::1", "localhost"} else None
    except ValueError:
        return None


def tag_audio_spill(workflow: Mapping[str, Any]) -> tuple[Mapping[str, Any], str | None]:
    """Give one supported built-in output a unique gateway-only directory."""
    edits = []
    for key, node in workflow.items():
        if not isinstance(node, Mapping) or not isinstance(node.get("inputs"), Mapping):
            continue
        kind, original = node.get("class_type"), node["inputs"].get("filename_prefix")
        if isinstance(kind, str) and isinstance(original, str) and (kind, original) in _SAFE_AUDIO_SINK:
            edits.append((key, node))
    if len(edits) != 1:
        return workflow, None
    key, node = edits[0]
    nonce = uuid4().hex
    result = dict(workflow)
    result[key] = {**node, "inputs": {**node["inputs"], "filename_prefix": f"{_ENGINE_DIR}/{nonce}/output"}}
    return result, nonce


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
        with _dir(durable.parent) as dest_dir, _dir(root) as root_fd, _dir(_ENGINE_DIR, parent=root_fd) as namespace:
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
        _LOG.info("ComfyUI duplicate kept: %s", type(error).__name__)
        return False
