"""Bounded, engine-agnostic execution primitives for long STT uploads.

This module deliberately knows only about multipart audio and the stable OpenAI
transcription shape.  Backend choice, authorization, route policy, and receipt
ownership remain at the gateway edge.  The small interface here gives that edge
an immutable execution configuration, a disk-backed multipart parser, and a
safe chunk execution result without exposing media or transcript contents to
observability.
"""

from __future__ import annotations

import asyncio
import errno
import functools
import json
import math
import os
import shutil
import tempfile
import time
import wave
from array import array
from collections.abc import Awaitable, Callable, Mapping, Sequence
from itertools import accumulate
from operator import mul
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, TypeVar

import httpx
import yaml
from openai.types.audio.transcription import (
    Transcription,
    UsageDuration,
    UsageTokens,
    UsageTokensInputTokenDetails,
)
from starlette.datastructures import FormData, Headers, UploadFile
from starlette.formparsers import (
    MultiPartException,
    MultiPartParser,
    MultipartPart,
    _user_safe_decode,
    parse_options_header,
)
from starlette.requests import ClientDisconnect

from gateway import gateway_messages, off_loop_spawn, private_io, private_tmp, service_registry, stt_failure
from gateway.client_errors import STT_SPLIT_BLOCKERS, retry_after
from gateway.transcription_text import join_transcription_text
from gateway.alias_policy import transform_specs
from gateway.resource_claims import (
    AdmissionDecision,
    AdmissionRequest,
    CapacitySnapshot,
    QueueClass,
    ResourceClaim,
    evaluate_admission,
)
from gateway.resource_decisions import CapacityFact
from gateway.transforms import run_response_pipeline
from gateway.transition_gate import TransitionUnavailable


_T = TypeVar("_T")
# The pre-existing WAV conversion format. Unconverted pieces keep their source format when it fits.
DEFAULT_WAV_FORMAT = MappingProxyType({"sample_rate": 16_000, "channels": 1})
# Cuts are chosen on 20 ms frames of the decoded 16 kHz mono signal, one frame every 10 ms.
_PLANNING_SAMPLE_RATE = 16_000
_FRAME_SAMPLES = 320
_FRAME_HOP_SAMPLES = 160
# The last segment may run a quarter target past the target, so a file never ends in a sliver.
_TAIL_FRACTION_OF_TARGET = 0.25
_MIN_SEGMENT_SECONDS = 0.5
# An engine can lose speech that fills only a small part of a piece, and says nothing. So a silence longer than this
# share of a usual piece gets a piece of its own; the edges stay with the speech.
_LONG_SILENCE_FRACTION_OF_TARGET = 0.2
_SILENCE_EDGE_SECONDS = 1.0
_LEVEL_SECONDS = 0.1
# Marks our own empty answer for a refused piece of a recording that was cut around its silences: such a cut must not fail
# a request over usage figures when the uncut one would have passed. Never sent on.
_CUT_OUT = "azizam_cut_out_silence"
_SILENT_BELOW_LOUD = 1e-2  # 20 dB under the loudest moment, so the noise of a room is silence too
# Boundary line, part headers and CRLFs around one multipart part, with room for long filenames.
_PART_FRAMING_BYTES = 8192
_CHUNKING_DEFAULTS_PATH = Path(__file__).resolve().parent.parent / "registry" / "stt_chunking_defaults.yml"
_HOP_BY_HOP_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "content-type",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_DECODED_RESPONSE_REPRESENTATION_HEADERS = frozenset(
    {
        "accept-ranges",
        "content-encoding",
        "content-length",
        "content-md5",
        "content-range",
        "digest",
        "etag",
        "vary",
    }
)

# Deliberately read from the installed SDK type instead of duplicating its
# top-level contract in a hand-maintained list.  ``logprobs`` is recognized but
# not safely mergeable without response-specific timestamp semantics.
_SDK_TRANSCRIPTION_FIELDS = frozenset(Transcription.__annotations__)
_MERGEABLE_TRANSCRIPTION_FIELDS = frozenset({"text", "usage"})
# A verbose_json reply adds these (OpenAI's verbose transcription object); each is merged by ``_merge_verbose``.
_VERBOSE_TRANSCRIPTION_FIELDS = frozenset({"task", "language", "duration", "segments", "words"})
_SEEK_FRAMES_PER_SECOND = 100
_SDK_DURATION_USAGE_FIELDS = frozenset(UsageDuration.__annotations__)
_SDK_TOKEN_USAGE_FIELDS = frozenset(UsageTokens.__annotations__)
_SDK_TOKEN_DETAIL_FIELDS = frozenset(UsageTokensInputTokenDetails.__annotations__)


class SttExecutionError(RuntimeError):
    """Base class for safe STT execution failures.

    Each failure names its ``cause`` (a member of ``stt_failure.CAUSES``): the class's ``default_cause``, or the one a
    raise site passes. ``retryable`` (None: the cause's default) and ``detail`` (an errno name, an exit code or a
    signal, an HTTP status: see ``stt_failure.safe_detail``) are optional. The message is never shown to a caller.
    """

    default_cause: str | None = None

    def __init__(self, *args: Any, cause: str | None = None, retryable: bool | None = None,
                 detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(*args)
        self.cause = cause or self.default_cause
        self.retryable = retryable
        self.detail = stt_failure.safe_detail(detail)


class SttConfigurationError(SttExecutionError):
    """The effective service record does not define a safe execution budget."""

    default_cause = "configuration_refused"


class SttNotConfigured(SttConfigurationError):
    """The service record names no address, so a request has nowhere to go."""


class SttCancelled(SttExecutionError):
    """A client disconnect or correlated request cancellation won a race."""

    default_cause = "cancelled"


class SttDeadlineExceeded(SttExecutionError):
    """The immutable outer STT deadline elapsed."""

    default_cause = "deadline"


class SttResourceLimitExceeded(SttExecutionError):
    """Storage, upload, decode, segment, or concurrency budget was exceeded."""

    default_cause = "too_long"

    def __init__(self, message: str, *, decision: AdmissionDecision | None = None, **facts: Any) -> None:
        super().__init__(message, **facts)
        self.decision = decision


class SttStorageUnavailable(SttResourceLimitExceeded):
    """Request spool capacity is temporarily unavailable."""

    default_cause = "disk_full"

    def __init__(self, message: str, **facts: Any) -> None:
        facts.setdefault("retryable", True)  # an admission refusal clears when other requests finish
        super().__init__(message, **facts)


class SttConcurrencyUnavailable(SttResourceLimitExceeded):
    """The shared STT concurrency gate is temporarily full."""

    default_cause = "capacity_busy"


class SttChunkResponseError(SttExecutionError):
    """A started chunk did not return the safely mergeable response shape."""

    default_cause = "invalid_backend_payload"


class SttChunkAttemptError(SttExecutionError):
    """A downstream chunk attempt failed after its body started sending.

    The cause is the one of the failure it wraps (``stt_failure.adopt``), so the answer's code stays
    ``stt_chunk_attempt_failed`` while the request names what failed.
    """


class SttSetupFailure(SttExecutionError):
    """Media setup failed before a downstream chunk attempt started."""

    default_cause = "media_tool_failed"


class SttInvalidAudio(SttExecutionError):
    """The uploaded file is not audio the decoder can read (the caller's input, not a server fault)."""

    default_cause = "invalid_audio"


class SttAudioNotSplittable(SttExecutionError):
    """A file cannot be verified or cut to fit the engine's hard maximum, so the gateway refuses it.

    ``reason`` is one of a fixed set (never text from a tool or an engine): ``unknown_duration`` when the probe
    could not establish a length, ``split_failed`` when
    a local step failed, or ``unsupported_request`` when cutting would change the response contract.
    ``blocked_by`` names the request options that prevent cutting, only from ``CHUNKING_BLOCKERS``;
    ``duration_seconds`` is the file's length when the probe reported one.
    """

    default_cause = "split_incompatible"

    def __init__(
        self, reason: Literal["unknown_duration", "split_failed", "unsupported_request"], *, limit_seconds: float,
        blocked_by: Sequence[str] = (), duration_seconds: float | None = None,
    ) -> None:
        super().__init__(reason, detail={"reason": reason})
        self.reason = reason
        self.limit_seconds = limit_seconds
        self.blocked_by = tuple(name for name in blocked_by if name in CHUNKING_BLOCKERS)
        self.duration_seconds = duration_seconds if duration_seconds is not None and math.isfinite(duration_seconds) and duration_seconds > 0 else None


class SttMediaCommandFailed(SttSetupFailure):
    """A local media utility ran and exited non-zero: its input could not be read."""


class SttBackendTimeout(SttExecutionError):
    """The selected backend did not complete one bounded request in time."""

    default_cause = "engine_timeout"


class SttBackendUnavailable(SttExecutionError):
    """The selected backend could not accept one direct STT request."""

    default_cause = "engine_unavailable"


class SttBackendConnectionLost(SttBackendUnavailable):
    """The backend accepted the request, then dropped the connection (its process died mid-request)."""

    default_cause = "engine_connection_lost"


class SttResponseLimitExceeded(SttExecutionError):
    """A backend or local media utility exceeded its configured output bound."""

    default_cause = "response_too_large"


class SttCleanupFailure(SttExecutionError):
    """A mandatory, already-attempted cleanup action failed."""

    default_cause = "cleanup_failed"


@functools.lru_cache(maxsize=4)
def _read_chunking_defaults(path: Path, modified_ns: int) -> Mapping[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = document.get("defaults")
    if not isinstance(defaults, Mapping):
        raise SttConfigurationError("The bundled STT chunking defaults are missing")
    return MappingProxyType(dict(defaults))


def bundled_chunking_defaults(path: Path = _CHUNKING_DEFAULTS_PATH) -> Mapping[str, Any]:
    """The long-audio values a record falls back to, from the bundled data file ``registry/stt_chunking_defaults.yml``."""
    return _read_chunking_defaults(path, path.stat().st_mtime_ns)


@dataclass(frozen=True)
class SttExecutionConfig:
    """Validated, immutable execution budget captured from one service record."""

    service_id: str
    host: str
    timeout_seconds: float
    deadline_seconds: float
    chunking_enabled: bool
    threshold_seconds: float
    target_seconds: float
    search_seconds: float
    max_segment_seconds: float
    max_segment_declared: bool
    native_long_audio_offline: bool
    native_long_audio_streaming: bool
    max_input_bytes: int
    max_decoded_bytes: int
    max_duration_seconds: float
    max_sample_rate: int
    max_channels: int
    max_segments: int
    max_files: int
    max_fields: int
    max_field_bytes: int
    max_response_bytes: int
    max_media_output_bytes: int
    spool_dir: Path
    min_free_bytes: int
    global_concurrency: int
    setup_failure_policy: Literal["passthrough", "error"]
    default_model: str
    backend_config: Mapping[str, Any]

    @classmethod
    def from_service(
        cls,
        *,
        service_id: str,
        service_config: Mapping[str, Any],
        config_directory: Path,
    ) -> "SttExecutionConfig":
        # ``config_directory`` is kept for callers: a relative spool_dir no longer resolves against it.
        raw = dict(service_config)
        chunking = raw.get("chunking") or {}
        if not isinstance(chunking, Mapping):
            raise SttConfigurationError("STT chunking configuration must be an object")

        def positive_int(name: str, default: int) -> int:
            value = chunking.get(name, default)
            try:
                result = int(value)
            except (TypeError, ValueError) as error:
                raise SttConfigurationError(f"STT {name} must be an integer") from error
            if result <= 0:
                raise SttConfigurationError(f"STT {name} must be positive")
            return result

        def positive_float(name: str, default: Any, *, allow_zero: bool = False) -> float:
            value = chunking.get(name, default)
            try:
                result = float(value)
            except (TypeError, ValueError) as error:
                raise SttConfigurationError(f"STT {name} must be a number") from error
            if not math.isfinite(result) or result < 0 or (result == 0 and not allow_zero):
                qualification = "non-negative" if allow_zero else "positive"
                raise SttConfigurationError(f"STT {name} must be finite and {qualification}")
            return result

        try:
            origin = service_registry.checked_engine_base_address(raw)  # No address: the request path refuses.
        except service_registry.EngineAddressError as error:
            raise SttNotConfigured(str(error)) from error

        fallback = bundled_chunking_defaults()
        threshold = positive_float("threshold_seconds", fallback["threshold_seconds"])
        target = positive_float("target_seconds", fallback["target_seconds"])
        if target >= threshold:
            raise SttConfigurationError("STT target_seconds must be less than threshold_seconds")
        search = min(positive_float("search_seconds", fallback["search_seconds"], allow_zero=True), target / 2)
        # A declared maximum is the only value that authorizes over-limit refusal. The planner still uses the
        # bundled derived ceiling to choose bounded pieces when a record has no measured maximum.
        max_segment_declared = chunking.get("max_segment_seconds") is not None
        max_segment_fallback = fallback.get("max_segment_seconds")
        derived = target + 2.0 * search
        if max_segment_declared:
            max_segment = positive_float("max_segment_seconds", derived)
        elif max_segment_fallback in (None, "derive"):
            max_segment = derived
        else:
            try:
                max_segment = float(max_segment_fallback)
            except (TypeError, ValueError) as error:
                raise SttConfigurationError("STT max_segment_seconds must be a number") from error
        if not math.isfinite(max_segment) or max_segment <= 0:
            raise SttConfigurationError("STT max_segment_seconds must be finite and positive")
        if max_segment < target:
            raise SttConfigurationError("STT max_segment_seconds must be at least target_seconds")

        policy = str(chunking.get("setup_failure_policy", "passthrough")).strip().lower()
        if policy not in {"passthrough", "error"}:
            raise SttConfigurationError("STT setup_failure_policy must be passthrough or error")

        spool_raw = str(chunking.get("spool_dir", "stt")).strip()
        if not spool_raw:
            raise SttConfigurationError("STT spool_dir must be configured")
        spool_dir = Path(spool_raw)
        # Relative workspaces must stay in the private root, including after symlink resolution.
        # An absolute path is the operator's explicit choice, outside the startup sweep guarantee.
        if not spool_dir.is_absolute():
            spool_dir = (private_tmp.current() / spool_dir).resolve()
            if not private_tmp.inside(spool_dir):
                raise SttConfigurationError("Relative STT spool_dir must stay inside the private temporary directory")
        spool_dir = spool_dir.resolve()
        # This protects the known RAM-backed temporary root.  It does not try
        # to infer every platform's filesystem topology; operators explicitly
        # declare the durable spool root in data.
        if spool_dir == Path("/tmp") or Path("/tmp") in spool_dir.parents:
            raise SttConfigurationError("STT spool_dir must not be under /tmp")

        timeout = positive_float("backend_timeout_seconds", float(raw.get("timeout", 120)))
        # The longest recording is the one limit a person meets, so the time and the number of pieces follow from it:
        # time to hear it at ten times its speed, and a piece for every shortest distance between two cuts.
        max_duration = positive_float("max_duration_seconds", 14_400.0)
        deadline = positive_float("deadline_seconds", max(timeout, 300.0, max_duration / 10))
        pieces = math.ceil(max_duration / max(target - search, 1.0)) + 1
        if timeout > deadline:
            raise SttConfigurationError("STT backend_timeout_seconds cannot exceed deadline_seconds")

        return cls(
            service_id=service_id,
            host=origin,
            timeout_seconds=timeout,
            deadline_seconds=deadline,
            chunking_enabled=_as_bool(chunking.get("enabled", True)),
            threshold_seconds=threshold,
            target_seconds=target,
            search_seconds=search,
            max_segment_seconds=max_segment,
            max_segment_declared=max_segment_declared,
            native_long_audio_offline=_as_bool(
                chunking.get("native_long_audio_offline", False)
            ),
            native_long_audio_streaming=_as_bool(
                chunking.get("native_long_audio_streaming", False)
            ),
            max_input_bytes=positive_int("max_input_bytes", 536_870_912),
            max_decoded_bytes=positive_int("max_decoded_bytes", 1_073_741_824),
            max_duration_seconds=max_duration,
            max_sample_rate=positive_int("max_sample_rate", 48_000),
            max_channels=positive_int("max_channels", 2),
            max_segments=positive_int("max_segments", max(16, pieces)),
            max_files=positive_int("max_files", 8),
            max_fields=positive_int("max_fields", 100),
            max_field_bytes=positive_int("max_field_bytes", 65_536),
            max_response_bytes=positive_int("max_response_bytes", 16 * 1024 * 1024),
            max_media_output_bytes=positive_int("max_media_output_bytes", 8 * 1024 * 1024),
            spool_dir=spool_dir,
            min_free_bytes=positive_int("min_free_bytes", 67_108_864),
            global_concurrency=positive_int("global_concurrency", 2),
            setup_failure_policy=policy,
            default_model=str(raw.get("default_model") or "").strip(),
            backend_config=_freeze_mapping(raw),
        )

    def request_claim(self, reservation: int | None = None) -> ResourceClaim:
        """Represent the bounded disk reservation with the shared claim type."""
        return ResourceClaim(
            disk_mb=math.ceil((self.max_input_bytes if reservation is None else reservation) / (1024 * 1024)),
            queue_class=QueueClass.INTERACTIVE,
            reasons=("bounded STT upload and decoded media workspace",),
        )

    def chunking_view(self) -> dict[str, Any]:
        """What the owner is shown about long-audio cutting: the numbers in force and which come from the bundled defaults."""
        saved = _thaw(self.backend_config.get("chunking")) or {}
        from_defaults = [
            key for key in ("threshold_seconds", "target_seconds", "search_seconds", "max_segment_seconds")
            if saved.get(key) is None
        ]
        return {
            "enabled": self.chunking_enabled,
            "cut_files_longer_than_seconds": self.chunk_above_seconds,
            "target_seconds": self.target_seconds,
            "search_seconds": self.search_seconds,
            "max_segment_seconds": self.max_segment_seconds,
            "native_long_audio_offline": self.native_long_audio_offline,
            "native_long_audio_streaming": self.native_long_audio_streaming,
            "from_bundled_defaults": from_defaults,
            "note": gateway_messages.GATEWAY_MESSAGES[
                "stt_chunking_defaults_note" if from_defaults else "stt_chunking_all_saved_note"
            ],
        }

    @property
    def chunk_above_seconds(self) -> float:
        """Files longer than this are cut when the request shape can be preserved."""
        return min(self.threshold_seconds, self.max_segment_seconds) if self.max_segment_declared else self.threshold_seconds

    @property
    def replay_limit_bytes(self) -> int:
        """Largest raw multipart body a fallback replay may keep: audio plus per-part framing."""
        parts = self.max_files + self.max_fields
        return self.max_input_bytes + self.max_fields * self.max_field_bytes + parts * _PART_FRAMING_BYTES

    def replay_claim(self) -> ResourceClaim:
        """Disk only: the replay copy is held beside, not instead of, an attempt's own claim."""
        return ResourceClaim(
            disk_mb=math.ceil(self.replay_limit_bytes / (1024 * 1024)),
            queue_class=QueueClass.INTERACTIVE,
            reasons=("bounded STT replay copy of the request body",),
        )


@dataclass(frozen=True)
class ProbedAudio:
    duration_seconds: float
    sample_rate: int
    channels: int
    audio_index: int = 0


@dataclass(frozen=True)
class UpstreamResponse:
    status_code: int
    body: bytes
    headers: Mapping[str, str]


@dataclass(frozen=True)
class ChunkingOutcome:
    """A result that never contains more observability than the final response."""

    mode: Literal["passthrough", "chunked", "upstream_error"]
    attempts_started: int
    fallback_reason: str | None = None
    merged_payload: Mapping[str, Any] | None = None
    upstream_response: UpstreamResponse | None = None
    # Upper bound from decoded PCM, including one planning sample when resampled.
    verified_duration_seconds: float | None = None
    cut_at_silences: bool = False


@dataclass
class ParsedMultipart:
    form: FormData
    parser: "DiskBoundedMultiPartParser"
    workspace: Path

    async def close_form(self) -> None:
        await self.form.close()

    async def aclose(self) -> None:
        """Convenience cleanup for non-route callers; attempt each release."""
        failures: list[Exception] = []
        for action in (self.close_form, self.parser.remove_spool_files, lambda: remove_request_workspace(self.workspace)):
            try:
                result = action()
                if result is not None:
                    await result
            except Exception as error:
                failures.append(error)
        if failures:
            raise failures[0]


class DiskBoundedMultiPartParser(MultiPartParser):
    """Starlette multipart parser that writes file parts directly to a known disk root.

    Starlette's stock parser uses ``SpooledTemporaryFile`` and therefore picks
    the process temporary directory.  This subclass keeps its parsing behavior
    but replaces only the file allocation decision: file content is bounded
    before it can be materialized and each part is a named file in the
    operator-configured workspace.
    """

    def __init__(
        self,
        headers: Headers,
        stream: Any,
        *,
        config: SttExecutionConfig,
        workspace: Path,
    ) -> None:
        super().__init__(
            headers,
            stream,
            max_files=config.max_files,
            max_fields=config.max_fields,
            max_part_size=config.max_field_bytes,
        )
        self._config = config
        self._workspace = _validated_workspace(workspace, config)
        self._uploaded_bytes = 0
        self.max_parsed_field_bytes = 0
        self._spool_paths: set[Path] = set()

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        message_bytes = data[start:end]
        if self._current_part.file is not None:
            self._uploaded_bytes += len(message_bytes)
            if self._uploaded_bytes > self._config.max_input_bytes:
                raise MultiPartException("Uploaded audio exceeds the configured STT limit.")
        super().on_part_data(data, start, end)
        if self._current_part.file is None:
            self.max_parsed_field_bytes = max(self.max_parsed_field_bytes, len(self._current_part.data))

    def on_headers_finished(self) -> None:
        disposition, options = parse_options_header(self._current_part.content_disposition)
        del disposition
        try:
            self._current_part.field_name = _user_safe_decode(options[b"name"], self._charset)
        except KeyError as error:
            raise MultiPartException('The Content-Disposition header field "name" must be provided.') from error
        if b"filename" not in options:
            self._current_fields += 1
            if self._current_fields > self.max_fields:
                raise MultiPartException(f"Too many fields. Maximum number of fields is {self.max_fields}.")
            self._current_part.file = None
            return

        self._current_files += 1
        if self._current_files > self.max_files:
            raise MultiPartException(f"Too many files. Maximum number of files is {self.max_files}.")
        filename = _user_safe_decode(options[b"filename"], self._charset)
        try:
            handle = tempfile.NamedTemporaryFile(
                mode="w+b",
                prefix="upload-",
                suffix=".part",
                dir=self._workspace,
                delete=False,
            )
        except OSError as error:
            raise SttStorageUnavailable("Unable to allocate configured STT spool storage.") from error
        path = Path(handle.name)
        self._spool_paths.add(path)
        self._files_to_close_on_error.append(handle)
        self._current_part.file = UploadFile(
            file=handle,
            size=0,
            filename=filename,
            headers=Headers(raw=self._current_part.item_headers),
        )

    def remove_spool_files(self) -> None:
        failures: list[OSError] = []
        for handle in self._files_to_close_on_error:
            try:
                handle.close()
            except OSError as error:
                failures.append(error)
        for path in self._spool_paths:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                failures.append(error)
        self._spool_paths.clear()
        if failures:
            raise failures[0]


async def parse_bounded_multipart(
    request: Any,
    config: SttExecutionConfig,
    *,
    workspace: Path | None = None,
    cleanup: "SttCleanupOwner | None" = None,
    deadline_at: float | None = None,
) -> ParsedMultipart:
    """Parse the request body directly to bounded disk files, never bytes buffers."""
    if workspace is not None:
        workspace = _validated_workspace(workspace, config)
    try:
        private_io.ensure_private_dir(config.spool_dir)
    except OSError as error:
        raise SttStorageUnavailable("Configured STT spool storage is unavailable") from error
    owns_workspace = workspace is None
    active_workspace = workspace or create_request_workspace(config)
    parser = DiskBoundedMultiPartParser(
        request.headers,
        request.stream(),
        config=config,
        workspace=active_workspace,
    )
    if cleanup is not None:
        cleanup.add("multipart_parser_spool_files", parser.remove_spool_files)
    try:
        form = await await_with_cancellation(parser.parse(), deadline_at=deadline_at)
    except ClientDisconnect as error:
        if cleanup is None:
            _remove_spool_files_after_parse_failure(parser)
        if owns_workspace:
            _remove_workspace_after_parse_failure(active_workspace)
        raise SttCancelled("STT upload cancelled by client disconnect") from error
    except asyncio.CancelledError:
        if cleanup is None:
            _remove_spool_files_after_parse_failure(parser)
        if owns_workspace:
            _remove_workspace_after_parse_failure(active_workspace)
        raise
    except Exception as error:
        if cleanup is None:
            _remove_spool_files_after_parse_failure(parser)
        if owns_workspace:
            _remove_workspace_after_parse_failure(active_workspace)
        if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise SttStorageUnavailable("Configured STT spool storage is unavailable", **stt_failure.adopt(error)) from error
        raise
    return ParsedMultipart(form=form, parser=parser, workspace=active_workspace)


def _validated_workspace(workspace: Path, config: SttExecutionConfig) -> Path:
    """A request owns a strict child of the spool, never the shared spool itself."""
    workspace = workspace.resolve()
    spool = config.spool_dir.resolve()
    if workspace == spool or not workspace.is_relative_to(spool):
        raise SttConfigurationError("STT workspace must be a request directory inside the configured spool directory")
    return workspace


def _validate_media_paths(source: Path, config: SttExecutionConfig, destination: Path | None = None) -> None:
    workspace = _validated_workspace(source.parent, config)
    if source.resolve().parent != workspace:
        raise SttConfigurationError("STT source must stay inside its request workspace")
    if destination is not None and (destination.resolve().parent != workspace or destination.resolve() == source.resolve()):
        raise SttConfigurationError("Derived STT media must stay inside its request workspace")


def create_request_workspace(config: SttExecutionConfig) -> Path:
    """Allocate one private disk-backed directory beneath the configured spool root."""
    try:
        private_io.ensure_private_dir(config.spool_dir)
        return Path(tempfile.mkdtemp(prefix="request-", dir=config.spool_dir))
    except OSError as error:
        raise SttStorageUnavailable("Configured STT spool storage is unavailable") from error


def remove_request_workspace(workspace: Path) -> None:
    """Remove a request workspace after all independently owned children released."""
    shutil.rmtree(workspace)


def _remove_spool_files_after_parse_failure(parser: DiskBoundedMultiPartParser) -> None:
    try:
        parser.remove_spool_files()
    except OSError as error:
        _log_cleanup_failure("multipart_spool", error)


def _remove_workspace_after_parse_failure(workspace: Path) -> None:
    try:
        remove_request_workspace(workspace)
    except OSError as error:
        _log_cleanup_failure("multipart_workspace", error)


class SttResourceLease:
    def __init__(self, gate: "SttResourceGate", reserved_bytes: int, decision: AdmissionDecision,
                 request_id: str, config: SttExecutionConfig) -> None:
        self.decision = decision
        self._gate = gate
        self._reserved_bytes = reserved_bytes
        self._released = False
        self.request_id = request_id
        self.config = config
        self.device = _device_of(config.spool_dir)
        self.workspace: Path | None = None

    @property
    def written_bytes(self) -> int:
        if self.workspace is None:
            return 0
        total = 0
        for path in self.workspace.iterdir():
            try:
                if path.is_file():
                    total += path.stat().st_size
            except FileNotFoundError:
                continue
        return total

    def resize(self, reservation: int) -> None:
        """Replace the disk claim atomically; leave the old claim intact on refusal."""
        self._gate._reserved_bytes -= self._reserved_bytes
        try:
            decision = self._gate._admit(self.request_id, self.config,
                self.config.request_claim(reservation), reservation, limit_concurrency=False,
                written_bytes=self.written_bytes)
        finally:
            self._gate._reserved_bytes += self._reserved_bytes
        self._gate._reserved_bytes += reservation - self._reserved_bytes
        self._reserved_bytes = reservation
        # Resizing rechecks disk, not admission to the request's queue slot.
        facts = tuple(fact for fact in self.decision.details.facts if fact.resource_class != "disk")
        disk_facts = tuple(fact for fact in decision.details.facts if fact.resource_class == "disk")
        self.decision = replace(self.decision,
            details=replace(self.decision.details, facts=(*facts, *disk_facts)))

    def ensure(self, reservation: int) -> None:
        if reservation > self._reserved_bytes:
            self.resize(reservation)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._gate._active -= 1
        self._gate._reserved_bytes -= self._reserved_bytes
        self._gate._leases.discard(self)


class SttReplayReservation:
    """Disk held for a request's replay copy from the first attempt until the dispatcher is done.

    It counts toward reserved disk only. The attempt lease carries the request's one concurrency slot.
    ``record_written`` reports bytes the copy has already put on the disk of ``device``: the
    filesystem's free space no longer includes them, so the gate does not subtract them a second time.
    """

    def __init__(self, gate: "SttResourceGate", reserved_bytes: int, decision: AdmissionDecision, device: int) -> None:
        self.decision = decision
        self.reserved_bytes = reserved_bytes
        self.device = device
        self.written_bytes = 0
        self._gate = gate
        self._released = False

    def record_written(self, size: int) -> None:
        self.written_bytes = min(self.reserved_bytes, self.written_bytes + size)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._gate._replays.discard(self)
        self._gate._reserved_bytes -= self.reserved_bytes


def resource_evidence(lease: "SttResourceLease", replay: "SttReplayReservation | None") -> dict[str, object]:
    """Receipt evidence for one attempt: its lease decision plus the replay disk held beside it."""
    evidence = lease.decision.details.as_dict(lease.decision.status.value)
    if replay is not None:
        evidence["facts"].append(asdict(CapacityFact(
            "replay_reserved_disk_mb", "disk", math.ceil(replay.reserved_bytes / (1024 * 1024)), time.time(), "declared",
        )))
    return evidence


class SttResourceGate:
    """Immediate, bounded admission backed by the shared claim model.

    Upload admission deliberately rejects contention instead of waiting in a
    queue before the ASGI body reader owns ``receive()``.  A queued request
    could otherwise be disconnected while the gateway has no safe way to
    observe its receive channel.  The small synchronous critical section is
    atomic with respect to one asyncio event loop. Admission reserves the upload
    bound; media preparation tops up the same lease after probing.
    """

    def __init__(self) -> None:
        self._active = 0
        self._reserved_bytes = 0
        self._replays: set[SttReplayReservation] = set()
        self._leases: set[SttResourceLease] = set()

    @property
    def active_count(self) -> int:
        """Number of live requests currently holding a transcription slot."""
        return self._active

    def acquire(
        self,
        *,
        request_id: str,
        config: SttExecutionConfig,
        upload_bytes: int | None = None,
    ) -> SttResourceLease:
        reservation = config.max_input_bytes if upload_bytes is None else min(upload_bytes, config.max_input_bytes)
        decision = self._admit(request_id, config, config.request_claim(reservation), reservation, limit_concurrency=True)
        self._active += 1
        self._reserved_bytes += reservation
        lease = SttResourceLease(self, reservation, decision, request_id, config)
        self._leases.add(lease)
        return lease

    def reserve_replay(self, *, request_id: str, config: SttExecutionConfig) -> SttReplayReservation:
        """Reserve disk for the replay copy without taking a concurrency slot."""
        reservation = config.replay_limit_bytes
        decision = self._admit(request_id, config, config.replay_claim(), reservation, limit_concurrency=False)
        replay = SttReplayReservation(self, reservation, decision, _device_of(config.spool_dir))
        self._reserved_bytes += reservation
        self._replays.add(replay)
        return replay

    def _admit(
        self,
        request_id: str,
        config: SttExecutionConfig,
        claim: ResourceClaim,
        reservation: int,
        *,
        limit_concurrency: bool,
        written_bytes: int = 0,
    ) -> AdmissionDecision:
        try:
            private_io.ensure_private_dir(config.spool_dir)
        except OSError as error:
            raise SttStorageUnavailable(
                "Configured STT spool storage is unavailable"
            ) from error
        live_free_bytes = _disk_free_bytes(config.spool_dir)
        if live_free_bytes < max(0, reservation - written_bytes) + config.min_free_bytes:
            shortage_claim = replace(claim, disk_mb=math.ceil(
                (max(0, reservation - written_bytes) + config.min_free_bytes) / (1024 * 1024)))
            raise SttStorageUnavailable(
                "Configured STT spool storage has insufficient free capacity",
                decision=evaluate_admission(
                    AdmissionRequest(request_id, shortage_claim),
                    CapacitySnapshot(observed_at=time.time(), total_disk_mb=live_free_bytes // (1024 * 1024), used_disk_mb=0),
                ),
            )
        # Live free space excludes materialized workspace and replay files. Their
        # reservations still include them, so credit those bytes once on this device.
        device = _device_of(config.spool_dir)
        free_bytes = live_free_bytes + sum(r.written_bytes for r in (*self._replays, *self._leases) if r.device == device)
        decision = evaluate_admission(
            AdmissionRequest(request_id=request_id, claim=claim),
            CapacitySnapshot(
                observed_at=time.time(),
                fact_qualities={"total_disk_mb": "measured", "queue_active": "measured"},
                total_disk_mb=max(0, free_bytes // (1024 * 1024)),
                used_disk_mb=math.ceil(self._reserved_bytes / (1024 * 1024)),
                active_by_queue={QueueClass.INTERACTIVE: self._active} if limit_concurrency else {},
                queue_limits={QueueClass.INTERACTIVE: config.global_concurrency} if limit_concurrency else {},
            ),
        )
        if not decision.accepted:
            if any(reason.resource_class == "disk" for reason in decision.details.reasons):
                raise SttStorageUnavailable("Configured STT spool storage has insufficient reserved capacity", decision=decision)
            raise SttConcurrencyUnavailable("STT concurrency limit is currently exhausted", decision=decision)
        if free_bytes - self._reserved_bytes < reservation + config.min_free_bytes:
            shortage_claim = replace(claim, disk_mb=math.ceil(
                (reservation + config.min_free_bytes) / (1024 * 1024)))
            raise SttStorageUnavailable(
                "Configured STT spool storage has insufficient reserved capacity",
                decision=evaluate_admission(
                    AdmissionRequest(request_id, shortage_claim),
                    CapacitySnapshot(observed_at=time.time(), total_disk_mb=free_bytes // (1024 * 1024),
                                     used_disk_mb=math.ceil(self._reserved_bytes / (1024 * 1024))),
                ),
            )
        return decision


GLOBAL_STT_RESOURCE_GATE = SttResourceGate()


async def await_with_cancellation(
    awaitable: Awaitable[_T],
    *,
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]] = (),
    deadline_at: float | None = None,
    on_cancel: Callable[[], None] | None = None,
    discard: Callable[[_T], None] | None = None,
) -> _T:
    """Await one operation while disconnect/cancellation always wins ties.

    When the operation has finished with a result in the same step that cancellation or the deadline
    wins, the result is passed to discard, so a resource it holds (a started child process) is not
    lost with it.
    """
    if deadline_at is not None and time.monotonic() >= deadline_at:
        raise SttDeadlineExceeded("STT request deadline exceeded")
    operation = asyncio.ensure_future(awaitable)
    waiters = [asyncio.create_task(waiter()) for waiter in cancellation_waiters]
    deadline_task: asyncio.Task[None] | None = None
    if deadline_at is not None:
        deadline_task = asyncio.create_task(asyncio.sleep(max(0.0, deadline_at - time.monotonic())))
        waiters.append(deadline_task)
    try:
        if not waiters:
            return await operation
        done, _ = await asyncio.wait({operation, *waiters}, return_when=asyncio.FIRST_COMPLETED)
        cancelled = any(waiter in done for waiter in waiters if waiter is not deadline_task)
        expired = deadline_task in done if deadline_task is not None else False
        if cancelled or expired:
            if cancelled and on_cancel is not None:
                on_cancel()
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
            _discard_result(operation, discard)
            if cancelled:
                raise SttCancelled("STT request cancelled by client disconnect")
            raise SttDeadlineExceeded("STT request deadline exceeded")
        return operation.result()
    except asyncio.CancelledError:
        if not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
        _discard_result(operation, discard)
        raise
    except Exception:
        if not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
        raise
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
        if waiters:
            try:
                await asyncio.gather(*waiters, return_exceptions=True)
            except BaseException:
                # Cancelled while the waiters wind down: the caller will not receive the result, so
                # a started child is discarded here rather than lost (discard is safe to repeat).
                _discard_result(operation, discard)
                raise


def _discard_result(operation: asyncio.Future, discard: Callable[[Any], None] | None) -> None:
    if discard is not None and operation.done() and not operation.cancelled() and operation.exception() is None:
        discard(operation.result())


async def run_media_command(
    command: Sequence[str],
    *,
    timeout_seconds: float,
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]],
    deadline_at: float,
    on_cancel: Callable[[], None] | None,
    max_output_bytes: int = 8 * 1024 * 1024,
) -> tuple[bytes, bytes]:
    """Run a child process and always kill/reap it on cancellation or timeout."""
    process: asyncio.subprocess.Process | None = None
    try:
        # A child that could not start raises its OSError as it always did (the answer to the caller does not
        # change); the failure's cause comes from the errno (``stt_failure.describe``), apart from the exit code and
        # the signal that only a child that started can report.
        process = await await_with_cancellation(
            off_loop_spawn.start(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            ),
            cancellation_waiters=cancellation_waiters,
            deadline_at=deadline_at,
            on_cancel=on_cancel,
            discard=_discard_child,
        )
        try:
            stdout, stderr = await await_with_cancellation(
                asyncio.wait_for(
                    _read_media_output(process, max_output_bytes=max_output_bytes),
                    timeout=timeout_seconds,
                ),
                cancellation_waiters=cancellation_waiters,
                deadline_at=deadline_at,
                on_cancel=on_cancel,
            )
        except asyncio.TimeoutError as error:
            raise SttSetupFailure("STT media command timed out", cause="media_tool_timeout") from error
        if process.returncode != 0:
            raise SttMediaCommandFailed("STT media command failed", **_exit_facts(process.returncode))
        return stdout, stderr
    except (asyncio.CancelledError, SttCancelled, SttDeadlineExceeded, SttResponseLimitExceeded):
        raise
    except FileNotFoundError as error:
        raise SttSetupFailure("Required local media utility is unavailable",
                              detail={"errno": stt_failure.errno_name(error.errno)}) from error
    finally:
        try:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.shield(process.wait())
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    _log_cleanup_failure("media_process", error)
        finally:
            if process is not None:
                process.close()


def _discard_child(process: off_loop_spawn.Child) -> None:
    """A child that started but that no caller will use: kill it and close its pipes."""
    try:
        process.kill()
    except ProcessLookupError:
        pass
    process.close()


def _exit_facts(returncode: int) -> dict[str, Any]:
    """A child's end as a failure's facts: its exit code, or the signal that killed it (a negative return code)."""
    if returncode >= 0:
        return {"detail": {"exit_code": returncode}}
    name = stt_failure.signal_name(-returncode)
    facts: dict[str, Any] = {"detail": {"signal": name}}
    if stt_failure.killed_for_memory(-returncode):
        facts.update(cause="low_memory")
    return facts


def unreadable_audio_facts(error: SttSetupFailure) -> dict[str, Any]:
    """The cause of "this file is not audio" built from a media tool's failure: the tool's refusal is the file's fault.

    A tool that was killed (a signal) did not refuse anything, so the failure keeps its own cause, though the answer
    to the caller stays the same.
    """
    return stt_failure.adopt(error) if "signal" in error.detail else {}


async def _read_media_output(
    process: asyncio.subprocess.Process,
    *,
    max_output_bytes: int,
) -> tuple[bytes, bytes]:
    if process.stdout is None or process.stderr is None:
        raise SttSetupFailure("STT media command did not expose output streams")
    stdout, stderr = await asyncio.gather(
        _read_limited_stream(process.stdout, max_output_bytes),
        _read_limited_stream(process.stderr, max_output_bytes),
    )
    await process.wait()
    return stdout, stderr


async def _read_limited_stream(reader: asyncio.StreamReader, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await reader.read(64 * 1024):
        total += len(chunk)
        if total > max_bytes:
            raise SttResponseLimitExceeded("STT media command output exceeds the configured limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def probe_audio(
    source_path: Path,
    *,
    config: SttExecutionConfig,
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]],
    deadline_at: float,
    on_cancel: Callable[[], None] | None,
    enforce_format_limits: bool = True,
) -> ProbedAudio:
    stdout, _ = await run_media_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,sample_rate,channels:stream_disposition=default",
            "-of",
            "json=compact=1",
            os.fspath(source_path),
        ],
        timeout_seconds=min(30.0, config.timeout_seconds),
        cancellation_waiters=cancellation_waiters,
        deadline_at=deadline_at,
        on_cancel=on_cancel,
        max_output_bytes=config.max_media_output_bytes,
    )
    try:
        payload = json.loads(stdout.decode("utf-8"))
        audio_streams = [
            stream for stream in (payload.get("streams") or [])
            if isinstance(stream, Mapping) and stream.get("codec_type") == "audio"
        ]
        audio_index = next((i for i, row in enumerate(audio_streams)
                            if (row.get("disposition") or {}).get("default")), 0)
        stream = audio_streams[audio_index]
        sample_rate = int(stream.get("sample_rate"))
        channels = int(stream.get("channels"))
        duration = _finite_positive_or_none(
            (payload.get("format") or {}).get("duration")
        )
    except (IndexError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SttMediaCommandFailed("STT media probe returned invalid audio metadata") from error
    if sample_rate <= 0 or channels <= 0:
        raise SttMediaCommandFailed("STT media probe returned invalid audio metadata")
    if enforce_format_limits and (sample_rate > config.max_sample_rate or channels > config.max_channels):
        raise SttResourceLimitExceeded("Audio format exceeds the configured STT limit")
    # Container and packet durations can be absent or false. Only bounded PCM
    # decoding enforces duration/decoded-byte budgets; this duration is advisory.
    return ProbedAudio(duration or 0.0, sample_rate, channels, audio_index)


def _finite_positive_or_none(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


# A streaming container may have no duration. Reserve one minute first and
# double only when the decoder fills it, up to the same hard output limit.
UNKNOWN_DURATION_TRIAL_S = 60


async def decode_planning_pcm(
    source_path: Path,
    destination_path: Path,
    *,
    config: SttExecutionConfig,
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]],
    deadline_at: float,
    on_cancel: Callable[[], None] | None,
    sample_rate: int = _PLANNING_SAMPLE_RATE,
    channels: int = 1,
    audio_index: int = 0,
    stop_after_seconds: float | None = None,
    resource_lease: SttResourceLease | None = None,
    expected_duration_seconds: float | None = None,
) -> None:
    """Decode bounded PCM; planning defaults to mono 16 kHz, strict duration checks retain the source format."""
    _validate_media_paths(source_path, config, destination_path)
    bytes_per_second = sample_rate * channels * 2
    frame_bytes = channels * 2
    max_pcm_bytes = min(config.max_decoded_bytes, int(config.max_duration_seconds * sample_rate) * frame_bytes)
    # One complete interleaved frame detects overflow, including stereo input.
    output_limit = max_pcm_bytes + frame_bytes
    if stop_after_seconds is not None:
        output_limit = min(output_limit, (math.floor(stop_after_seconds * sample_rate) + 1) * frame_bytes)
    trial_limit = output_limit
    if resource_lease is not None:
        estimate = expected_duration_seconds or UNKNOWN_DURATION_TRIAL_S
        trial_limit = min(output_limit, (math.ceil(estimate * sample_rate) + 1) * frame_bytes)
    while True:
        if resource_lease is not None:
            existing = resource_lease.written_bytes
            if destination_path.exists():
                existing -= destination_path.stat().st_size
            resource_lease.ensure(existing + trial_limit)
        await run_media_command(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", os.fspath(source_path),
                "-map", f"0:a:{audio_index}",
                "-vn", "-ac", str(channels), "-ar", str(sample_rate), "-f", "s16le",
                # A trial must stop after this much audio, independent of the container clock.
                "-af", f"aresample={sample_rate},asetpts=N/SR/TB",
                "-t", str(trial_limit / bytes_per_second), "-fs", str(trial_limit),
                os.fspath(destination_path),
            ],
            timeout_seconds=config.timeout_seconds,
            cancellation_waiters=cancellation_waiters,
            deadline_at=deadline_at,
            on_cancel=on_cancel,
            max_output_bytes=config.max_media_output_bytes,
        )
        try:
            size = destination_path.stat().st_size
        except OSError as error:
            raise SttSetupFailure("STT planning decode did not create audio") from error
        if size < trial_limit or trial_limit == output_limit:
            break
        trial_limit = min(output_limit, trial_limit * 2)
    if size <= 0:
        raise SttMediaCommandFailed("STT planning decode holds no audio")
    if size > max_pcm_bytes:
        raise SttResourceLimitExceeded("Decoded audio exceeds the configured STT limit")


def _frame_index_bounds(lo: float, hi: float) -> tuple[int, int]:
    """Frame starts whose centre times lie in the window, including exact grid boundaries.

    Correct the rounded index estimate using the same sample-to-time conversion
    as the reader. Dividing seconds by a float hop can lose an on-grid endpoint.
    """
    rate, hop, half = _PLANNING_SAMPLE_RATE, _FRAME_HOP_SAMPLES, _FRAME_SAMPLES // 2
    first = max(0, math.floor((lo * rate - half) / hop))
    if (first * hop + half) / rate < lo:
        first += 1
    last = math.ceil((hi * rate - half) / hop)
    if (last * hop + half) / rate > hi:
        last -= 1
    return first, last


def quietest_frame_reader(pcm_path: Path) -> Callable[[float, float, float], float]:
    """Return ``quietest(lo, hi, near)``: the centre time of the lowest-energy 20 ms frame centred in [lo, hi].

    Frames start every 10 ms. Energy is the sum of squared samples, so ties (digital silence, a flat signal) go to
    the frame nearest ``near``. The reader opens the file for each call and holds only that window in memory.
    """
    rate = _PLANNING_SAMPLE_RATE
    half = _FRAME_SAMPLES // 2

    def quietest(lo: float, hi: float, near: float) -> float:
        first, last = _frame_index_bounds(lo, hi)
        if last < first:
            raise SttSetupFailure("No complete STT energy frame lies inside the cut window")
        # A service record may ask for a wide search. Read one second of frames
        # at a time so the memory cost does not grow with that width.
        best: tuple[int, float] | None = None
        best_centre = near
        near_sample = near * rate
        with pcm_path.open("rb") as handle:
            for block_first in range(first, last + 1, 100):
                block_last = min(last, block_first + 99)
                handle.seek(block_first * _FRAME_HOP_SAMPLES * 2)
                samples = array("h")
                samples.frombytes(handle.read(((block_last - block_first) * _FRAME_HOP_SAMPLES + _FRAME_SAMPLES) * 2))
                if len(samples) < _FRAME_SAMPLES:
                    break
                squares = list(accumulate(map(mul, samples, samples), initial=0))
                frames = (len(samples) - _FRAME_SAMPLES) // _FRAME_HOP_SAMPLES + 1
                for index in range(frames):
                    centre_sample = (block_first + index) * _FRAME_HOP_SAMPLES + half
                    score = (squares[index * _FRAME_HOP_SAMPLES + _FRAME_SAMPLES] - squares[index * _FRAME_HOP_SAMPLES],
                             abs(centre_sample - near_sample))
                    if best is None or score < best:
                        best, best_centre = score, centre_sample / rate
        if best is None:
            raise SttSetupFailure("No complete STT energy frame lies inside the decoded audio")
        return best_centre

    return quietest


def plan_quietest_frame_segments(
    *,
    duration_seconds: float,
    quietest_frame: Callable[[float, float, float], float],
    target_seconds: float,
    search_seconds: float,
    max_segment_seconds: float,
    max_segments: int,
    sample_rate: int = _PLANNING_SAMPLE_RATE,
) -> list[tuple[float, float]]:
    """Cut at the quietest frame near each multiple of the target; no overlap, no segment above the hard maximum.

    The cut for target ``k * T`` is searched in ``k * T +- W`` (W is the record's search width). The
    range is clipped to what keeps the segment ending at the cut within ``max_segment_seconds``, so the maximum is
    kept even when the signal gives no quiet place. Cutting stops when the rest of the file fits one segment of at
    most ``T`` plus a quarter of ``T`` (and never more than the hard maximum). If a zero/narrow search window
    contains no frame centre, inspect the nearest frame that keeps the hard maximum. Segments tile the file exactly.
    """
    if max_segment_seconds < target_seconds:
        raise SttConfigurationError("STT max_segment_seconds must be at least target_seconds")
    # ffmpeg rounds extraction times to source samples. A fractional-sample
    # maximum must be rounded down before planning, never after a chunk is sent.
    max_segment_seconds = math.floor(max_segment_seconds * sample_rate) / sample_rate
    width = min(search_seconds, target_seconds / 2)
    min_segment_seconds = min(_MIN_SEGMENT_SECONDS, target_seconds / 2)
    end_limit = min(max_segment_seconds, target_seconds * (1.0 + _TAIL_FRACTION_OF_TARGET))
    cuts: list[float] = []
    previous = 0.0
    while _segment_sample_count(previous, duration_seconds, sample_rate) > math.floor(end_limit * sample_rate):
        if len(cuts) + 2 > max_segments:
            raise SttResourceLimitExceeded("Audio requires more STT segments than configured", cause="too_many_segments")
        target = target_seconds * (len(cuts) + 1)
        safe_lowest = previous + min_segment_seconds
        safe_highest = min(previous + max_segment_seconds, duration_seconds - min_segment_seconds)
        highest = min(safe_highest, target + width)
        lowest = max(safe_lowest, target - width)
        first, last = _frame_index_bounds(lowest, highest)
        if first > last:
            first, last = _frame_index_bounds(safe_lowest, safe_highest)
            if first > last:
                raise SttSetupFailure("No legal STT energy frame keeps the hard maximum")
            near = round((target * _PLANNING_SAMPLE_RATE - _FRAME_SAMPLES // 2) / _FRAME_HOP_SAMPLES)
            index = min(max(near, first), last)
            lowest = highest = (index * _FRAME_HOP_SAMPLES + _FRAME_SAMPLES // 2) / _PLANNING_SAMPLE_RATE
        cut = min(max(quietest_frame(lowest, highest, min(max(target, lowest), highest)), lowest), highest)
        cuts.append(cut)
        previous = cut
    boundaries = [0.0, *cuts, duration_seconds]
    return list(zip(boundaries[:-1], boundaries[1:]))


def long_silences(pcm_path: Path, *, duration_seconds: float, target_seconds: float) -> list[tuple[float, float]]:
    """The silences that get a piece of their own: long for a piece of ``target_seconds``, and far quieter than the
    loudest moment of the recording. A recording that is much shorter than such a piece has none.

    Room noise counts as silence, a recording that is quiet or loud throughout has none. An eighth of the samples is
    enough for a level and keeps four hours of sound at a few seconds of work.
    """
    shortest = max(target_seconds * _LONG_SILENCE_FRACTION_OF_TARGET, 2 * _SILENCE_EDGE_SECONDS + 2 * _MIN_SEGMENT_SECONDS)
    if duration_seconds <= target_seconds * (1 - _LONG_SILENCE_FRACTION_OF_TARGET):
        return []
    size = round(_LEVEL_SECONDS * _PLANNING_SAMPLE_RATE)
    levels: list[float] = []
    with pcm_path.open("rb") as handle:
        while raw := handle.read(size * 2):
            samples = array("h")
            samples.frombytes(raw[:len(raw) - len(raw) % 2])
            thin = samples[::8]
            if thin:
                levels.append(sum(map(mul, thin, thin)) / len(thin))
    loud = sorted(levels)[-3:][:1]  # not the very loudest: a click is no speech
    found: list[tuple[float, float]] = []
    start: int | None = None
    for index, level in enumerate([*levels, math.inf]):
        if loud and level < loud[0] * _SILENT_BELOW_LOUD:
            start = index if start is None else start
        elif start is not None:
            if (index - start) * _LEVEL_SECONDS >= shortest:
                found.append((round(start * _LEVEL_SECONDS, 1), round(index * _LEVEL_SECONDS, 1)))
            start = None
    return found


def plan_around_silences(
    *, duration_seconds: float, silences: Sequence[tuple[float, float]],
    quietest_frame: Callable[[float, float, float], float], max_segments: int, **options: Any,
) -> list[tuple[float, float]]:
    """The usual plan for each stretch of sound and each long silence by itself. The pieces still tile the whole file:
    nothing is left out, so sound taken for silence by mistake is transcribed too. Without a long silence, or when this
    would break a limit, it is the usual plan of the whole file."""
    def usual(low: float, high: float) -> list[tuple[float, float]]:
        plan = plan_quietest_frame_segments(
            duration_seconds=high - low, max_segments=max_segments, **options,
            quietest_frame=lambda lo, hi, near: quietest_frame(low + lo, low + hi, low + near) - low)
        ends = [low, *(low + end for _, end in plan[:-1]), high]
        return list(zip(ends[:-1], ends[1:]))

    def quiet_cut(near: float) -> float:
        half = _SILENCE_EDGE_SECONDS / 2
        return quietest_frame(near - half, near + half, near)

    if not silences:
        return usual(0.0, duration_seconds)
    try:
        bounds = [0.0]
        for start, end in silences:
            bounds += [quiet_cut(start + _SILENCE_EDGE_SECONDS)] if start > 0 else []
            bounds += [quiet_cut(end - _SILENCE_EDGE_SECONDS)] if end < duration_seconds - _LEVEL_SECONDS else []
        bounds.append(duration_seconds)
        pieces = [piece for low, high in zip(bounds[:-1], bounds[1:]) for piece in usual(low, high)]
        rate = options.get("sample_rate", _PLANNING_SAMPLE_RATE)
        longest = math.floor(options["max_segment_seconds"] * rate)
        if len(pieces) <= max_segments and all(0 < _segment_sample_count(*piece, rate) <= longest for piece in pieces):
            return pieces
    except (SttSetupFailure, SttResourceLimitExceeded):
        pass
    return usual(0.0, duration_seconds)


def _segment_sample_count(start: float, end: float, sample_rate: int) -> int:
    """Measure endpoints on the source sample grid, avoiding float subtraction ties."""
    return round(end * sample_rate) - round(start * sample_rate)


async def extract_segment(
    source_path: Path,
    destination_path: Path,
    *,
    start_seconds: float,
    end_seconds: float,
    config: SttExecutionConfig,
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]],
    deadline_at: float,
    on_cancel: Callable[[], None] | None,
    source_format: tuple[int, int],
    source_is_pcm: bool = False,
    audio_index: int = 0,
) -> None:
    _validate_media_paths(source_path, config, destination_path)
    expected = end_seconds - start_seconds
    rate, channels = source_format
    # Only raw PCM supports exact input seeking. Compressed sources must decode
    # from the beginning and trim on the same integer sample grid. Times are
    # counted from the samples, as in planning, so a gap in the recording's
    # own times cannot shorten a piece.
    start_sample = round(start_seconds * rate)
    seek_sample = (start_sample // rate) * rate if source_is_pcm else 0
    input_options = (["-f", "s16le", "-ar", str(rate), "-ac", str(channels),
                      "-ss", str(seek_sample / rate)] if source_is_pcm else [])
    trim = f"atrim=start_sample={start_sample-seek_sample}:end_sample={round(end_seconds*rate)-seek_sample}"
    if not source_is_pcm:
        trim = f"aresample={rate}," + trim
    await run_media_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *input_options,
            "-i",
            os.fspath(source_path),
            "-map", f"0:a:{audio_index}",
            "-af", trim + ",asetpts=N/SR/TB",
            "-t", str(_segment_sample_count(start_seconds, end_seconds, rate) / rate),
            "-fs", str(config.max_decoded_bytes),
            "-vn", "-ar", str(rate), "-ac", str(channels),
            "-acodec",
            "pcm_s16le",
            os.fspath(destination_path),
        ],
        timeout_seconds=config.timeout_seconds,
        cancellation_waiters=cancellation_waiters,
        deadline_at=deadline_at,
        on_cancel=on_cancel,
        max_output_bytes=config.max_media_output_bytes,
    )
    # WAV is fixed PCM16; this postcondition makes the disk bound concrete even
    # if a media utility emits an unexpected container or duration.
    try:
        size = destination_path.stat().st_size
    except OSError as error:
        raise SttSetupFailure("STT segment extraction did not create audio") from error
    if size <= 44 or size > config.max_decoded_bytes:
        raise SttResourceLimitExceeded("Extracted STT segment exceeds the configured limit")
    pcm_path = destination_path.with_suffix(".verify.pcm")
    verification_cleanup = SttCleanupOwner()
    verification_cleanup.add("verification_pcm", lambda: _unlink_chunk_path(pcm_path))
    verified = False
    try:
        # The extractor promises PCM16 WAV. Retain its sample rate/channels:
        # resampling can round a one-source-sample overrun down to the maximum.
        try:
            with wave.open(os.fspath(destination_path)) as audio:
                rate, channels = audio.getframerate(), audio.getnchannels()
                if audio.getsampwidth() != 2:
                    raise SttSetupFailure("STT segment extraction did not create PCM16 audio")
        except (wave.Error, EOFError) as error:
            raise SttSetupFailure("STT segment extraction did not create PCM16 audio") from error
        if rate > config.max_sample_rate or channels > config.max_channels:
            raise SttResourceLimitExceeded("Extracted STT segment exceeds the configured audio format")
        await decode_planning_pcm(destination_path, pcm_path, config=config,
            cancellation_waiters=cancellation_waiters, deadline_at=deadline_at, on_cancel=on_cancel,
            sample_rate=rate, channels=channels)
        actual_duration = pcm_path.stat().st_size / (rate * channels * 2)
        if actual_duration > config.max_segment_seconds:
            raise SttSetupFailure("STT segment extraction exceeds the engine's hard maximum")
        if abs(actual_duration - expected) > 0.1:
            raise SttSetupFailure("STT segment extraction has an unexpected duration")
        verified = True
    finally:
        await verification_cleanup.aclose()
        if verified and verification_cleanup.failed:
            raise SttCleanupFailure("STT verification cleanup failed")


# Every name ``chunking_blockers`` can return: the fixed list a refusal may name (never request text).
CHUNKING_BLOCKERS = tuple(STT_SPLIT_BLOCKERS)
# Formats whose pieces the gateway merges: the reply is one JSON object per piece.
SPLITTABLE_RESPONSE_FORMATS = ("json", "verbose_json")


def chunking_blockers(fields: Sequence[tuple[str, str]], *, file_count: int) -> tuple[str, ...]:
    """The request options that keep the pieces' replies from being merged into the one reply asked for.

    Empty means the envelope can be cut. Names come from ``CHUNKING_BLOCKERS`` only.
    """
    blockers: list[str] = []
    if file_count != 1:
        blockers.append("more than one file")
    names = [name for name, _ in fields]
    values = {name: value for name, value in fields}
    response_format = values.get("response_format", "json").strip().lower()
    if response_format not in SPLITTABLE_RESPONSE_FORMATS:
        named = f"response_format={response_format}"
        blockers.append(named if named in CHUNKING_BLOCKERS else "response_format")
    if _as_bool(values.get("stream", False)):
        blockers.append("stream")
    if "chunking_strategy" in names:
        blockers.append("chunking_strategy")
    if any(name == "include" or name.startswith("include[") for name in names):
        blockers.append("include")
    if any(name == "timestamp_granularities" or name.startswith("timestamp_granularities[") for name in names):
        blockers.append("timestamp_granularities")
    return tuple(blockers)


def request_supports_chunking(fields: Sequence[tuple[str, str]], *, file_count: int) -> bool:
    """Return true only for the OpenAI envelope this module can preserve: ``json`` or ``verbose_json`` replies.

    The one place that says which requests are cut. ``text``, ``srt`` and ``vtt`` are not merged: their replies are
    not JSON objects, and the gateway does not rebuild them from pieces.
    """
    return not chunking_blockers(fields, file_count=file_count)


def service_response_transforms(backend_config: Mapping[str, Any]) -> list[Any]:
    """The transform rows a speech-to-text service declares; their response phase runs on every JSON reply."""
    return transform_specs(_thaw(backend_config.get("transforms")))


def _wants_verbose(fields: Sequence[tuple[str, str]]) -> bool:
    return any(name == "response_format" and value.strip().lower() == "verbose_json" for name, value in fields)


def uncut_upload_needs_decode(config: SttExecutionConfig, *, streaming: bool = False) -> bool:
    native = config.native_long_audio_streaming if streaming else config.native_long_audio_offline
    return config.max_segment_declared and not native


async def guard_uncut_uploads(
    paths: Sequence[Path], *, config: SttExecutionConfig,
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]], deadline_at: float,
    on_cancel: Callable[[], None] | None, streaming: bool = False,
    resource_lease: SttResourceLease | None = None,
    fields: Sequence[tuple[str, str]] | None = None,
    site: stt_failure.RunSite | None = None,
) -> None:
    """Refuse a whole file over a known maximum before sending it.

    ``fields`` (the request's form fields, when the caller has them) lets the refusal name which option kept the
    file from being cut.

    D47 amendment 2: native long audio for this mode deliberately bypasses the
    chunk maximum. An undeclared/derived maximum cannot justify a refusal.
    """
    if not uncut_upload_needs_decode(config, streaming=streaming):
        return
    for index, path in enumerate(paths):
        pcm_path = path.parent / f"uncut-{index}-source.pcm"
        _validate_media_paths(path, config, pcm_path)
        try:
            if site is not None:
                site.at("probe")
            probed = await probe_audio(path, config=config, cancellation_waiters=cancellation_waiters,
                                       deadline_at=deadline_at, on_cancel=on_cancel, enforce_format_limits=False)
            if site is not None:
                site.at("decode")
            await decode_planning_pcm(path, pcm_path, config=config, cancellation_waiters=cancellation_waiters,
                                      deadline_at=deadline_at, on_cancel=on_cancel,
                                      sample_rate=probed.sample_rate, channels=probed.channels,
                                      audio_index=probed.audio_index, stop_after_seconds=config.max_segment_seconds, resource_lease=resource_lease,
                                      expected_duration_seconds=probed.duration_seconds)
            duration = pcm_path.stat().st_size / (probed.sample_rate * probed.channels * 2)
        except SttMediaCommandFailed as error:
            raise SttInvalidAudio("STT input is not readable audio", **unreadable_audio_facts(error)) from error
        finally:
            _unlink_chunk_path(pcm_path)
        if duration > config.max_segment_seconds:
            blocked_by = chunking_blockers(fields, file_count=len(paths)) if fields is not None else ()
            if fields is not None and not blocked_by and not config.chunking_enabled:
                blocked_by = ("chunking disabled",)
            # The probe's length is advisory (a container can lie); name it only when it agrees the file is over the limit.
            reported = probed.duration_seconds if probed.duration_seconds > config.max_segment_seconds else None
            raise SttAudioNotSplittable("unsupported_request", limit_seconds=config.max_segment_seconds,
                                        blocked_by=blocked_by, duration_seconds=reported)


def _may_send_whole(config: SttExecutionConfig, probed: ProbedAudio | None, *, duration_verified: bool) -> bool:
    """Whether a file whose cut failed may go whole under the setup policy and recorded limit."""
    if config.setup_failure_policy != "passthrough":
        return False
    return (
        config.native_long_audio_offline
        or not config.max_segment_declared
        or (duration_verified and probed is not None and probed.duration_seconds <= config.max_segment_seconds)
    )


def _unplanned_outcome(
    config: SttExecutionConfig, probed: ProbedAudio | None, error: SttSetupFailure, *, duration_verified: bool = False,
    verified_duration_seconds: float | None = None,
) -> ChunkingOutcome:
    """The cut could not be planned: send the file whole only when the engine can take it, else refuse it."""
    if _may_send_whole(config, probed, duration_verified=duration_verified):
        return ChunkingOutcome("passthrough", 0, "setup_failed_before_attempt", verified_duration_seconds=verified_duration_seconds)
    if config.setup_failure_policy != "passthrough" or config.native_long_audio_offline:
        raise error
    if probed is None:
        reason = "unknown_duration"
    else:
        reason = "split_failed"
    raise SttAudioNotSplittable(reason, limit_seconds=config.max_segment_seconds,
                                duration_seconds=probed.duration_seconds if probed is not None else None) from error


async def execute_chunking(
    *, source_path: Path, source_stem: str, fields: Sequence[tuple[str, str]], config: SttExecutionConfig,
    post_file: Callable[[Path, str], Awaitable[UpstreamResponse]],
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]], deadline_at: float,
    on_cancel: Callable[[], None] | None, on_attempt_started: Callable[[int], None] | None = None,
    cleanup: "SttCleanupOwner | None" = None,
    resource_lease: SttResourceLease | None = None,
    site: stt_failure.RunSite | None = None,
    piece_format: tuple[int, int] | None = None,
) -> ChunkingOutcome:
    """Release shared media as soon as chunk processing ends, even with an outer owner.

    ``site`` follows the run (its stage, the piece, the plan and the progress) for whoever answers the request.
    """
    owner = cleanup if cleanup is not None else SttCleanupOwner()
    site = site if site is not None else stt_failure.RunSite()
    completed = False
    try:
        outcome = await _execute_chunking(source_path=source_path, source_stem=source_stem, fields=fields, config=config,
            post_file=post_file, cancellation_waiters=cancellation_waiters, deadline_at=deadline_at,
            on_cancel=on_cancel, on_attempt_started=on_attempt_started, cleanup=owner, resource_lease=resource_lease,
            site=site, piece_format=piece_format)
        completed = True
        return outcome
    finally:
        await owner.release("extraction_pcm", lambda: _unlink_chunk_path(source_path.parent / "extraction-source.pcm"))
        if cleanup is None:
            if completed:
                site.at("cleanup")  # a failure in flight keeps the stage it happened in
            await owner.aclose()
            if completed and owner.failed:
                raise SttCleanupFailure("STT request cleanup failed")


async def _execute_chunking(
    *,
    source_path: Path,
    source_stem: str,
    fields: Sequence[tuple[str, str]],
    config: SttExecutionConfig,
    post_file: Callable[[Path, str], Awaitable[UpstreamResponse]],
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]],
    deadline_at: float,
    on_cancel: Callable[[], None] | None,
    on_attempt_started: Callable[[int], None] | None = None,
    cleanup: "SttCleanupOwner",
    resource_lease: SttResourceLease | None = None,
    site: stt_failure.RunSite,
    piece_format: tuple[int, int] | None,
) -> ChunkingOutcome:
    """Probe, plan, extract, and submit chunks without a whole-file replay."""
    _validate_media_paths(source_path, config, source_path.parent / "planning-16k.pcm")
    if not config.chunking_enabled or not request_supports_chunking(fields, file_count=1):
        return ChunkingOutcome("passthrough", 0, "ineligible_envelope")

    probed: ProbedAudio | None = None
    planning_duration: float | None = None
    verified_duration: float | None = None
    piece_rate = _PLANNING_SAMPLE_RATE
    piece_channels = 1
    extraction_source = source_path
    source_is_pcm = False
    pcm_path = source_path.parent / "planning-16k.pcm"
    silences: list[tuple[float, float]] = []
    try:
        site.at("probe")
        probed = await probe_audio(
            source_path,
            config=config,
            cancellation_waiters=cancellation_waiters,
            deadline_at=deadline_at,
            on_cancel=on_cancel,
            enforce_format_limits=False,
        )
        site.at("decode")
        audio_index = probed.audio_index
        # Keep the private energy signal independent of the WAVs sent to the service.
        # Existing services keep the original samples unless the source exceeds the format limits.
        if piece_format is None and (probed.sample_rate > config.max_sample_rate or probed.channels > config.max_channels):
            piece_format = (DEFAULT_WAV_FORMAT["sample_rate"], DEFAULT_WAV_FORMAT["channels"])
        piece_rate, piece_channels = piece_format or (probed.sample_rate, probed.channels)
        if resource_lease is not None:
            resource_lease.workspace = source_path.parent
        if resource_lease is not None and probed.duration_seconds:
            duration = min(probed.duration_seconds, config.max_duration_seconds)
            planning_bytes = min(config.max_decoded_bytes, math.ceil(duration * _PLANNING_SAMPLE_RATE) * 2) + 2
            segment_bytes = min(config.max_decoded_bytes,
                math.ceil(min(duration, config.max_segment_seconds) * piece_rate) * piece_channels * 2 + 128)
            resource_lease.resize(resource_lease.written_bytes + planning_bytes + 2 * segment_bytes)
        cleanup.add("planning_pcm", lambda: _unlink_chunk_path(pcm_path))
        try:
            await decode_planning_pcm(
                source_path,
                pcm_path,
                config=config,
                cancellation_waiters=cancellation_waiters,
                deadline_at=deadline_at,
                on_cancel=on_cancel,
                resource_lease=resource_lease,
                expected_duration_seconds=probed.duration_seconds, audio_index=audio_index,
            )
            planning_duration = pcm_path.stat().st_size / (_PLANNING_SAMPLE_RATE * 2)
            verified_duration = planning_duration + (1 / _PLANNING_SAMPLE_RATE if probed.sample_rate != _PLANNING_SAMPLE_RATE else 0)
            if planning_duration <= 0:
                raise SttMediaCommandFailed("STT planning decode holds no audio")
        except SttMediaCommandFailed as error:
            raise SttInvalidAudio("STT input is not readable audio", **unreadable_audio_facts(error)) from error
        probed = ProbedAudio(planning_duration, _PLANNING_SAMPLE_RATE, 1)
        # A piece alone is a request alone: an engine that charges, or that takes long sound whole, keeps the usual plan.
        if not config.native_long_audio_offline and not engine_is_priced(config):
            silences = await asyncio.to_thread(long_silences, pcm_path, duration_seconds=planning_duration,
                                               target_seconds=config.target_seconds)
        if planning_duration <= config.chunk_above_seconds and not silences:
            return ChunkingOutcome("passthrough", 0, "below_threshold", verified_duration_seconds=verified_duration)
        plan_options = dict(silences=silences, quietest_frame=quietest_frame_reader(pcm_path), target_seconds=config.target_seconds,
            search_seconds=config.search_seconds, max_segment_seconds=config.max_segment_seconds,
            max_segments=config.max_segments, sample_rate=piece_rate)
        site.at("plan")
        segments = await asyncio.to_thread(plan_around_silences, duration_seconds=planning_duration, **plan_options)
        projected_piece_bytes = math.ceil(verified_duration * piece_rate) * piece_channels * 2
        use_shared_pcm = len(segments) > 1 and projected_piece_bytes <= config.max_decoded_bytes
        if resource_lease is not None and len(segments) > 1:
            segment_bytes = min(config.max_decoded_bytes,
                max(_segment_sample_count(start, end, piece_rate) for start, end in segments) * piece_channels * 2 + 128)
            base_bytes = resource_lease.written_bytes + 2 * segment_bytes
            resource_lease.resize(base_bytes)
            if use_shared_pcm and (piece_rate != _PLANNING_SAMPLE_RATE or piece_channels != 1):
                try:
                    resource_lease.resize(base_bytes + projected_piece_bytes + piece_channels * 2)
                except SttResourceLimitExceeded:
                    use_shared_pcm = False
        if use_shared_pcm:
            extraction_source = source_path.parent / "extraction-source.pcm"
            source_is_pcm = True
            cleanup.add("extraction_pcm", lambda: _unlink_chunk_path(extraction_source))
            if piece_rate == _PLANNING_SAMPLE_RATE and piece_channels == 1:
                pcm_path.replace(extraction_source)
            else:
                await decode_planning_pcm(source_path, extraction_source, config=config,
                    cancellation_waiters=cancellation_waiters, deadline_at=deadline_at, on_cancel=on_cancel,
                    sample_rate=piece_rate, channels=piece_channels,
                    resource_lease=resource_lease, expected_duration_seconds=verified_duration, audio_index=audio_index)
            decoded_duration = extraction_source.stat().st_size / (piece_rate * piece_channels * 2)
            if decoded_duration != planning_duration:
                segments = await asyncio.to_thread(plan_around_silences, duration_seconds=decoded_duration, **plan_options)
            planning_duration = decoded_duration
            verified_duration = planning_duration
            probed = ProbedAudio(planning_duration, piece_rate, piece_channels)
    except (
        asyncio.CancelledError,
        SttCancelled,
        SttDeadlineExceeded,
        SttResourceLimitExceeded,
        SttBackendTimeout,
        SttBackendUnavailable,
    ):
        raise
    except SttSetupFailure as error:
        return _unplanned_outcome(config, probed, error, duration_verified=planning_duration is not None, verified_duration_seconds=verified_duration)
    except OSError as error:
        return _unplanned_outcome(config, probed, SttSetupFailure("STT planning could not read the decoded audio", **stt_failure.os_facts(error)),
                                  duration_verified=planning_duration is not None, verified_duration_seconds=verified_duration)
    finally:
        await cleanup.release("planning_pcm", lambda: _unlink_chunk_path(pcm_path))

    if config.max_segment_declared and planning_duration > config.max_segment_seconds and (
        not segments or len(segments) <= 1 or any(
            _segment_sample_count(start, end, piece_rate) > math.floor(config.max_segment_seconds * piece_rate)
            for start, end in segments)
    ):
        raise SttAudioNotSplittable("split_failed", limit_seconds=config.max_segment_seconds, duration_seconds=planning_duration)
    if not segments or len(segments) <= 1:
        return ChunkingOutcome("passthrough", 0, "single_segment_plan", verified_duration_seconds=verified_duration)
    if len(segments) > config.max_segments:
        raise SttResourceLimitExceeded("Audio requires more STT segments than configured", cause="too_many_segments")

    # A service declares per-chunk fields its engine adds beside the text (such as
    # a {"timing": ...} diagnostic) as response transform rows; they run on each
    # chunk before the merge check. A row that cannot run is a setup failure,
    # found by a trial run before any chunk is uploaded.
    response_transforms = service_response_transforms(config.backend_config)
    try:
        run_response_pipeline(response_transforms, {"text": ""})
    except (KeyError, TypeError, ValueError) as error:
        if _may_send_whole(config, probed, duration_verified=planning_duration is not None):
            return ChunkingOutcome("passthrough", 0, "setup_failed_before_attempt", verified_duration_seconds=verified_duration)
        raise SttSetupFailure("STT service response transforms cannot run") from error
    payloads: list[Mapping[str, Any]] = []
    first_silent_response: UpstreamResponse | None = None
    verbose = _wants_verbose(fields)
    attempts_started = 0
    priced = engine_is_priced(config)
    site.planned(len(segments), config.target_seconds, total_s=segments[-1][1])
    for index, (start, end) in enumerate(segments):
        site.at("extract", index + 1)
        chunk_path = source_path.parent / f"segment-{index:03d}.wav"
        _validate_media_paths(source_path, config, chunk_path)
        cleanup.add(f"segment_{index:03d}", lambda path=chunk_path: _unlink_chunk_path(path))
        try:
            await wait_for_memory(site, cancellation_waiters=cancellation_waiters, deadline_at=deadline_at, on_cancel=on_cancel)
            try:
                await extract_segment(
                    extraction_source,
                    chunk_path,
                    start_seconds=start,
                    end_seconds=end,
                    config=config,
                    cancellation_waiters=cancellation_waiters,
                    deadline_at=deadline_at,
                    on_cancel=on_cancel,
                    source_format=(piece_rate, piece_channels),
                    source_is_pcm=source_is_pcm, audio_index=0 if source_is_pcm else audio_index,
                )
            except SttSetupFailure as error:
                # Extraction failure before the first backend attempt may use
                # the configured explicit setup policy.  After progress it can
                # never silently replay the original audio.
                if attempts_started == 0:
                    if _may_send_whole(config, probed, duration_verified=planning_duration is not None):
                        site.unplanned()
                        return ChunkingOutcome("passthrough", 0, "setup_failed_before_attempt", verified_duration_seconds=verified_duration)
                    if config.setup_failure_policy == "passthrough":
                        raise SttAudioNotSplittable("split_failed", limit_seconds=config.max_segment_seconds,
                                                            duration_seconds=planning_duration) from error
                raise SttChunkAttemptError("STT segment extraction failed after chunk progress",
                                           **stt_failure.adopt(error)) from error

            attempts_started += 1
            if on_attempt_started is not None:
                on_attempt_started(attempts_started)
            response = None
            for part_try in range(1, stt_failure.MAX_TRIES_PER_PART + 1):
                site.at("send")
                can_repeat = part_try < stt_failure.MAX_TRIES_PER_PART and site.retries < stt_failure.MAX_RETRIES_PER_REQUEST
                advised = None
                try:
                    response = await _send_part(post_file, chunk_path, f"{source_stem}.chunk{index:03d}.wav", site)
                except (SttBackendTimeout, SttBackendUnavailable, SttChunkAttemptError) as error:
                    failure = stt_failure.classify(error, site)
                    if not can_repeat or not stt_failure.may_retry(failure, engine_is_priced=priced):
                        raise
                else:
                    if upstream_response_succeeded(response.status_code) or not can_repeat:
                        break
                    site.at("read")
                    failure = stt_failure.make("engine_refused", site, detail={"status": response.status_code})
                    if not stt_failure.may_retry(failure, engine_is_priced=priced):
                        break
                    advised = retry_after(next((v for k, v in response.headers.items() if k.lower() == "retry-after"), None))
                    if advised is not None and int(advised) >= deadline_at - time.monotonic():
                        break  # keep the refusal when the requested wait cannot fit
                delay = int(advised) if advised is not None else stt_failure.RETRY_DELAYS_S[part_try - 1]
                await await_with_cancellation(asyncio.sleep(delay), cancellation_waiters=cancellation_waiters,
                                              deadline_at=deadline_at, on_cancel=on_cancel)
                site.retried(failure, part_try + 1)
            if not upstream_response_succeeded(response.status_code):
                site.at("read")  # the engine answered, and refused this piece
                if not priced and stt_failure.refusal_cause(response.status_code, response.body) == "no_speech":
                    if first_silent_response is None:
                        first_silent_response = response
                    # Keep one payload per planned piece so later verbose times retain their offsets.
                    payloads.append({"text": "", **({"segments": []} if verbose else {}), **({_CUT_OUT: True} if silences else {})})
                    site.piece_done(end - start)
                    continue
                return ChunkingOutcome(
                    "upstream_error",
                    attempts_started,
                    upstream_response=response,
                )
            site.at("read")
            payloads.append(_parse_mergeable_chunk_payload(response.body, response_transforms, verbose=verbose))
            site.piece_done(end - start)
        finally:
            await cleanup.release(f"segment_{index:03d}", lambda path=chunk_path: _unlink_chunk_path(path))

    if first_silent_response is not None and (
        not any(payload["text"].strip() for payload in payloads)
        or (not silences and any(payload.get("usage") is not None for payload in payloads))
    ):
        # Preserve the original refusal for all-silent input or an incomplete usage aggregate.
        # A refused chunk provides no usage measurement; do not invent one or drop known usage.
        return ChunkingOutcome("upstream_error", attempts_started, upstream_response=first_silent_response)
    site.at("merge")
    try:
        # The whole-upload guard may include a spare planning sample. The transcript
        # ends at the same output frame as the last timed word.
        merged = merge_transcription_payloads(
            payloads, pieces=segments if verbose else None,
            duration_seconds=round(segments[-1][1] * piece_rate) / piece_rate, sample_rate=piece_rate)
    except SttChunkResponseError as error:
        raise SttChunkResponseError("STT chunk replies could not be merged", cause="merge_failed") from error
    return ChunkingOutcome("chunked", attempts_started, merged_payload=merged, cut_at_silences=bool(silences))


MEMORY_LOOK_EVERY_S = 1.0


async def wait_for_memory(
    site: stt_failure.RunSite, *, cancellation_waiters: Sequence[Callable[[], Awaitable[None]]],
    deadline_at: float, on_cancel: Callable[[], None] | None,
) -> None:
    """Before a part is cut, wait while the server is short of memory, looking again every second.

    The wait ends when memory has recovered, at the request's cancellation, or at its deadline: the deadline is a failure
    of cause ``low_memory`` that says what memory looked like. A server that is not short costs one read.
    """
    reading = stt_failure.read_memory()
    if not stt_failure.short_of_memory(reading):
        return
    started = time.monotonic()
    try:
        while not stt_failure.memory_recovered(reading):
            try:
                await await_with_cancellation(asyncio.sleep(MEMORY_LOOK_EVERY_S), cancellation_waiters=cancellation_waiters,
                                              deadline_at=deadline_at, on_cancel=on_cancel)
            except SttDeadlineExceeded as error:
                raise SttChunkAttemptError("STT part could not start: the server stayed short of memory",
                                           cause="low_memory", detail=reading.facts()) from error
            reading = stt_failure.read_memory()
    finally:
        site.waited_for_memory(time.monotonic() - started)


async def _send_part(post_file: Callable[[Path, str], Awaitable[UpstreamResponse]], path: Path, filename: str,
                     site: stt_failure.RunSite) -> UpstreamResponse:
    """One try of one part. A failure is raised as the typed error that names its cause (a timeout and an engine that
    could not be reached keep their own types); cancellation and the deadline pass through untouched."""
    try:
        return await post_file(path, filename)
    except (
        TransitionUnavailable,
        asyncio.CancelledError,
        SttCancelled,
        SttDeadlineExceeded,
        SttBackendTimeout,
        SttBackendUnavailable,
    ):
        raise
    except SttExecutionError as error:
        raise SttChunkAttemptError("STT chunk request failed", **stt_failure.adopt(error)) from error
    except OSError as error:
        # The piece's own file could not be read (or opened) while it was sent: a file cause, not the engine's.
        raise SttChunkAttemptError("STT chunk file could not be read",
                                   **stt_failure.adopt(error, stage=site.stage)) from error
    except Exception as error:
        # Anything else is a bug: it names its class and place, never its text.
        raise SttChunkAttemptError("STT chunk request failed", **stt_failure.adopt(error)) from error


def engine_is_priced(config: SttExecutionConfig) -> bool:
    """Whether a part sent twice could be charged twice. It is not when the service record says it costs nothing (a
    local cost class) or when its address is on this machine, and says nothing paid or remote. Any record that says
    neither is treated as priced: only a failure before the audio went out is then sent again."""
    record = _thaw(config.backend_config)
    if not isinstance(record, Mapping) or service_registry.is_remote_provider_config(record):
        return True
    cost_class = str(record.get("cost_class") or "").strip().lower()
    if cost_class in service_registry.LOCAL_PROVIDER_CLASSES:
        return False
    from gateway.model_presentation import model_locality
    return model_locality({"config": record, "base_url": service_registry.engine_base_address(record) or ""}, None) != "local"


def merge_transcription_payloads(
    payloads: Sequence[Mapping[str, Any]], *, pieces: Sequence[tuple[float, float]] | None = None,
    duration_seconds: float | None = None, sample_rate: int = _PLANNING_SAMPLE_RATE,
) -> dict[str, Any]:
    """Join the pieces' replies. Given ``pieces`` (each piece's start and end in the source), merge verbose_json."""
    if not payloads:
        raise SttChunkResponseError("STT chunks returned no transcription payload")
    merged: dict[str, Any] = {"text": join_transcription_text(payload["text"] for payload in payloads)}
    if pieces is not None:
        merged = _merge_verbose(payloads, pieces, merged, duration_seconds=duration_seconds, sample_rate=sample_rate)
    usage = _merge_usage([payload.get("usage") for payload in payloads if not payload.get(_CUT_OUT)])
    if usage is not None:
        merged["usage"] = usage
    return merged


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _merge_verbose(
    payloads: Sequence[Mapping[str, Any]], pieces: Sequence[tuple[float, float]], merged: dict[str, Any], *,
    duration_seconds: float | None, sample_rate: int,
) -> dict[str, Any]:
    """Put every piece's segments (and words) on the source's timeline.

    The planner cuts the source into pieces that tile it exactly (no overlap, no gap), so a segment belongs to the
    piece that produced it and none can appear twice. A piece's offset is its start rounded to the source sample
    (the same rounding the extractor uses), so it is exact; a time the engine reports past its own piece is clamped
    to the piece's end, which keeps the merged timeline in order across pieces.
    """
    if len(pieces) != len(payloads):
        raise SttChunkResponseError("STT chunk count differs from the planned pieces")
    segments: list[dict[str, Any]] = []
    words: list[dict[str, Any]] = []
    for payload, (piece_start, piece_end) in zip(payloads, pieces):
        offset = round(piece_start * sample_rate) / sample_rate
        limit = round(piece_end * sample_rate) / sample_rate
        for segment in payload["segments"]:
            shifted = _shift_timed(segment, offset, limit)
            if isinstance(segment.get("seek"), int) and not isinstance(segment.get("seek"), bool):
                # The verbose_json seek field counts 10 ms frames from the start of the audio the engine was given.
                shifted["seek"] = segment["seek"] + round(offset * _SEEK_FRAMES_PER_SECOND)
            if isinstance(segment.get("words"), list):
                shifted["words"] = [_shift_timed(word, offset, limit) for word in segment["words"]]
            shifted["id"] = len(segments)
            segments.append(shifted)
        if payload.get("words") is not None:
            words.extend(_shift_timed(word, offset, limit) for word in payload["words"])
    # An engine may name a language for a silence too, so a piece with words goes first there.
    spoken_first = sorted(payloads, key=lambda item: not item["text"].strip())
    for field, order in (("task", payloads), ("language", spoken_first)):
        for payload in order:
            if payload_value := payload.get(field):
                merged[field] = payload_value
                break
    if duration_seconds is not None:
        merged["duration"] = duration_seconds
    merged["segments"] = segments
    if words:
        merged["words"] = words
    return merged


def _shift_timed(item: Mapping[str, Any], offset: float, limit: float) -> dict[str, Any]:
    shifted = dict(item)
    shifted["start"] = min(item["start"] + offset, limit)
    shifted["end"] = min(item["end"] + offset, limit)
    return shifted


def _validate_timed_items(items: Any, what: str) -> None:
    if not isinstance(items, list):
        raise SttChunkResponseError(f"STT chunk returned no {what} for verbose_json")
    for item in items:
        if not isinstance(item, Mapping) or not _finite_number(item.get("start")) or not _finite_number(item.get("end")) \
                or item["start"] < 0 or item["end"] < item["start"]:
            raise SttChunkResponseError(f"STT chunk returned a {what} entry without usable times")


def _parse_mergeable_chunk_payload(body: bytes, response_transforms: Sequence[Any] = (), *, verbose: bool = False) -> Mapping[str, Any]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SttChunkResponseError("STT chunk returned non-JSON output") from error
    if not isinstance(payload, Mapping) or not isinstance(payload.get("text"), str):
        raise SttChunkResponseError("STT chunk returned no text")
    payload = run_response_pipeline(list(response_transforms), dict(payload))
    mergeable = _MERGEABLE_TRANSCRIPTION_FIELDS | _VERBOSE_TRANSCRIPTION_FIELDS if verbose else _MERGEABLE_TRANSCRIPTION_FIELDS
    unknown = set(payload) - (_SDK_TRANSCRIPTION_FIELDS | _VERBOSE_TRANSCRIPTION_FIELDS if verbose else _SDK_TRANSCRIPTION_FIELDS)
    unsupported = set(payload) - mergeable
    if unknown or unsupported:
        raise SttChunkResponseError("STT chunk returned a response shape that cannot be merged")
    if payload.get("usage") is not None:
        _validate_usage(payload["usage"])
    if verbose:
        # A reply with no segments cannot be placed on the timeline; failing is better than returning text alone.
        _validate_timed_items(payload.get("segments"), "segments")
        if payload.get("words") is not None:
            _validate_timed_items(payload["words"], "words")
        for segment in payload["segments"]:
            if segment.get("words") is not None:
                _validate_timed_items(segment["words"], "words")
    return payload


def _merge_usage(values: Sequence[Any]) -> dict[str, Any] | None:
    if not any(value is not None for value in values):
        return None
    if any(value is None for value in values) or any(not isinstance(value, Mapping) for value in values):
        raise SttChunkResponseError("STT chunk usage is invalid")
    usages = [dict(value) for value in values]
    for usage in usages:
        _validate_usage(usage)
    kinds = {str(usage.get("type") or "") for usage in usages}
    if len(kinds) != 1:
        raise SttChunkResponseError("STT chunk usage formats differ")
    kind = kinds.pop()
    if kind == "duration":
        return {"type": "duration", "seconds": _sum_number(usages, "seconds")}
    if kind == "tokens":
        merged: dict[str, Any] = {
            "type": "tokens",
            "input_tokens": _sum_number(usages, "input_tokens"),
            "output_tokens": _sum_number(usages, "output_tokens"),
            "total_tokens": _sum_number(usages, "total_tokens"),
        }
        details = [usage.get("input_token_details") for usage in usages]
        if all(detail is None for detail in details):
            return merged
        if any(not isinstance(detail, Mapping) for detail in details):
            raise SttChunkResponseError("STT chunk token usage details differ")
        detail_mappings = [dict(detail) for detail in details]
        detail_shapes = {frozenset(detail) for detail in detail_mappings}
        if len(detail_shapes) != 1:
            raise SttChunkResponseError("STT chunk token usage details differ")
        merged_details: dict[str, int] = {}
        for field in detail_shapes.pop():
            counters = [detail[field] for detail in detail_mappings]
            if any(counter is None for counter in counters):
                if any(counter is not None for counter in counters):
                    raise SttChunkResponseError("STT chunk token usage details differ")
                continue
            merged_details[field] = _sum_integer(counters)
        if merged_details:
            merged["input_token_details"] = merged_details
        return merged
    raise SttChunkResponseError("STT chunk usage format is unsupported")


def _validate_usage(value: Any) -> None:
    if not isinstance(value, Mapping):
        raise SttChunkResponseError("STT chunk usage is invalid")
    kind = value.get("type")
    if kind == "duration":
        _validate_usage_mapping(value, _SDK_DURATION_USAGE_FIELDS, required={"type", "seconds"})
        _validate_duration_seconds(value["seconds"])
        return
    if kind == "tokens":
        _validate_usage_mapping(
            value,
            _SDK_TOKEN_USAGE_FIELDS,
            required={"type", "input_tokens", "output_tokens", "total_tokens"},
        )
        for field in ("input_tokens", "output_tokens", "total_tokens"):
            _validate_integer(value[field])
        details = value.get("input_token_details")
        if details is not None:
            _validate_usage_mapping(details, _SDK_TOKEN_DETAIL_FIELDS, required=set())
            for field in _SDK_TOKEN_DETAIL_FIELDS:
                if field in details and details[field] is not None:
                    _validate_integer(details[field])
        return
    raise SttChunkResponseError("STT chunk usage format is unsupported")


def _validate_usage_mapping(
    value: Mapping[str, Any],
    fields: frozenset[str],
    *,
    required: set[str],
) -> None:
    if set(value) - fields or required - set(value):
        raise SttChunkResponseError("STT chunk usage has unsupported fields")


def _validate_duration_seconds(value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SttChunkResponseError("STT chunk usage is invalid")


def _validate_integer(value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SttChunkResponseError("STT chunk usage is invalid")


def filtered_response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Filter headers after ``httpx.aiter_bytes`` has decoded the body.

    HTTPX exposes decoded content here.  Keeping validators or encodings for
    the upstream representation would lie about the bytes sent to the caller.
    """
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS | _DECODED_RESPONSE_REPRESENTATION_HEADERS
    }


def upstream_response_succeeded(status_code: int) -> bool:
    """The shared terminal-success contract for direct and chunked STT calls."""
    return 200 <= status_code < 300


async def read_bounded_response(
    response: httpx.Response,
    *,
    max_bytes: int,
    cancellation_waiters: Sequence[Callable[[], Awaitable[None]]],
    deadline_at: float,
    on_cancel: Callable[[], None] | None,
) -> bytes:
    """Read one upstream body without allowing it to become an unbounded buffer."""
    chunks: list[bytes] = []
    total = 0
    iterator = response.aiter_bytes().__aiter__()
    while True:
        try:
            chunk = await await_with_cancellation(
                iterator.__anext__(),
                cancellation_waiters=cancellation_waiters,
                deadline_at=deadline_at,
                on_cancel=on_cancel,
            )
        except StopAsyncIteration:
            break
        total += len(chunk)
        if total > max_bytes:
            raise SttResponseLimitExceeded("STT backend response exceeds the configured limit")
        chunks.append(chunk)
    return b"".join(chunks)


class SttCleanupOwner:
    """One route-local owner that attempts every cleanup and records safe failures."""

    def __init__(self) -> None:
        self._actions: list[tuple[str, Callable[[], Awaitable[None] | None]]] = []
        self.failed = False

    def add(self, name: str, action: Callable[[], Awaitable[None] | None]) -> None:
        self._actions.append((name, action))

    async def aclose(self) -> None:
        cancelled = False
        while self._actions:
            name, action = self._actions.pop()
            try:
                await self._run(name, action)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def release(self, name: str, action: Callable[[], Awaitable[None] | None]) -> None:
        for index in range(len(self._actions) - 1, -1, -1):
            registered_name, registered_action = self._actions[index]
            if registered_name == name:
                self._actions.pop(index)
                await self._run(registered_name, registered_action)
                return
        await self._run(name, action)

    async def _run(self, name: str, action: Callable[[], Awaitable[None] | None]) -> None:
        try:
            result = action()
            if result is not None:
                await _await_cleanup(result)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.failed = True
            _log_cleanup_failure(name, error)


async def _await_cleanup(awaitable: Awaitable[None]) -> None:
    task = asyncio.ensure_future(awaitable)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        except Exception as error:
            _log_cleanup_failure("cancelled_cleanup", error)
        raise


def _log_cleanup_failure(resource: str, error: Exception) -> None:
    print(
        f"[gateway] STT cleanup failed for {resource}: {type(error).__name__}",
        flush=True,
    )


def upload_file_parts(form: FormData) -> tuple[list[tuple[str, str]], list[tuple[str, UploadFile]]]:
    fields: list[tuple[str, str]] = []
    files: list[tuple[str, UploadFile]] = []
    for name, value in form.multi_items():
        if isinstance(value, UploadFile):
            files.append((name, value))
        else:
            fields.append((name, str(value)))
    return fields, files


def replace_model_field(
    fields: Sequence[tuple[str, str]],
    *,
    model: str,
) -> list[tuple[str, str]]:
    result = [(name, value) for name, value in fields if name != "model"]
    result.append(("model", model))
    return result


def source_path(upload: UploadFile) -> Path:
    path = getattr(upload.file, "name", None)
    if not isinstance(path, str) or not path:
        raise SttSetupFailure("STT upload did not spool to a file")
    return Path(path)


def _sum_number(items: Sequence[Mapping[str, Any]], key: str) -> int | float:
    values: list[int | float] = []
    for item in items:
        value = item.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise SttChunkResponseError("STT chunk usage is invalid")
        values.append(value)
    total = sum(values)
    return int(total) if all(isinstance(value, int) for value in values) else total


def _sum_integer(values: Sequence[Any]) -> int:
    for value in values:
        _validate_integer(value)
    return sum(values)


def _unlink_chunk_path(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _disk_free_bytes(path: Path) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError as error:
        raise SttStorageUnavailable("Configured STT spool storage is unavailable") from error


def _device_of(path: Path) -> int:
    try:
        return os.stat(path).st_dev
    except OSError as error:
        raise SttStorageUnavailable("Configured STT spool storage is unavailable") from error


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _freeze_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    frozen: dict[str, Any] = {}
    for key, item in value.items():
        frozen[str(key)] = _freeze_value(item)
    return MappingProxyType(frozen)


def _thaw(value: Any) -> Any:
    """A plain copy of a frozen config value, for code that expects dicts and lists."""
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_value(item) for item in value)
    return value
