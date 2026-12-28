"""Owner-only request activity, with stable pagination and safe receipt views."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from gateway import admin_store, receipt_store, sqlite_startup
from gateway.admin_api import AdminAuth, _require_admin
from gateway.backup_model_use import WINDOW_SECONDS, backup_model_use
from gateway.receipt_context import cost_marks, person_label, receipt_context
from gateway.receipts import sanitize_route_metadata


def create_activity_router(
    *, auth: AdminAuth, admin_path: Path = admin_store.DB_PATH,
    receipts_path: Path | None = None,
) -> APIRouter:
    """``receipts_path`` defaults to the store's own path, read on each request."""
    router = APIRouter(prefix="/admin/api/activity", tags=["Activity"])

    def authorize(request: Request):
        ctx = _require_admin(auth, request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if "owner" not in ctx.roles:
            return JSONResponse(status_code=403, content={"error": {
                "code": "owner_required", "message": "Only the gateway owner can view all requests."}})
        return ctx

    @router.get("/requests")
    def requests(request: Request, limit: int = Query(50, ge=1, le=100),
                 person_id: str | None = Query(None, max_length=256),
                 source: str | None = Query(None, max_length=512),
                 before: str | None = Query(None, max_length=512)):
        caller = authorize(request)
        if isinstance(caller, JSONResponse):
            return caller
        receipts = receipts_path or receipt_store.DB_PATH
        # OWNER_VISIBILITY_STEP3: the owner request log must serve a closed operational projection, not admin receipts.
        users = admin_store.list_users(path=admin_path)
        people = [{"id": row["id"], "label": person_label(row)} for row in users]
        labels = {person["id"]: person["label"] for person in people}
        apps = {row["id"]: row for row in admin_store.list_apps(path=admin_path)}
        sources = _sources(apps)
        clauses = ["1 = 1"]
        params: list = []
        people_clauses: list[tuple[str, list]] = [("1 = 1", [])]
        if person_id is not None:
            # The person who asked, as each row names them: the maker the receipt holds, else the app's owner.
            owned = [id for id, app in apps.items() if app.get("owner_user_id") == person_id]
            # Two questions, because each has its own index.
            people_clauses = [(f"{receipt_store.MAKER} = ?", [person_id]),
                              (f"{receipt_store.MAKER} IS NULL AND app_id IN ({','.join('?' for _ in owned)})", owned)]
        if source not in (None, "", "all"):
            if source == "local-network":
                clauses.append("app_id IS NULL")
            elif source.startswith("app:"):
                clauses.append("app_id = ?")
                params.append(source.removeprefix("app:"))
            else:
                return JSONResponse(status_code=400, content={"error": {
                    "code": "invalid_source", "message": "Source filter is invalid."}})
        if before:
            try:
                timestamp, id = json.loads(before)
                if type(timestamp) not in (int, float) or not math.isfinite(timestamp) or not isinstance(id, str):
                    raise ValueError
            except (ValueError, TypeError, OverflowError):
                return JSONResponse(status_code=400, content={"error": {
                    "code": "invalid_cursor", "message": "Request cursor is invalid."}})
            clauses.append("(created_at < ? OR (created_at = ? AND request_id < ?))")
            params.extend([timestamp, timestamp, id])
        if not receipts.exists():
            return {"records": [], "next_cursor": None, "people": people, "sources": sources}
        with sqlite_startup.connect_readonly(receipts) as conn:
            found = [row for clause, values in people_clauses for row in conn.execute(
                "SELECT request_id, created_at FROM receipts WHERE " + " AND ".join([clause, *clauses])
                + " ORDER BY created_at DESC, request_id DESC LIMIT ?", [*values, *params, limit + 1])]
        rows = sorted(found, key=lambda row: (row[1], row[0]), reverse=True)[:limit + 1]
        shown = receipt_store.get_many(
            [id for id, _ in rows[:limit]], audience="admin",
            viewer_person_id=caller.actor_id if caller.actor_kind == "user" else None,
            path=receipts,
        )
        routed = receipt_store.get_many(
            [id for id, row in shown.items() if row.get("route_id")], audience="internal", path=receipts)
        # The owner's view leaves out what the cost rule reads, so it gets the receipts as they are stored.
        whole = {receipt["request_id"]: receipt for receipt in receipt_store.stored(shown, path=receipts)}
        records = []
        for id, timestamp in rows[:limit]:
            row = shown.get(id)
            if row is None:
                continue
            if row.get("route_id"):
                internal = routed.get(id)
                if internal is not None:
                    row.update(sanitize_route_metadata(internal.get("metadata"), owner=True))
            records.append({"receipt": {**row, **cost_marks(whole.get(id, row))}, **receipt_context(
                row, timestamp, app=apps.get(row.get("app_id"), {}), person_labels=labels,
                person_id=whole.get(id, {}).get("maker_person_id"))})
        cursor = None
        if len(rows) > limit:
            last_request_id, last_created_at = rows[limit - 1]
            cursor = json.dumps([last_created_at, last_request_id])
        return {"records": records, "next_cursor": cursor, "people": people, "sources": sources}

    @router.get("/backup-models")
    def backup_models(request: Request):
        caller = authorize(request)
        if isinstance(caller, JSONResponse):
            return caller
        receipts = receipts_path or receipt_store.DB_PATH
        until = int(time.time()) + 1  # the end is not counted, and an answer of this second should be
        since = until - WINDOW_SECONDS
        if not receipts.exists():
            return {"names": []}
        with sqlite_startup.connect_readonly(receipts) as conn:
            return {"names": backup_model_use(conn, since=since, until=until)}

    return router


def _sources(apps: dict[str, dict]) -> list[dict]:
    rows = [{"id": "local-network", "kind": "local-network", "label": "Local network · no key"}]
    for app_id, app in sorted(apps.items(), key=lambda item: str(item[1].get("name") or item[0])):
        rows.append({
            "id": f"app:{app_id}",
            "kind": "app",
            "label": str(app.get("name") or "App"),
            "app_id": app_id,
            "owner_user_id": app.get("owner_user_id"),
        })
    return rows
