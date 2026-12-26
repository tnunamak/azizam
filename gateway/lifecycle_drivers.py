"""Lifecycle drivers for the Engine Registry (ENGINE_REGISTRY_DESIGN §3.1).

Step 1 of the migration plan: implement the LifecycleDriver Protocol and the TWO
simplest drivers (external + docker).

SystemdDriver and HttpLoadUnloadDriver are the two swap-capable drivers that
replaced the per-engine hard-coded swap branches (now deleted). They are the
sole swap path in ensure_target — there is no flag and no legacy fallback.

Design axioms (§0):
- No driver installs, builds, or provisions anything.
- Drivers may ONLY operate resources the operator already created.
- `external` is the default when no lifecycle.driver is declared — preserving
  the behaviour of every backend that exists today (all have managed: false).

Drivers implemented here
------------------------
ExternalDriver (default)
    The engine is always on; we do not own its lifecycle.
    ensure_ready  → health-check GET only; no process spawn.
    stop          → no-op; not ours to stop.
    status        → "healthy" / "unhealthy" / "unknown" from health.
    preflight     → no-op (we can't inspect an external process).

DockerDriver
    ensure_ready  → `docker start <container>` then poll health.
    stop          → `docker stop <container>`.
    status        → `docker inspect` exit/running state + health.
    preflight     → `docker inspect` (read-only existence check).
    NEVER: `docker run`, `docker pull`, `docker build`.
    driver_config keys: container (required), compose_file, compose_service.

SystemdDriver  (swap_strategy: dropin-env-restart)
    Drives a systemd unit the operator already wrote.
    swap()        → write drop-in env file → daemon-reload → restart → poll health;
                    on failure, restore the previous drop-in and restart on it.
    stop()        → systemctl stop <unit> (only fires when idle_timeout_s > 0).
    ensure_ready  → systemctl start <unit> then poll health.
    driver_config keys: scope, unit, dropin, swap_strategy, health_endpoint,
                        health_timeout_s, activation_env_keys,
                        activation_profiles.
    NEVER writes anything except the single declared drop-in file.
    NEVER installs or modifies the unit itself.

HttpLoadUnloadDriver  (http-load-unload)
    Drives a model-server that exposes load/unload HTTP endpoints.
    swap()        → verify current → unload if needed → load target → confirm.
    stop()        → POST unload_url.
    driver_config keys: load_url, unload_url, admin_header, load_body_params,
                        load_timeout_s, success_marker, verify_endpoint.
    The load_body_params value names a registered params-provider (option A from
    LIFECYCLE_DRIVER_PORT.md §3.2) — the driver calls
    PARAMS_PROVIDERS[load_body_params](svc) to get live model params at swap time.
"""

from __future__ import annotations

from gateway.compat import get_env
from gateway import engine_egress
from gateway import log_scrub, off_loop_spawn, runtime_secrets

import asyncio
import concurrent.futures
import contextlib
import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol, Sequence, TypeVar, runtime_checkable

_T = TypeVar("_T")


def _concat(base: str, path: str) -> str:
    """How a driver puts a path on its address: the two texts, one after the other (never ``urljoin``)."""
    return f"{base}{path}"


def _say(*parts: Any, **kwargs: Any) -> None:
    """Print one log line. Every secret value the gateway resolved is removed from it and it is cut to a short length: a
    server can echo a credential it was sent in a body, a header or an error (decision D39)."""
    print(runtime_secrets.scrub(" ".join(str(part) for part in parts), limit=600), **kwargs)


def _with_health(svc: Mapping[str, Any], container: Mapping[str, Any], key: str, default: str) -> dict:
    """A copy of ``svc`` whose health endpoint, with the credentials stored for it, is ``container[key]`` (or ``default``).

    The credentials stay a stored reference: ``_health_request`` puts them back when it builds the request, once, for the
    address it will send to (decision D42).
    """
    out = dict(svc)
    public, held = container.get(key), container.get(key + "_entries")
    if public or held:
        out["health_endpoint"] = public or ""
    else:
        out["health_endpoint"] = default
    if held:
        out["health_endpoint_entries"] = held
    else:
        out.pop("health_endpoint_entries", None)
    return out


class SwapRecoveryFailed(RuntimeError):
    """A swap failed, and putting back the activation the unit ran before failed too.

    The unit may be down or on the failed activation; an operator must look.
    Raised by ``swap()`` instead of returning False, so callers can tell
    "the target could not be loaded" from "the backend may now be broken".
    """

    def __init__(self, unit: str, detail: str) -> None:
        self.unit = unit
        self.detail = detail
        super().__init__(f"unit {unit!r}: swap failed and recovery failed: {detail}")


def _replace_file_atomically(path: Path, text: str) -> None:
    """Replace ``path`` with ``text``: readers see the old bytes or the new, never a mix.

    Writes a temporary file in the same directory, flushes and fsyncs it, then
    renames it over ``path``. On any failure the temporary file is removed and
    ``path`` is unchanged. The rename is then made durable with a directory
    fsync, best effort: if that fails, the new bytes are in place but the rename
    may not survive a power loss, and a warning is logged.
    """
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        _say(
            f"[lifecycle] WARN: {path} was replaced, but the directory fsync failed ({exc}); "
            "the change may not survive a power loss",
            flush=True,
        )


async def _finish_even_if_cancelled(operation: Awaitable[_T]) -> _T:
    """Await ``operation`` to its end, even if the caller is cancelled meanwhile.

    A cancelled caller keeps waiting until ``operation`` finishes, then the
    cancellation is raised. Use it for a transaction that must not stop half
    way (a changed drop-in with no restart, or a restart with no rollback).
    """
    task = asyncio.ensure_future(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled():
            task.exception()  # retrieved; the operation logged its own failure
        raise asyncio.CancelledError
    return task.result()


# ---------------------------------------------------------------------------
# SwapContext — engine-agnostic state passed from ensure_target into swap()
# ---------------------------------------------------------------------------

@dataclass
class SwapContext:
    """Engine-agnostic context the caller supplies to driver.swap().

    The driver uses this to apply the already-loaded short-circuit and
    pin-loaded policy WITHOUT requiring the driver to know about any engine's
    probe functions.  The caller (ensure_target) collects the current state
    once and passes it in.

    Fields
    ------
    loaded_model:
        Model currently loaded on the backend (from the relevant probe), or
        None if nothing is loaded / backend is unreachable.
    target_model:
        The model we want loaded after the swap.  The driver uses this for the
        already-loaded comparison instead of inferring it from activation.
    loaded_aux:
        Currently-loaded aux file (mmproj) for drivers that support aux, or
        None.  Ignored by drivers that have no aux concept.
    target_aux:
        Desired aux file (mmproj) after the swap, or None for text-only.
        Ignored by drivers that have no aux concept.
    pin_loaded:
        If True the driver must NOT restart the service when there is a
        mismatch — warn once and return True (serve with whatever is loaded).
    target_profile:
        Optional named engine profile selected by model data. For systemd
        activations the profile is part of the loaded identity: matching the
        model and aux file is not enough to short-circuit when the managed
        drop-in was written for a different profile.
    """

    loaded_model: Optional[str]
    target_model: str
    loaded_aux: Optional[str] = None
    target_aux: Optional[str] = None
    pin_loaded: bool = False
    target_profile: Optional[str] = None

    # Per-SwapContext set tracking which models we have already warned about so
    # the warn-once behaviour is mirrored faithfully without needing a global
    # set in proxy.py.  In practice ensure_target creates a fresh SwapContext
    # per call, so the global proxy._pin_mismatch_warned set carries across
    # calls — but the driver only has this one call to emit the warning.
    # We handle warn-once by delegating the warning-set to the caller via the
    # `warned_models` parameter of the driver's swap method.  See SystemdDriver.
    pass


# ---------------------------------------------------------------------------
# Health states & process states (§3.1 vocabulary)
# ---------------------------------------------------------------------------

class HealthState:
    HEALTHY   = "healthy"
    DEGRADED  = "degraded"
    UNHEALTHY = "unhealthy"
    UNKNOWN   = "unknown"


class ProcessState:
    UNKNOWN   = "unknown"
    STOPPED   = "stopped"
    STARTING  = "starting"
    RUNNING   = "running"
    DRAINING  = "draining"
    SWAPPING  = "swapping"
    FAILED    = "failed"
    UNMANAGED = "unmanaged"


# ---------------------------------------------------------------------------
# Protocol (§3.1 minimal interface)
# ---------------------------------------------------------------------------

@runtime_checkable
class LifecycleDriver(Protocol):
    """Minimal interface every driver must satisfy."""

    async def ensure_ready(self, svc: Mapping[str, Any], timeout_s: float) -> bool:
        """Ensure the backend is reachable and ready to serve requests.

        Returns True if the backend is healthy, False if unreachable/failed.
        Managed drivers (docker, systemd) may start the process first.
        """
        ...

    def stop(self, svc: Mapping[str, Any]) -> None:
        """Stop the backend (no-op for unmanaged drivers)."""
        ...

    async def status(self, svc: Mapping[str, Any]) -> str:
        """Return a ProcessState string."""
        ...

    async def health(self, svc: Mapping[str, Any]) -> str:
        """Return a HealthState string (always safe to call)."""
        ...

    async def preflight(self, svc: Mapping[str, Any]) -> Optional[str]:
        """Read-only pre-flight check. Returns a warning string or None."""
        ...

    def build_activation(
        self,
        svc: Mapping[str, Any],
        *,
        model: str,
        aux: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> Optional[dict]:
        """OPTIONAL — single-slot drivers only.  Build and precheck the activation dict.

        The activation dict is the resolved per-model block passed to swap():
          - systemd (dropin-env-restart): {"env": {KEY: VALUE, ...},
                                           "profile": str | None}
          - http-load-unload:             {"model_name": str}

        Reads all engine-shaped knowledge (env key names, load body key, precheck
        type) from ``driver_config`` so that no engine literals appear in the
        caller (ensure_target).

        Returns the activation dict on success, or None if a precheck fails
        (e.g. the requested GGUF path does not exist on disk).

        ExternalDriver / DockerDriver do NOT implement this; supports_swap()
        gates the call so they are never reached in normal operation.
        """
        ...

    async def swap(
        self,
        svc: Mapping[str, Any],
        activation: Mapping[str, Any],
        ctx: Optional[SwapContext] = None,
        warned_models: Optional[set] = None,
    ) -> bool:
        """OPTIONAL — single-slot drivers only.  Make `activation` the loaded model.

        `activation` is the resolved per-model block:
          - systemd (dropin-env-restart): {"env": {KEY: VALUE, ...}}
          - http-load-unload:             {"model_name": str, "params": {...}}

        `ctx` carries the engine-agnostic state needed to short-circuit when
        the target is already loaded, or to skip the restart when pin_loaded
        is set.  When None the driver falls back to its own runtime checks
        (backward-compatible with existing tests that don't pass ctx).

        `warned_models` is the caller-owned set used for warn-once behaviour
        under pin_loaded.  Pass proxy._pin_mismatch_warned (or a test set) so
        the warning fires at most once per model path across calls.  If None a
        fresh set is used (so warnings always fire — safe for isolated tests).

        Returns True iff the engine is serving the target after the swap.
        Raises SwapRecoveryFailed if the swap failed and the driver could not
        put back the previous activation either.
        ExternalDriver / DockerDriver do NOT implement this (no single slot).
        Callers MUST check supports_swap(driver) before calling this method.
        """
        ...

    def swap_required(
        self,
        svc: Mapping[str, Any],
        activation: Mapping[str, Any],
        ctx: SwapContext,
    ) -> bool:
        """OPTIONAL — swap drivers only. Would ``swap(svc, activation, ctx=ctx)``
        restart or reload the engine?

        False when ``swap`` would short-circuit (already loaded) or skip the
        switch (pin_loaded). No side effects. Callers use it to let requests in
        flight finish before a swap interrupts them.
        """
        ...


def supports_swap(driver: Any) -> bool:
    """Return True if the driver implements the optional swap() method.

    Dispatch branches on this flag rather than isinstance/engine literals.
    Only SystemdDriver and HttpLoadUnloadDriver set _SWAPPABLE = True.
    """
    return bool(getattr(driver, "_SWAPPABLE", False))


# ---------------------------------------------------------------------------
# Shared health-check helper
# ---------------------------------------------------------------------------

def engine_read_request(
    service: Mapping[str, Any], endpoint: str, *, fallback_root: str = "", db_path: Optional[Path] = None,
) -> Optional[tuple[str, dict[str, str]]]:
    """The URL and headers of a read-only GET at a service endpoint, from its saved connection.

    ``service`` is a saved service record (``config`` plus ``secret_refs``) or
    the flat runtime backend dict the drivers receive (its ``config`` only).

    The scheme, address, path prefix, plain headers and inference credential
    come from the same resolution as the final inference request. This GET
    reads what inference reads (a health or model-list path), so only the
    inference credential, bound to its origin, may go with it; control
    credentials never do. ``endpoint`` is written from the server root, like
    ``health_endpoint``: ``/v1/...`` joins the protocol base, so a base that
    ends in /v1 is not doubled. Health paths keep the saved explicit base URL
    or the host/port root; other read paths join that base without /v1.
    Legacy records retain their original root-relative, keyless probes.
    A missing inference key does not prevent an unauthenticated probe.
    """
    from gateway import admin_store, service_registry
    from gateway.engine_check import join_url
    from gateway.engine_connection import InferenceConnectionError, inference_connection

    record = service if isinstance(service.get("config"), Mapping) else {
        "config": service, "secret_refs": service.get("secret_refs") or {},
    }
    config = record["config"]
    # Existing transport probes keep their root-relative paths and carry no
    # inference credential. A saved engine-page connection opts into the
    # protocol prefix, safe headers and origin-bound inference credential.
    if not config.get("probe_with_inference_connection"):
        root = fallback_root
        if not root:
            root = service_registry.host_port_origin(config)
        return (f"{root.rstrip('/')}/{endpoint.lstrip('/')}", {}) if root else None
    if not fallback_root:
        fallback_root = service_registry.host_port_origin(config)
    try:
        connection = inference_connection(
            record, "", fallback_address=f"{fallback_root}/v1" if fallback_root else "",
            fallback_timeout=0.0, db_path=db_path or admin_store.DB_PATH, env=get_env, allow_unavailable_key=True,
        )
    except InferenceConnectionError:
        return None
    base = connection.url
    if not base:
        return None
    from gateway.engine_readiness import record_readiness_path

    if endpoint == record_readiness_path(config):
        # The readiness path the record's definition declares is a server-root path, whatever its first segment: it
        # already holds the saved base path, so it is never joined onto the base a second time.
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(base)
        url = urlunsplit((parts.scheme, parts.netloc, "", "", "")) + endpoint
    elif endpoint == "/v1" or endpoint.startswith("/v1/"):
        from urllib.parse import urlsplit, urlunsplit
        base_path = urlsplit(base).path.rstrip("/")
        if base_path and (endpoint == base_path or endpoint.startswith(base_path + "/")):
            # A server-root path that already names the saved protocol base (a stored readiness path such as
            # /v1/openai/models under /v1/openai) is not joined onto it a second time.
            parts = urlsplit(base)
            url = urlunsplit((parts.scheme, parts.netloc, "", "", "")) + endpoint
        else:
            # A legacy root URL names no protocol path. Its declared endpoint
            # already supplies /v1; a saved protocol base replaces that prefix.
            path = endpoint.removeprefix("/v1") if base_path.strip("/") else endpoint
            url = join_url(base, path)
    elif endpoint == str(config.get("health_endpoint") or "/health"):
        # A connection save adds safe headers/auth, but must not move existing
        # health endpoints. Explicit base URLs retain their entire path;
        # host/port records historically probe from the server root.
        from urllib.parse import urlsplit, urlunsplit
        explicit_base = config.get("base_url") or config.get("api_base") or config.get("default_base_url")
        parts = urlsplit(base)
        health_base = base if explicit_base else urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        url = join_url(health_base, endpoint)
    else:
        url = join_url(base.removesuffix("/v1"), endpoint)
    return url, {name: value for name, value in connection.headers.items() if name != "content-type"}


def _health_request(svc: Mapping[str, Any]) -> Optional[tuple[str, dict[str, str]]]:
    """The URL and headers of a service's health read, with the credentials stored for its health endpoint put back.

    The request is built once. The credentials are attached to the address ``engine_read_request`` returns, they are put
    back only when that address has the origin they were stored for, and that address is the one returned: nothing is read
    again between the check and the send. A credential that cannot be read, or that belongs to another origin, gives the
    default path with nothing secret in it.
    """
    seen: list[Optional[tuple[str, dict[str, str]]]] = []

    def dial(text: str) -> str:
        request = engine_read_request(svc, text)
        seen.append(request)
        return request[0] if request else ""

    try:
        address = runtime_secrets.url(svc, "health_endpoint", dial=dial)
    except runtime_secrets.SecretUnavailable:
        return engine_read_request(svc, "/health")
    if not seen:  # the service names no health endpoint
        return engine_read_request(svc, "/health")
    return (address, seen[-1][1]) if seen[-1] else None


def _get_kwargs(headers: Mapping[str, str], **kwargs: Any) -> dict[str, Any]:
    """Pass headers only when there are some, so a plain service's call is unchanged."""
    return {**({"headers": dict(headers)} if headers else {}), **kwargs}


async def _poll_health(svc: Mapping[str, Any], timeout_s: float) -> bool:
    """Poll the backend health endpoint until it responds 200 or timeout_s elapses.

    Reads health_endpoint and the connection (see engine_read_request) from
    the svc (config["backends"][id]) dict. Polls every 0.5 s. Returns False
    immediately when the svc has no usable address.
    """
    from gateway.remote_engine import refuse_unbound
    refuse_unbound(svc)
    from gateway.engine_contract_view import observations_config

    if observations_config(svc).get("process_ready"):
        from gateway.engine_observations import ObservationReader

        reader = ObservationReader()
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            result = await reader.read(svc, "process_ready")
            if result.known and result.value is True:
                return True
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(min(0.5, deadline - asyncio.get_running_loop().time()))

    import httpx  # local import to avoid circular at module level

    request = _health_request(svc)
    if request is None:
        return False
    url, headers = request
    # Only a record with no readiness of its own (no process_ready, no health_endpoint) may fall back.
    fallback = _fallback_request(svc, _declared_fallback_path(svc) or "") if _may_fall_back(svc) else None

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    interval = 0.5
    while True:
        # Every check reads the default health route first. Only a 404 in this same check (the route is absent, not
        # a 5xx, 401, 403 or timeout) moves it to the route the engine's definition declares. Nothing is remembered:
        # an engine whose /health later answers 503 is not ready, whatever the declared route says.
        try:
            async with engine_egress.async_client() as client:
                kwargs = _get_kwargs(headers, timeout=min(interval * 2, 5.0), extensions=engine_egress.probe())
                resp = await client.get(url, **kwargs)
                if resp.status_code == 200:
                    return True
                if resp.status_code == 404 and fallback is not None and fallback[0] != url:
                    alt_url, alt_headers = fallback
                    resp = await client.get(alt_url, **_get_kwargs(alt_headers, timeout=min(interval * 2, 5.0), extensions=engine_egress.probe()))
                    if resp.status_code == 200:
                        return True
        except Exception:
            pass
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval)


def _may_fall_back(svc: Mapping[str, Any]) -> bool:
    """True when ``svc`` has no declared readiness of its own: no health_endpoint, and it names a definition."""
    return not svc.get("health_endpoint") and bool(svc.get("definition"))


def _declared_fallback_path(svc: Mapping[str, Any]) -> Optional[str]:
    from gateway.engine_readiness import record_readiness_path

    return record_readiness_path(svc)


def _fallback_request(svc: Mapping[str, Any], path: str) -> Optional[tuple[str, dict[str, str]]]:
    """The readiness read at ``path``, built like every other probe of the record (``engine_read_request``)."""
    if not path:
        return None
    return _health_request({**svc, "health_endpoint": path})


def readiness_failure_text(svc: Mapping[str, Any]) -> Optional[str]:
    """What to tell a client when an engine the gateway does not start fails its readiness check.

    ``None`` for any driver that starts the engine (its failure is a failed start). The text names the path read,
    never the address or its credentials.
    """
    if not isinstance(svc, Mapping) or process_config_driver(svc) in ("docker", "command", "process", "systemd", "http-load-unload"):
        return None
    from gateway.remote_engine import refuse_unbound
    refuse_unbound(svc)
    from gateway.engine_contract_view import observations_config

    if observations_config(svc).get("process_ready"):
        return "the engine did not report ready (its process_ready observation)"
    request = _health_request(svc)
    from urllib.parse import urlsplit

    path = urlsplit(request[0]).path if request else ""
    where = f" (GET {path})" if path else ""
    declared = _declared_fallback_path(svc) if _may_fall_back(svc) else None
    if path and declared and declared != path:
        where = f" (GET {path}, then GET {declared} if that is absent)"
    return f"the engine did not answer its readiness check{where}"


# How long a process the gateway starts may take to answer when its record names no time (its definition usually does).
OWNED_PROCESS_READY_S = 120


def start_limit_s(svc: Mapping[str, Any]) -> Any:
    """The time a start of this record may take, for the Start button and for work that needs the engine, or ``None``
    when the record names none and something else starts it."""
    from gateway.engine_contract_view import process_config

    process = process_config(svc)
    if process.get("driver") == "process":
        return process.get("ready_timeout_s", OWNED_PROCESS_READY_S)
    declared = process.get("ready_timeout_s")
    return declared if declared is not None else ((svc.get("lifecycle") or {}).get("driver_config") or {}).get("health_timeout_s")


def process_config_driver(svc: Mapping[str, Any]) -> str:
    from gateway.engine_contract_view import process_config

    return str(process_config(svc).get("driver") or "none").strip().lower()


# ---------------------------------------------------------------------------
# ExternalDriver — the default (managed: false, existing always-on backends)
# ---------------------------------------------------------------------------

class ExternalDriver:
    """Driver for always-on backends the operator manages externally.

    ensure_ready  = health GET; no process spawn, ever.
    stop          = no-op.
    preflight     = no-op.

    ``owns_process`` is False: the owner's start, stop and restart answer ``not_managed`` instead of
    pretending to act (gateway/engine_lifecycle.py). A driver that starts and stops its engine says
    nothing, and the owner action treats a missing attribute as True.
    """

    owns_process = False

    # A short timeout for the initial health check is intentional: external
    # backends are expected to already be running, so if they don't respond
    # quickly the call should fail fast rather than block the request path.
    _DEFAULT_HEALTH_TIMEOUT_S: float = 5.0

    async def ensure_ready(self, svc: Mapping[str, Any], timeout_s: float) -> bool:
        """Health-check the backend.  Never spawns a process."""
        from gateway.remote_engine import refuse_unbound
        refuse_unbound(svc)
        effective_timeout = min(timeout_s, self._DEFAULT_HEALTH_TIMEOUT_S)
        return await _poll_health(svc, effective_timeout)

    def stop(self, svc: Mapping[str, Any]) -> None:
        """No-op: we do not own this backend."""

    async def status(self, svc: Mapping[str, Any]) -> str:
        ok = await _poll_health(svc, self._DEFAULT_HEALTH_TIMEOUT_S)
        if ok:
            return ProcessState.RUNNING
        return ProcessState.UNMANAGED

    async def health(self, svc: Mapping[str, Any]) -> str:
        ok = await _poll_health(svc, self._DEFAULT_HEALTH_TIMEOUT_S)
        return HealthState.HEALTHY if ok else HealthState.UNHEALTHY

    async def preflight(self, svc: Mapping[str, Any]) -> Optional[str]:
        """No read-only check available for an external process."""
        return None

    def build_activation(
        self,
        svc: Mapping[str, Any],
        *,
        model: str,
        aux: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> Optional[dict]:
        """No-op: ExternalDriver does not support swap; returns empty dict."""
        return {}


# ---------------------------------------------------------------------------
# DockerDriver — drives a container the operator already created
# ---------------------------------------------------------------------------

class DockerDriver:
    """Driver for backends running inside a Docker container.

    Required driver_config key: ``container`` — the Docker container name or id.
    Optional: ``compose_file`` + ``compose_service`` to use docker compose.

    Boundary (§3.3):
    - NEVER `docker run`, `docker pull`, `docker build`.
    - NEVER removes or recreates a container.
    - `start`/`stop` only drive a container that already exists.
    """

    _DOCKER_POLL_INTERVAL_S: float = 1.0
    _DOCKER_CMD_TIMEOUT_S: float = 30.0

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def ensure_ready(self, svc: Mapping[str, Any], timeout_s: float) -> bool:
        """Start the container (if needed) then poll health until ready."""
        from gateway.remote_engine import refuse_unbound
        refuse_unbound(svc)
        driver_cfg = self._driver_config(svc)
        ok = await self._start(driver_cfg)
        if not ok:
            return False
        return await _poll_health(svc, timeout_s)

    def stop(self, svc: Mapping[str, Any]) -> None:
        """Stop the container synchronously."""
        driver_cfg = self._driver_config(svc)
        cmd = self._stop_cmd(driver_cfg)
        try:
            subprocess.run(
                cmd,
                timeout=self._DOCKER_CMD_TIMEOUT_S,
                check=False,
                capture_output=True,
            )
        except Exception:
            pass  # best-effort

    async def status(self, svc: Mapping[str, Any]) -> str:
        driver_cfg = self._driver_config(svc)
        running = await self._is_running(driver_cfg)
        if running is None:
            return ProcessState.UNKNOWN
        if running:
            ok = await _poll_health(svc, self._DOCKER_POLL_INTERVAL_S)
            return ProcessState.RUNNING if ok else ProcessState.STARTING
        return ProcessState.STOPPED

    async def health(self, svc: Mapping[str, Any]) -> str:
        driver_cfg = self._driver_config(svc)
        running = await self._is_running(driver_cfg)
        if not running:
            return HealthState.UNHEALTHY
        ok = await _poll_health(svc, self._DOCKER_POLL_INTERVAL_S)
        return HealthState.HEALTHY if ok else HealthState.DEGRADED

    async def preflight(self, svc: Mapping[str, Any]) -> Optional[str]:
        """Read-only: docker inspect to confirm container exists."""
        driver_cfg = self._driver_config(svc)
        container = driver_cfg.get("container")
        if not container:
            return "docker driver_config.container is required but not set"
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["docker", "inspect", "--format", "{{.Name}}", container],
                capture_output=True,
                timeout=self._DOCKER_CMD_TIMEOUT_S,
                check=False,
            )
            if result.returncode != 0:
                return (
                    f"docker inspect '{container}' failed (container may not exist): "
                    f"{log_scrub.describe_bytes(result.stderr, 'docker wrote')}"
                )
        except FileNotFoundError:
            return "docker executable not found; DockerDriver requires Docker to be installed"
        except Exception as exc:
            return f"docker inspect error: {exc}"
        return None

    def build_activation(
        self,
        svc: Mapping[str, Any],
        *,
        model: str,
        aux: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> Optional[dict]:
        """No-op: DockerDriver does not support swap; returns empty dict."""
        return {}

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _driver_config(svc: Mapping[str, Any]) -> Mapping[str, Any]:
        lifecycle = svc.get("lifecycle") or {}
        if isinstance(lifecycle, Mapping):
            return lifecycle.get("driver_config") or {}
        return {}

    def _start_cmd(self, driver_cfg: Mapping[str, Any]) -> list[str]:
        """Build the `docker start` or `docker compose up -d` command.

        Never produces `docker run`, `docker pull`, or `docker build`.
        """
        compose_file = driver_cfg.get("compose_file")
        compose_svc = driver_cfg.get("compose_service")
        container = driver_cfg.get("container")

        if compose_file and compose_svc:
            cmd = ["docker", "compose", "-f", compose_file, "up", "-d", compose_svc]
        elif compose_svc:
            cmd = ["docker", "compose", "up", "-d", compose_svc]
        elif container:
            cmd = ["docker", "start", container]
        else:
            raise ValueError(
                "DockerDriver requires driver_config.container or "
                "driver_config.compose_service to be set"
            )
        return cmd

    def _stop_cmd(self, driver_cfg: Mapping[str, Any]) -> list[str]:
        compose_file = driver_cfg.get("compose_file")
        compose_svc = driver_cfg.get("compose_service")
        container = driver_cfg.get("container")

        if compose_file and compose_svc:
            return ["docker", "compose", "-f", compose_file, "stop", compose_svc]
        if compose_svc:
            return ["docker", "compose", "stop", compose_svc]
        if container:
            return ["docker", "stop", container]
        return []

    async def _start(self, driver_cfg: Mapping[str, Any]) -> bool:
        """Run `docker start` (or compose up) in a thread to avoid blocking the event loop."""
        try:
            cmd = self._start_cmd(driver_cfg)
        except ValueError:
            return False

        def _run() -> bool:
            try:
                result = subprocess.run(
                    cmd,
                    timeout=self._DOCKER_CMD_TIMEOUT_S,
                    check=False,
                    capture_output=True,
                )
                return result.returncode == 0
            except Exception:
                return False

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _run)

    async def _is_running(self, driver_cfg: Mapping[str, Any]) -> Optional[bool]:
        """Return True/False/None (None = inspect failed)."""
        container = driver_cfg.get("container")
        if not container:
            return None

        def _inspect() -> Optional[bool]:
            try:
                result = subprocess.run(
                    ["docker", "inspect", "--format", "{{.State.Running}}", container],
                    capture_output=True,
                    timeout=self._DOCKER_CMD_TIMEOUT_S,
                    check=False,
                )
                if result.returncode != 0:
                    return None
                return result.stdout.decode().strip() == "true"
            except Exception:
                return None

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _inspect)


# ---------------------------------------------------------------------------
# CommandDriver — drive a service via operator-declared shell commands
# ---------------------------------------------------------------------------

class CommandDriver:
    """Drive a backend via operator-declared start/stop/status commands.

    The OS-agnostic, supervisor-agnostic escape hatch. The operator wraps
    WHATEVER manages their process — systemd, supervisord, s6, runit, PM2, a
    bare ``nohup``, a Windows ``sc``/``nssm``, even ``ssh host 'systemctl ...'``
    for a remote engine — as plain commands in ``driver_config``. This driver
    knows nothing about which supervisor it is talking to; it just runs the
    commands the operator gave it. That is the whole point: it adds zero
    engine- or OS-specific knowledge to the gateway (the binding principle —
    track engines as DATA, never as CODE), yet covers every platform a single
    coupled SystemdDriver could not.

    driver_config keys (all DATA, operator-authored):
      - ``start``  (required): command to start the service. String (parsed with
        shlex) or an argv list. Run only when ``status`` reports not-running
        (or when no ``status`` is given).
      - ``stop``   (optional): command to stop the service. Used by stop().
      - ``status`` (optional): command whose exit code 0 means "running",
        non-zero means "not running". When absent, ensure_ready runs ``start``
        unconditionally (it must be idempotent — most supervisor "start"/"up"
        verbs are) and relies on the health poll for readiness.
      - ``cwd``    (optional): working directory for the commands.
      - ``env``    (optional): dict of extra environment variables (merged over
        the current environment) for the commands.
      - ``timeout_s`` (optional, default 30): per-command timeout.

    Boundary: like ExternalDriver/DockerDriver this is a process-lifecycle
    driver — it does NOT support model swap (no single-slot semantics), so
    build_activation returns {} and supports_swap() is False for it.

    Ownership: the operator (and their supervisor) own the process's existence
    and crash-restart policy. The gateway only drives start/stop/status — it
    never daemonizes, never owns a PID, never resurrects a crashed process. If
    ``start`` backgrounds a process and the gateway exits, that process is the
    supervisor's to manage, exactly as the operator configured.
    """

    _DEFAULT_CMD_TIMEOUT_S: float = 30.0

    def __init__(self, *, commands_allowed: Callable[[], bool] | None = None) -> None:
        from gateway.engine_process import _operator_allows_commands

        self._commands_allowed = commands_allowed or _operator_allows_commands

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def ensure_ready(self, svc: Mapping[str, Any], timeout_s: float) -> bool:
        """Start the service (if status says it isn't running) then poll health."""
        from gateway.remote_engine import refuse_unbound
        refuse_unbound(svc)
        if not self._commands_allowed():
            return False
        driver_cfg = self._driver_config(svc)
        if not self._command(driver_cfg, "start"):
            return False

        running = await self._status_ok(driver_cfg)
        if running is False:
            started = await self._run(driver_cfg, "start")
            if not started:
                return False
        # running is True  -> already up, skip start; just poll health.
        # running is None   -> no status command; start already ran above only
        #   if running is False, so when None we DID NOT start. Start now
        #   (idempotently) since we cannot tell — most "start"/"up" verbs are
        #   idempotent, and the health poll is the real readiness gate.
        elif running is None:
            started = await self._run(driver_cfg, "start")
            if not started:
                return False

        return await _poll_health(svc, timeout_s)

    def stop(self, svc: Mapping[str, Any]) -> None:
        """Run the operator's stop command synchronously (best-effort)."""
        if not self._commands_allowed():
            return
        driver_cfg = self._driver_config(svc)
        argv = self._command(driver_cfg, "stop")
        if not argv:
            return
        try:
            subprocess.run(
                argv,
                cwd=driver_cfg.get("cwd") or None,
                env=self._env(driver_cfg),
                timeout=self._timeout(driver_cfg),
                check=False,
                capture_output=True,
            )
        except Exception:
            pass  # best-effort; the operator's supervisor owns the process

    async def status(self, svc: Mapping[str, Any]) -> str:
        if not self._commands_allowed():
            return ProcessState.UNKNOWN
        driver_cfg = self._driver_config(svc)
        running = await self._status_ok(driver_cfg)
        if running is None:
            # No status command — fall back to a health probe for a useful answer.
            ok = await _poll_health(svc, self._DEFAULT_CMD_TIMEOUT_S)
            return ProcessState.RUNNING if ok else ProcessState.UNMANAGED
        if running:
            ok = await _poll_health(svc, 1.0)
            return ProcessState.RUNNING if ok else ProcessState.STARTING
        return ProcessState.STOPPED

    async def health(self, svc: Mapping[str, Any]) -> str:
        ok = await _poll_health(svc, 1.0)
        return HealthState.HEALTHY if ok else HealthState.UNHEALTHY

    async def preflight(self, svc: Mapping[str, Any]) -> Optional[str]:
        """Read-only: confirm a start command is configured."""
        if not self._commands_allowed():
            return "Allow Azizam to run commands on this computer is off"
        driver_cfg = self._driver_config(svc)
        if not self._command(driver_cfg, "start"):
            return "command driver_config.start is required but not set"
        return None

    def build_activation(
        self,
        svc: Mapping[str, Any],
        *,
        model: str,
        aux: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> Optional[dict]:
        """No-op: CommandDriver does not support swap; returns empty dict."""
        return {}

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _driver_config(svc: Mapping[str, Any]) -> Mapping[str, Any]:
        from gateway.engine_contract_view import process_config

        process = process_config(svc)
        if isinstance(svc.get("process"), Mapping) and process.get("driver") == "command":
            return {**process, "_v2": True}
        lifecycle = svc.get("lifecycle") or {}
        if isinstance(lifecycle, Mapping):
            return lifecycle.get("driver_config") or {}
        return {}

    @staticmethod
    def _command(driver_cfg: Mapping[str, Any], key: str) -> list[str]:
        """Resolve a command from driver_config[key] into an argv list.

        Accepts either a string (parsed with shlex.split — POSIX rules) or an
        already-split argv list. Returns [] when the key is absent/empty.
        No shell is ever invoked (shell=False), so operator commands are not
        subject to shell-injection from interpolated values.
        """
        import shlex

        raw = driver_cfg.get(key)
        if not raw:
            return []
        if driver_cfg.get("_v2") and not (
            isinstance(raw, list) and raw and all(
                (isinstance(part, str) and part and "\x00" not in part) or runtime_secrets.secret_refs.is_secret_entry(part)
                for part in raw)
        ):
            return []
        if isinstance(raw, str):
            return shlex.split(raw)
        if isinstance(raw, (list, tuple)):
            try:
                return runtime_secrets.argv(raw)
            except runtime_secrets.SecretUnavailable:
                return []  # a secret that cannot be read means the command is not run, never run with a part missing
        return []

    @classmethod
    def _timeout(cls, driver_cfg: Mapping[str, Any]) -> float:
        try:
            return float(driver_cfg.get("timeout_s") or cls._DEFAULT_CMD_TIMEOUT_S)
        except (TypeError, ValueError):
            return cls._DEFAULT_CMD_TIMEOUT_S

    @staticmethod
    def _env(driver_cfg: Mapping[str, Any]) -> Optional[dict]:
        from gateway.engine_process import inherited_command_environment

        extra = driver_cfg.get("env")
        if not isinstance(extra, Mapping):
            return inherited_command_environment() if driver_cfg.get("_v2") else None
        merged = inherited_command_environment() if driver_cfg.get("_v2") else dict(os.environ)
        merged.update(runtime_secrets.env_mapping(extra))
        return merged

    async def _status_ok(self, driver_cfg: Mapping[str, Any]) -> Optional[bool]:
        """Return True/False if a status command is configured, else None.

        True  = status command exited 0 (running).
        False = status command exited non-zero (not running).
        None  = no status command configured (caller decides).
        """
        argv = self._command(driver_cfg, "status")
        if not argv:
            return None

        def _run_status() -> Optional[bool]:
            try:
                result = subprocess.run(
                    argv,
                    cwd=driver_cfg.get("cwd") or None,
                    env=self._env(driver_cfg),
                    timeout=self._timeout(driver_cfg),
                    check=False,
                    capture_output=True,
                )
                return result.returncode == 0
            except Exception:
                return None

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _run_status)

    async def _run(self, driver_cfg: Mapping[str, Any], key: str) -> bool:
        """Run the command at driver_config[key] in a thread; True iff exit 0."""
        argv = self._command(driver_cfg, key)
        if not argv:
            return False

        def _exec() -> bool:
            try:
                result = subprocess.run(
                    argv,
                    cwd=driver_cfg.get("cwd") or None,
                    env=self._env(driver_cfg),
                    timeout=self._timeout(driver_cfg),
                    check=False,
                    capture_output=True,
                )
                return result.returncode == 0
            except Exception:
                return False

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _exec)


# ---------------------------------------------------------------------------
# Params-provider registry (option A from LIFECYCLE_DRIVER_PORT.md §3.2)
#
# Maps a string name to a callable (svc) -> dict of extra load-body params.
# The name lives in driver_config.load_body_params (pure data — the driver
# never knows what engine it is talking to).
# ---------------------------------------------------------------------------

PARAMS_PROVIDERS: dict[str, Callable[[Mapping[str, Any]], dict]] = {}


def register_params_provider(name: str, fn: Callable[[Mapping[str, Any]], dict]) -> None:
    """Register a named params-provider for HttpLoadUnloadDriver."""
    PARAMS_PROVIDERS[name] = fn


# ---------------------------------------------------------------------------
# systemd probes off the event loop
# ---------------------------------------------------------------------------

# Probes run on these worker threads, with the stdlib spawn (a vfork, which copies no page tables).
# A spawn on the loop thread is different: uvloop forks the whole gateway there, which takes about
# 0.05 ms per MB of resident memory, and the loop is blocked for all of it.
_PROBE_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="systemd-probe")
_PROBE_TIMEOUT_S = 5.0

_SYSTEMD_PROCESS_STATE = {
    "active": ProcessState.RUNNING,
    "activating": ProcessState.STARTING,
    "deactivating": ProcessState.DRAINING,
    "failed": ProcessState.FAILED,
    "inactive": ProcessState.STOPPED,
}


def _run_probe(argv: list[str]) -> bytes | None:
    """Run one systemctl command and return its stdout, or None when it cannot run or hangs."""
    try:
        return subprocess.run(argv, capture_output=True, timeout=_PROBE_TIMEOUT_S, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _unit_states(scope_flag: list[str], units: list[str]) -> dict[str, str]:
    """`systemctl is-active` for several units in one call. It prints one state per unit, in order."""
    out = _run_probe(["systemctl", *scope_flag, "is-active", "--", *units]) or b""
    states = out.decode(errors="ignore").split()
    return dict(zip(units, (state.lower() for state in states))) if len(states) == len(units) else {}


def _process_state(systemd_state: str | None) -> str:
    return _SYSTEMD_PROCESS_STATE.get(systemd_state or "", ProcessState.UNMANAGED)


# ---------------------------------------------------------------------------
# SystemdDriver — dropin-env-restart swap strategy
# ---------------------------------------------------------------------------

class SystemdDriver:
    """Drive a systemd unit the operator already wrote.

    swap()       → write a drop-in env override → daemon-reload → restart → poll;
                   on failure, restore the previous drop-in and restart on it.
    stop()       → systemctl stop <unit>  (only fires when idle_timeout_s > 0).
    ensure_ready → systemctl start <unit> then poll health.

    driver_config keys
    ------------------
    scope            : "user" | "system"  (→ --user flag)
    unit             : operator-written unit name (e.g. "local-llm.service")
    dropin           : drop-in filename to write (e.g. "20-model.conf")
    swap_strategy    : must be "dropin-env-restart" (only strategy today)
    health_endpoint  : GET path to poll after restart (e.g. "/v1/models")
    health_timeout_s : poll budget in seconds (default: 60)

    Boundary (§0):
    - NEVER modifies the unit file itself.
    - ONLY writes the single declared drop-in path.
    - NEVER installs, builds, or provisions anything.
    """

    _SWAPPABLE = True
    _SYSTEMCTL_TIMEOUT_S: float = 30.0
    # daemon-reload, restart and start wait for systemd's job; 120 s is longer
    # than systemd's default 90 s start timeout, so only a hung call trips it.
    _SYSTEMCTL_JOB_TIMEOUT_S: float = 120.0
    _DEFAULT_HEALTH_TIMEOUT_S: float = 60.0

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def ensure_ready(self, svc: Mapping[str, Any], timeout_s: float) -> bool:
        """Start the unit (if not running) then poll health."""
        from gateway.remote_engine import refuse_unbound
        refuse_unbound(svc)
        dc = self._driver_config(svc)
        scope_flag = self._scope_flag(dc)
        unit = dc.get("unit", "")
        if not unit:
            return False
        cmd = ["systemctl"] + scope_flag + ["start", unit]
        ok = await self._run_systemctl(cmd)
        if not ok:
            return False
        health_ep = dc.get("health_endpoint") or "/health"
        svc_for_poll = self._svc_with_health_endpoint(svc, health_ep)
        return await _poll_health(svc_for_poll, timeout_s)

    def stop(self, svc: Mapping[str, Any]) -> None:
        """Stop the unit synchronously (best-effort; no-raise)."""
        dc = self._driver_config(svc)
        scope_flag = self._scope_flag(dc)
        unit = dc.get("unit", "")
        if not unit:
            return
        cmd = ["systemctl"] + scope_flag + ["stop", unit]
        try:
            subprocess.run(
                cmd,
                timeout=self._SYSTEMCTL_TIMEOUT_S,
                check=False,
                capture_output=True,
            )
        except Exception:
            pass

    async def status(self, svc: Mapping[str, Any]) -> str:
        return (await self.statuses([svc]))[0]

    @classmethod
    async def statuses(cls, services: Sequence[Mapping[str, Any]]) -> list[str]:
        """The process state of each service, in order. Units in one scope share one `systemctl` call."""
        wanted = []  # (scope flag, unit) per service; the unit is "" when the service names none
        for svc in services:
            dc = cls._driver_config(svc)
            wanted.append((tuple(cls._scope_flag(dc)), str(dc.get("unit", "") or "")))
        units_by_scope: dict[tuple[str, ...], list[str]] = {}
        for scope, unit in wanted:
            if unit and unit not in units_by_scope.setdefault(scope, []):
                units_by_scope[scope].append(unit)
        loop = asyncio.get_running_loop()
        # A cancelled caller leaves its probe to finish on the worker; the probe has its own timeout.
        answers = await asyncio.gather(*(
            loop.run_in_executor(_PROBE_POOL, _unit_states, list(scope), units)
            for scope, units in units_by_scope.items()
        ))
        found = dict(zip(units_by_scope, answers))
        return [
            _process_state(found[scope].get(unit)) if unit else ProcessState.UNMANAGED
            for scope, unit in wanted
        ]

    async def health(self, svc: Mapping[str, Any]) -> str:
        dc = self._driver_config(svc)
        health_ep = dc.get("health_endpoint") or "/health"
        svc_for_poll = self._svc_with_health_endpoint(svc, health_ep)
        ok = await _poll_health(svc_for_poll, 3.0)
        return HealthState.HEALTHY if ok else HealthState.UNHEALTHY

    async def preflight(self, svc: Mapping[str, Any]) -> Optional[str]:
        dc = self._driver_config(svc)
        unit = dc.get("unit", "")
        if not unit:
            return "systemd driver_config.unit is required but not set"
        return None

    def build_activation(
        self,
        svc: Mapping[str, Any],
        *,
        model: str,
        aux: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> Optional[dict]:
        """Build the activation dict for a dropin-env-restart swap from driver_config.

        Reads the env key names from ``driver_config.activation_env_keys``
        (mapping of ``{model: <ENV_VAR>, aux: <ENV_VAR>}``) so that LLAMA_BEE_*
        names are data, not code.

        Declarative ``file_constraints`` guard activation before any restart.
        Existing precheck selectors resolve through the release constraints table.

        A named profile is resolved only through
        ``driver_config.activation_profiles``. Unknown or malformed profiles
        fail closed. Profile env cannot overwrite the model/aux identity keys.

        Returns ``{"env": {<model_key>: model, <aux_key>: aux or "", ...},
        "profile": profile}`` for named profiles. The legacy no-profile shape
        is preserved for services that do not use profiles.
        """
        dc = self._driver_config(svc)

        # Read env key names from driver_config (pure data — no LLAMA_BEE_* in code).
        env_keys = dc.get("activation_env_keys") or {}
        model_key = str(env_keys.get("model") or "MODEL")
        aux_key = str(env_keys.get("aux") or "AUX")

        constraints = dc.get("file_constraints")
        if constraints is None and dc.get("precheck"):
            import yaml
            root = Path(__file__).resolve().parents[1] / "registry"
            document = yaml.safe_load((root / "engine_record_defaults.yml").read_text())
            constraints = document.get("activation_file_constraints", {}).get(str(dc["precheck"]).strip())
        if constraints is not None:
            from jsonschema import validate
            root = Path(__file__).resolve().parents[1] / "registry"
            schema = json.loads((root / "engine_record_defaults.schema.json").read_text())
            validate(constraints, {"$ref": "#/$defs/file_constraints", "$defs": schema["$defs"]})
            for role, value in (("model", model), ("aux", aux)):
                if role == "aux" and not value:
                    continue
                rule = constraints.get(role, {})
                valid = (not rule.get("absolute") or os.path.isabs(value))
                valid = valid and (not rule.get("exists") or os.path.exists(value))
                valid = valid and (not rule.get("suffixes") or any(value.endswith(suffix) for suffix in rule["suffixes"]))
                if not valid:
                    _say(f"[proxy] ensure_target: {role} file not found at {value}", flush=True)
                    return None

        env = {model_key: model, aux_key: aux or ""}
        if profile is None:
            return {"env": env}

        profile_name = str(profile).strip()
        profiles = dc.get("activation_profiles")
        profile_env = profiles.get(profile_name) if isinstance(profiles, Mapping) else None
        if not profile_name or not isinstance(profile_env, Mapping):
            _say(
                f"[lifecycle] SystemdDriver.build_activation: unknown activation profile "
                f"{profile_name!r}",
                flush=True,
            )
            return None
        if any(not isinstance(key, str) or not key for key in profile_env):
            _say(
                f"[lifecycle] SystemdDriver.build_activation: activation profile "
                f"{profile_name!r} contains an invalid environment key",
                flush=True,
            )
            return None
        if model_key in profile_env or aux_key in profile_env:
            _say(
                f"[lifecycle] SystemdDriver.build_activation: activation profile "
                f"{profile_name!r} may not override model/aux identity",
                flush=True,
            )
            return None
        if any(not isinstance(value, (str, int, float, bool)) for value in profile_env.values()):
            _say(
                f"[lifecycle] SystemdDriver.build_activation: activation profile "
                f"{profile_name!r} contains a non-scalar environment value",
                flush=True,
            )
            return None
        env.update({key: str(value) for key, value in profile_env.items()})
        return {"env": env, "profile": profile_name}

    async def swap(
        self,
        svc: Mapping[str, Any],
        activation: Mapping[str, Any],
        ctx: Optional[SwapContext] = None,
        warned_models: Optional[set] = None,
    ) -> bool:
        """Write drop-in → daemon-reload → restart → poll health.

        activation["env"] must be a dict of {KEY: value} pairs to write as
        Environment="KEY=value" lines in the [Service] drop-in block.

        When `ctx` is supplied, applies the already-loaded short-circuit and
        pin_loaded policy BEFORE writing anything:
          - already loaded  (model + aux both match) → return True immediately.
          - pin_loaded mismatch → warn-once (via warned_models set) + True.
          - mismatch, not pinned → proceed to drop-in write + restart (below).

        Drives the dropin-env-restart swap: write a higher-numbered systemd
        drop-in overriding the activation env keys, daemon-reload, restart the
        unit, then poll health.

        On failure (daemon-reload, restart, or health timeout) returns False
        after putting back the drop-in the unit ran before (or removing it if
        there was none) and, if the unit was already restarted, restarting it
        on that previous activation. The last working model stays loaded. If
        that rollback fails too, raises SwapRecoveryFailed.

        Drop-ins are replaced atomically (a failed write leaves the old bytes).
        Durability across a power loss is best effort: a failed directory fsync
        after the rename is logged, not treated as a failed swap. Once the
        drop-in has changed, the swap runs to its end even if the caller is
        cancelled; the cancellation is raised afterwards. It does not survive
        the gateway process exiting mid-swap. Each systemctl call is bounded by
        _SYSTEMCTL_JOB_TIMEOUT_S, so the swap (and the caller's swap lock) ends
        within about four such calls plus two health timeouts.
        """
        dc = self._driver_config(svc)
        scope_flag = self._scope_flag(dc)
        unit = dc.get("unit", "")
        dropin_name = dc.get("dropin", "20-model.conf")
        health_ep = dc.get("health_endpoint") or "/health"
        health_timeout = float(dc.get("health_timeout_s", self._DEFAULT_HEALTH_TIMEOUT_S))

        if not unit:
            return False

        dropin_path = self._dropin_path(dc)
        dropin_text = self._dropin_text(activation)

        # --- SwapContext policy (already-loaded short-circuit + pin) ----------
        if ctx is not None:
            target = ctx.target_model
            if self._already_loaded(dropin_path, dropin_text, ctx):
                return True
            if ctx.pin_loaded:
                # Warn once per model path — use the caller-supplied set so
                # the warn fires at most once per model across multiple calls.
                if warned_models is None:
                    warned_models = set()
                if target not in warned_models:
                    warned_models.add(target)
                    loaded = ctx.loaded_model
                    loaded_aux_file = ctx.loaded_aux
                    target_aux_file = ctx.target_aux or None
                    _say(
                        f"[proxy] ensure_target pin_loaded_model=true: skipping switch "
                        f"(loaded={loaded}, requested={target}, "
                        f"loaded_aux={loaded_aux_file}, requested_aux={target_aux_file}); "
                        f"serving with current model",
                        flush=True,
                    )
                return True
        # --- end SwapContext policy -------------------------------------------

        # Keep the activation the unit runs now, so a failed swap can put it back.
        # None means no managed drop-in: the unit runs its base configuration.
        try:
            previous_dropin: Optional[str] = dropin_path.read_text()
        except FileNotFoundError:
            previous_dropin = None
        except OSError as e:
            # Without the old text a failure could not be undone: do not swap.
            _say(f"[lifecycle] SystemdDriver.swap: cannot read current drop-in: {e}", flush=True)
            return False

        # Once the drop-in changes, the swap must finish or roll back: a
        # requester that disconnects must not leave the new drop-in on disk
        # with the old engine stopped. Cancellation is re-raised afterwards.
        return await _finish_even_if_cancelled(self._swap_transaction(
            svc, unit, dropin_path, dropin_text, previous_dropin,
            reload_cmd=["systemctl"] + scope_flag + ["daemon-reload"],
            restart_cmd=["systemctl"] + scope_flag + ["restart", unit],
            health_ep=health_ep, health_timeout=health_timeout,
        ))

    async def _swap_transaction(
        self,
        svc: Mapping[str, Any],
        unit: str,
        dropin_path: Path,
        dropin_text: str,
        previous_dropin: Optional[str],
        *,
        reload_cmd: list[str],
        restart_cmd: list[str],
        health_ep: str,
        health_timeout: float,
    ) -> bool:
        """Write the drop-in, daemon-reload, restart, poll health; roll back on failure."""
        try:
            dropin_path.parent.mkdir(parents=True, exist_ok=True)
            _replace_file_atomically(dropin_path, dropin_text)
        except Exception as e:
            _say(f"[lifecycle] SystemdDriver.swap: failed to write drop-in (previous one kept): {e}", flush=True)
            return False

        # daemon-reload MUST precede restart.
        if not await self._run_systemctl(reload_cmd):
            await self._restore_after_failed_swap(
                svc, unit, dropin_path, previous_dropin, reload_cmd, None, health_ep, health_timeout,
            )
            return False
        if not await self._run_systemctl(restart_cmd):
            await self._restore_after_failed_swap(
                svc, unit, dropin_path, previous_dropin, reload_cmd, restart_cmd, health_ep, health_timeout,
            )
            return False

        elapsed = await self._wait_until_healthy(svc, health_ep, health_timeout)
        if elapsed is not None:
            _say(f"[lifecycle] SystemdDriver.swap complete in {elapsed:.1f}s", flush=True)
            return True

        _say(
            f"[lifecycle] SystemdDriver.swap: unit '{unit}' did not become ready within {health_timeout}s",
            flush=True,
        )
        await self._restore_after_failed_swap(
            svc, unit, dropin_path, previous_dropin, reload_cmd, restart_cmd, health_ep, health_timeout,
        )
        return False

    def swap_required(
        self,
        svc: Mapping[str, Any],
        activation: Mapping[str, Any],
        ctx: SwapContext,
    ) -> bool:
        """True when swap() would restart the unit (not loaded, not pinned)."""
        dc = self._driver_config(svc)
        if not dc.get("unit", ""):
            return False
        loaded = self._already_loaded(self._dropin_path(dc), self._dropin_text(activation), ctx)
        return not loaded and not ctx.pin_loaded

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _already_loaded(self, dropin_path: Path, dropin_text: str, ctx: SwapContext) -> bool:
        # Aux match: only compare aux if the activation env carries an aux
        # key — drivers without aux won't have it, so we only
        # factor aux in when the env dict actually contains an aux-shaped key.
        # We detect aux by checking whether loaded_aux / target_aux are
        # meaningful: if the activation.env is empty there's nothing to do
        # anyway, but for correctness we mirror the model-mismatch logic:
        # mismatch = (model mismatch) OR (aux mismatch, normalised to None).
        profile_matches = (
            ctx.target_profile is None
            or self._managed_dropin_matches(dropin_path, dropin_text)
        )
        return (
            ctx.loaded_model == ctx.target_model
            and (ctx.loaded_aux or None) == (ctx.target_aux or None)
            and profile_matches
        )

    async def _wait_until_healthy(
        self, svc: Mapping[str, Any], health_ep: str, health_timeout: float,
    ) -> Optional[float]:
        """Poll the health endpoint; return seconds until 200, or None on timeout."""
        svc_for_poll = self._svc_with_health_endpoint(svc, health_ep)
        request = _health_request(svc_for_poll)
        start = time.time()
        deadline = start + health_timeout
        interval = 1.0
        while True:
            try:
                import httpx  # local import — same as _poll_health
                if request is None:
                    raise ValueError("no usable health request")
                url, headers = request
                async with engine_egress.async_client(timeout=httpx.Timeout(3)) as client:
                    resp = await client.get(url, **_get_kwargs(headers, extensions=engine_egress.probe()))
                    if resp.status_code == 200:
                        return time.time() - start
            except Exception:
                pass
            if time.time() >= deadline:
                return None
            await asyncio.sleep(interval)

    async def _restore_after_failed_swap(
        self,
        svc: Mapping[str, Any],
        unit: str,
        dropin_path: Path,
        previous_dropin: Optional[str],
        reload_cmd: list[str],
        restart_cmd: Optional[list[str]],
        health_ep: str,
        health_timeout: float,
    ) -> None:
        """Put back the activation the unit ran before the swap.

        Restores the previous drop-in text (or removes the drop-in if there was
        none), reloads systemd, and, when the failed swap already restarted the
        unit (``restart_cmd`` given), restarts it on the restored activation and
        waits for health. Raises SwapRecoveryFailed if any step fails.
        """

        def recovery_failed(detail: str) -> SwapRecoveryFailed:
            _say(f"[lifecycle] SystemdDriver.swap: recovery failed for unit '{unit}': {detail}", flush=True)
            return SwapRecoveryFailed(unit, detail)

        try:
            if previous_dropin is None:
                dropin_path.unlink(missing_ok=True)
            else:
                _replace_file_atomically(dropin_path, previous_dropin)
        except OSError as exc:
            raise recovery_failed(f"cannot restore drop-in {dropin_path}: {exc}") from exc
        if not await self._run_systemctl(reload_cmd):
            raise recovery_failed("daemon-reload after restoring the drop-in failed")
        if restart_cmd is None:
            return
        if not await self._run_systemctl(restart_cmd):
            raise recovery_failed("restart on the previous activation failed")
        if await self._wait_until_healthy(svc, health_ep, health_timeout) is None:
            raise recovery_failed(f"the previous activation did not become ready within {health_timeout}s")
        _say("[lifecycle] SystemdDriver.swap: rolled back to the previous activation", flush=True)

    @staticmethod
    def _driver_config(svc: Mapping[str, Any]) -> Mapping[str, Any]:
        lifecycle = svc.get("lifecycle") or {}
        if isinstance(lifecycle, Mapping):
            return lifecycle.get("driver_config") or {}
        return {}

    @staticmethod
    def _dropin_text(activation: Mapping[str, Any]) -> str:
        text = (
            "# Managed by azizam. Do not edit by hand; set role `model:`/`mmproj:` in proxy_config.yml.\n"
        )
        profile = activation.get("profile")
        if profile:
            text += f"# Activation profile: {profile}\n"
        text += "[Service]\n"
        for key, value in (activation.get("env") or {}).items():
            text += f'Environment="{key}={value}"\n'
        return text

    @staticmethod
    def _managed_dropin_matches(path: Path, expected: str) -> bool:
        try:
            return path.read_text() == expected
        except OSError:
            return False

    @staticmethod
    def _scope_flag(dc: Mapping[str, Any]) -> list[str]:
        scope = str(dc.get("scope", "user")).strip().lower()
        return ["--user"] if scope == "user" else []

    @staticmethod
    def _dropin_path(dc: Mapping[str, Any]) -> Path:
        scope = str(dc.get("scope", "user")).strip().lower()
        unit = dc.get("unit", "")
        dropin = dc.get("dropin", "20-model.conf")
        if scope == "user":
            base = Path.home() / ".config" / "systemd" / "user"
        else:
            base = Path("/etc/systemd/system")
        return base / f"{unit}.d" / dropin

    @staticmethod
    def _svc_with_health_endpoint(svc: Mapping[str, Any], health_ep: str) -> dict:
        """Return a copy of svc whose health endpoint, and the credentials stored for it, are the driver's, for _poll_health."""
        return _with_health(svc, SystemdDriver._driver_config(svc), "health_endpoint", health_ep)

    async def _run_systemctl(self, cmd: list[str]) -> bool:
        """Run a systemctl command. True on exit code 0; False on failure or timeout.

        A call that runs longer than _SYSTEMCTL_JOB_TIMEOUT_S is killed and treated
        as failed. Killing the client does not cancel a job systemd already
        queued; the rollback that follows queues its own restart.
        """
        try:
            done = await off_loop_spawn.run(cmd, capture_output=True, timeout=self._SYSTEMCTL_JOB_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            _say(
                f"[lifecycle] SystemdDriver: `{' '.join(cmd)}` did not finish within "
                f"{self._SYSTEMCTL_JOB_TIMEOUT_S:.0f}s; treated as failed",
                flush=True,
            )
            return False
        except Exception as e:
            _say(f"[lifecycle] SystemdDriver: subprocess error: {e}", flush=True)
            return False
        if done.returncode != 0:
            _say(
                f"[lifecycle] SystemdDriver: `{' '.join(cmd)}` failed: {log_scrub.describe_bytes(done.stderr, 'systemctl wrote')}",
                flush=True,
            )
            return False
        return True


# ---------------------------------------------------------------------------
# HttpLoadUnloadDriver — http-load-unload swap strategy
# ---------------------------------------------------------------------------

class HttpLoadUnloadDriver:
    """Drive a model-server with HTTP load/unload endpoints.

    swap()  → GET verify_endpoint → POST unload_url (if loaded) →
              POST load_url with body → confirm via success_marker or verify.
    stop()  → POST unload_url.

    driver_config keys
    ------------------
    load_url         : path to POST to load a model (e.g. "/v1/model/load")
    unload_url       : path to POST to unload (e.g. "/v1/model/unload")
    admin_header     : header name carrying admin credentials (e.g. "x-admin-key")
    load_body_params : name of a registered PARAMS_PROVIDERS entry for extra body params
    load_timeout_s   : timeout for the load POST (default: 300)
    success_marker   : substring in response body indicating success
    verify_endpoint  : GET path to confirm loaded model (e.g. "/v1/model")

    The admin credential value is read from svc["lifecycle"]["admin_key"] or
    the driver_config key "admin_key_env" (env var name).  It is NEVER logged.

    Boundary (§0):
    - NEVER spawns a process.
    - Only calls the operator-declared load/unload/verify endpoints.
    """

    _SWAPPABLE = True
    _DEFAULT_LOAD_TIMEOUT_S: float = 300.0
    _DEFAULT_UNLOAD_TIMEOUT_S: float = 60.0

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def ensure_ready(self, svc: Mapping[str, Any], timeout_s: float) -> bool:
        """Health-check only; load is handled by swap() for single-slot drivers."""
        from gateway.remote_engine import refuse_unbound
        refuse_unbound(svc)
        dc = self._driver_config(svc)
        return await _poll_health(_with_health(svc, dc, "verify_endpoint", "/health"), min(timeout_s, 5.0))

    def stop(self, svc: Mapping[str, Any]) -> None:
        """POST unload synchronously (best-effort)."""
        dc = self._driver_config(svc)
        if not (dc.get("unload_url") or dc.get("unload_url_entries")):
            return
        base_url = self._base_url(svc)
        if not base_url:  # the record names no address: nothing is dialed
            return
        keys = self._credentials(svc, dc, base_url)
        if keys is None:
            return
        try:
            unload_url = self._path(dc, "unload_url", "", base=base_url)
        except runtime_secrets.SecretUnavailable:
            _say("[lifecycle] HttpLoadUnloadDriver.stop: the unload address could not be read; nothing was sent", flush=True)
            return
        admin_key, _api_key = keys
        admin_header = dc.get("admin_header", "x-admin-key")
        try:
            import httpx
            import asyncio as _aio

            async def _do_unload() -> None:
                async with engine_egress.async_client() as client:
                    await client.post(
                        f"{base_url}{unload_url}",
                        headers={admin_header: admin_key},
                        timeout=self._DEFAULT_UNLOAD_TIMEOUT_S,
                    )

            _aio.get_event_loop().run_until_complete(_do_unload())
        except Exception:
            pass

    async def status(self, svc: Mapping[str, Any]) -> str:
        ok = await self.ensure_ready(svc, 2.0)
        return ProcessState.RUNNING if ok else ProcessState.STOPPED

    async def health(self, svc: Mapping[str, Any]) -> str:
        ok = await self.ensure_ready(svc, 3.0)
        return HealthState.HEALTHY if ok else HealthState.UNHEALTHY

    async def preflight(self, svc: Mapping[str, Any]) -> Optional[str]:
        dc = self._driver_config(svc)
        if not (dc.get("load_url") or dc.get("load_url_entries")):
            return "http-load-unload driver_config.load_url is required but not set"
        return None

    def build_activation(
        self,
        svc: Mapping[str, Any],
        *,
        model: str,
        aux: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> Optional[dict]:
        """Build the activation dict for an http-load-unload swap from driver_config.

        Reads the model body key name from ``driver_config.activation_model_key``
        (defaults to ``"model_name"``).
        No precheck is performed (the server rejects invalid model names itself).

        Returns ``{<model_key>: model}``.
        """
        dc = self._driver_config(svc)
        model_key = str(dc.get("activation_model_key") or "model_name")
        return {model_key: model}

    async def swap(
        self,
        svc: Mapping[str, Any],
        activation: Mapping[str, Any],
        ctx: Optional[SwapContext] = None,
        warned_models: Optional[set] = None,
    ) -> bool:
        """Unload current model (if any) then load target.

        When `ctx` is supplied, uses ctx.loaded_model for the already-loaded
        short-circuit instead of issuing a verify GET (if ctx says it's already
        loaded, skip unload+load when current == target_model).
        HttpLoadUnloadDriver has no aux or pin concept; those fields of ctx are
        ignored.

        Drives the load/unload swap from driver_config and the activation
        {"model_name": ..., "params": {...}}.
        activation["params"] is merged into the load body alongside model_name;
        if absent the driver calls PARAMS_PROVIDERS[load_body_params](svc) live.
        """
        import httpx

        dc = self._driver_config(svc)
        model_key = str(dc.get("activation_model_key") or "model_name")
        target_model = activation.get(model_key, "")
        if not target_model:
            return False

        base_url = self._base_url(svc)
        if not base_url:  # the record names no address: nothing is dialed
            return False
        keys = self._credentials(svc, dc, base_url)
        if keys is None:
            return False
        admin_key, api_key = keys
        admin_header = dc.get("admin_header", "x-admin-key")
        try:
            load_url = self._path(dc, "load_url", "/v1/model/load", base=base_url)
            unload_url = self._path(dc, "unload_url", "/v1/model/unload", base=base_url)
            verify_ep = self._path(dc, "verify_endpoint", "/v1/model", base=base_url)
        except runtime_secrets.SecretUnavailable:
            # Never fall back to the default path: it would send the admin key to an endpoint the owner did not name.
            _say("[lifecycle] HttpLoadUnloadDriver.swap: an address could not be read; nothing was sent", flush=True)
            return False
        load_timeout = float(dc.get("load_timeout_s", self._DEFAULT_LOAD_TIMEOUT_S))
        success_marker = dc.get("success_marker", '"status":"finished"')

        # Step 1: check what's currently loaded.
        # If ctx is supplied, use it directly (no extra GET needed — caller
        # already probed the backend).  Otherwise fall back to the verify GET
        # (backward-compat for callers that don't supply ctx).
        if ctx is not None:
            current = ctx.loaded_model
            if current == target_model:
                return True
        else:
            current = await self._get_loaded_model(base_url, verify_ep, api_key)
            if current == target_model:
                return True

        start = time.time()
        _say(f"[lifecycle] HttpLoadUnloadDriver.swap: {current} -> {target_model}", flush=True)

        # Step 2: unload current model if one is loaded.
        if current:
            try:
                async with engine_egress.async_client() as client:
                    resp = await client.post(
                        f"{base_url}{unload_url}",
                        headers={admin_header: admin_key},
                        timeout=self._DEFAULT_UNLOAD_TIMEOUT_S,
                    )
                    if resp.status_code not in (200, 204):
                        _say(
                            f"[lifecycle] HttpLoadUnloadDriver.swap: {log_scrub.describe_response(resp, 'unload was refused')}",
                            flush=True,
                        )
            except Exception as e:
                _say(f"[lifecycle] HttpLoadUnloadDriver.swap: unload error: {log_scrub.describe_error(e)}", flush=True)
                return False

        # Step 3: build load body.
        # activation["params"] takes priority; fall back to params-provider.
        if "params" in activation:
            model_params = dict(activation["params"])
        else:
            load_body_params_key = dc.get("load_body_params", "")
            if load_body_params_key and load_body_params_key in PARAMS_PROVIDERS:
                model_params = PARAMS_PROVIDERS[load_body_params_key](svc)
            else:
                model_params = {}
        # The requested model wins over a stray key in the extra params.
        load_payload = {**model_params, model_key: target_model}

        # Step 4: POST load endpoint, stream the response.
        try:
            async with engine_egress.async_client() as client:
                resp = await client.post(
                    f"{base_url}{load_url}",
                    headers={admin_header: admin_key, "Content-Type": "application/json"},
                    json=load_payload,
                    timeout=load_timeout,
                )
                response_text = ""
                async for chunk in resp.aiter_bytes():
                    response_text += chunk.decode("utf-8", errors="replace")

                # Step 5a: success via marker.
                if resp.status_code == 200 and success_marker in response_text:
                    elapsed = time.time() - start
                    _say(
                        f"[lifecycle] HttpLoadUnloadDriver.swap: success in {elapsed:.1f}s",
                        flush=True,
                    )
                    return True

                # Step 5b: error marker.
                if '"status":"error"' in response_text or '"error":' in response_text:
                    _say(
                        f"[lifecycle] HttpLoadUnloadDriver.swap: {log_scrub.describe_bytes(response_text, 'load reported an error')}",
                        flush=True,
                    )
                    return False

                # Step 5c: verify fallback.
                loaded_now = await self._get_loaded_model(base_url, verify_ep, api_key)
                if loaded_now == target_model:
                    elapsed = time.time() - start
                    _say(
                        f"[lifecycle] HttpLoadUnloadDriver.swap: success (verified) in {elapsed:.1f}s",
                        flush=True,
                    )
                    return True

                _say(
                    f"[lifecycle] HttpLoadUnloadDriver.swap: outcome unclear, "
                    f"loaded={loaded_now}, {log_scrub.describe_bytes(response_text, 'reply')}",
                    flush=True,
                )
                return False
        except Exception as e:
            _say(f"[lifecycle] HttpLoadUnloadDriver.swap: load error: {log_scrub.describe_error(e)}", flush=True)
            return False

    def swap_required(
        self,
        svc: Mapping[str, Any],
        activation: Mapping[str, Any],
        ctx: SwapContext,
    ) -> bool:
        """True when swap() would unload/load. Like swap(), ignores pin_loaded."""
        dc = self._driver_config(svc)
        model_key = str(dc.get("activation_model_key") or "model_name")
        target_model = activation.get(model_key, "")
        return bool(target_model) and ctx.loaded_model != target_model

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _driver_config(svc: Mapping[str, Any]) -> Mapping[str, Any]:
        lifecycle = svc.get("lifecycle") or {}
        if isinstance(lifecycle, Mapping):
            return lifecycle.get("driver_config") or {}
        return {}

    @staticmethod
    def _path(dc: Mapping[str, Any], key: str, default: str, *, base: str) -> str:
        """A path of the driver config with the query credentials its record stores for it put back (resolved now).

        The credentials are put back only when ``base`` followed by the path is an address with the origin they were
        stored for, and the driver sends to ``base`` followed by exactly the path returned. Raises ``SecretUnavailable``
        when a stored part cannot be read or belongs to another address.
        """
        return runtime_secrets.url(dc, key, base=base, join=_concat)[len(base):] or default

    @staticmethod
    def _base_url(svc: Mapping[str, Any]) -> str:
        """The address this driver dials: the engine's one address (``service_registry.engine_origin``).

        A key is sent only when this origin is the one it was bound to (``_credentials``), so an address read from
        ``connection.address`` cannot receive a key bound elsewhere."""
        from gateway import service_registry

        return service_registry.engine_origin(svc)

    @classmethod
    def _credentials(cls, svc: Mapping[str, Any], dc: Mapping[str, Any], base_url: str) -> tuple[str, str] | None:
        """The admin key and the API key to send to ``base_url``, or None when none may be sent there.

        A record that holds a key sends it only to the origin its owner bound it to
        (``config.driver_credential_origin``): a record whose host moved, or that was written past the owner-only
        routes, sends nothing. A key that cannot be read also gives None. A record without a key gives two empty texts.
        """
        from gateway import service_registry

        if not service_registry.driver_keys_held(svc):
            return "", ""
        recorded = service_registry.origin_of(str(svc.get(service_registry.DRIVER_CREDENTIAL_ORIGIN_KEY) or ""))
        if not recorded or recorded != service_registry.origin_of(base_url):
            _say("[lifecycle] HttpLoadUnloadDriver: a key is held for another address; nothing was sent", flush=True)
            return None
        try:
            return cls._admin_key(svc, dc), cls._api_key(svc, dc)
        except runtime_secrets.SecretUnavailable:
            _say("[lifecycle] HttpLoadUnloadDriver: a key could not be read; nothing was sent", flush=True)
            return None

    @staticmethod
    def _admin_key(svc: Mapping[str, Any], dc: Mapping[str, Any]) -> str:
        """Resolve the admin credential — from svc lifecycle or an env var name.

        NEVER logs the value.
        """
        lifecycle = svc.get("lifecycle") or {}
        if isinstance(lifecycle, Mapping):
            key = runtime_secrets.scalar(lifecycle, "admin_key")
            if key:
                return key
        env_var = dc.get("admin_key_env", "")
        if env_var:
            return runtime_secrets.env_secret(env_var)
        return ""

    @staticmethod
    def _api_key(svc: Mapping[str, Any], dc: Mapping[str, Any]) -> str:
        """Resolve the read-only API key for verify GET calls."""
        lifecycle = svc.get("lifecycle") or {}
        if isinstance(lifecycle, Mapping):
            key = runtime_secrets.scalar(lifecycle, "api_key")
            if key:
                return key
        env_var = dc.get("api_key_env", "")
        if env_var:
            return runtime_secrets.env_secret(env_var)
        return ""

    async def _get_loaded_model(self, base_url: str, verify_ep: str, api_key: str) -> Optional[str]:
        """GET verify_endpoint and return the loaded model id, or None."""
        import httpx
        try:
            async with engine_egress.async_client(timeout=httpx.Timeout(5)) as client:
                headers = {}
                if api_key:
                    headers["x-api-key"] = api_key
                resp = await client.get(f"{base_url}{verify_ep}", headers=headers, extensions=engine_egress.probe())
                if resp.status_code == 200:
                    model_id = resp.json().get("id")
                    return model_id or None
        except Exception:
            pass
        return None


# ---------------------------------------------------------------------------
# Driver registry — driver_for_service()
# ---------------------------------------------------------------------------

_DRIVER_MAP: dict[str, Any] = {
    "none":             ExternalDriver,
    "external":         ExternalDriver,
    "docker":           DockerDriver,
    "command":          CommandDriver,
    "systemd":          SystemdDriver,
    "http-load-unload": HttpLoadUnloadDriver,
}

# Module-level singletons (stateless drivers; safe to share across calls)
_external_driver           = ExternalDriver()
_docker_driver             = DockerDriver()
_command_driver            = CommandDriver()
_systemd_driver            = SystemdDriver()
_http_load_unload_driver   = HttpLoadUnloadDriver()
from gateway.engine_process import ProcessDriver
_process_driver = ProcessDriver()


def driver_for_service(service_id: str, config_backends: Optional[Mapping[str, Any]] = None) -> LifecycleDriver:
    """Return the appropriate LifecycleDriver for service_id.

    Reads ``lifecycle.driver`` from config["backends"][service_id].
    Defaults to ExternalDriver when the field is absent (preserving the
    current behaviour for every service in the existing 8-backend config).

    Parameters
    ----------
    service_id:
        Key in config["backends"].
    config_backends:
        Optional pre-extracted dict of backends.  When None, the caller is
        expected to pass the service config directly via ``svc`` to the
        driver methods.  This parameter exists mainly for testing without
        importing proxy directly.
    """
    if config_backends is not None:
        bcfg = config_backends.get(service_id) or {}
    else:
        # Lazy import to avoid circular dependency — proxy imports this module,
        # this module must NOT import proxy at module level.
        try:
            import proxy as _proxy  # type: ignore[import]
            bcfg = (_proxy.config.get("backends") or {}).get(service_id) or {}
        except ImportError:
            bcfg = {}

    from gateway.remote_engine import refuse_unbound
    refuse_unbound(bcfg)
    lifecycle = bcfg.get("lifecycle") or {}
    if not isinstance(lifecycle, Mapping):
        lifecycle = {}

    from gateway.engine_contract_view import process_config

    driver_name = str(process_config(bcfg).get("driver") or "none").strip().lower()

    if driver_name == "docker":
        return _docker_driver
    if driver_name == "command":
        return _command_driver
    if driver_name == "process":
        return _process_driver
    if driver_name == "systemd":
        return _systemd_driver
    if driver_name == "http-load-unload":
        return _http_load_unload_driver
    # Default (including "external" and any unrecognised value) → external.
    # Unrecognised values get external so we fail safe rather than crash.
    return _external_driver
