"""The owner's routes for the Library's own storage (docs/design/LIBRARY_STORAGE.md, 7): read, connect, say how much stays
here, disconnect."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway import admin_store, egress
from gateway.admin_api import AdminAuth, AdminContext, _read_json_body, _require_admin, _RouteError
from gateway.library_storage import LibraryStorage, StorageRefused, place_from
from gateway.session_guard import SessionEnded

PATH = "/admin/api/operator/library-storage"


def create_library_storage_router(*, auth: AdminAuth, storage: LibraryStorage) -> APIRouter:
    router = APIRouter(route_class=egress.ManagementRoute, tags=["Settings"])

    def owner(request: Request) -> AdminContext | JSONResponse:
        ctx = _require_admin(auth, request)
        if isinstance(ctx, AdminContext) and "owner" not in ctx.roles:
            return egress.safe_error_response(403, "owner_required", "Only the owner can see or change where files are kept.")
        return ctx

    def revision(request: Request) -> str:
        found = request.headers.get("if-match")
        if not found:
            raise _RouteError(428, "settings_revision_required", "Reload settings and supply the current revision in If-Match.")
        return found.strip('"')

    async def answer() -> JSONResponse:
        shown = await asyncio.to_thread(storage.view)
        response = egress.plain_json_response(shown, response_class="library_storage")
        response.headers["ETag"] = f'"{shown["revision"]}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    async def changed(request: Request, change: Callable[..., None], *, body: bool = True) -> JSONResponse:
        ctx = await asyncio.to_thread(owner, request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            expected = revision(request)
            told = (await _read_json_body(request),) if body else ()
            await asyncio.to_thread(change, *told, actor=ctx, expected_revision=expected)
        except _RouteError as exc:
            return exc.as_response()
        except StorageRefused as exc:
            return egress.safe_error_response(exc.status, exc.code, exc.message)
        except SessionEnded as exc:
            return egress.safe_error_response(401, exc.code, exc.message)
        except admin_store.SettingsConflictError:
            return egress.safe_error_response(409, "settings_conflict", "Settings changed elsewhere; reload to see the latest")
        return await answer()

    def connect(body: dict[str, Any], **who: Any) -> None:
        storage.connect(*place_from(body), **who)

    @router.get(PATH)
    async def get_library_storage(request: Request) -> JSONResponse:
        """Where the Library's files are: on this computer, and on the owner's own storage when one is connected."""
        ctx = await asyncio.to_thread(owner, request)
        return ctx if isinstance(ctx, JSONResponse) else await answer()

    @router.put(PATH)
    async def connect_library_storage(request: Request) -> JSONResponse:
        """Test a storage and connect it. From then on every Library file goes there. The keys are never sent back."""
        return await changed(request, connect)

    @router.patch(PATH)
    async def change_library_storage(request: Request) -> JSONResponse:
        """Say how much of the Library also stays on this computer: ``keep_here_gb``, or null for everything."""
        return await changed(request, storage.keep_here)

    @router.delete(PATH)
    async def disconnect_library_storage(request: Request) -> JSONResponse:
        """Stop using the storage. Nothing is removed, there or here."""
        return await changed(request, storage.disconnect, body=False)

    return router
