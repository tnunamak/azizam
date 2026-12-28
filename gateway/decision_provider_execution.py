"""Paid remote execution seam for decision APIs."""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from gateway import category_enforcement, client_errors, protocol_family, providers
from gateway.capabilities import Capability
from gateway.policy import EffectiveAccess, PolicyRequest, evaluate
from gateway.decisions_api import DecisionDispatchResult
from gateway.receipts import ReceiptLifecycleOwner, RouteReceipt, new_request_id

DEFAULT_DECISION_TIMEOUT_S = 15.0
UNKNOWN_COST_SOURCE = "unknown"


class PaidDecisionError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, *, headers: Mapping[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = dict(headers or {})

    def body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": "invalid_request_error", "code": self.code}}

    def response(self) -> JSONResponse:
        return JSONResponse(self.body(), status_code=self.status, headers=self.headers)


def capability_for(provider: providers.ProviderRef, qualified_model: str, protocol: str = "typesafe.systemone") -> Capability:
    return Capability(
        intent="decision.systemone",
        backend=provider.id,
        model=qualified_model,
        input_modalities=("json", "text"),
        output_modalities=("json",),
        execution="sync",
        exposure="default",
        trust_tier="stable",
        resource_tier="interactive",
        tags=("remote", "paid-remote"),
        lifecycle="unknown",
        health="unknown",
        backend_kind="provider",
        cost_class=provider.cost_class or "paid-remote",
        calibrated=True if protocol in {"typesafe.systemone", "typesafe-systemone"} else None,
    )


def _auth_value(auth: Any, name: str) -> Any:
    if hasattr(auth, name):
        return getattr(auth, name)
    identity = getattr(auth, "identity", None)
    if identity is not None and hasattr(identity, name):
        return getattr(identity, name)
    return None


def _auth_app_id(auth: Any) -> str | None:
    value = _auth_value(auth, "app_id")
    return str(value) if value else None


def _auth_name(auth: Any) -> str | None:
    value = _auth_value(auth, "name") or _auth_value(auth, "api_key_name")
    return str(value) if value else None


def _identity(auth: Any) -> Any:
    return getattr(auth, "identity", None) or auth


def _require_real_app_identity(auth: Any) -> str:
    app_id = _auth_app_id(auth)
    if not app_id:
        raise PaidDecisionError(
            403,
            "remote_provider_not_allowed",
            "Paid decision providers require a gateway App key and access plan.",
        )
    return app_id


def _provider_has_capability(provider: providers.ProviderRef, registry: Mapping[str, Any], capability: str) -> bool:
    wanted = capability.strip().lower()
    values: list[Any] = [*provider.protocols]
    services = registry.get("services") if isinstance(registry, Mapping) else None
    raw_service = services.get(provider.id) if isinstance(services, Mapping) else None
    raw_config = raw_service.get("config") if isinstance(raw_service, Mapping) and isinstance(raw_service.get("config"), Mapping) else {}
    for source in (provider.config, raw_config, raw_service if isinstance(raw_service, Mapping) else {}):
        for key in ("capabilities", "decision_capabilities"):
            raw = source.get(key) if isinstance(source, Mapping) else None
            if isinstance(raw, str):
                values.append(raw)
            elif isinstance(raw, (list, tuple, set)):
                values.extend(raw)
    return wanted in {str(item).strip().lower() for item in values}



def catalog_rows(provider: providers.ProviderRef) -> dict[str, Mapping[str, Any]]:
    """{qualified model id: its record} of the provider's enabled models. A bare name has an empty record."""
    raw = provider.config.get("models")
    if raw is None:
        raw = provider.config.get("default_models")
    out: dict[str, Mapping[str, Any]] = {}

    def add(value: Any, row: Mapping[str, Any]) -> None:
        if not value:
            return
        item = str(value)
        if not item.startswith(f"{provider.id}/"):
            item = f"{provider.id}/{item}"
        out.setdefault(item, row)

    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if isinstance(value, Mapping):
                if value.get("enabled") is False:
                    continue
                add(value.get("id") or value.get("model_group") or value.get("model") or value.get("upstream_model") or key, value)
            else:
                add(key, {})
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            if isinstance(item, Mapping):
                if item.get("enabled") is False:
                    continue
                add(item.get("id") or item.get("model_group") or item.get("model") or item.get("upstream_model"), item)
            else:
                add(item, {})
    return out


def catalog_models(provider: providers.ProviderRef) -> list[str]:
    return list(catalog_rows(provider))

def _model_declared(provider: providers.ProviderRef, model: str) -> bool:
    raw = provider.config.get("models")
    if raw is None:
        raw = provider.config.get("default_models")
    if raw is None:
        return False
    qualified = model if model.startswith(f"{provider.id}/") else f"{provider.id}/{model}"
    return qualified in set(catalog_models(provider))


def systemone_provider_for_model(registry: Mapping[str, Any], model: Any) -> providers.ProviderRef | None:
    if not isinstance(model, str):
        return None
    provider_id, separator, rest = model.partition("/")
    if not separator:
        return None
    provider = providers.provider_refs(registry).get(providers.canonical_provider_id(provider_id))
    if provider is None or "typesafe-systemone" not in provider.protocols:
        return None
    if not rest:
        raise PaidDecisionError(422, "invalid_model", "SystemOne provider model must include a model name.")
    return provider


def systemone_providers(registry: Mapping[str, Any], *, include_disabled: bool = False) -> list[providers.ProviderRef]:
    return [
        provider
        for provider in providers.provider_refs(registry).values()
        if (include_disabled or provider.enabled) and "typesafe-systemone" in provider.protocols
    ]


def openai_decisions_provider(registry: Mapping[str, Any]) -> providers.ProviderRef | None:
    candidates = [
        provider
        for provider in providers.provider_refs(registry).values()
        if provider.enabled
        and ({protocol_family.chat_protocol_id(), "openai-chat"} & set(provider.protocols))
        and _provider_has_capability(provider, registry, "decisions")
    ]
    if len(candidates) != 1:
        return None
    return candidates[0]


def _map_provider_error(error: providers.ProviderError) -> PaidDecisionError:
    seconds = client_errors.retry_after(error.retry_after)
    headers = {"retry-after": seconds} if seconds else None
    return PaidDecisionError(error.status_code, error.code, str(error), headers=headers)


def _error_result(
    error: PaidDecisionError,
    *,
    request_id: str,
    provider: providers.ProviderRef | None,
    model: str,
    reconciliation_status: str | None = None,
    ledger_path: Path | None = None,
) -> DecisionDispatchResult:
    headers = {"x-azizam-request-id": request_id, "x-azizam-remote": "1", **error.headers}
    if provider is not None:
        headers["x-azizam-provider"] = provider.id
    pending = None
    if provider is not None and ledger_path is not None and ledger_path.exists():
        pending = next((row for row in providers.list_provider_reconciliations(
            path=ledger_path, provider_id=provider.id) if row.get("request_id") == request_id), None)
    return DecisionDispatchResult(
        body=error.body(),
        status_code=error.status,
        headers=headers,
        backend=provider.id if provider is not None else None,
        resolved_model=model,
        remote=True,
        cost_usd=None,
        cost_source=UNKNOWN_COST_SOURCE,
        reservation_id=pending["id"] if pending else None,
        reconciliation_status="needs_reconciliation" if pending else reconciliation_status,
    )


def earlier_charge(request_id: str, ledger_path: Path, *, own: DecisionDispatchResult | None = None) -> dict[str, Any]:
    """What paid models asked earlier in this request cost, as the fields a result and its receipt carry; ``{}`` for none.

    ``own`` is the final result, whose own charge is added. An open charge makes the cost of the whole request unknown.
    """
    rows = [row for row in providers.request_charges(request_id, path=ledger_path)
            if own is None or row["id"] != own.reservation_id]
    if not rows:
        return {}
    unknown = next((row for row in rows if row["actual_usd"] is None), None)
    own_cost = Decimal(str(own.cost_usd)) if own is not None and own.cost_usd is not None else None
    if unknown is None and (own is None or own_cost is not None):
        return {"remote": True, "cost_usd": str(sum((Decimal(row["actual_usd"]) for row in rows), own_cost or Decimal(0))),
                "cost_source": rows[-1]["cost_source"], "reservation_id": rows[-1]["id"],
                "reconciliation_status": "settled", "charged_by": rows[-1]["provider"]}
    if unknown is None:  # only the answer's own charge is open, and its result says so already
        return {}
    return {"remote": True, "cost_usd": None, "cost_source": UNKNOWN_COST_SOURCE, "reservation_id": unknown["id"],
            "reconciliation_status": "needs_reconciliation", "charged_by": unknown["provider"]}


def with_earlier_charge(result: DecisionDispatchResult, request_id: str, ledger_path: Path) -> DecisionDispatchResult:
    charge = earlier_charge(request_id, ledger_path, own=result)
    if not charge:
        return result
    cost = charge["cost_usd"]
    return replace(result, **charge, headers={
        **result.headers, "x-azizam-remote": "1", "x-azizam-provider": charge["charged_by"],
        "x-azizam-cost-usd": cost if cost is not None else "unknown"})


def _reconciliation_status_for(
    reservation: providers.Reservation | None,
    cost: providers.Cost,
) -> str | None:
    if reservation is None:
        return None
    return "settled" if cost.usd is not None else "needs_reconciliation"


def _link_receipt_to_reservation(receipt: RouteReceipt, reservation: providers.Reservation, cost: providers.Cost) -> None:
    if receipt.cost.get("usd") is None and cost.usd is not None:
        providers.attach_cost_to_receipt(receipt, cost)
    receipt.cost.update(
        {
            "reservation_id": reservation.id,
            "reconciliation_status": _reconciliation_status_for(reservation, cost),
        }
    )


def _decision_receipt(
    *,
    request_id: str,
    protocol: str,
    path: str,
    provider: providers.ProviderRef,
    access: EffectiveAccess,
    auth: Any,
    requested_model: str,
    resolved_model: str,
) -> RouteReceipt:
    return RouteReceipt(
        request_id=request_id,
        protocol=protocol,
        intent="decision.systemone",
        path=path,
        backend=provider.id,
        app_profile="+".join(access.plan_ids) or None,
        app_id=_auth_app_id(auth),
        api_key_name=_auth_name(auth),
        requested_model=requested_model,
        resolved_model=resolved_model,
        visibility=access.receipt_detail,
        remote=True,
    )


async def systemone(
    auth: Any,
    access: EffectiveAccess,
    body: Mapping[str, Any],
    request_id: str,
    registry: Mapping[str, Any],
    ledger_path: Path,
    admin_db_path: Path | None = None,
    paid_fallback: bool = False,
) -> DecisionDispatchResult:
    """``paid_fallback``: this is a backup of another model, which the access plan must allow for paid providers."""
    requested_model = str(body.get("model") or "")
    provider = None
    try:
        provider = systemone_provider_for_model(registry, requested_model)
        _require_real_app_identity(auth)
        if provider is None:
            raise PaidDecisionError(501, "provider_not_configured", "TypeSafe decision provider is not configured.")
        cap = capability_for(provider, requested_model)
        policy_request = PolicyRequest(
            protocol="typesafe.systemone",
            intent=cap.intent,
            model=requested_model,
            backend=provider.id,
            capability_exposure=cap.exposure,
            capability_trust_tier=cap.trust_tier,
            capability_resource_tier=cap.resource_tier,
            capability_tags=frozenset(cap.tags),
            remote_provider=provider.id,
            remote_paid_fallback=paid_fallback,
        )
        decision = category_enforcement.apply(
            _identity(auth), policy_request, evaluate(access, policy_request))
        if decision.denied:
            raise PaidDecisionError(403, "remote_provider_not_allowed", "; ".join(decision.reasons))
        if not _model_declared(provider, requested_model):
            raise PaidDecisionError(403, "remote_provider_not_allowed", "Remote model is not declared in the provider model allow-list.")
    except PaidDecisionError as exc:
        return _error_result(exc, request_id=request_id, provider=provider, model=requested_model)

    try:
        async with asyncio.timeout(DEFAULT_DECISION_TIMEOUT_S):
            payload, cost, usage, reservation = await providers.call_typesafe_systemone(
                provider,
                _identity(auth),
                body,
                ledger_path=ledger_path,
                admin_db_path=admin_db_path,
                paid_fallback=paid_fallback,
                timeout=DEFAULT_DECISION_TIMEOUT_S,
                request_id=request_id,
            )
    except TimeoutError:
        return _error_result(
            PaidDecisionError(504, "deadline_exceeded", "Remote decision provider timed out."),
            request_id=request_id,
            provider=provider,
            model=requested_model,
            ledger_path=ledger_path,
        )
    except providers.ProviderError as exc:
        return _error_result(
            _map_provider_error(exc),
            request_id=request_id,
            provider=provider,
            model=requested_model,
            ledger_path=ledger_path,
        )
    cost_usd = str(cost.usd) if cost.usd is not None else None
    headers = {
        "x-azizam-request-id": request_id,
        "x-azizam-remote": "1",
        "x-azizam-provider": provider.id,
        "x-azizam-cost-usd": cost_usd if cost_usd is not None else "unknown",
    }
    payload_model = payload.get("model") if isinstance(payload, Mapping) else None
    resolved = str(payload_model) if isinstance(payload_model, str) and payload_model else (requested_model.split("/", 1)[1] if "/" in requested_model else requested_model)
    return DecisionDispatchResult(
        body=payload,
        status_code=200,
        headers=headers,
        backend=provider.id,
        resolved_model=resolved,
        remote=True,
        cost_usd=cost_usd,
        cost_source=cost.source,
        reservation_id=reservation.id,
        reconciliation_status=_reconciliation_status_for(reservation, cost),
    )


async def openai(
    request: Request,
    auth: Any,
    access: EffectiveAccess,
    registry: Mapping[str, Any],
    ledger_path: Path,
    admin_db_path: Path | None = None,
) -> Response:
    provider = openai_decisions_provider(registry)
    if provider is None:
        return PaidDecisionError(501, "decisions_backend_unavailable", "OpenAI decisions provider is not configured.").response()
    try:
        _require_real_app_identity(auth)
    except PaidDecisionError as exc:
        return exc.response()
    try:
        raw_body = await request.body()
        body = json.loads(raw_body or b"{}")
        if not isinstance(body, Mapping):
            raise ValueError("body must be object")
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return PaidDecisionError(400, "invalid_request", "Request body must be a JSON object.").response()

    model = str(body.get("model") or "")
    request_id = str(getattr(request.state, "request_id", "") or new_request_id())
    receipt = _decision_receipt(
        request_id=request_id,
        protocol="openai.decisions",
        path=str(request.url.path),
        provider=provider,
        access=access,
        auth=auth,
        requested_model=model,
        resolved_model=model,
    )
    providers.attach_cost_to_receipt(receipt, providers.Cost(None, UNKNOWN_COST_SOURCE, provider.id))
    async with ReceiptLifecycleOwner(receipt) as owner:
        reservation = None
        final_cost = providers.Cost(None, UNKNOWN_COST_SOURCE, provider.id, provider.cost_class)
        released = False
        try:
            cap = capability_for(provider, model, protocol="openai.decisions")
            policy_request = PolicyRequest(
                protocol="openai.decisions",
                intent=cap.intent,
                model=model,
                backend=provider.id,
                capability_exposure=cap.exposure,
                capability_trust_tier=cap.trust_tier,
                capability_resource_tier=cap.resource_tier,
                capability_tags=frozenset(cap.tags),
                remote_provider=provider.id,
            )
            decision = category_enforcement.apply(
                _identity(auth), policy_request, evaluate(access, policy_request))
            if decision.denied:
                raise providers.RemoteProviderNotAllowed("; ".join(decision.reasons))
            if not _model_declared(provider, model):
                raise providers.RemoteProviderNotAllowed("Remote model is not declared in the provider model allow-list")
            estimate = providers.Cost(None, "unknown", provider.id, provider.cost_class)
            reservation = providers.reserve_provider_spend(
                _identity(auth), provider, estimate, path=ledger_path, admin_db_path=admin_db_path,
                request_timeout_s=DEFAULT_DECISION_TIMEOUT_S,
            )
            providers.identify_provider_spend(reservation, request_id=receipt.request_id, path=ledger_path)
            async with asyncio.timeout(DEFAULT_DECISION_TIMEOUT_S):
                owner.mark_phase("started_at_ms")
                payload, cost, usage, upstream_headers, upstream_content, upstream_status = await providers.call_openai_json(
                    provider,
                    "/v1/decisions",
                    body,
                    content=raw_body,
                    timeout=DEFAULT_DECISION_TIMEOUT_S,
                    admin_db_path=admin_db_path,
                )
            final_cost = cost
            if reservation is not None and (cost.usd is not None or upstream_status not in {401, 429}):
                cost = providers.settle_provider_spend(reservation, cost, path=ledger_path)
                final_cost = cost
                providers.attach_cost_to_receipt(receipt, cost, usage)
            elif reservation is not None and upstream_status in {401, 429}:
                providers.release_provider_spend(reservation, path=ledger_path)
                released = True
                providers.attach_cost_to_receipt(receipt, cost, usage)
            if reservation is not None and upstream_status not in {401, 429}:
                receipt.cost.update({"reservation_id": reservation.id, "reconciliation_status": "needs_reconciliation" if cost.usd is None else "settled"})
            receipt.set_policy_decision("allowed", source="gateway:remote-provider")
            owner.report(status="succeeded" if upstream_status < 400 else "failed", reason="completed" if upstream_status < 400 else "failed")
            headers = {
                "x-azizam-request-id": receipt.request_id,
                "x-azizam-remote": "1",
                "x-azizam-provider": provider.id,
                "x-azizam-cost-usd": str(receipt.cost["usd"]) if receipt.cost and receipt.cost.get("usd") is not None else "unknown",
            }
            if upstream_status >= 400:
                # An error reply is the gateway's words, not the provider's (decision D45); it echoes what it was sent.
                return client_errors.upstream_error_response(
                    upstream_status, upstream_content, upstream_headers,
                    request_id=receipt.request_id, own_headers=headers,
                    request_fields=body if isinstance(body, Mapping) else None,
                )
            seconds = client_errors.retry_after(upstream_headers.get("retry-after"))
            if seconds is not None:
                headers["retry-after"] = seconds
            return Response(upstream_content, status_code=upstream_status,
                            media_type=client_errors.safe_content_type(upstream_headers.get("content-type")), headers=headers)
        except TimeoutError:
            owner.report(status="failed", reason="deadline_exceeded")
            return PaidDecisionError(504, "deadline_exceeded", "Remote decision provider timed out.").response()
        except providers.ProviderError as exc:
            if reservation is not None and isinstance(exc, (providers.ProviderAuthFailed, providers.ProviderRateLimited)):
                providers.release_provider_spend(reservation, path=ledger_path)
                released = True
            if isinstance(exc, providers.BudgetExceeded):
                receipt.set_refusal(exc.refusal())
            owner.report(status="failed", reason="failed")
            return _map_provider_error(exc).response()
        finally:
            if reservation is not None and not released:
                final_cost = providers.settle_provider_spend(reservation, final_cost, path=ledger_path)
                _link_receipt_to_reservation(receipt, reservation, final_cost)


OpenAI = openai
