"""Why a speech-to-text request failed: one named cause, the step it failed in and the piece, never the error's text.

The set of causes is closed (``CAUSES``). The words for each live in ``registry/stt_failure_causes.yml``, which is
checked against the set when this module loads, so a cause with no words or an unknown cause fails at start, not on
the first failure. A failure is a ``Failure``: its cause, the stage and the piece it happened in, whether sending the
same request again can work, and a few safe facts (an errno name, a child's exit code or signal, an engine's HTTP
status). A ``RunSite`` follows one request through its stages, so the edge that answers the request knows where it was
when anything was raised, and what was done before.

An exception's text can quote a path or a key, so it never leaves the process: an unexpected exception is reported as
its class and the innermost ``file:line`` only.
"""
from __future__ import annotations

import errno as _errno
import json
import math
import re
import signal as _signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

import httpx
import yaml

try:  # the parser's own error for a body that is not valid multipart
    from python_multipart.exceptions import ParseError as _MultipartParseError
except ImportError:  # pragma: no cover - the package's older name
    from multipart.exceptions import ParseError as _MultipartParseError

CAUSES = (
    "engine_unavailable", "engine_connection_lost", "engine_timeout", "engine_refused", "engine_not_admitted",
    "low_memory", "disk_full", "capacity_busy",
    "media_tool_failed", "media_tool_timeout", "invalid_audio", "no_speech", "too_long", "too_many_segments",
    "response_too_large", "invalid_backend_payload", "merge_failed", "split_incompatible",
    "upload_rejected", "configuration_refused", "file_unreadable", "cleanup_failed",
    "deadline", "cancelled", "internal_error",
)
STAGES = ("receive", "probe", "decode", "plan", "extract", "send", "read", "merge", "cleanup")
# The stages that work on one piece of a long recording.
PIECE_STAGES = frozenset({"extract", "send", "read"})

_CAUSES_PATH = Path(__file__).resolve().parent.parent / "registry" / "stt_failure_causes.yml"


@dataclass(frozen=True)
class CauseRow:
    retryable: bool
    person: str
    owner: str


@dataclass(frozen=True)
class Catalog:
    rows: Mapping[str, CauseRow]
    memory_stop_avg10: float
    memory_resume_avg10: float
    memory_floor_percent: float
    retry_advice: str
    moved_on: str
    transient_causes: frozenset[str]
    recording_not_kept_causes: frozenset[str]
    request_causes: frozenset[str]


def _load(path: Path = _CAUSES_PATH) -> Catalog:
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if document.get("schema_version") != 1:
        raise ValueError(f"{path.name}: schema_version must be 1")
    unknown_top = set(document) - {"schema_version", "memory_stop_avg10", "memory_resume_avg10", "memory_floor_percent", "retry_advice", "moved_on", "transient_causes", "recording_not_kept_causes", "request_causes", "causes"}
    if unknown_top:
        raise ValueError(f"{path.name}: unknown key {sorted(unknown_top)[0]!r}")
    stop = document.get("memory_stop_avg10")
    if isinstance(stop, bool) or not isinstance(stop, (int, float)) or not 0 < stop <= 100:
        raise ValueError(f"{path.name}: memory_stop_avg10 must be a number from 0 to 100")
    resume = document.get("memory_resume_avg10")
    if isinstance(resume, bool) or not isinstance(resume, (int, float)) or not 0 < resume <= stop:
        raise ValueError(f"{path.name}: memory_resume_avg10 must be a number above 0 and not above memory_stop_avg10")
    floor = document.get("memory_floor_percent")
    if isinstance(floor, bool) or not isinstance(floor, (int, float)) or not 0 < floor <= 50:
        raise ValueError(f"{path.name}: memory_floor_percent must be a percent of the host's memory above 0 and at most 50")
    advice = document.get("retry_advice")
    if not isinstance(advice, str) or not advice.strip():
        raise ValueError(f"{path.name}: retry_advice must be a sentence")
    moved_on = document.get("moved_on")
    if not isinstance(moved_on, str) or not moved_on.strip():
        raise ValueError(f"{path.name}: moved_on must be a sentence")
    transient = document.get("transient_causes")
    if not isinstance(transient, list) or not all(isinstance(name, str) and name in CAUSES for name in transient):
        raise ValueError(f"{path.name}: transient_causes must list known causes")
    not_kept = document.get("recording_not_kept_causes")
    if not isinstance(not_kept, list) or not all(isinstance(name, str) and name in CAUSES for name in not_kept):
        raise ValueError(f"{path.name}: recording_not_kept_causes must list known causes")
    of_request = document.get("request_causes")
    if not isinstance(of_request, list) or not all(isinstance(name, str) and name in CAUSES for name in of_request):
        raise ValueError(f"{path.name}: request_causes must list known causes")
    rows = document.get("causes")
    if not isinstance(rows, dict):
        raise ValueError(f"{path.name}: causes must be a mapping")
    unknown = sorted(set(rows) - set(CAUSES))
    if unknown:
        raise ValueError(f"{path.name}: unknown cause {unknown[0]!r}")
    missing = [name for name in CAUSES if name not in rows]
    if missing:
        raise ValueError(f"{path.name}: cause {missing[0]!r} has no row")
    loaded: dict[str, CauseRow] = {}
    for name, row in rows.items():
        if not isinstance(row, dict) or set(row) != {"retryable", "person", "owner"}:
            raise ValueError(f"{path.name}: {name} must have exactly retryable, person and owner")
        if not isinstance(row["retryable"], bool):
            raise ValueError(f"{path.name}: {name}.retryable must be true or false")
        for key in ("person", "owner"):
            if not isinstance(row[key], str) or not row[key].strip():
                raise ValueError(f"{path.name}: {name}.{key} must be a sentence")
        loaded[name] = CauseRow(row["retryable"], row["person"].strip(), row["owner"].strip())
    return Catalog(loaded, float(stop), float(resume), float(floor), advice.strip(), moved_on.strip(), frozenset(transient),
                   frozenset(not_kept), frozenset(of_request))


_CATALOG = _load()
_ROWS, MEMORY_STOP_AVG10 = _CATALOG.rows, _CATALOG.memory_stop_avg10
MEMORY_RESUME_AVG10, MEMORY_FLOOR_PERCENT = _CATALOG.memory_resume_avg10, _CATALOG.memory_floor_percent


def person_sentence(cause: str) -> str:
    return _ROWS[cause].person


_NO_SPEECH = re.compile(
    r"\b(?:(?:no speech|only silence) (?:was )?(?:detected|found)|silence (?:instead of|where) speech)\b",
    re.IGNORECASE,
)


def refusal_cause(status: int, body: bytes) -> str:
    """Classify a refused recording. Neither the words nor an unknown code leave here."""
    if status not in (400, 422):
        return "engine_refused"
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return "engine_refused"
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        if error.get("code") in ("no_speech", "no_speech_detected"):
            return "no_speech"
        error = error.get("message")
    if isinstance(error, str) and _NO_SPEECH.search(error):
        return "no_speech"
    return "engine_refused"


def owner_sentence(cause: str) -> str:
    return _ROWS[cause].owner


def default_retryable(cause: str) -> bool:
    return _ROWS[cause].retryable


def keeps_recording(cause: str | None) -> bool:
    """Whether a request that failed for ``cause`` keeps its recording, so the person can run it again."""
    return cause in CAUSES and cause not in _CATALOG.recording_not_kept_causes


def advice_sentence(cause: str, retryable: bool) -> str | None:
    """The sentence that tells a person to try again, or None: sending again must be able to work (the failure's
    ``retryable``) and a wait must be what clears the cause. It comes from those facts and never from a cause's words."""
    return _CATALOG.retry_advice if retryable and cause in _CATALOG.transient_causes else None


# -- sending one part again ---------------------------------------------------------------------------------------

# A part gets at most MAX_TRIES_PER_PART tries (the first and two more, after these waits), and a request at most
# MAX_RETRIES_PER_REQUEST parts sent again in all.
RETRY_DELAYS_S = (1.0, 12.0)
MAX_TRIES_PER_PART = len(RETRY_DELAYS_S) + 1
MAX_RETRIES_PER_REQUEST = 6
# The causes of a failure after the body went out that a local engine's restart or a busy moment can clear.
_TRANSIENT_AFTER_SEND = frozenset({"engine_connection_lost", "engine_timeout", "engine_unavailable"})
# An engine's answers that say "not now": too many requests, or no room for its model. The caller is told that sending
# again later can work. Only unpriced engines can safely be sent the same piece twice.
_NOT_NOW_STATUSES = frozenset({429, 503})


def may_retry(failure: "Failure", *, engine_is_priced: bool) -> bool:
    """Whether sending the same part again is safe. A failure before the body went out is retried when its cause
    allows it. A failure after it is retried only for a transient cause on an engine that costs nothing: the engine
    may have done the work, and a priced engine could charge twice. Memory is never retried here. A refusal can be retried
    only when the engine reported a temporary condition."""
    if failure.cause in ("low_memory", "deadline", "cancelled"):
        return False
    if failure.stage == "read":
        if failure.cause == "engine_refused":
            return not engine_is_priced and failure.retryable and failure.detail.get("status") in _NOT_NOW_STATUSES
        return failure.cause in _TRANSIENT_AFTER_SEND and not engine_is_priced
    return failure.retryable


# -- where a request is -------------------------------------------------------------------------------------------


class RunSite:
    """Where one request is, and what it has done. Written by the code that works, read by the edge that answers.

    ``pieces`` and ``target_s`` are set only when a long recording was cut into several pieces; ``pieces_done`` and
    ``seconds_done`` count the pieces whose reply was accepted.
    """

    __slots__ = ("stage", "piece", "pieces", "target_s", "total_s", "pieces_done", "seconds_done", "retries", "memory_waits_s", "request_id", "on_bug", "bug_reported")

    def __init__(self) -> None:
        self.stage = "receive"
        self.piece: int | None = None
        self.pieces: int | None = None
        self.target_s: float | None = None
        self.total_s: float | None = None
        self.pieces_done = 0
        self.seconds_done = 0.0
        self.retries = 0  # parts sent again after a failure that was safe to send again, over the whole request
        self.memory_waits_s = 0.0  # seconds spent waiting between parts for the server to have memory again
        self.request_id: str | None = None  # names the request in the journal line of a part sent again
        self.on_bug: Callable[["Failure"], None] | None = None  # tells the operator of a bug a part sent again hid
        self.bug_reported = False

    def at(self, stage: str, piece: int | None = None) -> None:
        if stage not in STAGES:
            raise ValueError(f"unknown STT stage {stage!r}")
        self.stage = stage
        if piece is not None:
            self.piece = piece

    def planned(self, pieces: int, target_s: float, total_s: float | None = None) -> None:
        self.pieces = pieces
        self.target_s = target_s
        self.total_s = total_s

    def unplanned(self) -> None:
        """The cut was given up (the whole recording goes in one request): there is no plan to report."""
        self.piece = self.pieces = self.target_s = self.total_s = None
        self.pieces_done, self.seconds_done, self.retries = 0, 0.0, 0

    def retried(self, failure: "Failure", attempt: int) -> None:
        """Count one part sent again (``attempt`` is the try that is about to start) and say so in the journal."""
        self.retries += 1
        print(failure.retry_log_line(self.request_id or "-", attempt), flush=True)
        if failure.is_bug and self.on_bug is not None and self.first_bug():
            self.on_bug(failure)  # the part may recover, but the bug that failed it is still there

    def first_bug(self) -> bool:
        """True the first time this request meets a bug: the operator gets one incident per request."""
        first, self.bug_reported = not self.bug_reported, True
        return first

    def waited_for_memory(self, seconds: float) -> None:
        """Count ``seconds`` spent waiting for memory and say so in the journal."""
        if seconds <= 0:
            return
        self.memory_waits_s += seconds
        where = f" piece={self.piece if self.piece is not None else '-'}/{self.pieces}" if self.pieces else ""
        print(f"[stt] waited request_id={self.request_id or '-'} for=memory{where} seconds={round(seconds)}", flush=True)

    def piece_done(self, seconds: float) -> None:
        self.pieces_done += 1
        self.seconds_done += seconds

    def receipt_facts(self) -> dict[str, Any]:
        """The ``plan`` and ``progress`` facts for ``metadata.stt``: both absent when no plan was made."""
        if not self.pieces:
            return {}
        return {
            "plan": {"pieces": self.pieces, "target_s": self.target_s,
                     **({"total_s": round(self.total_s, 3)} if self.total_s is not None else {})},
            "progress": {"pieces_done": self.pieces_done, "seconds_done": round(self.seconds_done, 3),
                         **({"retries": self.retries} if self.retries else {}),
                         **({"memory_waits_s": round(self.memory_waits_s, 1)} if self.memory_waits_s > 0 else {})},
        }


# -- one failure --------------------------------------------------------------------------------------------------

_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
_SITE = re.compile(r"[A-Za-z0-9_.-]{1,64}:[0-9]{1,6}")
# Each fact a failure may carry, and the shape its value must have. Anything else is dropped, so no free text from
# an exception, a child's output or an engine's reply can reach a receipt, an error body or the journal.
_DETAIL_KINDS = {
    "errno": lambda v: isinstance(v, str) and re.fullmatch(r"E[A-Z0-9]{1,15}", v) is not None,
    "exit_code": lambda v: type(v) is int and 0 <= v <= 255,
    "signal": lambda v: isinstance(v, str) and re.fullmatch(r"SIG[A-Z0-9]{1,12}", v) is not None,
    "status": lambda v: type(v) is int and 100 <= v <= 599,
    "exception": lambda v: isinstance(v, str) and _NAME.fullmatch(v) is not None,
    "site": lambda v: isinstance(v, str) and _SITE.fullmatch(v) is not None,
    "reason": lambda v: isinstance(v, str) and re.fullmatch(r"[a-z_]{1,32}", v) is not None,
    # What the server's memory looked like when a failure was read as low memory: pressure (0 to 100) and the gibibytes
    # still available, both rounded to one decimal.
    "psi_avg10": lambda v: _is_number(v) and 0 <= v <= 100,
    "mem_available_gib": lambda v: _is_number(v) and 0 <= v <= 16384,
}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def safe_detail(detail: Mapping[str, Any] | None) -> dict[str, Any]:
    return {key: value for key, value in (detail or {}).items() if key in _DETAIL_KINDS and _DETAIL_KINDS[key](value)}


@dataclass(frozen=True)
class Failure:
    cause: str
    stage: str
    piece: int | None
    pieces: int | None
    retryable: bool
    detail: Mapping[str, Any]

    @property
    def is_bug(self) -> bool:
        """A failure the operator must hear of: an unknown error, or a file handle closed under the gateway (a stray
        close of a descriptor, which can break any other write in the process; it crashed the gateway on 12-18)."""
        return self.cause == "internal_error" or self.detail.get("errno") in _CLOSED_UNDER_US

    def receipt_record(self) -> dict[str, Any]:
        return {**self.body_fields(), "detail": dict(self.detail)}

    def body_fields(self) -> dict[str, Any]:
        """The fields added beside the OpenAI error object's own."""
        return {"cause": self.cause, "stage": self.stage, "piece": self.piece, "pieces": self.pieces,
                "retryable": self.retryable}

    def sse_event(self) -> bytes:
        """The error event that ends a native stream after its status line has gone out. Never the engine's words."""
        error = {"message": person_sentence(self.cause), "type": "server_error", "param": None,
                 "code": "stt_stream_failed", **self.body_fields()}
        return b"data: " + json.dumps({"type": "error", "error": error}, separators=(",", ":")).encode() + b"\n\n"

    def retry_log_line(self, request_id: str, attempt: int) -> str:
        """The journal line for a part sent again: the cause of the failed try and the number of the next try."""
        piece = f" piece={self.piece if self.piece is not None else '-'}/{self.pieces}" if self.pieces else ""
        return (f"[stt] retrying request_id={request_id} cause={self.cause} stage={self.stage}{piece} "
                f"try={attempt}/{MAX_TRIES_PER_PART}")

    def log_line(self, request_id: str) -> str:
        parts = [f"[stt] failed request_id={request_id} cause={self.cause} stage={self.stage}"]
        if self.pieces:
            parts.append(f"piece={self.piece if self.piece is not None else '-'}/{self.pieces}")
        parts.append(f"retryable={str(self.retryable).lower()}")
        parts.extend(f"{key}={self.detail[key]}" for key in sorted(self.detail))
        return " ".join(parts)


@dataclass(frozen=True)
class Described:
    """What an exception says about itself: its cause, whether it is retryable (None: the cause's default) and facts."""

    cause: str
    retryable: bool | None
    detail: Mapping[str, Any]


def errno_name(code: int | None) -> str | None:
    return _errno.errorcode.get(code) if isinstance(code, int) else None


def signal_name(number: int) -> str | None:
    try:
        return _signal.Signals(number).name
    except ValueError:
        return None


def innermost_site(error: BaseException) -> dict[str, str]:
    """The exception's class and the innermost ``file:line`` of its traceback, never its text."""
    tb = error.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    detail = {"exception": type(error).__name__}
    if tb is not None:
        detail["site"] = f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}"
    return safe_detail(detail)


class StreamEventTooLarge(Exception):
    """One server-sent event from an engine went over the size an event may have (it is held whole to be checked)."""


_EVENT_END = re.compile(rb"\r\n\r\n|\n\n|\r\r")
_BOM = b"\xef\xbb\xbf"
EVENT_LIMIT_BYTES = 256 * 1024


class StreamEvents:
    """Splits an engine's server-sent event stream into whole events and finds the ones that report an error.

    An engine's error event carries the engine's own words (which can quote a path or a key), so it never reaches the
    caller: ``feed`` returns each complete event with a flag, and the relay replaces a flagged one with its own
    sanitized event and stops. An event is held until it is complete, so a chunk boundary cannot hide an error, and
    one that is not complete when the stream ends is not an event (``unfinished``): a client discards it.
    """

    def __init__(self) -> None:
        self._held = b""
        self._at_start = True  # a byte-order mark may open the stream (and only there)

    def feed(self, chunk: bytes) -> Iterator[tuple[bytes, bool]]:
        """The events ``chunk`` completes. The size limit is checked on each complete event and on what is still held,
        so where a chunk breaks does not change what is refused; the events before an oversize one are still given."""
        self._held += chunk
        return self._events()

    def _events(self) -> Iterator[tuple[bytes, bool]]:
        if self._at_start:
            if len(self._held) < len(_BOM) and _BOM.startswith(self._held):
                return  # the mark may still be arriving
            self._at_start = False
            if self._held.startswith(_BOM):
                self._held = self._held[len(_BOM):]
        while (end := _EVENT_END.search(self._held)) is not None:
            event, self._held = self._held[:end.end()], self._held[end.end():]
            if len(event) > EVENT_LIMIT_BYTES:
                raise StreamEventTooLarge
            yield event, self.is_error(event)
        if len(self._held) > EVENT_LIMIT_BYTES:
            raise StreamEventTooLarge

    def unfinished(self) -> bool:
        """The stream ended in the middle of an event (blank lines after the last one are not an event)."""
        return bool(self._held.strip())

    @staticmethod
    def is_error(event: bytes) -> bool:
        data: list[bytes] = []
        for line in event.splitlines():
            name, _, value = line.partition(b":")
            value = value[1:] if value.startswith(b" ") else value
            if name == b"event" and value.strip().lower() == b"error":
                return True
            if name == b"data":
                data.append(value)
        try:
            payload = json.loads(b"\n".join(data))
        except ValueError:
            return False
        if not isinstance(payload, dict):
            return False
        kind = payload.get("type")
        return bool(payload.get("error")) or (isinstance(kind, str) and (kind == "error" or kind.endswith(".error")))


# File errors that sending the same piece again (its file reopened) is known to recover from.
_REOPEN_RECOVERS = frozenset({_errno.EBADF})
_CLOSED_UNDER_US = frozenset(errno_name(code) for code in _REOPEN_RECOVERS)
def describe(error: BaseException, *, stage: str | None = None) -> Described:
    """The cause of ``error``: its own when it carries one, else what its kind says, else ``internal_error``."""
    cause = getattr(error, "cause", None)
    if cause in CAUSES:
        detail = safe_detail(getattr(error, "detail", None))
        retryable = getattr(error, "retryable", None)
        return Described(cause, retryable if isinstance(retryable, bool) else None, detail)
    if isinstance(error, MemoryError):
        return Described("low_memory", None, {"exception": "MemoryError"})
    # An engine stream that breaks after the status line went out raises httpx's own error (the status is sent, so
    # the error is not remapped): the same causes the typed backend errors carry.
    if isinstance(error, httpx.TimeoutException):
        return Described("engine_timeout", None, {})
    if isinstance(error, httpx.ConnectError):
        return Described("engine_unavailable", None, {})
    if isinstance(error, httpx.TransportError):
        return Described("engine_connection_lost", None, {})
    if getattr(error, "code", None) == "transport_failed":  # an adapter's TransportFailure: no HTTP answer arrived
        kind = getattr(error, "kind", None)
        return Described("engine_timeout" if kind == "timeout" else "engine_connection_lost" if kind == "aborted"
                         else "engine_unavailable", None, {})
    if isinstance(error, StreamEventTooLarge):
        return Described("response_too_large", None, {})
    if isinstance(error, _MultipartParseError):
        return Described("upload_rejected", None, {})
    if isinstance(error, OSError):
        name = errno_name(error.errno)
        detail = safe_detail({"errno": name})
        if error.errno in (_errno.ENOSPC, _errno.EDQUOT):
            return Described("disk_full", False, detail)
        if error.errno == _errno.ENOMEM:
            return Described("low_memory", None, detail)
        if stage == "send":
            # Sending the same piece again recovers only where reopening its file is known to help: a handle that was
            # closed under the upload (EBADF). A file that cannot be read or found stays unreadable.
            return Described("file_unreadable", error.errno in _REOPEN_RECOVERS, detail)
        return Described("internal_error", None, {**innermost_site(error), **detail})
    return Described("internal_error", None, innermost_site(error))


def os_facts(error: OSError) -> dict[str, Any]:
    """Keyword arguments for a typed error raised in place of an ``OSError``: the cause its errno names, if it names one."""
    detail = safe_detail({"errno": errno_name(error.errno)})
    if error.errno == _errno.ENOMEM:
        return {"cause": "low_memory", "detail": detail}
    if error.errno in (_errno.ENOSPC, _errno.EDQUOT):
        return {"cause": "disk_full", "retryable": False, "detail": detail}
    return {"detail": detail}


def make(cause: str, site: RunSite, *, stage: str | None = None, retryable: bool | None = None,
         detail: Mapping[str, Any] | None = None) -> Failure:
    """A failure of ``cause`` where ``site`` is now (or at ``stage``)."""
    if cause not in CAUSES:
        raise ValueError(f"unknown STT failure cause {cause!r}")
    stage = stage or site.stage
    if stage not in STAGES:
        raise ValueError(f"unknown STT stage {stage!r}")
    per_piece = stage in PIECE_STAGES and bool(site.pieces)
    not_now = cause == "engine_refused" and (detail or {}).get("status") in _NOT_NOW_STATUSES
    if retryable is None:
        retryable = not_now or default_retryable(cause)
    if cause == "low_memory":
        detail = {**read_memory().facts(), **(detail or {})}  # what memory looked like when this was decided
    if stage == "read" and not not_now:
        # The whole body went out, so the engine may already have done the work: sending the piece again could cost a
        # second charge on a priced engine. Only a failure before that point is safe to resend, whatever its cause.
        # The exception is an engine that answered that it cannot take the request now (``not_now``).
        retryable = False
    return Failure(
        cause=cause, stage=stage,
        piece=site.piece if per_piece else None, pieces=site.pieces,
        retryable=retryable,
        detail=safe_detail(detail),
    )


def classify(error: BaseException, site: RunSite, *, stage: str | None = None) -> Failure:
    """The failure ``error`` is, at ``site``. Anything unknown is ``internal_error`` with its class and place."""
    described = describe(error, stage=stage or site.stage)
    return make(described.cause, site, stage=stage, retryable=described.retryable, detail=described.detail)


def adopt(error: BaseException, *, stage: str | None = None) -> dict[str, Any]:
    """Keyword arguments that make a new typed error carry the cause of ``error`` (for a wrapper raised from it)."""
    described = describe(error, stage=stage)
    return {"cause": described.cause, "retryable": described.retryable, "detail": dict(described.detail)}


# -- memory pressure ----------------------------------------------------------------------------------------------

_PSI_PATH = Path("/proc/pressure/memory")


def memory_pressure_avg10() -> float | None:
    """Memory pressure (PSI some, avg10) of the host, or None where the kernel does not say."""
    try:
        for line in _PSI_PATH.read_text(encoding="ascii").splitlines():
            if line.startswith("some "):
                value = float(dict(item.split("=", 1) for item in line.split()[1:])["avg10"])
                return value if math.isfinite(value) else None
    except (OSError, ValueError, KeyError):
        return None
    return None


GIB = 1 << 30


@dataclass(frozen=True)
class MemoryReading:
    """What the server's memory looks like now: pressure (PSI some, avg10), the GiB still available (MemAvailable) and
    the host's total (MemTotal). Any is None where the host does not say."""

    avg10: float | None
    available_gib: float | None
    total_gib: float | None = None

    def under_floor(self) -> bool:
        """Less memory available than the floor, a share of the host's total; False when either cannot be read."""
        return (self.available_gib is not None and self.total_gib is not None
                and self.available_gib * 100 < self.total_gib * MEMORY_FLOOR_PERCENT)

    def facts(self) -> dict[str, float]:
        """The reading as failure detail, rounded; an unreadable value is left out."""
        out: dict[str, float] = {}
        if self.avg10 is not None:
            out["psi_avg10"] = round(self.avg10, 1)
        if self.available_gib is not None:
            out["mem_available_gib"] = round(self.available_gib, 1)
        return out


def read_memory() -> MemoryReading:
    """The host's memory now. The one reader of MemAvailable is the host memory admission's."""
    from gateway import host_memory_admission

    available, total = host_memory_admission.read_mem_available(), host_memory_admission.read_mem_total()
    return MemoryReading(memory_pressure_avg10(), None if available is None else available / GIB,
                         None if total is None else total / GIB)


def short_of_memory(reading: MemoryReading) -> bool:
    """Pressure over the stop line, or less memory available than the floor. A value that cannot be read never says short."""
    return ((reading.avg10 is not None and reading.avg10 > MEMORY_STOP_AVG10)
            or reading.under_floor())


def memory_recovered(reading: MemoryReading) -> bool:
    """Pressure under the resume line and memory at the floor or over. A value that cannot be read does not hold it back."""
    return not ((reading.avg10 is not None and reading.avg10 >= MEMORY_RESUME_AVG10)
                or reading.under_floor())


def killed_for_memory(signal_number: int) -> bool:
    """A child killed by SIGKILL while the server is short of memory: the kernel's out-of-memory kill."""
    return signal_number == _signal.SIGKILL and short_of_memory(read_memory())


# -- the receipt ---------------------------------------------------------------------------------------------------


def record_on_receipt(stt: dict[str, Any], site: RunSite, failure: Failure | None = None) -> None:
    """Write the plan, the progress and (for a failed request) the failure into ``metadata['stt']``."""
    stt.update(site.receipt_facts())
    if failure is not None:
        stt["failure"] = failure.receipt_record()


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


# No recording this service takes is longer than a week; a receipt that says so is not believed.
MAX_RECORDING_S = 7 * 24 * 3600


def _seconds(value: Any) -> bool:
    """A believable length of audio. Compared, never converted, so a huge integer cannot raise; NaN and infinity fail."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= MAX_RECORDING_S


def _clock(seconds: float) -> str:
    whole = int(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def position_sentence(facts: Mapping[str, Any]) -> str | None:
    """Where in the recording a long request stopped, from its plan and progress; None without a plan.

    It says how far the work got, not that any text was kept: a failed request returns none."""
    plan, progress = facts.get("plan"), facts.get("progress")
    if not isinstance(plan, Mapping) or not isinstance(progress, Mapping):
        return None
    done, pieces = progress["pieces_done"], plan["pieces"]
    if done == 0:
        return "No part of the recording was transcribed."
    if done == pieces:  # every part has its text, so what failed was joining them or cleaning up
        return f"All {pieces} parts were transcribed, then it failed."
    length = f" of {_clock(plan['total_s'])}" if "total_s" in plan else ""
    return f"It stopped at {_clock(progress['seconds_done'])}{length}, after {done} of {pieces} parts."


# What the gateway was doing at each stage, for the owner: "It failed <words>, on part 3 of 18."
_STAGE_WORDS = {
    "receive": "while receiving the upload",
    "probe": "while checking the audio",
    "decode": "while decoding the audio",
    "plan": "while planning where to cut the recording",
    "extract": "while cutting out a part",
    "send": "while sending audio to the speech engine",
    "read": "after the audio was sent, while waiting for or reading the speech engine's answer",
    "merge": "while joining the parts' text",
    "cleanup": "while cleaning up after the request",
}
assert set(_STAGE_WORDS) == set(STAGES)


def where_sentence(failure: Mapping[str, Any]) -> str:
    """The owner's sentence for where a failure happened: its stage and, on a piece, which one."""
    piece, pieces = failure.get("piece"), failure.get("pieces")
    part = f", on part {piece}{f' of {pieces}' if pieces else ''}" if piece else ""
    return f"It failed {_STAGE_WORDS[failure['stage']]}{part}."


def reader_facts(stt: Mapping[str, Any], *, owner: bool) -> dict[str, Any]:
    """The failure of a receipt's ``stt`` facts, worded from the catalog at read time, for one reader.

    Everyone who may read the receipt gets the cause, the person's sentence, the advice to try again (only when sending
    again can work and a wait can clear the cause; the flag itself stays with the owner) and the position. Only the
    owner also gets the owner's sentence, the stage, the piece, whether sending again can work, and the detail. An old
    receipt takes today's wording because the receipt stores no sentence.

    ``kept`` says that the recording was put in the person's request history, and until when. Without it, it was not kept.
    """
    facts = sanitize_receipt_facts(stt)
    failure = facts.get("failure")
    if failure is None:
        return {}
    out: dict[str, Any] = {"failure": {"cause": failure["cause"], "person": person_sentence(failure["cause"])}}
    if failure["cause"] in _CATALOG.request_causes:
        out["failure"]["of_request"] = True  # the request could not work; the service is not at fault
    # An attempt a later attempt took over was not the end of the request: the person reads that, never the advice.
    moved = facts.get("fallback_to")
    advice = None if moved else advice_sentence(failure["cause"], failure["retryable"])
    if advice:
        out["failure"]["advice"] = advice
    if moved:
        out["failure"]["moved"] = _CATALOG.moved_on
        if owner:
            out["failure"]["moved_to"] = moved
    position = position_sentence(facts)
    if position:
        out["position"] = position
    if "kept" in facts:
        out["kept"] = facts["kept"]
    if owner:
        out["failure"].update({**failure, "owner": owner_sentence(failure["cause"]), "where": where_sentence(failure)})
        sent_again = facts.get("progress", {}).get("retries")
        if sent_again:
            out["failure"]["retried"] = f"It sent a part again {sent_again} {'time' if sent_again == 1 else 'times'}."
        waited = facts.get("progress", {}).get("memory_waits_s")
        if waited:
            out["failure"]["waited"] = f"It waited {max(1, round(waited))} s for memory."
        out.update({name: facts[name] for name in ("plan", "progress") if name in facts})
    return out


REQUEST_ID = re.compile(r"req_[A-Za-z0-9_-]{1,64}")


def sanitize_receipt_facts(stt: Mapping[str, Any]) -> dict[str, Any]:
    """The ``plan``, ``progress`` and ``failure`` of a receipt's ``stt`` facts that are well formed; the rest is dropped."""
    out: dict[str, Any] = {}
    plan, progress, failure = stt.get("plan"), stt.get("progress"), stt.get("failure")
    if isinstance(plan, Mapping) and type(plan.get("pieces")) is int and plan["pieces"] >= 1 and _seconds(plan.get("target_s")):
        out["plan"] = {"pieces": plan["pieces"], "target_s": plan["target_s"],
                       **({"total_s": plan["total_s"]} if _seconds(plan.get("total_s")) else {})}
    if "plan" in out and isinstance(progress, Mapping) and _count(progress.get("pieces_done")) and _seconds(progress.get("seconds_done")):
        # Work cannot get past the end of the plan or of the recording (a second of slack for rounding).
        plan_total = out["plan"].get("total_s")
        if progress["pieces_done"] <= out["plan"]["pieces"] and (plan_total is None or progress["seconds_done"] <= plan_total + 1):
            out["progress"] = {"pieces_done": progress["pieces_done"], "seconds_done": progress["seconds_done"]}
            retries = progress.get("retries")
            if type(retries) is int and 0 < retries <= MAX_RETRIES_PER_REQUEST:
                out["progress"]["retries"] = retries
            waits = progress.get("memory_waits_s")
            if _is_number(waits) and 0 < waits <= MAX_RECORDING_S:
                out["progress"]["memory_waits_s"] = waits
    if isinstance(failure, Mapping) and failure.get("cause") in CAUSES and failure.get("stage") in STAGES \
            and isinstance(failure.get("retryable"), bool):
        piece, pieces = failure.get("piece"), failure.get("pieces")
        if all(value is None or (type(value) is int and value >= 1) for value in (piece, pieces)):
            out["failure"] = {"cause": failure["cause"], "stage": failure["stage"], "piece": piece, "pieces": pieces,
                              "retryable": failure["retryable"], "detail": safe_detail(failure.get("detail") if isinstance(failure.get("detail"), Mapping) else None)}
    kept = stt.get("kept")
    if isinstance(kept, Mapping) and _count(kept.get("until_ms")):
        out["kept"] = {"until_ms": kept["until_ms"]}
    for link in ("fallback_from", "fallback_to"):
        if isinstance(stt.get(link), str) and REQUEST_ID.fullmatch(stt[link]):
            out[link] = stt[link]
    return out
