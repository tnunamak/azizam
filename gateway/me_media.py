"""Signed-in user media library and usage summary APIs.

This module is the user-facing projection over existing durable facts:
media jobs, generated asset handles, receipts, and the admin store's App
ownership. It does not execute media work and it does not read live services;
the session make routes it mounts live in ``gateway.me_make``.
"""

from __future__ import annotations

import functools
import base64
import json
import logging
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from gateway.content_access import CreationRecord, JobRecord, Own, Viewer, decide, decide_own, viewer_from_auth
from gateway.content_makers import job_receipt_ids as _job_receipt_ids
from gateway.runtime_auth import RuntimeIdentity

from gateway import asset_claims, asset_metadata, asset_types, content_makers, directory_index, library_files, admin_store, mcp_oauth_store, request_connections, server_timing, thumbnails, me_make, media_jobs, media_metadata, ownership, prompt_memory, provenance, receipt_context, receipt_store, record_ownership, request_history, retention, sqlite_startup
from gateway.admin_oidc import AdminSession
from gateway.model_ids import display_model_id
from gateway.capability_ids import CAPABILITY_LABELS, INTENT_CAPABILITIES
from gateway.media_job_intents import MODALITY_BY_INTENT
from gateway.public_failure import PublicFailure
from gateway.user_runtime import UserPortalError, get_user_try_app

SessionProvider = Callable[[Request], AdminSession | None]
MutationValidator = Callable[[Request, AdminSession], JSONResponse | None]
SignedUrlBuilder = Callable[[Request, str, str], str]
AssetPathResolver = Callable[[str], Path | None]
AssetMediaTypeResolver = Callable[[str, Path | None], str]
AssetDeleter = Callable[..., bool]
AssetCatalogProvider = Callable[[], Iterable[str]]
AssetMetadataReader = Callable[[str], Mapping[str, Any]]
PathProvider = Path | Callable[[], Path]

MEDIA_DEFAULT_LIMIT = 24
MEDIA_MAX_LIMIT = 100
USAGE_RECEIPT_LIMIT = 50
# The most failures one request may dismiss: a whole page of the person's jobs.
DISMISS_LIMIT = 100
_FAILED_OUTCOMES = frozenset({"failed", "error", "backend_failed", "refused", "rejected", "denied", "timed_out"})
# The caller was told to try again: every place for this work was taken, or its engine was in use for something else.
_BUSY_REASON = "resource_admission_denied"
_OTHER_OUTCOMES = frozenset({"success", "succeeded", "ok", "accepted", "running", "in_progress", "cancelled", "disconnected"})

_KINDS_BY_PREFIX = asset_types.asset_kind_names_by_prefix()
# Published usage keys differ from the registry's canonical capability ids.
# These are presentation compatibility spellings, never task selectors.
_USAGE_CAPABILITY_IDS = {"speech": "voice", "embed": "embeddings"}

# Asset id prefixes. ``img``, ``aud`` and ``vid`` fix the suffixes they hold; ``ast`` holds any other stored file,
# whatever its suffix, and its kind comes from the media type (gateway/asset_types.py).
_ASSET_SUFFIXES_BY_KIND = asset_types.asset_suffixes_by_prefix()


@dataclass(frozen=True)
class _Actor:
    user: Mapping[str, Any]
    role: str

    @property
    def user_id(self) -> str:
        return str(self.user["id"])

    @property
    def owner(self) -> bool:
        return self.role in {"owner", "superadmin"}


def remove_asset(
    asset_id: str,
    *,
    person_id: str | None,
    actor_kind: str,
    actor_id: str | None,
    actor_label: str | None,
    job_id: Any,
    asset_deleter: AssetDeleter,
    admin_db_path: Path,
    prompt_memory_path: Path,
    owner_keys: Iterable[str] = (),
) -> bool:
    """Delete one asset the caller already proved they own: the file, that person's kept prompt, one audit row.

    The browser Delete and the App-key ``DELETE /v1/assets/{id}`` both end here, so the two cannot drift.
    Returns whether the file was physically removed. A file with several owners is kept, and the
    caller's own ownership (``owner_keys``, ``person_id``) leaves its metadata, so the caller no longer reads it.
    """
    physical_removed = asset_deleter(
        asset_id, release_owner_keys=tuple(owner_keys), release_person_id=person_id)
    if person_id:
        prompt_memory.delete_asset_for_person(asset_id, person_id, path=prompt_memory_path)
    admin_store.record_audit(
        "media.asset.delete",
        actor_kind=actor_kind,
        actor_id=actor_id,
        actor_label=actor_label,
        target_kind="media_asset",
        target_id=asset_id,
        metadata={"physical_removed": bool(physical_removed), "job_id": job_id},
        path=admin_db_path,
    )
    return bool(physical_removed)


def create_me_media_router(
    *,
    session_provider: SessionProvider,
    mutation_validator: MutationValidator | None = None,
    signed_url_builder: SignedUrlBuilder,
    asset_path_resolver: AssetPathResolver,
    asset_media_type_resolver: AssetMediaTypeResolver,
    asset_deleter: AssetDeleter,
    asset_catalog_provider: AssetCatalogProvider | None = None,
    asset_metadata_reader: AssetMetadataReader | None = None,
    asset_storage_provider: StorageSnapshotProvider | None = None,
    admin_db_path: PathProvider = admin_store.DB_PATH,
    media_jobs_path: PathProvider = media_jobs.DB_PATH,
    receipts_path: PathProvider = receipt_store.DB_PATH,
    prompt_memory_path: PathProvider = prompt_memory.DB_PATH,
    make_runtime: me_make.MakeRuntime | None = None,
    asset_granter: Callable[[str, str], None] | None = None,
    workflow_facts: me_make.WorkflowFacts | None = None,
    job_canceler: Callable[[str], Any] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/me/api", tags=["me"])

    def find_owned_asset(request: Request, user_id: str, asset_id: str) -> dict[str, Any] | None:
        return owned_library_asset(
            user_id, asset_id,
            asset_path_resolver=asset_path_resolver,
            asset_media_type_resolver=asset_media_type_resolver,
            asset_catalog_provider=asset_catalog_provider,
            asset_metadata_reader=asset_metadata_reader,
            admin_db_path=admin_db_path,
            media_jobs_path=media_jobs_path,
            receipts_path=receipts_path,
            prompt_memory_path=prompt_memory_path,
        )

    me_make.add_make_routes(
        router,
        session_provider=session_provider,
        mutation_validator=mutation_validator,
        find_owned_asset=find_owned_asset,
        admin_db_path=admin_db_path,
        media_jobs_path=media_jobs_path,
        receipts_path=receipts_path,
        runtime=make_runtime,
        asset_path_resolver=asset_path_resolver,
        workflow_facts=workflow_facts,
    )

    def kept_records(person_id: str, job_ids: list[str], admin_path: Path, jobs_path: Path) -> dict[str, str]:
        """The person's own history record of the request that made each job: where its words are (JOB_TRUTH.md)."""
        return request_history.records_for_jobs(
            person_id, job_ids, after=retention.group_cutoff(admin_path, person_id, retention.GROUP_REQUEST_HISTORY),
            now=int(time.time()), path=jobs_path)

    @router.get("/jobs", include_in_schema=False)
    def list_jobs(request: Request) -> JSONResponse:
        try:
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            actor = _actor_from_request(request, session_provider, admin_path)
            # Even owners receive only the jobs they made (D51). Scope before pagination.
            scope = _member_media_scope(actor.user_id, admin_path)
            apps = _Apps(admin_path)
            polled_at = int(time.time())
            watch = request.query_params.get("watch") == "1"
            since = request.query_params.get("since")
            if since is not None and (not since.isdecimal() or len(since) > 12):
                raise PublicFailure("invalid_since", 400, param="since", expected="Unix timestamp")
            # Inclusive seconds replay ties; capture the watermark before reading.
            updated_since = (int(since) if since is not None else polled_at) if watch else None
            include_active = watch and since is None
            cursor = _decode_cursor(request.query_params.get("cursor"))
            rows = []
            scan_cursor = cursor
            while len(rows) <= 100:
                batch = media_jobs.recent(
                    101, app_ids=scope.app_ids, owner_key_hashes=list(scope.owner_keys or ()),
                    before=scan_cursor,
                    updated_since=updated_since, include_active=include_active,
                    path=jobs_path,
                )
                if not batch:
                    break
                rows.extend(job for job in batch if _job_in_library(job, scope))
                scan_cursor = (batch[-1]["updated_at"], batch[-1]["job_id"])
                if len(batch) < 101:
                    break
            # The viewer's own jobs made through an App they do not own are found by the maker stamp on each job (D51).
            listed = {job["job_id"] for job in rows}
            made = _maker_jobs(scope, jobs_path=jobs_path, before=cursor,
                               updated_since=updated_since, include_active=include_active)
            if made:
                rows.extend(job for job in made if job["job_id"] not in listed and _job_in_library(job, scope))
                rows.sort(key=lambda job: (job["updated_at"], job["job_id"]), reverse=True)
            page = rows[:100]
            next_cursor = _encode_cursor(page[-1]["updated_at"], page[-1]["job_id"]) if len(rows) > 100 else None
            dismissed = media_jobs.dismissed_failures(
                actor.user_id, [job["job_id"] for job in page if job.get("status") == media_jobs.STATUS_FAILED], path=jobs_path)
            kept = kept_records(actor.user_id, [job["job_id"] for job in page], admin_path, jobs_path)
            return _json({"jobs": [{**me_make._client_view(job, asset_path_resolver=asset_path_resolver, workflow_facts=workflow_facts),
                                    **({"dismissed": True} if job["job_id"] in dismissed else {}),
                                    **({"history_id": kept[job["job_id"]]} if job["job_id"] in kept else {})} for job in page],
                          "next_cursor": next_cursor, **({"polled_at": polled_at} if watch else {})})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.post("/jobs/dismiss", include_in_schema=False)
    def dismiss_jobs(request: Request, body: Any = Body(default=None)) -> JSONResponse:
        """Stop showing failures of the person's own jobs as unfinished, on each of their devices. The jobs stay."""
        try:
            session = session_provider(request)
            if session is not None and mutation_validator is not None:
                action_error = mutation_validator(request, session)
                if action_error is not None:
                    return action_error
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            actor = _actor_from_session(session, admin_path)
            scope = _member_media_scope(actor.user_id, admin_path)
            ids = body.get("job_ids") if isinstance(body, Mapping) else None
            if (not isinstance(ids, list) or not 0 < len(ids) <= DISMISS_LIMIT
                    or not all(isinstance(job_id, str) for job_id in ids)):
                raise PublicFailure("invalid_json", 400, expected="JSON object")
            jobs = media_jobs.get_many(ids, path=jobs_path)
            for job_id in ids:
                job = jobs.get(job_id)
                if job is None or not _job_in_library(job, scope):
                    raise PublicFailure("job_not_found", 404, job_id=job_id)
            media_jobs.dismiss_failures(actor.user_id, ids, path=jobs_path)
            return _json({"dismissed": sorted(media_jobs.dismissed_failures(actor.user_id, ids, path=jobs_path))})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.post("/jobs/{job_id}/cancel", include_in_schema=False)
    def cancel_own_job(job_id: str, request: Request) -> JSONResponse:
        """Cancel one job the person made, whichever of their apps or assistants asked for it."""
        try:
            session = session_provider(request)
            if session is not None and mutation_validator is not None:
                action_error = mutation_validator(request, session)
                if action_error is not None:
                    return action_error
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            actor = _actor_from_session(session, admin_path)
            job = media_jobs.get(job_id, path=jobs_path)
            if job_canceler is None or job is None or not _job_in_library(job, _member_media_scope(actor.user_id, admin_path)):
                raise PublicFailure("job_not_found", 404, job_id=job_id)
            try:
                job_canceler(job_id)
            except ValueError:  # it ended before the cancel
                raise PublicFailure("job_finished", 409, job_id=job_id) from None
            job = media_jobs.get(job_id, path=jobs_path)
            if job is None:
                raise PublicFailure("job_not_found", 404, job_id=job_id)
            return _json({"job": me_make._client_view(job, asset_path_resolver=asset_path_resolver,
                                                      workflow_facts=workflow_facts)})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.get("/jobs/{job_id}", include_in_schema=False)
    def job_detail(job_id: str, request: Request) -> JSONResponse:
        try:
            admin_path = _resolve_path(admin_db_path)
            actor = _actor_from_request(request, session_provider, admin_path)
            scope = _member_media_scope(actor.user_id, admin_path)
            jobs_path = _resolve_path(media_jobs_path)
            job = media_jobs.get(job_id, path=jobs_path)
            if job is None:
                raise PublicFailure("job_not_found", 404, job_id=job_id)
            if not _job_in_library(job, scope):
                raise PublicFailure("job_not_found", 404, job_id=job_id)
            kept = kept_records(actor.user_id, [job_id], admin_path, jobs_path)
            return _json({"job": {**me_make._client_view(job, asset_path_resolver=asset_path_resolver, workflow_facts=workflow_facts),
                                  **({"history_id": kept[job_id]} if job_id in kept else {})}})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.get("/media", include_in_schema=False)
    def list_media(request: Request) -> JSONResponse:
        try:
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            receipt_path = _resolve_path(receipts_path)
            prompt_path = _resolve_path(prompt_memory_path)
            actor = _actor_from_request(request, session_provider, admin_path)
            scope = _media_scope(request, actor, admin_path)
            if request.query_params.get("folder_state") == "1":
                storage = asset_storage_provider() if asset_storage_provider is not None else None
                result = {"media_folder": _media_folder_view(
                    actor, storage, admin_path=admin_path, jobs_path=jobs_path,
                    receipts_path=receipt_path, prompt_path=prompt_path,
                )}
                if request.query_params.get("removal_plan") == "1":
                    result["removal_plan"] = (
                        {"missing_items": _viewer_removal(
                            actor.user_id, storage, admin_path=admin_path, jobs_path=jobs_path,
                            receipts_path=receipt_path,
                        ).missing_count()} if storage is not None else None
                    )
                return _json(result)
            result = _list_media(
                request,
                scope=scope,
                signed_url_builder=signed_url_builder,
                asset_path_resolver=asset_path_resolver,
                asset_media_type_resolver=asset_media_type_resolver,
                asset_catalog_provider=asset_catalog_provider,
                asset_metadata_reader=asset_metadata_reader,
                admin_db_path=admin_path,
                media_jobs_path=jobs_path,
                receipts_path=receipt_path,
                prompt_memory_path=prompt_path,
            )
            return _json(result)
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.get("/media/{asset_id}", include_in_schema=False)
    def media_detail(asset_id: str, request: Request) -> JSONResponse:
        try:
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            receipt_path = _resolve_path(receipts_path)
            prompt_path = _resolve_path(prompt_memory_path)
            actor = _actor_from_request(request, session_provider, admin_path)
            scope = _media_scope(request, actor, admin_path)
            item = _find_asset(
                asset_id,
                scope=scope,
                request=request,
                signed_url_builder=signed_url_builder,
                asset_path_resolver=asset_path_resolver,
                asset_media_type_resolver=asset_media_type_resolver,
                asset_catalog_provider=asset_catalog_provider,
                asset_metadata_reader=asset_metadata_reader,
                admin_db_path=admin_path,
                media_jobs_path=jobs_path,
                receipts_path=receipt_path,
                prompt_memory_path=prompt_path,
            )
            if item is None:
                raise PublicFailure("asset_not_found", 404, asset_id=asset_id)
            # The words for the item's kind, so a screen that fetches one item names it as the Library does.
            return _json({"asset": item, "kinds": [asset_types.kind_names(str(item.get("kind") or asset_types.UNKNOWN_KIND))]})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.delete("/media/{asset_id}", include_in_schema=False)
    def delete_media(asset_id: str, request: Request) -> JSONResponse:
        try:
            session = session_provider(request)
            if session is not None and mutation_validator is not None:
                action_error = mutation_validator(request, session)
                if action_error is not None:
                    return action_error
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            receipt_path = _resolve_path(receipts_path)
            prompt_path = _resolve_path(prompt_memory_path)
            actor = _actor_from_session(session, admin_path)
            scope = _member_media_scope(actor.user_id, admin_path)
            item = _find_asset(
                asset_id,
                scope=scope,
                request=request,
                signed_url_builder=signed_url_builder,
                asset_path_resolver=asset_path_resolver,
                asset_media_type_resolver=asset_media_type_resolver,
                asset_catalog_provider=asset_catalog_provider,
                asset_metadata_reader=asset_metadata_reader,
                admin_db_path=admin_path,
                media_jobs_path=jobs_path,
                receipts_path=receipt_path,
                prompt_memory_path=prompt_path,
            )
            if item is None:
                raise PublicFailure("asset_not_found", 404, asset_id=asset_id)
            physical_removed = remove_asset(
                asset_id, person_id=actor.user_id, actor_kind="user", actor_id=actor.user_id,
                actor_label=str(actor.user.get("email") or actor.user_id), job_id=item.get("job_id"),
                asset_deleter=asset_deleter, admin_db_path=admin_path, prompt_memory_path=prompt_path,
                owner_keys=scope.owner_keys or (),
            )
            return _json({
                "asset_id": asset_id,
                "deleted": True,
                "physical_removed": bool(physical_removed),
            })
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.post("/media/{asset_id}/use-in-try", include_in_schema=False)
    def use_in_try(asset_id: str, request: Request) -> JSONResponse:
        """Let the person's own Try app use one item they made with another of their apps.

        An app's key reads only what that app made, so a job the website starts with the Try key cannot name such an
        item. Only the signed-in person gives it, one item at a time, and only to their own Try app. The item itself is
        given, not a copy: sending its bytes again would store a second one, because uploads lose their embedded tags."""
        try:
            session = session_provider(request)
            if session is not None and mutation_validator is not None:
                action_error = mutation_validator(request, session)
                if action_error is not None:
                    return action_error
            admin_path = _resolve_path(admin_db_path)
            actor = _actor_from_session(session, admin_path)
            item = find_owned_asset(request, actor.user_id, asset_id)
            if item is None or item.get("available") is False or asset_granter is None:
                raise PublicFailure("asset_not_found", 404, asset_id=asset_id)
            try_app = get_user_try_app(actor.user_id, path=admin_path)
            if try_app is None:
                raise UserPortalError("try_key_required", "Prepare a Try key first.", status_code=409)
            asset_granter(asset_id, str(try_app["id"]))
            return _json({"asset_id": asset_id})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.post("/media/confirm-folder", include_in_schema=False)
    def confirm_media_folder(request: Request, body: Any = Body(default=None)) -> JSONResponse:
        """The owner's one-time confirmation that this folder is the Library's media folder.

        Refuses a folder that holds none of the Library's items while the Library has items: that is
        an unmounted disk or the wrong folder. Removes nothing.
        """
        try:
            session = session_provider(request)
            if session is not None and mutation_validator is not None:
                action_error = mutation_validator(request, session)
                if action_error is not None:
                    return action_error
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            actor = _actor_from_session(session, admin_path)
            if not actor.owner:
                raise PublicFailure("media_folder_owner_required", 403)
            storage = asset_storage_provider() if asset_storage_provider is not None else None
            if storage is None or storage.folder is None:
                raise PublicFailure("media_folder_unavailable", 503)
            stored, total, _uncheckable = _folder_counts(storage, admin_path=admin_path, jobs_path=jobs_path,
                                                         receipts_path=_resolve_path(receipts_path))
            if (_expected_count(body, "items_here"), _expected_count(body, "library_items")) != (stored, total):
                raise PublicFailure("media_folder_changed", 409)
            if total and not stored:
                raise PublicFailure("media_folder_no_matches", 409)
            volume_id = prompt_memory.confirm_media_folder(
                storage.folder, owner=actor.owner, path=jobs_path, expected=storage.identity,
            )
            try:
                admin_store.record_audit(
                    "media.folder.confirm",
                    actor_kind="user",
                    actor_id=actor.user_id,
                    actor_label=str(actor.user.get("email") or actor.user_id),
                    target_kind="media_folder",
                    target_id=volume_id,
                    metadata={"library_items": total, "items_here": stored},
                    path=admin_path,
                )
            except Exception:  # the confirmation is committed; the audit row is a record, not the change
                logging.getLogger(__name__).exception("could not record the media folder confirmation")
            return _json({"confirmed": True})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.post("/media/remove-missing", include_in_schema=False)
    def remove_missing_media(request: Request, body: Any = Body(default=None)) -> JSONResponse:
        """Drop the caller's Library and job entries whose files are gone.

        Refuses when the media folder cannot be read. It also refuses when the folder holds no media file
        and the caller has entries to drop: an empty folder is what an unmounted volume looks like, and
        there every entry would read as gone. A file counts as gone only when nothing in the folder holds
        its digest, under any suffix. Stored files and receipts are never touched.
        """
        try:
            session = session_provider(request)
            if session is not None and mutation_validator is not None:
                action_error = mutation_validator(request, session)
                if action_error is not None:
                    return action_error
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            prompt_path = _resolve_path(prompt_memory_path)
            actor = _actor_from_session(session, admin_path)
            storage = asset_storage_provider() if asset_storage_provider is not None else None
            if storage is None or storage.folder is None:
                raise PublicFailure("media_folder_unavailable", 503)
            plan = _viewer_removal(
                actor.user_id, storage, admin_path=admin_path, jobs_path=jobs_path,
                receipts_path=_resolve_path(receipts_path),
            )
            if plan.missing_count() > _expected_count(body, "expected_missing"):
                raise PublicFailure("media_folder_changed", 409)
            if (plan.gone_assets or plan.job_ids) and not storage.digests:
                raise PublicFailure("media_folder_unavailable", 503, copy="media_folder_empty")
            if plan.gone_assets or plan.job_ids:
                removed_jobs = prompt_memory.remove_missing_media(
                    actor.user_id, plan.gone_assets, plan.hides, plan.job_ids,
                    path=jobs_path, media_folder=storage.folder, media_identity=storage.identity,
                    prompt_path=prompt_path,
                )
                counts = {"removed_assets": len(plan.gone_assets), "removed_jobs": removed_jobs}
                try:
                    admin_store.record_audit(
                        "media.library.remove_missing",
                        actor_kind="user",
                        actor_id=actor.user_id,
                        actor_label=str(actor.user.get("email") or actor.user_id),
                        target_kind="media_library",
                        target_id=actor.user_id,
                        metadata=counts,
                        path=admin_path,
                    )
                except Exception:  # the removal is committed; the summary is a record, not the removal
                    logging.getLogger(__name__).exception("could not record the remove-missing summary")
                return _json(counts)
            return _json({"removed_assets": 0, "removed_jobs": 0})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.get("/media/{asset_id}/download", include_in_schema=False)
    def media_download(asset_id: str, request: Request) -> JSONResponse:
        try:
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            receipt_path = _resolve_path(receipts_path)
            prompt_path = _resolve_path(prompt_memory_path)
            actor = _actor_from_request(request, session_provider, admin_path)
            scope = _media_scope(request, actor, admin_path)
            item = _find_asset(
                asset_id,
                scope=scope,
                request=request,
                signed_url_builder=signed_url_builder,
                asset_path_resolver=asset_path_resolver,
                asset_media_type_resolver=asset_media_type_resolver,
                asset_catalog_provider=asset_catalog_provider,
                asset_metadata_reader=asset_metadata_reader,
                admin_db_path=admin_path,
                media_jobs_path=jobs_path,
                receipts_path=receipt_path,
                prompt_memory_path=prompt_path,
            )
            if item is None:
                raise PublicFailure("asset_not_found", 404, asset_id=asset_id)
            if item.get("available") is False:
                raise PublicFailure("asset_unavailable", 404, asset_id=asset_id, reason="file missing")
            mode = request.query_params.get("metadata", "none")
            if mode not in {"none", "full"}:
                raise PublicFailure("invalid_metadata", 400, param="metadata", accepted=["none", "full"])
            if mode == "full" and not item.get("workflow_download_url"):
                raise PublicFailure("prompt_not_accessible", 403, asset_id=asset_id)
            return _json({"asset_id": asset_id, "download_url": signed_url_builder(request, asset_id, mode)})
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    @router.get("/usage/summary", include_in_schema=False)
    def usage_summary(request: Request) -> JSONResponse:
        try:
            admin_path = _resolve_path(admin_db_path)
            jobs_path = _resolve_path(media_jobs_path)
            receipt_path = _resolve_path(receipts_path)
            actor = _actor_from_request(request, session_provider, admin_path)
            summary = _usage_summary(
                request,
                actor=actor,
                admin_db_path=admin_path,
                media_jobs_path=jobs_path,
                receipts_path=receipt_path,
                asset_catalog_provider=asset_catalog_provider,
                asset_metadata_reader=asset_metadata_reader,
                asset_path_resolver=asset_path_resolver,
            )
            return _json(summary)
        except (PublicFailure, UserPortalError) as exc:
            return _error_response(exc)

    return router


@dataclass(frozen=True)
class StorageSnapshot:
    """The media folder as it was listed once: the digest of every stored file, under any suffix."""

    digests: frozenset[str]
    folder: Path | None = None
    identity: tuple[int, int] | None = None
    # The digests that the owner's own storage holds. They are kept too, but they say nothing about the folder: an
    # unmounted folder must still look empty.
    elsewhere: frozenset[str] = frozenset()


StorageSnapshotProvider = Callable[[], "StorageSnapshot | None"]


def create_storage_snapshot_provider(cache_dir: Path) -> StorageSnapshotProvider:
    """List the media folder, or return None when it cannot be seen.

    None covers a folder that is missing, not a directory, or unreadable. A folder that cannot be
    seen must never be read as "everything is gone". A readable folder is listed even when it holds
    no media file (empty, or only sidecars or scratch files): the removal decides what that means.
    """

    def snapshot() -> StorageSnapshot | None:
        try:
            if not cache_dir.is_dir():
                return None
            before = cache_dir.stat()
            names = os.listdir(cache_dir)
            after = cache_dir.stat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                return None
        except OSError:
            return None
        digests = frozenset(digest for digest in map(directory_index.stored_digest, names) if digest is not None)
        elsewhere = frozenset(filter(None, map(directory_index.stored_digest, library_files.names(cache_dir, ()))))
        return StorageSnapshot(digests, cache_dir, (after.st_dev, after.st_ino), elsewhere)

    return snapshot


def _media_folder_view(
    actor: _Actor, storage: StorageSnapshot | None, *, admin_path: Path, jobs_path: Path, receipts_path: Path,
    prompt_path: Path,
) -> dict[str, Any] | None:
    """The folder's confirmation state for the Library. Only the owner sees where the folder is and what it holds.

    None when the folder cannot be seen: the Library's own read shows that failure.
    """
    if storage is None or storage.folder is None:
        return None
    try:
        state = prompt_memory.media_folder_state(
            storage.folder, path=jobs_path, prompt_path=prompt_path, expected=storage.identity,
        )
    except PublicFailure:
        return None
    if state == "confirmed" or not actor.owner:
        return {"state": state}
    stored, total, uncheckable = _folder_counts(storage, admin_path=admin_path, jobs_path=jobs_path,
                                                receipts_path=receipts_path)
    return {
        "state": state, "path": str(storage.folder), "library_items": total, "items_here": stored,
        "uncheckable_items": uncheckable,
    }


_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


def _folder_counts(
    storage: StorageSnapshot, *, admin_path: Path, jobs_path: Path, receipts_path: Path,
) -> tuple[int, int, int]:
    """(items whose file is in the folder, checkable Library items, uncheckable Library items), across everyone.

    The Library items are the assets the finished jobs name, including items a person hid from their view.
    A present shared file remains evidence even after another person deletes their entry. An id whose
    digest is not 64 hex characters cannot be matched to a file, so it is in neither count; the caller
    reports it apart, and a Library with only such ids is unverifiable rather than present. A file someone
    deleted on purpose (the deletion removed the file itself) is not a lost item, so it is in neither count
    while its file stays absent.
    """
    named: dict[str, None] = {}
    removed = _audited_deletions(admin_path, removed_only=True)
    for job, _receipt in _scoped_jobs(_MediaScope(app_ids=None), jobs_path=jobs_path, receipts_path=receipts_path):
        for asset in _iter_job_assets(job):
            asset_id = str(asset.get("asset_id") or asset.get("id") or "")
            if asset_id and not (asset_id in removed and _digest_of(asset_id) not in storage.digests):
                named[asset_id] = None
    checkable = [asset_id for asset_id in named if _is_checkable(asset_id)]
    stored = sum(1 for asset_id in checkable if _digest_of(asset_id) in storage.digests)
    return stored, len(checkable), len(named) - len(checkable)


def _expected_count(body: Any, name: str) -> int:
    value = body.get(name) if isinstance(body, dict) else None
    if type(value) is not int or value < 0:
        raise PublicFailure("invalid_inputs", 400, param=name)
    return value


def _is_checkable(asset_id: str) -> bool:
    return _HEX_DIGEST.fullmatch(_digest_of(asset_id)) is not None


def _digest_of(asset_id: str) -> str:
    return asset_id.split("_", 1)[1] if isinstance(asset_id, str) and "_" in asset_id else ""


def _is_stored(asset_id: str, storage: StorageSnapshot) -> bool:
    """Whether a file holds the asset's bytes. An id that cannot be checked counts as stored.

    A set lookup in the one listing; the folder is not scanned again for each asset. Removal uses this,
    and the folder evidence counts use the same rule, so an id that cannot be checked is never removed
    and never counted.
    """
    return not _is_checkable(asset_id) or _digest_of(asset_id) in storage.digests or _digest_of(asset_id) in storage.elsewhere


@dataclass(frozen=True)
class _Removal:
    gone_assets: tuple[str, ...]
    hides: tuple[tuple[str, str], ...]
    job_ids: tuple[str, ...]
    unshown_jobs: tuple[str, ...] = ()

    def missing_count(self) -> int:
        """What the caller sees as removable: the gone items, plus a job entry no gone item covers.

        A job whose assets are all already hidden or gone from the Library leaves no item to show, yet
        its entry is deleted. The read-only plan and the action compare this one number.
        """
        return len(self.gone_assets) + len(self.unshown_jobs)


def _viewer_removal(
    user_id: str, storage: StorageSnapshot, *, admin_path: Path, jobs_path: Path,
    receipts_path: Path,
) -> _Removal:
    """The same current selection for the read-only plan and the destructive action."""
    scope = _member_media_scope(user_id, admin_path)
    return _plan_removal(
        _scoped_jobs(scope, jobs_path=jobs_path, receipts_path=receipts_path),
        is_stored=lambda asset_id: _is_stored(asset_id, storage),
        already_hidden=(
            _deleted_asset_ids(scope, admin_path),
            media_jobs.hidden_assets(scope.user_ids or (), path=jobs_path),
        ),
    )


def _plan_removal(
    jobs: Iterable[tuple[Mapping[str, Any], Mapping[str, Any] | None]],
    *,
    is_stored: Callable[[str], bool],
    already_hidden: tuple[Mapping[str, float], set[tuple[str, str]]],
) -> _Removal:
    """What to remove, decided from each job's own record and the files, not from the Library listing.

    A job goes only when every asset its record names is gone. Otherwise each gone asset is
    hidden as that job made it.
    """
    deleted, hidden = already_hidden
    gone_assets: dict[str, None] = {}
    hides: list[tuple[str, str]] = []
    job_ids: list[str] = []
    unshown_jobs: list[str] = []
    for job, _receipt in jobs:
        if job.get("status") != media_jobs.STATUS_SUCCEEDED:
            continue
        named = [str(asset.get("asset_id") or asset.get("id") or "") for asset in _iter_job_assets(job)]
        named = [asset_id for asset_id in dict.fromkeys(named) if asset_id]
        if not named:
            continue
        gone = [asset_id for asset_id in named if not is_stored(asset_id)]
        job_id = str(job.get("job_id") or "")
        if not gone or not job_id:
            continue
        everything_gone = len(gone) == len(named)
        for asset_id in gone:
            if not _deleted_since(job, asset_id, deleted) and (asset_id, job_id) not in hidden:
                gone_assets[asset_id] = None
            if not everything_gone and (asset_id, job_id) not in hidden:
                hides.append((asset_id, job_id))
        if everything_gone:
            job_ids.append(job_id)
            if all(_deleted_since(job, asset_id, deleted) or (asset_id, job_id) in hidden for asset_id in gone):
                unshown_jobs.append(job_id)
    return _Removal(tuple(gone_assets), tuple(hides), tuple(job_ids), tuple(unshown_jobs))


def _resolve_path(provider: PathProvider) -> Path:
    return provider() if callable(provider) else provider


@dataclass(frozen=True)
class _MediaScope:
    app_ids: list[str] | None
    person_id: str | None = None
    viewer_person_id: str | None = None
    user_ids: list[str] | None = None
    owner_keys: frozenset[str] | None = None
    audit_everyone: bool = False
    _app_viewer: Viewer = field(init=False, repr=False, compare=False)
    _key_viewer: Viewer = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        # One immutable readable set per scope, reused across every receipt/job.
        identity = RuntimeIdentity(name="", key_hash="", person_id=self.viewer_person_id, auth_kind="session")
        object.__setattr__(self, "_app_viewer", viewer_from_auth(identity,
                           owner_keys=(f"app:{app_id}" for app_id in (self.app_ids or ()))))
        object.__setattr__(self, "_key_viewer", viewer_from_auth(identity, owner_keys=self.owner_keys or ()))


def _actor_from_request(
    request: Request,
    session_provider: SessionProvider,
    admin_db_path: Path,
) -> _Actor:
    session = session_provider(request)
    if session is None:
        raise PublicFailure("not_authenticated", 401)
    return _actor_from_session(session, admin_db_path)


def _actor_from_session(session: AdminSession | None, admin_db_path: Path) -> _Actor:
    if session is None:
        raise PublicFailure("not_authenticated", 401)
    user = admin_store.get_user(session.subject, path=admin_db_path)
    if user is None:
        raise PublicFailure("session_user_not_found", 401)
    role = _live_role_for_user(str(user["id"]), admin_db_path)
    return _Actor(user=user, role=role)


def create_asset_catalog_provider(cache_dir: Path) -> AssetCatalogProvider:
    # Callers can supply an independent metadata reader. Only the gateway's paired
    # disk reader can narrow the catalog by the claims on these same sidecars.
    return LibraryCatalog(cache_dir).__call__


class LibraryCatalog:
    """The disk catalog paired with the gateway's digest-based metadata reader."""

    def __init__(self, directory: PathProvider):
        self.directory = directory

    def __call__(self) -> list[str]:
        return self.scan()[0]

    def contains(self, asset_id: str) -> bool:
        """Which ids the sidecar or the stored filename contributes for this digest."""
        parsed = _parse_asset_id(asset_id)
        if parsed is None:
            return False
        kind, digest = parsed
        directory = _resolve_path(self.directory)
        ident, _ = asset_metadata.catalog_note(str(directory / (digest + ".meta.json")))
        if ident == asset_id:
            return True
        # Older sidecars can omit the id. A caller cannot invent another prefix
        # for the same bytes just because its path resolver would find them.
        names = directory_index.names(directory)
        if names is None:
            return False
        for name in names:
            if name.startswith(digest):
                stem, suffix = os.path.splitext(name)
                if stem == digest and _prefix_for_suffix(suffix.lower()) == kind and (directory / name).is_file():
                    return True
        away = library_files.stored_name(directory, digest)
        return away is not None and _prefix_for_suffix(os.path.splitext(away)[1].lower()) == kind

    def scan(self, scope: _MediaScope | None = None) -> tuple[list[str], dict[str, asset_metadata.CatalogNote]]:
        directory = _resolve_path(self.directory)
        names = directory_index.names(directory)
        if names is None:
            if not directory.exists():
                return [], {}
            names = os.listdir(directory)
        names = library_files.names(directory, names)
        ids: set[str] = set()
        candidates: dict[str, asset_metadata.CatalogNote] = {}
        select = partial(_cache_candidate, scope) if scope is not None else None
        prefix = os.path.join(str(directory), "")
        for name in names:
            if not name.endswith(".meta.json"):
                continue
            ident, note = asset_metadata.catalog_note(prefix + name, select)
            digest = name.removesuffix(".meta.json")
            if scope is not None:
                if note is not None:
                    candidates[digest] = note
                elif not ident or (len(digest) == 64 and ident.endswith("_" + digest)):
                    continue
                # A misplaced sidecar may name a different digest. Check that id
                # against its own sidecar below, never the misplaced file's claims.
            if ident and _parse_asset_id(ident) is not None:
                ids.add(ident)
        # The suffix can name a different kind from the one recorded in metadata.
        for name in names:
            if scope is not None and name[:64] not in candidates:
                continue
            digest, suffix = os.path.splitext(name)
            if _HEX_DIGEST.fullmatch(digest):
                ident = f"{_prefix_for_suffix(suffix.lower())}_{digest}"
                if ident not in ids and library_files.kept(directory / name):
                    ids.add(ident)
        return sorted(ids), candidates


def _cache_candidate(scope: _MediaScope, makers: Iterable[str], owners: Iterable[str]) -> bool:
    """Only a prefilter. The full maker decision follows after receipt lookup."""
    return scope.viewer_person_id in makers or (bool(owners) and decide_own(scope._key_viewer, owners))


def conservative_asset_deleter(
    *,
    metadata_reader: AssetMetadataReader,
    asset_path_resolver: AssetPathResolver,
    metadata_path_resolver: Callable[[str], Path | None],
    metadata_writer: Callable[[str, Mapping[str, Any]], None],
    prompt_memory_path: PathProvider | None = None,
    on_removed: Callable[[str, Mapping[str, Any]], None] | None = None,
) -> AssetDeleter:
    """Remove an asset file nobody else owns; for a shared one keep the file and release the caller's claim.

    ``on_removed(asset_id, metadata)`` runs when the file is about to go, with the sidecar it had, so a copy made from the
    file elsewhere can go with it. A hook that fails does not stop the delete."""
    def delete(asset_id: str, *, release_owner_keys: Iterable[str] = (), release_person_id: str | None = None) -> bool:
        from gateway.prompt_metadata_migration import CACHE_MUTATION_LOCK
        removed = False
        # Asset storage records owners and makers under this lock. Check them
        # under it too, so an owner added after a check cannot lose the file.
        with CACHE_MUTATION_LOCK:
            metadata = metadata_reader(asset_id)
            owners = {
                str(owner)
                for owner in metadata.get("owner_key_hashes") or []
                if isinstance(owner, str)
            }
            remaining = owners - set(release_owner_keys)
            makers = [m for m in metadata.get("maker_person_ids") or [] if isinstance(m, str)]
            # Every owner key and every maker is the caller's: nobody else holds it, so it goes.
            all_callers = bool(release_owner_keys) and not remaining and all(m == release_person_id for m in makers)
            if not all_callers and (len(owners) > 1 or len(metadata.get("maker_person_ids") or []) > 1):
                released = dict(metadata)
                # Never release the last owner key: another maker may still read through it.
                if remaining and remaining != owners:
                    released["owner_key_hashes"] = sorted(remaining)
                    asset_claims.keep_only(released, remaining)
                # A lone maker stays: dropping them would let every remaining owner key read a private creation.
                if len(makers) > 1 and release_person_id in makers:
                    released["maker_person_ids"] = [m for m in makers if m != release_person_id]
                if released != dict(metadata):
                    released["updated_at"] = int(time.time())
                    metadata_writer(asset_id, released)
                return False
            source = asset_path_resolver(asset_id)
            if on_removed is not None:
                try:
                    on_removed(asset_id, metadata)
                except Exception:  # noqa: BLE001 - a copy elsewhere never keeps a Library item alive
                    logging.getLogger(__name__).warning("on_removed hook failed for %s", asset_id, exc_info=True)
            thumbnails.remove_thumbnail(source)
            if library_files.kept(source):
                library_files.let_go(source)
                removed = True
            for path in (source, metadata_path_resolver(asset_id)):
                if path is not None and path.exists():
                    path.unlink()
                    removed = True
            if removed:
                prompt_memory.delete_asset(asset_id, path=_resolve_path(prompt_memory_path) if prompt_memory_path is not None else None)
        return removed

    return delete


def _prefix_for_suffix(suffix: str) -> str:
    """The asset id prefix for a stored file's suffix: the fixed prefix that lists it, else ``ast``."""
    for prefix, suffixes in _ASSET_SUFFIXES_BY_KIND.items():
        if suffix in suffixes:
            return prefix
    return "ast"


def _parse_asset_id(asset_id: str) -> tuple[str, str] | None:
    if not isinstance(asset_id, str) or "_" not in asset_id:
        return None
    kind, digest = asset_id.split("_", 1)
    if kind not in _ASSET_SUFFIXES_BY_KIND:
        return None
    if not _HEX_DIGEST.fullmatch(digest):
        return None
    return kind, digest


def _live_role_for_user(user_id: str, path: Path) -> str:
    roles = admin_store.effective_admin_roles("user", user_id, path=path)
    for role in ("owner", "superadmin", "admin"):
        if role in roles:
            return role
    return "none"


def _owned_app_ids(user_id: str, path: Path) -> list[str]:
    return [
        str(app["id"])
        for app in admin_store.list_apps_for_user(user_id, path=path)
        if app.get("id")
    ]


def _media_scope(request: Request, actor: _Actor, admin_db_path: Path) -> _MediaScope:
    for name in ("scope", "owner", "person"):
        if name in request.query_params:
            raise PublicFailure("param_not_supported", 400, copy="unsupported_field", param=name)
    return _member_media_scope(actor.user_id, admin_db_path)


def _member_media_scope(user_id: str, admin_db_path: Path, *, person_id: str | None = None, viewer_person_id: str | None = None) -> _MediaScope:
    scope = _MediaScope(
        app_ids=_owned_app_ids(user_id, admin_db_path),
        person_id=person_id or user_id,
        viewer_person_id=viewer_person_id or user_id,
        user_ids=[user_id],
    )
    return _MediaScope(
        app_ids=scope.app_ids,
        person_id=scope.person_id,
        viewer_person_id=scope.viewer_person_id,
        user_ids=scope.user_ids,
        owner_keys=frozenset(_credential_hashes_for_scope(scope, admin_db_path) or ()),
    )


def _list_media(
    request: Request,
    *,
    scope: _MediaScope,
    signed_url_builder: SignedUrlBuilder,
    asset_path_resolver: AssetPathResolver,
    asset_media_type_resolver: AssetMediaTypeResolver,
    asset_catalog_provider: AssetCatalogProvider | None,
    asset_metadata_reader: AssetMetadataReader | None,
    admin_db_path: Path,
    media_jobs_path: Path,
    receipts_path: Path,
    prompt_memory_path: Path,
) -> dict[str, Any]:
    limit = _bounded_int(request.query_params.get("limit"), MEDIA_DEFAULT_LIMIT, MEDIA_MAX_LIMIT)
    cursor = _decode_cursor(request.query_params.get("cursor"))
    sources = _media_sources(scope, admin_db_path)
    source_filter = _media_source_filter(request, scope)
    with server_timing.span("db"):
        entries = _media_entries(
            request=request,
            scope=scope,
            signed_url_builder=signed_url_builder,
            asset_path_resolver=asset_path_resolver,
            asset_media_type_resolver=asset_media_type_resolver,
            asset_catalog_provider=asset_catalog_provider,
            asset_metadata_reader=asset_metadata_reader,
            admin_db_path=admin_db_path,
            media_jobs_path=media_jobs_path,
            receipts_path=receipts_path,
            prompt_memory_path=prompt_memory_path,
        )
    entries = _listed_entries(entries)
    page = _entry_page(entries, request, source_filter, cursor, limit + 1)
    next_cursor = None
    if len(page) > limit:
        last = page[limit - 1]
        next_cursor = _encode_cursor(*last.sort_key)
        page = page[:limit]
    with server_timing.span("build"):
        assets = [entry.build(False) for entry in page]
    return {
        "schema_version": 1,
        "authenticated": True,
        "scope": "me",
        "default_scope": "self",
        "source": source_filter,
        "sources": sources,
        "assets": assets,
        "next_cursor": next_cursor,
        "has_more": next_cursor is not None,
        "models": sorted({entry.model for entry in entries if entry.model}),
        # The kinds that occur in the viewer's whole Library, with their words (gateway/asset_types.py), so a filter
        # lists only what exists and the web keeps no table of kind names.
        "kinds": [asset_types.kind_names(kind) for kind in sorted({entry.kind for entry in entries})],
    }


def owned_library_asset(
    user_id: str,
    asset_id: str,
    *,
    asset_path_resolver: AssetPathResolver,
    asset_media_type_resolver: AssetMediaTypeResolver,
    asset_catalog_provider: AssetCatalogProvider | None,
    asset_metadata_reader: AssetMetadataReader | None,
    admin_db_path: PathProvider,
    media_jobs_path: PathProvider,
    receipts_path: PathProvider,
    prompt_memory_path: PathProvider,
) -> dict[str, Any] | None:
    """Return the person's Library item for an asset, or None.

    None also covers an asset the person deleted. The item carries no
    download links, so it works off the HTTP path (for example, in a job).
    """
    admin_path = _resolve_path(admin_db_path)
    return _find_asset(
        asset_id,
        scope=_member_media_scope(user_id, admin_path),
        request=None,  # type: ignore[arg-type]
        signed_url_builder=lambda request, asset_id, mode: None,  # type: ignore[arg-type,return-value]
        asset_path_resolver=asset_path_resolver,
        asset_media_type_resolver=asset_media_type_resolver,
        asset_catalog_provider=asset_catalog_provider,
        asset_metadata_reader=asset_metadata_reader,
        admin_db_path=admin_path,
        media_jobs_path=_resolve_path(media_jobs_path),
        receipts_path=_resolve_path(receipts_path),
        prompt_memory_path=_resolve_path(prompt_memory_path),
    )


def holds_cached_asset(
    user_id: str, asset_id: str, *, asset_metadata_reader: AssetMetadataReader, admin_db_path: PathProvider,
) -> bool:
    """Whether the Library's rule makes this stored file the person's: they made it or hold its owner key. This is the
    test every Library listing applies to a stored file (``_cache_in_library``), asked for one file without building a
    listing. It reads the file's sidecar only: a claim goes when the person deletes the item, so a file they deleted
    is not theirs, and the same bytes uploaded again are."""
    admin_path = _resolve_path(admin_db_path)
    metadata = dict(asset_metadata_reader(asset_id) or {})
    return _cache_in_library(asset_id, metadata, None, _member_media_scope(user_id, admin_path), _Apps(admin_path))


def _find_asset(
    asset_id: str,
    *,
    scope: _MediaScope,
    request: Request,
    signed_url_builder: SignedUrlBuilder,
    asset_path_resolver: AssetPathResolver,
    asset_media_type_resolver: AssetMediaTypeResolver,
    asset_catalog_provider: AssetCatalogProvider | None,
    asset_metadata_reader: AssetMetadataReader | None,
    admin_db_path: Path,
    media_jobs_path: Path,
    receipts_path: Path,
    prompt_memory_path: Path,
) -> dict[str, Any] | None:
    if not asset_id:
        return None
    for entry in _media_entries(
        only=asset_id,
        request=request,
        scope=scope,
        signed_url_builder=signed_url_builder,
        asset_path_resolver=asset_path_resolver,
        asset_media_type_resolver=asset_media_type_resolver,
        asset_catalog_provider=asset_catalog_provider,
        asset_metadata_reader=asset_metadata_reader,
        admin_db_path=admin_db_path,
        media_jobs_path=media_jobs_path,
        receipts_path=receipts_path,
        prompt_memory_path=prompt_memory_path,
    ):
        return entry.build(True)
    return None


# The metadata handlers whose tags are read in this process; every other kind needs ``ffprobe``.
_EXIF_HANDLERS = frozenset({"jpeg", "webp"})


def _picture_handler(path: Path) -> str | None:
    """``png`` or an EXIF handler for a listed picture suffix whose tags are read in this process, else None."""
    handler = asset_types.FORMAT_HANDLERS.get(asset_types.SUFFIX_MEDIA_TYPES.get(path.suffix.lower()))
    return handler if handler == "png" or handler in _EXIF_HANDLERS else None


_EMBEDDED_MEMO = asset_metadata.FileMemo(64 * 1024 * 1024)


def _embedded_provenance_cached(path: Path | None, *, probe: bool) -> dict[str, Any]:
    """Embedded provenance, remembered per file version.

    ``probe=False`` skips audio and video, whose tags need an ``ffprobe``
    process (tens of milliseconds each). The result is read-only.
    """
    if path is None:
        return {}
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = str(path)
    stamp = asset_metadata.version(stat)
    hit = _EMBEDDED_MEMO.get(key, stamp)
    if hit is not None:
        return hit
    if not probe and _picture_handler(path) is None:
        return {}
    value = _embedded_provenance(path)
    try:
        if asset_metadata.version(path.stat()) == stamp:
            _EMBEDDED_MEMO.put(key, stamp, value)
    except OSError:
        pass  # The file disappeared during the read.
    return value


class _Apps(content_makers.Apps):
    """Apps and credential-to-app links, read once for a whole listing."""

    def __init__(self, admin_db_path: Path) -> None:
        super().__init__(admin_db_path)
        self._by_hash: dict[str, dict[str, Any]] | None = None

    def by_hash(self) -> dict[str, dict[str, Any]]:
        if self._by_hash is None:
            self._by_hash = _credential_app_by_hash(self._path)
        return self._by_hash


@dataclass(slots=True)
class _Entry:
    """What filtering, sorting and paging need, without opening the file.

    ``build(probe)`` makes the full Library item. ``probe=True`` also reads
    audio and video tags with ``ffprobe``; the list leaves that to the detail view.
    """

    asset_id: str
    kind: str
    created_at: int | None
    model: str | None
    workflow: str | None
    prompt: str | None
    source_id: str | None
    build: Callable[[bool], dict[str, Any]]
    #: The assets this item was made from (``origin.sources``) and the pictures it is shown with (a video's poster).
    sources: tuple[str, ...] = ()
    posters: tuple[str, ...] = ()
    #: False for a file stored only so a run could name it as its input: no prompt, receipt, job or origin of its own.
    made: bool = True

    @property
    def sort_key(self) -> tuple[int, str]:
        return (int(self.created_at or 0), self.asset_id)


def _media_items(**kwargs: Any) -> list[dict[str, Any]]:
    return [entry.build(True) for entry in _media_entries(**kwargs)]


def _library_viewer(scope: _MediaScope) -> Viewer:
    """The Library reads as the signed-in person. Owning an App gives this person nothing (D51)."""
    return Viewer(person_id=scope.viewer_person_id, auth_kind="session")


def _receipt_of(job: Mapping[str, Any], receipts: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The receipt that describes the job. Parent and legacy links are only lookups for this."""
    return next((receipts[key] for key in _job_receipt_ids(job) if key in receipts), None)


def _label_receipt(receipt: Mapping[str, Any] | None, viewer: Viewer, apps: _Apps) -> Mapping[str, Any] | None:
    """The receipt that may describe a job's item. A job's lookup can reach a receipt through the parent link its
    client chose, so the receipt describes the item only when the viewer may read it (D51). Otherwise the item takes
    the neutral source its job records, never the source of another person's request. The Library and the usage
    summary both check it this way.
    """
    if receipt is None or record_ownership.owns_record("receipt", receipt, viewer=viewer, apps=apps):
        return receipt
    return None


def _job_in_library(job: Mapping[str, Any], scope: _MediaScope) -> bool:
    """Whether the viewer may read this job and its items, by the maker stamped on the job when it was made.

    A receipt or a parent link names no maker here: a client chooses its parent, so a parent link would let it claim
    another person's job. Unscoped totals skip the decision.
    """
    if scope.app_ids is None:
        return True
    record = JobRecord(
        person_id=str(job.get("maker_person_id") or "") or None,
        app_id=str(job.get("app_id") or "") or None,
        credential_id=str(job.get("maker_credential_id") or "") or None,
    )
    return isinstance(decide(_library_viewer(scope), record, "read"), Own)


def _cache_in_library(
    asset_id: str, metadata: Mapping[str, Any], receipt: Mapping[str, Any] | None, scope: _MediaScope, apps: _Apps,
) -> bool:
    """Whether the viewer may read a cached item. Its recorded makers come first, then its receipt's maker."""
    owners = {str(value) for value in metadata.get("owner_key_hashes") or [] if isinstance(value, str)}
    recorded = [str(value) for value in metadata.get("maker_person_ids") or [] if isinstance(value, str)]
    app_id = str((receipt or {}).get("app_id") or "") or None
    makers = content_makers.row_makers(
        explicit=recorded or [str((receipt or {}).get("maker_person_id") or "")], app_id=app_id,
        owner_keys=sorted(owners), apps=apps,
    )
    record = CreationRecord(asset_id, owner_keys=frozenset(owners), maker_person_ids=makers, app_id=app_id)
    return isinstance(decide(_library_viewer(scope), record, "read"), Own)


def _receipt_opens(receipt: Mapping[str, Any] | None, scope: _MediaScope, apps: _Apps) -> bool:
    """Whether the viewer can open this receipt. A shared App's receipt names no person, so someone the App named as
    the maker of a file has the file and not the receipt (gateway/signed_names.py)."""
    if receipt is None or scope.viewer_person_id is None:
        return True
    return content_makers.row_makers(
        explicit=[str(receipt.get("maker_person_id") or "")], app_id=str(receipt.get("app_id") or "") or None,
        owner_keys=[str(receipt.get("owner_key_hash") or "")], apps=apps,
    ) == (scope.viewer_person_id,)


def _maker_jobs(
    scope: _MediaScope, *, jobs_path: Path, before: tuple[int, str] | None,
    updated_since: int | None, include_active: bool,
) -> list[dict[str, Any]]:
    """The jobs the viewer made, found by the maker stamp on each job and filtered as the job list filters.

    The stamp lives on the job, so a job stays listed after its receipt is pruned. These can sit in an App the viewer
    does not own, which the App-scoped query never reads. One page and one more is enough: the caller merges the two
    lists and cuts the page.
    """
    person_id = scope.viewer_person_id
    if not person_id:
        return []
    return media_jobs.recent(
        101, maker_person_ids=[person_id], before=before, updated_since=updated_since,
        include_active=include_active, path=jobs_path,
    )


def _scoped_jobs(
    scope: _MediaScope, *, jobs_path: Path, receipts_path: Path, only: str | None = None,
) -> list[tuple[dict[str, Any], Mapping[str, Any] | None]]:
    """Every finished job the viewer may read, newest first, with its receipt. Reads the jobs in one query and their receipts in a few.
    ``only`` leaves out the jobs that do not mention this asset."""
    jobs = [
        job for job in media_jobs.recent(
            limit=media_jobs.count(path=jobs_path),
            audience="internal",
            status=media_jobs.STATUS_SUCCEEDED,
            # Only a job stamped with the viewer can be theirs, so the others are not read at all.
            maker_person_ids=None if scope.app_ids is None else [scope.viewer_person_id or ""],
            mentioning=only,
            path=jobs_path,
        )
        if _job_in_library(job, scope)
    ]
    receipts = receipt_store.get_many(
        [request_id for job in jobs for request_id in _job_receipt_ids(job)],
        audience="internal", path=receipts_path,
    )
    return [(job, _receipt_of(job, receipts)) for job in jobs]


@directory_index.held()
def _media_entries(
    *,
    request: Request,
    scope: _MediaScope,
    signed_url_builder: SignedUrlBuilder,
    asset_path_resolver: AssetPathResolver,
    asset_media_type_resolver: AssetMediaTypeResolver,
    asset_catalog_provider: AssetCatalogProvider | None,
    asset_metadata_reader: AssetMetadataReader | None,
    admin_db_path: Path,
    media_jobs_path: Path,
    receipts_path: Path,
    prompt_memory_path: Path,
    only: str | None = None,
) -> list[_Entry]:
    """Every Library asset in scope, newest first, as cheap entries.

    Reads the jobs in one query and their receipts in a few, so the query
    count does not grow with the Library. File facts are checked by version.

    ``only`` asks for one asset. Each rule below looks at one asset at a time, so its entry is the same as in the full
    listing, without the work for all the others.
    """
    apps = _Apps(admin_db_path)
    out: list[_Entry] = []
    seen: set[str] = set()
    jobs = _scoped_jobs(scope, jobs_path=media_jobs_path, receipts_path=receipts_path, only=only)
    if only is None:
        prompts = prompt_memory.get_person_prompts(scope.viewer_person_id, path=prompt_memory_path)
    else:
        # A job can name its inputs by their prompts as well as its own.
        needed = {only}
        for job, _ in jobs:
            needed.update(key for key in _nested(job, "metadata", "sources") or ()
                          if isinstance(key, str) and _parse_asset_id(key))
        prompts = {}
        for key in needed:
            prompt = prompt_memory.get(key, scope.viewer_person_id, path=prompt_memory_path)
            if prompt is not None:
                prompts[key] = prompt
    deleted = _deleted_asset_ids(scope, admin_db_path, only=only)
    hidden = media_jobs.hidden_assets(scope.user_ids, path=media_jobs_path) if scope.user_ids else set()

    @functools.lru_cache(maxsize=None)  # for this listing only: one file may be asked about several times
    def claim_of(asset_id: str) -> tuple[float | None, str | None]:
        """When the viewer last stored this file and what they call it."""
        metadata = asset_metadata_reader(asset_id) if asset_metadata_reader else None
        return asset_claims.latest(metadata, lambda key: decide_own(scope._key_viewer, (key,)))

    def still_deleted(asset_id: str) -> bool:
        """An asset's id is its bytes, so the same bytes stored after the deletion are a new item."""
        return asset_id in deleted and (claim_of(asset_id)[0] or 0) <= deleted[asset_id]

    def build_job(probe, *, asset_id, asset, job, receipt, created_at, source):
        return _build_job_item(
            probe, asset_id=asset_id, asset=asset, job=job, receipt=receipt, created_at=created_at,
            prompt_record=prompts.get(asset_id), source=source, request=request,
            signed_url_builder=signed_url_builder, asset_path_resolver=asset_path_resolver,
            asset_media_type_resolver=asset_media_type_resolver, asset_metadata_reader=asset_metadata_reader,
            admin_db_path=admin_db_path, prompts=prompts, name_of=lambda source_id: claim_of(source_id)[1],
        )

    viewer = _library_viewer(scope)
    for job, receipt in jobs:
        receipt = _label_receipt(receipt, viewer, apps)
        job_source = None
        for asset in _iter_job_assets(job):
            asset_id = str(asset.get("asset_id") or asset.get("id") or "")
            if not asset_id or asset_id in seen or only not in (None, asset_id) or (asset_id, job.get("job_id")) in hidden:
                continue
            if _deleted_since(job, asset_id, deleted) and still_deleted(asset_id):
                continue
            seen.add(asset_id)
            if job_source is None:
                job_source = _source_projection(receipt, admin_db_path, metadata=job, visible_app_ids=scope.app_ids, apps=apps)
            prompt_record = prompts.get(asset_id)
            path = asset_path_resolver(asset_id)
            created_at = _asset_created_at(path, job, receipt, _embedded_provenance_cached(path, probe=False))
            out.append(_Entry(
                asset_id=asset_id,
                kind=_asset_kind(asset_id, asset, partial(asset_media_type_resolver, asset_id, path)),
                created_at=created_at,
                model=_model_for_asset(asset, job, receipt),
                workflow=_workflow_for_asset(asset, job, receipt),
                prompt=prompt_record.get("prompt_text") if prompt_record else None,
                source_id=_source_id(job_source),
                posters=(str(asset["poster_asset_id"]),) if asset.get("poster_asset_id") else (),
                build=partial(build_job, asset_id=asset_id, asset=asset, job=job, receipt=receipt,
                              created_at=created_at, source=job_source),
            ))
    if asset_catalog_provider is not None and asset_metadata_reader is not None:
        notes_by_digest = {}
        if isinstance(asset_catalog_provider, LibraryCatalog):
            if only is not None:
                catalog = [only] if only not in seen and asset_catalog_provider.contains(only) else []
            else:
                catalog, notes_by_digest = asset_catalog_provider.scan(scope)
        else:
            catalog = asset_catalog_provider()
        candidates = []
        unknown_makers = set()
        for asset_id in catalog:
            asset_id = str(asset_id or "")
            if not asset_id or asset_id in seen or only not in (None, asset_id) or still_deleted(asset_id):
                continue
            # The disk scan already checked this digest's sidecar in this request.
            note = notes_by_digest.get(_digest_of(asset_id))
            if note is not None:
                metadata = note.fields
            else:
                metadata = dict(asset_metadata_reader(asset_id) or {})
                owners = {value for value in metadata.get("owner_key_hashes") or [] if isinstance(value, str)}
                recorded = {value for value in metadata.get("maker_person_ids") or [] if isinstance(value, str)}
                if not _cache_candidate(scope, recorded, owners):
                    continue
            # Embedded ids override sidecar ids, including tags remembered after a detail
            # read. Check the file version before choosing which receipt supplies a maker.
            path = asset_path_resolver(asset_id)
            if path is None:
                continue
            embedded = _embedded_provenance_cached(path, probe=False)
            request_id = embedded.get("request_id") or _origin_request_id(metadata)
            if not isinstance(request_id, str) or not request_id:
                request_id = None
            if only is None and request_id and not any(metadata.get("maker_person_ids") or ()):
                unknown_makers.add(request_id)
            candidates.append((asset_id, path, metadata, embedded, request_id, note))

        # No access decision is stored. Reject unrelated files before copying their
        # sidecars or decoding entire receipts. A single item needs only the full read.
        facts = receipt_store.maker_facts(unknown_makers, path=receipts_path) if unknown_makers else {}
        granted = []
        request_ids = set()
        for candidate in candidates:
            asset_id, path, metadata, embedded, request_id, note = candidate
            if only is None and not _cache_in_library(asset_id, metadata, facts.get(request_id), scope, apps):
                continue
            if not library_files.kept(path):
                continue
            granted.append(candidate)
            if request_id:
                request_ids.add(request_id)
        receipts = receipt_store.get_many(request_ids, audience="internal", path=receipts_path) if request_ids else {}
        for asset_id, path, metadata, embedded, request_id, note in granted:
            receipt = receipts.get(request_id) if request_id else None
            # Recheck with the actual receipt in case it changed between the two reads.
            if asset_id in seen or not _cache_in_library(asset_id, metadata, receipt, scope, apps):
                continue
            if note is not None:
                metadata = note.copy()
            origin = _origin_of(metadata)
            kind = _asset_kind(asset_id, metadata, partial(asset_media_type_resolver, asset_id, path))
            stored_at, given_name = asset_claims.latest(metadata, lambda key: decide_own(scope._key_viewer, (key,)))
            # A file someone made in a shared app has none of the first two; the end of its request is when it was made.
            finished_ms = (receipt or {}).get("finished_at_ms")
            created_at = (_asset_created_at(path, {}, receipt, embedded) or (int(stored_at) if stored_at else None)
                          or (finished_ms // 1000 if isinstance(finished_ms, int) else None))
            prompt_record = prompts.get(asset_id)
            source = _source_projection(receipt, admin_db_path, metadata=metadata, embedded=embedded,
                                        visible_app_ids=scope.app_ids, apps=apps)
            seen.add(asset_id)
            out.append(_Entry(
                asset_id=asset_id,
                kind=kind,
                created_at=created_at,
                model=_string_first(embedded.get("resolved_model"), embedded.get("requested_model")),
                workflow=_string_first(embedded.get("workflow_id"), embedded.get("workflow")),
                prompt=prompt_record.get("prompt_text") if prompt_record else None,
                source_id=_source_id(source),
                sources=tuple(src["asset_id"] for src in origin.get("sources") or []),
                made=bool(origin or prompt_record or receipt),
                build=partial(
                    _build_cache_item, asset_id=asset_id, path=path, metadata=metadata, receipt=receipt,
                    kind=kind, created_at=created_at, prompt_record=prompt_record, source=source,
                    request=request, signed_url_builder=signed_url_builder,
                    asset_media_type_resolver=asset_media_type_resolver,
                    asset_path_resolver=asset_path_resolver, given_name=given_name,
                    receipt_opens=_receipt_opens(receipt, scope, apps),
                ),
            ))
    return sorted(out, key=lambda entry: entry.sort_key, reverse=True)


def _listed_entries(entries: list[_Entry]) -> list[_Entry]:
    """The entries a Library list shows: not a picture that only stands in for another item.

    A file kept only as the input of a run (``made`` is False) and a video's poster are reached from the item that
    uses them, so no filter, count or page lists them. The item itself still opens by its id.
    """
    posters = {asset_id for entry in entries for asset_id in entry.posters}
    sources = {asset_id for entry in entries for asset_id in entry.sources}
    return [
        entry for entry in entries
        if entry.asset_id not in posters and not (entry.asset_id in sources and not entry.made)
    ]


def _build_job_item(
    probe: bool,
    *,
    asset_id: str,
    asset: Mapping[str, Any],
    job: Mapping[str, Any],
    receipt: Mapping[str, Any] | None,
    created_at: int | None,
    prompt_record: Mapping[str, Any] | None,
    source: dict[str, Any],
    request: Request,
    signed_url_builder: SignedUrlBuilder,
    asset_path_resolver: AssetPathResolver,
    asset_media_type_resolver: AssetMediaTypeResolver,
    asset_metadata_reader: AssetMetadataReader | None,
    admin_db_path: Path,
    prompts: Mapping[str, Mapping[str, Any]],
    name_of: Callable[[str], str | None],
) -> dict[str, Any]:
    path = asset_path_resolver(asset_id)
    embedded = _embedded_provenance_cached(path, probe=probe)
    media_type = str(asset.get("media_type") or asset_media_type_resolver(asset_id, path))
    kind = _asset_kind(asset_id, asset, media_type)
    sidecar = dict(asset_metadata_reader(asset_id) or {}) if asset_metadata_reader else {}
    prompt = prompt_record.get("prompt_text") if prompt_record else None
    model = _string_first(
        _model_for_asset(asset, job, receipt),
        embedded.get("resolved_model"),
        embedded.get("requested_model"),
    )
    workflow = _string_first(
        _workflow_for_asset(asset, job, receipt),
        embedded.get("workflow_id"),
        embedded.get("workflow"),
    )
    makers = sidecar.get("maker_person_ids")
    if makers and len(makers) == 1:
        user = admin_store.get_user(makers[0], path=admin_db_path)
        source = {**source, "label": str((user or {}).get("display_name") or (user or {}).get("email") or "Unknown maker"), "person_id": makers[0]}
    stored = library_files.stat(path)
    available = stored is not None
    # A job that returned several files names each one (a song's parts); the name is what tells them apart here.
    part = str(asset.get("name") or "") if len(job.get("assets") or []) > 1 else ""
    title = _media_title(prompt, kind, created_at, source)
    made_from = _job_sources(job, prompts, asset_media_type_resolver, asset_path_resolver, name_of)
    part_name = _part_words(part)
    # The song's own title is said only where the viewer has one for it; a part of an untitled song is just its name.
    from_titled = next((src["name"] for src in made_from if src["titled"]), None)
    derived_title = (" · ".join(filter(None, (part_name, from_titled))) if part_name
                     else f"{made_from[0]['name']} → {asset_types.kind_names(kind)['label']}" if made_from else None)
    return {
        "asset_id": asset_id,
        "id": asset_id,
        "kind": kind,
        "media_type": media_type,
        "file_name": asset_types.download_file_name(
            (" - ".join(filter(None, (from_titled, part))) if part else _prompt_title(prompt)) or asset_types.kind_names(kind)["untitled"], path.suffix if path else "", media_type),
        "size_bytes": stored.size if stored else None,
        "created_at": created_at,
        "file_modified_at": _file_modified_at(path) if created_at is None else None,
        "updated_at": job.get("updated_at") or created_at,
        "job_id": job.get("job_id"),
        "request_id": job.get("request_id"),
        "status": job.get("status"),
        **media_jobs.public_remark(job),
        "available": available,
        "prompt": prompt,
        "title": f"{part} · {title}" if part else title,
        "part_name": part_name,
        "derived_title": derived_title,
        "source_assets": [{key: value for key, value in src.items() if key != "titled"} for src in made_from],
        # A job made from files alone was given no words, so the viewer does not say a prompt is missing.
        "takes_text": not made_from,
        "model": model,
        "workflow": workflow,
        "seed": _first_present(asset.get("seed"), _nested(job, "metadata", "seed"), _nested(receipt, "metadata", "seed"), embedded.get("seed")),
        "width": _first_present(asset.get("width"), _nested(job, "metadata", "width"), _nested(embedded, "parameters", "width")),
        "height": _first_present(asset.get("height"), _nested(job, "metadata", "height"), _nested(embedded, "parameters", "height")),
        "duration_s": _first_present(asset.get("duration_s"), asset.get("duration"), _nested(job, "metadata", "duration_s"), _nested(embedded, "parameters", "duration_s")),
        "poster_asset_id": asset.get("poster_asset_id"),
        "download_url": signed_url_builder(request, asset_id, "none") if available else None,
        "workflow_download_url": signed_url_builder(request, asset_id, "full") if available and prompt_record else None,
        "thumbnail_url": signed_url_builder(request, asset_id, thumbnails.THUMB_MODE) if available and thumbnails.can_thumbnail(path) else None,
        "generation_ms": receipt.get("latency_ms") if receipt else None,
        "provenance": _provenance(asset, job, receipt, embedded, created_at=created_at, prompt=prompt),
        "source": source,
        "unavailable_reason": None if available else "Asset file is missing or expired.",
        **_metadata_fields(path if available else None),
    }


def _metadata_fields(path: Path | None) -> dict[str, str | None]:
    """Say honestly what the stored copy went through: a File that is not media passed unchanged."""
    if path is None:
        return {"metadata_handling": None, "metadata_note": None}
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)  # The decision reads the first bytes only.
    except FileNotFoundError:
        # Only on the owner's storage. Nothing is sent there before the metadata is removed from every media kind. For any
        # other ending only the bytes say what was done.
        if not media_metadata.media_kind(path.suffix):
            return {"metadata_handling": None, "metadata_note": None}
        handling = media_metadata.METADATA_REMOVED
        return {"metadata_handling": handling, "metadata_note": media_metadata.METADATA_NOTES[handling]}
    except OSError:
        return {"metadata_handling": None, "metadata_note": None}
    handling = media_metadata.metadata_handling(head, path.suffix)
    return {"metadata_handling": handling, "metadata_note": media_metadata.METADATA_NOTES[handling]}


def _build_cache_item(
    probe: bool,
    *,
    asset_id: str,
    path: Path,
    metadata: Mapping[str, Any],
    receipt: Mapping[str, Any] | None,
    kind: str,
    created_at: int | None,
    prompt_record: Mapping[str, Any] | None,
    source: dict[str, Any],
    request: Request,
    signed_url_builder: SignedUrlBuilder,
    asset_media_type_resolver: AssetMediaTypeResolver,
    asset_path_resolver: AssetPathResolver,
    given_name: str | None,
    receipt_opens: bool,
) -> dict[str, Any]:
    stored = library_files.stat(path)
    if stored is None:
        raise FileNotFoundError(path)
    embedded = _embedded_provenance_cached(path, probe=probe)
    prompt = prompt_record.get("prompt_text") if prompt_record else None
    origin = _origin_of(metadata)
    request_id = ((receipt or embedded).get("request_id") or origin.get("request_id")) if receipt_opens else None
    media_type = asset_media_type_resolver(asset_id, path)
    sources = [_source_item(src, asset_media_type_resolver, asset_path_resolver) for src in origin.get("sources") or []]
    derived_title = f"{sources[0]['name']} → {asset_types.kind_names(kind)['label']}" if sources else given_name
    return {
        "asset_id": asset_id,
        "id": asset_id,
        "kind": kind,
        "media_type": media_type,
        "file_name": asset_types.download_file_name(
            _prompt_title(prompt) or (sources[0]["name"] if sources else given_name) or asset_types.kind_names(kind)["untitled"],
            path.suffix, media_type),
        "workflow_name": origin.get("workflow_name"),
        # False when the workflow takes no words, so the viewer does not say a prompt is missing.
        "takes_text": origin.get("takes_text", True),
        "derived_title": derived_title,
        "source_assets": sources,
        "size_bytes": stored.size,
        "created_at": created_at,
        "file_modified_at": _file_modified_at(path) if created_at is None else None,
        "updated_at": int(metadata.get("updated_at") or stored.modified_ns // 10 ** 9),
        "job_id": None,
        "request_id": request_id,
        "status": "available",
        "prompt": prompt,
        "title": _media_title(prompt or given_name, kind, created_at, source),
        "model": _string_first(embedded.get("resolved_model"), embedded.get("requested_model")),
        "workflow": _string_first(embedded.get("workflow_id"), embedded.get("workflow")),
        "seed": embedded.get("seed"),
        "width": _nested(embedded, "parameters", "width"),
        "height": _nested(embedded, "parameters", "height"),
        "duration_s": _nested(embedded, "parameters", "duration_s"),
        # The first source that is a picture (by the media type it was stored with) stands in for the item on a tile
        # that has no preview of its own.
        "poster_asset_id": _poster_id(sources),
        "download_url": signed_url_builder(request, asset_id, "none"),
        "workflow_download_url": signed_url_builder(request, asset_id, "full") if prompt_record else None,
        "thumbnail_url": signed_url_builder(request, asset_id, thumbnails.THUMB_MODE) if thumbnails.can_thumbnail(path) else None,
        **_metadata_fields(path),
        "generation_ms": None,
        "provenance": {
            "prompt": prompt,
            "model": _string_first(embedded.get("resolved_model"), embedded.get("requested_model")),
            "workflow": _string_first(embedded.get("workflow_id"), embedded.get("workflow")),
            "seed": embedded.get("seed"),
            "size": {
                "width": _nested(embedded, "parameters", "width"),
                "height": _nested(embedded, "parameters", "height"),
            },
            "created_at": created_at,
            "request_id": request_id,
            "job_id": None,
            "source": "asset_cache",
            "complete": bool(embedded),
        },
        "source": source,
    }


def _receipts_by_request_id(request_ids: Iterable[str], *, path: Path) -> dict[str, Mapping[str, Any]]:
    out: dict[str, Mapping[str, Any]] = {}
    for request_id in {value for value in request_ids if value}:
        receipt = receipt_store.get(request_id, audience="internal", path=path)
        if receipt is not None:
            out[request_id] = receipt
    return out


def _poster_id(sources: Iterable[Mapping[str, Any]]) -> str | None:
    """The first source that is a picture, by the media type it was stored with, not by its id. A picture is what the
    Library's own previews are, so any picture type the thumbnails make from qualifies."""
    picture = asset_types.kind_for_media_type(thumbnails.THUMB_MEDIA_TYPE)
    return next((src["asset_id"] for src in sources if src["kind"] == picture), None)


def _source_item(
    source: Mapping[str, Any], media_type_of: AssetMediaTypeResolver, path_of: AssetPathResolver,
) -> dict[str, Any]:
    """A source asset as a screen names it: its stored media type, kind, the word a person calls it ("picture"), its
    file format ("PNG") and size, read from the stored file. A source whose file is gone keeps its id and name."""
    asset_id = str(source["asset_id"])
    path = path_of(asset_id)
    media_type = media_type_of(asset_id, path)
    kind = asset_types.kind_for_media_type(media_type)
    try:
        stored = library_files.stat(path)
    except OSError:
        stored = None
    return {
        "asset_id": asset_id, "name": source.get("name") or "source", "media_type": media_type, "kind": kind,
        **asset_types.file_words(media_type), "size_bytes": stored.size if stored else None,
    }


def _part_words(name: str) -> str | None:
    """An engine's name for one of several files, as a person reads it: ``lead_vocals`` is "Lead vocals"."""
    words = " ".join(re.split(r"[-_\s]+", name)).strip()
    return words[:1].upper() + words[1:] or None


def _job_sources(
    job: Mapping[str, Any], prompts: Mapping[str, Mapping[str, Any]], media_type_of: AssetMediaTypeResolver,
    path_of: AssetPathResolver, name_of: Callable[[str], str | None],
) -> list[dict[str, Any]]:
    """The Library files a job was given (``metadata.sources``), each named by the words the viewer kept for it, or by
    the name the viewer uploaded it with.

    ``titled`` is False when the viewer has none; the name is then the plain word for its kind."""
    found = []
    for asset_id in _nested(job, "metadata", "sources") or []:
        if not isinstance(asset_id, str) or not _parse_asset_id(asset_id):
            continue
        title = _prompt_title((prompts.get(asset_id) or {}).get("prompt_text")) or name_of(asset_id)
        item = _source_item({"asset_id": asset_id}, media_type_of, path_of)
        found.append({**item, "name": title or asset_types.kind_names(item["kind"])["untitled"], "titled": bool(title)})
    return found


def _origin_request_id(metadata: Mapping[str, Any]) -> str | None:
    raw = metadata.get("origin")
    value = raw.get("request_id") if isinstance(raw, Mapping) else None
    return value.strip()[:200] if isinstance(value, str) and value.strip() else None


def _origin_of(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """What the asset's sidecar says made it (see ``proxy.store_asset_bytes``): the workflow's display name, the
    request id and the source assets with their names. Only short text and asset ids are kept."""
    raw = metadata.get("origin")
    if not isinstance(raw, Mapping):
        return {}
    def text(value: Any) -> str | None:
        return value.strip()[:200] if isinstance(value, str) and value.strip() else None
    sources = [
        {"asset_id": str(item["asset_id"]), "name": text(item.get("name")) or "source"}
        for item in raw.get("sources") or []
        if isinstance(item, Mapping) and isinstance(item.get("asset_id"), str) and _parse_asset_id(item["asset_id"])
    ]
    return {"workflow_name": text(raw.get("workflow_name")), "request_id": _origin_request_id(metadata), "sources": sources,
            "takes_text": raw.get("takes_text") is not False}


def _receipt_for_embedded_cache_asset(embedded: Mapping[str, Any], receipts_path: Path) -> Mapping[str, Any] | None:
    request_id = embedded.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return None
    return receipt_store.get(request_id, audience="internal", path=receipts_path)


def _credential_hashes_for_scope(scope: _MediaScope, path: Path) -> set[str] | None:
    if scope.user_ids is None:
        return None
    principals = {
        owner
        for owner in (
            *(ownership.principal_key("app", app_id) for app_id in scope.app_ids or []),
            *(ownership.principal_key("user", user_id) for user_id in scope.user_ids),
        )
        if owner is not None
    }
    hashes = set(principals)
    for credential in admin_store.list_credentials(path=path):
        if ownership.principal_key_for_credential(credential) not in principals:
            continue
        key_hash = credential.get("hash")
        if isinstance(key_hash, str) and key_hash:
            hashes.add(key_hash)
    return hashes


def _credential_app_by_hash(path: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    apps = {
        str(app.get("id") or ""): app
        for app in admin_store.list_apps(path=path)
        if app.get("id")
    }
    for app_id, app in apps.items():
        principal = ownership.principal_key("app", app_id)
        if principal is not None:
            out[principal] = app
    for credential in admin_store.list_credentials(path=path):
        key_hash = credential.get("hash")
        principal = ownership.principal_key_for_credential(credential)
        app = apps.get(principal.removeprefix("app:") if isinstance(principal, str) and principal.startswith("app:") else "")
        if not isinstance(key_hash, str) or not key_hash or app is None:
            continue
        out[key_hash] = app
    return out


def _deleted_since(job: Mapping[str, Any], asset_id: str, deleted: Mapping[str, float]) -> bool:
    """Whether the asset was deleted after this job was asked for. An asset's id is its bytes, so a job asked for later
    that makes the same bytes made the person a new item: the old deletion does not hide it."""
    return asset_id in deleted and float(job.get("created_at") or 0) <= deleted[asset_id]


def _deleted_asset_ids(scope: _MediaScope, path: Path, *, only: str | None = None) -> dict[str, float]:
    """The assets the scope's people deleted, in the Library or with a key of an app they own, and when they last did."""
    if scope.user_ids is None:
        return {}
    # One query for the people and all their apps: a count per app would grow with the household.
    return _audited_deletions(path, actor_ids=tuple(dict.fromkeys((*scope.user_ids, *(scope.app_ids or ())))), only=only)


def _audited_deletions(
    path: Path, *, actor_ids: tuple[str, ...] | None = None, removed_only: bool = False, only: str | None = None,
) -> dict[str, float]:
    """Every asset these actors deleted and when they last did, from the audit trail. Everyone's when no actor is named.

    ``removed_only`` keeps only the deletions that removed the file itself (no other owner held it)."""
    deleted: dict[str, float] = {}
    cursor: dict[str, Any] = {}
    while True:
        events = admin_store.list_audit(
            actor_ids=actor_ids, target_id=only, action_prefix="media.asset.delete",
            limit=500, path=path, **cursor,
        )
        for event in events:  # newest first
            if event.get("target_id") and (not removed_only or _removed_the_file(event)):
                deleted.setdefault(str(event["target_id"]), float(event["created_at"]))
        if len(events) < 500:
            break
        last = events[-1]
        cursor = {"before_created_at": last["created_at"], "before_id": last["id"]}
    return deleted


def deleted_files(path: Path) -> dict[str, float]:
    """When a person's deletion last removed each file from the Library, by the digest of the file."""
    removed: dict[str, float] = {}
    for asset_id, when in _audited_deletions(path, removed_only=True).items():
        if digest := _digest_of(asset_id):
            removed[digest] = max(when, removed.get(digest, when))
    return removed


def _removed_the_file(event: Mapping[str, Any]) -> bool:
    metadata = event.get("metadata")
    return isinstance(metadata, Mapping) and metadata.get("physical_removed") is True


def _embedded_provenance(path: Path | None) -> dict[str, Any]:
    # Images use PNG text or EXIF. Audio/video use the existing container-tag
    # contract. Limit byte reads; large files can still be downloaded normally.
    if path is None or not path.is_file():
        return {}
    try:
        if _picture_handler(path) == "png":
            if path.stat().st_size > 32 * 1024 * 1024:
                return {}
            chunks = media_metadata.png_text_chunks_from_path(path)
            raw = provenance.read_provenance_value(chunks)
            workflow = chunks.get("workflow")
        elif _picture_handler(path) in _EXIF_HANDLERS:
            from PIL import Image
            with Image.open(path) as image:
                exif = image.getexif()
                description = str(exif.get(0x010E, ""))
                raw = provenance.read_provenance_lines(description, ":")
                workflow = str(exif.get(0x010F, ""))
        else:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-print_format", "json", "-show_entries",
                 "format_tags:stream_tags", str(path)],
                capture_output=True, text=True, timeout=3, check=False,
            )
            if probe.returncode or len(probe.stdout) > 1024 * 1024:
                return {}
            facts = json.loads(probe.stdout)
            tags = {}
            for stream in facts.get("streams", []) + [facts.get("format", {})]:
                tags.update({k.lower(): v for k, v in stream.get("tags", {}).items()})
            raw = provenance.read_provenance_value(tags)
            if raw is None:
                raw = provenance.read_provenance_lines(str(tags.get("comment", "")), "=")
            workflow = None
        data = json.loads(raw) if isinstance(raw, str) else {}
        if not isinstance(data, dict):
            return {}
        data = provenance.sanitize_provenance(data)
        data["workflow_available"] = bool(workflow) and _picture_handler(path) == "png"
        return data
    except (OSError, ValueError, subprocess.TimeoutExpired, media_metadata.MediaMetadataError):
        return {}


def _receipt_in_scope(record: Mapping[str, Any] | None, scope: _MediaScope) -> bool:
    # OV3 slice 2 owns this: Usage still admits receipts through App ownership until that slice replaces it.
    if scope.app_ids is None:
        # Unscoped callers use this only to compute aggregate operational totals.
        return True
    if record is None:
        return False
    if record.get("app_id"):
        principals = (f"app:{record['app_id']}",)
        # The existing Library scope treats an explicit App as authoritative.
        viewer = scope._app_viewer
    else:
        owner = record.get("owner_key_hash")
        principals = (owner,) if isinstance(owner, str) else ()
        viewer = scope._key_viewer
    return decide_own(viewer, principals)


def _job_in_scope(job: Mapping[str, Any], scope: _MediaScope) -> bool:
    return _receipt_in_scope(job, scope)


def _has_own_scope(record: Mapping[str, Any]) -> bool:
    """Whether a record names the App or owner that decides who may read it, as ``_receipt_in_scope`` reads it."""
    return bool(record.get("app_id")) or isinstance(record.get("owner_key_hash"), str)


# Nothing recorded where the request came from.
_UNKNOWN_SOURCE = {"kind": "unknown", "label": "Source unknown", "profile": None, "client_hint": None}


def _source_projection(
    receipt: Mapping[str, Any] | None,
    admin_db_path: Path,
    *,
    metadata: Mapping[str, Any] | None = None,
    embedded: Mapping[str, Any] | None = None,
    visible_app_ids: list[str] | None = None,
    apps: _Apps | None = None,
    connections: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    def lookup(app_id: str) -> dict[str, Any] | None:
        return apps.get(app_id) if apps is not None else admin_store.get_app(app_id, path=admin_db_path)

    # A request an MCP sign-in made runs as its person's session App; the
    # connection is the source, so it is not blended into the person's own use.
    connection = (connections or {}).get(str((receipt or {}).get("connection_id") or ""))
    if connection is not None:
        return {
            "kind": "connection",
            "connection_id": connection["connection_id"],
            "label": str(connection["label"]),
            "profile": (receipt or {}).get("app_profile"),
            "client_hint": _client_hint(receipt),
        }
    app_id = str((receipt or {}).get("app_id") or "")
    if app_id:
        app = lookup(app_id)
        if app is not None:
            return {
                "kind": "app",
                "app_id": app_id,
                "label": str(app.get("name") or app_id),
                "profile": (receipt or {}).get("app_profile"),
                "client_hint": _client_hint(receipt),
            }
        return {"kind": "app", "app_id": app_id, "label": "Unknown app", "profile": (receipt or {}).get("app_profile"), "client_hint": _client_hint(receipt)}
    receipt_owner_app = _app_from_asset_owner_hashes(receipt, admin_db_path, visible_app_ids=visible_app_ids, apps=apps)
    if receipt_owner_app is not None:
        recovered_app_id = str(receipt_owner_app.get("id") or "")
        return {
            "kind": "app",
            "app_id": recovered_app_id,
            "label": str(receipt_owner_app.get("name") or recovered_app_id or "App"),
            "profile": None,
            "client_hint": _client_hint(receipt),
            "recovered_from": "receipt_owner_key",
        }
    profile = str((receipt or {}).get("app_profile") or "")
    if receipt is None:
        trusted_app_id = str((metadata or {}).get("app_id") or "")
        if trusted_app_id and (visible_app_ids is None or trusted_app_id in set(visible_app_ids)):
            app = lookup(trusted_app_id)
            if app is not None:
                return {
                    "kind": "app",
                    "app_id": trusted_app_id,
                    "label": str(app.get("name") or trusted_app_id),
                    "profile": None,
                    "client_hint": None,
                    "recovered_from": "media_job",
                }
        app = _app_from_asset_owner_hashes(metadata, admin_db_path, visible_app_ids=visible_app_ids, apps=apps)
        if app is not None:
            recovered_app_id = str(app.get("id") or "")
            return {
                "kind": "app",
                "app_id": recovered_app_id,
                "label": str(app.get("name") or recovered_app_id or "App"),
                "profile": None,
                "client_hint": None,
                "recovered_from": "asset_owner_key",
            }
        return dict(_UNKNOWN_SOURCE, profile=profile or None)
    if not receipt.get("source_kind"):  # Older receipts did not record where a request came from.
        return dict(_UNKNOWN_SOURCE, profile=profile or None)
    hint = _client_hint(receipt)
    base_label = str((receipt or {}).get("source_label") or "Local network · no key")
    return {
        "kind": "local-network",
        "label": f"{base_label} · {hint}" if hint and hint not in base_label else base_label,
        "profile": profile or None,
        "client_hint": hint,
    }


def _app_from_asset_owner_hashes(
    metadata: Mapping[str, Any] | None,
    admin_db_path: Path,
    *,
    visible_app_ids: list[str] | None,
    apps: _Apps | None = None,
) -> Mapping[str, Any] | None:
    raw_owners = list((metadata or {}).get("owner_key_hashes") or [])
    single_owner = (metadata or {}).get("owner_key_hash")
    if isinstance(single_owner, str):
        raw_owners.append(single_owner)
    owners = [str(value) for value in raw_owners if isinstance(value, str)]
    if not owners:
        return None
    visible = set(visible_app_ids) if visible_app_ids is not None else None
    by_hash = apps.by_hash() if apps is not None else _credential_app_by_hash(admin_db_path)
    found = [app for app in map(by_hash.get, owners)
             if app is not None and (visible is None or str(app.get("id") or "") in visible)]
    # Try may only have been given the item to work on (use-in-try), so another App that has it is the one that made it.
    return next((app for app in found if str(app.get("name") or "").lower() != admin_store.TRY_APP_NAME.lower()),
                found[0] if found else None)


def _source_id(source: Any) -> str | None:
    if not isinstance(source, Mapping):
        return None
    kind = source.get("kind")
    if kind == "app":
        app_id = source.get("app_id")
        return f"app:{app_id}" if isinstance(app_id, str) and app_id else None
    if kind == "connection":
        connection_id = source.get("connection_id")
        return f"connection:{connection_id}" if isinstance(connection_id, str) and connection_id else None
    return None


def _media_sources(scope: _MediaScope, admin_db_path: Path) -> list[dict[str, Any]]:
    app_ids = set(scope.app_ids) if scope.app_ids is not None else None
    sources: list[dict[str, Any]] = []
    for app in admin_store.list_apps(path=admin_db_path):
        app_id = str(app.get("id") or "")
        if not app_id or (app_ids is not None and app_id not in app_ids):
            continue
        sources.append({
            "id": f"app:{app_id}",
            "kind": "app",
            "label": str(app.get("name") or "App"),
            "app_id": app_id,
            "owner_user_id": app.get("owner_user_id"),
        })
    return sources


def _media_source_filter(request: Request, scope: _MediaScope) -> str | None:
    source = request.query_params.get("source")
    if source in (None, "", "all"):
        return None
    if source.startswith("app:"):
        app_id = source.removeprefix("app:")
        if scope.app_ids is not None and app_id not in set(scope.app_ids):
            raise PublicFailure("source_not_allowed", 403, source=source)
        return source
    raise PublicFailure("invalid_source", 400, param="source", accepted=["all", "app:<id>"])


def _client_hint(receipt: Mapping[str, Any] | None) -> str | None:
    """The client name recorded with the request, if any.

    Key names and raw user agents are not evidence of a client, so nothing is
    guessed from them here.
    """
    for value in ((receipt or {}).get("client_hint"), _nested(receipt, "metadata", "client_hint")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _iter_job_assets(job: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    assets = job.get("assets")
    if isinstance(assets, list):
        for item in assets:
            if isinstance(item, Mapping):
                yield item


def _asset_kind(
    asset_id: str, asset: Mapping[str, Any], media_type: str | Callable[[], str | None] | None = None,
) -> str:
    """The asset's kind: the top-level part of its media type, or ``file`` when that is unknown.

    The media type may be a function, so the file is only looked at for an id with no fixed prefix."""
    raw = str(asset.get("kind") or "")
    if raw in _KINDS_BY_PREFIX.values():
        return raw
    prefix = asset_id.split("_", 1)[0]
    if prefix in _KINDS_BY_PREFIX:
        return _KINDS_BY_PREFIX[prefix]
    if callable(media_type):
        media_type = media_type()
    return asset_types.kind_for_media_type(media_type or asset.get("media_type"))


def _asset_created_at(
    path: Path | None, job: Mapping[str, Any], receipt: Mapping[str, Any] | None,
    embedded: Mapping[str, Any] | None = None,
) -> int | None:
    recorded = (embedded or {}).get("created_at")
    if isinstance(recorded, str):
        try:
            return int(datetime.fromisoformat(recorded.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
    if job.get("created_at"):
        return int(job["created_at"])
    accepted_ms = receipt.get("accepted_at_ms") if receipt else None
    if isinstance(accepted_ms, int):
        return accepted_ms // 1000
    return None


def _file_modified_at(path: Path | None) -> int | None:
    stored = library_files.stat(path)
    return stored.modified_ns // 10 ** 9 if stored else None


def _model_for_asset(asset: Mapping[str, Any], job: Mapping[str, Any], receipt: Mapping[str, Any] | None) -> str | None:
    return _string_first(
        asset.get("model"),
        _nested(job, "metadata", "model"),
        _nested(job, "metadata", "model_alias"),
        receipt.get("resolved_model") if receipt else None,
        receipt.get("requested_model") if receipt else None,
    )


def _workflow_for_asset(asset: Mapping[str, Any], job: Mapping[str, Any], receipt: Mapping[str, Any] | None) -> str | None:
    return _string_first(
        asset.get("workflow"),
        job.get("workflow"),
        _nested(job, "metadata", "workflow"),
        receipt.get("resolved_workflow") if receipt else None,
        receipt.get("requested_workflow") if receipt else None,
    )


def _provenance(
    asset: Mapping[str, Any],
    job: Mapping[str, Any],
    receipt: Mapping[str, Any] | None,
    embedded: Mapping[str, Any] | None = None,
    *,
    created_at: int | None,
    prompt: str | None = None,
) -> dict[str, Any]:
    embedded = embedded or {}
    return {
        "prompt": prompt,
        "model": _string_first(
            _model_for_asset(asset, job, receipt),
            embedded.get("resolved_model"),
            embedded.get("requested_model"),
        ),
        "workflow": _string_first(
            _workflow_for_asset(asset, job, receipt),
            embedded.get("workflow_id"),
            embedded.get("workflow"),
        ),
        "seed": _first_present(asset.get("seed"), _nested(job, "metadata", "seed"), _nested(receipt, "metadata", "seed"), embedded.get("seed")),
        "size": {
            "width": _first_present(asset.get("width"), _nested(job, "metadata", "width"), _nested(embedded, "parameters", "width")),
            "height": _first_present(asset.get("height"), _nested(job, "metadata", "height"), _nested(embedded, "parameters", "height")),
        },
        "created_at": created_at,
        "request_id": job.get("request_id"),
        "job_id": job.get("job_id"),
    }


def _prompt_title(prompt: str | None) -> str | None:
    if not prompt:
        return None
    first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "")
    return first_line[:120] or None


def _media_title(prompt: str | None, kind: str, created_at: int | None, source: Mapping[str, Any]) -> str:
    private = _prompt_title(prompt)
    if private:
        return private
    noun = asset_types.kind_names(kind)["untitled"]
    maker = str(source.get("label") or "unknown maker")
    if created_at is None:
        return f"{noun} by {maker}"
    date = datetime.fromtimestamp(created_at).strftime("%b %-d at %-I:%M %p")
    return f"{noun} by {maker} · {date}"


def _entry_page(
    entries: list[_Entry], request: Request, source: str | None, cursor: tuple[int, str] | None, count: int,
) -> list[_Entry]:
    """Walk only as far as one page and the next match. Facets still use all listed entries."""
    params = request.query_params
    kind, model, workflow = params.get("kind"), params.get("model"), params.get("workflow")
    search = (params.get("q") or params.get("search") or "").strip().lower()
    start_date = params.get("start") or params.get("date_from")
    end_date = params.get("end") or params.get("date_to")
    start = end = None
    page = []
    for item in entries:
        if (kind and item.kind != kind) or (model and item.model != model) or (workflow and item.workflow != workflow):
            continue
        if search and search not in str(item.prompt or "").lower():
            continue
        # Preserve validation order. A bad date is only an error when an item reaches that filter.
        if start_date and start is None:
            start = _date_to_epoch(start_date)
        if start is not None and int(item.created_at or 0) < start:
            continue
        if end_date and end is None:
            end = _date_to_epoch(end_date, end=True)
        if end is not None and int(item.created_at or 0) > end:
            continue
        if source is not None and item.source_id != source:
            continue
        if cursor and item.sort_key >= cursor:
            continue
        page.append(item)
        if len(page) == count:
            break
    return page


def _attempt_order(receipt: Mapping[str, Any]) -> tuple[int, int, str]:
    """Oldest first: the attempt number, then when the receipt was stored, then its id."""
    attempt = receipt.get("attempt_number")
    return (attempt if isinstance(attempt, int) else 0, int(receipt.get("_stored_at") or 0), str(receipt["request_id"]))


# The Try page's image job submit route. Its receipt names the job it created; the worker's attempt receipts are on another route.
_IMAGE_JOB_SUBMIT_PATH = "/gateway/v1/media/jobs/image-generations"


def _is_submit_route(receipt: Mapping[str, Any]) -> bool:
    return receipt.get("path") == _IMAGE_JOB_SUBMIT_PATH


def _fold_media_jobs(
    receipts: list[dict[str, Any]], jobs: Mapping[str, Mapping[str, Any]], job_scope: _MediaScope,
) -> list[dict[str, Any]]:
    """Count each media job once, as its submit receipt, with the outcome its attempts recorded.

    The Try image route writes the job's ``job_id`` on its submit receipt, so the pair stays linked after
    the job record is erased. An older submit receipt has no ``job_id``; the job names it by its creating
    receipt while the record exists (the first of the job's ids, see ``_job_receipt_ids``). The worker writes
    the job's ``job_id`` on every attempt's receipt, and a Make receipt carries it too. Only ``receipts`` the
    viewer can read take part, so no folded value comes from a receipt they cannot read. A job record the
    viewer cannot read is dropped before any lookup, so its provenance cannot change their counts. A same-key
    replay of a submit belongs to its job but is neither work nor a second request. When the submit receipt
    is not among the readable receipts, the job's earliest receipt stands for it. A job with no attempt
    receipt takes the failure its record shows, when the viewer can read that record. Receipts outside any
    job pass through unchanged.
    """
    # A record that names an App or owner the viewer cannot read is ignored, with every link it names. A record
    # that names neither takes its receipt's scope instead: only readable receipts can stand for it.
    readable = {
        job_id: job for job_id, job in jobs.items() if _job_in_scope(job, job_scope) or not _has_own_scope(job)
    }
    by_request_id = {receipt["request_id"]: receipt for receipt in receipts}
    members_by_job: dict[str, list[dict[str, Any]]] = {}
    for receipt in receipts:
        if receipt.get("job_id"):
            members_by_job.setdefault(str(receipt["job_id"]), []).append(receipt)
    folded: dict[str, dict[str, Any]] = {}  # request_id of the receipt that stands for each job
    in_jobs: set[str] = set()
    for job_id, members in members_by_job.items():
        job = readable.get(job_id)
        submit = _submit_receipt(job_id, members, job, by_request_id, folded)
        if submit is not None and all(member is not submit for member in members):
            members = [submit, *members]
        # A same-key replay of a submit is part of its job, but it is neither work nor an attempt.
        replays = [member for member in members if member is not submit and _is_submit_route(member)]
        counted = [member for member in members if all(member is not replay for replay in replays)]
        display = submit if submit is not None else min(counted, key=_attempt_order)
        attempts = [member for member in counted if member is not submit]
        # ``job`` is set only when the viewer can read the record, by the same rule as ``readable``, so a failure
        # takes the same decision as every other lookup of the job.
        failed = (submit is not None and not attempts and job is not None
                  and job.get("status") == media_jobs.STATUS_FAILED)
        folded[display["request_id"]] = _job_request(display, counted, submit=submit is not None, failed=failed)
        in_jobs.update(member["request_id"] for member in members)
    return [
        folded[receipt["request_id"]] if receipt["request_id"] in folded else receipt
        for receipt in receipts
        if receipt["request_id"] in folded or receipt["request_id"] not in in_jobs
    ]


def _submit_receipt(
    job_id: str,
    members: list[dict[str, Any]],
    job: Mapping[str, Any] | None,
    by_request_id: Mapping[str, dict[str, Any]],
    folded: Mapping[str, Any],
) -> dict[str, Any] | None:
    """The receipt that is the job's request, when the viewer can read it.

    A submit receipt is the job's request when it carries the job's ``job_id`` and the submit route, so the
    job record is not needed to find it. Failing that, the job record's creating receipt is the request, when
    the viewer can read it and it does not name another job.
    """
    submits = [member for member in members if _is_submit_route(member)]
    if submits:
        return min(submits, key=_attempt_order)
    creating = next(iter(_job_receipt_ids(job)), None) if job is not None else None
    candidate = by_request_id.get(creating) if creating is not None else None
    if (candidate is not None and candidate["request_id"] not in folded
            and str(candidate.get("job_id") or job_id) == job_id):
        return candidate
    return None


def _job_request(
    display: Mapping[str, Any], members: list[dict[str, Any]], *, submit: bool, failed: bool,
) -> dict[str, Any]:
    """One job's request: the receipt that stands for it, with the outcome, backend, start and cost its work recorded.

    A job with several work receipts, such as retries, is one request, and its cost is the sum of their
    recorded costs. A job with no work receipt keeps the standing receipt's own facts, except that
    ``failed`` (its job record shows the job failed) makes the outcome failed.
    """
    work = [member for member in members if member is not display] if submit else members
    # With no work receipt yet, the submit or standing receipt is the work itself.
    work_or_display = work or [display]
    newest = sorted(work_or_display, key=_attempt_order, reverse=True)
    started = [member["started_at_ms"] for member in work if isinstance(member.get("started_at_ms"), int)]
    costs = [cost for cost in (receipt_context.receipt_cost(member) for member in members) if cost is not None]
    request = {
        **display,
        "status": "failed" if failed else newest[0].get("status"),
        "backend": _string_first(*(member.get("backend") for member in newest), display.get("backend")),
        "remote": any(_receipt_is_paid_remote(member) for member in members),
        "cost": {"usd": sum(costs)} if costs else None,
        # One paid remote attempt reported no cost, so the summed cost above is only the known part of the request.
        # The submit copies no cost and is not an attempt, so it is checked only when it is the work itself.
        "_unpriced_remote": any(
            _receipt_is_paid_remote(member) and receipt_context.receipt_cost(member) is None for member in work_or_display
        ),
        "_outcome_request_id": newest[0]["request_id"],
    }
    # Set only when work recorded a start: a display without the key keeps its meaning as a pre-start-time receipt.
    if started:
        request["started_at_ms"] = min(started)
    for key in ("requested_model", "resolved_model"):
        request[key] = _string_first(display.get(key), *(member.get(key) for member in newest))
    metadata = display.get("metadata")
    if isinstance(metadata, Mapping) and "litellm" in metadata:
        # The summed cost above is the request's cost; the receipt's own provider figure must not be read instead.
        request["metadata"] = {key: value for key, value in metadata.items() if key != "litellm"}
    return request


@directory_index.held()
def _usage_summary(
    request: Request, *, actor: _Actor, admin_db_path: Path,
    media_jobs_path: Path, receipts_path: Path,
    asset_catalog_provider: AssetCatalogProvider | None,
    asset_metadata_reader: AssetMetadataReader | None,
    asset_path_resolver: AssetPathResolver,
) -> dict[str, Any]:
    if request.query_params.get("period", "month") != "month":
        raise PublicFailure("unsupported_period", 400, param="period", accepted=["month"])
    app_ids, scope_label, scoped_users = _usage_app_scope(request, actor, admin_db_path)
    source_filter = _source_filter(request)
    # OWNER_VISIBILITY_STEP3: restrict the owner's usage sources to their own scope.
    sources = _usage_sources(admin_db_path, app_ids=None if actor.owner else app_ids,
                             person_ids=None if actor.owner else scoped_users)
    _reject_forbidden_source_filter(source_filter, app_ids, sources, scoped_users)
    connections = {str(source["connection_id"]): source for source in sources if source.get("kind") == "connection"}
    apps = _Apps(admin_db_path)  # apps and credential links, read once for the whole summary
    # The usage page reads a job's receipt as the signed-in person, as the Library does (D51).
    viewer = Viewer(person_id=actor.user_id, auth_kind="session")
    now = datetime.now(timezone.utc)
    start = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    media_scope = _MediaScope(app_ids=app_ids, user_ids=scoped_users)
    owner_keys = _credential_hashes_for_scope(media_scope, admin_db_path)
    media_scope = _MediaScope(
        app_ids=app_ids, user_ids=scoped_users,
        owner_keys=frozenset(owner_keys) if owner_keys is not None else None,
    )
    # The job list does not depend on the receipts, so read it while they load. Years of jobs ended before this period.
    # They made nothing in it, so only their owner and their files are read.
    succeeded_jobs = request_connections.submit(
        lambda: (media_jobs.recent(limit=media_jobs.count(path=media_jobs_path), audience="internal",
                                   status=media_jobs.STATUS_SUCCEEDED, updated_since=start, path=media_jobs_path),
                 media_jobs.files_made_before(start, path=media_jobs_path)))
    # Every retained request of the period counts, not only the newest. A month holds many requests and few kinds of
    # them, so each kind is judged once.
    rows = receipt_store.usage_facts(start, app_ids=app_ids, owner_key_hashes=owner_keys, path=receipts_path)
    kinds: dict[int, dict[str, Any] | None] = {}
    for _, _, facts in rows:
        if id(facts) not in kinds:
            kinds[id(facts)] = kind = dict(facts) if _receipt_in_scope(facts, media_scope) else None
            if kind is not None:
                _annotate_receipt_source(kind, sources, admin_db_path, apps, connections)
    # A media job is one request, so its work receipts are not counted beside its submit receipt. Its receipts, and the
    # ones a job names as its request, are read whole.
    job_ids = {str(facts["job_id"]) for _, _, facts in rows if facts["job_id"] and kinds[id(facts)] is not None}
    period_jobs = media_jobs.get_many(job_ids, path=media_jobs_path) if job_ids else {}
    creating = {next(iter(_job_receipt_ids(job)), None) for job in period_jobs.values()}
    in_job_ids = {request_id for _, request_id, facts in rows
                  if (facts["job_id"] or request_id in creating) and kinds[id(facts)] is not None}
    job_receipts = receipt_store.stored(in_job_ids, path=receipts_path)
    for receipt in job_receipts:
        _annotate_receipt_source(receipt, sources, admin_db_path, apps, connections)
    folded = {entry["request_id"]: entry for entry in _fold_media_jobs(job_receipts, period_jobs, media_scope)}
    # Requests per source across the whole scope, so the Source picker can rank
    # sources by activity whichever source is currently selected.
    source_requests: dict[str, int] = {}
    source_failed: dict[str, int | None] = {}  # None once an outcome is not known
    source_busy: dict[str, int] = {}
    counted: dict[tuple[int, int], int] = {}  # (day, kind) -> requests
    requests: list[tuple[Mapping[str, Any], int, int]] = []  # (receipt, day, how many)
    newest: list[str] = []
    listed = {key: kind is not None and _source_matches_filter(kind["source"], source_filter) for key, kind in kinds.items()}
    for created_at, request_id, facts in rows:
        day = created_at // 86400
        if request_id in in_job_ids:
            entry = folded.get(request_id)
            if entry is None:
                continue
            tallied = _source_id(entry["source"])
            if tallied:
                source_requests[tallied] = source_requests.get(tallied, 0) + 1
                _tally_failed(source_failed, tallied, entry, 1)
                source_busy[tallied] = source_busy.get(tallied, 0) + _busy(entry)
            if not _source_matches_filter(entry["source"], source_filter):
                continue
            requests.append((entry, day, 1))
        else:
            key = (day, id(facts))
            counted[key] = counted.get(key, 0) + 1
            if not listed[id(facts)]:
                continue
        if len(newest) < USAGE_RECEIPT_LIMIT:
            newest.append(request_id)
    for (day, key), count in counted.items():
        kind = kinds[key]
        if kind is None:
            continue
        tallied = _source_id(kind["source"])
        if tallied:
            source_requests[tallied] = source_requests.get(tallied, 0) + count
            _tally_failed(source_failed, tallied, kind, count)
            source_busy[tallied] = source_busy.get(tallied, 0) + count * _busy(kind)
        if listed[key]:
            requests.append((kind, day, count))
    request_count = sum(count for _, _, count in requests)
    for source_row in sources:
        source_row["requests"] = source_requests.get(str(source_row.get("id")), 0)
        source_row["failed_requests"] = source_failed.get(str(source_row.get("id")), 0)
        source_row["busy_requests"] = source_busy.get(str(source_row.get("id")), 0)
    # A disconnected connection stays listed only while it has requests to show.
    sources[:] = [row for row in sources if not (row.get("kind") == "connection" and row.get("disabled") and not row["requests"])]
    by_day: dict[str, dict[str, Any]] = {}
    by_model: dict[tuple[str, str], dict[str, Any]] = {}
    spend = 0.0
    measured = 0
    paid_requests = 0
    unknown_paid_requests = 0
    local_requests = 0
    plan_requests = 0
    failed_requests = busy_requests = 0
    outcomes_known = True
    for receipt, day_number, count in requests:
        failed = _failed(receipt)
        busy_requests += count * _busy(receipt)
        if failed:
            failed_requests += count
        elif failed is None:
            outcomes_known = False
        day = datetime.fromtimestamp(day_number * 86400, timezone.utc).strftime("%Y-%m-%d")
        capability = _capability(receipt)
        daily = by_day.setdefault(day, {"date": day})
        daily[capability] = daily.get(capability, 0) + count
        model = _usage_model(receipt)
        row = by_model.setdefault((model, capability), {"model": model, "requests": 0, "remote_spend": None,
                                          "capability": capability, "paid_requests": 0,
                                          "unknown_paid_requests": 0, "local_requests": 0,
                                          "plan_requests": 0})
        row["requests"] += count
        cost = receipt_context.receipt_cost(receipt)
        if cost is not None:
            measured += count
            spend += cost * count
            row["remote_spend"] = (row["remote_spend"] or 0) + cost * count
            if _receipt_is_paid_remote(receipt) or cost > 0:
                paid_requests += count
                row["paid_requests"] += count
        # A paid remote request with no reported cost is unknown. So is one whose known cost leaves out an attempt.
        if (cost is None and _receipt_is_paid_remote(receipt)) or receipt.get("_unpriced_remote"):
            unknown_paid_requests += count
            row["unknown_paid_requests"] += count
        if receipt_context.served_locally(receipt):
            local_requests += count
            row["local_requests"] += count
        elif receipt_context.served_on_plan(receipt):
            plan_requests += count
            row["plan_requests"] += count
    hashes = owner_keys
    made: set[str] = set()
    receipts_by_id = {receipt["request_id"]: receipt for receipt in job_receipts}
    # A job record that names an App or owner the viewer cannot read is dropped here, before any lookup, so it cannot
    # change their counts. A record that names neither is decided by its receipt, below.
    period_made, made_before = succeeded_jobs.result()
    jobs = [job for job in period_made if _job_in_scope(job, media_scope) or not _has_own_scope(job)]
    # Receipts older than the month (or out of the month's scope) in one read, not one per job.
    older = receipt_store.get_many(
        [request_id for job in jobs for request_id in _job_receipt_ids(job) if request_id not in receipts_by_id],
        audience="internal", path=receipts_path)
    # Assets of an in-scope job are decided by the job, as the Library lists them; the file
    # loop below only adds files no job knows, so a job's audio and video are not probed.
    in_jobs: set[str] = set()
    for job in made_before:
        if _job_in_scope(job, media_scope):
            in_jobs.update(job["asset_ids"])
    for job in jobs:
        job_receipt = None
        for request_id in _job_receipt_ids(job):
            job_receipt = receipts_by_id.get(request_id)
            if job_receipt is None:
                job_receipt = older.get(request_id)
                if job_receipt is not None:
                    _annotate_receipt_source(job_receipt, sources, admin_db_path, apps, connections)
            if job_receipt is not None:
                break
        # A parent link can reach a receipt this viewer may not read. It then decides nothing about the job.
        job_receipt = _label_receipt(job_receipt, viewer, apps)
        if job_receipt is not None:
            job_in_scope = _receipt_in_scope(job_receipt, media_scope)
            if job_in_scope:
                in_jobs.update(str(a.get("asset_id") or a.get("id")) for a in _iter_job_assets(job))
            if (
                int(job_receipt.get("_stored_at") or 0) >= start
                and job_in_scope
                and _source_matches_filter(job_receipt.get("source"), source_filter)
            ):
                made.update(str(a.get("asset_id") or a.get("id")) for a in _iter_job_assets(job))
            continue
        if _job_in_scope(job, media_scope):
            in_jobs.update(str(a.get("asset_id") or a.get("id")) for a in _iter_job_assets(job))
            if int(job.get("created_at") or 0) >= start:
                source = _source_projection(None, admin_db_path, metadata=job, visible_app_ids=app_ids, apps=apps)
                if _source_matches_filter(source, source_filter):
                    made.update(str(a.get("asset_id") or a.get("id")) for a in _iter_job_assets(job))
    if asset_catalog_provider and asset_metadata_reader:
        for asset_id in asset_catalog_provider():
            if asset_id in in_jobs:
                continue
            metadata = asset_metadata_reader(asset_id)
            owners = set(metadata.get("owner_key_hashes") or [])
            if hashes is not None and not (owners & hashes):
                continue
            path = asset_path_resolver(asset_id)
            if library_files.kept(path):
                embedded = _embedded_provenance_cached(path, probe=True)
                receipt = _receipt_for_embedded_cache_asset(embedded, receipts_path)
                if receipt is not None and not _receipt_in_scope(receipt, media_scope):
                    continue
                source = _source_projection(receipt, admin_db_path, metadata=metadata, embedded=embedded,
                                            visible_app_ids=app_ids, apps=apps, connections=connections)
                # A file without a recorded creation time counts by its file time.
                made_at = _asset_created_at(path, {}, receipt, embedded) or _file_modified_at(path) or 0
                if made_at >= start and _source_matches_filter(source, source_filter):
                    made.add(asset_id)
    receipt_list = []
    whole = {receipt["request_id"]: receipt for receipt in
             receipt_store.stored([request_id for request_id in newest if request_id not in folded], path=receipts_path)}
    for receipt in whole.values():
        _annotate_receipt_source(receipt, sources, admin_db_path, apps, connections)
    # A request deleted since the totals were read has no row.
    shown = [receipt for request_id in newest if (receipt := folded.get(request_id) or whole.get(request_id)) is not None]
    # Each row names its person and App by the rule Activity uses, so the two views never disagree.
    person_labels = {str(user["id"]): receipt_context.person_label(user) for user in admin_store.list_users(path=admin_db_path)}
    visible_receipts = receipt_store.get_many(
        [internal["request_id"] for internal in shown],
        audience="client", viewer_person_id=actor.user_id, path=receipts_path,
    )
    for internal in shown:
        visible = visible_receipts.get(internal["request_id"])
        if visible:
            visible.update(receipt_context.cost_marks(internal))
            # A media job's row shows the status and remote flag the fold counted, which may be the job's failure.
            if internal.get("_outcome_request_id"):
                visible["status"] = internal.get("status")
                visible["remote"] = internal.get("remote")
            visible["capability"] = _capability(internal)
            # The model the by-model totals count. A picture's submit receipt names no model; its work receipts do.
            visible["model"] = _usage_model(internal)
            visible["source"] = internal.get("source")
            if isinstance(internal.get("source"), Mapping):
                visible["source_label"] = internal["source"].get("label")
            else:
                visible["source_label"] = internal.get("source_label")
            app_id = internal.get("app_id")
            context = receipt_context.receipt_context(
                internal, 0, app=(apps.get(app_id) if isinstance(app_id, str) else None) or {}, person_labels=person_labels)
            visible["person_label"] = context["person_label"]
            visible["app_label"] = context["app_label"]
            receipt_list.append(visible)
    if scope_label == "everyone":
        _audit_everyone(actor, "usage.summary.everyone", admin_db_path)
    retention_days = receipt_store.retention_days(admin_db_path)
    coverage_start = max(start, receipt_store.history_floor(receipts_path))
    aggregate_complete = coverage_start <= start
    coverage_note = ("Request totals include saved activity only. "
                     "Creation totals also include files still in your Library.")
    if not aggregate_complete:
        coverage_note = "This month is partial; earlier activity isn't included. " + coverage_note
    return {
        "schema_version": 1, "period": "month", "scope": scope_label,
        "source": source_filter, "sources": sources,
        "requests": request_count, "media_count": len(made),
        "failed_requests": failed_requests if outcomes_known else None, "busy_requests": busy_requests,
        "remote_spend": round(spend, 6), "remote_spend_available": measured > 0,
        "remote_spend_source": "receipt costs" if measured else "not_available",
        "remote_spend_coverage": "This total includes recorded request costs only; other charges may be missing.",
        "spend_measured_requests": measured, "spend_total_requests": request_count,
        "paid_requests": paid_requests, "unknown_paid_requests": unknown_paid_requests,
        "local_requests": local_requests, "plan_requests": plan_requests,
        "retention_days": retention_days,
        "coverage_start": datetime.fromtimestamp(coverage_start, timezone.utc).isoformat(),
        "coverage_note": coverage_note,
        "truncated": False, "receipts_limit": USAGE_RECEIPT_LIMIT,
        "aggregate_complete": aggregate_complete,
        "receipt_list_has_more": request_count > USAGE_RECEIPT_LIMIT,
        "by_day": [by_day[day] for day in sorted(by_day)],
        "by_model": sorted(by_model.values(), key=lambda row: (-row["requests"], row["model"], row["capability"])),
        "receipts": receipt_list,
        # OWNER_VISIBILITY_STEP3: remove the owner's Everyone/other-people usage list.
        "people": _usage_people(actor, admin_db_path) if actor.owner else [],
    }


def _failed(receipt: Mapping[str, Any]) -> bool | None:
    """Whether a request failed; None when its receipt does not say how it ended. A busy answer is no failure."""
    status = receipt.get("status")
    if not isinstance(status, str) or status not in _FAILED_OUTCOMES | _OTHER_OUTCOMES:
        return None
    return status in _FAILED_OUTCOMES and not _busy(receipt)


def _busy(receipt: Mapping[str, Any]) -> bool:
    """Whether the request was turned away only for the moment."""
    metadata = receipt.get("metadata")
    return (receipt.get("status") == "rejected" and isinstance(metadata, Mapping)
            and metadata.get("terminal_reason") == _BUSY_REASON)


def _tally_failed(failed: dict[str, int | None], source_id: str, receipt: Mapping[str, Any], count: int) -> None:
    before, outcome = failed.get(source_id, 0), _failed(receipt)
    failed[source_id] = None if before is None or outcome is None else before + count * outcome


def _usage_app_scope(request: Request, actor: _Actor, admin_db_path: Path) -> tuple[list[str] | None, str, list[str] | None]:
    person = request.query_params.get("person")
    if not person or person in {"self", actor.user_id}:  # Everyone is an explicit choice.
        return _owned_app_ids(actor.user_id, admin_db_path), "me", [actor.user_id]
    if not actor.owner:
        raise PublicFailure("owner_required", 403, param="person")
    # OWNER_VISIBILITY_STEP3: remove both owner Everyone and other-person usage selectors.
    if person == "all":
        return None, "everyone", None
    return _owned_app_ids(person, admin_db_path), "person", [person]


def _usage_people(actor: _Actor, admin_db_path: Path) -> list[dict[str, str]]:
    people = [
        {"id": "all", "label": "Everyone"},
        {"id": "self", "label": "You"},
    ]
    for user in admin_store.list_users(path=admin_db_path):
        user_id = str(user["id"])
        if user_id == actor.user_id:
            continue
        people.append({
            "id": user_id,
            "label": str(user.get("display_name") or user.get("email") or "Person"),
        })
    return people


def _usage_sources(
    admin_db_path: Path, *, app_ids: list[str] | None, person_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Apps, then connections. ``None`` lists everyone's; otherwise only the given people's."""
    sources: list[dict[str, Any]] = []
    allowed = set(app_ids) if app_ids is not None else None
    for app in admin_store.list_apps(path=admin_db_path):
        app_id = str(app.get("id") or "")
        if app_id and (allowed is None or app_id in allowed):
            sources.append({
                "id": f"app:{app_id}",
                "label": str(app.get("name") or "App"),
                "kind": "app",
                "app_id": app_id,
                "owner_user_id": app.get("owner_user_id"),
                "created_at": app.get("created_at"),
                "disabled": app.get("disabled_at") is not None,
            })
    # A connection is its own source, labelled by the client that was approved.
    with admin_store.shared_connection(admin_db_path) as conn:
        grants = mcp_oauth_store.grants_in(conn, person_ids)
    for grant in grants:
        sources.append({
            "id": f"connection:{grant.id}",
            "label": grant.client_name,
            "kind": "connection",
            "connection_id": grant.id,
            "owner_user_id": grant.person_id,
            "created_at": grant.created_at,
            "disabled": grant.revoked_at is not None,
        })
    return sources


def _source_filter(request: Request) -> str | None:
    source = request.query_params.get("source")
    if source in (None, "", "all"):
        return None
    if source.startswith(("app:", "connection:")):
        return source
    raise PublicFailure("invalid_source", 400, param="source", accepted=["all", "app:<id>", "connection:<id>"])


def _reject_forbidden_source_filter(
    source: str | None, app_ids: list[str] | None,
    sources: list[Mapping[str, Any]] = (), person_ids: list[str] | None = None,
) -> None:
    if source is None:
        return
    if app_ids is not None and source.startswith("app:") and source.removeprefix("app:") not in set(app_ids):
        raise PublicFailure("source_not_allowed", 403, source=source)
    if person_ids is not None and source.startswith("connection:"):
        # Only a connection made by someone in scope may be asked for.
        if not any(row.get("id") == source and row.get("owner_user_id") in person_ids for row in sources):
            raise PublicFailure("source_not_allowed", 403, source=source)


def _source_matches_filter(source: Any, source_filter: str | None) -> bool:
    return source_filter is None or _source_id(source) == source_filter


def _annotate_receipt_source(
    receipt: dict[str, Any],
    sources: list[Mapping[str, Any]],
    admin_db_path: Path,
    apps: _Apps | None = None,
    connections: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    visible_app_ids = [
        str(source["app_id"])
        for source in sources
        if isinstance(source.get("app_id"), str) and source["app_id"]
    ]
    source = _source_projection(receipt, admin_db_path, visible_app_ids=visible_app_ids, apps=apps,
                                connections=connections)
    receipt["source"] = source
    receipt.setdefault("source_kind", source["kind"])
    receipt.setdefault("source_label", source["label"])


@functools.lru_cache(maxsize=1)
def _route_intents() -> dict[str, str]:
    """Exact route path (canonical and alias) -> the execution intent its first registered frontend row declares."""
    from gateway.discovery_metadata import registered_frontend_routes

    found: dict[str, str] = {}
    for row in registered_frontend_routes():
        intent = (row.get("runtime_policy") or {}).get("intent") or row.get("intent")
        if not intent:
            continue
        for path in (row.get("canonical"), row.get("alias")):
            if path and "{" not in path:
                found.setdefault(str(path), str(intent))
    return found


def _capability(receipt: Mapping[str, Any]) -> str:
    """Classify the recorded execution intent by its declared capability, never its spelling or URL."""
    intent = str(receipt.get("intent") or "")
    capability = INTENT_CAPABILITIES.get(intent)
    if capability is None:
        # Some internal jobs declare only their modality. Read that exact row;
        # an unregistered intent still has no capability, regardless of spelling.
        capability = INTENT_CAPABILITIES.get(MODALITY_BY_INTENT.get(intent, ""))
    if capability is None:
        # A receipt without a known intent (older rows) is classified by the route row that serves its exact path.
        capability = INTENT_CAPABILITIES.get(_route_intents().get(str(receipt.get("path") or ""), ""))
    if capability is None:
        return "other"
    return _USAGE_CAPABILITY_IDS.get(capability, capability)


def _usage_model(receipt: Mapping[str, Any]) -> str:
    model = _string_first(
        receipt.get("resolved_model"),
        receipt.get("requested_model"),
        receipt.get("model"),
        _nested(receipt, "metadata", "model"),
    )
    return display_model_id(model) if model else ""


def _capability_label(capability: str) -> str:
    if capability in _KINDS_BY_PREFIX.values():
        return asset_types.kind_names(capability)["label"]
    return {
        "chat": CAPABILITY_LABELS["chat"],
        "voice": CAPABILITY_LABELS["speech"],
        "transcribe": CAPABILITY_LABELS["transcribe"],
        # Preserve the published usage labels, distinct from catalog presentation.
        "embeddings": "Embeddings",
        "rerank": "Rerank",
        "decide": CAPABILITY_LABELS["decide"],
    }.get(capability, capability.title())


def _receipt_is_paid_remote(receipt: Mapping[str, Any]) -> bool:
    if receipt.get("remote") is True:
        return True
    if _nested(receipt, "cost", "cost_class") == "paid-remote":
        return True
    decisions = _nested(receipt, "metadata", "decisions", "remote")
    return decisions is True


def _audit_everyone(actor: _Actor, action: str, path: Path) -> None:
    admin_store.record_audit(
        action,
        actor_kind="user",
        actor_id=actor.user_id,
        actor_label=str(actor.user.get("email") or actor.user_id),
        target_kind="user_scope",
        target_id="everyone",
        metadata={"scope": "everyone"},
        path=path,
    )


def _bounded_int(raw: str | None, default: int, max_value: int) -> int:
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, max_value))


def _encode_cursor(created_at: int, asset_id: str) -> str:
    raw = json.dumps({"created_at": created_at, "asset_id": asset_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(raw: str | None) -> tuple[int, str] | None:
    if not raw:
        return None
    try:
        padded = raw + ("=" * (-len(raw) % 4))
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return int(data["created_at"]), str(data["asset_id"])
    except Exception:
        raise PublicFailure("invalid_cursor", 400, param="cursor")


def _date_to_epoch(raw: str | None, *, end: bool = False) -> int | None:
    if not raw:
        return None
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise PublicFailure("invalid_date", 400, expected="YYYY-MM-DD")
    offset = 86399 if end else 0
    return int(parsed.timestamp()) + offset


def _nested(data: Mapping[str, Any] | None, *keys: str) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _first_present(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _string_first(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value:
            return value
    return None


def _json(content: Mapping[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=content,
        headers={"cache-control": "no-store"},
    )


def _error_response(exc: PublicFailure | UserPortalError) -> JSONResponse:
    if isinstance(exc, PublicFailure):
        return _json(exc.body(), status_code=exc.status_code)
    return _json({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status_code)
