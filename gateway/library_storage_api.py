"""The owner's routes for the Library's own storage (docs/design/LIBRARY_STORAGE.md, 7): read, connect, disconnect."""

from __future__ import annotations

import asyncio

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

    async def changed(request: Request, ctx: AdminContext, *, connect: bool) -> JSONResponse:
        try:
            expected = revision(request)
            if connect:
                place, keys = place_from(await _read_json_body(request))
                await asyncio.to_thread(storage.connect, place, keys, actor=ctx, expected_revision=expected)
            else:
                await asyncio.to_thread(storage.disconnect, actor=ctx, expected_revision=expected)
        except _RouteError as exc:
            return exc.as_response()
        except StorageRefused as exc:
            return egress.safe_error_response(exc.status, exc.code, exc.message)
        except SessionEnded as exc:
            return egress.safe_error_response(401, exc.code, exc.message)
        except admin_store.SettingsConflictError:
            return egress.safe_error_response(409, "settings_conflict", "Settings changed elsewhere; reload to see the latest")
        return await answer()

    @router.get(PATH)
    async def get_library_storage(request: Request) -> JSONResponse:
        """Where the Library's files are: on this computer, and on the owner's own storage when one is connected."""
        ctx = await asyncio.to_thread(owner, request)
        return ctx if isinstance(ctx, JSONResponse) else await answer()

    @router.put(PATH)
    async def connect_library_storage(request: Request) -> JSONResponse:
        """Test a storage and connect it. From then on every Library file is copied there. The keys are never sent back."""
        ctx = await asyncio.to_thread(owner, request)
        return ctx if isinstance(ctx, JSONResponse) else await changed(request, ctx, connect=True)

    @router.delete(PATH)
    async def disconnect_library_storage(request: Request) -> JSONResponse:
        """Stop using the storage. Nothing is removed, there or here."""
        ctx = await asyncio.to_thread(owner, request)
        return ctx if isinstance(ctx, JSONResponse) else await changed(request, ctx, connect=False)

    return router
