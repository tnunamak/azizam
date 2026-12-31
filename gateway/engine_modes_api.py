"""The owner's modes over HTTP (``gateway/engine_modes.py``): list, save, delete, start one, go back to normal.

An admin reads them; only the owner changes them. Every answer is the whole state, so a page or an agent never has to
put a change together from parts. ``If-Match`` with the ``revision`` it read is optional on a change.
"""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway import admin_store, config_fold, egress, engine_modes
from gateway.admin_api import AdminAuth, _require_admin

NAME_MAX, REASON_MAX = 60, 200
_LONGEST_S = 366 * 24 * 3600


class ModeRefused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _line(body: Mapping[str, Any], field: str, longest: int) -> str:
    value = body.get(field, "")
    if not isinstance(value, str):
        raise ModeRefused(400, "invalid_request", f"{field} must be text.")
    value = " ".join(value.split())
    if len(value) > longest:
        raise ModeRefused(400, "invalid_request", f"{field} can be at most {longest} characters.")
    return value


def _mode_from(body: Any, engines: Mapping[str, Any], kept: tuple[str, ...] = ()) -> dict[str, Any]:
    """A mode as it is stored. ``kept`` are the engines it named before: one that was removed since may stay."""
    if not isinstance(body, Mapping) or set(body) - {"name", "reason", "engines"}:
        raise ModeRefused(400, "invalid_request", "Send name, engines and, if you like, reason.")
    name = _line(body, "name", NAME_MAX)
    if not name:
        raise ModeRefused(400, "invalid_request", "Give the mode a name.")
    chosen = body.get("engines")
    if not isinstance(chosen, list) or not chosen or not all(isinstance(engine, str) for engine in chosen):
        raise ModeRefused(400, "invalid_request", "Choose at least one engine.")
    chosen = list(dict.fromkeys(chosen))
    unknown = [engine for engine in chosen if engine not in engines and engine not in kept]
    if unknown:
        raise ModeRefused(400, "unknown_engine", "One of the chosen engines is not set up on this gateway.")
    return {"name": name, "engines": chosen, "reason": _line(body, "reason", REASON_MAX)}


def _new_id(name: str, modes: Mapping[str, Any]) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48].strip("-") or "mode"
    number, mode_id = 2, stem
    while mode_id in modes:
        mode_id, number = f"{stem}-{number}", number + 1
    return mode_id


def _end_time(body: Any) -> tuple[int | None, bool]:
    """When the mode is to end, and whether it then ends itself."""
    if body is None or body == {}:
        return None, False
    if not isinstance(body, Mapping) or set(body) - {"ends_at", "switch_back"}:
        raise ModeRefused(400, "invalid_request", "Send ends_at, with or without switch_back, or nothing.")
    ends_at, switch_back = body.get("ends_at"), body.get("switch_back", False)
    if not isinstance(switch_back, bool):
        raise ModeRefused(400, "invalid_request", "switch_back must be true or false.")
    if ends_at is None:
        if switch_back:
            raise ModeRefused(400, "invalid_request", "switch_back needs a time in ends_at.")
        return None, False
    now = time.time()
    if isinstance(ends_at, bool) or not isinstance(ends_at, int) or not now < ends_at < now + _LONGEST_S:
        raise ModeRefused(400, "invalid_request", "ends_at must be a time in the next year, in Unix seconds.")
    return ends_at, switch_back


def create_engine_modes_router(*, auth: AdminAuth, admin_path: Callable[[], Path], engines: Callable[[], Mapping[str, Any]],
                               keeper: engine_modes.ModeKeeper, changed: Callable[[], None]) -> APIRouter:
    """``engines`` are the engines a mode may name. ``changed`` tells the gateway that a setting was saved."""
    router = APIRouter(prefix="/admin/api/engine-modes", tags=["Engines"], route_class=egress.ManagementRoute)

    def view() -> dict[str, Any]:
        state = config_fold.engine_modes(admin_path())
        running = keeper.named(engine_modes.running_in(state.effective))
        return {
            "modes": [{"id": mode_id, **mode} for mode_id, mode in
                      sorted(state.effective["modes"].items(), key=lambda item: item[1]["name"].casefold())],
            "running": None if running is None else {
                "id": running.mode_id, "run_id": running.run_id, "name": running.name, "sentence": running.sentence,
                "started_at": running.started_at, "ends_at": running.ends_at,
                "switch_back": running.switch_back, "engines": keeper.engines_view(running)},
            "revision": state.revision,
        }

    def answer(status: int = 200) -> JSONResponse:
        response = egress.plain_json_response(view(), response_class="engine_modes", status_code=status)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def change(request: Request, plan: Callable[[Any], tuple[Callable[[dict[str, Any]], dict[str, Any]], str, str]],
                     *, status: int = 200) -> JSONResponse:
        """Save what ``plan(body)`` asks for (the change, its audit action and its target), then answer the new state."""
        ctx = await asyncio.to_thread(_require_admin, auth, request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            if "owner" not in ctx.roles:
                raise ModeRefused(403, "owner_required", "Only the owner can change modes.")
            raw = await request.body()
            try:
                body = await request.json() if raw else None
            except ValueError:
                raise ModeRefused(400, "invalid_request", "The body must be JSON.") from None
            sent = (request.headers.get("if-match") or "").strip().strip('"') or None

            def save() -> None:
                apply, action, target = plan(body)
                config_fold.change_engine_modes(admin_path(), apply, ctx, action=action, target_id=target, expected_revision=sent)
                changed()

            await asyncio.to_thread(save)
        except ModeRefused as refused:
            return egress.safe_error_response(refused.status, refused.code, refused.message)
        except admin_store.ConfigRevisionMismatch:
            return egress.safe_error_response(412, "settings_conflict", "Settings changed elsewhere; reload to see the latest")
        except admin_store.ConfigChangeInvalid:
            return egress.safe_error_response(400, "invalid_request", "This mode could not be saved.")
        keeper.wake()
        return await asyncio.to_thread(answer, status)

    def known(document: Mapping[str, Any], mode_id: str) -> None:
        if mode_id not in document["modes"]:
            raise ModeRefused(404, "mode_not_found", "No such mode.")

    @router.get("")
    def list_engine_modes(request: Request) -> JSONResponse:
        ctx = _require_admin(auth, request)
        return ctx if isinstance(ctx, JSONResponse) else answer()

    @router.post("")
    async def create_engine_mode(request: Request) -> JSONResponse:
        def plan(body: Any):
            mode = _mode_from(body, engines())

            def apply(document: dict[str, Any]) -> dict[str, Any]:
                document["modes"][_new_id(mode["name"], document["modes"])] = mode
                return document
            return apply, "engine_mode.create", mode["name"]
        return await change(request, plan, status=201)

    @router.put("/{mode_id}")
    async def update_engine_mode(mode_id: str, request: Request) -> JSONResponse:
        def plan(body: Any):
            def apply(document: dict[str, Any]) -> dict[str, Any]:
                known(document, mode_id)
                document["modes"][mode_id] = _mode_from(body, engines(), tuple(document["modes"][mode_id]["engines"]))
                return document
            return apply, "engine_mode.update", mode_id
        return await change(request, plan)

    @router.delete("/{mode_id}")
    async def delete_engine_mode(mode_id: str, request: Request) -> JSONResponse:
        def plan(_body: Any):
            def apply(document: dict[str, Any]) -> dict[str, Any]:
                known(document, mode_id)
                if (document["active"] or {}).get("mode") == mode_id:
                    raise ModeRefused(409, "mode_running", "This mode is on. Go back to normal before you delete it.")
                del document["modes"][mode_id]
                return document
            return apply, "engine_mode.delete", mode_id
        return await change(request, plan)

    @router.post("/{mode_id}/start")
    async def start_engine_mode(mode_id: str, request: Request) -> JSONResponse:
        def plan(body: Any):
            ends_at, switch_back = _end_time(body)

            def apply(document: dict[str, Any]) -> dict[str, Any]:
                known(document, mode_id)
                active = document["active"]
                if active is None or active["mode"] != mode_id:
                    active = {"mode": mode_id, "run_id": secrets.token_hex(6), "started_at": int(time.time())}
                document["active"] = {**active, "ends_at": ends_at}
                document["switch_back"] = active["run_id"] if switch_back else None
                return document
            return apply, "engine_mode.start", mode_id
        return await change(request, plan)

    @router.post("/normal")
    async def end_engine_mode(request: Request) -> JSONResponse:
        def plan(body: Any):
            if body not in (None, {}):
                raise ModeRefused(400, "invalid_request", "Send nothing in the body.")

            def apply(document: dict[str, Any]) -> dict[str, Any]:
                return {**document, "active": None, "switch_back": None}
            return apply, "engine_mode.normal", "normal"
        return await change(request, plan)

    return router
