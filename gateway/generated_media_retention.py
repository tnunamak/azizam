"""Retention for gateway-owned media scratch, never for Library assets."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
import fcntl
from functools import partial
import hashlib
from itertools import islice
import logging
import os
from pathlib import Path
import re
import stat
from threading import Lock
import time
from typing import Any, ContextManager, Iterator
from urllib.parse import urlsplit
from uuid import uuid4

from gateway import media_metadata, private_io
from gateway.compat import positive_int_env

_ENGINE_DIR = "azizam-transient"
_NONCE = re.compile(r"[0-9a-f]{32}\Z")
_SPILL_MARKER = ".azizam-owner"
_PREFIX_NAME = re.compile(r"[^.\x00-\x1f][^\x00-\x1f]{0,99}\Z")
_SPILL_NAME = re.compile(r"output_[0-9]+_?\.(?:wav|flac|opus|ogg|mp3|m4a|png|jpe?g|webp)\Z")
# A private_io temporary beside a hash-addressed Library asset or metadata sidecar.
_MEDIA_STAGE_NAME = re.compile(r"\.[0-9a-f]{64}\.(?:meta\.json|[a-z0-9]{1,16})\.[a-z0-9_]{8}\.tmp\Z")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
_LOG = logging.getLogger(__name__)
_UNUSABLE_ROOTS: set[tuple[str, str]] = set()  # already reported in this process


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


def write_asset(cache: Path, name: str, content: bytes) -> None:
    """Publish a complete asset through the same private writer as the gateway."""
    if not _name(name):
        raise ValueError("invalid asset filename")
    private_io.atomic_write_bytes(cache / name, content)


def _require_private(fd: int) -> None:
    fs = os.fstat(fd)
    if fs.st_uid != os.geteuid() or fs.st_mode & 0o077:
        raise PermissionError("media staging directory is not private")


def _same_entry(parent: int, name: str, expected: os.stat_result) -> bool:
    actual = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return (
        stat.S_ISREG(actual.st_mode)
        and (actual.st_dev, actual.st_ino, actual.st_nlink, actual.st_size, actual.st_mtime_ns, actual.st_ctime_ns)
        == (expected.st_dev, expected.st_ino, expected.st_nlink, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns)
    )


@contextmanager
def _staging_cache(cache: Path) -> Iterator[int]:
    """Open the actual cache directory without traversing any configured alias."""
    path = cache.absolute()
    fd = os.open(path.anchor, _DIR_FLAGS)
    try:
        for component in path.parts[1:]:
            child = os.open(component, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        _require_private(fd)
        yield fd
    finally:
        os.close(fd)


def prune_staging(cache: Path, *, now: float | None = None, max_remove: int = 256) -> int:
    """Only unlink old unlocked same-directory stages from private_io writers."""
    cutoff = (time.time() if now is None else now) - positive_int_env("AZIZAM_MEDIA_STAGING_DAYS", 7) * 86400
    removed = 0
    try:
        with _staging_cache(cache) as root, os.scandir(root) as entries:
            for file in entries:
                if removed >= max_remove:
                    break
                name = file.name
                if not (private_io.ATOMIC_STAGE_NAME.fullmatch(name) or _MEDIA_STAGE_NAME.fullmatch(name)):
                    continue
                try:
                    if not file.is_file(follow_symlinks=False):
                        continue
                    fd = os.open(name, _FILE_FLAGS, dir_fd=root)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        entry = os.fstat(fd)
                        if (stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid()
                                and not entry.st_mode & 0o077
                                and entry.st_nlink == 1 and entry.st_mtime < cutoff
                                and _same_entry(root, name, entry)):
                            os.unlink(name, dir_fd=root)
                            removed += 1
                    finally:
                        os.close(fd)
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def local_output_root(configured: str | None, endpoint: str) -> Path | None:
    """An explicitly mapped same-host output directory, not an engine label."""
    if not configured or not Path(configured).is_absolute():
        return None
    try:
        url = urlsplit(endpoint)
        return Path(configured) if url.scheme in {"http", "https"} and url.hostname in {"127.0.0.1", "::1", "localhost"} else None
    except ValueError:
        return None


def _declared_sink(workflow: Mapping[str, Any], binding: Mapping[str, Any], output: str | None) -> str | None:
    """The node that writes this output to the engine's folder under a name the graph spells out, else None."""
    from gateway.engine_protocol.node_graph import node_type

    selectors = binding.get("selectors")
    selector = selectors.get(output) if output is not None and isinstance(selectors, Mapping) else None
    if not isinstance(selector, Mapping) or selector.get("from") != "output_dir":
        return None
    key = selector.get("node")
    node = workflow.get(key) if isinstance(key, str) else None
    if not isinstance(node, Mapping):
        return None
    kind = node_type(node)
    inputs = node.get("inputs")
    prefix = inputs.get("filename_prefix") if isinstance(inputs, Mapping) else None
    return key if isinstance(kind, str) and isinstance(prefix, str) and prefix else None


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
class OutputSpill:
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


def _report_unusable_root(root: Path, error: OSError) -> None:
    """Say once why generated files stay in the engine's folder: the operator turned the clean-up on and would not see it."""
    seen = (str(root), type(error).__name__)
    if seen in _UNUSABLE_ROOTS:
        return
    _UNUSABLE_ROOTS.add(seen)
    reason = error.strerror or str(error)
    _LOG.warning("Generated files are kept twice: the engine's output folder cannot be used for clean-up (%s)", reason)


def tag_spill(
    root: Path, workflow: Mapping[str, Any], binding: Mapping[str, Any], *, output: str | None,
) -> tuple[Mapping[str, Any], OutputSpill | None]:
    """Reserve and lock only the output authorized by reviewed release policy."""
    key = _declared_sink(workflow, binding, output)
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
        _report_unusable_root(root, error)
        return workflow, None
    node = workflow[key]
    result = dict(workflow)
    result[key] = {**node, "inputs": {**node["inputs"], "filename_prefix": f"{_ENGINE_DIR}/{nonce}/output"}}
    return result, OutputSpill(root, nonce, marker)


def private_outputs(root: Path, workflow: Mapping[str, Any], binding: Mapping[str, Any]) -> Mapping[str, Any]:
    """The graph with each declared output written to a folder of this one round, so no other run or program names its files.

    The folder has no marker, so the sweep never removes a file from it: only ``release_copies`` does, after its proof. The
    file keeps the name the workflow gave it, which a download shows."""
    selectors = binding.get("selectors")
    sinks = {key for name in selectors if (key := _declared_sink(workflow, binding, name)) is not None} if isinstance(selectors, Mapping) else set()
    if not sinks:
        return workflow
    nonce = uuid4().hex
    try:
        with _spill_namespace(root, create=True) as ns:
            os.mkdir(nonce, 0o700, dir_fd=ns)
    except OSError as error:
        _report_unusable_root(root, error)
        return workflow
    result = dict(workflow)
    for key in sinks:
        node = workflow[key]
        name = re.split(r"[/\\]", node["inputs"]["filename_prefix"])[-1]
        name = name if _PREFIX_NAME.fullmatch(name) else "output"
        result[key] = {**node, "inputs": {**node["inputs"], "filename_prefix": f"{_ENGINE_DIR}/{nonce}/{name}"}}
    return result


def _owned_file(entry: os.stat_result) -> bool:
    return stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid() and entry.st_nlink == 1


def _old_files(folder: int, cutoff: float) -> tuple[int, int]:
    """How many files past their grace lie in this folder, and their bytes."""
    with os.scandir(folder) as entries:
        found = [entry.stat(follow_symlinks=False) for entry in islice(entries, 64) if entry.name != _SPILL_MARKER]
    sizes = [file.st_size for file in found if stat.S_ISREG(file.st_mode) and file.st_mtime < cutoff]
    return len(sizes), sum(sizes)


def _prune_spill(spill: int, *, cutoff: float, max_remove: int, release: Callable[[str, int, os.stat_result], bool]) -> tuple[int, bool]:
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
                            removed += release(entry.name, fd, before)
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


class OutputSpillSweep:
    """Resume a bounded namespace scan so recent or unsafe entries cannot starve later ones.

    A file past its grace goes only with the proof of ``release_copies``: the Library holds it whole. ``kept`` is the number
    and the bytes of the files past their grace that the last complete scan left in the engine's folder."""

    def __init__(self) -> None:
        self.kept = (0, 0)
        self._left = (0, 0)
        # A file that stays is read once, not at every pass: its digest without the embedded prompt, by the file's identity.
        self._digests: dict[tuple[int, ...], str | None] = {}
        self._seen: dict[tuple[int, ...], str | None] = {}
        self._lock = Lock()
        self._identity: tuple[int, int] | None = None
        self._entries: Any = None

    def _reset(self) -> None:
        if self._entries is not None:
            self._entries.close()
        self._entries = None
        self._identity = None
        self._left = (0, 0)
        self._seen = {}

    def _count(self, folder: int, cutoff: float) -> None:
        files, size = _old_files(folder, cutoff)
        self._left = (self._left[0] + files, self._left[1] + size)

    def _release(self, root: Path, nonce: str, library: Callable[[str], Path | None], lock: ContextManager[Any],
                 name: str, fd: int, found: os.stat_result) -> bool:
        """Remove this old file if the Library holds it. A Library that cannot be read proves nothing."""
        def copy() -> EngineCopy:
            with open(fd, "rb", closefd=False) as file:
                file.seek(0)
                return EngineCopy(root, {"filename": name, "subfolder": f"{_ENGINE_DIR}/{nonce}", "type": "output"}, file.read())

        key = (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)
        digest = self._digests[key] if key in self._digests else library_digest(copy())
        self._seen[key] = digest
        held = library(digest) if digest is not None else None
        return held is not None and release_copies([copy()], {digest: held}, lock=lock) == 1

    def prune(self, root: Path, *, library: Callable[[str], Path | None] = lambda digest: None,
              lock: ContextManager[Any] = nullcontext(), now: float | None = None, max_remove: int = 256, max_scan: int = 1024) -> int:
        """Remove old files that the Library holds; ``library`` gives the Library's file for a digest, else None."""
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
                            self.kept, self._digests = self._left, self._seen
                            self._reset()
                            break
                        if not _NONCE.fullmatch(entry.name):
                            continue
                        try:
                            with _dir(entry.name, parent=ns) as spill:
                                count, empty = _prune_spill(spill, cutoff=cutoff, max_remove=max_remove - removed,
                                                            release=partial(self._release, root, entry.name, library, lock))
                                removed += count
                                self._count(spill, cutoff)
                                if empty:
                                    try:
                                        os.rmdir(entry.name, dir_fd=ns)
                                    except OSError:
                                        pass
                        except FileNotFoundError:  # no marker: a round's own folder, which goes only when it is empty
                            with suppress(OSError):
                                with _dir(entry.name, parent=ns) as folder:
                                    self._count(folder, cutoff)
                                if os.stat(entry.name, dir_fd=ns, follow_symlinks=False).st_mtime < cutoff:
                                    os.rmdir(entry.name, dir_fd=ns)
                        except OSError:
                            continue
            except OSError:
                self._reset()
        return removed


def _read_exact(fd: int, expected_len: int | None, expected_digest: str, *, owned: bool) -> os.stat_result | None:
    """The file's stat when its bytes have this digest (and this length, when one is known), else None."""
    before = os.fstat(fd)
    expected_len = before.st_size if expected_len is None else expected_len
    if (not stat.S_ISREG(before.st_mode) or expected_len <= 0 or before.st_size != expected_len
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


@dataclass(frozen=True)
class EngineCopy:
    """One file the engine reported for a round (its history ``entry``) and the bytes the gateway fetched for it."""

    root: Path
    entry: Mapping[str, Any]
    content: bytes


def library_digest(copy: EngineCopy) -> str | None:
    """The digest the Library would store this file under: its bytes without the embedded prompt. None if it cannot be read."""
    try:
        clean = media_metadata.strip_metadata(copy.content, Path(copy.entry["filename"]).suffix)
    except media_metadata.MediaMetadataError:
        return None
    return hashlib.sha256(clean).hexdigest()


def release_copies(copies: Sequence[EngineCopy], stored: Mapping[str, Path], *, lock: ContextManager[Any]) -> int:
    """Remove the engine's copy of each file that the Library holds whole. ``stored``: the run's Library files by digest.

    The Library stores a file without its embedded prompt, so the proof is that this clean form of the fetched bytes is a
    stored file. A result that was converted, cut out, joined or silenced has no such file, and its original stays. So does
    a file that more than one output names."""
    named = Counter((copy.entry.get("subfolder"), copy.entry.get("filename")) for copy in copies)
    removed = 0
    for copy in copies:
        folder, name = copy.entry.get("subfolder"), copy.entry.get("filename")
        if not isinstance(folder, str) or not _name(name) or named[folder, name] != 1:
            continue
        digest = library_digest(copy)
        if digest in stored:
            with lock:
                removed += remove_copied_output(
                    copy.root, folder.rpartition("/")[2], copy.entry, stored[digest], durable_digest=digest,
                    raw_digest=hashlib.sha256(copy.content).hexdigest(), raw_size=len(copy.content))
    return removed


def remove_copied_output(
    root: Path, nonce: str, descriptor: Mapping[str, Any], durable: Path,
    *, raw_digest: str, raw_size: int, durable_digest: str,
) -> bool:
    """Remove this published job's engine copy, once both files are proven.

    The Library file must hold the bytes its asset id names (``durable_digest``). It is not compared with the engine's
    bytes: the gateway takes the engine's embedded prompt out before it stores a file, so the two usually differ. The
    engine file must hold exactly the bytes the gateway fetched for this job (``raw_digest``, ``raw_size``).
    """
    name = descriptor.get("filename")
    if (not _NONCE.fullmatch(nonce) or descriptor.get("type") != "output"
            or descriptor.get("subfolder") != f"{_ENGINE_DIR}/{nonce}"
            or not _name(name) or raw_size <= 0):
        return False
    try:
        with _dir(durable.parent) as dest_dir, _spill_namespace(root) as namespace:
            with _dir(nonce, parent=namespace) as spill:
                safe = os.open(durable.name, _FILE_FLAGS, dir_fd=dest_dir)
                try:
                    saved = _read_exact(safe, None, durable_digest, owned=False)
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
