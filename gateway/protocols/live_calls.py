"""Open a live spoken call on a connected plan: ``POST /v1/live/sessions``.

The caller sends the public shape, ``{"session": {...}, "transport": {"type": "webrtc", "sdp": <offer>}}``. The gateway
sends one request with the plan's credential and answers ``{"session": {"id", "model"}, "transport": {..., "sdp":
<answer>}, "protocol": <dialect of the data channel>}``. The sound then goes directly between the caller's device and the
provider, so the gateway knows that a call was opened and never what was said or how long it took.

Everything about one provider (address, headers, model, voices, field names) is in the ``live_calls`` part of its row.
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

import httpx
from fastapi.responses import JSONResponse, Response

from gateway.connections.moved_sign_in import token_claims
from gateway.policy import APP_SIDE, NOT_IN_ACCESS_PLAN, PERSON_SIDE, not_in_plan
from gateway.provider_connections import SubscriptionError
from gateway.provider_protocols import REQUEST_PROTOCOLS, RequestError
from gateway.receipts import ReceiptLifecycleOwner, RouteReceipt

PROTOCOL = "live-calls"
PATH = "/v1/live/sessions"
INTENT = "realtime.session"
MAX_BODY_BYTES = 1024 * 1024
MAX_SDP_CHARS = 256 * 1024
_MAX_NOTICE_CHARS = 300
_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
# Dropped fields are named in a response header, so only plain short names are named, and only so many.
_FIELD_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MAX_DROPPED_NAMES = 20


class LiveCalls:
    """The request protocol of a connection that opens calls. It has no text models, so no chat request ever reaches it."""

    opens_calls = True

    def validate(self, row: Mapping[str, Any], *, source: Any) -> None:
        live = row.get("live_calls")
        if not isinstance(live, Mapping) or not str(live.get("path") or "").startswith("/"):
            raise ValueError(f"{source}: live_calls needs a path")
        if not all(isinstance(live.get(key), str) and live[key] for key in ("model", "data_channel_protocol")):
            raise ValueError(f"{source}: live_calls needs model and data_channel_protocol")
        voice_path = live.get("voice_path")
        if not isinstance(voice_path, list) or not voice_path or not all(isinstance(key, str) for key in voice_path):
            raise ValueError(f"{source}: live_calls.voice_path must be a list of field names")
        if not str((row.get("upstream") or {}).get("base_url") or "").startswith("https://"):
            raise ValueError(f"{source}: upstream.base_url must be an https address")

    def check_request(self, surface: str, body: Mapping[str, Any], kind: Any, slug: str) -> dict[str, Any]:
        raise RequestError("route_capability_unsupported", "This connection only opens live calls.")

    async def discover_models(self, kind: Any, credential: Any, client_context: Any) -> dict[str, list[str]]:
        return {}


REQUEST_PROTOCOLS[PROTOCOL] = LiveCalls()  # type: ignore[assignment]


def read_call(body: Any, live: Mapping[str, Any]) -> tuple[str, dict[str, Any], list[str]]:
    """The offer, the session as this plan takes it, and the names of the fields that were not sent."""
    session = body.get("session") if isinstance(body, Mapping) else None
    transport = body.get("transport") if isinstance(body, Mapping) else None
    if not isinstance(session, Mapping):
        raise RequestError("invalid_request", "session must be an object.", param="session")
    if not isinstance(transport, Mapping) or transport.get("type") != "webrtc":
        raise RequestError("invalid_request", "transport.type must be webrtc.", param="transport.type")
    sdp = transport.get("sdp")
    if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > MAX_SDP_CHARS:
        raise RequestError("invalid_request", "transport.sdp must be an SDP offer.", param="transport.sdp")
    names = live.get("session_fields") or {}
    voice_path = live["voice_path"]
    sent = {names[key]: value for key, value in session.items() if key in names and value is not None}
    dropped = sorted(f"session.{key}" for key in session
                     if key not in names and key not in ("model", voice_path[0]) and _FIELD_NAME.fullmatch(key))
    if session.get(voice_path[0]) is not None:
        voice = _text_at(session, voice_path).lower()
        if voice in (live.get("voices") or ()):
            inner: Any = voice
            for key in reversed(voice_path[1:]):
                inner = {key: inner}
            sent[voice_path[0]] = inner
        else:
            dropped.append(f"session.{voice_path[0]}")
    sent = {"model": live["model"], **sent}
    try:  # half a character or a number that is not JSON cannot be sent; say so before a call is opened
        json.dumps([sdp, sent], ensure_ascii=False, allow_nan=False).encode()
    except ValueError:
        raise RequestError("invalid_request", "session and transport.sdp must be valid JSON text.") from None
    return sdp, sent, dropped[:_MAX_DROPPED_NAMES]


def _text_at(claims: Mapping[str, Any], path: list[str]) -> str:
    value: Any = claims
    for key in path:
        value = value.get(key) if isinstance(value, Mapping) else None
    return value if isinstance(value, str) and value.isascii() and value.isprintable() else ""


def call_headers(live: Mapping[str, Any], token: str, call_id: str) -> dict[str, str]:
    claims = token_claims(token)
    taken = {name: _text_at(claims, path) for name, path in (live.get("claim_headers") or {}).items()}
    return {**{str(name): str(value) for name, value in (live.get("headers") or {}).items()},
            **{name: call_id for name in live.get("call_id_headers") or ()},
            **{name: value for name, value in taken.items() if value},
            "User-Agent": "Azizam", "Authorization": f"Bearer {token}"}


def plan_notice(live: Mapping[str, Any], raw: bytes) -> str:
    """The plan's own sentence for the person, one plain line; empty when the refusal carries none."""
    try:
        value: Any = json.loads(raw)
    except ValueError:
        return ""
    for key in live.get("notice") or ():
        value = value.get(key) if isinstance(value, Mapping) else None
    return " ".join(value.split())[:_MAX_NOTICE_CHARS] if isinstance(value, str) else ""


async def _body(request: Any) -> Any:
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            raise RequestError("payload_too_large", "The request is too large.", status=413)
    try:
        return json.loads(bytes(raw))
    except (ValueError, RecursionError):
        raise RequestError("invalid_json", "Request body must be valid JSON.") from None


def _connections(service: Any) -> list[tuple[Mapping[str, Any], Any]]:
    rows = ((row, service.kinds.get(row["kind"])) for row in service.store.connections())
    return [(row, kind) for row, kind in rows if kind is not None and kind.protocol == PROTOCOL]


async def open_call(request: Any, identity: Any, service: Any) -> Response:
    """One authenticated request to open a call. It is sent only if the person's and the app's access plans both hold
    the connection, and it always leaves a receipt."""
    access = getattr(identity, "access", None)
    receipt = RouteReceipt(
        protocol="openai.live", intent=INTENT, path=request.url.path, app_id=getattr(identity, "app_id", None),
        api_key_name=getattr(identity, "name", None), maker_person_id=getattr(identity, "person_id", None),
        owner_key_hash=getattr(identity, "key_hash", None),
        app_profile="+".join(access.plan_ids) if access is not None else None,
        **({"visibility": access.receipt_detail} if access is not None else {}))
    base = {"x-azizam-request-id": receipt.request_id}

    async with ReceiptLifecycleOwner(receipt) as owner:
        def refuse(status: int, code: str, message: str, *, kind: str = "plan_refusal", param: str | None = None,
                   headers: Mapping[str, str] | None = None, **extra: Any) -> Response:
            receipt.metadata["status_code"] = status
            owner.report(status="rejected" if status in (400, 403, 413) else "failed", reason="failed")
            error = {"message": message, "type": kind, "code": code, **({"param": param} if param else {}),
                     **extra.pop("details", {})}
            return JSONResponse({"error": error, **extra}, status_code=status, headers={**base, **(headers or {})})

        found = await asyncio.to_thread(_connections, service)
        if not found:
            return refuse(503, "live_calls_not_connected", "This gateway has no connection that can open live calls.")
        granted = [(row, kind) for row, kind in found if access is not None and row["connection_id"] in access.connections]
        if not granted:
            mine = access is not None and access.complete and any(
                row["connection_id"] in access.person_plan.connections for row, _ in found)
            side = APP_SIDE if mine else PERSON_SIDE
            reason = not_in_plan(side, found[0][1].display_name)
            receipt.set_policy_decision("denied", reason=reason, source="gateway:live-calls")
            receipt.set_refusal({"code": NOT_IN_ACCESS_PLAN, "side": side})
            return refuse(403, NOT_IN_ACCESS_PLAN, reason, kind="access_error", details={"details": {"side": side}})
        receipt.set_policy_decision("allowed", source="gateway:live-calls")
        row, kind = granted[0]
        live = kind.row["live_calls"]
        try:
            body = await _body(request)
            sdp, session, dropped = read_call(body, live)
        except RequestError as error:
            return refuse(error.status, error.code, error.message, kind="invalid_request_error", param=error.param)

        asked = body["session"].get("model")
        receipt.requested_model = asked[:200] if isinstance(asked, str) else None
        receipt.resolved_model = live["model"]
        receipt.cost = {"usd": None, "source": "plan", "provider": kind.id, "cost_class": "plan", "mode": kind.billing_mode}
        base.update({"x-azizam-provider": kind.id, "x-azizam-billing": kind.billing_mode})
        connection_id = row["connection_id"]
        url = httpx.URL(str(kind.upstream["base_url"]).rstrip("/") + live["path"], params=live.get("query") or {})
        call_id = str(uuid.uuid4())
        try:
            token = None
            async with service.new_client(kind) as client:
                for _ in range(2):  # a refused token is renewed once
                    token = await service.acquire(connection_id, rejected=token)
                    # Written before the request: a call that was sent counts, whatever became of its answer.
                    receipt.metadata["route_attempts"] = [{
                        "route_id": f"{kind.model_prefix}/{live['model']}", "outcome": "sent", "connection_id": connection_id,
                        "generation": token.generation}]
                    owner.mark_phase("started_at_ms")
                    answer = await client.post(url, json={"sdp": sdp, "session": session},
                                               headers=call_headers(live, token.value, call_id))
                    if answer.status_code != 401:
                        break
            await service.note_usage(connection_id, kind, answer.headers, generation=token.generation)
        except SubscriptionError as error:
            await service.note_error(connection_id, error.code)
            return refuse(error.status, error.code, error.message)
        except httpx.TimeoutException:
            return refuse(504, "plan_upstream_timeout", "The plan service timed out.")
        except httpx.HTTPError:
            return refuse(502, "plan_upstream_unavailable", "The plan service could not be reached.")

        opened = answer.is_success and answer.text.startswith("v=0") and len(answer.text) <= MAX_SDP_CHARS
        receipt.metadata["route_attempts"][0]["outcome"] = "committed" if opened else "refused"
        if not opened:
            refusal = kind.refusal_for(502 if answer.is_success else answer.status_code, None)
            await service.note_error(connection_id, refusal.code, status=refusal.status)
            notice = "" if answer.is_success else plan_notice(live, answer.content)
            # The plan's sentence stands where the plan itself puts it too: clients of the plan look there.
            extra = {live["notice"][0]: {live["notice"][1]: notice}} if notice and len(live["notice"]) == 2 else {}
            return refuse(refusal.status, refusal.code, notice or refusal.message, **extra)
        await service.note_ok(connection_id)
        owner.report(status="succeeded", reason="completed")
        named = answer.headers.get("location", "").rstrip("/").rsplit("/", 1)[-1]
        return JSONResponse(
            {"session": {"id": named if _CALL_ID.fullmatch(named) else call_id, "model": live["model"]},
             "transport": {"type": "webrtc", "sdp": answer.text}, "protocol": live["data_channel_protocol"]},
            headers={**base, **({"x-azizam-dropped-params": ",".join(dropped)} if dropped else {})})
