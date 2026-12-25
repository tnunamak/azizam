"""Retention for gateway-owned media scratch, never for Library assets."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
import fcntl
from functools import cached_property, partial
import hashlib
from itertools import islice
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
from threading import Lock
import time
from typing import Any, ContextManager, Iterator, NamedTuple
from urllib.parse import urlsplit
from uuid import uuid4

from gateway import media_metadata, private_io
from gateway.compat import positive_int_env

_ENGINE_DIR = "azizam-transient"
_NONCE = re.compile(r"[0-9a-f]{32}\Z")
_SPILL_MARKER = ".azizam-owner"
# Says which Library files a run stored for each engine file beside it. Empty from the start: a run that stored nothing says so.
_RESULTS_NOTE = ".azizam-results"
_OURS = frozenset({_SPILL_MARKER, _RESULTS_NOTE})
_MAX_NOTE = 4 * 1024 * 1024
_PREFIX_NAME = re.compile(r"[^.\x00-\x1f][^\x00-\x1f]{0,99}\Z")
_SPILL_NAME = re.compile(r"output_[0-9]+_?\.(?:wav|flac|opus|ogg|mp3|m4a|png|jpe?g|webp)\Z")
# A private_io temporary beside a hash-addressed Library asset or metadata sidecar.
_MEDIA_STAGE_NAME = re.compile(r"\.[0-9a-f]{64}\.(?:meta\.json|[a-z0-9]{1,16})\.[a-z0-9_]{8}\.tmp\Z")
# A clean copy that is not yet in the place of the engine's file. One that a crash left goes at the next pass.
_CLEAN_STAGE = re.compile(r"\.clean-[0-9a-f]{32}\.tmp\Z")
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


def _start_note(folder: int) -> None:
    os.close(os.open(_RESULTS_NOTE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder))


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
                _start_note(spill)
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

    The folder has no marker, so nothing in it says that the round ended: the sweep looks into it only for files older than
    every unfinished job. The file keeps the name the workflow gave it, which a download shows."""
    selectors = binding.get("selectors")
    sinks = {key for name in selectors if (key := _declared_sink(workflow, binding, name)) is not None} if isinstance(selectors, Mapping) else set()
    if not sinks:
        return workflow
    nonce = uuid4().hex
    try:
        with _spill_namespace(root, create=True) as ns:
            os.mkdir(nonce, 0o700, dir_fd=ns)
            with _dir(nonce, parent=ns) as folder:
                _start_note(folder)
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


def _identity(entry: os.stat_result) -> tuple[int, ...]:
    return entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns


Visit = Callable[[str, int, os.stat_result], None]


def _visit_old(folder: int, *, cutoff: float, names: re.Pattern[str] | None, visit: Visit) -> None:
    """Open and lock each file of ours in this folder that is past its grace, never through a link or into a folder.

    An unfinished clean copy that no writer holds is removed here."""
    with os.scandir(folder) as entries:
        found = [entry.name for entry in entries]
    for name in found:
        stage = _CLEAN_STAGE.fullmatch(name) is not None
        if not stage and (name in _OURS or (names is not None and not names.fullmatch(name))):
            continue
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=folder)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                before = os.fstat(fd)
                if not _owned_file(before) or not _same_entry(folder, name, before):
                    continue
                if stage:
                    os.unlink(name, dir_fd=folder)
                elif before.st_mtime < cutoff:
                    visit(name, fd, before)
            finally:
                os.close(fd)
        except OSError:
            continue


def _prune_spill(spill: int, *, cutoff: float, visit: Visit) -> bool:
    """Visit the old files of a marked folder whose run let go of the marker. True when none was left, and the marker went."""
    _require_private(spill)
    marker = os.open(_SPILL_MARKER, _FILE_FLAGS, dir_fd=spill)
    try:
        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lease = os.fstat(marker)
        if not _owned_file(lease) or lease.st_mode & 0o077 or lease.st_mtime >= cutoff:
            return False
        # Never touch unknown names, or a recently written file from a job the caller has abandoned.
        _visit_old(spill, cutoff=cutoff, names=_SPILL_NAME, visit=visit)
        with os.scandir(spill) as entries:
            empty = all(entry.name in _OURS for entry in islice(entries, len(_OURS) + 1))
        if empty and _same_entry(spill, _SPILL_MARKER, lease):
            os.unlink(_SPILL_MARKER, dir_fd=spill)
            return True
        return False
    finally:
        os.close(marker)


def _remove_folder(ns: int, nonce: str) -> None:
    """Remove a run's folder that holds nothing but the gateway's note. Any other file in it keeps both."""
    with suppress(OSError):
        with _dir(nonce, parent=ns) as folder:
            with os.scandir(folder) as entries:
                left = [entry.name for entry in islice(entries, 2)]
            if left == [_RESULTS_NOTE]:
                os.unlink(_RESULTS_NOTE, dir_fd=folder)
            elif left:
                return
        os.rmdir(nonce, dir_fd=ns)


class _Origin(NamedTuple):
    """What a run said of one engine file: its digests as fetched and without its text, and the Library files made of it."""

    digests: tuple[str | None, ...]
    assets: tuple[str, ...]
    stored: float


def _read_note(folder: int) -> dict[str, _Origin] | None:
    """What the run stored, by engine file. Empty: nothing, or nobody can say. None: a folder from before there was a note."""
    try:
        fd = os.open(_RESULTS_NOTE, _FILE_FLAGS, dir_fd=folder)
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    try:
        entry = os.fstat(fd)
        if not _owned_file(entry) or entry.st_mode & 0o077 or entry.st_size > _MAX_NOTE:
            return {}
        with open(fd, "rb", closefd=False) as file:
            said = json.loads(file.read())
        return {name: _Origin((row["fetched"], row["clean"]), tuple(row["assets"]), float(said["stored"]))
                for name, row in said["files"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    finally:
        os.close(fd)


def record_results(copies: Sequence[EngineCopy], stored: Sequence[str], *, now: float | None = None) -> None:
    """Write beside each engine file which Library files (``stored``, by digest) the run made of it.

    A result that was converted, cut out, levelled or silenced has other bytes than the engine's file, so the content alone
    never leads from one to the other. As many files as results: they pair in order. Else each file stands for them all."""
    paired = [(digest,) for digest in stored] if len(copies) == len(stored) else [tuple(stored)] * len(copies)
    folders: dict[tuple[Path, str], dict[str, dict[str, Any]]] = {}
    for copy, assets in zip(copies, paired):
        subfolder, name = copy.entry.get("subfolder"), copy.entry.get("filename")
        if not isinstance(subfolder, str) or not _name(name):
            continue
        space, _, nonce = subfolder.rpartition("/")
        if space != _ENGINE_DIR or not _NONCE.fullmatch(nonce):
            continue
        row = folders.setdefault((copy.root, nonce), {}).setdefault(
            name, {"fetched": copy.digest, "clean": copy.library_digest, "assets": []})
        row["assets"].extend(digest for digest in assets if digest not in row["assets"])
    when = time.time() if now is None else now
    for (root, nonce), files in folders.items():
        content = json.dumps({"stored": when, "files": files}).encode()
        with _spill_namespace(root) as ns, _dir(nonce, parent=ns) as folder:
            _put_note(folder, content)


def _put_note(folder: int, content: bytes) -> None:
    stage = f".clean-{uuid4().hex}.tmp"     # the sweep removes one that a crash left
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with open(fd, "wb", closefd=False) as file:
            file.write(content)
            file.flush()
        os.fsync(fd)
        os.replace(stage, _RESULTS_NOTE, src_dir_fd=folder, dst_dir_fd=folder)
        os.fsync(folder)
    finally:
        with suppress(OSError):
            os.unlink(stage, dir_fd=folder)     # not there after the replace
        os.close(fd)


def _put_clean_copy(folder: int, name: str, found: os.stat_result, content: bytes, clean: bytes, *,
                    lock: ContextManager[Any]) -> os.stat_result | None:
    """Put the file without its embedded text in the place of the engine's file, with the same time. None: nothing changed.

    The clean copy is written and flushed under a name of its own, read back and compared with the original as a picture or
    recording. The original is replaced in one step, and only if it is still the file that was read."""
    try:
        shape = media_metadata.media_shape(content)
    except media_metadata.MediaMetadataError:
        return None
    stage = f".clean-{uuid4().hex}.tmp"
    fd = os.open(stage, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with open(fd, "r+b", closefd=False) as file:
            file.write(clean)
            file.flush()
            os.fsync(fd)
            file.seek(0)
            written = file.read()
        if written != clean or media_metadata.media_shape(written) != shape:
            return None
        os.utime(fd, ns=(found.st_atime_ns, found.st_mtime_ns))
        os.fsync(fd)
        with lock:
            if not _same_entry(folder, name, found):
                return None
            os.replace(stage, name, src_dir_fd=folder, dst_dir_fd=folder)
        os.fsync(folder)
        return os.fstat(fd)
    except media_metadata.MediaMetadataError:
        return None
    finally:
        with suppress(OSError):
            os.unlink(stage, dir_fd=folder)     # not there after the replace
        os.close(fd)


class Kept(NamedTuple):
    """The files past their grace that the last complete scan left in the engine's folder."""

    files: int = 0
    size: int = 0
    with_text: int = 0      # of these, the files that can still hold the prompt the engine embedded


@dataclass
class _Pass:
    """What one pass may use, and what it did."""

    root: Path
    library: Callable[[str], Path | None]
    deleted: Mapping[str, float]
    lock: ContextManager[Any]
    limit: int
    removed: int = 0
    cleaned: int = 0

    @property
    def full(self) -> bool:
        return self.removed + self.cleaned >= self.limit


class OutputSpillSweep:
    """Resume a bounded namespace scan so recent or unsafe entries cannot starve later ones.

    A file past its grace goes if the Library holds it whole (the proof of ``release_copies``), or if people deleted every
    result its own run made of it. Every other file stays, without the text the engine embedded in it."""

    def __init__(self) -> None:
        self.kept = Kept()
        self.cleaned = 0        # files the last pass took the embedded text out of
        self._left = Kept()
        # A file without embedded text is read once, not at every pass: its digest, by the file's identity.
        self._digests: dict[tuple[int, ...], str] = {}
        self._seen: dict[tuple[int, ...], str] = {}
        self._lock = Lock()
        self._identity: tuple[int, int] | None = None
        self._entries: Any = None

    def _reset(self) -> None:
        if self._entries is not None:
            self._entries.close()
        self._entries = None
        self._identity = None
        self._left = Kept()
        self._seen = {}

    def _count(self, folder: int, cutoff: float) -> None:
        with os.scandir(folder) as entries:
            found = [entry.stat(follow_symlinks=False) for entry in entries if entry.name not in _OURS]
        old = [file for file in found if stat.S_ISREG(file.st_mode) and file.st_mtime < cutoff]
        self._left = Kept(self._left.files + len(old), self._left.size + sum(file.st_size for file in old),
                          self._left.with_text + sum(_identity(file) not in self._seen for file in old))

    def _settle(self, work: _Pass, folder: int, nonce: str, name: str, fd: int, found: os.stat_result) -> None:
        """Remove this old file with proof, else leave it without its embedded text."""
        if work.full:
            return

        def read() -> EngineCopy:
            with open(fd, "rb", closefd=False) as file:
                file.seek(0)
                return EngineCopy(work.root, {"filename": name, "subfolder": f"{_ENGINE_DIR}/{nonce}", "type": "output"}, file.read())

        digest, copy = self._digests.get(_identity(found)), None
        actual = digest         # a file known to hold no text is stored as it is
        if digest is None:
            copy = read()
            actual, digest = copy.digest, copy.library_digest
        held = None
        if digest is not None:
            with suppress(OSError):     # a Library that cannot be read proves nothing
                held = work.library(digest)
        if held is not None and release_copies([copy or read()], {digest: held}, lock=work.lock) == 1:
            work.removed += 1
            return
        if self._was_deleted(work, folder, name, actual, digest, found):
            with work.lock:
                if _same_entry(folder, name, found):
                    os.unlink(name, dir_fd=folder)
                    work.removed += 1
            return
        if digest is None:
            return
        if copy is not None and (clean := copy.clean) is not None:
            if media_metadata.metadata_handling(copy.content, Path(name).suffix) != media_metadata.METADATA_REMOVED:
                return          # not a known kind of media: nobody can say that it holds no text
            if clean != copy.content:
                replaced = _put_clean_copy(folder, name, found, copy.content, clean, lock=work.lock)
                if replaced is None:
                    return
                found = replaced
                work.cleaned += 1
        self._seen[_identity(found)] = digest

    @staticmethod
    def _was_deleted(work: _Pass, folder: int, name: str, actual: str | None, digest: str | None, found: os.stat_result) -> bool:
        """Whether people deleted every Library file that this file's own run made of it, and none came back since."""
        note = _read_note(folder)
        if note is None:        # made before runs kept a note: only the same content leads to the Library's file
            assets, since = (digest,) if digest else (), found.st_mtime
        else:
            origin = note.get(name)
            if origin is None or actual not in origin.digests:      # not stored by its run, or another file by now
                return False
            assets, since = origin.assets, math.floor(origin.stored)        # the deletions are kept in whole seconds
        try:
            return bool(assets) and all(
                work.deleted.get(asset, -math.inf) >= since and work.library(asset) is None for asset in assets)
        except OSError:
            return False

    def _folder(self, work: _Pass, ns: int, nonce: str, *, cutoff: float, finished_before: float) -> None:
        with _dir(nonce, parent=ns) as folder:
            visit = partial(self._settle, work, folder, nonce)
            removed = work.removed
            try:
                empty = _prune_spill(folder, cutoff=cutoff, visit=visit)
            except FileNotFoundError:   # no marker: a round's own folder
                _require_private(folder)
                _visit_old(folder, cutoff=min(cutoff, finished_before), names=None, visit=visit)
                empty = work.removed > removed or os.fstat(folder).st_mtime < cutoff
            with suppress(FileNotFoundError):
                self._count(folder, cutoff)
        if empty:
            _remove_folder(ns, nonce)

    def prune(self, root: Path, *, library: Callable[[str], Path | None] = lambda digest: None,
              deleted: Mapping[str, float] | None = None,
              finished_before: float = -math.inf, lock: ContextManager[Any] = nullcontext(), now: float | None = None,
              max_remove: int = 256, max_scan: int = 1024) -> int:
        """Settle the files past their grace; returns how many went.

        ``library`` gives the Library's file for a digest, else None. ``deleted`` says when a person's deletion last removed
        the file with a digest from the Library. ``finished_before``: when the oldest unfinished job was made. An unmarked
        folder's file from before that moment belongs to a finished run, for a run's job is made before its files."""
        cutoff = (time.time() if now is None else now) - positive_int_env("AZIZAM_MEDIA_SPILL_DAYS", 7) * 86400
        work = _Pass(root, library, deleted or {}, lock, max_remove)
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
                        if work.full:
                            break
                        entry = next(self._entries, None)
                        if entry is None:
                            self.kept, self._digests = self._left, self._seen
                            self._reset()
                            break
                        if not _NONCE.fullmatch(entry.name):
                            continue
                        with suppress(OSError):
                            self._folder(work, ns, entry.name, cutoff=cutoff, finished_before=finished_before)
            except OSError:
                self._reset()
            self.cleaned = work.cleaned
        return work.removed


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

    @cached_property
    def digest(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    @cached_property
    def clean(self) -> bytes | None:
        """The file as the Library would store it: without the embedded prompt. None if it cannot be read."""
        try:
            return media_metadata.strip_metadata(self.content, Path(self.entry["filename"]).suffix)
        except media_metadata.MediaMetadataError:
            return None

    @cached_property
    def library_digest(self) -> str | None:
        """The digest the Library would store this file under, None if it cannot be read."""
        return None if self.clean is None else hashlib.sha256(self.clean).hexdigest()


def release_copies(copies: Sequence[EngineCopy], stored: Mapping[str, Path], *, lock: ContextManager[Any]) -> int:
    """Remove the engine's copy of each file that the Library holds whole. ``stored``: the run's Library files by digest.

    The Library stores a file without its embedded prompt, so the proof is that this clean form of the fetched bytes is a
    stored file. A result that was converted, cut out, joined or silenced has no such file, and its original stays until the
    result is deleted (``record_results``). So does a file that more than one output names."""
    named = Counter((copy.entry.get("subfolder"), copy.entry.get("filename")) for copy in copies)
    removed = 0
    for copy in copies:
        folder, name = copy.entry.get("subfolder"), copy.entry.get("filename")
        if not isinstance(folder, str) or not _name(name) or named[folder, name] != 1:
            continue
        digest = copy.library_digest
        if digest in stored:
            with lock:
                removed += remove_copied_output(
                    copy.root, folder.rpartition("/")[2], copy.entry, stored[digest], durable_digest=digest,
                    raw_digest=copy.digest, raw_size=len(copy.content))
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
            _remove_folder(namespace, nonce)    # Other files from the graph were never authorized by this result.
        return True
    except OSError as error:
        _LOG.info("Engine output duplicate kept: %s", type(error).__name__)
        return False
