"""Every route under /admin/api and /me/api takes a management key, or is listed here as session-only with its reason
(docs/design/HEADLESS_MANAGEMENT_KEYS.md, slice 3).

The routes come from the running app. Each one is probed with a *read* key, which cannot change anything:

- a write that takes keys answers ``403 read_only_key`` (the key was read, and refused for being read-only);
- a read that takes keys answers with its data (or its own 404), and never ``401`` or an unauthenticated view.

A route that does neither is session-only, and has to be named in ``SESSION_ONLY`` with the reason. A new route
therefore fails this test until it takes the key (``_require_user_session`` for /me, ``AdminAuthenticator`` for /admin) or
somebody writes down why it must not. A listed route is probed too: it must really refuse the key, so the list cannot
claim a safety the code does not give. The sign-in, logout and first-run routes lie outside these two prefixes
(tests/fixtures/headless_routes.json classes them ``browser/public``).
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from gateway import receipt_store
from tests.test_management_keys import _bearer, _management_key, _person
from tests.test_signin_who_can_enter import OWNER, gateway, signed_in  # noqa: F401  (gateway is a fixture)

SAFE = {"GET", "HEAD"}

# Session-only on purpose. A key must never do these: they are the browser sign-in itself, or tied to it. (The one
# route a key reaches but may not use to make a key, POST /admin/api/admin-keys, is tested separately below.)
SESSION_ONLY = {
    ("POST", "/me/api/management-keys"): "a key never makes a key: only a fresh browser sign-in does (answers key_cannot_make_keys)",
    ("POST", "/me/api/try-key"): "the Try page's key lives and ends with the browser sign-in that asked for it",
    ("GET", "/me/api/session"): "reports the browser sign-in; a key has none, so it answers an unauthenticated view",
    ("GET", "/me/api/session/end-token"): "the token that ends a browser sign-in; a key may not end or read one",
    ("GET", "/me/api/mcp/requests/{request_id}"): "an MCP consent screen is bound to the browser that asked, by cookie",
    ("POST", "/me/api/mcp/requests/{request_id}"): "an MCP consent decision is bound to the browser that asked, by cookie",
}

# What a refused key looks like on a read: a 401, or a view that says nobody is signed in.
def _refused_as_unauthenticated(response) -> bool:
    if response.status_code in (401, 403):
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("authenticated") is False


def _accepts_key(method: str, response, *, anonymous) -> bool:
    """``anonymous`` is the same request with no credential. A read counts as taking the key only when the key got
    through where no credential does, so a route that answers everyone alike is not mistaken for one that reads keys."""
    try:
        body = response.json()
    except ValueError:
        body = None
    code = (body or {}).get("error", {}).get("code") if isinstance(body, dict) and isinstance(body.get("error"), dict) else None
    if code == "read_only_key":
        return True
    if method in SAFE:
        # A 5xx is a handler that failed after the key was read (a fixture gap, e.g. an engine this test must not reach).
        return _refused_as_unauthenticated(anonymous) and not _refused_as_unauthenticated(response)
    return False


def _routes():
    import proxy

    seen = {}
    for route in proxy.app.routes:
        methods = getattr(route, "methods", None) or ()
        for method in methods:
            path = getattr(route, "path", "")
            if method in {"HEAD", "OPTIONS"} or not path.startswith(("/admin/api/", "/me/api/")):
                continue
            seen[(method, path)] = route
    return seen


# A typed body or an integer id that FastAPI checks before the handler runs. The probe sends the minimum that passes.
BODIES = {("POST", "/admin/api/invites"): {"access_plan": "plan-missing"}}


def _concrete(path: str) -> str:
    path = re.sub(r"\{(?:reservation_id|event_id)\}", "1", path)
    return re.sub(r"\{[^}]+\}", "probe-id", path)


@pytest.fixture(autouse=True)
def _receipts(gateway):
    receipt_store.init_db(receipt_store.DB_PATH)


def _read_keys(g):
    client, response = signed_in(g, sub="owner", email=OWNER)
    assert response.status_code == 302, response.text
    client.close()
    owner_key = _management_key(g.path, g.user(OWNER), access="read")
    member_key = _management_key(g.path, _person(g.path, "sam@example.test", role=None), access="read")
    return owner_key, member_key


def _probe(g, key, method, path, body=None):
    client = TestClient(g.proxy.app, base_url="https://ai.example", client=("127.0.0.1", 50000),
                        raise_server_exceptions=False)
    try:
        return client.request(method, _concrete(path), json=(body or BODIES.get((method, path), {})) if method not in SAFE else None, headers=_bearer(key) if key else {},
                              follow_redirects=False)
    finally:
        client.close()


def test_every_management_route_takes_a_key_or_is_listed_session_only_with_a_reason(gateway):
    routes = _routes()
    assert len(routes) > 150, "the route walk found too few routes"
    owner_key, member_key = _read_keys(gateway)
    unlisted, wrongly_listed, member_differs = [], [], []
    for (method, path) in sorted(routes):
        response = _probe(gateway, owner_key, method, path)
        anonymous = _probe(gateway, None, method, path)
        accepted = _accepts_key(method, response, anonymous=anonymous)
        listed = (method, path) in SESSION_ONLY
        if not accepted and not listed:
            unlisted.append((method, path, response.status_code))
        if accepted and listed:
            wrongly_listed.append((method, path))
        if path.startswith("/me/api/") and accepted:
            # A member with no admin role gets the same: /me/api needs the person, not a role.
            other = _probe(gateway, member_key, method, path)
            if not _accepts_key(method, other, anonymous=anonymous):
                member_differs.append((method, path, other.status_code))

    assert unlisted == [], (
        "These routes refuse a management key and say no reason. Make them take it (/me: _require_user_session or "
        "_person_session_from_request; /admin: AdminAuthenticator), or list them in SESSION_ONLY with why:\n"
        + "\n".join(map(str, unlisted)))
    assert wrongly_listed == [], f"listed session-only, but they take a key: {wrongly_listed}"
    assert member_differs == [], f"a member's key is refused where an owner's is not: {member_differs}"


def test_the_session_only_list_names_real_routes_and_each_has_a_reason():
    routes = _routes()
    assert sorted(set(SESSION_ONLY) - set(routes)) == []
    assert all(len(reason) > 20 for reason in SESSION_ONLY.values())


def test_a_manage_key_cannot_do_what_the_session_only_list_forbids(gateway):
    """The listed routes are refused for a manage key too, not only a read key."""
    client, response = signed_in(gateway, sub="owner", email=OWNER)
    assert response.status_code == 302
    client.close()
    key = _management_key(gateway.path, gateway.user(OWNER), access="manage")
    for (method, path) in sorted(SESSION_ONLY):
        response = _probe(gateway, key, method, path)
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        authenticated = body.get("authenticated") if isinstance(body, dict) else None
        assert response.status_code in (400, 401, 403, 404, 422) or authenticated is False, (method, path, response.status_code)
        if (method, path) == ("POST", "/me/api/management-keys"):
            assert response.status_code == 403 and "api_key" not in response.text, (method, path)


def test_a_manage_key_cannot_make_an_admin_key_though_it_reaches_the_route(gateway):
    # The route takes the key (it is an admin route); the one thing it refuses a management key is making a key.
    client, response = signed_in(gateway, sub="owner", email=OWNER)
    assert response.status_code == 302
    client.close()
    key = _management_key(gateway.path, gateway.user(OWNER), access="manage")
    made = _probe(gateway, key, "POST", "/admin/api/admin-keys", body={"name": "more", "role": "owner"})
    assert (made.status_code, made.json()["error"]["code"]) == (403, "key_cannot_make_keys")
    assert "api_key" not in made.text
