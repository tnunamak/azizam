"""The run core, the job service and adapter availability of code-to-data S6 (docs/design/CODE_TO_DATA_S4_S8.md,
sections 5 and 7).

``WorkflowRunCore`` accepts a run (``submit_run``, section 7.2), runs a queued job from what it pinned
(``execute_run``, the dispatch checks of 5.2) and decides at start what each unfinished job needs (``recover_runs``,
5.4). ``WorkflowJobService`` is the one reader and controller of a workflow job for its caller. ``BindingAvailability``
answers whether this deployment can run a binding.

The module names no intent, capability, adapter, engine or model: what the workflow is and how it runs are data in the
pinned contract and binding. Everything that belongs to the main module (who the caller is, plan and exposure policy,
admission, the execution spool of a request body, how a job is scheduled and the engine adapters themselves) is reached
through ``RunPort``, a narrow injected interface. This module never imports the main module.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import secrets
import sqlite3
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from gateway import adapter_choices, engine_unavailable, generated_defaults, job_times, job_wake, log_scrub, media_jobs, result_bundle
from gateway import config_runtime, release_policy
from gateway.definition_store import DefinitionUnavailable
from gateway.gpu_admission import AdmissionScheduler
from gateway.frontend_shapes import media_job as media_job_shape
from gateway.job_envelope import UNTRACKED, build_job_envelope
from gateway.manifests import ContractError, ManifestError, validate_inputs
from gateway.pinned_definitions import PinnedDefinitions, load_in
from gateway.public_failure import PublicFailure
from gateway.request_spool import JobSpool
from gateway.result_bundle import Reader, ResultLimits, ResultRefused
from gateway.workflow_closed import closed_reason
from gateway.workflow_envelope import Envelope
from gateway.workflow_kernel import execution_contract, run_identity
from gateway.workflow_runtime_types import (
    AUDIO_FACT,
    DEFINITION_UNAVAILABLE, ENVELOPE_VERSION_UNSUPPORTED, RUN_STARTED_PROGRESS, IDEMPOTENCY_CONFLICT, IDEMPOTENCY_IN_PROGRESS, PIN_NOT_RECORDED, SPOOL_MISSING,
    SERVICE_REASONS, SERVICE_UNREACHABLE, SUBMISSION_UNKNOWN, WORKFLOW_DELETED, WORKFLOW_DISABLED, WORKFLOW_NOT_FOUND, AdapterAvailability, BindingDef,
    CallerContext, FactRef, JobDeleteConflict, JobEvent, JobNotFound, MediaRef, Projections, RecoveryReport, REQUEST_FACT_KEYS,
    RequestFacts, ResultContent, ResultRef, ResultUnavailable, RunFailure, RunJobView, RunRefused, RunRequest, SnapshotProvider,
    WorkflowEntry,
)

log = logging.getLogger(__name__)

# The job store's intent and mode for a job made by this core. The job's workflow id is the workflow it runs.
RUN_INTENT = "workflow.run"


def is_run_job(job: Mapping[str, Any] | None) -> bool:
    """A job the run core owns. Its row intent is the route's declared one (or ``RUN_INTENT``); the mode is always the run's."""
    if not job:
        return False
    return job.get("intent") == RUN_INTENT or (job.get("metadata") or {}).get("mode") == RUN_INTENT
# How a job's terminal status closes the request receipt it carries (status, reason); a failed job uses its error code.
RECEIPT_OUTCOMES = {
    media_jobs.STATUS_SUCCEEDED: ("succeeded", "succeeded"),
    media_jobs.STATUS_FAILED: ("failed", "failed"),
    media_jobs.STATUS_CANCELED: ("cancelled", "cancelled"),
}
RUN_RECEIPT_ID_KEY = "run_receipt_id"        # the request id of the receipt a run filed for itself (``run_receipt_path``)
RESULT_METADATA_KEY = "result_metadata"      # where the adapter's result metadata sits in the job's metadata
ADAPTER_CHOICES_UNAVAILABLE = "adapter_choices_unavailable"
ADAPTER_UPLOAD_UNAVAILABLE = "adapter_upload_unavailable"
REQUEST_FACTS_KEY = "request_facts"          # where the request facts sit in the job's metadata: written once with the row
_WORKFLOW_SCHEDULING_PATH = Path(__file__).resolve().parents[1] / "registry" / "workflow_scheduling.yml"


def _load_workflow_scheduling(path: Path) -> dict[str, Any]:
    # (accepted type, minimum, maximum); strictly positive for polling and leases.
    rules = {
        "claim_lease_s": (float, 0, None),
        "claim_wait_s": (float, 0, None),
        "claim_poll_s": (float, 0, None),
        "submit_poll_s": (float, 0, None),
        "retry_after_s": (int, 1, None),
        "retry_max_attempts": (int, 1, 1024),
        "retry_base_s": (float, 0, None),
        "retry_max_s": (float, 0, None),
        "gpu_wait_s": (float, 0, None),
    }
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{path}: could not read workflow scheduling data") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected scheduling rows in a mapping")
    values = {}
    for row, (kind, minimum, maximum) in rules.items():
        value = data.get(row)
        try:
            numeric = (type(value) is int if kind is int else type(value) in (int, float))
            valid = (numeric and math.isfinite(value) and value >= minimum
                     and (maximum is None or value <= maximum)
                     and (row not in {"claim_lease_s", "claim_poll_s", "submit_poll_s"} or value > 0))
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError(f"{path}: {row} missing or invalid")
        values[row] = kind(value)
    if set(data) != set(values):
        raise ValueError(f"{path}: unexpected workflow scheduling row")
    return values


_WORKFLOW_SCHEDULING = _load_workflow_scheduling(_WORKFLOW_SCHEDULING_PATH)
CLAIM_LEASE_S = _WORKFLOW_SCHEDULING["claim_lease_s"]
CLAIM_WAIT_S = _WORKFLOW_SCHEDULING["claim_wait_s"]
CLAIM_POLL_S = _WORKFLOW_SCHEDULING["claim_poll_s"]
SUBMIT_POLL_S = _WORKFLOW_SCHEDULING["submit_poll_s"]
RETRY_AFTER_S = _WORKFLOW_SCHEDULING["retry_after_s"]
TOMBSTONE_RETENTION_S = release_policy.load("workflow_retention")["deleted_job_s"]

# I7: the release default of each key is its ceiling; the runtime config (section ``workflow_execution``) may only lower it.
CONFIG_SECTION = "workflow_execution"
RUN_CEILINGS = config_runtime.load_sections()[CONFIG_SECTION].defaults


@dataclass(frozen=True)
class RunLimits:
    max_wait_s: int = RUN_CEILINGS["max_wait_s"]
    history_depth: int = RUN_CEILINGS["history_depth"]
    max_template_bytes: int = RUN_CEILINGS["bounds"]["max_template_bytes"]
    max_nodes: int = RUN_CEILINGS["bounds"]["max_nodes"]
    max_depth: int = RUN_CEILINGS["bounds"]["max_depth"]


def _lowered(raw: Any, ceiling: int) -> int:
    """A positive whole number cut to ``ceiling``; anything else keeps the ceiling."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return min(raw, ceiling)
    return ceiling


def run_limits_from_config(config: Mapping[str, Any]) -> RunLimits:
    """The limits of I7 from the runtime config, as ``result_bundle.limits_from_config`` reads ``result_limits``, with the
    release default as the ceiling."""
    section = config.get(CONFIG_SECTION) if isinstance(config, Mapping) else None
    section = section if isinstance(section, Mapping) else {}
    bounds = section.get("bounds") if isinstance(section.get("bounds"), Mapping) else {}
    ceilings = RUN_CEILINGS["bounds"]
    return RunLimits(
        max_wait_s=_lowered(section.get("max_wait_s"), RUN_CEILINGS["max_wait_s"]),
        history_depth=_lowered(section.get("history_depth"), RUN_CEILINGS["history_depth"]),
        max_template_bytes=_lowered(bounds.get("max_template_bytes"), ceilings["max_template_bytes"]),
        max_nodes=_lowered(bounds.get("max_nodes"), ceilings["max_nodes"]),
        max_depth=_lowered(bounds.get("max_depth"), ceilings["max_depth"]))


def max_images_per_request(config: Mapping[str, Any]) -> int:
    """The configured image count, falling back to the release section's data for incomplete test/config mappings."""
    section = config.get(CONFIG_SECTION) if isinstance(config, Mapping) else None
    value = section.get("max_images_per_request") if isinstance(section, Mapping) else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    release = config_runtime.load_sections()[CONFIG_SECTION].defaults
    return int(release["max_images_per_request"])


def _count_of(value: Any) -> int:
    """A count the caller gave (1 when absent or not a whole number of at least 1: the contract check refuses those)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else 1


def requested_file_count(inputs: Mapping[str, Any], options: Mapping[str, Any]) -> int:
    """How many files a request asks for: ``options.n`` prompts, each making ``inputs.batch_size`` files."""
    return _count_of(options.get("n")) * _count_of(inputs.get("batch_size"))


INVALID_INPUTS = "invalid_inputs"
BINDING_UNKNOWN = "binding_unknown"
NEEDS_POLICY = "needs_policy"
CALLER_UNAVAILABLE = "caller_unavailable"
BINDING_UNAVAILABLE = "binding_unavailable"
INTERNAL_ERROR = "internal_error"
JOB_DELETED = "job_deleted"
FAILED_FALLBACK = "The job failed."
CRASH_TEXT = "The job stopped on an internal error."

# What a restart says about a job it cannot finish (S7 parity M12), keyed by the reason. One table for every kind of job.
RESTART_PAYLOAD_MISSING = "Image media job payload missing after proxy restart"
RESTART_RECOVERY_OFF = "The gateway restarted with job recovery turned off"
RESTART_CANCEL_UNCONFIRMED = "The gateway restarted before cancellation could be confirmed"
RESTART_NOT_RUN_AGAIN = "The gateway restarted before completion could be confirmed; this job was not run again"
RECOVERY_FAILURE_TEXT: Mapping[str, str] = {
    "interrupted_before_submit": RESTART_PAYLOAD_MISSING,
    "recovery_off": RESTART_RECOVERY_OFF,
    "cancel_unconfirmed": RESTART_CANCEL_UNCONFIRMED,
    "submission_unknown": RESTART_NOT_RUN_AGAIN,
}


RETRY_CANCEL_UNCONFIRMED = "Cancellation was requested; the backend stop could not be confirmed"
# Between attempts: a cancel after a refusal that reached no engine (``before_send``) cancels the job outright.
CANCELED_BEFORE_SEND = "canceled_before_send"
# The job-retry rule the old image routes used (S7 parity M13). A binding overrides each value under ``retry``.
RETRY_MAX_ATTEMPTS = _WORKFLOW_SCHEDULING["retry_max_attempts"]
RETRY_BASE_S = _WORKFLOW_SCHEDULING["retry_base_s"]
RETRY_MAX_S = _WORKFLOW_SCHEDULING["retry_max_s"]
# Multipart admission budget across contention, observation and memory recovery.
# Waiting uses no execution attempt. Legacy initial worker-slot waiting is separate.
# Zero preserves immediate refusal and the binding's execution retry policy.
GPU_WAIT_S = _WORKFLOW_SCHEDULING["gpu_wait_s"]


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = RETRY_MAX_ATTEMPTS
    base_s: float = RETRY_BASE_S
    max_s: float = RETRY_MAX_S
    gpu_wait_s: float = GPU_WAIT_S

    def delay_after(self, exc: BaseException, attempt: int) -> float | None:
        """Seconds to wait before the next attempt, or None when this failure settles the job: the adapter did not name a
        ``retry_reason`` (``retryable`` alone tells the caller it may ask again; it does not retry inside the job), or
        ``attempt`` was the last. An engine's ``retry_after_s`` wins over the doubling backoff; both stop at ``max_s``."""
        reason = getattr(exc, "retry_reason", None)
        if attempt >= self.max_attempts or not (isinstance(reason, str) and reason):
            return None
        given = getattr(exc, "retry_after_s", None)
        if isinstance(given, (int, float)) and not isinstance(given, bool) and given >= 0:
            return min(float(given), self.max_s)
        return min(self.base_s * (2 ** max(0, attempt - 1)), self.max_s)


def retry_policy(binding: Mapping[str, Any]) -> RetryPolicy:
    """The retry rule a pinned binding states under ``retry`` (``max_attempts``, ``base_s``, ``max_s``, ``gpu_wait_s``); a
    value that is missing or not a sensible number keeps the default. Attempt counts must be whole and in [1, 1024]."""
    given = binding.get("retry") if isinstance(binding, Mapping) else None
    given = given if isinstance(given, Mapping) else {}

    def number(name: str, default: float, minimum: float) -> float:
        value = given.get(name)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not value >= minimum:
            return default
        try:
            parsed = float(value)
        except OverflowError:
            return default
        return parsed if math.isfinite(parsed) else default

    attempts = number("max_attempts", float(RETRY_MAX_ATTEMPTS), 1)
    # At most 1024 attempts keeps the doubling factor representable when multiplied by a float.
    max_attempts = int(attempts) if attempts.is_integer() and attempts <= 1024 else RETRY_MAX_ATTEMPTS
    return RetryPolicy(max_attempts=max_attempts,
                       base_s=number("base_s", RETRY_BASE_S, 0), max_s=number("max_s", RETRY_MAX_S, 0),
                       gpu_wait_s=number("gpu_wait_s", GPU_WAIT_S, 0))


# ------------------------------------------------------------------------------------------------------- the port


@dataclass(frozen=True)
class AdapterIdentity:
    """What a job pins about the code and the engine that will run it. ``origin`` is digested into the envelope, never
    stored."""

    protocol_id: str
    protocol_revision: str | int
    adapter_id: str
    interface_version: int
    service_id: str
    origin: str


def admission_remaining(job_id: str, budget_s: float, *, path: Path | None) -> float:
    """Pin the multipart admission deadline once; retries and recovery use its remainder.

    Epoch seconds survive process restart. This synchronous read/write contains no
    event-loop yield; the run core permits only one executor for a durable job.
    """
    job = media_jobs.get(job_id, audience="internal", include_deleted=True, path=path)
    if job is None:
        raise ValueError("admission requires a durable job")
    deadline = (job.get("metadata") or {}).get("gpu_admission_deadline")
    now = time.time()
    if deadline is None:
        deadline = now + budget_s
        media_jobs.update_status(job_id, media_jobs.STATUS_RUNNING,
                                 metadata_patch={"gpu_admission_deadline": deadline}, path=path)
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ValueError("invalid admission deadline")
    return max(0.0, deadline - now)


@dataclass(frozen=True)
class RunContext:
    """Everything ``RunPort.run_adapter`` needs to run one job from its pin. Nothing in it is read from the live
    registry. ``caller`` is None only when a poll resumes a job whose caller can no longer be rebuilt."""

    job_id: str
    caller: CallerContext | None
    pin: PinnedDefinitions
    payload: Mapping[str, Any]
    inputs: Mapping[str, Any]
    media: Mapping[str, tuple[MediaRef, ...]]
    generated: Mapping[str, Any]
    spool: JobSpool
    # Files the Library keeps as the result's sources in place of ``media`` for the same input (``RunRequest.sources``).
    sources: Mapping[str, tuple[MediaRef, ...]] = field(default_factory=dict)
    request_id: str | None = None      # the request the job answers (the Library asset origin names it)
    # The adapter calls it once, with its result metadata, before it commits the bundle (S7 parity M5).
    record_result_metadata: Callable[[Mapping[str, Any]], None] = lambda metadata: None
    # The adapter calls it with a percent the engine itself reported (0 to 99), never with a guess. The job's progress never
    # goes down, so a smaller value than an earlier one changes nothing.
    record_progress: Callable[[int], None] = lambda percent: None
    # The adapter calls ``record_making`` when it sees the engine at work on this job (every sighting may be told; the first
    # counts), with the engine's own start time in Unix seconds when it knows it. It calls ``record_waiting`` with the number
    # of jobs before this one while the engine still has it in its own queue.
    record_making: Callable[[float | None], None] = lambda since=None: None
    record_waiting: Callable[[int], None] = lambda ahead: None


class RunPort(Protocol):
    """The main module's side of the run core. Each method is one decision or one effect the main module owns."""

    available: AdapterAvailability

    # who is asking
    def owner_scope(self, caller: CallerContext) -> str: ...
    def maker(self, caller: CallerContext) -> str: ...
    def person_id(self, caller: CallerContext) -> str | None:
        """The person the caller acts for, or None when it is not tied to one (their own uploads are offered to a person)."""
        ...
    def is_owner(self, caller: CallerContext) -> bool: ...
    def reader(self, caller: CallerContext) -> Reader: ...
    def audience(self, caller: CallerContext) -> str: ...
    def can_read(self, job: Mapping[str, Any], caller: CallerContext) -> bool: ...
    def can_cancel(self, job: Mapping[str, Any], caller: CallerContext) -> bool: ...
    def job_owner(self, caller: CallerContext) -> tuple[str | None, str | None, str | None]:
        """(owner key hash, App id, key name) to stamp on the job."""
        ...

    # policy and admission
    def target_refusal(self, entry: WorkflowEntry, caller: CallerContext) -> RunRefused | None:
        """Exposure and plan for a new run (``published`` is checked by the core)."""
        ...
    def input_refusal(self, entry: WorkflowEntry, inputs: Mapping[str, Any]) -> RunRefused | None:
        """A declared input that this workflow cannot carry out, which the contract alone does not show."""
        ...
    def dispatch_target_problem(self, entry: WorkflowEntry, caller: CallerContext) -> str | None:
        """The same decision at dispatch; a stable code or None. ``published`` is not asked again."""
        ...
    def admission_refusal(self, resource_class: str, caller: CallerContext, *, count_queue: bool) -> RunRefused | None: ...
    def result_limits(self) -> ResultLimits: ...
    def resume_on_start(self) -> bool:
        """Whether a restart resumes unfinished jobs (the operator's switch). False fails them with the recovery text."""
        ...

    # what the job pins
    def adapter_identity(self, entry: WorkflowEntry, binding_key: str, binding: BindingDef) -> AdapterIdentity: ...
    def template_bytes(self, binding: BindingDef) -> bytes | None: ...

    # the execution payload of a request (the prompt-memory rules decide whether it reaches disk)
    def caller_payload(self, caller: CallerContext) -> Mapping[str, Any]:
        """The identity block ``caller_from_payload`` rebuilds the caller from. No secret: a key hash and ids."""
        ...
    def save_payload(self, job_id: str, payload: Mapping[str, Any], caller: CallerContext) -> None: ...
    def load_payload(self, job_id: str) -> Mapping[str, Any] | None: ...
    def drop_payload(self, job_id: str) -> None: ...
    def caller_from_payload(self, payload: Mapping[str, Any]) -> CallerContext | None:
        """Dispatch check 1: the caller rebuilt from the admin store, or None (the job then fails)."""
        ...

    # running
    def schedule(self, job_id: str) -> None: ...
    async def run_adapter(self, ctx: RunContext) -> None:
        """Run or poll the job through its pinned adapter. On success the result bundle is committed and the job is
        terminal. Raises for a failure. These attributes of the exception become the job's failure: ``code``,
        ``category``, ``retryable``, ``upstream_status`` and ``client_message`` (the text the caller reads; the exception's
        own text never reaches the job).
        The adapter gives its result metadata (S7 parity M5) to ``ctx.record_result_metadata`` BEFORE it commits the
        bundle, so a waiter that sees the terminal job also sees the metadata."""
        ...
    def read_asset(self, asset_id: str, caller: CallerContext) -> bytes | None: ...


# ------------------------------------------------------------------------------------------------ availability


class BindingAvailability:
    """Whether this deployment can run one binding (I3 ``AdapterAvailability``). ``check`` is the main module's decision
    (the adapter is registered and every reviewed role is present); this class gives it the interface projections read."""

    def __init__(self, check: Callable[[BindingDef], str | None],
                 retry_after: Callable[[BindingDef], int | None] | None = None,
                 unreachable: Callable[[BindingDef], str] | None = None,
                 held: Callable[[BindingDef], str | None] | None = None,
                 resumes_at: Callable[[BindingDef], str | None] | None = None,
                 still_works: Callable[[], str] | None = None) -> None:
        self._check = check
        self._retry_after = retry_after
        self._unreachable = unreachable
        self._held = held
        self._resumes_at = resumes_at
        self._still_works = still_works

    def binding_problem(self, binding: BindingDef) -> str | None:
        return self._check(binding)

    def binding_retry_after_s(self, binding: BindingDef) -> int | None:
        return self._retry_after(binding) if self._retry_after is not None else None

    def unreachable_message(self, binding: BindingDef) -> str:
        return self._unreachable(binding) if self._unreachable is not None else "the service behind this workflow is unreachable"

    def held_message(self, binding: BindingDef) -> str | None:
        return self._held(binding) if self._held is not None else None

    def held_refusal(self, binding: BindingDef) -> tuple[str | None, str | None]:
        """What a caller is told now about an engine the owner's mode keeps out of use: the sentence, with what still
        works for this caller, and the planned end."""
        held = self.held_message(binding)
        if held is None:
            return None, None
        also = self._still_works() if self._still_works is not None else ""
        return f"{held} {also}".strip(), self._resumes_at(binding) if self._resumes_at is not None else None


# ---------------------------------------------------------------------------------------------------- helpers


def asset_origin(contract: Mapping[str, Any], request_id: str | None) -> dict[str, Any]:
    """What the Library shows about a file a run made (S7 parity M3): the request, the workflow's display name and whether
    the workflow takes words from the caller. An empty value is left out, except ``takes_text``."""
    takes_text = any(isinstance(spec, Mapping) and spec.get("type") == "string"
                     for spec in (contract.get("inputs") or {}).values())
    origin = {"workflow_name": contract.get("display_name"), "request_id": request_id, "takes_text": takes_text}
    return {key: value for key, value in origin.items() if value or key == "takes_text"}


def plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


def _failure(code: str, category: str, message: str, *, retryable: bool = False) -> RunFailure:
    return RunFailure(code=code, category=category, message=message, retryable=retryable)


def _published_results(job_id: str, path: Path) -> tuple[ResultRef, ...] | None:
    """The published result items of a job, by reference, or None while nothing is published."""
    with media_jobs.connection(path) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_stage'").fetchone() is None:
            return None
        rows = conn.execute(
            "SELECT name, kind, count, bytes, items_json FROM result_stage WHERE job_id=? AND state='published' "
            "ORDER BY name", (job_id,)).fetchall()
    if not rows:
        return None
    refs: list[ResultRef] = []
    for name, kind, count, size, items_json in rows:
        if kind == "json":
            refs.append(ResultRef(name, 0, result_bundle.JSON_MEDIA_TYPE, size))
            continue
        for index, item in enumerate(json.loads(items_json or "[]")):
            refs.append(ResultRef(name, index, item["media_type"], item.get("size_bytes"), asset_id=item["asset_ref"]))
    return tuple(refs)


def _envelope_facts(job_id: str, path: Path) -> tuple[int | None, str | None]:
    """(record_revision, binding_key) from the job's envelope; None for a version 1 job or none at all. Never filled from
    the live registry."""
    try:
        with media_jobs.connection(path) as conn:
            pin = load_envelope(conn, job_id)
    except DefinitionUnavailable:
        return None, None
    if isinstance(pin, Envelope):
        return pin.record_revision, pin.binding_key
    return None, None


def load_envelope(conn: sqlite3.Connection, job_id: str) -> Envelope | None | str:
    """The job's envelope, None when it has none, or ``ENVELOPE_VERSION_UNSUPPORTED`` when it cannot be read as a known
    version."""
    from gateway.definition_store import envelope_in

    row = conn.execute("SELECT envelope_json FROM job_envelope WHERE job_id=?", (job_id,)).fetchone() \
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_envelope'").fetchone() else None
    if row is None:
        return None
    try:
        return envelope_in(conn, job_id)
    except DefinitionUnavailable:
        try:
            version = json.loads(row[0]).get("envelope_version")
        except ValueError:
            version = None
        from gateway.workflow_envelope import SUPPORTED_VERSIONS
        if version not in SUPPORTED_VERSIONS:
            return ENVELOPE_VERSION_UNSUPPORTED
        raise


_PIN_PROBLEM_TEXT = {
    PIN_NOT_RECORDED: "The job did not record what it runs, so it cannot start.",
    ENVELOPE_VERSION_UNSUPPORTED: "The job's record has a version this gateway cannot read.",
    DEFINITION_UNAVAILABLE: "The job's recorded definitions can no longer be read, so it cannot start.",
}


def pin_problem(conn: sqlite3.Connection, job_id: str) -> str | None:
    """Why the job's pin cannot be used: ``PIN_NOT_RECORDED`` only when it has no envelope row,
    ``ENVELOPE_VERSION_UNSUPPORTED`` for a version this gateway does not read, ``DEFINITION_UNAVAILABLE`` for any other
    unreadable envelope. None when the envelope reads; a blob that is gone or damaged shows only when the definitions are
    loaded, and the caller maps that to ``DEFINITION_UNAVAILABLE`` as well."""
    from gateway.definition_store import has_envelope_in

    if not has_envelope_in(conn, job_id):
        return PIN_NOT_RECORDED
    try:
        found = load_envelope(conn, job_id)
    except DefinitionUnavailable:
        return DEFINITION_UNAVAILABLE
    return ENVELOPE_VERSION_UNSUPPORTED if found == ENVELOPE_VERSION_UNSUPPORTED else None


def job_time_facts(job: Mapping[str, Any]) -> dict[str, Any]:
    """The job's time facts for a caller, with its place in the queue while it waits and the place is known."""
    facts = job_times.public_facts(job, time.time())
    if facts.get("phase") == job_times.WAITING and job.get("queue_position") is not None:
        facts["queue_position"] = int(job["queue_position"])
    return facts


def job_view(job: Mapping[str, Any], path: Path, *, disposition: str = "new") -> RunJobView:
    """A job row as a ``RunJobView``: references only, never a value or bytes."""
    status = str(job["status"])
    failure = None
    if status == media_jobs.STATUS_FAILED:
        failure = RunFailure(code=str(job.get("error_code") or INTERNAL_ERROR),
                             category=str(job.get("error_category") or "internal"),
                             message=str(job.get("error") or "The job failed."),
                             retryable=bool(job.get("retryable")), upstream_status=job.get("upstream_http_status"),
                             last_healthy_at=(job.get("metadata") or {}).get(media_jobs.LAST_HEALTHY_KEY))
    revision, binding_key = _envelope_facts(str(job["job_id"]), path)
    results = _published_results(str(job["job_id"]), path) if status == media_jobs.STATUS_SUCCEEDED else None
    return RunJobView(
        job_id=str(job["job_id"]), status=status, disposition=disposition,  # type: ignore[arg-type]
        workflow_id=str(job.get("workflow") or ""), record_revision=revision, binding_key=binding_key,
        created_at_s=int(job.get("created_at") or 0), updated_at_s=int(job.get("updated_at") or 0),
        failure=failure, results=results, result_metadata=dict((job.get("metadata") or {}).get(RESULT_METADATA_KEY) or {}),
        progress=job_times.progress_reading(job) or 0, times=job_time_facts(job),
        intent=str(job.get("intent") or ""),
        finished_at_s=int(job["finished_at"]) if media_jobs.is_terminal(status) and job.get("finished_at") is not None else None)


WIRE_ID_PLACEHOLDER = "{wire_id}"       # what a shape writes where the id the caller will see is not yet known


def with_wire_id(value: Any, wire_id: str) -> Any:
    """``value`` with the placeholder replaced by ``wire_id`` in every string it holds."""
    if isinstance(value, str):
        return value.replace(WIRE_ID_PLACEHOLDER, wire_id)
    if isinstance(value, Mapping):
        return {key: with_wire_id(item, wire_id) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [with_wire_id(item, wire_id) for item in value]
    return value


# The job store refuses some key names inside a job's metadata (they can hold media bytes). A fact keeps its public name in
# ``RequestFacts`` and is stored under the name here.
_FACT_STORED_AS = {AUDIO_FACT: "audio_track"}
_FACT_PUBLIC_AS = {stored: public for public, stored in _FACT_STORED_AS.items()}


def request_facts_record(facts: Mapping[str, Any]) -> dict[str, Any]:
    """The facts a request wants kept, checked and made plain, as the job's metadata stores them. A key outside
    ``REQUEST_FACT_KEYS`` is refused (ValueError); a key with no value is dropped."""
    unknown = sorted(set(facts) - REQUEST_FACT_KEYS)
    if unknown:
        raise ValueError(f"request facts hold only the listed keys, not {unknown}")
    return {_FACT_STORED_AS.get(key, key): plain(value) for key, value in facts.items() if value is not None}


# ----------------------------------------------------------------------------------------------------- the core


class _AdmissionLost(Exception):
    """Admission refused the run inside the create transaction. Nothing was stored; the refusal is the answer."""

    def __init__(self, refused: "RunRefused") -> None:
        super().__init__(refused.code)
        self.refused = refused


async def _to_the_end(call: Callable[..., Any], *args: Any) -> None:
    """Run ``call`` on a thread and wait until it is done, also when the waiting task is cancelled. A thread cannot be
    stopped, so a hold taken after its release would stay until its time bound."""
    work = asyncio.ensure_future(asyncio.to_thread(call, *args))
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.wait({work})
        raise


def resolve_fact_refs(facts: Mapping[str, Any], refs: Sequence[FactRef], *, job_id: str,
                      generated: Mapping[str, Any]) -> dict[str, Any]:
    """The request facts with every ``FactRef`` filled: the wire id of the job, or the value drawn for a generated input. A ref
    whose value does not exist is left out of the facts (never a placeholder)."""
    resolved = plain(facts)
    for ref in refs:
        if ref.source == "job_id":
            value: Any = f"{ref.prefix}{job_id}"
        elif ref.source.startswith("generated:"):
            value = generated.get(ref.source.split(":", 1)[1])
            if value is None:
                continue
        else:
            raise ValueError(f"unknown fact source {ref.source!r}")
        node = resolved
        for key in ref.path[:-1]:
            node = node.setdefault(key, {})
        node[ref.path[-1]] = value
    return resolved


class WorkflowRunCore:
    """``RunCore`` over the job store. See the module docstring for what is injected."""

    def __init__(
        self, *, snapshots: SnapshotProvider, projections: Projections, port: RunPort, spool: JobSpool,
        path: Path | None = None, generate: Callable[..., Mapping[str, Any]] = generated_defaults.resolve_generated,
        claim_lease_s: float = CLAIM_LEASE_S, claim_wait_s: float = CLAIM_WAIT_S,
        clock: Callable[[], float] = time.time, sleep: Callable[[float], Any] | None = None,
        max_images: Callable[[], int] | None = None,
    ) -> None:
        self._sleep = sleep if sleep is not None else (lambda delay: asyncio.sleep(delay))     # resolved at call time
        self._snapshots = snapshots
        self._projections = projections
        self._port = port
        self._spool = spool
        self._path = path or media_jobs.DB_PATH
        self._refusal_words: dict[str, str] = {}      # job id -> the row's word a refused run's receipt closes with (until it closes)
        self._generate = generate
        self._lease_s = claim_lease_s
        self._wait_s = claim_wait_s
        self._clock = clock
        self._max_images = max_images or (lambda: max_images_per_request({}))

    # ------------------------------------------------------------------------------------------- submit

    async def submit_run(self, req: RunRequest, caller: CallerContext, *,
                         snapshot) -> RunJobView | RunRefused:
        port = self._port
        request_facts_record(req.facts)         # a key outside the table is a defect of the shape: refused before any claim
        scope, maker = port.owner_scope(caller), port.maker(caller)
        fence = None
        identity = ""
        if req.idempotency_key:
            fence = media_jobs.RunClaimFence(scope, maker, req.idempotency_key, secrets.token_hex(16))
            identity = run_identity(scope, maker, req)
            decided = await self._claim(fence, identity)
            if decided is not None:
                return decided
        try:
            created = await self._decide_and_create(req, caller, snapshot, fence)
        except media_jobs.ClaimLost:
            return await self._resolve_lost(fence, identity)
        except BaseException:
            if fence is not None:
                with contextlib.suppress(Exception):
                    media_jobs.release_run_claim(fence, path=self._path)
            raise
        if isinstance(created, RunRefused):
            if fence is not None:
                media_jobs.release_run_claim(fence, path=self._path)
            return created
        # The job and its claim are final. Nothing from here deletes either of them.
        try:
            port.schedule(created["job_id"])
        except Exception:  # noqa: BLE001 - the job stays queued; recovery schedules it and a retry replays it
            log.exception("job %s was created but not scheduled", created["job_id"])
        if req.submit_wait_s > 0:
            refused = await self._await_submit(created["job_id"], req.submit_wait_s)
            if refused is not None:
                return refused
        return job_view(created, self._path, disposition="new")

    async def _await_submit(self, job_id: str, wait_s: float) -> RunRefused | None:
        """Wait until the engine has taken the job (its upstream job id is kept) or the job has ended. A job that failed before
        the engine took it is discarded and refused with 502, so a caller never holds a job the engine does not know. A health
        probe cannot prove this: only the engine's own reply to the submission can. After ``wait_s`` the queued job is the answer."""
        deadline = time.monotonic() + wait_s
        while True:
            job = media_jobs.get(job_id, audience="internal", path=self._path) or {}
            status = str(job.get("status") or "")
            if status == media_jobs.STATUS_FAILED:
                if media_jobs.discard_failed(job_id, path=self._path):
                    code = str(job.get("error_code") or SERVICE_UNREACHABLE)
                    return RunRefused(502, code, str(job.get("error") or "The engine did not take the job."))
                return None
            if media_jobs.is_terminal(status) or (job.get("metadata") or {}).get("protocol_job"):
                return None
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(SUBMIT_POLL_S)

    async def _claim(self, fence: media_jobs.RunClaimFence, identity: str) -> RunJobView | RunRefused | None:
        """Step 1. None means this request holds the claim."""
        deadline = time.monotonic() + self._wait_s
        while True:
            claim = await asyncio.to_thread(
                media_jobs.claim_run_key, owner_scope=fence.owner_scope, maker=fence.maker, key=fence.key,
                identity=identity, holder=fence.holder, lease_s=self._lease_s, now=self._clock(), path=self._path)
            if claim.outcome == "held":
                return None
            if claim.outcome == "conflict":
                return RunRefused(409, IDEMPOTENCY_CONFLICT, "this Idempotency-Key was used for a different request")
            if claim.outcome == "replay":
                return self._replay(claim.job_id)
            if time.monotonic() >= deadline:
                return RunRefused(409, IDEMPOTENCY_IN_PROGRESS,
                                  "the first request with this Idempotency-Key has not finished; retry",
                                  retry_after_s=RETRY_AFTER_S)
            await asyncio.sleep(CLAIM_POLL_S)

    def _replay(self, job_id: str | None) -> RunJobView | RunRefused:
        job = media_jobs.get(job_id or "", audience="internal", include_deleted=True, path=self._path)
        if job is None:
            return RunRefused(409, IDEMPOTENCY_IN_PROGRESS, "the job for this Idempotency-Key is not readable yet; retry",
                              retry_after_s=RETRY_AFTER_S)
        if media_jobs.tombstoned(str(job["job_id"]), path=self._path):     # deleted: the claim stays until the reaper
            return RunRefused(404, JOB_DELETED, "the job for this Idempotency-Key was deleted")
        return job_view(job, self._path, disposition="replay")

    async def _resolve_lost(self, fence: media_jobs.RunClaimFence | None, identity: str) -> RunJobView | RunRefused:
        """This holder's claim was taken over or decided while it worked: it drew and stored nothing. Answer as the new
        holder's request would be answered, and leave the claim alone. The winner's identity is compared with this
        request's own, in the one read of the claim: a different request is a conflict and never replays the winner's job."""
        assert fence is not None
        state = media_jobs.get_run_claim(owner_scope=fence.owner_scope, maker=fence.maker, key=fence.key, path=self._path)
        if state is not None and state[2] != identity:
            return RunRefused(409, IDEMPOTENCY_CONFLICT, "this Idempotency-Key was used for a different request")
        if state is not None and state[1] is not None:
            return self._replay(state[1])
        return RunRefused(409, IDEMPOTENCY_IN_PROGRESS, "another request holds this Idempotency-Key; retry",
                          retry_after_s=RETRY_AFTER_S)

    def target_gate(self, workflow_id: str, caller: CallerContext, *, snapshot,
                    binding_key: str | None = None) -> RunRefused | None:
        """Step 2's entry and target policy alone: the route asks it before it reads or stages a body, so a caller who
        may not run the workflow is refused before any upload is accepted; ``submit_run`` asks it again. It also
        answers the live state of the service behind the binding (``binding_key``, or the entry's default): a
        ``SERVICE_*`` reason is a 503 with ``retry_after_s``, before any job exists (S7 parity M4)."""
        port = self._port
        entry = snapshot.get(workflow_id)
        if entry is None or (not entry.published and not port.is_owner(caller)):
            return RunRefused(404, WORKFLOW_NOT_FOUND, f"no workflow {workflow_id}")
        reason = closed_reason(entry)
        if reason:
            return RunRefused(409, WORKFLOW_DISABLED, reason)
        refused = port.target_refusal(entry, caller)
        if refused is not None:
            return refused
        binding = entry.bindings.get(binding_key) if binding_key else next(iter(entry.bindings.values()), None)
        reason = port.available.binding_problem(binding) if binding is not None else None
        if reason in SERVICE_REASONS:
            held, resumes_at = port.available.held_refusal(binding)
            return RunRefused(503, str(reason),
                              held or f"the service behind workflow {entry.id} cannot take a run now ({reason})",
                              retry_after_s=port.available.binding_retry_after_s(binding), resumes_at=resumes_at)
        if reason == SERVICE_UNREACHABLE:        # a 502 that names the engine; no job exists (S7 video move 4.3)
            return RunRefused(502, SERVICE_UNREACHABLE, port.available.unreachable_message(binding))
        return None

    async def _decide_and_create(self, req: RunRequest, caller: CallerContext, snapshot,
                                 fence: media_jobs.RunClaimFence | None) -> dict[str, Any] | RunRefused:
        """Steps 2 to 6. Returns the created job, or a refusal. Nothing here is visible until the fenced commit."""
        port = self._port
        refused = self.target_gate(req.workflow_id, caller, snapshot=snapshot, binding_key=req.binding_key)
        if refused is not None:
            return refused
        entry = snapshot.get(req.workflow_id)
        problems = self._projections.entry_problems(entry, port.available, binding_key=req.binding_key)
        if problems:
            first = problems[0]
            status = 422 if first == BINDING_UNKNOWN else 409 if first == NEEDS_POLICY else 503
            return RunRefused(status, first, f"workflow {entry.id} cannot start a run: {', '.join(problems)}")
        refused = port.input_refusal(entry, req.inputs)
        if refused is not None:
            return refused
        binding_key = req.binding_key or next(iter(entry.bindings))
        profile = self._projections.execution_profile(entry, binding_key, limits=port.result_limits())
        try:
            identity = port.adapter_identity(entry, binding_key, entry.bindings[binding_key])
        except Exception:
            identity = None
        from gateway.engine_protocol.choice_lists import choices_for_run
        choices = choices_for_run(identity, plain(entry.contract).get("inputs") or {})
        contract_now: dict[str, Any] | None = None
        view = None
        if adapter_choices.needs_file_list(req.inputs) and adapter_choices.declaration(plain(entry.contract), binding_key):
            try:
                if identity is None:
                    raise adapter_choices.ChoicesUnavailable("the engine behind this workflow is not known")
                view = await adapter_choices.current(plain(entry.contract), binding_key,
                                                     service_id=identity.service_id, origin=identity.origin,
                                                     person_id=port.person_id(caller), supplied=req.inputs)
            except adapter_choices.UploadUnavailable:
                return RunRefused(503, ADAPTER_UPLOAD_UNAVAILABLE,
                                  "an uploaded adapter could not be made ready for the engine; try again shortly",
                                  retry_after_s=RETRY_AFTER_S)
            except adapter_choices.ChoicesUnavailable:
                return RunRefused(503, ADAPTER_CHOICES_UNAVAILABLE, "the engine could not list its adapter files; try again shortly",
                                  retry_after_s=RETRY_AFTER_S)
            contract_now = view.contract
            req = dataclasses.replace(req, inputs=view.supplied)    # an upload is named as the engine knows its copy
        try:     # the copies of uploads the request names stay held until the job holds them in its own name
            errors = self._validate(entry, req, profile, choices=choices, contract=contract_now)
            if errors:
                return RunRefused(422, INVALID_INPUTS, "the run request is not valid", problems=tuple(errors))
            refused = port.admission_refusal(profile.resource_class, caller, count_queue=True)
            if refused is not None:
                return refused
            try:
                created = await asyncio.to_thread(self._create, req, caller, entry, binding_key, profile, fence, identity)
            except _AdmissionLost as lost:
                return lost.refused
            except (ManifestError, generated_defaults.GeneratedValueUnavailable) as exc:
                return RunRefused(422, INVALID_INPUTS, "a generated input could not be filled",
                                  problems=(ContractError(("inputs",), "generated_value_invalid", _wire_text(str(exc))),))
            # On a thread, here and below: while another request copies a large adapter file, a hold waits for it.
            await _to_the_end(adapter_choices.hold_run, str(created["job_id"]), req.inputs)     # until the job ends (``execute_run``, ``cancel``)
            return created
        finally:
            if view is not None and view.hold is not None:
                await _to_the_end(adapter_choices.release, view.hold)

    def _validate(self, entry: WorkflowEntry, req: RunRequest, profile, *, choices=None,
                  contract: dict[str, Any] | None = None) -> list[ContractError]:
        """Step 3: the inputs against the current contract and the media against the profile, every problem at once.
        ``contract`` is the contract with the engine's current adapter choices put in, when the request names adapters."""
        contract = plain(entry.contract) if contract is None else contract
        generated = generated_defaults.generated_inputs(contract.get("inputs") or {})
        supplied = dict(req.inputs)
        errors: list[ContractError] = []
        for name in req.media:
            if name in supplied:
                errors.append(ContractError(("inputs", name), "value_invalid", "given both as a value and as media"))
            supplied[name] = "upload"           # the placeholder: media is checked below against the profile
        try:
            result = validate_inputs(contract, supplied, choices=choices)
        except ManifestError as exc:
            return [ContractError(("contract",), "contract_invalid", _wire_text(str(exc)))]
        for error in result.errors:
            # A generated input the caller left empty is filled at create; it is not missing.
            if error.code == "required_missing" and len(error.path) == 2 and error.path[1] in generated:
                continue
            errors.append(error)
        if not errors and requested_file_count(req.inputs, req.options) > self._max_images():
            # Refused whole: a run never makes fewer files than it was asked for and answers with success.
            errors.append(ContractError(
                ("inputs", "batch_size"), "value_invalid",
                f"n x batch_size is {requested_file_count(req.inputs, req.options)}, "
                f"more than the {self._max_images()} files one request makes"))
        for name, items in sorted(req.media.items()):
            accept = profile.accepts.get(name)
            if accept is None:
                errors.append(ContractError(("media", name), "media_not_accepted", "this input takes no media"))
                continue
            if not accept.min_items <= len(items) <= accept.max_items:
                errors.append(ContractError(("media", name), "media_count",
                                            f"expected {accept.min_items} to {accept.max_items} items, got {len(items)}"))
            for index, ref in enumerate(items):
                if not _type_fits(ref.media_type, accept.media_types):
                    errors.append(ContractError(("media", name, index), "media_type", "this media type is not accepted"))
                if accept.max_bytes is not None and ref.size > accept.max_bytes:
                    errors.append(ContractError(("media", name, index), "media_size", "the file is larger than allowed"))
        for name, accept in profile.accepts.items():
            if accept.min_items > 0 and name not in req.media and name not in req.inputs:
                errors.append(ContractError(("media", name), "required_missing", "required media is missing"))
        return errors

    def _create(self, req: RunRequest, caller: CallerContext, entry: WorkflowEntry, binding_key: str, profile,
                fence: media_jobs.RunClaimFence | None, identity=None) -> dict[str, Any]:
        """Steps 5 and 6: the fenced transaction. ``prepare`` runs inside it, after the claim is confirmed, so a holder
        that lost its claim draws and adopts nothing."""
        port = self._port
        binding = entry.bindings[binding_key]
        owner_hash, app_id, key_name = port.job_owner(caller)
        facts = request_facts_record(req.facts)
        stored = plain(entry.contract)
        adapters = adapter_choices.receipt_facts(adapter_choices.declaration(stored, binding_key), req.inputs, stored)
        job = media_jobs.MediaJob(
            intent=req.intent or RUN_INTENT, workflow=entry.id, backend=profile.adapter_id, owner_key_hash=owner_hash, app_id=app_id,
            api_key_name=key_name, request_id=req.request_id or "",
            app_profile=req.job_record.get("app_profile"), parent_request_id=req.job_record.get("parent_request_id"),
            metadata={**dict(req.job_record.get("metadata") or {}),
                      "mode": RUN_INTENT, "resource_class": profile.resource_class, "binding_key": binding_key,
                      "frontend": req.frontend_id, "failure_text": req.failure_text, "retries": req.retries,
                      **({REQUEST_FACTS_KEY: facts} if facts else {}),
                      **({"adapters": adapters} if adapters else {}),
                      **({"run_receipt_path": req.run_receipt_path} if req.run_receipt_path else {})})
        adopted: dict[str, tuple[MediaRef, ...]] = {}
        adopted_sources: dict[str, tuple[MediaRef, ...]] = {}

        def prepare(record: media_jobs.MediaJob):
            # Admission again, inside the write transaction that inserts the job: a count taken before it can be stale
            # when two submits race, so the count that decides is the one that includes every committed job.
            late = port.admission_refusal(profile.resource_class, caller, count_queue=True)
            if late is not None:
                raise _AdmissionLost(late)
            contract = plain(entry.contract)
            generated = self._generate(contract.get("inputs") or {}, req.inputs)
            if req.fact_refs:           # the facts that wait for the job (a drawn seed) are filled before the row is written
                drawn = {name: item["value"] for name, item in generated.items() if "value" in item}
                record.metadata[REQUEST_FACTS_KEY] = request_facts_record(
                    resolve_fact_refs(req.facts, req.fact_refs, job_id=record.job_id, generated=drawn))
            resolved_identity = identity if identity is not None else port.adapter_identity(entry, binding_key, binding)
            envelope = build_job_envelope(
                source_kind="workflow", source_id=entry.id, contract=execution_contract(contract),
                binding=plain(binding.binding), template=port.template_bytes(binding),
                protocol_id=resolved_identity.protocol_id, protocol_revision=resolved_identity.protocol_revision,
                adapter_id=resolved_identity.adapter_id, interface_version=resolved_identity.interface_version,
                service_id=resolved_identity.service_id, origin=resolved_identity.origin, generated=generated,
                incarnation=entry.incarnation, binding_key=binding_key, record_revision=entry.record_revision)
            adopted.update(self._spool.adopt(record.job_id, dict(req.media)))
            adopted_sources.update(self._spool.adopt(record.job_id, dict(req.sources)))
            port.save_payload(record.job_id, {
                "body": {"inputs": plain(req.inputs), **({"options": plain(req.options)} if req.options else {}),
                         **({"refusal": plain(req.run_refusal)} if req.run_refusal else {}),
                         **({"extensions": plain(req.extensions)} if req.extensions else {})}, "auth": port.caller_payload(caller),
                "media": {name: [_ref_dict(ref) for ref in refs] for name, refs in adopted.items()},
                **({"sources": {name: [_ref_dict(ref) for ref in refs] for name, refs in adopted_sources.items()}}
                   if adopted_sources else {})}, caller)
            return envelope

        try:
            created = media_jobs.create(job, input_data=None, path=self._path, maker_from_request=True,
                                        requested_length_seconds=job_times.requested_length(stored, req.inputs, req.facts),
                                        require_envelope=True, claim=fence, prepare=prepare)
        except BaseException:
            self._spool.delete(job.job_id)
            port.drop_payload(job.job_id)
            raise
        with contextlib.suppress(Exception):
            media_jobs.append_event(created.job_id, "queued", {"phase": "queued", "status": media_jobs.STATUS_QUEUED,
                                                              "progress": 0}, path=self._path)
        return created.to_dict("internal")

    # ------------------------------------------------------------------------------------------ execute

    async def execute_run(self, job_id: str) -> None:
        """The worker. Decides from the job's state what it needs (the 5.4 table), then runs the checks of 5.2 in order,
        then the first effect."""
        try:
            await self._execute(job_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - outside the adapter: settle the row so nothing stays running
            log.exception("job %s stopped on an error outside its adapter", job_id)
            self._settle_crash(job_id)
        finally:
            try:
                await self.close_receipt(job_id)
            finally:
                await _to_the_end(self._release_adapter_copies, job_id)
                await self._release_inputs(job_id)

    def _release_adapter_copies(self, job_id: str) -> None:
        """Let go of the engine copies of uploads the job named, once the job is over (or gone). A job still unfinished (its
        worker was cancelled, or it waits to be polled) keeps them; they end by the hold's time bound at the latest."""
        with contextlib.suppress(Exception):
            job = media_jobs.get(job_id, audience="internal", path=self._path)
            if job is None or media_jobs.is_terminal(str(job["status"])):
                adapter_choices.release(job_id)

    async def _release_inputs(self, job_id: str) -> None:
        """Let go of the engine's copies of the job's input files, once the job is over (or gone). Never raises."""
        release = getattr(self._port, "release_inputs", None)
        if release is None:
            return
        try:
            job = media_jobs.get(job_id, audience="internal", path=self._path)
            if job is None or media_jobs.is_terminal(str(job["status"])):
                await release(job_id)
        except Exception:  # noqa: BLE001 - the regular pass removes what is left
            log.exception("job %s ended but the engine still has its input files", job_id)

    async def _execute(self, job_id: str) -> None:
        job = media_jobs.get(job_id, audience="internal", path=self._path)
        if job is None or media_jobs.is_terminal(str(job["status"])):
            return
        action = self._classify(job)
        if action == "replay":
            self._finish_from_bundle(job_id)
        elif action in ("submission_unknown", "interrupted_before_submit"):
            self._fail_at_restart(job_id, action)
        else:
            await self._run(job_id, checks=action == "resume")

    def _settle_crash(self, job_id: str) -> None:
        """An ordinary exception ended the worker with the job unfinished: fail it with a fixed sentence (the exception
        text is logged, never stored). A job that recorded its upstream id is left for recovery to poll."""
        with contextlib.suppress(Exception):
            job = media_jobs.get(job_id, audience="internal", path=self._path)
            if job is None or media_jobs.is_terminal(str(job["status"])):
                return
            if (job.get("metadata") or {}).get("protocol_job"):
                return
            self._fail(job_id, INTERNAL_ERROR, "internal", CRASH_TEXT)

    async def close_receipt(self, job_id: str) -> None:
        """When the job is terminal, tell the port to close the request receipt the job carries. A job still running (the
        worker was cancelled) keeps it open; the port ignores a receipt it does not hold. Never raises."""
        close = getattr(self._port, "close_receipt", None)
        if close is None:
            return
        try:
            outcome = self._receipt_outcome(job_id)
            if outcome is not None:
                await close(*outcome)
        except Exception:  # noqa: BLE001 - a receipt that does not close never changes the job
            log.exception("job %s ended but its receipt was not closed", job_id)

    def _receipt_outcome(self, job_id: str) -> tuple[str, str, str] | None:
        """``(request_id, status, reason)`` for a terminal job that carries a request receipt, else None."""
        job = media_jobs.get(job_id, audience="internal", include_deleted=True, path=self._path)
        if job is None or not job.get("request_id") or not media_jobs.is_terminal(str(job["status"])):
            return None
        metadata = job.get("metadata") or {}
        # A job whose run files its own receipt closed the submit receipt at the 202: the outcome belongs to the run's
        # receipt, and a job that never started a run has none to close.
        receipt_id = metadata.get(RUN_RECEIPT_ID_KEY) if metadata.get("run_receipt_path") else job["request_id"]
        if not receipt_id:
            return None
        status, reason = RECEIPT_OUTCOMES.get(str(job["status"]), ("failed", "failed"))
        if status == "failed":
            reason = str(job.get("error_code") or reason)
            # A run refused with a 4xx closes with the row's word for a refused request (``refusal_receipt``, carried with the
            # run); any other failure, and a refusal by the service (5xx), is a failure.
            status = self._refusal_words.pop(job_id, status)
        return str(receipt_id), status, reason

    def _close_recovered_receipt(self, job_id: str) -> None:
        """Recovery settled this job from its committed result: close its request receipt with the job's outcome. The
        port's ``close_recovered_receipt`` is synchronous (startup recovery runs inside the server's loop) and opt-in.
        Never raises."""
        close = getattr(self._port, "close_recovered_receipt", None)
        if close is None:
            return
        try:
            outcome = self._receipt_outcome(job_id)
            if outcome is not None:
                close(*outcome)
        except Exception:  # noqa: BLE001
            log.exception("job %s was recovered but its receipt was not closed", job_id)

    def _classify(self, job: Mapping[str, Any]) -> str:
        from gateway.workflow_envelope import classify_recovery

        metadata = job.get("metadata") or {}
        return classify_recovery(
            terminal=media_jobs.is_terminal(str(job["status"])), submitting=bool(metadata.get("protocol_submitting")),
            protocol_job=bool(metadata.get("protocol_job")),
            bundle_committed=result_bundle.bundle_summary(str(job["job_id"]), path=self._path) is not None,
            spool_present=self._port.load_payload(str(job["job_id"])) is not None)

    async def _run(self, job_id: str, *, checks: bool) -> None:
        port = self._port
        job = media_jobs.get(job_id, audience="internal", path=self._path)
        if job is None or media_jobs.is_terminal(str(job["status"])):
            return
        if job["status"] == media_jobs.STATUS_QUEUED:
            try:
                media_jobs.update_status(job_id, media_jobs.STATUS_RUNNING, expected_status=media_jobs.STATUS_QUEUED,
                                         progress=RUN_STARTED_PROGRESS, metadata_patch={"started_at": int(time.time())}, path=self._path)
            except ValueError:      # canceled, or taken by another worker, between the read and the write
                return
            media_jobs.append_event(job_id, "started", {"phase": "running", "status": media_jobs.STATUS_RUNNING, "progress": 5},
                                    path=self._path)
        try:
            with media_jobs.connection(self._path) as conn:
                pin = load_in(conn, job_id)
        except DefinitionUnavailable:
            with media_jobs.connection(self._path) as conn:
                code = pin_problem(conn, job_id) or DEFINITION_UNAVAILABLE
            self._fail(job_id, code, "internal", _PIN_PROBLEM_TEXT[code])
            return
        payload = port.load_payload(job_id)
        if payload is None:
            self._fail(job_id, SPOOL_MISSING, "internal", "The job's request was not kept, so it cannot start.")
            return
        caller = port.caller_from_payload(payload)
        # Again: a restart drops every hold.
        await _to_the_end(adapter_choices.hold_run, job_id, (payload.get("body") or {}).get("inputs") or {})
        if checks:
            problem = self._dispatch_problem(job, pin, caller)
            if problem is not None:
                self._fail(job_id, *problem)
                return
        policy = retry_policy(pin.binding)
        if (job.get("metadata") or {}).get("retries") == "none":
            policy = dataclasses.replace(policy, max_attempts=1)
        attempt = int(job.get("attempt_number") or 1)       # the durable number: a recovered job keeps its budget
        request_id = str(job.get("request_id") or "") or None
        if (job.get("metadata") or {}).get("run_receipt_path"):
            request_id = await self._open_run_receipt(job_id, job, caller) or request_id
        refusal = (payload.get("body") or {}).get("refusal")
        if refusal:
            self._refuse_at_run(job_id, job, refusal)
            return
        while True:
            ctx = RunContext(
                job_id=job_id, caller=caller, pin=pin, payload=payload,
                inputs=dict((payload.get("body") or {}).get("inputs") or {}),
                media={name: tuple(MediaRef(**item) for item in items) for name, items in (payload.get("media") or {}).items()},
                generated={n: e["value"] for n, e in pin.envelope.generated.items() if "value" in e}, spool=self._spool,
                sources={name: tuple(MediaRef(**item) for item in items) for name, items in (payload.get("sources") or {}).items()},
                request_id=request_id,
                record_result_metadata=lambda metadata: self._record_result_metadata(job_id, metadata),
                record_progress=lambda percent: self._record_progress(job_id, percent),
                record_making=lambda since=None: self._note(media_jobs.mark_making, job_id, since),
                record_waiting=lambda ahead: self._note(media_jobs.mark_waiting, job_id, ahead))
            media_jobs.append_event(
                job_id, "attempt", {"phase": "running", "status": media_jobs.STATUS_RUNNING, "progress": min(95, 5 + (attempt - 1) * 10),
                                    "attempt": attempt, "total": policy.max_attempts}, path=self._path)
            try:
                await port.run_adapter(ctx)
            except asyncio.CancelledError:
                raise
            except media_jobs.CancellationPending:
                with contextlib.suppress(Exception):
                    media_jobs.update_status(job_id, media_jobs.STATUS_CANCELED, error="Canceled by requester", path=self._path)
            except Exception as exc:  # noqa: BLE001 - settled as a failure; only the adapter's client_message reaches the job
                delay = policy.delay_after(exc, attempt)
                if delay is None:
                    # A category is a word from the job store's list; anything else an exception carries reads as internal.
                    category = next((known for known in sorted(media_jobs.ERROR_CATEGORIES)
                                     if known == getattr(exc, "category", None)), "internal")
                    text, code = media_job_shape.stored_failure(
                        str((job.get("metadata") or {}).get("failure_text") or "adapter"), category, _client_message(exc),
                        _code_of(exc), _upstream_status(exc))
                    retryable, healthy = bool(getattr(exc, "retryable", False)), None
                    verdict = engine_unavailable.classify(exc)
                    if verdict is not None:      # no engine answered: say so, and when one last did
                        category, code, retryable = engine_unavailable.CATEGORY, engine_unavailable.CODE, verdict.retryable   # the client text stays
                        healthy = port.engine_last_healthy_at(job) if hasattr(port, "engine_last_healthy_at") else None
                    settled = self._fail(job_id, code, category, text, retryable=retryable,
                                         upstream_status=_upstream_status(exc), last_healthy_at=healthy)
                    if settled and category == "internal" and verdict is None and not isinstance(exc, PublicFailure):
                        # A fault in our own code: the log is the only place its cause can be found. The record
                        # holds the job id and the traceback's frames, never the text of the error (it can hold
                        # what the job was asked to make), for this error or one it was raised from.
                        trace = _error_trace(exc)
                        log.error("job %s failed on an error in our own code:\n%s", job_id, trace)
                    return
                caller, payload, problem = await self._before_retry(job_id, exc, attempt, delay, policy)
                if problem is not None and problem[0] == CANCELED_BEFORE_SEND:
                    with contextlib.suppress(Exception):
                        media_jobs.update_status(job_id, media_jobs.STATUS_CANCELED, error="Canceled by requester", path=self._path)
                    break
                if problem is not None:
                    self._fail(job_id, *problem)
                    return
                attempt += 1
                continue
            break
        committed = media_jobs.get(job_id, audience="internal", path=self._path)
        if committed is not None and committed["status"] == media_jobs.STATUS_SUCCEEDED:     # the event the job routes always wrote
            media_jobs.append_event(job_id, "succeeded", {"phase": "complete", "status": media_jobs.STATUS_SUCCEEDED, "progress": 100,
                                                          "attempt": attempt, "total": policy.max_attempts}, path=self._path)
        self._settle(job_id)

    async def _before_retry(self, job_id: str, exc: BaseException, attempt: int, delay: float, policy: RetryPolicy) -> tuple[CallerContext | None, Mapping[str, Any] | None, tuple[str, str, str] | None]:
        """Between two attempts of one job (S7 parity M13): leave the old retry event and facts, wait, then check again
        that nobody asked for a cancel and that the caller can still use the gateway, and start the next attempt on the same
        job. Returns ``(caller, payload, None)`` for the next attempt, or ``(None, None, (code, category, message))``.

        A cancel that meets a failure the adapter marks ``before_send`` (it refused before any engine call, so nothing
        runs anywhere) returns ``CANCELED_BEFORE_SEND``: the job is cancelled, not failed as unconfirmed."""
        port = self._port
        status = _upstream_status(exc)
        cancelled = ((CANCELED_BEFORE_SEND, "", "") if getattr(exc, "before_send", False) is True
                     else ("cancel_unconfirmed", "capacity", RETRY_CANCEL_UNCONFIRMED))
        progress = min(95, 10 + attempt * 10)
        with contextlib.suppress(ValueError):
            media_jobs.update_status(
                job_id, media_jobs.STATUS_RUNNING, progress=progress, path=self._path,
                metadata_remove=(job_times.PROGRESS_READING_KEY,),
                metadata_patch={"attempts": attempt, "last_http_status": status,
                                "last_retry_reason": getattr(exc, "retry_reason", None) or _code_of(exc)})
        media_jobs.append_event(
            job_id, "retry",
            {"phase": "retrying", "status": media_jobs.STATUS_RUNNING, "progress": progress, "attempt": attempt,
             "total": policy.max_attempts, "http_status": status,
             "reason": getattr(exc, "retry_reason", None) or _code_of(exc), "retry_after_s": delay},
            path=self._path)
        with contextlib.suppress(Exception):
            result_bundle.abort(job_id, result_bundle.attempt_of(
                media_jobs.get(job_id, audience="internal", path=self._path) or {}), path=self._path)
        await self._sleep(delay)
        current = media_jobs.get(job_id, audience="internal", path=self._path) or {}
        if media_jobs.is_terminal(str(current.get("status") or "failed")):
            return None, None, ("job_settled", "internal", "The job ended while it waited to retry.")
        if (current.get("metadata") or {}).get("cancel_requested_at"):
            return None, None, cancelled
        payload = port.load_payload(job_id)
        caller = port.caller_from_payload(payload) if payload is not None else None
        if payload is None:
            return None, None, (SPOOL_MISSING, "internal", "The job's request was not kept, so it cannot start.")
        if caller is None:       # a retry runs as the caller is now: a revoked key or connection stops it here
            return None, None, (CALLER_UNAVAILABLE, "authorization", "The account that asked for this job can no longer use the gateway.")
        try:       # refuses a terminal or cancel-pending job inside its own transaction: that stops the retry
            started = media_jobs.begin_attempt(job_id, path=self._path)
        except media_jobs.CancellationPending:
            return None, None, cancelled
        except ValueError:
            return None, None, ("job_settled", "internal", "The job ended while it waited to retry.")
        if started is None:
            return None, None, ("job_settled", "internal", "The job ended while it waited to retry.")
        return caller, payload, None

    def _refuse_at_run(self, job_id: str, job: Mapping[str, Any], refusal: Mapping[str, Any]) -> None:
        """The shape took a request the run refuses (``RunRequest.run_refusal``): the job fails with the refusal's code and the
        row's failure text for its category, and no engine is called."""
        category = str(refusal.get("category") or "invalid_input")
        text, _ = media_job_shape.stored_failure(
            str((job.get("metadata") or {}).get("failure_text") or "adapter"), category, str(refusal.get("message") or ""),
            str(refusal.get("code") or ""), None)
        with contextlib.suppress(ValueError):
            media_jobs.update_status(job_id, media_jobs.STATUS_RUNNING, path=self._path,
                                     metadata_patch={"last_http_status": int(refusal.get("status") or 400)})
        # The row's word for a refused request applies to a 4xx refusal only; the receipt closes in ``_fail`` below.
        if str(refusal.get("receipt") or "failed") == "rejected" and 400 <= int(refusal.get("status") or 400) < 500:
            self._refusal_words[job_id] = "rejected"
        self._fail(job_id, str(refusal.get("code") or INTERNAL_ERROR), category, text)

    async def _open_run_receipt(self, job_id: str, job: Mapping[str, Any], caller: CallerContext | None) -> str | None:
        """The run files its own receipt (a row's ``run_receipt_path``): the port opens it, and its id is kept on the job so
        the end of the job closes it and the Library names it as the origin. None when the port opens none. Never raises."""
        open_receipt = getattr(self._port, "open_run_receipt", None)
        if open_receipt is None:
            return None
        try:
            receipt_id = await open_receipt(job, caller)
            if receipt_id:
                media_jobs.update_status(job_id, media_jobs.STATUS_RUNNING, path=self._path,
                                         metadata_patch={RUN_RECEIPT_ID_KEY: receipt_id})
            return receipt_id or None
        except Exception:  # noqa: BLE001 - a run with no receipt of its own still runs
            log.exception("job %s could not open its run receipt", job_id)
            return None

    def _record_result_metadata(self, job_id: str, result_metadata: Mapping[str, Any]) -> None:
        """Keep the adapter's result metadata on the still-running job, as it gave it (a later call adds to what an earlier one kept) (the job store refuses unsafe
        content). It does nothing once the job is terminal."""
        try:
            kept = ((media_jobs.get(job_id, audience="internal", path=self._path) or {}).get("metadata") or {}).get(RESULT_METADATA_KEY)
            media_jobs.update_status(job_id, media_jobs.STATUS_RUNNING, path=self._path,
                                     metadata_patch={RESULT_METADATA_KEY: plain({**(kept if isinstance(kept, Mapping) else {}), **result_metadata})})
        except ValueError:
            log.warning("job %s result metadata was not stored", job_id, exc_info=True)

    def _record_progress(self, job_id: str, percent: int) -> None:
        """Keep a percent the engine reported (``media_jobs.record_reading``: it never lowers one)."""
        try:
            media_jobs.record_reading(job_id, percent, path=self._path)
        except (ValueError, TypeError):
            log.warning("job %s progress was not stored", job_id, exc_info=True)

    def _note(self, write: Callable[..., None], job_id: str, *args: Any) -> None:
        """A fact about the run's time. A note that cannot be kept never ends the run."""
        try:
            write(job_id, *args, path=self._path)
        except Exception:  # noqa: BLE001 - the answer is only less exact without it
            log.warning("job %s kept no note of its time", job_id, exc_info=True)

    def _dispatch_problem(self, job: Mapping[str, Any], pin: PinnedDefinitions,
                          caller: CallerContext | None) -> tuple[str, str, str] | None:
        """Checks 1 to 6 of 5.2, in order. The first that fails decides; none of them calls an engine."""
        port = self._port
        if caller is None:                                                             # 1. the caller
            return CALLER_UNAVAILABLE, "authorization", "The account that asked for this job can no longer use the gateway."
        envelope = pin.envelope
        entry = self._snapshots.current().get(envelope.source_id)
        tracked = envelope.incarnation not in (None, UNTRACKED)
        if entry is None or (tracked and entry.incarnation != envelope.incarnation):   # 2. the same incarnation
            return WORKFLOW_DELETED, "invalid_input", "The workflow this job was made for was deleted."
        reason = closed_reason(entry)                                                   # 3. closure
        if reason:
            return WORKFLOW_DISABLED, "invalid_input", reason
        if entry.facts is None:                                                        # 4. policy, not ``published``
            return NEEDS_POLICY, "invalid_input", "The workflow has no policy facts."
        denied = port.dispatch_target_problem(entry, caller)
        if denied is not None:
            return denied, "authorization", "The workflow is not available to this account now."
        pinned = BindingDef(adapter_id=envelope.binding_key or "", binding=pin.binding, binding_digest=envelope.binding)
        problems = self._projections.binding_problems(pinned, port.available)         # 5. the PINNED binding
        if problems:
            held = port.available.held_message(pinned) if problems[0] in SERVICE_REASONS else None
            return problems[0], "capacity", held or "The binding this job pinned cannot run here now."
        resource_class = str((job.get("metadata") or {}).get("resource_class") or "")
        refused = port.admission_refusal(resource_class, caller, count_queue=False)    # 6. re-admission, no queue count
        if refused is not None:
            return refused.code, "capacity", refused.message
        return None

    def _fail(self, job_id: str, code: str, category: str, message: str, *, retryable: bool = False,
              upstream_status: int | None = None, last_healthy_at: int | None = None) -> bool:
        """Settle the job as failed; True when this call settled it, False when it had already ended."""
        category = category if category in media_jobs.ERROR_CATEGORIES else "internal"
        message = log_scrub.scrub(message, limit=2000)      # one door for every stored failure text
        last_status = upstream_status if upstream_status is not None else 504 if category == "timeout" else None
        facts = {**({"last_http_status": last_status} if last_status is not None else {}),
                 **({media_jobs.LAST_HEALTHY_KEY: int(last_healthy_at)} if last_healthy_at is not None else {})}
        settled = True
        try:
            media_jobs.update_status(
                job_id, media_jobs.STATUS_FAILED, error=message, path=self._path,
                metadata_patch=facts or None,
                error_info={"error_code": code, "error_category": category, "retryable": retryable,
                            "upstream_http_status": upstream_status})
        except ValueError:
            settled = False
            log.info("job %s was already settled when it failed with %s", job_id, code)
        else:
            with contextlib.suppress(Exception):
                media_jobs.append_event(job_id, "failed", {"phase": "failed", "status": media_jobs.STATUS_FAILED, "progress": 100,
                                                           "http_status": upstream_status or 0}, path=self._path)
        self._port.drop_payload(job_id)
        self._spool.delete(job_id)
        return settled

    def _settle(self, job_id: str) -> None:
        """After ``run_adapter`` returns: a job still unfinished means the adapter ended without a bundle."""
        job = media_jobs.get(job_id, audience="internal", path=self._path)
        if job is None:
            return
        if media_jobs.is_terminal(str(job["status"])):
            self._port.drop_payload(job_id)
            self._spool.delete(job_id)
            return
        self._fail(job_id, INTERNAL_ERROR, "internal", "The job ended without a result.")

    def _finish_from_bundle(self, job_id: str) -> None:
        """Recovery row ``replay``: the bundle is committed; finish the job from it. No engine call."""
        with contextlib.suppress(ValueError):       # settled by someone else between the read and the write
            media_jobs.settle_committed(job_id, path=self._path)
        self._settle(job_id)

    # ------------------------------------------------------------------------------------------ recovery

    def _restart_reason(self, job: Mapping[str, Any], action: str) -> str | None:
        """Why a restart fails this job instead of running it (a key of ``RECOVERY_FAILURE_TEXT``), or None. The order is
        the old routes': the request was not kept; the operator turned recovery off; a cancel was waiting; the engine
        may have started it (a job that was running and never submitted is not run again either)."""
        if action == "interrupted_before_submit":
            return action
        if action == "poll":        # the engine already has the job: polling it is not a resubmit, so no restart text applies
            return None
        if not self._port.resume_on_start():
            return "recovery_off"
        if (job.get("metadata") or {}).get("cancel_requested_at"):
            return "cancel_unconfirmed"
        if action == "submission_unknown" or (action == "resume" and job.get("status") == media_jobs.STATUS_RUNNING):
            return "submission_unknown"
        return None

    def _fail_at_restart(self, job_id: str, reason: str) -> None:
        code = SPOOL_MISSING if reason == "interrupted_before_submit" else SUBMISSION_UNKNOWN if reason == "submission_unknown" else reason
        category = "internal" if reason == "interrupted_before_submit" else "upstream" if reason == "submission_unknown" else "capacity"
        self._fail(job_id, code, category, RECOVERY_FAILURE_TEXT[reason])

    def recover_runs(self, now_s: int) -> RecoveryReport:
        """Section 5.4: decide, for each unfinished workflow job, what restart does. Rows that need no engine are
        settled here; rows that run (``resume``, ``poll``) are scheduled."""
        counts: dict[str, int] = {}
        failed: list[str] = []

        def note(outcome: str) -> None:
            counts[outcome] = counts.get(outcome, 0) + 1

        for job in media_jobs.unfinished(path=self._path):
            if not is_run_job(job):
                continue
            job_id = str(job["job_id"])
            with media_jobs.connection(self._path) as conn:
                problem = pin_problem(conn, job_id)
            if problem is not None:
                note(problem)
                self._fail(job_id, problem, "internal", _PIN_PROBLEM_TEXT[problem])
                failed.append(job_id)
                continue
            action = self._classify(job)
            note(action)
            if action == "replay":
                self._finish_from_bundle(job_id)
                self._close_recovered_receipt(job_id)
                continue
            reason = self._restart_reason(job, action)
            if reason is not None:
                self._fail_at_restart(job_id, reason)
                failed.append(job_id)
            elif action in ("resume", "poll"):
                try:
                    self._port.schedule(job_id)
                except Exception:  # noqa: BLE001
                    log.exception("job %s could not be scheduled at recovery", job_id)
                    self._fail(job_id, INTERNAL_ERROR, "internal",
                               "The job could not be scheduled at recovery.")
                    self._close_recovered_receipt(job_id)
                    failed.append(job_id)
        return RecoveryReport(counts=counts, failed_job_ids=tuple(failed))


def _type_fits(media_type: str, accepted: tuple[str, ...]) -> bool:
    family = media_type.split("/", 1)[0]
    return any(item == media_type or item == f"{family}/*" for item in accepted)


def _ref_dict(ref: MediaRef) -> dict[str, Any]:
    return {"digest": ref.digest, "media_type": ref.media_type, "size": ref.size, "filename": ref.filename,
            "wire_media_type": ref.wire_media_type, "asset_id": ref.asset_id, "spool_key": ref.spool_key}


def _error_trace(exc: BaseException) -> str:
    """An error for the log: its class and the frames it passed through, and the same for each error it was raised
    from or during. Never the text of any of them: that text can hold what a job was asked to make."""
    lines: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        lines.append(log_scrub.describe_error(current))
        lines.extend(f"  {frame.filename}:{frame.lineno} in {frame.name}"
                     for frame in traceback.extract_tb(current.__traceback__))
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return "\n".join(lines)


def _client_message(exc: BaseException) -> str:
    """The text a failed job shows its caller: the adapter's own ``client_message``, else the fixed sentence. The text is
    stored and shown, so every registered secret value is removed from it first, whichever adapter wrote it."""
    message = getattr(exc, "client_message", None)
    if not isinstance(message, str) or not message.strip():
        return FAILED_FALLBACK
    return log_scrub.scrub(message, limit=2000)


def _upstream_status(exc: BaseException) -> int | None:
    """The engine's HTTP status. The job store keeps it only for an upstream failure, so another category drops it."""
    status = getattr(exc, "upstream_status", None)
    if getattr(exc, "category", None) != "upstream":
        return None
    return status if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599 else None


def _code_of(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and media_jobs.is_error_code(code) else INTERNAL_ERROR


# ------------------------------------------------------------------------------------------------- wire bodies


def _wire_text(text: str) -> str:
    """Every message that leaves on the wire has the registered secret values removed from it first."""
    return log_scrub.scrub(text, limit=2000)


def view_body(view: RunJobView) -> dict[str, Any]:
    """The JSON body of a job view: references to results, never a value or bytes."""
    body: dict[str, Any] = {
        "job_id": view.job_id, "status": view.status, "disposition": view.disposition, "workflow_id": view.workflow_id,
        "record_revision": view.record_revision, "binding_key": view.binding_key,
        "created_at": view.created_at_s, "updated_at": view.updated_at_s}
    if view.failure is not None:
        failure = view.failure
        body["failure"] = {"code": failure.code, "category": failure.category, "message": _wire_text(failure.message),
                           "retryable": failure.retryable, "upstream_status": failure.upstream_status,
                           **({"last_healthy_at": failure.last_healthy_at} if failure.last_healthy_at is not None else {}),
                           "problems": [{"path": e.pointer, "code": e.code, "message": _wire_text(e.message)}
                                        for e in failure.problems]}
    if view.results is not None:
        body["results"] = [{"output": r.output, "index": r.index, "media_type": r.media_type, "size": r.size,
                            "asset_id": r.asset_id} for r in view.results]
    return body


def refusal_body(refused: RunRefused) -> dict[str, Any]:
    """The JSON body of a refusal (the gateway's error envelope), with every contract problem at its path."""
    error: dict[str, Any] = {"code": refused.code, "message": _wire_text(refused.message)}
    if refused.problems:
        error["problems"] = [{"path": e.pointer, "code": e.code, "message": _wire_text(e.message)} for e in refused.problems]
    if refused.retry_after_s is not None:
        error["retry_after_s"] = refused.retry_after_s
    if refused.resumes_at is not None:
        error["resumes_at"] = refused.resumes_at
    return {"error": error}


# --------------------------------------------------------------------------------------------- the job service


class WorkflowJobService:
    """``JobService`` over the job store. Who may read or cancel is the port's decision (the existing media-job rules)."""

    def __init__(self, *, port: RunPort, path: Path | None = None,
                 tombstone_retention_s: float = TOMBSTONE_RETENTION_S, clock: Callable[[], float] = time.time,
                 prompt_lookup: Callable[[str, str], str | None] | None = None,
                 wire_id: Callable[[str], str] | None = None,
                 admission: AdmissionScheduler | None = None) -> None:
        # ``wire_id(job_id)`` is the id the frontend shows for a job: the placeholder in the recorded facts becomes it on read.
        self._wire_id = wire_id
        self._admission = admission
        # ``prompt_lookup(job_id, person_id)`` is the text the prompt-memory rules still keep for the maker, or None. The
        # main module gives it; without it no facts carry a prompt.
        self._prompt_lookup = prompt_lookup
        self._port = port
        self._path = path or media_jobs.DB_PATH
        self._retention_s = tombstone_retention_s
        self._clock = clock

    def _readable(self, job_id: str, caller: CallerContext) -> dict[str, Any]:
        job = media_jobs.get(job_id, audience="internal", path=self._path)
        if (job is None or not is_run_job(job) or not self._port.can_read(job, caller)
                or media_jobs.tombstoned(job_id, path=self._path)):
            raise JobNotFound(job_id)
        return job

    def get(self, job_id: str, caller: CallerContext) -> RunJobView | None:
        try:
            return job_view(self._readable(job_id, caller), self._path, disposition="replay")
        except JobNotFound:
            return None

    async def wait(self, job_id: str, caller: CallerContext, timeout_s: float) -> RunJobView:
        deadline = time.monotonic() + max(0.0, timeout_s)
        with job_wake.watch(job_id) as woken:
            while True:
                job = self._readable(job_id, caller)
                remaining = deadline - time.monotonic()
                if media_jobs.is_terminal(str(job["status"])) or remaining <= 0:
                    return job_view(job, self._path, disposition="replay")
                await woken.wait(min(remaining, job_wake.FALLBACK_S))

    @property
    def ticket_admission(self) -> bool:
        return self._admission is not None

    def withdraw_unsent(self, job_id: str, caller: CallerContext) -> bool | None:
        """Atomically withdraw a ticket, or None for jobs still using legacy admission."""
        job = self._readable(job_id, caller)
        if not self._port.can_cancel(job, caller):
            raise JobNotFound(job_id)
        if self._admission is None:
            return None
        ticket = self._admission.store.ticket(job_id)
        if ticket is None:
            return None
        return self._admission.withdraw(job_id) or ticket.phase in {"withdrawn", "expired"}

    def cancel(self, job_id: str, caller: CallerContext) -> RunJobView:
        job = self._readable(job_id, caller)
        if not self._port.can_cancel(job, caller):
            raise JobNotFound(job_id)
        if not media_jobs.is_terminal(str(job["status"])):
            if self._admission is not None:
                self._admission.withdraw(job_id)
            try:
                media_jobs.request_cancel(job_id, path=self._path)
            except ValueError:          # finished between the read and the cancel: answer the job as it is
                pass
            current = media_jobs.get(job_id, audience="internal", path=self._path) or job
            if media_jobs.is_terminal(str(current["status"])):
                self._port.drop_payload(job_id)
                adapter_choices.release(job_id)
            job = current
        return job_view(job, self._path, disposition="replay")

    def request_facts(self, job_id: str, caller: CallerContext) -> RequestFacts | None:
        try:
            job = self._readable(job_id, caller)
        except JobNotFound:
            return None
        recorded = (job.get("metadata") or {}).get(REQUEST_FACTS_KEY)
        values = ({_FACT_PUBLIC_AS.get(k, k): v for k, v in recorded.items() if _FACT_PUBLIC_AS.get(k, k) in REQUEST_FACT_KEYS}
                  if isinstance(recorded, Mapping) else {})
        if self._wire_id is not None:
            values = with_wire_id(values, self._wire_id(job_id))
        maker = str(job.get("maker_person_id") or "")
        own = bool(maker) and self._port.maker(caller) == maker
        prompt = None
        if own and self._prompt_lookup is not None:
            with contextlib.suppress(Exception):
                prompt = self._prompt_lookup(job_id, maker)
        return RequestFacts(values, prompt=prompt, maker_person_id=maker if own else None)

    def list(self, caller: CallerContext, *, intents: Sequence[str], limit: int, after_id: str | None = None,
             after_key: tuple[int, str] | None = None, order: str = "desc", workflows: Sequence[str] = ()) -> tuple[tuple[RunJobView, ...], bool]:
        if after_id is not None and after_key is not None:
            raise ValueError("give after_id or after_key, not both")
        wanted = tuple(dict.fromkeys(intents))
        by_workflow = tuple(dict.fromkeys(workflows))          # jobs of these workflows count whatever intent filed them
        if not wanted and not by_workflow:
            return (), False
        direction = "ASC" if order == "asc" else "DESC"
        marks = ",".join("?" for _ in wanted)
        wmarks = ",".join("?" for _ in by_workflow)
        sql = (f"SELECT job_json, created_at FROM media_jobs WHERE (intent IN ({marks}) OR workflow IN ({wmarks})) "
               "AND job_id NOT IN (SELECT job_id FROM workflow_job_tombstone) "
               f"ORDER BY created_at {direction}, job_id {direction}")
        page: list[dict[str, Any]] = []
        seen_cursor = after_id is None
        has_more = False
        with media_jobs.connection(self._path) as conn:
            for job_json, created_at in conn.execute(sql, wanted + by_workflow):
                job = media_jobs.for_audience(json.loads(job_json), "internal")
                if not is_run_job(job) or not self._port.can_read(job, caller):
                    continue
                if after_key is not None:
                    position = (int(created_at or 0), str(job["job_id"]))
                    if (position <= after_key) if order == "asc" else (position >= after_key):
                        continue
                elif not seen_cursor:
                    seen_cursor = job["job_id"] == after_id
                    continue
                if len(page) == limit:
                    has_more = True
                    break
                page.append(job)
        if not seen_cursor:
            raise JobNotFound(str(after_id))
        return tuple(job_view(job, self._path, disposition="replay") for job in page), has_more

    def delete(self, job_id: str, caller: CallerContext) -> None:
        job = self._readable(job_id, caller)
        if not self._port.can_cancel(job, caller):
            raise JobNotFound(job_id)
        if not media_jobs.is_terminal(str(job["status"])):
            with contextlib.suppress(ValueError):       # finished between the read and the cancel: the re-read decides
                media_jobs.request_cancel(job_id, path=self._path)
            job = media_jobs.get(job_id, audience="internal", path=self._path) or job
            if not media_jobs.is_terminal(str(job["status"])):
                raise JobDeleteConflict(job_id)
        media_jobs.tombstone_job(job_id, now=int(self._clock()), path=self._path)
        self._port.drop_payload(job_id)
        media_jobs.reap_tombstones(before=int(self._clock() - self._retention_s), path=self._path)

    def events(self, job_id: str, caller: CallerContext, *, limit: int, after_id: int | None = None,
               after_sequence: int | None = None) -> tuple[JobEvent, ...]:
        self._readable(job_id, caller)
        rows = media_jobs.events(job_id, audience=self._port.audience(caller), limit=limit, after_id=after_id,
                                 after_sequence=after_sequence, path=self._path)
        return tuple(JobEvent(id=int(r.get("id") or r["sequence"]), sequence=int(r["sequence"]), type=str(r["event_type"]),
                              at_s=int(r["created_at"]), payload=dict(r.get("payload") or {})) for r in rows)

    def open_result(self, job_id: str, ref: ResultRef, caller: CallerContext) -> ResultContent:
        self._readable(job_id, caller)
        published = _published_results(job_id, self._path) or ()
        if ref not in published:
            raise ResultUnavailable("not_published")
        if ref.asset_id is not None:
            body = self._port.read_asset(ref.asset_id, caller)
            if body is None:
                raise ResultUnavailable("asset_unavailable")
            return ResultContent(media_type=ref.media_type, body=body)
        read = result_bundle.read_json(job_id, ref.output, self._port.reader(caller), path=self._path)
        if read is None:
            raise ResultUnavailable("not_readable")
        return ResultContent(media_type=read.media_type, value=json.loads(read.body))


# ------------------------------------------------------------------------------------------- pre-deploy check


def queued_jobs_without_v2_envelope(path: Path | None = None) -> list[dict[str, Any]]:
    """Section 5.5, the pre-deploy check: every unfinished job whose envelope names a workflow and is not version 2.
    The deploy refuses to start while this list is not empty. A version 1 job has no incarnation, so dispatch check 2
    compares presence only for it; the list closes that gap by keeping such a job from being queued at the deploy.
    Each item shows ``record_revision`` and ``binding_key`` as None, as a v1 job's view does."""
    found: list[dict[str, Any]] = []
    for job in media_jobs.unfinished(path=path or media_jobs.DB_PATH):
        with media_jobs.connection(path or media_jobs.DB_PATH) as conn:
            try:
                envelope = load_envelope(conn, str(job["job_id"]))
            except DefinitionUnavailable:
                envelope = ENVELOPE_VERSION_UNSUPPORTED
        if envelope is None or (isinstance(envelope, Envelope) and envelope.source_kind != "workflow"):
            continue
        if isinstance(envelope, Envelope) and envelope.envelope_version >= 2:
            continue
        found.append({"job_id": job["job_id"], "workflow": job.get("workflow"), "status": job["status"],
                      "record_revision": None, "binding_key": None})
    return found


# ------------------------------------------------------------------------------------------ rollback checks


class RollbackRefused(RuntimeError):
    """A rollback cannot proceed until the named jobs no longer expose unsafe state."""

    def __init__(self, code: str, job_ids: list[str]) -> None:
        self.code = code
        self.job_ids = sorted(job_ids)
        super().__init__(f"Rollback refused: {code}: {', '.join(self.job_ids)}")


def rollback_job_inventory(path: Path | None = None) -> list[dict[str, Any]]:
    """Section 5.5: all unfinished workflow jobs an older build would encounter.

    This reports stored envelope versions, not whether their definitions can execute.
    It never rewrites a pin, filters tombstones, or applies a history-page limit.
    """
    store = Path(path or media_jobs.DB_PATH)
    if not store.exists():  # a read-only check never creates the store
        return []
    with media_jobs.connection(store) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "media_jobs" not in tables:
            return []
        envelope_column = "e.envelope_json" if "job_envelope" in tables else "NULL"
        envelope_join = " LEFT JOIN job_envelope AS e ON e.job_id=j.job_id" if "job_envelope" in tables else ""
        rows = conn.execute(
            f"SELECT j.job_id, j.workflow, j.status, j.job_json, {envelope_column} "
            f"FROM media_jobs AS j{envelope_join} "
            "WHERE j.status IN (?, ?) ORDER BY j.job_id",
            (media_jobs.STATUS_QUEUED, media_jobs.STATUS_RUNNING),
        ).fetchall()
    found: list[dict[str, Any]] = []
    for job_id, saved_workflow, status, job_json, envelope_json in rows:
        job = json.loads(job_json)
        try:
            envelope = json.loads(envelope_json) if envelope_json is not None else {}
        except (TypeError, ValueError):
            envelope = {}
        envelope = envelope if isinstance(envelope, Mapping) else {}
        source = envelope.get("source")
        source = source if isinstance(source, Mapping) else {}
        workflow_source = source.get("kind") == "workflow"
        if not (is_run_job(job) or workflow_source or saved_workflow):
            continue
        version = envelope.get("envelope_version")
        found.append({
            "job_id": job_id,
            "workflow": saved_workflow or (source.get("id") if workflow_source else None),
            "status": status,
            "envelope_version": version,
            "reason": PIN_NOT_RECORDED if envelope_json is None else
                      "v1_compatible" if type(version) is int and version == 1 else DEFINITION_UNAVAILABLE,
        })
    return found


def assert_rollback_ready(path: Path | None = None, *, target_reads_tombstones: bool = False) -> None:
    """Refuse running media first, then deleted rows an old reader would resurrect, then queued jobs it cannot read.

    ``target_reads_tombstones`` says the rollback target hides a tombstoned job from the same reads this build does
    (scripts/rollback_readiness.py decides it from the target commit). Then a deleted row the reaper has not removed
    yet cannot resurface after the switch, so it does not refuse; the default assumes a target without tombstones.

    A queued job whose envelope the older build cannot read (``definition_unavailable``) would be failed by that build,
    so the rollback waits until the owner lets it finish or cancels it. ``pin_not_recorded`` jobs are not refused: on an
    older store those are runnable v1 jobs.

    The caller must keep submissions quiesced under the single-instance/drain
    protocol through the rollback; this read-only snapshot is not an admission lock.
    """
    store = Path(path or media_jobs.DB_PATH)
    if not store.exists():  # a read-only check never creates the store
        return
    with media_jobs.connection(store) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "media_jobs" not in tables:
            return
        running = [row[0] for row in conn.execute(
            "SELECT job_id FROM media_jobs WHERE status=? ORDER BY job_id",
            (media_jobs.STATUS_RUNNING,),
        )]
        if running:
            raise RollbackRefused("running_jobs", running)
        # A store without the tombstone table has no retained deletes, but its queued jobs still need the check below.
        retained = [row[0] for row in conn.execute(
            "SELECT j.job_id FROM media_jobs AS j "
            "JOIN workflow_job_tombstone AS t ON t.job_id=j.job_id ORDER BY j.job_id"
        )] if "workflow_job_tombstone" in tables else []
        if retained and not target_reads_tombstones:
            raise RollbackRefused("retained_deleted_jobs", retained)
    unreadable = [row["job_id"] for row in rollback_job_inventory(store) if row["reason"] == DEFINITION_UNAVAILABLE]
    if unreadable:
        raise RollbackRefused("queued_jobs_unreadable_by_older_build", unreadable)
