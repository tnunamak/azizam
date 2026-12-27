"""Route receipt helpers.

Receipts record decisions, routing, usage and spend facts without raw request
bodies or secrets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from time import perf_counter, time
import asyncio
import logging
import json
from datetime import date
from functools import lru_cache
import threading
import sqlite3
from time import sleep
import re
from collections import OrderedDict
from collections.abc import AsyncIterator
from typing import Any, Callable, Mapping
from uuid import uuid4

from gateway import stt_failure
from gateway.reasoning_efforts import LEVELS
from gateway.model_ids import display_model_id
from gateway.resource_decisions import project_decision
from gateway.backends.request_shape import (
    TERMINAL_REASONS,
    sanitize_request_shape_fields_for_admin,
    sanitize_request_shape_stages_for_admin,
)

# How often a handed-off receipt says its work is still going; a fifth of the stale limit (receipt_store.STALE_AFTER_MS).
HEARTBEAT_INTERVAL_S = 60.0
PHASE_FIELDS = ("queued_at_ms", "started_at_ms", "first_output_at_ms", "finished_at_ms")

_CHUNK_SUFFIX = re.compile(r"@chunk\d+")

CLIENT_VISIBLE_FIELDS = {
    "request_id",
    "protocol",
    "path",
    "intent",
    "requested_model",
    "resolved_model",
    "requested_workflow",
    "resolved_workflow",
    "accepted_inputs",
    "rejected_inputs",
    "ignored_inputs",
    "fallback_reasons",
    "warnings",
    "status",
    "latency_ms",
    "job_id",
    "stream",
    "remote",
    "cost",
    "usage",
    "input_parts",
    "source",
    "source_kind",
    "source_label",
    "client_hint",
    "effective_output_limit",
    "accepted_at_ms",
    "updated_at_ms",
    "refusal",
    "retention",
    *PHASE_FIELDS,
    "attempt_number",
    "tag",
}

# Admin adds routing and policy facts. Ownership (``owner_key_hash``) and the raw
# ``metadata`` bag stay out; the sanitised metadata projection is merged separately.
# Allowlist: a new receipt column stays out of responses until it is added here.
ADMIN_VISIBLE_FIELDS = frozenset(
    CLIENT_VISIBLE_FIELDS
    | {
        "app_profile", "app_id", "api_key_name", "connection_id", "client_address", "backend",
        "manifest_id", "manifest_version", "manifest_hash",
        "parent_request_id", "visibility",
        "policy_decision", "policy_sources", "policy_reasons",
        "resource_decision",
        "retention_facts",
    }
)

# The operator (``internal``) tier adds the raw metadata bag and nothing else.
OPERATOR_VISIBLE_FIELDS = ADMIN_VISIBLE_FIELDS | {"metadata"}

# Machine-readable refusal facts a client may see on its own receipt. Codes
# only: no amounts, provider names or other people's usage.
REFUSAL_CODES = frozenset({"budget_exceeded", "provider_needs_reconciliation", "not_in_access_plan"})
# Whose access plan refused a not_in_access_plan request: the caller's own or the app's, never a plan name.
REFUSAL_SIDES = frozenset({"person", "app"})
REFUSAL_PERIODS = frozenset({"daily", "monthly", "request"})
REFUSAL_SCOPES = frozenset({"person", "app", "provider", "global"})

# Content retention is a structural receipt fact. Keep this vocabulary closed:
# the ordinary receipt key-name guard does not inspect scalar values.
RETENTION_KINDS = frozenset({"library_prompt", "conversation", "request_history"})
RETENTION_DECISIONS = frozenset({"kept", "not_kept", "failed"})
RETENTION_REASONS = frozenset({
    "kept", "server_disabled", "request_forget", "no_person",
    "member_disabled", "no_scope", "no_content", "storage_unavailable",
    "erasure_cutoff", "expired", "app_off", "app_disabled",
    "write_failed", "incomplete",
})
RETENTION_LIMITS = frozenset({"member_choice", "owner_cap", "prior_policy", "unbounded_store"})
RETENTION_PARTS = {
    "library_prompt": frozenset({"accepted"}),
    "conversation": frozenset({"accepted", "received"}),
    "request_history": frozenset({"accepted", "received"}),
}
_INVALID_STORED_RETENTION_LOCK = threading.Lock()
_invalid_stored_retention_logged = False


def validate_retention(value: Any) -> list[dict[str, Any]]:
    """Reject any content, unknown field, or value outside the receipt vocabulary."""
    if not isinstance(value, list) or len(value) > len(RETENTION_KINDS):
        raise ValueError("receipt retention must be a list of existing kinds")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("receipt retention entry must be an object")
        kind, decision, reason = item.get("kind"), item.get("decision"), item.get("reason")
        if type(kind) is not str or kind not in RETENTION_KINDS or kind in seen:
            raise ValueError("receipt retention kind is unknown or repeated")
        if (type(decision) is not str or decision not in RETENTION_DECISIONS
                or type(reason) is not str or reason not in RETENTION_REASONS):
            raise ValueError("receipt retention decision or reason is unknown")
        seen.add(kind)
        if decision == "kept":
            if set(item) != {"kind", "decision", "reason", "kept_until_ms", "parts", "limited_by"}:
                raise ValueError("kept retention entry has unexpected fields")
            if (reason != "kept" or type(item["limited_by"]) is not str
                    or item["limited_by"] not in RETENTION_LIMITS):
                raise ValueError("kept retention entry has an invalid reason or limit")
            deadline = item["kept_until_ms"]
            if deadline is not None and (type(deadline) is not int or deadline < 0):
                raise ValueError("receipt retention deadline must be milliseconds or null")
            parts = item["parts"]
            if (not isinstance(parts, list) or not parts
                    or any(type(part) is not str for part in parts)
                    or len(parts) != len(set(parts))
                    or any(part not in RETENTION_PARTS[kind] for part in parts)):
                raise ValueError("receipt retention parts are invalid")
        else:
            if set(item) != {"kind", "decision", "reason"}:
                raise ValueError("unkept retention entry has unexpected fields")
            if decision == "failed" and reason != "write_failed":
                raise ValueError("failed retention entry needs write_failed")
            if decision == "not_kept" and reason in {"kept", "write_failed"}:
                raise ValueError("not_kept retention entry has an invalid reason")
        out.append(dict(item))
    return out


def _retention_from_store(value: Any) -> list[dict[str, Any]]:
    """Keep valid historical entries without letting one retired value break receipt reads."""
    if not isinstance(value, list):
        _log_invalid_stored_retention_once()
        return []
    valid: list[dict[str, Any]] = []
    for item in value:
        try:
            valid = validate_retention([*valid, item])
        except ValueError:
            _log_invalid_stored_retention_once()
    return valid


def _log_invalid_stored_retention_once() -> None:
    global _invalid_stored_retention_logged
    with _INVALID_STORED_RETENTION_LOCK:
        if not _invalid_stored_retention_logged:
            logging.getLogger(__name__).warning("Stored receipt retention entry is invalid; omitting it")
            _invalid_stored_retention_logged = True


def sanitize_refusal(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping) or value.get("code") not in REFUSAL_CODES:
        return None
    if value["code"] == "not_in_access_plan":
        return {"code": value["code"], "limit": None,
                **({"side": value["side"]} if value.get("side") in REFUSAL_SIDES else {})}
    limit = value.get("limit")
    if (isinstance(limit, Mapping) and limit.get("period") in REFUSAL_PERIODS
            and limit.get("scope") in REFUSAL_SCOPES):
        return {"code": value["code"], "limit": {"period": limit["period"], "scope": limit["scope"]}}
    return {"code": value["code"], "limit": None}

# Metadata keys promoted to top-level fields for the "admin" audience even
# though the rest of ``metadata`` is hidden there (a free-text ops note is
# not assumed operator-safe just because a caller happened to write one
# today). These specific keys are written only by the request-shape/staged
# observability path (gateway/backends/request_shape.py) and its terminal
# outcome — always structural, never a raw note — so they're safe to
# special-case rather than trust the whole metadata dict.
ADMIN_VISIBLE_METADATA_FIELDS = {
    "request_shape",
    "request_shape_stages",
    "terminal_reason",
    "litellm",
    "status_code",
    "stt",
    "decisions",
}

# Where a receipt keeps the cost the provider itself reported. Every reader takes the path from here.
REPORTED_COST_PATH = ("metadata", "litellm", "response_cost")

# Canonical allowlist for metadata["litellm"] — mirrors the keys
# proxy.py's _attach_litellm_response_metadata already restricts itself to
# (small bounded scalars: a model name/group, a cost, a duration, a
# retry/fallback count). Deliberately excludes any call-id/URL-shaped key —
# see independent-gate-3.md finding 4 (admin_model_api_base,
# admin_call_id_length). Re-declared here, not imported from proxy.py, so
# this module has no dependency on the application entrypoint; the two
# lists are kept in sync manually since call sites for each rarely change.
_LITELLM_ADMIN_SAFE_FIELDS = frozenset(
    {
        "model_id",
        "model_group",
        REPORTED_COST_PATH[-1],
        "response_duration_ms",
        "attempted_retries",
        "attempted_fallbacks",
    }
)
_LITELLM_ADMIN_MAX_VALUE_LENGTH = 128


def _sanitize_litellm_metadata_for_admin(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    out: dict[str, str] = {}
    for key in _LITELLM_ADMIN_SAFE_FIELDS:
        raw = value.get(key)
        if isinstance(raw, str) and raw:
            out[key] = raw[:_LITELLM_ADMIN_MAX_VALUE_LENGTH]
    return out or None


def _sanitize_decision_metadata(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    count = value.get("question_count")
    if type(count) is not int or count < 0:
        return None
    remote = value.get("remote")
    if type(remote) is not bool:
        return None
    raw_cost = value.get("cost_usd")
    if remote:
        if raw_cost is None:
            cost = None
        elif isinstance(raw_cost, (str, int, float)) and not isinstance(raw_cost, bool):
            try:
                amount = Decimal(str(raw_cost))
            except InvalidOperation:
                return None
            if not amount.is_finite() or amount < 0:
                return None
            cost = str(amount)
        else:
            return None
    else:
        if raw_cost != 0:
            return None
        cost = 0.0
    engine = value.get("engine")
    if engine not in (None, "cpu", "gpu") or (remote and engine is not None):
        return None
    out = {"question_count": count, "engine": engine, "remote": remote, "cost_usd": cost}
    usage = value.get("usage")
    if isinstance(usage, Mapping):
        safe_usage = {key: usage[key] for key in ("input_tokens", "output_tokens")
                      if type(usage.get(key)) is int and usage[key] >= 0}
        if safe_usage:
            out["usage"] = safe_usage
    return out


def sanitize_admin_metadata(metadata: Any) -> dict[str, Any]:
    """Re-parse ``RouteReceipt.metadata`` for the admin audience.

    This is the single trust boundary for what an admin-audience receipt
    view may expose from ``metadata`` — every field is re-derived from a
    closed per-field schema, independent of whatever internal callers
    happened to write into ``metadata``. See
    ``gateway/backends/request_shape.py`` for the stage/shape schemas this
    delegates to, and independent-gate-3.md finding 4 for the exploit this
    replaces (verbatim promotion of unvalidated nested metadata).
    """
    if not isinstance(metadata, Mapping):
        return {}
    out: dict[str, Any] = {}
    shape = sanitize_request_shape_fields_for_admin(metadata.get("request_shape"))
    if shape:
        out["request_shape"] = shape
    stages = sanitize_request_shape_stages_for_admin(metadata.get("request_shape_stages"))
    if stages:
        out["request_shape_stages"] = stages
    terminal_reason = metadata.get("terminal_reason")
    if isinstance(terminal_reason, str) and terminal_reason in TERMINAL_REASONS:
        out["terminal_reason"] = terminal_reason
    status_code = metadata.get("status_code")
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        out["status_code"] = status_code
    stt = metadata.get("stt")
    if isinstance(stt, Mapping):
        # The counts, then the plan, the progress and the failure: each is kept only when it is well formed.
        names = ("field_count", "file_count", "attempts_started")
        counted = all(isinstance(stt.get(name), int) and not isinstance(stt[name], bool) and stt[name] >= 0 for name in names)
        facts = {name: stt[name] for name in names} if counted else {}
        facts.update(stt_failure.sanitize_receipt_facts(stt))
        facts.update(stt_failure.reader_facts(stt, owner=True))
        if facts:
            out["stt"] = facts
    decisions = _sanitize_decision_metadata(metadata.get("decisions"))
    if decisions:
        out["decisions"] = decisions
    out.update(sanitize_route_metadata(metadata))
    litellm_meta = _sanitize_litellm_metadata_for_admin(metadata.get("litellm"))
    if litellm_meta:
        out["litellm"] = litellm_meta
    return out


def new_request_id() -> str:
    return f"req_{uuid4().hex}"


# Whose request each recent receipt served, by request id. An internal hop (a
# protocol loopback, the LiteLLM round trip) knows only its parent's request id,
# so its receipt takes the caller from here. Bounded: a child of an evicted
# parent records no caller, as before.
_CALLER_FIELDS = ("app_id", "api_key_name", "owner_key_hash", "app_profile", "maker_person_id")
_CALLERS: OrderedDict[str, tuple[Any, ...]] = OrderedDict()
_CALLERS_MAX = 4096
_CALLERS_LOCK = threading.Lock()


def _remember_caller(receipt: "RouteReceipt") -> None:
    with _CALLERS_LOCK:
        _CALLERS[receipt.request_id] = tuple(getattr(receipt, name) for name in _CALLER_FIELDS)
        _CALLERS.move_to_end(receipt.request_id)
        while len(_CALLERS) > _CALLERS_MAX:
            _CALLERS.popitem(last=False)


def _caller_of(request_id: str) -> tuple[Any, ...] | None:
    with _CALLERS_LOCK:
        return _CALLERS.get(request_id)


# The gateway injects its configured admin store. Standalone receipt users can
# still supply registry/overrides explicitly without importing the proxy.
_RETENTION_FACT_LOADER: Callable[[], tuple[Mapping[str, Any], Mapping[Any, Any]]] | None = None
_RETENTION_FACT_FAILURES: dict[str, int] = {}
_RETENTION_FACT_FAILURE_LOCK = threading.Lock()


def configure_retention_fact_capture(
    loader: Callable[[], tuple[Mapping[str, Any], Mapping[Any, Any]]],
) -> None:
    global _RETENTION_FACT_LOADER
    _RETENTION_FACT_LOADER = loader


def record_retention_fact_failure(stage: str, request_id: str, error: Exception) -> None:
    """Count optional-evidence failures without logging database contents."""
    with _RETENTION_FACT_FAILURE_LOCK:
        count = _RETENTION_FACT_FAILURES.get(stage, 0) + 1
        _RETENTION_FACT_FAILURES[stage] = count
    logging.getLogger(__name__).warning(
        "retention fact %s unavailable request_id=%s count=%d error=%s",
        stage, request_id, count, type(error).__name__,
    )


@lru_cache(maxsize=64)
def _captured_retention_generation(
    service_id: str, registry_generation: str, overrides_generation: str, today: str,
) -> tuple[dict[str, Any], Any]:
    from gateway import media_jobs, retention, retention_facts

    overrides = {tuple(key) if isinstance(key, list) else key: value
                 for key, value in json.loads(overrides_generation)}
    ledger = retention_facts.ledger(
        json.loads(registry_generation), kinds=retention.bundled().data["kinds"],
        overrides=overrides, service_id=service_id, now=date.fromisoformat(today),
    )
    return ledger, media_jobs.prepare_fact_snapshot(ledger["destinations"])


@dataclass
class RouteReceipt:
    protocol: str
    intent: str
    path: str = ""
    request_id: str = field(default_factory=new_request_id)
    app_profile: str | None = None
    # ``app_id`` is the durable id of the owning App (when the request was
    # authenticated by an App credential). It is the safe owner key for the
    # user-facing activity feed: ``app_profile`` is a shared permission-profile
    # id and ``api_key_name`` is a non-unique App name, so neither can scope a
    # feed to one user. None when there is no owning App (unauthenticated,
    # legacy config keys, or provider-native passthrough without identity).
    app_id: str | None = None
    # The person the request ran as, written when the receipt is created from
    # the request's own authentication. Internal only. It is never inferred
    # from who owns the App: a request with no person has no maker.
    maker_person_id: str | None = None
    api_key_name: str | None = None
    # The MCP sign-in connection (``mcp_oauth_grants.id``) that made the request.
    # Such a request runs as the person's own session App, so ``app_id`` alone
    # cannot tell ChatGPT from the person's browser. None for every other request.
    connection_id: str | None = None
    # The caller's optional run tag (gateway/run_tag.py), read from the request's ``X-Azizam-Tag`` header.
    tag: str | None = None
    # The trusted client address a keyless request ran under; None when a key did.
    client_address: str | None = None
    source_kind: str | None = None
    source_label: str | None = None
    client_hint: str | None = None
    requested_model: str | None = None
    resolved_model: str | None = None
    requested_workflow: str | None = None
    resolved_workflow: str | None = None
    backend: str | None = None
    manifest_id: str | None = None
    manifest_version: str | None = None
    manifest_hash: str | None = None
    job_id: str | None = None
    parent_request_id: str | None = None
    visibility: str = "internal"
    policy_decision: str | None = None
    policy_sources: list[str] = field(default_factory=list)
    policy_reasons: list[str] = field(default_factory=list)
    accepted_inputs: list[str] = field(default_factory=list)
    rejected_inputs: dict[str, str] = field(default_factory=dict)
    ignored_inputs: dict[str, str] = field(default_factory=dict)
    fallback_reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    status: str | None = None
    latency_ms: float | None = None
    stream: bool = False
    remote: bool = False
    cost: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    # Counts of the request's input parts by kind (gateway.receipt_telemetry); None when the route does not read them.
    input_parts: dict[str, Any] | None = None
    effective_output_limit: int | None = None
    refusal: dict[str, Any] | None = None
    # None means a submit receipt defers the content outcome to its work receipt.
    retention: list[dict[str, Any]] | None = field(default_factory=list)
    retention_facts: list[str] = field(default_factory=list)
    resource_decision: dict[str, Any] | None = None
    accepted_at_ms: int | None = None
    updated_at_ms: int | None = None
    # Unix milliseconds; None explicitly means unavailable, never estimated.
    queued_at_ms: int | None = None
    started_at_ms: int | None = None
    first_output_at_ms: int | None = None
    finished_at_ms: int | None = None
    attempt_number: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    _started_at: float = field(default_factory=perf_counter, repr=False)
    owner_key_hash: str | None = None

    def __post_init__(self) -> None:
        from gateway import model_fallbacks
        from gateway.request_source import (
            connection_for, current_client_hint, current_gateway_ui, current_run_tag, maker_for, trusted_address_for,
        )

        if self.parent_request_id and self.app_id is None:
            caller = _caller_of(self.parent_request_id)
            if caller is not None:
                for name, value in zip(_CALLER_FIELDS, caller):
                    setattr(self, name, value)
        self.maker_person_id = self.maker_person_id or maker_for(self.app_id)
        if self.app_id:
            _remember_caller(self)
        self.client_address = self.client_address or trusted_address_for(self.app_id)
        self.connection_id = self.connection_id or connection_for(self.app_id)
        self.tag = self.tag or current_run_tag()
        attempt = model_fallbacks.current()
        if attempt is not None:
            # The name the caller sent, and which of its models this receipt is about.
            self.requested_model = attempt.name
            self.fallback_reasons.extend(attempt.reasons)
            self.metadata["model_step"] = {"number": attempt.number, "of": attempt.steps, "model": attempt.model}
            if not self.parent_request_id:
                model_fallbacks.note_opened(self.request_id)
        self._note_frontend_loss()
        if self.source_kind is not None:
            return
        if self.parent_request_id:
            self.source_kind = "internal"
            self.source_label = "Gateway internal request"
            return
        if current_gateway_ui():
            self.source_kind = "gateway-ui"
            self.source_label = "Gateway UI"
            return
        self.client_hint = self.client_hint or current_client_hint()
        if self.app_id:
            self.source_kind = "app"
            self.source_label = self.api_key_name or "App"
        else:
            self.source_kind = "local-network"
            self.source_label = "Local network · no key"
        if self.client_hint:
            self.source_label += f" · {self.client_hint}"

    def _note_frontend_loss(self) -> None:
        """Record what the inbound frontend dropped before this receipt opened (gateway/frontend_loss.py)."""
        from gateway import frontend_loss

        report = frontend_loss.current()
        if report is None or report.empty:
            return
        self.metadata["loss"] = report.as_dict()
        for name in report.dropped:
            self.ignored_inputs.setdefault(str(name)[:48], "dropped by a lenient frontend")

    def accept_input(self, name: str) -> None:
        if name not in self.accepted_inputs:
            self.accepted_inputs.append(name)
        self.rejected_inputs.pop(name, None)
        self.ignored_inputs.pop(name, None)

    def reject_input(self, name: str, reason: str) -> None:
        if name in self.accepted_inputs:
            self.accepted_inputs.remove(name)
        self.rejected_inputs[name] = reason
        self.ignored_inputs.pop(name, None)

    def ignore_input(self, name: str, reason: str) -> None:
        if name in self.accepted_inputs:
            self.accepted_inputs.remove(name)
        self.ignored_inputs[name] = reason
        self.rejected_inputs.pop(name, None)

    def add_warning(self, warning: str) -> None:
        self.warnings.append(warning)

    def add_fallback_reason(self, reason: str) -> None:
        self.fallback_reasons.append(reason)

    def set_policy_decision(
        self,
        decision: str,
        *,
        reason: str | None = None,
        source: str | None = None,
    ) -> None:
        if decision not in {"allowed", "denied", "not_evaluated"}:
            raise ValueError("policy decision must be allowed, denied, or not_evaluated")
        self.policy_decision = decision
        if reason:
            self.policy_reasons.append(reason)
        if source:
            self.policy_sources.append(source)

    def set_refusal(self, refusal: Mapping[str, Any]) -> None:
        """Record why the gateway refused this request (see sanitize_refusal)."""
        self.refusal = sanitize_refusal(refusal)

    def set_retention(self, **entry: Any) -> None:
        """Replace the outcome for one content kind after its write has resolved."""
        if self.retention is None:
            raise ValueError("content retention belongs to the work receipt")
        kind = entry.get("kind")
        updated = [item for item in self.retention if item["kind"] != kind]
        self.retention = validate_retention([*updated, entry])

    def capture_retention_facts(self, *, registry: Mapping[str, Any] | None = None,
                                overrides: Mapping[Any, Any] | None = None,
                                service_id: str | None = None,
                                outer: "RouteReceipt | None" = None) -> None:
        """Freeze dated evidence before the lifecycle dispatches to a destination."""
        captured = getattr(self, "_retention_fact_snapshot", None)
        if not self.backend:
            return
        if captured is not None and captured[0] == self.backend:
            if outer is not None and getattr(outer, "_retention_fact_snapshot", None) is None:
                outer.backend = self.backend
                outer._retention_fact_snapshot = captured
            return
        if registry is None or overrides is None:
            if _RETENTION_FACT_LOADER is None:
                return
            loaded_registry, loaded_overrides = _RETENTION_FACT_LOADER()
            registry = loaded_registry if registry is None else registry
            overrides = loaded_overrides if overrides is None else overrides
        destination_id = service_id or self.backend
        if destination_id not in (registry.get("services") or {}):
            return
        # Content generations also cover out-of-process edits and DB restores;
        # they never depend on a writer notifying this process about a change.
        registry_generation = json.dumps(registry, sort_keys=True, separators=(",", ":"))
        overrides_generation = json.dumps(sorted(
            ((key, value) for key, value in overrides.items()), key=lambda item: repr(item[0]),
        ), sort_keys=True, separators=(",", ":"))
        ledger, prepared = _captured_retention_generation(
            destination_id, registry_generation, overrides_generation, date.today().isoformat(),
        )
        self._retention_fact_snapshot = (self.backend, ledger, prepared)
        if outer is not None and getattr(outer, "_retention_fact_snapshot", None) is None:
            outer.backend = self.backend
            outer._retention_fact_snapshot = self._retention_fact_snapshot

    def persist_retention_facts(self) -> None:
        """Persist the evidence captured before dispatch, once per receipt."""
        captured = getattr(self, "_retention_fact_snapshot", None)
        if self.retention_facts or getattr(self, "_retention_facts_persisted", False) or captured is None or captured[0] != self.backend:
            return
        from gateway import media_jobs

        for attempt in range(3):
            try:
                self.retention_facts = media_jobs.save_fact_snapshot(
                    captured[2], source_kind="receipt", source_id=self.request_id,
                    path=media_jobs.DB_PATH, timeout=0.2,
                )
                break
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 0xff
                if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or attempt == 2:
                    raise
                # Runs in the ordered receipt worker: at most 620 ms of lock
                # waits/backoff, without delaying the event loop or finalizing early.
                sleep(0.01)
        self._retention_facts_persisted = True

    def attach_manifest(
        self,
        *,
        manifest_id: str,
        manifest_version: str | None = None,
        manifest_hash: str | None = None,
    ) -> None:
        self.manifest_id = manifest_id
        self.manifest_version = manifest_version
        self.manifest_hash = manifest_hash

    def begin(self, *, now_ms: int | None = None) -> None:
        """Mark this receipt accepted before any upstream operation begins."""
        timestamp = int(now_ms if now_ms is not None else time() * 1000)
        self.status = "in_progress"
        if self.accepted_at_ms is None:
            self.accepted_at_ms = timestamp
        if self.attempt_number is None:
            self.attempt_number = 1
        self.updated_at_ms = timestamp

    def mark_phase(self, phase: str, *, now_ms: int | None = None) -> None:
        """Record a trusted observation once for this receipt's sole attempt."""
        if phase not in PHASE_FIELDS:
            raise ValueError("unknown receipt phase")
        if self.attempt_number is None:
            self.attempt_number = 1
        if getattr(self, phase) is None:
            setattr(self, phase, int(now_ms if now_ms is not None else time() * 1000))

    def finish(
        self,
        status: str,
        latency_ms: float | None = None,
        *,
        now_ms: int | None = None,
    ) -> None:
        self.status = status
        if latency_ms is None:
            latency_ms = (perf_counter() - self._started_at) * 1000
        self.latency_ms = round(latency_ms, 3)
        self.updated_at_ms = int(now_ms if now_ms is not None else time() * 1000)
        self.mark_phase("finished_at_ms", now_ms=self.updated_at_ms)

    def to_dict(self, audience: str = "internal") -> dict[str, Any]:
        from gateway.request_source import connection_for, trusted_address_for

        # Facades that attach their App after construction get the address here.
        self.client_address = self.client_address or trusted_address_for(self.app_id)
        self.connection_id = self.connection_id or connection_for(self.app_id)
        # Some facades attach their resolved App after constructing the receipt.
        # Derive its source from that final identity before persisting it.
        if self.app_id and self.source_kind == "local-network":
            self.source_kind = "app"
            self.source_label = self.api_key_name or "App"
            if self.client_hint:
                self.source_label += f" · {self.client_hint}"
        data = {
            "request_id": self.request_id,
            "protocol": self.protocol,
            "path": self.path,
            "intent": self.intent,
            "app_profile": self.app_profile,
            "app_id": self.app_id,
            "client_address": self.client_address,
            "source_kind": self.source_kind,
            "source_label": self.source_label,
            "client_hint": self.client_hint,
            "owner_key_hash": self.owner_key_hash,
            "api_key_name": self.api_key_name,
            "connection_id": self.connection_id,
            "requested_model": self.requested_model,
            "resolved_model": self.resolved_model,
            "requested_workflow": self.requested_workflow,
            "resolved_workflow": self.resolved_workflow,
            "backend": self.backend,
            "manifest_id": self.manifest_id,
            "manifest_version": self.manifest_version,
            "manifest_hash": self.manifest_hash,
            "job_id": self.job_id,
            "parent_request_id": self.parent_request_id,
            "visibility": self.visibility,
            "policy_decision": self.policy_decision,
            "policy_sources": list(self.policy_sources),
            "policy_reasons": list(self.policy_reasons),
            "accepted_inputs": list(self.accepted_inputs),
            "rejected_inputs": dict(self.rejected_inputs),
            "ignored_inputs": dict(self.ignored_inputs),
            "fallback_reasons": list(self.fallback_reasons),
            "warnings": list(self.warnings),
            "status": self.status,
            "latency_ms": self.latency_ms,
            "stream": self.stream,
            "remote": self.remote,
            "cost": dict(self.cost) if isinstance(self.cost, Mapping) else self.cost,
            "usage": dict(self.usage) if isinstance(self.usage, Mapping) else self.usage,
            "input_parts": dict(self.input_parts) if isinstance(self.input_parts, Mapping) else None,
            "effective_output_limit": self.effective_output_limit,
            "accepted_at_ms": self.accepted_at_ms,
            "updated_at_ms": self.updated_at_ms,
            **{name: getattr(self, name) for name in PHASE_FIELDS},
            "attempt_number": self.attempt_number,
            "metadata": dict(self.metadata),
        }
        if self.maker_person_id is not None:
            data["maker_person_id"] = self.maker_person_id
        if self.tag is not None:
            data["tag"] = self.tag
        if self.retention is not None:
            data["retention"] = validate_retention(self.retention)
        if self.retention_facts:
            data["retention_facts"] = list(self.retention_facts)
        if self.resource_decision is not None:
            data["resource_decision"] = self.resource_decision
        if isinstance(self.refusal, Mapping):
            # Present only on refused requests; absent means none recorded.
            data["refusal"] = dict(self.refusal)
        return serialize_receipt_for_audience(data, audience)


def serialize_receipt_for_audience(
    data: Mapping[str, Any], audience: str = "internal", *,
    from_store: bool = False, retention_detail: bool = True,
) -> dict[str, Any]:
    data = {**dict.fromkeys((*PHASE_FIELDS, "attempt_number")), **data}
    if "retention" in data:
        entries = _retention_from_store(data["retention"]) if from_store else validate_retention(data["retention"])
        data["retention"] = entries if retention_detail or audience == "internal" else [
            {"kind": item["kind"], "decision": item["decision"]} for item in entries
        ]
    if audience not in {"internal", "admin", "client"}:
        raise ValueError("audience must be internal, admin, or client")
    if audience == "internal":
        return dict(data)
    metadata = data.get("metadata")
    effort_facts = {key: metadata[key] for key in ("plan_effort_raised_from", "plan_effort_lowered_from",
                                                      "reasoning_effort_asked", "reasoning_effort_used")
                    if isinstance(metadata, Mapping) and isinstance(metadata.get(key), str) and metadata[key] in LEVELS}
    if audience == "admin":
        out = {name: data[name] for name in ADMIN_VISIBLE_FIELDS if name in data}
        out.update(sanitize_admin_metadata(data.get("metadata")))
        out.update(effort_facts)
        if isinstance(data.get("resource_decision"), Mapping):
            out["resource_decision"] = project_decision(data["resource_decision"], "admin")
        return out
    client_data = {name: data[name] for name in CLIENT_VISIBLE_FIELDS if name in data}
    client_data.update(effort_facts)
    if isinstance(data.get("resource_decision"), Mapping):
        client_data["resource_decision"] = project_decision(data["resource_decision"])
    if isinstance(client_data.get("fallback_reasons"), list):
        # "@chunkN" says how far into a long recording the engine got: the owner's detail, not the person's.
        client_data["fallback_reasons"] = [
            _CHUNK_SUFFIX.sub("", note) if isinstance(note, str) else note for note in client_data["fallback_reasons"]]
    for model_field in ("requested_model", "resolved_model"):
        if isinstance(client_data.get(model_field), str):
            client_data[model_field] = display_model_id(client_data[model_field])
    if "refusal" in client_data:
        refusal = sanitize_refusal(client_data.pop("refusal"))
        if refusal is not None:
            client_data["refusal"] = refusal
    cost = client_data.get("cost")
    if isinstance(cost, Mapping):
        client_data["cost"] = {
            name: value
            for name, value in cost.items()
            if name in {"usd", "source", "cost_class", "reconciliation_status"}
        }
    metadata = data.get("metadata")
    decisions = _sanitize_decision_metadata(metadata.get("decisions")) if isinstance(metadata, Mapping) else {}
    if decisions:
        client_data["decisions"] = decisions
    stt = metadata.get("stt") if isinstance(metadata, Mapping) else None
    # The cause, the person's sentence and the position: never the owner's words, the stage or the detail. Only the
    # maker the receipt names reads them (the gate that decides ``retention_detail``): owning the App the request came
    # through, or a receipt that names no maker, shows one person another person's failure.
    stt_words = stt_failure.reader_facts(stt, owner=False) if retention_detail and isinstance(stt, Mapping) else {}
    if stt_words:
        client_data["stt"] = stt_words
    return client_data


async def run_receipt_write(write: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Complete an ordered receipt write off-loop, even if its caller is cancelled."""
    worker = asyncio.create_task(asyncio.to_thread(write, *args, **kwargs))
    cancellation = None
    while True:
        try:
            result = await asyncio.shield(worker)
            break
        except asyncio.CancelledError as error:
            # Do not detach a fact commit from its following finalize, or let
            # cancellation return while the receipt is still being mutated.
            if worker.cancelled():
                raise
            cancellation = error
        except Exception as error:
            if cancellation is not None:
                raise cancellation from error
            raise
    if cancellation is not None:
        raise cancellation
    return result


class ReceiptLifecycleOwner:
    """Own the terminal lifecycle of one admitted outer receipt.

    ``report`` only records the bounded normal outcome.  ``__aexit__`` and
    ``wrap_stream`` are the sole terminal writers: cancellation always wins
    over a reported normal outcome, ordinary BaseException is failed, and the
    store callback is deliberately best-effort.
    """

    def __init__(
        self,
        receipt: RouteReceipt,
        *,
        begin: Callable[[RouteReceipt], object] | None = None,
        finalize: Callable[[RouteReceipt], object] | None = None,
        log: Callable[[str], object] | None = None,
        on_terminal: Callable[[RouteReceipt, str], object] | None = None,
        checkpoint: Callable[[RouteReceipt], object] | None = None,
        touch: Callable[[RouteReceipt], object] | None = None,
        heartbeat_s: float = HEARTBEAT_INTERVAL_S,
    ) -> None:
        self.receipt = receipt
        default_persistence = begin is None
        # Delayed import avoids the receipt_store -> receipts import cycle and
        # keeps persistence ownership here rather than in each HTTP route.
        if begin is None or finalize is None:
            from gateway import receipt_store
            begin = begin or receipt_store.begin
            finalize = finalize or receipt_store.finalize
        if checkpoint is None and default_persistence:
            from gateway import receipt_store
            checkpoint = receipt_store.update_phases
        self._checkpoint = checkpoint
        if touch is None and default_persistence:
            from gateway import receipt_store
            touch = receipt_store.touch
        self._touch = touch
        self._heartbeat_s = heartbeat_s
        self._beat: asyncio.Future | None = None
        self._begin = begin
        self._finalize = finalize
        self._log = log or (lambda message: print(f"[proxy] {message}", flush=True))
        self._on_terminal = on_terminal
        self._outcome: tuple[str, str] | None = None
        self._closed = False
        self._stream_transferred = False
        if default_persistence:
            try:
                self.receipt.capture_retention_facts()
            except Exception as error:
                record_retention_fact_failure("capture", self.receipt.request_id, error)
        # Admission is deliberately synchronous: SQLite receipt writes are
        # synchronous, and no caller can accidentally put an await boundary
        # between construction and persistence.
        self._begin_once()

    def _begin_once(self) -> None:
        try:
            self._begin(self.receipt)
        except Exception as error:
            self._log(f"receipt begin failed: {error}")

    def report(self, *, status: str, reason: str) -> None:
        """Describe a normal route outcome; this never persists a terminal row."""
        self._outcome = (status, reason)

    def mark_phase(self, phase: str) -> None:
        if getattr(self.receipt, phase, None) is not None:
            return
        self.receipt.mark_phase(phase)
        if self._checkpoint is not None:
            try:
                self._checkpoint(self.receipt)
            except Exception as error:
                self._log(f"receipt phase write failed: {error}")

    def _close(self, status: str, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self.receipt.metadata["terminal_reason"] = reason
        if self._on_terminal is not None:
            try:
                self._on_terminal(self.receipt, reason)
            except Exception as error:
                self._log(f"receipt terminal annotation failed: {error}")
        self.receipt.finish(status)
        try:
            self.receipt.persist_retention_facts()
        except Exception as error:
            record_retention_fact_failure("persist", self.receipt.request_id, error)
        try:
            self._finalize(self.receipt)
        except Exception as error:
            self._log(f"receipt finalize failed: {error}")

    async def __aenter__(self) -> "ReceiptLifecycleOwner":
        return self

    async def __aexit__(self, exc_type: object, exc: BaseException | None, tb: object) -> bool:
        if self._stream_transferred:
            return False
        await self.settle(exc)
        return False

    def handoff(self) -> "ReceiptLifecycleOwner":
        """Detach the handler's ``async with``: its exit no longer closes the receipt, and the task that took over calls
        ``settle`` when its work ends. Nothing may await between this call and the handler's exit."""
        if self._closed:
            raise RuntimeError("cannot hand off a closed receipt lifecycle")
        self._stream_transferred = True
        if self._touch is not None and self._beat is None:
            self._beat = asyncio.ensure_future(self._heartbeat())
        return self

    async def _heartbeat(self) -> None:
        """While a handed-off task works, refresh the receipt's ``updated_at_ms`` so a run longer than the stale limit is
        not read as abandoned. A task that dies stops the beat, and the receipt then goes stale as it should."""
        assert self._touch is not None
        while True:
            await asyncio.sleep(self._heartbeat_s)
            try:
                await asyncio.to_thread(self._touch, self.receipt)
            except Exception as error:  # noqa: BLE001 - a missed beat is only a late refresh
                self._log(f"receipt heartbeat failed: {error}")

    async def settle(self, exc: BaseException | None = None) -> None:
        """Close the receipt now, whoever holds it: cancelled or failed for ``exc``, else the reported outcome. Once."""
        if self._beat is not None:
            self._beat.cancel()  # a beat already in the thread finds the receipt closed and writes nothing
            self._beat = None
        # A stream its consumer closed early (the client went away) ends in GeneratorExit: a cancellation, not a failure.
        if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
            await run_receipt_write(self._close, "cancelled", "cancelled")
        elif exc is not None:
            await run_receipt_write(self._close, "failed", "internal_error")
        else:
            await run_receipt_write(self._close, *(self._outcome or ("failed", "internal_error")))

    def handoff_stream(self, source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Detach a handler scope and retain ownership in the response body."""
        if self._closed:
            raise RuntimeError("cannot hand off a closed receipt lifecycle")
        self._stream_transferred = True
        return self.wrap_stream(source)

    async def wrap_stream(self, source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Transfer lifecycle ownership past a StreamingResponse return."""
        # The handler's __aexit__ observes this flag and leaves ownership to
        # the generator.  Once the generator starts, its own scope must close.
        self._stream_transferred = False
        async with self:
            async for item in source:
                # Ignore empty chunks and SSE comments/keepalives. This is
                # first output observed by the owner, not backend token time.
                if self.receipt.first_output_at_ms is None:
                    lines = [line.strip() for line in item.splitlines() if line.strip()]
                    if any(not line.startswith(b":") and line != b"data: [DONE]" for line in lines):
                        self.mark_phase("first_output_at_ms")
                yield item


def record_validation_result(receipt: RouteReceipt, result: Any) -> None:
    """Attach a manifest validation result without coupling receipt imports."""
    for name in getattr(result, "accepted", {}):
        receipt.accept_input(name)
    for name, reason in getattr(result, "rejected", {}).items():
        receipt.reject_input(name, reason)


class AttemptRecorder:
    """Borrow a request's recorder without admitting or completing a receipt.

    The executor can report transport facts and mark phases. Stream lifetime
    remains with the dispatcher, which wraps the returned body exactly once.
    """

    def __init__(self, owner: ReceiptLifecycleOwner):
        self.owner = owner
        self.receipt = owner.receipt
        self.outcome: tuple[str, str] | None = None
        self.sent = False
        # The sign-in generation of the plan lease this attempt acquired; None for other routes.
        self.generation: int | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def report(self, *, status: str, reason: str) -> None:
        self.outcome = status, reason

    def mark_phase(self, phase: str) -> None:
        self.owner.mark_phase(phase)
        if phase == "started_at_ms":
            self.sent = True

    def handoff_stream(self, source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        return source


def sanitize_route_metadata(metadata: Any, *, owner: bool = False) -> dict[str, Any]:
    """Closed routing facts. A credential label belongs only to the owner view."""
    import re
    if not isinstance(metadata, Mapping):
        return {}
    def label(value):
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,512}", value) is not None
    out = {key: metadata[key] for key in ("logical_model", "route_id", "request_protocol", "observed_model")
           if label(metadata.get(key))}
    if owner and label(metadata.get("connection_id")):
        out["route_connection_id"] = metadata["connection_id"]
    attempts = metadata.get("route_attempts")
    if isinstance(attempts, (list, tuple)):
        safe = []
        for row in attempts[:64]:
            if not isinstance(row, Mapping) or not label(row.get("route_id")):
                continue
            if row.get("outcome") not in {"skipped", "sent", "refused", "committed", "cancelled"}:
                continue
            item = {"route_id": row["route_id"], "outcome": row["outcome"]}
            if owner and label(row.get("connection_id")):
                item["connection_id"] = row["connection_id"]
            if label(row.get("safe_error_code")):
                item["safe_error_code"] = row["safe_error_code"]
            elapsed = row.get("elapsed_ms")
            if type(elapsed) is int and 0 <= elapsed <= 86400000:
                item["elapsed_ms"] = elapsed
            from gateway.client_errors import retry_after
            seconds = retry_after(row.get("retry_after"))
            if seconds is not None:
                item["retry_after"] = seconds
            usage = row.get("usage")
            if isinstance(usage, Mapping):
                item["usage"] = {key: value for key, value in usage.items() if key in {"input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens"}
                                 and type(value) is int and value >= 0}
            safe.append(item)
        out["route_attempts"] = safe
    return out
