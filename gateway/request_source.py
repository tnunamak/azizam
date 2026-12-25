"""Safe client hints attached to receipts across all HTTP protocols.

Keep only a known client product name, never the raw user-agent or headers.
The context is inherited by request tasks, including streamed responses, and
reset at the ASGI boundary so concurrent clients cannot share attribution.
"""
from contextvars import ContextVar
from contextlib import contextmanager
from typing import Mapping
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse

from gateway import run_tag

# Longer than any id a chat program sends; a longer value is not one.
TURN_ID_MAX = 200

_client_hint: ContextVar[str | None] = ContextVar("receipt_client_hint", default=None)
_gateway_ui: ContextVar[bool] = ContextVar("receipt_gateway_ui", default=False)
# The caller's run tag (gateway/run_tag.py), validated at the ASGI boundary.
_run_tag: ContextVar[str | None] = ContextVar("receipt_run_tag", default=None)
# One dict per request, made at the ASGI boundary. Authentication runs in a
# worker thread whose context is a copy, so it fills this shared dict rather
# than setting a variable.
_trusted_address: ContextVar[dict | None] = ContextVar("receipt_trusted_address", default=None)


def current_request_state() -> dict:
    """The state of the request being answered (``request.state`` as a mapping). Empty outside a request."""
    holder = _trusted_address.get()
    return (holder or {}).get("request_state") or {}


def note_trusted_address(app_id: str, address: str) -> None:
    """Record that this request ran as ``app_id`` because ``address`` is trusted."""
    holder = _trusted_address.get()
    if holder is not None:
        holder.update(app_id=app_id, address=address)


def trusted_address_for(app_id: str | None) -> str | None:
    """The trusted client address this request ran under, when it ran as ``app_id``."""
    holder = _trusted_address.get()
    if app_id and holder and holder.get("app_id") == app_id:
        return holder.get("address")
    return None


def note_connection(app_id: str, connection_id: str) -> None:
    """Record that this request ran as ``app_id`` for one MCP sign-in connection."""
    holder = _trusted_address.get()
    if holder is not None:
        holder.update(connection_app_id=app_id, connection_id=connection_id)


def connection_for(app_id: str | None) -> str | None:
    """The MCP connection (grant id) this request ran under, when it ran as ``app_id``."""
    holder = _trusted_address.get()
    if app_id and holder and holder.get("connection_app_id") == app_id:
        return holder.get("connection_id")
    return None


def note_maker(
    app_id: str | None, person_id: str | None, *, credential_id: str | None = None, connection_id: str | None = None,
) -> None:
    """Record who this request ran as under ``app_id``: the person, and the credential or MCP connection that
    authenticated it. ``person_id`` is None when the request resolved no person."""
    holder = _trusted_address.get()
    if holder is not None:
        holder.update(maker_app_id=app_id, maker_person_id=person_id,
                      maker_credential_id=credential_id, maker_connection_id=connection_id)


def maker_for(app_id: str | None) -> str | None:
    """The person this request ran as, when it ran as ``app_id``. Never the App's owner: a request that resolved no
    person has no maker, whoever owns the App it came through."""
    holder = _trusted_address.get()
    if app_id and holder and holder.get("maker_app_id") == app_id:
        return holder.get("maker_person_id")
    return None


def job_maker(app_id: str | None) -> tuple[str | None, str | None, str | None]:
    """The (person, credential, connection) that stamp a media job this request creates under ``app_id``.

    A request that ran under another App, or that resolved no identity, stamps nothing. Its job then has no maker,
    and no one reads it (fail closed). The job's App is never the source of the person.
    """
    holder = _trusted_address.get()
    if holder is None or holder.get("maker_app_id") != app_id:
        return None, None, None
    return (holder.get("maker_person_id") or None, holder.get("maker_credential_id") or None,
            holder.get("maker_connection_id") or None)


@contextmanager
def acting_as(*, app_id: str | None, person_id: str | None = None, credential_id: str | None = None,
              connection_id: str | None = None):
    """Run the block as one authenticated request, as the middleware and authentication record it. Tests only."""
    token = _trusted_address.set({})
    note_maker(app_id, person_id, credential_id=credential_id, connection_id=connection_id)
    try:
        yield
    finally:
        _trusted_address.reset(token)


def current_gateway_ui() -> bool:
    return _gateway_ui.get()


@contextmanager
def gateway_ui_request():
    """Mark an in-process UI test without trusting a public request header."""
    token = _gateway_ui.set(True)
    try:
        yield
    finally:
        _gateway_ui.reset(token)


def client_programs() -> dict:
    """The ``client_programs`` config section. The gateway installs the reader; without one, no program is named."""
    return {}


def _program_hint(agent: str) -> str | None:
    rows = (client_programs().get("programs") or {}).values()
    return next((row["label"] for row in rows if any(needle in agent for needle in row["user_agent"])), None)


def turn_id(headers: Mapping[str, str]) -> str | None:
    """The answer a chat program says it is writing, from the first declared ``turn_header`` this request carries.

    Unsigned, so it only ever groups the caller's own requests. ``headers`` ignores letter case, as a request's do."""
    for row in (client_programs().get("programs") or {}).values():
        value = headers.get(row["turn_header"]) if row.get("turn_header") else None
        if value and len(value) <= TURN_ID_MAX:
            return value
    return None


def current_client_hint() -> str | None:
    return _client_hint.get()


def current_run_tag() -> str | None:
    return _run_tag.get()


class RequestSourceMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        agent = next((value.decode("latin-1").lower() for key, value in scope.get("headers", [])
                      if key.lower() == b"user-agent"), "")
        hint = _program_hint(agent)
        headers = {key.lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
        try:
            referer = urlsplit(headers.get(b"referer", ""))
            ui_origin = (referer.netloc == headers.get(b"host")
                         and referer.path in {"/", "/try/"})
        except ValueError:
            ui_origin = False
        tag = headers.get(run_tag.TAG_HEADER.encode())
        if tag is not None:
            try:
                tag = run_tag.validate(tag)
            except run_tag.InvalidTag as exc:
                response = JSONResponse({"error": {"message": str(exc), "type": "invalid_request_error",
                                                   "code": "invalid_tag", "param": run_tag.TAG_HEADER}},
                                        status_code=400)
                return await response(scope, receive, send)
        ui_token = _gateway_ui.set(current_gateway_ui() or ui_origin)
        token = _client_hint.set(hint)
        tag_token = _run_tag.set(tag)
        address_token = _trusted_address.set({"request_state": scope.setdefault("state", {})})
        try:
            await self.app(scope, receive, send)
        finally:
            _run_tag.reset(tag_token)
            _trusted_address.reset(address_token)
            _client_hint.reset(token)
            _gateway_ui.reset(ui_token)
