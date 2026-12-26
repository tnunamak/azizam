"""Admin plane API router.

Builds a FastAPI router that exposes JSON endpoints under ``/admin/api`` for
managing apps (the user-facing data-plane noun), users, access plans,
credentials, and for inspecting audit records and access decisions.

This module is intentionally decoupled from persistent storage and live auth:

* Auth is injected via an :class:`AdminAuth` callable that returns an
  :class:`AdminContext` for authorised requests, and raises
  :class:`AdminAuthError` for unauthenticated / forbidden ones. Errors are
  rendered as JSON.
* Persistence is injected as an :class:`AdminStore` — any object exposing the
  duck-typed methods listed below. The router treats it as a black box.
* Check access calls :func:`gateway.policy.evaluate` directly so the admin
  plane stays consistent with the live runtime decision logic.

The router never reads files, never reads ``os.environ``, never touches
``proxy.py``, and never returns raw key material outside one-time key creation
responses.
"""

from __future__ import annotations

import asyncio

import json
import hmac
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Literal, Mapping, Protocol

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from gateway.policy import (
    EffectiveAccess,
    PolicyDecision,
    PolicyRequest,
    evaluate,
)
from gateway.litellm_substrate import compile_litellm_substrate_config
from gateway.availability import availability_evidence_snapshot, project_service
from gateway.model_presentation import service_presentation, starts_on_demand
from gateway.backends.litellm_admin import LiteLLMAdminError
from gateway import adapter_upload, admin_catalog, admin_store, browser_origin, config_fold, engine_admin, engine_check, egress, extension_packages, process_template, projection, projection_types, record_carriers, secret_commands, service_registry
from gateway.management_keys import SetupKey
from gateway.session_guard import BrowserSession, SessionEnded

__all__ = [
    "AdminAuthError",
    "AdminContext",
    "AdminStore",
    "access_model_summary",
    "derive_admin_health_projection",
    "registry_not_applied_response",
    "derive_admin_attention",
    "create_admin_router",
]


@dataclass(frozen=True)
class AdminContext:
    """Authenticated admin caller.

    ``roles`` should contain at least ``"admin"`` for write actions. Callers
    decide their own role taxonomy; this module only checks ``is_admin``.
    """

    subject: str
    email: str | None = None
    # These values come from the authenticator's resolved principal record.
    # They deliberately do not derive meaning from an ID format.
    actor_kind: str = "user"
    actor_label: str | None = None
    actor_id: str | None = None
    roles: frozenset[str] = field(default_factory=frozenset)
    auth_method: str | None = None
    csrf_token: str | None = None
    # Set for a browser session only. ``authenticated_at`` is when the person
    # last proved who they are (step-up asks whether that was recent).
    session_id: str | None = None
    session_expires_at: int | None = None
    authenticated_at: int | None = None
    # The first id of the browser sign-in; revoking it ends every renewal.
    session_family: str | None = None
    session_absolute_expires_at: int | None = None
    # An MCP owner operation keeps its connection binding while background work runs.
    connection_id: str | None = None
    # The access level when a management key made the request: it acts as its person (gateway/management_keys.py).
    key_access: str | None = None
    # The key itself when its access is only to set up apps. Every read filters by it and every write is given it.
    setup_key: SetupKey | None = None

    @property
    def browser_session(self) -> BrowserSession | None:
        """The browser sign-in behind this request, or None for an admin key."""
        if not self.session_id:
            return None
        return BrowserSession(self.audit_actor_id, self.session_id, self.session_family or self.session_id,
                              self.session_expires_at, self.session_absolute_expires_at)

    @property
    def is_admin(self) -> bool:
        return bool({"owner", "admin", "superadmin"} & set(self.roles))

    @property
    def audit_actor_id(self) -> str:
        return self.actor_id or self.subject


class NotYourApp(PermissionError):
    """An App key or trusted address is added by the App's accountable person only (owner visibility §3.5)."""


class AdminKeyNameTaken(ValueError):
    """The name of a new admin key is already in use."""


class ServiceLeftOut(ValueError):
    """A metadata-only edit of an excluded service must use its repair flow."""

    def __init__(self, message: str, *, fix_path: str) -> None:
        super().__init__(message)
        self.fix_path = fix_path


class ActorOutranked(PermissionError):
    """The App or key belongs to someone with more access than the administrator acting on it."""


class AdminAuthError(Exception):
    """Raised by an injected auth callable to deny a request.

    ``status_code`` should be 401 for missing credentials and 403 for an
    authenticated caller without admin role. ``code`` and ``message`` populate
    the JSON error envelope.
    """

    def __init__(
        self,
        message: str = "admin authentication required",
        *,
        status_code: int = status.HTTP_401_UNAUTHORIZED,
        code: str = "admin_unauthenticated",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class AdminStore(Protocol):
    """Duck-typed persistence surface.

    Implementations may be in-memory, SQLite, etc. All methods return plain
    JSON-able dicts; raw key material must only ever appear in one-time key
    creation return values under the key ``"api_key"``.
    """

    def list_users(self) -> list[dict[str, Any]]: ...

    def list_apps(self) -> list[dict[str, Any]]: ...

    def get_app(self, app_id: str) -> dict[str, Any] | None: ...

    def create_app(
        self, *, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any]: ...

    def update_app(
        self, *, app_id: str, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def disable_app(
        self, *, app_id: str, actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def enable_app(
        self, *, app_id: str, actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def list_trusted_addresses(self, *, app_id: str) -> list[dict[str, Any]] | None: ...

    def add_trusted_address(
        self, *, app_id: str, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def delete_trusted_address(
        self, *, app_id: str, entry_id: str, actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def list_access_plans(self) -> list[dict[str, Any]]: ...

    def get_access_plan(self, plan_id: str) -> dict[str, Any] | None: ...

    def create_access_plan(
        self, *, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any]: ...

    def update_access_plan(
        self, *, plan_id: str, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def delete_access_plan(
        self, *, plan_id: str, actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def list_credentials(self) -> list[dict[str, Any]]: ...

    def create_credential(
        self, *, app_id: str, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any]: ...

    def create_admin_automation_key(
        self, *, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any]: ...

    def rename_credential(
        self, *, app_id: str, credential_id: str, data: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def revoke_credential(
        self, *, credential_id: str, actor: AdminContext
    ) -> dict[str, Any] | None: ...

    def operator_overrides(self) -> dict[str, Any]: ...

    def setting_revision(self, key: str) -> str: ...

    def update_service_availability_overrides(
        self, *, data: Mapping[str, Any], actor: AdminContext,
        expected_revision: str | None = None,
    ) -> dict[str, Any]: ...

    def update_media_job_admission_overrides(
        self, *, data: Mapping[str, Any], actor: AdminContext,
        expected_revision: str,
    ) -> dict[str, Any]: ...

    def get_service_registry(self) -> dict[str, Any]: ...

    def update_service_registry(
        self, *, data: Mapping[str, Any], actor: AdminContext,
        expected_generation: int,
    ) -> dict[str, Any]: ...

    def add_service(
        self, *, data: Mapping[str, Any], actor: AdminContext,
        expected_generation: int,
    ) -> dict[str, Any]: ...

    def update_service(
        self, *, service_id: str, data: Mapping[str, Any], actor: AdminContext,
        expected_generation: int,
    ) -> dict[str, Any]: ...

    def remove_service(
        self, *, service_id: str, actor: AdminContext,
        expected_generation: int,
    ) -> dict[str, Any]: ...

    def set_service_enabled(
        self, *, service_id: str, enabled: bool, actor: AdminContext,
        expected_generation: int,
    ) -> dict[str, Any]: ...

    def get_extension_package_index(self) -> dict[str, Any]: ...

    def validate_extension_package_source(
        self, *, source: Mapping[str, Any], actor: AdminContext
    ) -> dict[str, Any]: ...

    def enable_extension_package(
        self, *, source: Mapping[str, Any], actor: AdminContext,
        expected_generation: int,
    ) -> dict[str, Any]: ...

    def remove_extension_package(
        self, *, package_id: str, actor: AdminContext, mode: str = "remove",
        expected_generation: int | None = None,
    ) -> dict[str, Any]: ...

    def recent_audit(
        self, *, limit: int, include_internal: bool = False
    ) -> list[dict[str, Any]]: ...

    def get_audit_event(self, event_id: str) -> dict[str, Any] | None: ...

    def list_audit_page(
        self,
        *,
        limit: int = 50,
        actor_id: str | None = None,
        action_prefix: str | None = None,
        exclude_access_audit: bool = False,
        include_internal: bool = False,
        include_automated: bool = False,
        before_created_at: int | None = None,
        before_id: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
    ) -> dict[str, Any]: ...


AdminAuth = Callable[[Request], AdminContext]
# app_id -> the access an App runs under right now (both plans), or None.
AccessResolver = Callable[[str], "EffectiveAccess | None"]
# async (access, full_detail=bool) -> the Check access list; ``full_detail`` is the owner's view.
AccessPreview = Callable[..., Awaitable[dict[str, Any]]]
# async (host, port, path) -> {ok, status, error, url}
ServiceProbe = Callable[[str, "int | None", str], "Awaitable[Mapping[str, Any]]"]
StatusProvider = Callable[[], "Awaitable[Mapping[str, Any]]"]
# Injected client over the LiteLLM sidecar virtual-key admin API. Duck-typed to
# gateway.backends.litellm_admin.LiteLLMKeyAdminClient: an ``enabled`` property
# plus async list_keys / generate_key / key_info / delete_keys raising
# LiteLLMAdminError. Kept as a parameter (like ``service_probe``) so this module
# never reads os.environ or touches proxy.py to find the sidecar.
LiteLLMKeyClient = Any


_AUDIT_DEFAULT_LIMIT = 50
_AUDIT_MAX_LIMIT = 200  # max page size; pagination via cursor reaches arbitrarily old events
_AUDIT_ACTOR_KINDS = frozenset({"user", "service_account", "system", "cli", "admin"})
# Audit metadata is intentionally not a general-purpose diagnostic dump.  This
# allowlist contains the bounded, non-secret event facts emitted by gateway
# producers.  Unknown keys (including nested objects) are omitted at this API
# boundary rather than asking every client to recognize secrets.
_AUDIT_SAFE_DETAIL_FIELDS = frozenset({
    "access_plan", "app_id", "capability_count", "count", "credential_prefix", "effective_profile_id",
    "fields", "kind", "override_count", "package_hash", "plan_id", "prefix", "profile_id",
    "protocol_frontend_count", "role", "secret_changed", "service_count", "source_kind",
    "via", "workflow_count",
})
_AUDIT_DETAIL_MAX_KEYS = 24
_AUDIT_DETAIL_MAX_ITEMS = 24
_AUDIT_DETAIL_MAX_STRING = 256
_AUDIT_ACTION_LABELS = {
    "operator.safe_restart": "Safe restart",
    "operator.safe-restart": "Safe restart",
    "safe_restart": "Safe restart",
    "safe-restart": "Safe restart",
    "deploy.smoke": "Deploy smoke check",
    "deploy_smoke": "Deploy smoke check",
    "service_account.deploy_smoke": "Service account deploy smoke check",
    "service-account.deploy-smoke": "Service account deploy smoke check",
}
_SERVICE_AVAILABILITY_STATES = frozenset(
    {"available", "degraded", "draining", "maintenance", "disabled"}
)
_SERVICE_OVERRIDE_FIELDS = frozenset(
    {"state", "status", "reason", "retry_after_seconds"}
)
_MEDIA_ADMISSION_FIELDS = frozenset(
    {
        "disabled_intents",
        "disabled_resource_classes",
        "reserved_tokens",
        "max_queue_depth",
        "max_app_concurrency",
        "retry_after_seconds",
    }
)


_AUDIT_ID_RE = re.compile(r"^(?:app|prof|plan|svc|cred)_[a-f0-9]{8,64}$")
# ``_key_prefix`` persists exactly the first 18 characters of generated
# operator/admin keys: the public marker plus 14 URL-safe token characters.
# A broad "safe-looking string" grammar would also accept a full credential.
_AUDIT_PREFIX_RE = re.compile(r"^(?:opk|oak)_[A-Za-z0-9_-]{14}$")
_AUDIT_HASH_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_AUDIT_ENUMS = {
    "kind": frozenset({"personal", "service"}),
    "role": frozenset({"owner", "admin", "superadmin"}),
    "source_kind": frozenset({"email", "domain", "oidc_group", "oidc_role", "gateway_role", "all_users"}),
    "via": frozenset({"admin", "setup", "cli", "system", "mcp", "oidc_login", "setup_local_owner", "setup_page", "startup_auto_provision"}),
}
_AUDIT_COUNT_FIELDS = frozenset({"capability_count", "count", "override_count", "protocol_frontend_count", "service_count", "workflow_count"})
_AUDIT_ID_FIELDS = frozenset({"app_id", "effective_profile_id", "plan_id", "profile_id"})


def _safe_audit_detail(key: str, value: Any) -> Any:
    """Parse one known metadata field into its closed public grammar."""
    if key in _AUDIT_COUNT_FIELDS:
        return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1_000_000 else None
    if key == "secret_changed":
        return value if isinstance(value, bool) else None
    if key in _AUDIT_ID_FIELDS:
        return value if isinstance(value, str) and _AUDIT_ID_RE.fullmatch(value) else None
    if key in {"credential_prefix", "prefix"}:
        return value if isinstance(value, str) and _AUDIT_PREFIX_RE.fullmatch(value) else None
    if key == "package_hash":
        return value if isinstance(value, str) and _AUDIT_HASH_RE.fullmatch(value) else None
    if key in _AUDIT_ENUMS:
        return value if isinstance(value, str) and value in _AUDIT_ENUMS[key] else None
    if key == "fields" and isinstance(value, (list, tuple)):
        fields = [item for item in value if isinstance(item, str) and item in _OIDC_CONFIG_FIELDS]
        return fields[:_AUDIT_DETAIL_MAX_ITEMS] or None
    return None


def _safe_audit_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Project a stored audit event into the public, copy-safe contract."""
    out = dict(record)
    action = str(out.get("action") or "")
    if action in _AUDIT_ACTION_LABELS:
        out["action_label"] = _AUDIT_ACTION_LABELS[action]
    kind = str(out.get("actor_kind") or "")
    out["actor_kind"] = kind if kind in _AUDIT_ACTOR_KINDS else None
    label = out.get("actor_label")
    if isinstance(label, str) and label.strip():
        out["actor_label"] = label.strip()[:_AUDIT_DETAIL_MAX_STRING]
    elif kind in {"system", "cli"}:
        out["actor_label"] = "System"
    else:
        out["actor_label"] = "Unknown principal"
    metadata = out.get("metadata")
    if not isinstance(metadata, Mapping):
        out["metadata"] = None
        return out
    detail: dict[str, Any] = {}
    for key in sorted(key for key in metadata if key in _AUDIT_SAFE_DETAIL_FIELDS)[:_AUDIT_DETAIL_MAX_KEYS]:
        safe_value = _safe_audit_detail(key, metadata[key])
        if safe_value is not None:
            detail[key] = safe_value
    out["metadata"] = detail or None
    return out


def _admin_target_href(target_kind: str, target_id: str) -> str | None:
    """Compatibility href for one canonical attention target tuple.

    The React admin client owns navigation. This copy exists only for older
    consumers of the JSON response and is verified against its shared
    ``adminTargetHref`` helper. Keep target kinds canonical; aliases create a
    second, ambiguous attention contract.
    """
    from urllib.parse import quote

    routes = {
        "app": ("/admin/apps", "app"),
        "access_plan": ("/people", "plan"),
        "service": ("/admin/services", "service"),
        "audit": ("/admin/audit", "event"),
    }
    route = routes.get(target_kind)
    if route is None:
        return None
    path, parameter = route
    return f"{path}?{parameter}={quote(target_id, safe='')}"


def _attention_item(
    *,
    kind: str,
    severity: str,
    title: str,
    detail: str,
    target_kind: str | None = None,
    target_id: str | None = None,
    target_name: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": kind,
        "severity": severity,
        "title": title,
        "detail": detail,
    }
    if target_kind and target_id:
        href = _admin_target_href(target_kind, target_id)
        if href is None:
            return item
        item["target_kind"] = target_kind
        item["target_id"] = target_id
        if target_name:
            item["target_name"] = target_name
        item["href"] = href
    return item


def _normalize_status_backends(status_payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return ``status.backends[]`` with a canonical ``service_id`` where identifiable.

    The live status provider's backend probes key each row by ``key``
    (``status_endpoint._probe``); some producers only set ``key``. The React
    admin UI keys its backend lookups by ``service_id``, so this is the one
    place that contract gets reconciled before the payload leaves the admin
    API. ``key`` is retained for any external consumer still reading it. A
    row with neither field is not a known service — it is passed through
    unmodified rather than assigned a fabricated empty identity, so callers
    can tell "unidentifiable" apart from "identified as an empty string".
    """
    payload = status_payload if isinstance(status_payload, Mapping) else {}
    raw_backends = payload.get("backends")
    if not isinstance(raw_backends, list):
        return []
    normalized: list[dict[str, Any]] = []
    for backend in raw_backends:
        if not isinstance(backend, Mapping):
            continue
        existing = backend.get("service_id") or backend.get("key")
        if not existing:
            normalized.append(dict(backend))
            continue
        row = dict(backend)
        row["service_id"] = str(existing)
        normalized.append(row)
    return normalized


def _admin_observation_from_projection(
    projection: Mapping[str, Any],
    *,
    role: str,
) -> str:
    status_value = str(projection.get("status") or "")
    if status_value == "ready":
        return "up"
    if status_value == "degraded":
        return "degraded"
    if status_value == "busy":
        return "busy"
    if status_value == "starting":
        return "starting"
    if status_value == "idle":
        return "standby_stopped" if role == "standby" else "idle"
    if status_value == "unavailable":
        return "kept_off" if (projection.get("evidence") or {}).get("kind") == "maintenance" else "down"
    return "unavailable"


def _admin_tone_from_observation(observation: str, *, role: str) -> str:
    if observation == "up":
        return "ok"
    if observation in {"standby_stopped", "idle", "disabled", "kept_off", "unavailable"}:
        return "neutral"
    if observation in {"degraded", "busy", "starting"}:
        return "warn"
    return "warn" if role in {"optional", "standby"} else "bad"


def derive_admin_health_projection(
    registry: Mapping[str, Any],
    status_payload: Mapping[str, Any] | None,
    *,
    observation_available: bool,
    availability_evidence: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project configured-service health from configuration and live facts.

    Configuration (configured/enabled), expectation (role), live observation,
    and routability are distinct values. This is the one current-health source
    for the React admin surfaces. Legacy aggregate banners are not inputs: they
    can include disabled or standby probes and would override this reduction
    with a less-specific, false failure. Independent producer facts arrive as
    structured ``health_sources`` entries, so this reducer never infers their
    source from display text.
    """
    services_raw = registry.get("services") if isinstance(registry, Mapping) else {}
    services = services_raw if isinstance(services_raw, Mapping) else {}
    payload = status_payload if isinstance(status_payload, Mapping) else {}
    relied_on = payload.get("_relied_on_service_ids")
    relied_on_ids = set(relied_on) if isinstance(relied_on, (list, tuple, set, frozenset)) else None
    observations: dict[str, Mapping[str, Any]] = {}
    for backend in _normalize_status_backends(payload):
        service_id = backend.get("service_id")
        if service_id:
            observations[service_id] = backend
    availability_evidence = (
        availability_evidence
        if availability_evidence is not None
        else availability_evidence_snapshot(
            service_records=registry,
            status_payload=payload,
            now_s=int(time.time()),
        )
    )

    # ``banner`` remains a backwards-compatible aggregate, but it conflates
    # service probes with API-wide facts. Consume only structured producer
    # facts here; parsing banner text would recreate the same ambiguity.
    source_signals: list[dict[str, Any]] = []
    raw_sources = payload.get("health_sources")
    if isinstance(raw_sources, Mapping):
        for raw_source, raw_signal in raw_sources.items():
            if not isinstance(raw_signal, Mapping):
                continue
            tone = str(raw_signal.get("tone") or "").lower()
            if tone not in {"warn", "bad"}:
                continue
            raw_reasons = raw_signal.get("reasons")
            reasons = [
                reason.strip()
                for reason in raw_reasons
                if isinstance(reason, str) and reason.strip()
            ] if isinstance(raw_reasons, (list, tuple)) else []
            source_signals.append({
                "source": str(raw_source),
                "tone": tone,
                "reasons": reasons,
            })

    rows: list[dict[str, Any]] = []
    configured_service_ids: set[str] = set()
    worst = "ok"
    rank = {"ok": 0, "warn": 1, "bad": 2}
    reasons: list[str] = []
    for raw_id, raw_service in services.items():
        if not isinstance(raw_service, Mapping):
            continue
        service_id = str(raw_service.get("id") or raw_id)
        configured_service_ids.add(service_id)
        presentation = service_presentation(raw_service, service_id)
        name = presentation["engine_label"]
        enabled = bool(raw_service.get("enabled", True))
        in_use = service_id in relied_on_ids if relied_on_ids is not None else None
        role = str(raw_service.get("role") or "required")
        backend = observations.get(service_id)
        config = raw_service.get("config") if isinstance(raw_service.get("config"), Mapping) else {}
        # A non-empty model mapping is the one currently available positive
        # routing fact: it declares a mapped model route. Empty and absent
        # mappings do not prove a service has no route, because other route
        # families have separate prerequisites. Do not turn lane attributes
        # into global routing facts until a producer projects them completely.
        model_mappings = config.get("models")
        if isinstance(model_mappings, Mapping):
            routable: bool | None = True if model_mappings else None
        elif isinstance(model_mappings, (list, tuple)):
            routable = True if model_mappings else None
        else:
            routable = None
        if in_use is not None:
            routable = in_use
        if not enabled:
            observation = "disabled"
            tone = "neutral"
        else:
            projection = project_service(
                service_id,
                service_records=registry,
                evidence=availability_evidence,
            )
            observation = _admin_observation_from_projection(
                projection.to_public_dict(),
                role=role,
            )
            if not observation_available and service_id not in availability_evidence:
                observation = "unavailable"
            tone = _admin_tone_from_observation(observation, role=role)
        if in_use is False:
            tone = "neutral"
        if rank.get(tone, 0) > rank.get(worst, 0):
            worst = tone
        if tone in {"warn", "bad"}:
            reasons.append(f"{name} is {observation.replace('_', ' ')}")
        rows.append({
            "service_id": service_id,
            "name": name,
            **presentation,
            "configured": True,
            "enabled": enabled,
            "role": role,
            **({"in_use": in_use} if in_use is not None else {}),
            **({"usage_label": "Not in use"} if in_use is False else {}),
            **({"starts_on_demand": True} if starts_on_demand(raw_service) else {}),
            "observation": observation,
            "routable": routable,
            "tone": tone,
            "availability": (
                project_service(service_id, service_records=registry, evidence=availability_evidence).to_public_dict()
                if enabled else {
                    "available": False,
                    "status": "unavailable",
                    "reason": "The service is disabled.",
                    "measured": True,
                    "enabled": False,
                    "configured": True,
                    "up": False,
                    "idle_startable": False,
                    "evidence": {"source": "registry", "kind": "disabled"},
                }
            ),
            "last_error": (backend or {}).get("last_error") or None,
        })

    # A probe can observe a backend before it has a registry record. Keep that
    # current fact visible, but mark it unconfigured so it can never acquire a
    # configuration target or compatibility href by accident.
    for service_id, backend in observations.items():
        if service_id in configured_service_ids:
            continue
        name = str(backend.get("name") or service_id)
        projection = project_service(service_id, evidence=availability_evidence)
        observation = _admin_observation_from_projection(
            projection.to_public_dict(),
            role="required",
        )
        tone = "neutral" if relied_on_ids is not None else _admin_tone_from_observation(observation, role="required")
        if rank.get(tone, 0) > rank.get(worst, 0):
            worst = tone
        if tone in {"warn", "bad"}:
            reasons.append(f"{name} is {observation.replace('_', ' ')}")
        rows.append({
            "service_id": service_id,
            "name": name,
            **service_presentation(backend, service_id),
            "configured": False,
            "enabled": False,
            "role": "unregistered",
            **({"in_use": False, "usage_label": "Not in use"} if relied_on_ids is not None else {}),
            "observation": observation,
            "routable": None,
            "tone": tone,
            "availability": projection.to_public_dict(),
            "last_error": backend.get("last_error") or None,
        })

    def _with_source_signals(base: dict[str, Any]) -> dict[str, Any]:
        """Merge producer-authored independent facts without reviving probes."""
        base["signals"] = source_signals
        if not source_signals:
            return base

        source_rank = {"neutral": 0, "ok": 0, "warn": 1, "bad": 2}
        source_tone = max(source_signals, key=lambda signal: source_rank[signal["tone"]])["tone"]
        base_tone = str(base.get("tone") or "neutral")
        if source_rank[source_tone] <= source_rank.get(base_tone, 0):
            return base

        signal_reasons = [
            reason
            for signal in source_signals
            for reason in signal["reasons"]
        ]
        detail_parts = signal_reasons[:3]
        if base.get("state") in {"unavailable", "empty", "inactive"}:
            detail_parts.append(str(base.get("detail") or ""))
        labels = {
            "warn": "Needs attention",
            "bad": "Action needed",
        }
        base.update({
            "state": source_tone,
            "tone": source_tone,
            "label": labels[source_tone],
            "detail": "; ".join(part for part in detail_parts if part)
            or "An independent current health signal needs attention.",
        })
        return base

    if not configured_service_ids:
        if not observation_available:
            return _with_source_signals({
                "state": "unavailable",
                "tone": "neutral",
                "label": "Live status unavailable",
                "detail": "The gateway could not read current health.",
                "observation_available": False,
                "services": rows,
            })
        return _with_source_signals({
            "state": "empty",
            "tone": "neutral",
            "label": "No services configured",
            "detail": "Add a service before the gateway can route requests.",
            "observation_available": observation_available,
            "services": rows,
        })

    active_rows = [
        row for row in rows
        if row["configured"] and row["enabled"] and row.get("in_use") is not False and row["observation"] not in {"standby_stopped", "idle", "kept_off"}
    ]
    if not active_rows:
        return _with_source_signals({
            "state": "inactive",
            "tone": "neutral",
            "label": "No active services",
            "detail": "Configured services are not in use, disabled, or stopped in standby.",
            "observation_available": observation_available,
            "services": rows,
        })

    if not observation_available:
        return _with_source_signals({
            "state": "unavailable",
            "tone": "neutral",
            "label": "Live status unavailable",
            "detail": "The gateway could not read current health.",
            "observation_available": False,
            "services": rows,
        })

    unobserved = [row["name"] for row in rows if row.get("in_use") is not False and row["observation"] == "unavailable"]
    routing_unknown = [
        row["name"]
        for row in active_rows
        if row["observation"] == "up" and row["routable"] is None
    ]
    incomplete: dict[str, list[str]] = {}
    incomplete_details: list[str] = []
    if unobserved:
        incomplete["observations"] = unobserved
        incomplete_details.append(
            f"No current health observation for {', '.join(unobserved[:3])}."
        )
    if routing_unknown:
        incomplete["routing"] = routing_unknown
        incomplete_details.append(
            f"No route declaration for {', '.join(routing_unknown[:3])}."
        )

    # Incomplete coverage is a separate fact, not a severity. It remains the
    # neutral aggregate only when no known service or producer fact needs
    # attention; a known warning or failure must dominate this projection.
    if incomplete and worst == "ok":
        return _with_source_signals({
            "state": "unavailable",
            "tone": "neutral",
            "label": "Live status incomplete",
            "detail": " ".join(incomplete_details),
            "observation_available": True,
            "services": rows,
            "incomplete": incomplete,
        })

    labels = {
        "ok": ("Operational", "Current configured-service health is normal."),
        "warn": ("Needs attention", "; ".join(reasons[:3]) or "One or more current health signals are degraded."),
        "bad": ("Action needed", "; ".join(reasons[:3]) or "A required service cannot route requests."),
    }
    label, detail = labels[worst]
    if incomplete:
        detail = " ".join([detail, *incomplete_details])
    return _with_source_signals({
        "state": worst,
        "tone": worst,
        "label": label,
        "detail": detail,
        "observation_available": True,
        "services": rows,
        **({"incomplete": incomplete} if incomplete else {}),
    })


def _registry_problem_item(problem: Mapping[str, Any]) -> dict[str, Any]:
    """The Overview item for a stored service registry that is not what the gateway is running."""
    mode = str(problem.get("mode") or "")
    error = " ".join(str(problem.get("error") or "").split())[:240]
    left_out = problem.get("left_out") if isinstance(problem.get("left_out"), Mapping) else {}
    if mode == "partial":
        names = ", ".join(sorted(str(name) for name in left_out)) or "some services"
        title = "The stored service registry is only partly applied"
        detail = (f"{problem.get('served', 0)} services are serving. Left out: {names}. "
                  f"Fix them under Services, then reload. {error}")
    elif mode == "empty":
        title = "The stored service registry could not be applied"
        detail = f"No stored services are serving. {error}"
    else:
        title = "The last registry change is saved but not live"
        detail = f"The gateway is still running its previous config. {error}"
        if left_out:
            detail += f" Still left out: {', '.join(sorted(str(name) for name in left_out))}."
    return _attention_item(kind="registry", severity="problem", title=title, detail=detail.strip())


def _unsent_inject_rules(registry: Mapping[str, Any]) -> list[dict[str, str]]:
    """Enabled engines that have ``auth_inject`` rules and a provider route (native pass-through on).

    The provider route (``/gateway/v1/providers/{provider}/...``) sends the engine's own credential and
    never these rules, so a caller of that route reaches the engine with no key from them. The older
    chat, speech and audio paths still send them.
    """
    found: list[dict[str, str]] = []
    for service_id, record in (registry.get("services") or {}).items():
        config = record.get("config") if isinstance(record, Mapping) else None
        if not isinstance(config, Mapping) or not config.get("auth_inject"):
            continue
        if not service_registry.bool_from_config(record.get("enabled"), True):
            continue
        if config.get("native_passthrough") is not True or service_registry.is_remote_provider_config(config):
            continue
        found.append({"id": str(service_id), "name": str(record.get("name") or service_id)})
    return found


def _excluded_name(row: Mapping[str, Any]) -> str:
    """The name the boot report lists a left-out record under: a service by id, any other as ``kind:id``."""
    kinds = {"protocol_frontends": "frontend", "workflows": "workflow", "capabilities": "capability"}
    kind = kinds.get(str(row.get("section") or ""))
    return f"{kind}:{row.get('id')}" if kind else str(row.get("id") or "")


def _registry_excluded_item(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """The Overview item for stored records that do not validate and that no boot or reload report names."""
    names = "; ".join(f"{_excluded_name(row)} ({' '.join(str(row.get('error') or '').split())[:160]})" for row in rows)
    return _attention_item(
        kind="registry", severity="problem",
        title="Some stored services or records are left out",
        detail=f"They do not validate, so the gateway does not use them: {names}. Fix or remove them under Services.",
    )


def derive_admin_attention(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return "things that want a look" — the operator's actual landing screen.

    Pure function over a dashboard snapshot, so the same list backs both the
    admin HTML overview and the ``/admin/api/overview`` JSON (the migration-safe
    seam). Each item is ``{kind, severity, title, detail, target tuple}`` where
    ``severity`` is ``"problem"`` (broken — needs fixing) or ``"attention"``
    (works but incomplete). Rows with a resolved object target also carry
    ``href`` plus ``target_kind`` / ``target_id`` so the UI can open the fixing
    section with that row selected.
    An empty list means there is no current operator advisory. It does not
    imply an all-clear: the health projection may be unavailable, empty, or
    inactive and remains the authoritative displayed state.

    Signals mirror the single current-health projection used by the detail
    surfaces, so the overview never disagrees with the sections:
      * Apps: no access plan (the App denies every request), or no active
        key. Disabled Apps are an operator state, not a per-row incident.
        * Services: the projected row severity.
      * Live status: the current health projection and high-error/high-latency
          Apps. Structured, independent health signals create system advisories;
          legacy raw aggregate banners are excluded because they do not preserve
          the configured/enabled/role reduction.
    """
    items: list[dict[str, Any]] = []
    content = snapshot.get("litellm_content")
    if isinstance(content, Mapping) and content.get("status") == "litellm_content_unverified":
        items.append(_attention_item(kind="status", severity="problem",
            title="LiteLLM content settings need attention", detail=str(content["detail"])))
    for issue in snapshot.get("protocol_issues", []):
        label = issue.get("file") or issue.get("engine_id") or "Engine protocol"
        items.append(_attention_item(kind="service", severity="problem",
            title=f"{label} needs attention", detail=issue["reason"],
            target_kind="service" if issue.get("engine_id") else None,
            target_id=issue.get("engine_id")))

    apps = [a for a in snapshot.get("apps", []) if isinstance(a, Mapping)]
    credentials = [c for c in snapshot.get("credentials", []) if isinstance(c, Mapping)]
    active_keys_by_app: dict[str, int] = {}
    for cred in credentials:
        if cred.get("revoked_at"):
            continue
        app_ref = str(cred.get("app_id") or cred.get("subject_id") or "")
        if app_ref:
            active_keys_by_app[app_ref] = active_keys_by_app.get(app_ref, 0) + 1

    for app in apps:
        app_id = str(app.get("id") or "")
        name = str(app.get("name") or app_id or "App")
        if app.get("disabled_at"):
            continue
        elif not app.get("effective_access_plan_id"):
            items.append(_attention_item(
                kind="app", severity="problem",
                title=f"{name} has no access plan",
                detail="It can't run anything. Choose a plan.",
                target_kind="app", target_id=app_id, target_name=name,
            ))
        elif app.get("kind") != "personal" and active_keys_by_app.get(app_id, 0) < 1:
            # A person's own app works when they sign in, so it needs no key. A service app has no other way in.
            items.append(_attention_item(
                kind="app", severity="attention",
                title=f"{name} has no active key",
                detail="Mint a key so it can reach the gateway.",
                target_kind="app", target_id=app_id, target_name=name,
            ))

    problem = snapshot.get("registry_problem")
    if isinstance(problem, Mapping):
        items.append(_registry_problem_item(problem))
    for row in snapshot.get("unsent_inject_rules") or []:
        items.append(_attention_item(
            kind="service", severity="attention",
            title=f"{row['name']} has key rules the provider route does not send",
            detail=("Calls through /gateway/v1/providers/ reach this engine with the engine's own key only, "
                    "and none from its auth_inject rules. Give the engine its own key under its connection, "
                    "or turn off native pass-through."),
            target_kind="service", target_id=row["id"], target_name=row["name"],
        ))
    excluded = snapshot.get("registry_excluded") or []
    reported = problem.get("left_out") if isinstance(problem, Mapping) and isinstance(problem.get("left_out"), Mapping) else {}
    unreported = [row for row in excluded if isinstance(row, Mapping) and _excluded_name(row) not in reported]
    if unreported:
        items.append(_registry_excluded_item(unreported))

    for frontend in snapshot.get("frontends") or []:
        if not isinstance(frontend, Mapping) or frontend.get("status") != "broken":
            continue
        name = str(frontend.get("name") or frontend.get("id") or "A frontend")
        reasons = [str(error.get("message")) for error in frontend.get("errors") or [] if isinstance(error, Mapping)]
        items.append(_attention_item(
            kind="frontend", severity="problem",
            title=f"{name} could not be mounted",
            detail=(reasons[0] if reasons else "Its routes are not served.") + (
                f" ({len(reasons) - 1} more)" if len(reasons) > 1 else ""),
        ))

    current_health = snapshot.get("current_health")
    if isinstance(current_health, Mapping) and current_health.get("state") == "unavailable":
        items.append(_attention_item(
            kind="status",
            severity="attention",
            title="Live status unavailable",
            detail=str(current_health.get("detail") or "The gateway could not read current health."),
        ))
    if isinstance(current_health, Mapping):
        for signal in current_health.get("signals") or []:
            if not isinstance(signal, Mapping):
                continue
            tone = str(signal.get("tone") or "").lower()
            if tone not in {"warn", "bad"}:
                continue
            source = str(signal.get("source") or "system")
            if source == "engine_protocol" and snapshot.get("protocol_issues"):
                continue  # named file/engine items above already carry these diagnostics
            reasons = signal.get("reasons")
            detail = next(
                (reason for reason in reasons if isinstance(reason, str) and reason.strip()),
                "An independent current health signal needs attention.",
            ) if isinstance(reasons, (list, tuple)) else "An independent current health signal needs attention."
            items.append(_attention_item(
                kind="status",
                severity="problem" if tone == "bad" else "attention",
                title=f"{source} health needs attention",
                detail=detail,
            ))
    status_payload = snapshot.get("status") if isinstance(snapshot.get("status"), Mapping) else {}
    for key in status_payload.get("auth_keys") or []:
        if not isinstance(key, Mapping):
            continue
        name = str(key.get("name") or "An app")
        requests = key.get("requests_24h")
        errors_4xx = key.get("errors_4xx_24h")
        errors_5xx = key.get("errors_5xx_24h")
        p50 = key.get("latency_ms_p50")
        request_count = requests if isinstance(requests, (int, float)) else 0
        error_count = (
            (errors_4xx if isinstance(errors_4xx, (int, float)) else 0)
            + (errors_5xx if isinstance(errors_5xx, (int, float)) else 0)
        )
        target_id = key.get("app_id")
        if request_count >= 10 and error_count / max(request_count, 1) >= 0.2:
            pct = round((error_count / request_count) * 100)
            items.append(_attention_item(
                kind="app", severity="problem",
                title=f"{name} has a high error rate",
                detail=f"{pct}% errors across {int(request_count)} requests in the last 24h.",
                target_kind="app", target_id=str(target_id) if target_id else None,
                target_name=name,
            ))
        if isinstance(p50, (int, float)) and p50 >= 30_000:
            items.append(_attention_item(
                kind="app", severity="attention",
                title=f"{name} is slow",
                detail=f"Median latency is {round(p50 / 1000, 1)}s.",
                target_kind="app", target_id=str(target_id) if target_id else None,
                target_name=name,
            ))

    for svc in snapshot.get("services", []):
        if not isinstance(svc, Mapping):
            continue
        state = str(svc.get("observation") or svc.get("status") or "").lower()
        label = str(svc.get("name") or svc.get("key") or "A service")
        target_id = str(svc.get("service_id") or svc.get("id") or "")
        target_kind = "service" if svc.get("configured", True) else None
        last_error = " ".join(str(svc.get("last_error") or "").split())
        error_detail = last_error[:180] if last_error else ""
        tone = str(svc.get("tone") or "").lower()
        if tone == "bad":
            items.append(_attention_item(
                kind="service", severity="problem",
                title=f"{label} is {state}",
                detail=error_detail or "Requests that need it will fail until it is available.",
                target_kind=target_kind, target_id=target_id if target_kind else None,
                target_name=label if target_kind else None,
            ))
        elif tone == "warn":
            items.append(_attention_item(
                kind="service", severity="attention",
                title=f"{label} is {state}",
                detail=error_detail or "It needs attention before it can serve requests reliably.",
                target_kind=target_kind, target_id=target_id if target_kind else None,
                target_name=label if target_kind else None,
            ))

    order = {"problem": 0, "attention": 1}
    items.sort(key=lambda i: order.get(str(i["severity"]), 2))
    return items


def access_model_summary() -> dict[str, Any]:
    return {
        "nouns": ["user", "app", "access_plan", "key", "admin_role"],
        "users": {
            "identity": "OIDC or built-in identity",
            "relationship": "a person holds one access plan, or none (cannot generate)",
        },
        "apps": {
            "relationship": (
                "an app has an accountable person and one assignment: an access plan, "
                "or the same plan as its person; it runs only what both plans allow"
            ),
        },
        "access_plans": {
            "relationship": "access plans are named, reusable lists of what may run",
        },
        "keys": {
            "relationship": "keys act for their app; they carry no plan of their own",
        },
        "admin_roles": {
            "relationship": "admin roles control the admin plane separately from runtime access",
        },
    }


class _RouteError(Exception):
    """Internal flow-control exception for endpoint validation errors."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def as_response(self) -> JSONResponse:
        return egress.safe_error_response(self.status_code, self.code, self.message)


def _error_payload(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def registry_not_applied_response(exc: Exception) -> JSONResponse:
    """The answer to a registry save that was stored but did not take effect on the running gateway."""
    # The failure's own text is not repeated: it may quote what the reload read (decision D31).
    cause = exc.__cause__ or exc
    return egress.safe_error_response(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "registry_saved_not_applied",
        f"The change was saved, but the running gateway could not apply it ({type(cause).__name__}). "
        f"Reload the settings or restart the gateway.",
    )


def _litellm_admin_error(exc: LiteLLMAdminError) -> JSONResponse:
    """Render a sidecar key-API failure as a protocol-shaped admin response."""
    return egress.safe_error_response(exc.status_code, exc.code, exc.message)


# Fields the operator may set when minting a virtual key. Anything else in the
# request body is dropped — we never pass arbitrary operator input straight to
# the sidecar. Mirrors the documented /key/generate parameters.
_LITELLM_KEY_STRING_FIELDS = ("key_alias", "team_id", "user_id", "duration")
_LITELLM_KEY_SECRET_FIELDS = frozenset({"key", "token"})


def _validate_litellm_key_form(
    body: Mapping[str, Any],
    *,
    known_models: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Sanitize a /key/generate request body from operator input.

    Allows the documented, safe fields only: a string alias/team/user/duration,
    a numeric ``max_budget``, and a ``models`` allow-list. Rejects attempts to
    pass a pre-set secret ``key``/``token`` (the sidecar mints the secret).

    When ``known_models`` is a non-empty frozenset, every entry in the
    ``models`` allow-list is validated against it and unknown names are rejected
    with an ``unknown_model`` error. When it is ``None`` or empty the check is
    skipped (catalog unavailable).
    """
    if not isinstance(body, Mapping):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST, "invalid_key", "request body must be an object"
        )
    for forbidden in _LITELLM_KEY_SECRET_FIELDS:
        if body.get(forbidden):
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_key",
                "the key secret is minted by LiteLLM and must not be supplied",
            )
    spec: dict[str, Any] = {}
    for field_name in _LITELLM_KEY_STRING_FIELDS:
        value = body.get(field_name)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            spec[field_name] = text
    budget = body.get("max_budget")
    if budget is not None and str(budget).strip() != "":
        try:
            spec["max_budget"] = float(budget)
        except (TypeError, ValueError) as exc:
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_key",
                "max_budget must be a number",
            ) from exc
    models = body.get("models")
    if isinstance(models, (list, tuple)):
        cleaned = [str(m).strip() for m in models if str(m).strip()]
        if cleaned:
            if known_models:
                unknown = sorted(m for m in cleaned if m not in known_models)
                if unknown:
                    raise _RouteError(
                        status.HTTP_400_BAD_REQUEST,
                        "unknown_model",
                        f"model(s) not in gateway catalog: {unknown}; "
                        f"known models: {sorted(known_models)}",
                    )
            spec["models"] = cleaned
    return spec


def _validate_litellm_key_delete(
    body: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Extract (keys, key_aliases) from a delete request; require at least one."""
    def _string_list(raw: Any) -> list[str]:
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            return []
        return [str(item).strip() for item in raw if str(item).strip()]

    keys = _string_list(body.get("keys") or body.get("key"))
    aliases = _string_list(body.get("key_aliases") or body.get("key_alias"))
    if not keys and not aliases:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_key",
            "delete requires at least one key or key_alias",
        )
    return keys, aliases


def _redact_litellm_key(key: Mapping[str, Any]) -> dict[str, Any]:
    """Strip any secret material from a /key/list row before returning it.

    LiteLLM key objects carry a hashed ``token`` and a ``key_name`` like
    ``sk-...abcd`` (already masked). Defensive belt-and-suspenders: drop any
    field that could carry a raw secret, and never echo a full ``sk-`` value.
    """
    out: dict[str, Any] = {}
    for name, value in key.items():
        lowered = str(name).lower()
        if lowered in {"key", "api_key", "secret"}:
            continue
        if lowered == "token" and isinstance(value, str) and value.startswith("sk-"):
            # A raw secret leaked into the list payload — mask it.
            out["token"] = _mask_secret(value)
            continue
        out[name] = value
    return out


def _mask_secret(value: str) -> str:
    if len(value) <= 8:
        return "sk-****"
    return f"{value[:5]}…{value[-4:]}"


def _auth_error_response(exc: AdminAuthError) -> JSONResponse:
    return egress.safe_error_response(exc.status_code, exc.code, exc.message)


def _app_outranks_you(exc: Exception) -> JSONResponse:
    return _RouteError(status.HTTP_403_FORBIDDEN, "app_outranks_you", str(exc)).as_response()


def _name_clash_response(exc: "service_registry.NameClash") -> JSONResponse:
    """A write that would give one name to two owners: 422 ``id_clash`` with every clash and its path."""
    from gateway.workflow_owner_api import _refused

    return _refused([problem.as_dict() for problem in exc.problems])


def _owner_required(exc: Exception) -> JSONResponse:
    return _RouteError(status.HTTP_403_FORBIDDEN, "owner_required", str(exc)).as_response()


def _not_your_app(exc: Exception) -> JSONResponse:
    return _RouteError(status.HTTP_403_FORBIDDEN, "not_your_app", str(exc)).as_response()


def _pinned_base_url(auth: AdminAuth) -> str:
    """The instance's saved public address, or "" when the authenticator has no store behind it."""
    path = getattr(getattr(auth, "store", None), "path", None)
    if path is None:
        return ""
    try:
        return str(config_fold.instance(path).get("base_url") or "")
    except Exception:  # noqa: BLE001 - an unreadable setting trusts only the request's own host
        return ""


def _require_admin(auth: AdminAuth, request: Request) -> AdminContext | JSONResponse:
    """Resolve admin context, returning a JSONResponse on failure.

    A write made with a browser session must also say it came from this gateway (``browser_origin``): the sign-in
    cookie rides along on a request any site starts, so the CSRF token alone is not the whole defence. A write made
    with an admin key is exempt: a key is sent on purpose in a header, never by the browser on its own, so there is
    no ambient credential for another site to borrow.
    """
    try:
        ctx = auth(request)
    except AdminAuthError as exc:
        return _auth_error_response(exc)
    if not isinstance(ctx, AdminContext):
        return egress.safe_error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "admin_auth_invalid", "admin auth callable must return AdminContext")
    if not ctx.is_admin:
        return _auth_error_response(
            AdminAuthError(
                "admin role required",
                status_code=status.HTTP_403_FORBIDDEN,
                code="admin_forbidden",
            )
        )
    if (
        ctx.auth_method == "session"
        and request.method not in {"GET", "HEAD", "OPTIONS"}
    ):
        if not browser_origin.sent_from_this_gateway(request, _pinned_base_url(auth)):
            return _auth_error_response(
                AdminAuthError(
                    "admin session mutation must come from this gateway's own pages",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="admin_origin_forbidden",
                )
            )
        if ctx.csrf_token:
            supplied = request.headers.get("x-azizam-csrf") or ""
            if not hmac.compare_digest(supplied, ctx.csrf_token):
                return _auth_error_response(
                    AdminAuthError(
                        "admin session mutation requires a valid CSRF token",
                        status_code=status.HTTP_403_FORBIDDEN,
                        code="admin_csrf_required",
                    )
                )
        elif request.headers.get("x-azizam-admin-action") != "1":
            return _auth_error_response(
                AdminAuthError(
                    "admin session mutation requires same-origin admin action header",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="admin_action_header_required",
                )
            )
    return ctx


async def _read_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_json",
            f"request body is not valid JSON: {exc.msg}",
        ) from exc
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_json",
            "request body must be a JSON object",
        )
    return payload


def _scrub_credential(record: Mapping[str, Any]) -> dict[str, Any]:
    """Strip raw key material from a credential record before returning it.

    Stores must never embed raw keys in list/read records, but this is a
    defence-in-depth pass so a buggy store cannot leak through the admin API.
    """
    blocked = {"api_key", "key", "secret", "hash", "key_hash"}
    return {k: v for k, v in record.items() if k not in blocked}


def _scrub_credentials(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [_scrub_credential(r) for r in records]


def _coerce_limit(value: Any, *, default: int, maximum: int) -> int:
    try:
        n = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    if n <= 0:
        return default
    return min(n, maximum)


def _validate_retry_after(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_operator_override",
            f"{field} must be a non-negative integer",
        )
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_operator_override",
            f"{field} must be a non-negative integer",
        ) from exc
    if seconds < 0:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_operator_override",
            f"{field} must be a non-negative integer",
        )
    return seconds


def _validate_string_list(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_operator_override",
            f"{field} must be a list of strings",
        )
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                f"{field} must be a list of non-empty strings",
            )
        token = item.strip()
        if token not in out:
            out.append(token)
    return out


def _validate_service_availability_overrides(
    payload: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    overrides = payload.get("overrides", payload)
    if not isinstance(overrides, Mapping):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_operator_override",
            "service availability overrides must be a mapping",
        )
    normalized: dict[str, dict[str, Any]] = {}
    for service_id, raw in overrides.items():
        service_key = str(service_id or "").strip()
        if not service_key:
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                "service id is required",
            )
        if not isinstance(raw, Mapping):
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                f"override for {service_key!r} must be a mapping",
            )
        unknown = set(raw.keys()) - _SERVICE_OVERRIDE_FIELDS
        if unknown:
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                f"unknown service override fields: {sorted(unknown)}",
            )
        state = raw.get("state", raw.get("status"))
        if state not in _SERVICE_AVAILABILITY_STATES:
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                "service state must be one of: "
                + ", ".join(sorted(_SERVICE_AVAILABILITY_STATES)),
            )
        reason = raw.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                "service reason must be a string",
            )
        normalized[service_key] = {
            "state": state,
            "reason": (reason or "").strip() or None,
            "retry_after_seconds": _validate_retry_after(
                raw.get("retry_after_seconds"),
                field="retry_after_seconds",
            ),
        }
    return normalized


def _validate_media_job_admission_overrides(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    unknown = set(payload.keys()) - _MEDIA_ADMISSION_FIELDS
    if unknown:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_operator_override",
            f"unknown media admission override fields: {sorted(unknown)}",
        )
    max_queue_depth = payload.get("max_queue_depth")
    if max_queue_depth is not None:
        max_queue_depth = _validate_retry_after(
            max_queue_depth,
            field="max_queue_depth",
        )
    app_limits = payload.get("max_app_concurrency", {})
    if not isinstance(app_limits, Mapping) or any(
        not isinstance(key, str) or not key.strip() for key in app_limits
    ):
        raise _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_operator_override",
                          "max_app_concurrency must map app ids to non-negative integers")
    if any(type(value) is not int or value < 0 for value in app_limits.values()):
        raise _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_operator_override",
                          "max_app_concurrency limits must be non-negative integers")
    return {
        "disabled_intents": _validate_string_list(
            payload.get("disabled_intents"),
            field="disabled_intents",
        ),
        "disabled_resource_classes": _validate_string_list(
            payload.get("disabled_resource_classes"),
            field="disabled_resource_classes",
        ),
        "reserved_tokens": _validate_string_list(
            payload.get("reserved_tokens"),
            field="reserved_tokens",
        ),
        **({"max_app_concurrency": app_limits} if "max_app_concurrency" in payload else {}),
        "max_queue_depth": max_queue_depth,
        "retry_after_seconds": _validate_retry_after(
            payload.get("retry_after_seconds"),
            field="retry_after_seconds",
        ),
    }


def scrub_probe_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """What a connection test reports, without the credentials of the address it was given.

    The probe reports the address it called. That address may hold user info or a query token the caller typed, so it
    is shown in its public form, and the same parts are removed from every text of the report (a transport error
    quotes the address it failed on).
    """
    out = dict(result)
    address = out.get("url") if isinstance(out.get("url"), str) else ""
    out = projection.scrub_value(out, projection.url_secret_parts(address))
    if isinstance(out.get("url"), str):
        out["url"] = projection.public_url(out["url"])
    return out


def _body_secret_texts(body: Any) -> list[str]:
    """The secret texts a service form holds (user info and query values of its address, inline carriers), longest first."""
    if not isinstance(body, Mapping):
        return []
    texts: list[str] = []
    try:
        raw = service_registry.service_form_to_raw({**body, "name": body.get("name") or "probe"})
    except Exception:  # noqa: BLE001 - a form that does not convert has nothing this walk can name
        raw = {}
    for source in (body, raw):
        for key in ("base_url", "host", "health_endpoint", "url"):
            value = source.get(key)
            if isinstance(value, str):
                texts.extend(projection.url_secret_parts(value if "://" in value else f"//{value}"))
    for source in (body, raw):
        texts.extend(record_carriers.legacy_secret_texts({"config": dict(source), **{k: v for k, v in source.items() if k in ("process", "lifecycle")}}))
    return sorted(set(texts), key=len, reverse=True)


def _validate_service_registry(
    payload: Mapping[str, Any], *, before: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    sent = payload
    try:
        payload = record_carriers.restore_echoed_registry(payload, before)  # a read written back unchanged (decision D27)
        service_registry.validate_protocol_dispatch_registry(payload, before=before)
        registry = service_registry.normalize_service_registry(payload)
    except Exception as exc:  # noqa: BLE001
        # No check is known to quote a value it refuses, but none may: the message leaves without the body's secrets.
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_service_registry",
            f"invalid service registry: {projection.scrub_text(str(exc), record_carriers.request_secret_texts(sent))}",
        ) from exc
    # Not inside the try above: a refused model kind keeps its own code and field (engine_check.DraftError).
    service_registry.refuse_unoffered_kinds_in_registry(registry, before=before)
    service_registry.refuse_unclaimed_bundled_workflows(payload, registry, before=before)
    return registry


def _validate_service_form(
    payload: Mapping[str, Any],
    *,
    require_endpoint: bool = True,
    require_name: bool = True,
) -> dict[str, Any]:
    """Validate an add/edit backend form and return the cleaned form fields.

    For creates (require_endpoint=True, require_name=True) a base URL or host
    and a name are mandatory. For PATCH edits name is optional (the service_id
    is used as the default downstream); for edits of managed-substrate rows
    (require_endpoint=False) only name/enabled/note are needed — endpoint
    fields are derived by the gateway. The ``models`` list is accepted and
    passed through to service_form_to_raw unchanged.
    """
    if not isinstance(payload, Mapping):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST, "invalid_service", "body must be an object"
        )
    name = str(payload.get("name") or "").strip()
    if require_name and not name:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST, "invalid_service", "a name is required"
        )
    if require_endpoint:
        has_host = bool(str(payload.get("host") or "").strip())
        has_url = bool(str(payload.get("base_url") or "").strip())
        if not (has_host or has_url):
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_service",
                "a base URL (or host) is required",
            )
    if "preset" in payload:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_service",
            "engine presets are gone: send a definition and its values "
            "(GET /admin/api/engine-definitions lists them)",
        )
    # An inline plaintext key is never accepted on this path — a raw record names
    # an env var (api_key_env). Add engine stores a pasted key (engine_admin).
    if any(str(k).lower() == "api_key" for k in payload):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_service",
            "paste an env var name in 'api_key_env', not the key itself",
        )
    # Validate models list shape if provided (list of objects; each row is
    # validated/normalised downstream in service_form_to_raw/_form_models_to_config).
    if "models" in payload:
        models = payload["models"]
        if models is not None and not isinstance(models, list):
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_service",
                "'models' must be a list of {public, upstream} objects",
            )
    return dict(payload)


def _validate_extension_package_source(payload: Mapping[str, Any]) -> dict[str, Any]:
    source = payload.get("source") if isinstance(payload, Mapping) else None
    if not isinstance(source, Mapping):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_extension_package_source",
            "extension package source must be an object",
        )
    return {"source": dict(source)}


_OIDC_CONFIG_FIELDS = frozenset(
    {
        "enabled",
        "issuer",
        "client_id",
        "client_secret",
        "redirect_uri",
        "scopes",
        "authorization_endpoint",
        "token_endpoint",
        "jwks_uri",
        "clock_skew_seconds",
        "groups_claim",
        "display_name",
    }
)


def _validate_bool_field(value: Any, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on", "enabled"}:
            return True
        if text in {"0", "false", "no", "off", "disabled"}:
            return False
    raise _RouteError(
        status.HTTP_400_BAD_REQUEST,
        "invalid_operator_override",
        f"{field} must be true or false",
    )


_POLICY_REQUEST_FIELDS = frozenset(
    {
        "protocol",
        "intent",
        "workflow",
        "model",
        "backend",
        "capability_exposure",
        "capability_trust_tier",
        "capability_resource_tier",
        "capability_tags",
        "requires_cloud_fallback",
        "native_passthrough",
        "native_operation",
        "native_backend",
    }
)


def _build_policy_request(payload: Any) -> PolicyRequest:
    if payload is None:
        return PolicyRequest()
    if not isinstance(payload, Mapping):
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_request",
            "request must be a mapping",
        )
    unknown = set(payload.keys()) - _POLICY_REQUEST_FIELDS
    if unknown:
        raise _RouteError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_request",
            f"unknown request fields: {sorted(unknown)}",
        )
    data = dict(payload)
    if "capability_tags" in data and data["capability_tags"] is not None:
        tags = data["capability_tags"]
        if (
            isinstance(tags, (str, bytes, Mapping))
            or not isinstance(tags, Iterable)
        ):
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "capability_tags must be a list of strings",
            )
        tag_list = list(tags)
        if not all(isinstance(tag, str) for tag in tag_list):
            raise _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "capability_tags must be a list of strings",
            )
        data["capability_tags"] = frozenset(tag_list)
    return PolicyRequest(**data)


def _decision_payload(decision: PolicyDecision) -> dict[str, Any]:
    return {
        "decision": decision.decision,
        "allowed": decision.allowed,
        "code": decision.code,
        "side": decision.side,
        "sources": list(decision.sources),
        "reasons": list(decision.reasons),
        "visibility_level": decision.visibility_level,
    }


def _stored_exclusions(store: Any) -> list[service_registry.ExcludedRecord]:
    """The stored registry records that are left out; none for a store that cannot say (a test double)."""
    reader = getattr(store, "get_service_registry_exclusions", None)
    return list(reader()) if callable(reader) else []


def _excluded_summary(items: Iterable[service_registry.ExcludedRecord]) -> list[dict[str, str]]:
    return [{"section": item.section, "id": item.id, "error": item.error} for item in items]


def create_admin_router(
    store: AdminStore,
    *,
    auth: AdminAuth,
    access_resolver: AccessResolver | None = None,
    access_preview: AccessPreview | None = None,
    service_probe: ServiceProbe | None = None,
    status_provider: StatusProvider | None = None,
    litellm_key_client: LiteLLMKeyClient | None = None,
    known_model_names_getter: Callable[[], frozenset[str]] | None = None,
    engine_fetch: engine_check.Fetch | None = None,
    engine_hop_timeout: Callable[[], float] | None = None,
    engine_lifecycle: Any = None,
    extra_provider_choices: Callable[[], Iterable[Mapping[str, Any]]] | None = None,
    engine_gateway_ports: Callable[[], Iterable[int]] | None = None,
    stt_measurements: Any = None,
    frontend_status: Callable[[], list[dict[str, Any]]] | None = None,
    registry_problem: Callable[[], Mapping[str, Any] | None] | None = None,
    transitions: Callable[[], Any] | None = None,
    workflow_registry: Any = None,
    workflow_entry_problems: Callable[[Any], list[dict[str, Any]]] | None = None,
    workflow_listing_scope: Callable[[], Any] | None = None,
    workflow_resolve_identity: Callable[..., Any] | None = None,
    prefix: str = "/admin/api",
) -> APIRouter:
    """Build an admin-plane router.

    ``store`` provides persistence. ``auth`` is invoked on every request and
    must raise :class:`AdminAuthError` for unauthenticated or forbidden
    callers. ``access_resolver`` lets Check access evaluate an App exactly as
    the runtime does (its two plans, from the admin store). ``access_preview``
    is an optional ``async (EffectiveAccess, full_detail=...) -> {summary, groups, entries}``
    that lists every Models page entry with what that access can and cannot use; it is
    injected so this router stays decoupled from ``proxy.py``. ``service_probe`` is
    an optional ``async (host, port, path) -> {ok, status, error, url}`` used by
    the backend "Test connection" control; when absent that route reports the
    capability is unavailable rather than failing. ``status_provider`` supplies
    the cached operator status payload for browser-session admin UI consumers;
    it is injected so this router remains decoupled from ``proxy.py`` and the
    status builder. ``litellm_key_client`` is an optional client over the
    LiteLLM sidecar's virtual-key admin API (the "LiteLLM owns LLM runtime
    keys" split); when absent the
    ``/operator/litellm/*`` key routes report the capability is unavailable.
    ``known_model_names_getter`` is an optional zero-arg callable that returns
    the current set of model names in the compiled LiteLLM catalog; when
    provided and non-empty, virtual-key ``models`` allowlists are validated
    against it at mint time.
    """

    router = APIRouter(prefix=prefix, tags=["admin"], route_class=egress.ManagementRoute)

    def _guard(request: Request) -> AdminContext | JSONResponse:
        return _require_admin(auth, request)

    # Add engine: definitions, check, draft test, who can use the models and the engine view.
    # Create and edit with a definition run through the services routes below.
    engine_service = engine_admin.EngineService(store, fetch=engine_fetch, hop_timeout=engine_hop_timeout,
                                             gateway_ports=engine_gateway_ports)
    engine_admin.register_engine_routes(router, service=engine_service, guard=_guard, read_json=_read_json_body,
                                        lifecycle=engine_lifecycle)
    if transitions is not None:
        from gateway.transition_admin import register_transition_routes
        register_transition_routes(router, runtime=transitions, guard=_guard, read_json=_read_json_body)
    if workflow_registry is not None:
        from gateway.workflow_owner_api import BodyRefused, register_workflow_owner_routes

        async def _owner_read_json(request: Request) -> dict[str, Any]:
            try:
                return await _read_json_body(request)
            except _RouteError as error:
                raise BodyRefused(error.as_response()) from error

        register_workflow_owner_routes(router, store=workflow_registry, guard=_guard, read_json=_owner_read_json,
                                       entry_problems=workflow_entry_problems, listing_scope=workflow_listing_scope,
                                       resolve_identity=workflow_resolve_identity)
    from gateway.retention_fact_api import register_routes as register_retention_fact_routes
    register_retention_fact_routes(router, store=store, guard=_guard, read_json=_read_json_body)
    from gateway.engine_protocol_admin import register_engine_protocol_routes
    # The routes, the listing and the dispatch loader read the one store protocol_description_store.db_path() names (proxy.py registers it).
    register_engine_protocol_routes(router, guard=_guard)
    if stt_measurements is not None:
        from gateway.stt_measurement_api import register_routes as register_stt_measurement_routes
        register_stt_measurement_routes(router, runner=stt_measurements, guard=_guard)

    @router.get("/session")
    def session(request: Request) -> JSONResponse:
        """Actor identity + CSRF token for browser (cookie-session) clients.

        The web app (served at ``/``) bootstraps the actor and CSRF token
        from this endpoint using its session cookie. ``csrf_token`` is empty for
        bearer-key callers, whose mutations don't require CSRF headers.
        """
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return egress.plain_json_response(response_class="session",
            status_code=status.HTTP_200_OK,
            content={
                "actor": {
                    "subject": ctx.subject,
                    "email": ctx.email,
                    "roles": sorted(ctx.roles),
                    "csrf_token": ctx.csrf_token or "",
                    "kind": ctx.actor_kind,
                    "label": ctx.actor_label,
                }
            },
        )

    @router.get("/overview")
    async def overview(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        def read_overview_stores():
            return (store.list_users(), store.list_apps(), store.list_access_plans(),
                    _scrub_credentials(store.list_credentials()), store.get_service_registry(),
                    _excluded_summary(_stored_exclusions(store)))

        users, apps, plans, credentials, registry, registry_excluded = await asyncio.to_thread(read_overview_stores)
        active_credentials = [
            c for c in credentials if not c.get("revoked_at")
        ]
        services_map = registry.get("services") or {}
        services_total = len(services_map)
        services_up = sum(
            1 for svc in services_map.values()
            if isinstance(svc, dict) and svc.get("enabled", True)
        )
        status_snap: Mapping[str, Any] = {}
        status_available = status_provider is not None
        if status_provider is not None:
            try:
                status_snap = await status_provider()
            except Exception:
                status_available = False
        current_health = derive_admin_health_projection(
            registry,
            status_snap,
            observation_available=status_available,
            availability_evidence=status_snap.get("_availability_evidence") if isinstance(status_snap.get("_availability_evidence"), Mapping) else None,
        )
        frontends = frontend_status() if frontend_status is not None else []
        registry_apply = registry_problem() if registry_problem is not None else None
        from gateway.engine_protocol import description as protocol_descriptions, inventory as protocol_inventory
        await asyncio.to_thread(protocol_descriptions.load_registry)
        protocol_issues = protocol_descriptions.registry_problems() + protocol_inventory.problems()
        from gateway.litellm_content import deployment_status

        attention = derive_admin_attention({
            "litellm_content": deployment_status(registry),
            "registry_problem": registry_apply,
            "registry_excluded": registry_excluded,
            "unsent_inject_rules": _unsent_inject_rules(registry),
            "protocol_issues": protocol_issues,
            "apps": apps,
            "credentials": credentials,
            "frontends": frontends,
            "services": current_health["services"],
            "status": status_snap,
            "current_health": current_health,
        })
        payload = {
            "actor": {
                "subject": ctx.subject,
                "email": ctx.email,
                "roles": sorted(ctx.roles),
            },
            "access_model": access_model_summary(),
            "counts": {
                "users": len(users),
                "apps": len(apps),
                "access_plans": len(plans),
                "credentials": len(credentials),
                "active_credentials": len(active_credentials),
                "services_total": services_total,
                "services_enabled": services_up,
                "service_principals": len({
                    str(credential.get("subject_id"))
                    for credential in credentials
                    if credential.get("subject_kind") == "service_account"
                    and credential.get("subject_id")
                }),
            },
            "attention": attention,
            "current_health": current_health,
            # Every protocol frontend and whether its routes are mounted, broken (with why) or disabled.
            "frontends": frontends,
            # Why the running service config is not the stored registry, or None when it is.
            "registry_apply": registry_apply,
            # The stored records that do not validate and so are left out, each with its error.
            "registry_excluded": registry_excluded,
        }
        return egress.plain_json_response(response_class="overview", status_code=status.HTTP_200_OK, content=payload)

    @router.get("/status")
    async def status_payload(request: Request) -> JSONResponse:
        """Cached operator status for the React admin UI.

        ``/v1/status`` stays a runtime API route. This endpoint gives the
        browser-session admin UI the same data through the admin API namespace.
        """
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        payload: Mapping[str, Any] = {}
        available = status_provider is not None
        if status_provider is not None:
            try:
                payload = await status_provider()
            except Exception as error:  # noqa: BLE001
                logging.getLogger(__name__).error("admin status provider failed: %s", type(error).__name__)
                available = False
        projected = {key: value for key, value in dict(payload).items() if not str(key).startswith("_")}
        projected["backends"] = _normalize_status_backends(payload)

        def project_health() -> Any:
            # Reads the registry and receipt store: blocking SQLite work.
            return derive_admin_health_projection(
                store.get_service_registry(),
                payload,
                observation_available=available,
                availability_evidence=payload.get("_availability_evidence") if isinstance(payload.get("_availability_evidence"), Mapping) else None,
            )

        projected["current_health"] = await asyncio.to_thread(project_health)
        return egress.plain_json_response(response_class="status",
            status_code=status.HTTP_200_OK,
            content={"status": projected},
            headers={"cache-control": "no-store"},
        )

    @router.get("/users")
    def list_users(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return egress.plain_json_response(response_class="people",
            status_code=status.HTTP_200_OK,
            content={"users": list(store.list_users())},
        )

    def _in_reach(ctx: AdminContext, records: Iterable[Mapping[str, Any]], id_field: str) -> list[Mapping[str, Any]]:
        """The records of a listing this caller may see: for a setup key those of what it made, else all."""
        if ctx.setup_key is None:
            return list(records)
        made = store.made_by_setup_key(ctx.setup_key)
        return [record for record in records if record.get(id_field) in made]

    def _app_view(ctx: AdminContext, record: Mapping[str, Any]) -> Mapping[str, Any]:
        """A setup key reads nobody's name, its own person's included."""
        return record if ctx.setup_key is None else {**record, "accountable_person": None}

    def _plan_view(ctx: AdminContext, record: Mapping[str, Any]) -> Mapping[str, Any]:
        """``used_by`` names the people and apps on a plan, which a setup key may not read."""
        return record if ctx.setup_key is None else {k: v for k, v in record.items() if k != "used_by"}

    @router.get("/apps")
    def list_apps(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return egress.plain_json_response(response_class="apps",
            status_code=status.HTTP_200_OK,
            content={"apps": [_app_view(ctx, app) for app in _in_reach(ctx, store.list_apps(), "id")]},
        )

    @router.post("/apps")
    async def create_app(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_app",
                "app name is required",
            ).as_response()
        try:
            record = store.create_app(data=body, actor=ctx)
        except PermissionError as exc:
            return _owner_required(exc)
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_app",
                str(exc),
            ).as_response()
        return egress.plain_json_response(response_class="apps",
            status_code=status.HTTP_201_CREATED, content={"app": _app_view(ctx, record)}
        )

    @router.patch("/apps/{app_id}")
    async def update_app(app_id: str, request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        if "name" in body:
            name = body.get("name")
            if not isinstance(name, str) or not name.strip():
                return _RouteError(
                    status.HTTP_400_BAD_REQUEST,
                    "invalid_app",
                    "app name is required",
                ).as_response()
        try:
            record = store.update_app(app_id=app_id, data=body, actor=ctx)
        except ActorOutranked as exc:
            return _app_outranks_you(exc)
        except PermissionError as exc:
            return _owner_required(exc)
        except SessionEnded as exc:
            return _RouteError(status.HTTP_401_UNAUTHORIZED, exc.code, exc.message).as_response()
        except admin_store.NameRejected as exc:
            return _RouteError(exc.status_code, exc.code, str(exc)).as_response()
        except admin_store.HandoverRefused as exc:
            return _RouteError(status.HTTP_409_CONFLICT, "handover_refused", str(exc)).as_response()
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_app",
                str(exc),
            ).as_response()
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "app_not_found",
                f"app {app_id!r} not found",
            ).as_response()
        return egress.plain_json_response(response_class="apps",
            status_code=status.HTTP_200_OK, content={"app": _app_view(ctx, record)}
        )

    @router.delete("/apps/{app_id}")
    def disable_app(app_id: str, request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            record = store.disable_app(app_id=app_id, actor=ctx)
        except PermissionError as exc:
            return _app_outranks_you(exc)
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "app_not_found",
                f"app {app_id!r} not found",
            ).as_response()
        return egress.plain_json_response(response_class="apps",
            status_code=status.HTTP_200_OK, content={"app": record}
        )

    @router.post("/apps/{app_id}/enable")
    def enable_app(app_id: str, request: Request) -> JSONResponse:
        """Re-enable a disabled App.

        DELETE /apps/{id} is a one-way soft-disable. This endpoint is the undo
        — the smallest honest fix that lets the optimistic-disable flow offer a
        toast with an "Undo" action. Idempotent: enabling an already-active app
        is a no-op that returns 200 and the current record.
        """
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            record = store.enable_app(app_id=app_id, actor=ctx)
        except PermissionError as exc:
            return _app_outranks_you(exc)
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "app_not_found",
                f"app {app_id!r} not found",
            ).as_response()
        return egress.plain_json_response(response_class="apps",
            status_code=status.HTTP_200_OK, content={"app": record}
        )

    def _app_not_found(app_id: str) -> JSONResponse:
        return _RouteError(
            status.HTTP_404_NOT_FOUND, "app_not_found", f"app {app_id!r} not found",
        ).as_response()

    @router.get("/apps/{app_id}/signed-names")
    def read_signed_names(app_id: str, request: Request) -> JSONResponse:
        """Whether this service app names the person behind each request, and the programs that can."""
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        record = store.signed_names(app_id=app_id)
        if record is None:
            return _app_not_found(app_id)
        return egress.plain_json_response(response_class="signed_names", status_code=status.HTTP_200_OK, content={"signed_names": record})

    def _change_signed_names(app_id: str, program: str | None, ctx: AdminContext) -> JSONResponse:
        try:
            record = store.set_signed_names(app_id=app_id, program=program, actor=ctx)
        except PermissionError as exc:
            return _owner_required(exc)
        except SessionEnded as exc:
            return _RouteError(status.HTTP_401_UNAUTHORIZED, exc.code, exc.message).as_response()
        except ValueError as exc:
            return _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_signed_names", str(exc)).as_response()
        if record is None:
            return _app_not_found(app_id)
        return egress.plain_json_response(response_class="signed_names", status_code=status.HTTP_200_OK, content={"signed_names": record},
                                          headers={"Cache-Control": "no-store"})

    @router.put("/apps/{app_id}/signed-names")
    async def turn_on_signed_names(app_id: str, request: Request) -> JSONResponse:
        """Let this service app name the person behind each request, so what they make is in their own Library. The
        answer's ``settings`` hold a new secret to copy into the app. They are shown this once."""
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        return await asyncio.to_thread(_change_signed_names, app_id, str(body.get("program") or ""), ctx)

    @router.delete("/apps/{app_id}/signed-names")
    def turn_off_signed_names(app_id: str, request: Request) -> JSONResponse:
        """Stop this service app from naming people. What it already put in Libraries stays there."""
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return _change_signed_names(app_id, None, ctx)

    @router.get("/apps/{app_id}/trusted-addresses")
    def list_trusted_addresses(app_id: str, request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        entries = store.list_trusted_addresses(app_id=app_id)
        if entries is None:
            return _app_not_found(app_id)
        return egress.plain_json_response(response_class="trusted_addresses", status_code=status.HTTP_200_OK, content={"trusted_addresses": entries})

    @router.post("/apps/{app_id}/trusted-addresses")
    async def add_trusted_address(app_id: str, request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        try:  # Trusting an address lets a device in with no key, so only the App's accountable person may.
            record = store.add_trusted_address(app_id=app_id, data=body, actor=ctx)
        except NotYourApp as exc:
            return _not_your_app(exc)
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_trusted_address", str(exc),
            ).as_response()
        if record is None:
            return _app_not_found(app_id)
        return egress.plain_json_response(response_class="trusted_addresses", status_code=status.HTTP_201_CREATED, content={"trusted_address": record})

    @router.delete("/apps/{app_id}/trusted-addresses/{entry_id}")
    def delete_trusted_address(app_id: str, entry_id: str, request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            record = store.delete_trusted_address(app_id=app_id, entry_id=entry_id, actor=ctx)
        except PermissionError as exc:
            return _app_outranks_you(exc)
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND, "trusted_address_not_found", "That trusted address was not found.",
            ).as_response()
        return egress.plain_json_response(response_class="trusted_addresses", status_code=status.HTTP_200_OK, content={"trusted_address": record})

    @router.get("/access-plans")
    def list_access_plans(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return egress.plain_json_response(response_class="access_plans",
            status_code=status.HTTP_200_OK,
            content={"access_plans": [_plan_view(ctx, plan) for plan in _in_reach(ctx, store.list_access_plans(), "id")]},
        )

    @router.get("/access-plans/editor")
    def access_plan_editor(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            contract = admin_catalog.access_plan_editor_contract(
                store.get_service_registry(),
                tuple(extra_provider_choices()) if extra_provider_choices else (),
                snapshot=getattr(request.state, "registry_snapshot", None),
            )
        except Exception:  # A failed projection must never look like no choices.
            return egress.plain_json_response(response_class="error",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "error": {
                        "code": "access_plan_editor_unavailable",
                        "message": "Access plan choices could not be read.",
                    }
                },
            )
        return egress.plain_json_response(response_class="access_plan_choices", status_code=status.HTTP_200_OK, content=contract)

    def _plan_write_error(exc: ValueError) -> JSONResponse:
        msg = str(exc)
        if "already in use" in msg:
            return _RouteError(status.HTTP_409_CONFLICT, "access_plan_name_conflict", msg).as_response()
        return _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_access_plan", msg).as_response()

    def _owner_only(
        ctx: AdminContext, message: str = "Only the owner can change access plans.",
    ) -> JSONResponse | None:
        """Plans bound what every person may do, so only the owner writes them."""
        if "owner" in ctx.roles:
            return None
        return _RouteError(status.HTTP_403_FORBIDDEN, "owner_required", message).as_response()

    @router.post("/access-plans")
    async def create_access_plan(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        if (denied := _owner_only(ctx)) is not None:
            return denied
        try:
            body = await _read_json_body(request)
            record = store.create_access_plan(data=body, actor=ctx)
        except _RouteError as exc:
            return exc.as_response()
        except ValueError as exc:
            return _plan_write_error(exc)
        return egress.plain_json_response(response_class="access_plans",
            status_code=status.HTTP_201_CREATED, content={"access_plan": record}
        )

    @router.get("/access-plans/{plan_id}")
    def get_access_plan(plan_id: str, request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        record = store.get_access_plan(plan_id)
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND, "access_plan_not_found", "Access plan not found.",
            ).as_response()
        return egress.plain_json_response(response_class="access_plans", status_code=status.HTTP_200_OK, content={"access_plan": record})

    @router.put("/access-plans/{plan_id}")
    async def update_access_plan(plan_id: str, request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        if (denied := _owner_only(ctx)) is not None:
            return denied
        try:
            body = await _read_json_body(request)
            record = store.update_access_plan(plan_id=plan_id, data=body, actor=ctx)
        except _RouteError as exc:
            return exc.as_response()
        except ValueError as exc:
            return _plan_write_error(exc)
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND, "access_plan_not_found", "Access plan not found.",
            ).as_response()
        return egress.plain_json_response(response_class="access_plans", status_code=status.HTTP_200_OK, content={"access_plan": record})

    @router.delete("/access-plans/{plan_id}")
    def delete_access_plan(plan_id: str, request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if (denied := _owner_only(ctx)) is not None:
            return denied
        try:
            record = store.delete_access_plan(plan_id=plan_id, actor=ctx)
        except ValueError as exc:
            return _RouteError(status.HTTP_409_CONFLICT, "access_plan_in_use", str(exc)).as_response()
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND, "access_plan_not_found", "Access plan not found.",
            ).as_response()
        return egress.plain_json_response(response_class="access_plans", status_code=status.HTTP_200_OK, content={"access_plan": record})

    @router.post("/apps/{app_id}/keys")
    async def create_key(app_id: str, request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        if store.get_app(app_id) is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "app_not_found",
                f"app {app_id!r} not found",
            ).as_response()
        try:
            record = store.create_credential(app_id=app_id, data=body, actor=ctx)
        except NotYourApp as exc:
            return _not_your_app(exc)
        except PermissionError as exc:
            return _owner_required(exc)
        except SessionEnded as exc:
            return _RouteError(status.HTTP_401_UNAUTHORIZED, exc.code, exc.message).as_response()
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_credential",
                str(exc),
            ).as_response()
        # The store is allowed (and expected) to return a one-time ``api_key``
        # here. List/read endpoints scrub it.
        return egress.plain_json_response(response_class="credentials",
            status_code=status.HTTP_201_CREATED, content={"credential": record}
        )

    @router.patch("/apps/{app_id}/keys/{credential_id}")
    async def rename_key(app_id: str, credential_id: str, request: Request) -> JSONResponse:
        """Give an App's key a new label. The key itself stays; this is not a credential change."""
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        if store.get_app(app_id) is None:
            return _app_not_found(app_id)
        try:
            record = store.rename_credential(app_id=app_id, credential_id=credential_id, data=body, actor=ctx)
        except ActorOutranked as exc:
            return _app_outranks_you(exc)
        except SessionEnded as exc:
            return _RouteError(status.HTTP_401_UNAUTHORIZED, exc.code, exc.message).as_response()
        except admin_store.NameRejected as exc:
            return _RouteError(exc.status_code, exc.code, str(exc)).as_response()
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND, "credential_not_found",
                f"key {credential_id!r} not found on app {app_id!r}",
            ).as_response()
        return egress.plain_json_response(response_class="credentials",
            status_code=status.HTTP_200_OK, content={"credential": _scrub_credential(record)})

    @router.post("/admin-keys")
    async def create_admin_key(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_admin_key",
                "admin automation key name is required",
            ).as_response()
        role = str(body.get("role") or "admin").strip()
        if role not in {"admin", "owner"}:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_admin_key",
                "role must be one of: admin, owner",
            ).as_response()
        if role == "owner" and "owner" not in set(ctx.roles):
            return _RouteError(
                status.HTTP_403_FORBIDDEN,
                "admin_role_forbidden",
                "owner role required to mint owner keys",
            ).as_response()
        if ctx.key_access is not None:
            return _RouteError(
                status.HTTP_403_FORBIDDEN,
                "key_cannot_make_keys",
                "A management key cannot make an admin key; make it from a signed-in browser.",
            ).as_response()
        try:
            record = store.create_admin_automation_key(
                data={**body, "role": role}, actor=ctx
            )
        except SessionEnded as exc:
            return _RouteError(status.HTTP_401_UNAUTHORIZED, exc.code, exc.message).as_response()
        except PermissionError as exc:
            return _RouteError(
                status.HTTP_403_FORBIDDEN, "admin_role_forbidden", str(exc)
            ).as_response()
        except AdminKeyNameTaken as exc:
            return _RouteError(
                status.HTTP_409_CONFLICT, "admin_key_name_taken", str(exc)
            ).as_response()
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_admin_key",
                str(exc),
            ).as_response()
        return egress.plain_json_response(response_class="credentials",
            status_code=status.HTTP_201_CREATED, content={"credential": record}
        )

    @router.get("/credentials")
    def list_credentials(request: Request) -> JSONResponse:
        """Flat list of every credential (app keys + admin automation keys).

        Records are scrubbed of key material. Clients group by ``app_id`` /
        ``subject_kind`` to render per-app key rows and active-key counts.
        """
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return egress.plain_json_response(response_class="credentials",
            status_code=status.HTTP_200_OK,
            content={
                "credentials": _scrub_credentials(_in_reach(ctx, store.list_credentials(), "app_id"))
            },
        )

    @router.delete("/credentials/{credential_id}")
    def delete_credential(
        credential_id: str, request: Request
    ) -> JSONResponse:
        """DELETE alias for POST …/revoke — idiomatic REST revocation."""
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            record = store.revoke_credential(
                credential_id=credential_id, actor=ctx
            )
        except PermissionError as exc:
            return _RouteError(
                status.HTTP_403_FORBIDDEN, "credential_outranks_you", str(exc),
            ).as_response()
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "credential_not_found",
                f"credential {credential_id!r} not found",
            ).as_response()
        return egress.plain_json_response(response_class="credentials",
            status_code=status.HTTP_200_OK,
            content={"credential": _scrub_credential(record)},
        )

    @router.post("/credentials/{credential_id}/revoke")
    def revoke_credential(
        credential_id: str, request: Request
    ) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            record = store.revoke_credential(
                credential_id=credential_id, actor=ctx
            )
        except PermissionError as exc:
            return _RouteError(
                status.HTTP_403_FORBIDDEN, "credential_outranks_you", str(exc),
            ).as_response()
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "credential_not_found",
                f"credential {credential_id!r} not found",
            ).as_response()
        return egress.plain_json_response(response_class="credentials",
            status_code=status.HTTP_200_OK,
            content={"credential": _scrub_credential(record)},
        )

    @router.get("/operator/overrides")
    def list_operator_overrides(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return egress.projected_response(
            status_code=status.HTTP_200_OK,
            content={"overrides": store.operator_overrides()},
        )

    @router.put("/operator/service-availability")
    async def update_service_availability_overrides(
        request: Request,
    ) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
            overrides = _validate_service_availability_overrides(body)
            current = store.operator_overrides().get("service_availability", {})
            merged = dict(current) if isinstance(current, Mapping) else {}
            for service_id, override in overrides.items():
                clears_default = (
                    override.get("state") == "available"
                    and override.get("reason") is None
                    and override.get("retry_after_seconds") is None
                )
                if clears_default:
                    merged.pop(service_id, None)
                else:
                    merged[service_id] = override
            # A precondition is optional here: a caller that sends If-Match names the revision of the
            # `service_availability` config section it read, and a section that moved since refuses the write.
            sent = request.headers.get("if-match")
            record = store.update_service_availability_overrides(
                data=merged,
                actor=ctx,
                expected_revision=sent.strip().strip('"') if sent and sent.strip() else None,
            )
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.ConfigRevisionMismatch:
            return settings_conflict(412)
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                str(exc),
            ).as_response()
        return egress.plain_json_response(response_class="overrides",
            status_code=status.HTTP_200_OK,
            content={"service_availability": record},
        )

    @router.get("/operator/service-registry")
    def get_service_registry(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        response = egress.projected_response(
            status_code=status.HTTP_200_OK,
            content={
                "service_registry": store.get_service_registry(),
                # Stored records that do not validate: left out of the registry above, kept in the store.
                "excluded": [projection_types.excluded_view(item.section, item.id, item.error, item.record)
                             for item in _stored_exclusions(store)],
                "workflow_overrides": service_registry.workflow_overrides(store.get_service_registry()),
            },
        )
        if hasattr(store, "path"):
            record = admin_store.get_service_registry_with_generation(path=store.path)
            if record:
                response.headers["ETag"] = f'"os-{record["operator_settings_generation"]}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    def _registry_match(request: Request) -> int:
        """Parse the one global registry precondition, ``If-Match: \"os-N\"``."""
        raw = request.headers.get("if-match", "")
        if not raw.startswith('"os-') or not raw.endswith('"'):
            raise _RouteError(
                status.HTTP_412_PRECONDITION_FAILED,
                "generation_mismatch",
                'If-Match: "os-N" is required',
            )
        generation_text = raw[4:-1]
        if not generation_text.isascii() or not generation_text.isdecimal():
            raise _RouteError(
                status.HTTP_412_PRECONDITION_FAILED,
                "generation_mismatch",
                'If-Match: "os-N" is required',
            )
        return int(generation_text)

    def _optional_registry_match(request: Request) -> int | None:
        """The If-Match precondition when the client sends one; a request without it is not refused."""
        return _registry_match(request) if "if-match" in request.headers else None

    def _registry_response(
        record: Mapping[str, Any], *, response_status: int = status.HTTP_200_OK, extra: Mapping[str, Any] | None = None,
    ) -> JSONResponse:
        response = egress.projected_response(
            status_code=response_status,
            content={
                "service_registry": record["value"],
                "excluded": [projection_types.excluded_view(item.section, item.id, item.error, item.record)
                             for item in record.get("excluded") or ()],
                "workflow_overrides": service_registry.workflow_overrides(record["value"]),
                **(extra or {}),
            },
        )
        response.headers.update(
            {
                "ETag": f'"os-{record["operator_settings_generation"]}"',
                "Cache-Control": "no-store",
            }
        )
        return response

    def _registry_conflict_response() -> JSONResponse:
        return _RouteError(
            status.HTTP_412_PRECONDITION_FAILED,
            "generation_mismatch",
            "service registry changed; refresh and retry",
        ).as_response()

    @router.get("/operator/model-routes")
    @router.put("/operator/model-routes")
    async def edit_model_routes(request: Request) -> JSONResponse:
        ctx = await asyncio.to_thread(_guard, request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if "owner" not in ctx.roles:
            return _RouteError(403, "owner_required", "Only the owner can manage routes.").as_response()
        from gateway import model_route_editor, secret_store, subscription_store, registry_snapshot
        try:
            body = await _read_json_body(request) if request.method == "PUT" else dict(request.query_params)
            anchor = (body.get("service_id"), body.get("model_id"))
            if not all(isinstance(value, str) and value for value in anchor):
                raise ValueError("Choose a model from the catalog.")
            with secret_store.provider_mutation_lock(store.path):
                document, generation = store.get_service_registry_snapshot()
                snapshot = getattr(request.state, "registry_snapshot", None)
                if snapshot is None or snapshot.revision != generation:
                    return _RouteError(409, "catalog_changed", "Reload the model catalog before editing routes.").as_response()
                services = snapshot.services
                discoveries = subscription_store.cached_model_discovery(subscription_store.store_path(store.path))
                if request.method == "PUT":
                    expected = _registry_match(request)
                    if expected != generation:
                        return _registry_conflict_response()
                    raw = body.get("targets")
                    if not isinstance(raw, list) or any(not isinstance(row, dict) or set(row) != {"service_id", "model_id"}
                            or not all(isinstance(v, str) and v for v in row.values()) for row in raw):
                        raise ValueError("Choose routes from the catalog.")
                    targets = [(row["service_id"], row["model_id"]) for row in raw]
                    candidate = model_route_editor.draft(document, services, anchor, targets, discoveries=discoveries)
                    candidate = _validate_service_registry(candidate, before=document)
                    record = store.update_service_registry(data=candidate, actor=ctx, expected_generation=expected)
                    generation = record["operator_settings_generation"]
                    # The store has validated and hot-reloaded the whole registry before returning.
                    services = registry_snapshot.with_connection_models(candidate["services"], discoveries)
                shown = model_route_editor.view(services, anchor, generation, discoveries=discoveries)
            return egress.projected_response({"route_editor": shown}, headers={"ETag": f'"os-{generation}"', "Cache-Control": "no-store"})
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except ValueError:
            return _RouteError(400, "invalid_model_routes", "The selected routes cannot be saved. Reload the catalog and choose available leaf targets.").as_response()

    @router.put("/operator/service-registry")
    async def update_service_registry(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        body: Any = None
        try:
            expected_generation = _registry_match(request)
            body = await _read_json_body(request)
            # A carrier that holds secret entries comes back exactly as the read showed it, or is left out; the
            # store keeps it (decision D27). Inline input becomes new entries, which only the owner may add.
            before = store.get_service_registry()
            registry = _validate_service_registry(body, before=before)
            record = store.update_service_registry(
                data=registry,
                actor=ctx,
                expected_generation=expected_generation,
            )
        except _RouteError as exc:
            return exc.as_response()
        except engine_check.DraftError as exc:
            return engine_admin.EngineRouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_engine",
                projection.scrub_text(str(exc), record_carriers.request_secret_texts(body)), field=exc.field
            ).as_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except service_registry.BundledWorkflowId as exc:
            return egress.error_with_projection(
                status.HTTP_409_CONFLICT, "id_is_bundled", str(exc), {"bundled_workflow": exc.bundled})
        except service_registry.NameClash as exc:
            return _name_clash_response(exc)
        except ValueError as exc:
            # No check is known to quote a value it refuses, but none may: the message leaves without the body's secrets.
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_service_registry",
                projection.scrub_text(str(exc), record_carriers.request_secret_texts(body)),
            ).as_response()
        return _registry_response(record)

    def _excluded_error(exc: ValueError, body: Any = None) -> JSONResponse:
        message = projection.scrub_text(str(exc), record_carriers.request_secret_texts(body))
        if "not found" in message:
            return _RouteError(status.HTTP_404_NOT_FOUND, "record_not_found", message).as_response()
        return _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_service_registry", message).as_response()

    def _excluded_section(section: str) -> str:
        if section not in dict(service_registry._SECTIONS):
            raise _RouteError(status.HTTP_404_NOT_FOUND, "record_not_found", f"there is no registry section {section!r}")
        return section

    @router.put("/operator/service-registry/excluded/{section}/{record_id}")
    async def fix_excluded_record(section: str, record_id: str, request: Request) -> JSONResponse:
        """Save an edited copy of a record the registry leaves out. Its secret entries come back as read or are left out."""
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        body: Any = None
        try:
            section = _excluded_section(section)
            expected_generation = _registry_match(request)
            body = await _read_json_body(request)
            if "record" not in body:
                raise _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_service_registry", "the body must hold the edited record as `record`")
            record = await asyncio.to_thread(
                store.replace_excluded_record, section=section, record_id=record_id, record=body["record"],
                actor=ctx, expected_generation=expected_generation)
        except _RouteError as exc:
            return exc.as_response()
        except engine_check.DraftError as exc:
            return engine_admin.EngineRouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_engine",
                projection.scrub_text(str(exc), record_carriers.request_secret_texts(body)), field=exc.field
            ).as_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except service_registry.BundledWorkflowId as exc:
            return egress.error_with_projection(
                status.HTTP_409_CONFLICT, "id_is_bundled", str(exc), {"bundled_workflow": exc.bundled})
        except ValueError as exc:
            return _excluded_error(exc, body)
        return _registry_response(record)

    @router.delete("/operator/service-registry/excluded/{section}/{record_id}")
    async def remove_excluded_record(section: str, record_id: str, request: Request) -> JSONResponse:
        """Drop a record the registry leaves out."""
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            section = _excluded_section(section)
            record = await asyncio.to_thread(
                store.remove_excluded_record, section=section, record_id=record_id, actor=ctx,
                expected_generation=_registry_match(request))
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _excluded_error(exc)
        return _registry_response(record)

    def _service_op_error(exc: ValueError, body: Any = None) -> JSONResponse:
        """Map a registry-op ValueError to the right operator-facing status.

        The text is cleaned of the secret parts of the form that caused it (an address with user info, a header value).
        """
        msg = projection.scrub_text(str(exc)[:600], _body_secret_texts(body))
        if isinstance(exc, ServiceLeftOut):
            code, http = "service_left_out", status.HTTP_409_CONFLICT
        elif "not found" in msg:
            code, http = "service_not_found", status.HTTP_404_NOT_FOUND
        elif "already exists" in msg:
            code, http = "service_conflict", status.HTTP_409_CONFLICT
        elif "not editable" in msg or "provisioned" in msg or "managed substrate" in msg:
            code, http = "service_not_editable", status.HTTP_403_FORBIDDEN
        else:
            code, http = "invalid_service", status.HTTP_400_BAD_REQUEST
        return _RouteError(http, code, msg).as_response()

    @router.post("/operator/services")
    async def add_service(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        body: Any = None
        try:
            expected_generation = _registry_match(request)
            body = await _read_json_body(request)
            if "definition" in body:
                # Add engine: the server re-runs the check and enforces the gate.
                record = await engine_service.create(ctx, body, expected_generation=expected_generation)
                return _registry_response(record, response_status=status.HTTP_201_CREATED,
                                          extra={"service_id": record["service_id"]})
            else:
                form = _validate_service_form(body)
                record = store.add_service(
                    data=form,
                    actor=ctx,
                    expected_generation=expected_generation,
                )
        except _RouteError as exc:
            return exc.as_response()
        except engine_admin.EngineRouteError as exc:
            return exc.as_response()
        except engine_check.DraftError as exc:
            return engine_admin.EngineRouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_engine", str(exc), field=exc.field
            ).as_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _service_op_error(exc, body)
        return _registry_response(record, response_status=status.HTTP_201_CREATED)

    @router.patch("/operator/services/{service_id}")
    async def update_service(service_id: str, request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        body: Any = None
        try:
            expected_generation = _registry_match(request)
            body = await _read_json_body(request)
            if "definition" in body or "values" in body or engine_service.edits_declared_offerings(service_id, body):
                # The engine page: an edit that changes the connection re-runs the check.
                record = await engine_service.update(ctx, service_id, body, expected_generation=expected_generation)
            else:
                # Endpoint is only required for full edits; metadata-only edits (name,
                # enabled, note — the only fields allowed for managed-substrate rows)
                # may omit host/url.
                has_host = bool(str(body.get("host") or "").strip())
                has_url = bool(str(body.get("base_url") or "").strip())
                require_endpoint = has_host or has_url
                form = _validate_service_form(body, require_endpoint=require_endpoint, require_name=False)
                record = store.update_service(
                    service_id=service_id,
                    data=form,
                    actor=ctx,
                    expected_generation=expected_generation,
                )
        except _RouteError as exc:
            return exc.as_response()
        except engine_admin.EngineRouteError as exc:
            return exc.as_response()
        except engine_check.DraftError as exc:
            return engine_admin.EngineRouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_engine", str(exc), field=exc.field
            ).as_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _service_op_error(exc, body)
        return _registry_response(record)

    @router.delete("/operator/services/{service_id}")
    def remove_service(service_id: str, request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            record = store.remove_service(
                service_id=service_id,
                actor=ctx,
                expected_generation=_registry_match(request),
            )
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _service_op_error(exc)
        return _registry_response(record)

    @router.post("/operator/services/{service_id}/secret-entries")
    async def change_secret_entries(service_id: str, request: Request) -> JSONResponse:
        """Change the secret entries of a service by explicit commands (retain, replace, clear, add, rename, set).

        The response is the registry as ``GET /operator/service-registry`` answers it: a secret shows as a
        configured entry with its id, never as a value. See ``gateway/secret_commands.py`` for the commands.
        """
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            expected_generation = _registry_match(request)
            commands = secret_commands.parse_commands(await _read_json_body(request))
            record = await asyncio.to_thread(
                store.apply_secret_commands, service_id=service_id, commands=commands, actor=ctx,
                expected_generation=expected_generation)
        except _RouteError as exc:
            return exc.as_response()
        except secret_commands.CommandError as exc:
            return _RouteError(status.HTTP_400_BAD_REQUEST, exc.code, exc.message).as_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _service_op_error(exc)
        return _registry_response(record)

    @router.post("/operator/services/{service_id}/enabled")
    async def set_service_enabled(service_id: str, request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            expected_generation = _registry_match(request)
            body = await _read_json_body(request)
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                raise _RouteError(400, "invalid_service_enabled", "enabled must be a boolean")
            record = store.set_service_enabled(
                service_id=service_id,
                enabled=enabled,
                actor=ctx,
                expected_generation=expected_generation,
            )
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _service_op_error(exc)
        return _registry_response(record)

    @router.post("/operator/services/test")
    async def test_service_connection(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        if service_probe is None:
            return _RouteError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "probe_unavailable",
                "connection testing is not available in this process",
            ).as_response()
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        # Accept the live form draft (base_url or host/port) without persisting.
        raw = service_registry.service_form_to_raw({**body, "name": body.get("name") or "probe"})
        host = str(raw.get("host") or "").strip()
        if not host:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_service", "a host or base URL is required"
            ).as_response()
        port = raw.get("port")
        path = str(raw.get("health_endpoint") or (str(raw.get("base_path") or "/v1").rstrip("/") + "/models"))
        result = await service_probe(host, port, path)
        return egress.plain_json_response(response_class="probe", status_code=status.HTTP_200_OK, content={"probe": scrub_probe_result(result)})

    @router.post("/operator/services/detect-models")
    async def detect_service_models(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        if service_probe is None:
            return _RouteError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "probe_unavailable",
                "model detection is not available in this process",
            ).as_response()
        try:
            body = await _read_json_body(request)
        except _RouteError as exc:
            return exc.as_response()
        raw = service_registry.service_form_to_raw({**body, "name": body.get("name") or "probe"})
        host = str(raw.get("host") or "").strip()
        if not host:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_service", "a host or base URL is required"
            ).as_response()
        port = raw.get("port")
        base = str(raw.get("base_path") or "/v1").rstrip("/")
        models_path = base + "/models"
        try:
            result = scrub_probe_result(await service_probe(host, port, models_path))
            if not result.get("ok"):
                return egress.plain_json_response(response_class="probe",
                    status_code=status.HTTP_200_OK,
                    content={
                        "detected": {
                            "models": [],
                            "ok": False,
                            "error": result.get("error") or f"HTTP {result.get('status')}",
                        }
                    },
                )
            resp_body = result.get("body")
            models: list[str] = []
            if isinstance(resp_body, dict):
                data = resp_body.get("data") or resp_body.get("models") or []
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            mid = item.get("id")
                            if isinstance(mid, str):
                                models.append(mid)
                        elif isinstance(item, str):
                            models.append(item)
            elif isinstance(resp_body, list):
                for item in resp_body:
                    if isinstance(item, dict):
                        mid = item.get("id")
                        if isinstance(mid, str):
                            models.append(mid)
                    elif isinstance(item, str):
                        models.append(item)
            return egress.plain_json_response(response_class="probe",
                status_code=status.HTTP_200_OK,
                content={"detected": {"models": models, "ok": True, "error": ""}},
            )
        except Exception as exc:  # noqa: BLE001
            return egress.plain_json_response(response_class="probe",
                status_code=status.HTTP_200_OK,
                content={
                    "detected": {
                        "models": [],
                        "ok": False,
                        # By its class only: the text of an exception may quote an address or a header it was given.
                        "error": f"The model list could not be read ({type(exc).__name__}).",
                    }
                },
            )

    @router.get("/operator/litellm-config")
    def get_litellm_config(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        registry = store.get_service_registry()
        compiled = compile_litellm_substrate_config(
            (registry.get("services") or {}),
        )
        return egress.projected_response(
            status_code=status.HTTP_200_OK,
            content={"litellm_config": compiled},
        )

    # -- LiteLLM virtual-key admin ------------------------------------------
    # The "LiteLLM owns LLM runtime keys" split: the gateway owns durable App
    # keys / access plans; LiteLLM mints and meters the *virtual execution
    # keys* used for commodity LLM calls. These routes are the operator surface
    # over the sidecar's /key/* API, via the injected ``litellm_key_client``.

    def _key_client_or_unavailable() -> "LiteLLMKeyClient | JSONResponse":
        if litellm_key_client is None or not getattr(
            litellm_key_client, "enabled", False
        ):
            return _RouteError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "litellm_unconfigured",
                "LiteLLM virtual-key management is unavailable: the LiteLLM "
                "execution substrate is not configured in this gateway.",
            ).as_response()
        return litellm_key_client

    @router.get("/operator/litellm/keys")
    async def list_litellm_keys(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        client = await asyncio.to_thread(_key_client_or_unavailable)
        if isinstance(client, JSONResponse):
            return client
        try:
            keys = await client.list_keys()
        except LiteLLMAdminError as exc:
            return _litellm_admin_error(exc)
        return egress.plain_json_response(response_class="keys",
            status_code=status.HTTP_200_OK,
            content={"keys": [_redact_litellm_key(k) for k in keys]},
        )

    @router.post("/operator/litellm/keys")
    async def create_litellm_key(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        # A virtual key spends the owner's provider money; an administrator may not.
        if (denied := _owner_only(ctx, "Only the owner can create provider keys.")) is not None:
            return denied
        client = await asyncio.to_thread(_key_client_or_unavailable)
        if isinstance(client, JSONResponse):
            return client
        try:
            body = await _read_json_body(request)
            known = (
                known_model_names_getter()
                if known_model_names_getter is not None
                else None
            )
            spec = _validate_litellm_key_form(body, known_models=known)
            created = await client.generate_key(spec)
        except _RouteError as exc:
            return exc.as_response()
        except LiteLLMAdminError as exc:
            return _litellm_admin_error(exc)
        # The secret ``key`` is returned exactly once (reveal-once); the panel
        # shows it to the operator and never persists it.
        return egress.plain_json_response(response_class="keys",
            status_code=status.HTTP_201_CREATED,
            content={"key": created},
        )

    @router.post("/operator/litellm/keys/delete")
    async def delete_litellm_keys(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        # Deleting a virtual key can cut off the owner's own Apps.
        if (denied := _owner_only(ctx, "Only the owner can delete provider keys.")) is not None:
            return denied
        client = await asyncio.to_thread(_key_client_or_unavailable)
        if isinstance(client, JSONResponse):
            return client
        try:
            body = await _read_json_body(request)
            keys, aliases = _validate_litellm_key_delete(body)
            result = await client.delete_keys(keys=keys, key_aliases=aliases)
        except _RouteError as exc:
            return exc.as_response()
        except LiteLLMAdminError as exc:
            return _litellm_admin_error(exc)
        return egress.plain_json_response(response_class="keys",
            status_code=status.HTTP_200_OK,
            content={"deleted": result},
        )

    def _extension_package_response(result: Mapping[str, Any]) -> JSONResponse:
        """Answer a package change: enable and remove share this one answer, so the projection is switched in one place.

        The whole result goes through the projection, not only the registry: the package index and the package carry
        source URLs (public form, credentials as entries), the review appears on enable, and ``affected_records`` is
        listed. The ETag from the registry generation and ``Cache-Control: no-store`` are headers of the response, not
        of the projected tree.
        """
        headers = {"Cache-Control": "no-store"}
        generation = result.get("operator_settings_generation")
        if generation is not None:
            headers["ETag"] = f'"os-{generation}"'
        return egress.projected_response(result, status_code=status.HTTP_200_OK, headers=headers)

    @router.get("/extensions")
    def list_extension_packages(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return egress.projected_response(
            status_code=status.HTTP_200_OK,
            content={"extension_packages": store.get_extension_package_index()},
        )

    @router.post("/extensions/validate")
    async def validate_extension_package(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
            validated = _validate_extension_package_source(body)
            review = store.validate_extension_package_source(
                source=validated["source"],
                actor=ctx,
            )
        except _RouteError as exc:
            return exc.as_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except ValueError as exc:
            return _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_extension_package_source", str(exc)).as_response()
        return egress.projected_response(
            status_code=status.HTTP_200_OK,
            content={"review": review},
        )

    @router.post("/extensions/enable")
    async def enable_extension_package(request: Request) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            expected_generation = _registry_match(request)
            body = await _read_json_body(request)
            validated = _validate_extension_package_source(body)
            source = dict(validated["source"])
            reviewed = body.get("review") if isinstance(body, Mapping) else None
            resolved_source = (
                reviewed.get("resolved_source")
                if isinstance(reviewed, Mapping)
                else body.get("resolved_source")
            )
            if isinstance(resolved_source, Mapping):
                resolved_ref = resolved_source.get("resolved_ref")
                if resolved_ref:
                    source["resolved_ref"] = str(resolved_ref)
            result = store.enable_extension_package(
                source=source,
                actor=ctx,
                expected_generation=expected_generation,
            )
            review = result.get("review") if isinstance(result, Mapping) else None
            if isinstance(review, Mapping) and not review.get("ok"):
                return _RouteError(
                    status.HTTP_400_BAD_REQUEST,
                    "invalid_extension_package",
                    "; ".join(str(item) for item in review.get("errors") or [])
                    or "invalid extension package",
                ).as_response()
        except _RouteError as exc:
            return exc.as_response()
        except engine_check.DraftError as exc:
            return engine_admin.EngineRouteError(
                status.HTTP_400_BAD_REQUEST, "invalid_engine", str(exc), field=exc.field
            ).as_response()
        except service_registry.ServiceRegistryConflict as exc:
            return _RouteError(
                status.HTTP_409_CONFLICT,
                "extension_package_conflict",
                str(exc),
            ).as_response()
        except PermissionError as exc:
            return _owner_required(exc)
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_extension_package",
                str(exc),
            ).as_response()
        return _extension_package_response(result)

    @router.delete("/extensions/{package_id}")
    async def remove_extension_package(
        request: Request,
        package_id: str,
        mode: Literal["remove", "disable"] = "remove",
    ) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            result = store.remove_extension_package(
                package_id=package_id, actor=ctx, mode=mode,
                expected_generation=_optional_registry_match(request),
            )
        except _RouteError as exc:
            return exc.as_response()
        except extension_packages.PackageInUse as exc:
            return _RouteError(
                status.HTTP_409_CONFLICT,
                "extension_package_referenced",
                str(exc),
            ).as_response()
        except admin_store.OperatorSettingsGenerationConflict:
            return _registry_conflict_response()
        except ValueError as exc:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "extension_package_not_found",
                str(exc),
            ).as_response()
        return _extension_package_response(result)

    def settings_revision(request: Request) -> str:
        revision = request.headers.get("if-match")
        if not revision:
            raise _RouteError(428, "settings_revision_required", "Reload settings and supply the current revision in If-Match.")
        return revision.strip('"')

    def settings_conflict(status_code: int = 409) -> JSONResponse:
        return _RouteError(status_code, "settings_conflict", "Settings changed elsewhere; reload to see the latest").as_response()

    @router.get("/operator/host-commands")
    def get_host_commands(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        record = admin_store.get_operator_setting("allow_host_commands", path=store.path)
        response = egress.plain_json_response({
            "enabled": bool(record and record["value"].get("enabled") is True),
            "revision": admin_store.operator_setting_revision(record),
            "label": "Allow Azizam to run commands on this computer",
        }, response_class="switch")
        response.headers["ETag"] = f'"{admin_store.operator_setting_revision(record)}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.put("/operator/host-commands")
    async def update_host_commands(request: Request) -> JSONResponse:
        ctx = await asyncio.to_thread(_guard, request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if "owner" not in ctx.roles:
            return _RouteError(403, "owner_required", "Only the owner can change command execution.").as_response()
        try:
            body = await _read_json_body(request)
            if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                raise _RouteError(400, "invalid_host_commands", "enabled must be a boolean")
            record = admin_store.put_operator_setting_with_audit(
                "allow_host_commands", {"enabled": body["enabled"]},
                updated_by=ctx.subject,
                audit_action="operator.host_commands.update",
                audit_actor_kind=ctx.actor_kind,
                audit_actor_id=ctx.audit_actor_id,
                audit_actor_label=ctx.actor_label,
                audit_target_kind="operator_setting",
                audit_target_id="allow_host_commands",
                audit_metadata={"enabled": body["enabled"]},
                expected_revision=settings_revision(request),
                path=store.path,
            )
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.SettingsConflictError:
            return settings_conflict()
        result = {
            "enabled": record["value"]["enabled"],
            "revision": admin_store.operator_setting_revision(record),
        }
        if not result["enabled"]:
            result["running_processes"] = "unchanged"
            result["note"] = ("New starts are blocked. Processes Azizam already runs keep running "
                              "until they are stopped or the gateway restarts.")
        response = egress.plain_json_response(result, response_class="switch")
        response.headers["ETag"] = f'"{admin_store.operator_setting_revision(record)}"'
        return response

    @router.get("/operator/engine-folders")
    def get_engine_folders(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if "owner" not in ctx.roles:
            return _RouteError(403, "owner_required", "Only the owner can read the folders engines run from.").as_response()
        record = admin_store.get_operator_setting(process_template.SETTING, path=store.path)
        response = egress.plain_json_response({
            "folders": list(((record or {}).get("value") or {}).get("folders") or []),
            "revision": admin_store.operator_setting_revision(record),
        }, response_class="engine_run_folders")
        response.headers["ETag"] = f'"{admin_store.operator_setting_revision(record)}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.put("/operator/engine-folders")
    async def update_engine_folders(request: Request) -> JSONResponse:
        # Each folder is stored as its real path; the root is never allowed. Azizam checks the list when an engine is
        # saved: removing a folder stops new engines from it, while an engine already saved keeps its command until it
        # is removed or running commands on this computer is off.
        ctx = await asyncio.to_thread(_guard, request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if "owner" not in ctx.roles:
            return _RouteError(403, "owner_required", "Only the owner can change the folders engines run from.").as_response()
        try:
            body = await _read_json_body(request)
            if set(body) != {"folders"} or not isinstance(body["folders"], list):
                raise _RouteError(400, "invalid_engine_folders", "folders must be a list of full folder paths")
            folders = process_template.clean_folders(body["folders"])
            record = admin_store.put_operator_setting_with_audit(
                process_template.SETTING, {"folders": folders},
                updated_by=ctx.subject,
                audit_action="operator.engine_folders.update",
                audit_actor_kind=ctx.actor_kind,
                audit_actor_id=ctx.audit_actor_id,
                audit_actor_label=ctx.actor_label,
                audit_target_kind="operator_setting",
                audit_target_id=process_template.SETTING,
                audit_metadata={"count": len(folders), "folders": folders},
                expected_revision=settings_revision(request),
                path=store.path,
            )
        except _RouteError as exc:
            return exc.as_response()
        except process_template.FolderRefused as exc:
            return _RouteError(400, "invalid_engine_folders", str(exc)).as_response()
        except admin_store.SettingsConflictError:
            return settings_conflict()
        response = egress.plain_json_response(
            {"folders": record["value"]["folders"], "revision": admin_store.operator_setting_revision(record)},
            response_class="engine_run_folders")
        response.headers["ETag"] = f'"{admin_store.operator_setting_revision(record)}"'
        return response

    @router.get("/operator/adapter-uploads")
    def get_adapter_uploads(request: Request) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        record = admin_store.get_operator_setting(adapter_upload.SETTING_KEY, path=store.path)
        rules = adapter_upload.policy(record["value"] if record else None)
        response = egress.plain_json_response({
            "enabled": rules.enabled, "max_bytes": rules.max_bytes, "max_total_bytes": rules.max_total_bytes,
            "revision": admin_store.operator_setting_revision(record),
            "label": "Let members upload their own adapters",
        }, response_class="capped_switch")
        response.headers["ETag"] = f'"{admin_store.operator_setting_revision(record)}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.put("/operator/adapter-uploads")
    async def update_adapter_uploads(request: Request) -> JSONResponse:
        # Whether members may upload adapter files (safetensors only) that the engine then loads, and the largest file.
        ctx = await asyncio.to_thread(_guard, request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if "owner" not in ctx.roles:
            return _RouteError(403, "owner_required", "Only the owner can change adapter uploads.").as_response()
        try:
            body = await _read_json_body(request)
            cap = body.get("max_bytes", adapter_upload.DEFAULT_MAX_BYTES)
            total = body.get("max_total_bytes", adapter_upload.DEFAULT_TOTAL_BYTES)
            if (not set(body) <= {"enabled", "max_bytes", "max_total_bytes"} or not isinstance(body.get("enabled"), bool)
                    or type(cap) is not int or not 0 < cap <= adapter_upload.MAX_BYTES_CEILING
                    or type(total) is not int or not cap <= total <= adapter_upload.TOTAL_BYTES_CEILING):
                raise _RouteError(400, "invalid_adapter_uploads", "enabled must be a boolean, max_bytes a positive whole number of bytes at most the ceiling, and max_total_bytes a whole number of bytes from max_bytes up to its ceiling")
            value = {"enabled": body["enabled"], "max_bytes": cap, "max_total_bytes": total}
            record = admin_store.put_operator_setting_with_audit(
                adapter_upload.SETTING_KEY, value,
                updated_by=ctx.subject,
                audit_action="operator.adapter_uploads.update",
                audit_actor_kind=ctx.actor_kind,
                audit_actor_id=ctx.audit_actor_id,
                audit_actor_label=ctx.actor_label,
                audit_target_kind="operator_setting",
                audit_target_id=adapter_upload.SETTING_KEY,
                audit_metadata=value,
                expected_revision=settings_revision(request),
                path=store.path,
            )
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.SettingsConflictError:
            return settings_conflict()
        response = egress.plain_json_response(
            {**record["value"], "revision": admin_store.operator_setting_revision(record)}, response_class="capped_switch")
        response.headers["ETag"] = f'"{admin_store.operator_setting_revision(record)}"'
        return response

    @router.put("/operator/media-job-admission")
    async def update_media_job_admission_overrides(
        request: Request,
    ) -> JSONResponse:
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
            overrides = _validate_media_job_admission_overrides(body)
            record = store.update_media_job_admission_overrides(
                data=overrides,
                actor=ctx,
                expected_revision=settings_revision(request),
            )
        except _RouteError as exc:
            return exc.as_response()
        except admin_store.ConfigRevisionMismatch:
            return settings_conflict(412)
        except ValueError as exc:
            return _RouteError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_operator_override",
                str(exc),
            ).as_response()
        return egress.plain_json_response(response_class="overrides",
            status_code=status.HTTP_200_OK,
            content={"media_job_admission": {k: v for k, v in record.items() if k != "revision"}, "revision": record["revision"]},
        )

    @router.get("/audit")
    def audit(request: Request) -> JSONResponse:
        """List audit events with optional server-side filters and keyset cursor pagination.

        Query params:
          limit        — page size (default 50, max 200 per page); pagination
                         via ``next_cursor`` makes the full log reachable beyond
                         a single page.
          actor_id     — exact match on actor_id (e.g. ``usr_…`` or ``cli``).
          action_prefix — matches events whose action starts with this prefix
                          (e.g. ``service.`` or ``app.``); commas separate several.
          before       — keyset cursor returned as ``next_cursor`` from a prior
                         response, encoded as ``"<created_at>:<id>"``; fetches
                         the next page older than that position.

        Response:
          { "records": [...], "next_cursor": "<created_at>:<id>" | null }
          ``next_cursor`` is null exactly when no more rows match the current
          filter — ``"End of audit log"`` territory for the UI.
        """
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        limit = _coerce_limit(
            request.query_params.get("limit"),
            default=_AUDIT_DEFAULT_LIMIT,
            maximum=_AUDIT_MAX_LIMIT,
        )
        actor_id = request.query_params.get("actor_id") or None
        action_prefix = request.query_params.get("action_prefix") or None
        exclude_access_audit = request.query_params.get("exclude_access_audit") == "true"
        include_automated = request.query_params.get("show_automated") == "true"
        include_internal = (
            request.query_params.get("show_internal") == "true"
            or include_automated
        )
        before_created_at: int | None = None
        before_id: str | None = None
        before_raw = request.query_params.get("before") or None
        if before_raw:
            parts = before_raw.split(":", 1)
            if len(parts) == 2:
                try:
                    before_created_at = int(parts[0])
                    before_id = parts[1]
                except (ValueError, TypeError):
                    return egress.plain_json_response(response_class="error",
                        status_code=status.HTTP_400_BAD_REQUEST,
                        content={
                            "error": {
                                "code": "invalid_cursor",
                                "message": "before cursor must be '<created_at>:<id>'",
                            }
                        },
                    )
            else:
                return egress.plain_json_response(response_class="error",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "error": {
                            "code": "invalid_cursor",
                            "message": "before cursor must be '<created_at>:<id>'",
                        }
                    },
                )
        page_filters = {"exclude_access_audit": True} if exclude_access_audit else {}
        page = store.list_audit_page(
            limit=limit,
            actor_id=actor_id,
            action_prefix=action_prefix,
            include_internal=include_internal,
            include_automated=include_automated,
            before_created_at=before_created_at,
            before_id=before_id,
            **page_filters,
        )
        return egress.plain_json_response(response_class="activity",
            status_code=status.HTTP_200_OK,
            content={
                "records": [_safe_audit_record(row) for row in page["records"]],
                "next_cursor": page["next_cursor"],
                "automated_count": page.get("automated_count", 0),
            },
        )

    @router.get("/audit-events")
    def audit_events(request: Request) -> JSONResponse:
        """Canonical noun-based alias for GET /audit."""
        return audit(request)

    @router.get("/audit/{event_id}")
    def audit_event(request: Request, event_id: str) -> JSONResponse:
        ctx = _guard(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        record = store.get_audit_event(event_id)
        if record is None:
            return _RouteError(
                status.HTTP_404_NOT_FOUND,
                "audit_event_not_found",
                "Audit event not found.",
            ).as_response()
        return egress.plain_json_response(response_class="activity",
            status_code=status.HTTP_200_OK,
            content={"event": _safe_audit_record(record)},
        )

    def _access_for(body: Mapping[str, Any]) -> EffectiveAccess:
        """The plans a Check access body names: an App's two plans, or one plan on both sides."""
        if body.get("app"):
            if access_resolver is None:
                raise _RouteError(status.HTTP_400_BAD_REQUEST, "access_resolver_unavailable",
                                  "Checking an app is not available here; pass a plan.")
            access = access_resolver(str(body["app"]))
            if access is None:
                raise _RouteError(status.HTTP_404_NOT_FOUND, "app_not_found", "App not found.")
            return access
        if body.get("plan"):
            from gateway.access_plans import PlanError, plan_from_document

            record = store.get_access_plan(str(body["plan"]))
            if record is None:
                raise _RouteError(status.HTTP_404_NOT_FOUND, "access_plan_not_found", "Access plan not found.")
            try:
                plan = plan_from_document(record["plan"], plan_id=str(record["id"]))
            except PlanError as exc:
                raise _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_access_plan", str(exc)) from exc
            return EffectiveAccess(person_plan=plan, app_plan=plan)
        raise _RouteError(status.HTTP_400_BAD_REQUEST, "invalid_request", "Pass an app or a plan.")

    @router.post("/access/check")
    async def check_access(request: Request) -> JSONResponse:
        """Check access (design §3.1): the decision an App's request would get.

        ``{"app": app_id, "request": {...}}`` evaluates the App's two plans as
        the runtime does; ``{"plan": plan_id, "request": {...}}`` evaluates one
        plan on both sides (an App that is "Same as its person").
        """
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
            policy_request = _build_policy_request(body.get("request"))
            access = _access_for(body)
        except _RouteError as exc:
            return exc.as_response()
        decision = evaluate(access, policy_request)
        return egress.plain_json_response(response_class="plan_preview",
            status_code=status.HTTP_200_OK,
            content={"plan_ids": list(access.plan_ids), "decision": _decision_payload(decision)},
        )

    @router.post("/access/preview")
    async def preview_access(request: Request) -> JSONResponse:
        """Everything one plan (or an App's two plans) can and cannot use.

        ``{"plan": plan_id}`` or ``{"app": app_id}``. Returns ``plan_ids``,
        ``summary`` (``usable`` of ``total`` entries, and how many are
        ``blocked`` or ``unknown``), ``groups`` (the same counts per group)
        and ``entries``: one per Models page entry with ``state`` (allowed,
        partial, blocked, unknown), ``rule`` (the code, kind, id, name and plain
        sentence of the rule that decided it, allowed or not), ``reason`` (the
        sentence, when something is blocked or cannot be told), ``points_to``
        (the model an alias reaches) and ``kinds`` when one entry is allowed for
        some kinds of work and not others. The owner gets the full rule; an
        administrator gets it without the name of a restricted category. It makes
        no model request and costs nothing.
        """
        ctx = (await asyncio.to_thread(_guard, request))
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            body = await _read_json_body(request)
            access = _access_for(body)
            if access_preview is None:
                raise _RouteError(status.HTTP_503_SERVICE_UNAVAILABLE, "access_preview_unavailable",
                                  "The access preview is not available here.")
        except _RouteError as exc:
            return exc.as_response()
        try:
            preview = await access_preview(access, full_detail="owner" in ctx.roles,
                                           app_id=str(body["app"]) if body.get("app") else None)
        except Exception:  # A failed preview must never look like a plan that allows nothing.
            return _RouteError(status.HTTP_503_SERVICE_UNAVAILABLE, "access_preview_unavailable",
                               "What this plan can use could not be read.").as_response()
        return egress.plain_json_response(response_class="plan_preview",
            status_code=status.HTTP_200_OK,
            content={"plan_ids": list(access.plan_ids), **preview},
        )

    return router
