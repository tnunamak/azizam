"""Local System One routing over registry services, without engine knowledge."""
from __future__ import annotations

import time
import json
import asyncio
import contextlib
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any
from dataclasses import dataclass, field, replace

import httpx

from gateway import availability_reasons, card_rules, client_errors, runtime_secrets
from gateway.capabilities import Capability
from gateway.decisions_api import DecisionDispatchResult, DecisionModel, DecisionsError
from gateway.model_fallbacks import error_code, moves_on
from gateway.stable_aliases import AliasResolution, AliasUnavailableError, ModelStep, decision_steps, pattern_names, resolve_alias
from gateway import engine_egress, service_registry


ROUTING_TIMEOUT_SECONDS = 15.0


def _positive_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _card_patience(*, another: bool) -> contextlib.AbstractContextManager[None]:
    """With another engine to ask, a decision never waits for a graphics card and never empties one: it goes on at once."""
    return card_rules.no_wait() if another else contextlib.nullcontext()


Ask = Callable[[Mapping[str, Any], bool], Awaitable[DecisionDispatchResult]]


async def ask_in_order(steps: Sequence[ModelStep], body: Mapping[str, Any], ask: Ask) -> DecisionDispatchResult:
    """The first answer of ``steps``, or the first step's refusal.

    ``ask(body, is_backup)`` runs one step like a direct request for that model, so access, spending limits and starts
    are the ones that model already has. The rule for asking the next one is the chat lists' rule (``moves_on``).
    """
    left: list[str] = []
    first: DecisionDispatchResult | DecisionsError | None = None
    for number, step in enumerate(steps, 1):
        another = number < len(steps)
        refusal: DecisionDispatchResult | DecisionsError
        limit = asyncio.timeout(step.move_on_after_seconds if another else None)
        try:
            with _card_patience(another=another):
                async with limit:
                    result = await ask({**body, "model": step.model}, number > 1)
            if result.status_code < 400:
                reasons = (*left, *result.fallback_reasons)
                headers = {**result.headers, **({"x-azizam-fallback": ",".join(reasons)} if reasons else {})}
                return replace(result, headers=headers, fallback_reasons=reasons)
            status, code, refusal = result.status_code, error_code(json.dumps(result.body).encode()), result
        except TimeoutError:
            if not limit.expired():
                raise
            status, code = 504, "deadline_exceeded"
            refusal = DecisionsError(status, code, "The decision model did not answer in the time its owner allows.",
                                     headers={"retry-after": "5"})
        except DecisionsError as error:
            # A step that names a model nobody serves any more is a fault of the list, not of the request.
            status, code = (503, "model_not_deployed") if error.code == "invalid_model" else (error.status, error.code)
            refusal = error
        first = first or refusal
        if not moves_on(status, code, first=number == 1):
            break
        # A model that the caller's access plan does not reach is not named to it.
        left.append(f"{'another model' if status in {401, 403} else step.model}:{code or f'http_{status}'}")
    if isinstance(first, DecisionsError):
        if left:
            first.headers["x-azizam-fallback-reasons"] = ",".join(left)
        raise first
    assert first is not None, "a list has at least one step"
    return replace(first, fallback_reasons=tuple(left))


@dataclass
class _DecisionAttempts:
    backend: str | None = None
    fallbacks: list[str] = field(default_factory=list)
    fallback_declared: bool = False


class DecisionRuntime:
    """Resolve, authorize and start configured services; expose observed placement."""

    def __init__(self, config: Callable[[], Mapping[str, Any]], authorize: Callable,
                 ensure_ready: Callable, catalog_authorize: Callable | None = None,
                 admit: Callable | None = None, egress_refusal: Callable | None = None):
        self.config = config
        self.authorize = authorize
        self.catalog_authorize = catalog_authorize or authorize
        self.ensure_ready = ensure_ready
        self.admit = admit
        # Called with a service id just before a request is sent to it; a Response refuses the send (never a probe).
        self.egress_refusal = egress_refusal
        self.observed: dict[str, tuple[float, str | None]] = {}

    def available(self, _name: str, spec: Mapping[str, Any]) -> bool:
        service = self.config().get("backends", {}).get(spec.get("service"), {})
        return bool(service.get("enabled", True) and service.get("host") and service.get("port"))

    def resolve(self, model: str):
        section = self.config().get("model_aliases", {}).get("decisions", {}).get("engines", {})
        lookup = next((name for name, spec in section.items() if spec.get("model") == model), model)
        try:
            result = resolve_alias(self.config().get("model_aliases"), "decisions", lookup,
                                   engine_available=self.available)
        except AliasUnavailableError as exc:
            status = 529 if exc.fallback_declared else 503
            message = str(exc) if exc.fallback_declared else f"{exc} No fallback is configured."
            raise DecisionsError(status, exc.code, message, headers={"retry-after": "5"}) from exc
        if result is None or result.engine is None:
            raise DecisionsError(422, "invalid_model", "This decision model is not configured.", param="model")
        return result

    def steps(self, model: Any) -> tuple[ModelStep, ...]:
        """The entries ``model`` tries one request at a time (see ``decision_steps``)."""
        return decision_steps(self.config().get("model_aliases"), model)

    def lists_with(self, listed: Sequence[DecisionModel], remote: Sequence[DecisionModel]) -> list[DecisionModel]:
        """The names not in ``listed`` that a provider's model in ``remote`` can still answer, shown as that model."""
        seen, models = {row.id for row in listed}, {row.id: row for row in remote}
        rows = ((name, next((models[step.model] for step in self.steps(name) if step.model in models), None))
                for name in self.model_names() if name not in seen)
        return [replace(row, id=name) for name, row in rows if row is not None]

    def observed_engine(self, service_id: str, *, fresh: bool = False) -> str | None:
        cached = self.observed.get(service_id)
        # Catalog reads must stay pure: placement is unknown until a request or
        # an explicit existing-only authorization probe observes the service.
        if not fresh:
            return cached[1] if cached is not None and time.monotonic() - cached[0] < 10 else None
        service = self.config().get("backends", {}).get(service_id, {})
        engine = None
        try:
            # The stored credentials of the health endpoint (a query token) are put back here, at the moment of the probe.
            base = f"http://{service['host']}:{service['port']}"
            # ... and only where the address it makes has the origin they were stored for (decision D39).
            target = runtime_secrets.url(service, "health_endpoint", base=base, join=lambda head, tail: f"{head}{tail}") or f"{base}/health"
            with engine_egress.client(timeout=0.3, trust_env=False) as client:
                response = client.get(target, extensions=engine_egress.probe())
            if response.status_code == 200:
                candidate = response.json().get("engine")
                if candidate in {"gpu", "cpu"}:
                    engine = candidate
        except (httpx.HTTPError, ValueError, KeyError, AttributeError, runtime_secrets.SecretUnavailable):
            pass
        self.observed[service_id] = (time.monotonic(), engine)
        return engine

    def model_names(self) -> list[str]:
        section = self.config().get("model_aliases", {}).get("decisions", {})
        # Names a wildcard pattern publishes (``names:``) are real aliases too.
        published = [name for pattern in section.get("openai", []) for name in pattern_names(pattern)]
        return list(dict.fromkeys(
            list(section.get("stable", {})) + list(section.get("engines", {}))
            + [spec["model"] for spec in section.get("engines", {}).values() if spec.get("model")]
            + published
        ))

    @staticmethod
    def _slot(resolved: AliasResolution, service: str | None) -> str:
        """The engine slot ``service`` fills for this request: the pick or one of its fallbacks."""
        if service == resolved.service:
            return resolved.target
        return next((engine for engine, candidate in resolved.fallbacks if candidate == service), resolved.target)

    def policy_model(self, model: str) -> str:
        """The name access is decided on: the engine slot the caller's name reaches first."""
        try:
            return self.resolve(model).target
        except DecisionsError:
            return model  # Nothing serves it now; judge the name as given.

    def capability_for(self, model: str, service_id: str | None = None) -> Capability:
        """One metadata contract for discovery and each authorized routing target."""
        resolved = self.resolve(model)
        service = service_id or resolved.service
        candidates = {resolved.service, *(candidate for _, candidate in resolved.fallbacks)}
        if service not in candidates:
            raise DecisionsError(403, "permission_denied", "This backend is not a configured decision target.")
        section = self.config().get("model_aliases", {}).get("decisions", {})
        engines = section.get("engines", {})
        slot = self._slot(resolved, service)
        spec = engines.get(slot) or next((row for row in engines.values() if row.get("service") == service), {})
        engine = self.observed_engine(str(service))
        # A name is an alias when it is neither an engine slot nor the model a slot serves.
        is_alias = model not in engines and model not in {row.get("model") for row in engines.values()}
        # Access is decided on the slot this service fills, however the caller spelled it.
        return Capability(
            intent="decision.systemone", backend=service, model=model,
            input_modalities=("text", "json"), output_modalities=("decision",),
            tags=("alias" if is_alias else "model", *([f"resolves_to:{slot}"] if slot != model else []),
                  "free-local", "local", f"engine:{engine or 'unknown'}"),
            limits=tuple((key, spec[key]) for key in ("max_options", "max_levels", "max_state_tokens", "context_tokens", "calibrated") if key in spec),
            backend_kind="local", cost_class="free-local", engine=engine,
            calibrated=bool(spec.get("calibrated", False)),
            latency_class="gpu-sub-second" if engine == "gpu" else "cpu-seconds" if engine == "cpu" else "unknown",
            reason="engine_not_running_or_unprobed" if engine is None else None,
            caveats=("Placement is unknown until the decision service reports its running engine.",) if engine is None else (),
        )

    def models_for(self, auth: Any, _profile: Any = None) -> list[DecisionModel]:
        rows = []
        for name in self.model_names():
            try:
                resolved = self.resolve(name)
                capability = self.capability_for(name)
                if not self.catalog_authorize(auth, name, resolved.service):
                    continue
            except DecisionsError:
                continue
            spec = resolved.engine_spec or {}
            engine = capability.engine
            rows.append(DecisionModel(
                id=name, root=resolved.upstream_model, backend=resolved.service, engine=engine,
                limits=dict(capability.limits),
                capabilities={"calibrated": capability.calibrated,
                              "latency_class": capability.latency_class,
                              "placement": spec.get("placement", "unknown"),
                              "residency": spec.get("residency", "unknown")},
            ))
        return rows

    def capabilities(self) -> list[Capability]:
        rows = []
        for name in self.model_names():
            try:
                rows.append(self.capability_for(name))
            except DecisionsError:
                continue
        return rows

    async def dispatch(self, auth: Any, _profile: Any, body: Mapping[str, Any], _request_id: str) -> DecisionDispatchResult:
        attempts = _DecisionAttempts()
        resolved = self.resolve(str(body["model"]))
        timeout = self._dispatch_timeout_seconds(resolved)
        deadline = time.monotonic() + timeout
        try:
            # httpx timeouts bound individual phases; this bounds the entire
            # route, including authorization, activation, response and fallback.
            # Honor the configured service budget so cold startup is not cut
            # short by the default; fallbacks share that one finite deadline.
            async with asyncio.timeout_at(deadline):
                return await self._dispatch_before_deadline(auth, _profile, body, deadline, attempts, resolved)
        except TimeoutError:
            if attempts.backend:
                attempts.fallbacks.append(f"{attempts.backend}:deadline_exceeded")
            return self._unavailable_result(attempts)

    def _dispatch_timeout_seconds(self, resolved: AliasResolution) -> float:
        service = self.config().get("backends", {}).get(resolved.service, {})
        timeout = _positive_float(service.get("timeout"))
        if timeout:
            return timeout
        lifecycle = service.get("lifecycle")
        driver_config = lifecycle.get("driver_config") if isinstance(lifecycle, Mapping) else None
        startup_timeout = _positive_float(driver_config.get("health_timeout_s")) if isinstance(driver_config, Mapping) else 0
        return max(ROUTING_TIMEOUT_SECONDS, startup_timeout)

    async def _dispatch_before_deadline(self, auth: Any, _profile: Any,
                                        body: Mapping[str, Any], deadline: float,
                                        attempts: _DecisionAttempts, resolved: AliasResolution) -> DecisionDispatchResult:
        attempts.fallback_declared = resolved.fallback_declared
        candidates = [(resolved.engine, resolved.service)] + list(resolved.fallbacks)
        fallbacks = attempts.fallbacks
        fallbacks.extend(f"{name}:not_deployed" for name in resolved.skipped_engines)
        section = self.config().get("model_aliases", {}).get("decisions", {}).get("engines", {})
        for position, (engine_id, service_id) in enumerate(candidates):
            if time.monotonic() >= deadline:
                break
            attempts.backend = service_id
            if not await asyncio.to_thread(self.authorize, auth, body["model"], service_id):
                raise DecisionsError(403, "permission_denied", "Your access plan does not allow this decision model.")
            service = self.config().get("backends", {}).get(service_id, {})
            # Only free local services are admitted here. Paid forwarding belongs to the provider hook.
            if (service.get("cost_class", "free-local") != "free-local" or service.get("kind") == "provider"
                    or service_registry.is_remote_provider_config(service)):
                raise DecisionsError(403, "remote_provider_not_allowed", "This dispatcher only serves configured local decision engines.")
            if self.admit is not None:
                refusal = self.admit(auth, service_id)
                if refusal is not None:
                    return DecisionDispatchResult(
                        json.loads(refusal.body), status_code=refusal.status_code,
                        headers=dict(refusal.headers), backend=service_id,
                    )
            try:
                # ``_profile`` is the request's EffectiveAccess (both plans).
                if not getattr(_profile, "can_load_models", False):
                    readiness = None  # Authorization probed it; never activate a cold service for this plan.
                else:
                    # An engine that does not start leaves an equal share of the time to each engine after it. Only the
                    # wait for a start is shared out: an engine that is answering keeps all the time that is left.
                    share = (deadline - time.monotonic()) / (len(candidates) - position)
                    with _card_patience(another=position + 1 < len(candidates)):
                        readiness = await asyncio.wait_for(self.ensure_ready(service_id), max(0.001, share))
            except card_rules.CardBusy:
                fallbacks.append(f"{service_id}:card_busy")
                continue
            except TimeoutError:
                readiness = False
            if readiness is not None:
                fallbacks.append(f"{service_id}:unavailable")
                continue
            if self.admit is not None:
                refusal = self.admit(auth, service_id)
                if refusal is not None:
                    return DecisionDispatchResult(
                        json.loads(refusal.body), status_code=refusal.status_code,
                        headers=dict(refusal.headers), backend=service_id,
                    )
            if self.egress_refusal is not None:
                refusal = self.egress_refusal(service_id)
                if refusal is not None:
                    return DecisionDispatchResult(
                        json.loads(refusal.body), status_code=refusal.status_code,
                        headers=dict(refusal.headers), backend=service_id,
                    )
            spec = section.get(engine_id, {})
            forwarded = {**body, "model": spec.get("model") or resolved.upstream_model}
            try:
                async with engine_egress.async_client(timeout=max(0.001, min(float(service.get("timeout") or 15), deadline - time.monotonic())), trust_env=False) as client:
                    remaining_ms = max(0, (deadline - time.monotonic()) * 1000)
                    with _card_patience(another=position + 1 < len(candidates)):
                        response = await client.post(
                            f"http://{service['host']}:{service['port']}/v1/systemone", json=forwarded,
                            headers={"x-decision-deadline-ms": str(remaining_ms)},
                        )
            except card_rules.CardBusy:
                fallbacks.append(f"{service_id}:card_busy")
                continue
            except httpx.HTTPError:
                fallbacks.append(f"{service_id}:unavailable")
                continue
            if response.status_code in (503, 504, 529):
                reason = "deadline_exceeded" if response.status_code == 504 else "overloaded"
                fallbacks.append(f"{service_id}:{reason}")
                continue
            try:
                payload = response.json()
            except ValueError as exc:
                raise DecisionsError(502, "decision_backend_error", "The decision engine returned invalid JSON.") from exc
            if not isinstance(payload, dict):
                raise DecisionsError(502, "decision_backend_error", "The decision engine returned an invalid response.")
            if response.status_code == 200 and (not isinstance(payload.get("answers"), dict) or set(payload["answers"]) != set(body["questions"]) or not isinstance(payload.get("model"), str)):
                raise DecisionsError(502, "decision_backend_error", "The decision engine did not answer every question.")
            if response.status_code == 200 and payload["model"] != forwarded["model"]:
                raise DecisionsError(503, "model_not_deployed", "The decision service did not serve the configured model. Undeclared model substitution is not allowed.")
            engine = response.headers.get("x-decision-engine")
            engine = engine if engine in {"gpu", "cpu"} else None
            self.observed[str(service_id)] = (time.monotonic(), engine)
            status = response.status_code if response.status_code in (200, 422, 429) else 502
            if status == 502:
                raise DecisionsError(502, "decision_backend_error", "The configured decision engine failed.")
            retry_after = client_errors.retry_after(response.headers.get("retry-after"))   # a number we write, not the service's text
            headers = {"retry-after": retry_after} if retry_after is not None else {}
            if fallbacks:
                headers["x-azizam-fallback"] = ",".join(fallbacks)
            return DecisionDispatchResult(payload, status_code=status, backend=service_id,
                                          resolved_model=payload.get("model"), engine=engine,
                                          headers=headers,
                                          fallback_reasons=tuple(fallbacks))
        return self._unavailable_result(attempts)

    @staticmethod
    def _unavailable_result(attempts: _DecisionAttempts) -> DecisionDispatchResult:
        status = 529 if attempts.fallback_declared else 503
        headers = {"retry-after": "5"}
        if attempts.fallback_declared and len(attempts.fallbacks) > 1:
            headers["x-azizam-fallback"] = ",".join(attempts.fallbacks)
        return DecisionDispatchResult(
            {"error": availability_reasons.stamp({
                "message": "The local decision engines are starting or unavailable." if attempts.fallback_declared else "The configured decision engine is unavailable. No fallback is configured.",
                "type": "server_error", "code": "overloaded" if attempts.fallback_declared else "model_not_deployed"})},
            status_code=status, headers=headers,
            backend=attempts.backend, fallback_reasons=tuple(attempts.fallbacks),
        )
