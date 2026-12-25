"""What a management key may do, decided in one place (docs/design/HEADLESS_MANAGEMENT_KEYS.md).

Two functions turn a management key into a person's authority: ``admin_runtime.AdminAuthenticator`` for
``/admin/api`` and ``user_runtime.session_for_management_key`` for ``/me/api``. Both ask :func:`authorize` first,
so a key's access level is applied before any handler runs.

- ``manage``: everything its person can do by key.
- ``read``: only reads, and no read that hands out a secret.
- ``apps``: a *setup key*. It makes service Apps, and access plans for them, and manages only what it made. Every
  route is refused unless ``SETUP_KEY_ROUTES`` lists it, so a route added later is refused until someone lists it.

A setup key's reach is a record, not a guess: ``setup_key_objects`` names the key that made each App and plan. A
listed route that names an App, a plan or a key is answered as "not found" for anything outside that reach. Every
write checks the same again inside its own transaction (``require_*``), like ``session_guard`` for a sign-in.

The database drops the record on any change to the App or plan (the ``setup_key_*`` triggers in ``admin_store``), and
only the key's own change writes it again. So whatever a person changes, by any path, leaves the key's reach for good.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from gateway import trusted_addresses
from gateway.access_plans import AccessPlan, plan_from_document, plan_to_document, union_plans

if TYPE_CHECKING:
    from fastapi import Request

SETUP = "apps"
ACCESS_LEVELS = ("manage", "read", SETUP)

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Reads that hand out a secret: a read key may not call them (an invite's join link).
_READ_KEY_REFUSED_PATHS = (re.compile(r"^/admin/api/invites/[^/]+/link$"),)

# The routes a setup key may call, as the router writes them. Adding one here is a decision: a parameter in its path
# must be one ``_REACH`` can check, and its handler must filter what it lists and pass ``ctx.setup_key`` to its write.
SETUP_KEY_ROUTES = frozenset({
    ("GET", "/admin/api/access-plans"),
    ("POST", "/admin/api/access-plans"),
    ("GET", "/admin/api/access-plans/{plan_id}"),
    ("PUT", "/admin/api/access-plans/{plan_id}"),
    ("GET", "/admin/api/apps"),
    ("POST", "/admin/api/apps"),
    ("PATCH", "/admin/api/apps/{app_id}"),
    ("POST", "/admin/api/apps/{app_id}/keys"),
    ("GET", "/admin/api/apps/{app_id}/trusted-addresses"),
    ("POST", "/admin/api/apps/{app_id}/trusted-addresses"),
    ("DELETE", "/admin/api/apps/{app_id}/trusted-addresses/{entry_id}"),
    ("GET", "/admin/api/credentials"),
    ("DELETE", "/admin/api/credentials/{credential_id}"),
})


class KeyRefused(Exception):
    """The key may not do this. ``proxy._key_refused_handler`` answers it wherever a handler raises it."""

    def __init__(self, code: str, message: str, *, status_code: int = 403) -> None:
        super().__init__(message)
        self.code, self.message, self.status_code = code, message, status_code


@dataclass(frozen=True)
class SetupKey:
    """The setup key behind a write: the key, and the person it belongs to."""

    credential_id: str
    person_id: str


def access_of(credential: Mapping[str, Any]) -> str | None:
    """The key's access level; None when the row carries none (it is refused, never unlimited)."""
    scopes = credential.get("scopes") or ()
    return next((level for level in ACCESS_LEVELS if level in scopes), None)


def authorize(credential: Mapping[str, Any], request: "Request", *, path: Path) -> SetupKey | None:
    """Raise ``KeyRefused`` unless this key's access allows this request. Answers the setup key, if it is one."""
    access = access_of(credential)
    if access is None:
        raise KeyRefused("not_a_management_key", "This key has no management access.")
    if access == "read" and (request.method not in _READ_METHODS
                             or any(p.match(request.scope.get("path", "")) for p in _READ_KEY_REFUSED_PATHS)):
        raise KeyRefused("read_only_key", "This management key can only read.")
    if access != SETUP:
        return None
    from gateway import admin_store  # admin_store imports this module

    key = SetupKey(str(credential["id"]), str(credential["subject_id"]))
    with admin_store._conn(path) as conn:
        require_live(conn, key)
        # The route as the router matched it, never the text of the address. No matched route (a middleware asks) is
        # refused.
        route = getattr(request.scope.get("route"), "path", None)
        if (request.method, route) not in SETUP_KEY_ROUTES:
            raise KeyRefused("setup_key_only", "This key can only set up apps: it makes service apps and access plans, "
                                               "and manages the ones it made.")
        for name, value in request.path_params.items():
            if name in _REACH:
                _REACH[name](conn, key, value)
    return key


# -- for every request, and again inside the write's transaction --------------------------------------

def require_live(conn: sqlite3.Connection, key: SetupKey | None, *, now: float | None = None) -> None:
    """Refuse when the key ended, or its person was turned off or stopped being the owner, since the request began."""
    if key is None:
        return
    from gateway import admin_store

    live = conn.execute(
        "SELECT 1 FROM credentials c LEFT JOIN account_access a ON a.user_id = c.subject_id "
        "WHERE c.id = ? AND c.subject_kind = 'user' AND c.subject_id = ? AND c.revoked_at IS NULL "
        "AND (c.expires_at IS NULL OR c.expires_at > ?) AND a.disabled_at IS NULL AND a.removed_at IS NULL",
        (key.credential_id, key.person_id, time.time() if now is None else now)).fetchone()
    if live is None or "owner" not in admin_store.effective_user_roles_in(conn, key.person_id):
        raise KeyRefused("management_key_ended", "This management key no longer works.", status_code=401)


def made_by(conn: sqlite3.Connection, key: SetupKey) -> frozenset[str]:
    """The ids of the Apps and access plans in the key's reach. An App counts only while its plan does too: a key or
    an address added to an App gives what its plan gives, and that must be something this key gave it."""
    return frozenset(str(row[0]) for row in conn.execute(
        "SELECT o.object_id FROM setup_key_objects o LEFT JOIN apps a ON a.id = o.object_id "
        "WHERE o.credential_id = :key AND (a.id IS NULL OR a.access_plan IN "
        "(SELECT object_id FROM setup_key_objects WHERE credential_id = :key))", {"key": key.credential_id}))


def record_made(conn: sqlite3.Connection, key: SetupKey | None, object_id: str) -> None:
    """Call this after the key made the App or plan, and after each change it makes: the change dropped the record."""
    if key is not None:
        conn.execute("INSERT INTO setup_key_objects(object_id, credential_id) VALUES (?, ?)", (object_id, key.credential_id))


def require_app(conn: sqlite3.Connection, key: SetupKey | None, app_id: str) -> None:
    if key is not None and app_id not in made_by(conn, key):
        raise KeyRefused("app_not_found", f"app {app_id!r} not found", status_code=404)


def require_plan(conn: sqlite3.Connection, key: SetupKey | None, plan_id: str) -> None:
    if key is not None and plan_id not in made_by(conn, key):
        raise KeyRefused("access_plan_not_found", "Access plan not found. This key uses only access plans that it made: "
                                                  "make one with POST /admin/api/access-plans.", status_code=404)


def require_app_key(conn: sqlite3.Connection, key: SetupKey | None, credential_id: str) -> None:
    if key is None:
        return
    row = conn.execute("SELECT app_id FROM credentials WHERE id = ? AND subject_kind = 'app'", (credential_id,)).fetchone()
    if row is None or str(row[0]) not in made_by(conn, key):
        raise KeyRefused("credential_not_found", f"credential {credential_id!r} not found", status_code=404)


_REACH = {"app_id": require_app, "plan_id": require_plan, "credential_id": require_app_key}


def require_new_app(key: SetupKey | None, *, kind: str, owner_user_id: str) -> None:
    if key is not None and (kind != "service" or owner_user_id != key.person_id):
        raise KeyRefused("setup_key_only", "This key makes service apps that answer to its own person, and no other app.")


def require_plan_held_only_by_own_apps(conn: sqlite3.Connection, key: SetupKey | None, plan_id: str) -> None:
    """Refuse to change a plan that a person, an invitation, a setting or another App now uses too: the change would
    reach further than the Apps this key made."""
    if key is None:
        return
    held = conn.execute(
        "SELECT 1 FROM account_access WHERE plan_id = :plan UNION ALL SELECT 1 FROM account_links WHERE plan_id = :plan "
        "UNION ALL SELECT 1 FROM signin_rule_plans WHERE plan_id = :plan "
        "UNION ALL SELECT 1 FROM operator_settings WHERE instr(value_json, :plan) > 0 "
        "UNION ALL SELECT 1 FROM apps WHERE access_plan = :plan AND id NOT IN "
        "(SELECT object_id FROM setup_key_objects WHERE credential_id = :key) LIMIT 1",
        {"plan": plan_id, "key": key.credential_id}).fetchone()
    if held is not None:
        raise KeyRefused("access_plan_shared", "Something other than this key's own apps uses this access plan now, so this "
                                               "key cannot change it. Make a new plan instead.", status_code=409)


def require_within_person(conn: sqlite3.Connection, key: SetupKey | None, plan: AccessPlan) -> None:
    """Refuse a plan that allows anything its person's own plan does not, and any direct engine access.

    A request is always held to both plans (``policy.EffectiveAccess``), so a wider plan would not work today. It is
    refused so that it cannot start to work on the day the person's own plan grows.
    """
    if key is None:
        return
    row = conn.execute("SELECT p.id, p.plan_json FROM account_access a JOIN access_plans p ON p.id = a.plan_id "
                       "WHERE a.user_id = ?", (key.person_id,)).fetchone()
    if row is None:
        raise KeyRefused("wider_than_your_plan", "The person this key belongs to has no access plan, so there is nothing "
                                                 "this key may give an app.")
    person = plan_from_document(json.loads(row[1]), plan_id=str(row[0]))
    alone, both = (plan_to_document(union_plans("plan", "plan", plans)) for plans in ([person], [person, plan]))
    wider = {field for field in both if both[field] != alone[field]}
    direct = plan.direct_engine_access
    if direct.all_engines or direct.engines or direct.operations:
        wider.add("direct_engine_access")
    if wider:
        raise KeyRefused("wider_than_your_plan", "This plan allows more than this key may give. Narrow: "
                                                 f"{', '.join(sorted(wider))}.")


def require_free_address(conn: sqlite3.Connection, key: SetupKey | None, address: str) -> None:
    """Refuse an address that another App already trusts: the narrowest range wins, so taking it would move that
    App's requests to this one."""
    if key is None:
        return
    new, own = trusted_addresses.parse_entry(address), made_by(conn, key)
    for app_id, text in conn.execute("SELECT app_id, address FROM app_trusted_addresses").fetchall():
        if app_id in own:
            continue
        try:
            other = trusted_addresses.parse_entry(text)
        except trusted_addresses.AddressError:
            continue  # a row nobody can read trusts nobody
        if other.version == new.version and new.subnet_of(other):
            raise KeyRefused("address_in_use", "Another app already trusts this address.", status_code=409)
