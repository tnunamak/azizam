"""The maker's request history: list, read, delete and delete all, and the member's own choice for it.

Routes (docs/design/REQUEST_RETENTION.md section 10):

* ``/gateway/v1/requests``: the maker's kept requests, for a personal App key or an MCP grant (and a browser
  session, where the gateway accepts one). Every row is checked by ``content_access`` before a page is cut, so a
  caller never gets another person's row, and an owner or administrator gets none.
* ``/gateway/v1/requests/{record_id}/recording`` and ``/run-again``: the recording of a failed transcription.
* ``/me/api/retention``: the member's choice for request history (session only).
* ``/gateway/v1/me/retention``: the same choice for delegated credentials.

Deleting and delegated writes need the privacy permission (D52, section 10).
"""
from __future__ import annotations

import asyncio
import functools
import inspect
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from gateway import (
    asset_types, content_access, held_recordings, media_jobs, request_history, request_history_capture, retention, run_tag,
)
from gateway.public_failure import PublicFailure

GROUP = retention.GROUP_REQUEST_HISTORY
DEFAULT_LIMIT = 20
MAX_LIMIT = 100


def _name_files(parts: Any) -> Any:
    """Gives each file the request carried the words a person uses for it (``word``, ``format``), so a screen never
    shows a media type. A record kept before this reads the same: the words come from the kept media type."""
    accepted = parts.get("accepted") if isinstance(parts, dict) else None
    body = accepted.get("body") if isinstance(accepted, dict) else None
    files = body.get("files") if isinstance(body, dict) else None
    if isinstance(files, list):
        body["files"] = [{**entry, **asset_types.file_words(entry.get("media_type"))} if isinstance(entry, dict) else entry
                         for entry in files]
    return parts


def _error(status: int, code: str, message: str, *, kind: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status_code=status)


def _retry_required() -> JSONResponse:
    """A read or write the store's lock would not admit. Nothing was half done, so the same request can be sent again."""
    return JSONResponse(
        {"error": {"message": "The store is busy. Try the request again.", "type": "server_error",
                   "code": "retry_required"}},
        status_code=503, headers={"Retry-After": "1", "Cache-Control": "no-store"})


def _retry_when_busy(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Map a store lock that stays busy to 503 retry_required, so a busy store is never a 500 (REQUEST_RETENTION.md 12)."""
    if inspect.iscoroutinefunction(handler):
        @functools.wraps(handler)
        async def wrapped_async(*args: Any, **kwargs: Any) -> Any:
            try:
                return await handler(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
                return _retry_required()

        return wrapped_async

    @functools.wraps(handler)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return handler(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            return _retry_required()

    return wrapped


def _not_found() -> JSONResponse:
    return _error(404, "not_found", "No such request history record.", kind="not_found_error")


def _visible_now(row: dict[str, Any], cutoff: int, now: int) -> bool:
    """Not expired, and not erased by a fence written after it was created (section 12: reads check both)."""
    return (row["kept_until"] is None or int(row["kept_until"]) > now) and int(row["created_at"]) > cutoff


#: Rows read per page of the database, before the viewer's own rows are cut from them.
_BATCH = 100


def _item(row: dict[str, Any], app_name: str | None) -> dict[str, Any]:
    summary = json.loads(row["summary_json"])
    return {
        "record_id": row["record_id"], "request_id": row.get("request_id"), "kind": row["kind"],
        "created_at": int(row["created_at"]), "kept_until": row.get("kept_until"),
        "origin_kind": row.get("origin_kind"), "app_name": app_name, "kept_parts": json.loads(row["parts_kept"]),
        "summary": summary, "tag": summary.get("tag"),
    }


def _recording_facts(held: held_recordings.Held | None) -> dict[str, Any] | None:
    return None if held is None else {"bytes": held.bytes, "kept_until": held.until, "filename": held.filename}


def _app_names(admin_path: Path, app_ids: set[str | None]) -> dict[str, str]:
    """The names of the apps a page of the viewer's own rows came through (a row with no app has none)."""
    ids = sorted(app_id for app_id in app_ids if app_id)
    if not ids:
        return {}
    conn = retention.connect(admin_path, timeout=retention.RETENTION_LOCK_TIMEOUT_SECONDS)
    try:
        marks = ",".join("?" * len(ids))
        return {str(row[0]): str(row[1]) for row in conn.execute(f"SELECT id, name FROM apps WHERE id IN ({marks})", ids)}
    finally:
        conn.close()


def _cursor(row: dict[str, Any]) -> str:
    return f"{int(row['created_at'])}:{row['record_id']}"


def _cursor_position(cursor: str | None) -> tuple[int, str] | None:
    """The position a cursor names, as the list gives cursors out. A malformed cursor raises ValueError."""
    if not cursor:
        return None
    created, separator, record_id = cursor.partition(":")
    if not separator or not record_id or not created.isdigit():
        raise ValueError(cursor)
    return int(created), record_id


def recent_chats(person_id: str, *, admin_path: Path, media_path: Path | None, limit: int,
                 now: int | None = None) -> list[dict[str, Any]]:
    """The person's own kept chats, newest first, each titled by its first user message.

    A chat appears only while history keeps its body, so a conversation the person forgot or that expired is not
    listed. The rows come from one read by the person's id, and the title is read now, not stored.
    """
    viewer = content_access.Viewer(person_id=person_id, auth_kind="session")
    now = int(time.time()) if now is None else now
    after = retention.group_cutoff(admin_path, person_id, GROUP)
    titled = []
    for row in request_history.chats_for_person(person_id, after=after, now=now, limit=limit, path=media_path):
        if not isinstance(content_access.decide(viewer, content_access.request_history_record(row), "read"),
                          content_access.Own):
            continue
        title = request_history.first_user_text(row["parts_json"])
        if title is not None:
            titled.append({"request_id": row.get("request_id"), "record_id": row["record_id"],
                           "created_at": int(row["created_at"]), "title": title})
    return titled


def create_request_history_router(
    *,
    session_provider: Callable[[Request], Any],
    mutation_validator: Callable[[Request, Any], JSONResponse | None] | None,
    admin_path: Callable[[], Path],
    media_path: Callable[[], Path | None],
    run_recording_again: Callable[[Request, held_recordings.Held], Awaitable[Response]] | None = None,
) -> APIRouter:
    router = APIRouter(tags=["requests"])

    def _viewer(request: Request) -> content_access.Viewer | JSONResponse:
        """The caller's view of the maker's rows: a delegated credential's own view, or the browser session's person."""
        auth = request.scope.get("auth_context")
        if getattr(getattr(auth, "identity", None), "auth_kind", None) is not None:
            return content_access.viewer_from_auth(auth, owner_keys=())
        session = session_provider(request)
        if session is None:
            return _error(401, "unauthorized", "An App key, an MCP grant or a sign-in is required.",
                          kind="authentication_error")
        return content_access.Viewer(person_id=str(session.subject), auth_kind="session")

    def _session_write_refusal(request: Request, viewer: content_access.Viewer) -> JSONResponse | None:
        """A write from a browser session needs the user-action header and CSRF token, as every session write does."""
        if viewer.auth_kind != "session" or mutation_validator is None:
            return None
        return mutation_validator(request, session_provider(request))

    @router.get("/gateway/v1/requests")
    @_retry_when_busy
    def list_requests(request: Request, limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
                      cursor: str | None = Query(None), tag: str | None = Query(None)) -> Any:
        request_history_capture.wait_for_ended_replies()  # a reply the caller already has is listed
        viewer = _viewer(request)
        if isinstance(viewer, JSONResponse):
            return viewer
        if tag is not None:
            try:
                run_tag.validate(tag)
            except run_tag.InvalidTag as exc:
                return _error(400, "invalid_tag", str(exc))
        try:
            before = _cursor_position(cursor)
        except ValueError:
            return _error(400, "invalid_cursor", "The cursor is not one this list gives out.")
        if not viewer.person_id:
            return {"requests": [], "next_cursor": None}
        after = retention.group_cutoff(admin_path(), viewer.person_id, GROUP)
        now = int(time.time())
        # Pages are cut in SQL from metadata. The viewer's own rows are cut from each batch, and batches are read until
        # the page is full, so a page is never short because other people's rows were in the batch.
        page: list[dict[str, Any]] = []
        next_cursor: str | None = None
        while next_cursor is None:
            batch = request_history.page_for_person(viewer.person_id, after=after, now=now, before=before,
                                                    limit=_BATCH, tag=tag, path=media_path())
            for row in batch:
                if not isinstance(content_access.decide(viewer, content_access.request_history_record(row), "read"),
                                  content_access.Own):
                    continue
                if len(page) == limit:
                    next_cursor = _cursor(page[-1])
                    break
                page.append(row)
            if len(batch) < _BATCH:
                break
            before = (int(batch[-1]["created_at"]), str(batch[-1]["record_id"]))
        names = _app_names(admin_path(), {row.get("app_id") for row in page})
        return {"requests": [_item(row, names.get(row.get("app_id"))) for row in page], "next_cursor": next_cursor}

    def _readable(viewer: content_access.Viewer, record_id: str) -> dict[str, Any] | None:
        row = request_history.get_row(record_id, path=media_path())
        if row is None:
            return None
        cutoff = retention.group_cutoff(admin_path(), str(row["person_id"]), GROUP)
        if not _visible_now(row, cutoff, int(time.time())):
            return None
        access = content_access.decide(viewer, content_access.request_history_record(row), "read")
        return row if isinstance(access, content_access.Own) else None

    @router.get("/gateway/v1/requests/{record_id}")
    @_retry_when_busy
    def read_request(record_id: str, request: Request) -> Any:
        request_history_capture.wait_for_ended_replies()  # a reply the caller already has is listed
        viewer = _viewer(request)
        if isinstance(viewer, JSONResponse):
            return viewer
        row = _readable(viewer, record_id)
        if row is None:
            return _not_found()
        try:
            content = content_access.maker_content(viewer, row)
        except PublicFailure:
            return _not_found()
        return {"record_id": content.record_id, "kind": content.kind, "created_at": content.created_at,
                "kept_until": content.kept_until, "origin_kind": content.origin_kind,
                "request_id": content.request_id, "parts": _name_files(content.parts),
                "omissions": list(content.omissions),
                "summary": content.summary, "recording": _recording_facts(_held(row))}

    def _held(row: Mapping[str, Any]) -> held_recordings.Held | None:
        return held_recordings.find(str(row["record_id"]), media_path=media_path() or media_jobs.DB_PATH, now=int(time.time()))

    def _own_recording(request: Request, record_id: str) -> held_recordings.Held | Response:
        viewer = _viewer(request)
        if isinstance(viewer, JSONResponse):
            return viewer
        row = _readable(viewer, record_id)
        if row is None:
            return _not_found()
        held = _held(row)
        return held if held is not None else _error(
            404, "recording_not_kept", "No recording is kept for this request.", kind="not_found_error")

    @router.get("/gateway/v1/requests/{record_id}/recording", response_class=FileResponse,
                summary="Download the recording of a failed transcription")
    @_retry_when_busy
    def read_recording(record_id: str, request: Request) -> Any:
        held = _own_recording(request, record_id)
        if isinstance(held, Response):
            return held
        return FileResponse(held.audio, media_type="application/octet-stream", filename=held.filename,
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.post("/gateway/v1/requests/{record_id}/run-again", summary="Transcribe a kept recording again")
    @_retry_when_busy
    async def run_again(record_id: str, request: Request) -> Any:
        """Sends the recording of a failed transcription as a new request of the caller, with what the first one asked for.
        The answer is the transcription's. A success removes the recording; a failure keeps it until it expires."""
        def allowed() -> held_recordings.Held | Response:
            viewer = _viewer(request)
            refusal = _session_write_refusal(request, viewer) if not isinstance(viewer, JSONResponse) else None
            return refusal if refusal is not None else _own_recording(request, record_id)

        held = await asyncio.to_thread(allowed)
        if isinstance(held, Response) or run_recording_again is None:
            return held if isinstance(held, Response) else _not_found()
        response = await run_recording_again(request, held)
        if 200 <= response.status_code < 300:
            await asyncio.to_thread(held_recordings.delete, [record_id], media_path=media_path() or media_jobs.DB_PATH)
        return response

    @router.delete("/gateway/v1/requests/{record_id}")
    @_retry_when_busy
    def delete_request(record_id: str, request: Request) -> Any:
        viewer = _viewer(request)
        if isinstance(viewer, JSONResponse):
            return viewer
        refusal = _session_write_refusal(request, viewer)
        if refusal is not None:
            return refusal
        row = _readable(viewer, record_id)
        if row is None:
            return _not_found()
        if isinstance(content_access.decide(viewer, content_access.request_history_record(row), "delete"),
                      content_access.Deny):
            return _privacy_refused()
        request_history.delete_row(record_id, path=media_path())
        return Response(status_code=204)

    @router.delete("/gateway/v1/requests")
    @_retry_when_busy
    def delete_all_requests(request: Request) -> Any:
        request_history_capture.wait_for_ended_replies()  # a reply the caller already has is listed
        viewer = _viewer(request)
        if isinstance(viewer, JSONResponse):
            return viewer
        refusal = _session_write_refusal(request, viewer)
        if refusal is not None:
            return refusal
        if not viewer.person_id:
            return {"deleted": 0}
        if isinstance(content_access.decide(viewer, content_access.RequestHistoryRecord(person_id=viewer.person_id),
                                            "delete"), content_access.Deny):
            return _privacy_refused()
        result = request_history.delete_all_for_person(viewer.person_id, admin_path=admin_path(),
                                                       path=media_path(), now=int(time.time()))
        if result["pending"]:
            # The records are hidden now, and maintenance deletes them (REQUEST_RETENTION.md 12).
            return JSONResponse({"deleted": 0, "pending": True}, status_code=202, headers={"Cache-Control": "no-store"})
        return {"deleted": result["deleted"]}

    def _privacy_refused() -> JSONResponse:
        return _error(403, "privacy_permission_required",
                      "Deleting request history needs the privacy permission, which only the person can grant.",
                      kind="permission_error")

    def _choice(person_id: str) -> dict[str, Any]:
        member = retention.member_choice(admin_path(), person_id, GROUP) or {}
        defaults = retention.bundled().member_defaults(retention.REQUEST_HISTORY)
        # The same policy ``decide`` reads first: when the owner's kill switch is on, nothing is kept for anyone.
        household = {**retention.household_defaults(retention.REQUEST_HISTORY),
                     **request_history.household_policy(admin_path())}
        return {
            "keep": bool(member.get("remember", defaults["remember"])),
            "retention": member.get("retention", defaults["retention"]),
            "parts": member.get("parts", list(retention.bundled().parts(retention.REQUEST_HISTORY))),
            "choices": list(retention.bundled().data["groups"][GROUP]["choices"]),
            "allowed_parts": list(retention.bundled().data["kinds"][retention.REQUEST_HISTORY]["parts"]["allowed"]),
            "household_off": bool(household["never_keep"]),
            "notice_due": request_history.notice_due(person_id, admin_path=admin_path()),
        }

    def _choice_input(body: Any) -> tuple[bool, str, list[str]] | JSONResponse:
        if not isinstance(body, dict):
            return _error(400, "invalid_request", "The body must be a JSON object.")
        keep, choice, parts = body.get("keep"), body.get("retention"), body.get("parts")
        if not isinstance(keep, bool):
            return _error(400, "invalid_retention", "keep must be true or false.")
        choices = retention.bundled().data["groups"][GROUP]["choices"]
        if choice not in choices:
            return _error(400, "invalid_retention", "retention must be one of the offered periods.")
        allowed = retention.bundled().data["kinds"][retention.REQUEST_HISTORY]["parts"]["allowed"]
        if (not isinstance(parts, list) or "accepted" not in parts
                or any(part not in allowed for part in parts) or len(set(parts)) != len(parts)):
            return _error(400, "invalid_retention", "parts must include accepted and only offered parts.")
        return keep, choice, parts

    def _save_choice(person_id: str, body: Any) -> dict[str, Any] | JSONResponse:
        choice_input = _choice_input(body)
        if isinstance(choice_input, JSONResponse):
            return choice_input
        keep, choice, parts = choice_input
        request_history.set_member_choice(person_id, keep=keep, retention_id=choice, parts=parts,
                                          admin_path=admin_path(), path=media_path(), now=int(time.time()))
        return _choice(person_id)

    def _session_person(request: Request) -> str | JSONResponse:
        session = session_provider(request)
        if session is None:
            return _error(401, "unauthorized", "Sign in required.", kind="authentication_error")
        return str(session.subject)

    @router.get("/me/api/retention", include_in_schema=False)
    @_retry_when_busy
    def get_my_retention(request: Request) -> Any:
        person = _session_person(request)
        if isinstance(person, JSONResponse):
            return person
        return _choice(person)

    @router.put("/me/api/retention", include_in_schema=False)
    @_retry_when_busy
    async def put_my_retention(request: Request) -> Any:
        session = session_provider(request)
        if session is None:
            return _error(401, "unauthorized", "Sign in required.", kind="authentication_error")
        if mutation_validator is not None:
            refusal = mutation_validator(request, session)
            if refusal is not None:
                return refusal
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "invalid_request", "The body must be a JSON object.")
        person = str(session.subject)
        return await asyncio.to_thread(_save_choice, person, body)

    def _delegated_viewer(request: Request) -> content_access.Viewer | JSONResponse:
        auth = request.scope.get("auth_context")
        if getattr(getattr(auth, "identity", None), "auth_kind", None) is None:
            return _error(401, "unauthorized", "An App key or an MCP grant is required.",
                          kind="authentication_error")
        viewer = content_access.viewer_from_auth(auth, owner_keys=())
        if viewer.auth_kind not in {"app_key", "mcp_grant"} or not viewer.person_id:
            return _error(401, "unauthorized", "An App key or an MCP grant is required.",
                          kind="authentication_error")
        return viewer

    @router.get("/gateway/v1/me/retention")
    @_retry_when_busy
    def get_delegated_retention(request: Request) -> Any:
        viewer = _delegated_viewer(request)
        if isinstance(viewer, JSONResponse):
            return viewer
        return JSONResponse(_choice(viewer.person_id), headers={"Cache-Control": "no-store"})

    @router.put("/gateway/v1/me/retention")
    @_retry_when_busy
    async def put_delegated_retention(request: Request) -> Any:
        viewer = _delegated_viewer(request)
        if isinstance(viewer, JSONResponse):
            return viewer
        if not viewer.privacy_permission:
            return _privacy_refused()
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "invalid_request", "The body must be a JSON object.")
        result = await asyncio.to_thread(_save_choice, viewer.person_id, body)
        if isinstance(result, JSONResponse):
            return result
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/me/api/retention/notice-seen", include_in_schema=False)
    @_retry_when_busy
    def dismiss_request_history_notice(request: Request) -> Any:
        """Dismiss the one-time notice for a member who predates request history. The choice does not change."""
        session = session_provider(request)
        if session is None:
            return _error(401, "unauthorized", "Sign in required.", kind="authentication_error")
        if mutation_validator is not None:
            refusal = mutation_validator(request, session)
            if refusal is not None:
                return refusal
        request_history.mark_notice_seen(str(session.subject), admin_path=admin_path(), now=int(time.time()))
        return {"notice_due": False}

    return router
