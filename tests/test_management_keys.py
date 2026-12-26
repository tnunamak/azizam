"""A management key acts as the person who made it (docs/design/HEADLESS_MANAGEMENT_KEYS.md).

The agent's failing sequence, through the real authenticator: with a management key its person makes a
Service App, gives it a runtime key, rotates that key and revokes it. An admin key still cannot, a read key
cannot write, an ended key or a key whose person lost the role does nothing, and a key never makes a key.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from gateway import accounts, admin_store, user_runtime
from gateway.access_plans import ALL, CAPABILITIES
from gateway.admin_api import create_admin_router
from gateway.admin_oidc import AdminSession
from gateway.admin_runtime import AdminAuthenticator, AdminSQLiteStore, generate_admin_api_key
from gateway.runtime_auth import hash_api_key
from gateway.user_runtime import UserPortalError

PLAN = {
    "name": "Local only",
    "can_use": {capability: {"items": ALL} for capability in CAPABILITIES},
    "direct_engine_access": {"engines": [], "operations": []},
    "paid_providers": [],
    "provider_fallback": False,
    "caps": {"usd_per_request": None, "usd_per_day": None, "usd_per_month": None},
    "can_load_models": True,
    "receipt_detail": "basic",
    "media_metadata": "none",
}


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "admin.db"
    admin_store.init_db(path)
    accounts.initialize(path)
    return path


def _person(path: Path, email: str, role: str | None = "owner") -> dict:
    user = admin_store.upsert_oidc_user("https://sso.test", uuid.uuid4().hex, email=email,
                                        display_name=email.split("@")[0], path=path)
    plan = admin_store.create_access_plan({**PLAN, "name": f"plan {uuid.uuid4().hex[:6]}"}, path=path)
    accounts.change_person(user["id"], "test", plan_id=plan["id"], path=path)
    if role:
        admin_store.assign_admin_role(role=role, subject_kind="user", subject_id=user["id"], path=path)
    return user


def _session(user: dict) -> AdminSession:
    return AdminSession(subject=user["id"], email=user["email"], role="none", issued_at=1, expires_at=4_000_000_000)


def _client(path: Path) -> TestClient:
    store = AdminSQLiteStore(path)
    api = FastAPI()
    api.include_router(create_admin_router(store, auth=AdminAuthenticator(store)))
    return TestClient(api)


def _bearer(key: str) -> dict:
    return {"authorization": f"Bearer {key}"}


def _management_key(path: Path, user: dict, access: str = "manage", **kwargs) -> str:
    return user_runtime.mint_management_key(_session(user), name="build agent", access=access, path=path, **kwargs)["api_key"]


def _service_account_key(path: Path, owner: dict) -> str:
    key = generate_admin_api_key()
    admin_store.create_admin_key_with_role(
        name="automation", description=None, role="owner", granted_by=owner["id"], actor=None,
        hash=hash_api_key(key), prefix=key[:18], display_name="automation", created_by=f"user:{owner['id']}", path=path)
    return key


def test_a_management_key_gives_a_service_app_its_key_rotates_it_and_revokes_it(db):
    owner = _person(db, "ada@example.test")
    client, key = _client(db), _management_key(db, owner)

    made = client.post("/admin/api/apps", json={"name": "Builder", "kind": "service", "access_plan": "person"},
                       headers=_bearer(key))
    assert made.status_code == 201, made.text
    app_id = made.json()["app"]["id"]

    first = client.post(f"/admin/api/apps/{app_id}/keys", json={"label": "runtime"}, headers=_bearer(key))
    assert first.status_code == 201, first.text
    second = client.post(f"/admin/api/apps/{app_id}/keys", json={"label": "runtime 2"}, headers=_bearer(key))
    assert second.status_code == 201, second.text
    old_id = first.json()["credential"]["id"]
    revoked = client.post(f"/admin/api/credentials/{old_id}/revoke", headers=_bearer(key))
    assert revoked.status_code == 200, revoked.text

    live = admin_store.list_active_credentials(subject_kind="app", app_id=app_id, path=db)
    assert [row["id"] for row in live] == [second.json()["credential"]["id"]]
    # The audit names the person and which key acted.
    audit = [row for row in admin_store.list_audit(path=db) if row["action"] == "credential.create"]
    assert audit and audit[-1]["actor_id"] == owner["id"]
    assert audit[-1]["actor_label"] == "ada · key build agent"


def test_an_admin_key_still_cannot_issue_a_key_for_a_persons_app(db):
    owner = _person(db, "ada@example.test")
    app = admin_store.create_app("Builder", kind="service", owner_user_id=owner["id"], access_plan="person", path=db)
    response = _client(db).post(f"/admin/api/apps/{app['id']}/keys", json={}, headers=_bearer(_service_account_key(db, owner)))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_your_app"
    message = response.json()["error"]["message"]  # it tells an agent how to go on
    assert "management key" in message and f"/apps/?app={app['id']}" in message


def test_a_management_key_cannot_issue_a_key_for_someone_elses_app(db):
    owner, member = _person(db, "ada@example.test"), _person(db, "sam@example.test", role=None)
    app = admin_store.create_app("Desk", kind="personal", owner_user_id=member["id"], access_plan="person", path=db)
    response = _client(db).post(f"/admin/api/apps/{app['id']}/keys", json={}, headers=_bearer(_management_key(db, owner)))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_your_app"


def test_a_read_key_reads_and_cannot_write(db):
    owner = _person(db, "ada@example.test")
    client, key = _client(db), _management_key(db, owner, access="read")
    assert client.get("/admin/api/apps", headers=_bearer(key)).status_code == 200
    response = client.post("/admin/api/apps", json={"name": "Builder", "access_plan": "person"}, headers=_bearer(key))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "read_only_key"


def test_an_ended_key_does_nothing(db):
    owner = _person(db, "ada@example.test")
    client = _client(db)
    expired = user_runtime.mint_management_key(_session(owner), name="old", expires_in_days=1, now=1_000, path=db)
    assert client.get("/admin/api/apps", headers=_bearer(expired["api_key"])).status_code == 401
    revoked = user_runtime.mint_management_key(_session(owner), name="gone", path=db)
    user_runtime.revoke_management_key(_session(owner), revoked["id"], path=db)
    assert client.get("/admin/api/apps", headers=_bearer(revoked["api_key"])).status_code == 401


def test_disabling_a_person_ends_their_keys_and_a_key_left_live_is_still_refused(db):
    member = _person(db, "ben@example.test", role=None)
    client, key = _client(db), _management_key(db, member)
    request = Request({"type": "http", "method": "GET", "path": "/me/api/usage", "headers": []})
    answer = lambda: client.get("/admin/api/apps", headers=_bearer(key)).status_code  # noqa: E731
    assert answer() == 403  # known, but not an owner
    assert user_runtime.session_for_management_key(key, request, path=db).subject == member["id"]
    accounts.change_person(member["id"], "test", disabled=True, path=db)
    assert answer() == 401
    with sqlite3.connect(db) as conn:  # a key the disable did not end
        assert conn.execute("UPDATE credentials SET revoked_at=NULL WHERE subject_id=?", (member["id"],)).rowcount == 1
    assert answer() == 403  # they hold no role
    assert user_runtime.session_for_management_key(key, request, path=db) is None  # and it is not them on /me/api


def test_a_key_stops_when_its_person_loses_the_role(db):
    owner = _person(db, "ada@example.test")
    key = _management_key(db, owner)
    for row in admin_store.list_admin_roles(subject_kind="user", subject_id=owner["id"], path=db):
        admin_store.revoke_admin_role(row["id"], path=db)
    response = _client(db).get("/admin/api/apps", headers=_bearer(key))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "admin_forbidden"


def test_a_management_key_cannot_make_an_admin_key(db):
    owner = _person(db, "ada@example.test")
    response = _client(db).post("/admin/api/admin-keys", json={"name": "more", "role": "owner"},
                                headers=_bearer(_management_key(db, owner)))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "key_cannot_make_keys"


def test_minting_checks_name_access_and_lifetime(db):
    owner, member = _person(db, "ada@example.test"), _person(db, "sam@example.test", role=None)
    for kwargs in ({"name": ""}, {"name": "x", "access": "admin"}, {"name": "x", "expires_in_days": 367},
                   {"name": "x", "expires_in_days": 0}, {"name": "x", "expires_in_days": True}, {"name": "x", "expires_in_days": "90"}):
        with pytest.raises(UserPortalError) as refused:
            user_runtime.mint_management_key(_session(owner), path=db, **kwargs)
        assert refused.value.code == "invalid_management_key"
    # A member with no admin role may make one: on /me/api it acts as them (tests/test_management_key_member_api.py).
    assert user_runtime.mint_management_key(_session(member), name="x", path=db)["access"] == "manage"
    made = user_runtime.mint_management_key(_session(owner), name="x", now=1_000, path=db)
    assert made["expires_at"] == 1_000 + 90 * 86400 and made["access"] == "manage"


def test_a_key_lasts_for_good_only_when_asked_by_name_and_its_end_can_move(db):
    owner, other = _person(db, "ada@example.test"), _person(db, "ana@example.test")
    forever = user_runtime.mint_management_key(_session(owner), name="agent", expires_in_days="never", now=1_000, path=db)
    assert forever["expires_at"] is None
    assert [row["active"] for row in user_runtime.list_management_keys(_session(owner), path=db)] == [True]

    def change(person, key, days, now=2_000):
        return user_runtime.change_management_key_expiry(_session(person), key["id"], expires_in_days=days, now=now, path=db)

    assert change(owner, forever, 30)["expires_at"] == 2_000 + 30 * 86400
    after = change(owner, forever, "never")
    assert after["expires_at"] is None and "api_key" not in after and "hash" not in after
    for days in (None, "", 0, 367, "forever"):  # a missing value is never "no end"
        with pytest.raises(UserPortalError) as refused:
            change(owner, forever, days)
        assert refused.value.code == "invalid_management_key"
    with pytest.raises(UserPortalError) as refused:
        change(other, forever, 30)
    assert refused.value.code == "credential_not_found"
    short = user_runtime.mint_management_key(_session(owner), name="old", expires_in_days=1, now=1_000, path=db)
    user_runtime.revoke_management_key(_session(owner), forever["id"], path=db)
    for ended, now in ((forever, 2_000), (short, 1_000 + 86400)):  # an ended key does not come back
        with pytest.raises(UserPortalError) as refused:
            change(owner, ended, "never", now)
        assert refused.value.code == "management_key_ended"
    changes = [row for row in admin_store.list_audit(path=db) if row["action"] == "credential.management_key.expiry"]
    assert len(changes) == 2


def test_a_person_lists_and_revokes_only_their_own_keys(db):
    owner, other = _person(db, "ada@example.test"), _person(db, "ana@example.test")
    mine = user_runtime.mint_management_key(_session(owner), name="mine", path=db)
    theirs = user_runtime.mint_management_key(_session(other), name="theirs", path=db)
    listed = user_runtime.list_management_keys(_session(owner), path=db)
    assert [(row["id"], row["access"], row["active"]) for row in listed] == [(mine["id"], "manage", True)]
    assert all("api_key" not in row and "hash" not in row for row in listed)
    with pytest.raises(UserPortalError) as refused:
        user_runtime.revoke_management_key(_session(owner), theirs["id"], path=db)
    assert refused.value.code == "credential_not_found"


def test_a_management_key_is_no_model_key(db):
    from gateway.admin_runtime import runtime_identity_for_app_credential_hash

    owner = _person(db, "ada@example.test")
    assert runtime_identity_for_app_credential_hash(hash_api_key(_management_key(db, owner)), path=db) is None


def test_a_person_key_without_management_access_is_refused_not_unlimited(db):
    owner = _person(db, "ada@example.test")
    key = generate_admin_api_key()
    admin_store.create_credential_hash(subject_kind="user", subject_id=owner["id"], hash=hash_api_key(key),
                                       prefix=key[:18], display_name="no access", scopes=[], created_by=owner["id"],
                                       path=db)
    response = _client(db).get("/admin/api/apps", headers=_bearer(key))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_a_management_key"


# Through the real gateway app: the routes, their middleware and the setup page.
from tests.test_signin_who_can_enter import OWNER, gateway, signed_in  # noqa: E402,F401  (gateway is a fixture)


def _gateway_management_key(g, access: str) -> str:
    client, response = signed_in(g, sub="owner", email=OWNER)
    assert response.status_code == 302, response.text
    client.close()
    return _management_key(g.path, g.user(OWNER), access=access)


@pytest.mark.parametrize("access", ["manage", "read"])
def test_a_management_key_cannot_claim_a_browser_session(gateway, access):
    key = _gateway_management_key(gateway, access)
    client = gateway.client()
    response = client.post("/setup/claim", data={"admin_key": key}, follow_redirects=False)
    assert response.status_code == 403
    assert "opx_admin_session" not in response.headers.get("set-cookie", "")
    assert client.get("/admin/api/session").json().get("authenticated") is not True


@pytest.mark.parametrize("host", [None, "h?"], ids=["plain", "odd-host"])
def test_a_read_key_cannot_fetch_an_invite_join_link(gateway, host):
    # An odd Host header empties request.url.path but not the routed path; the refusal must follow the route.
    key = _gateway_management_key(gateway, "read")
    headers = _bearer(key) | ({"Host": host} if host else {})
    response = gateway.client().get("/admin/api/invites/any-link/link", headers=headers)
    # An odd Host is refused before the key is read (gateway/host_header.py); the key check also follows the route.
    expected = (403, "read_only_key") if host is None else (400, "bad_host")
    assert (response.status_code, response.json()["error"]["code"]) == expected


def test_a_management_key_cannot_make_a_key_through_the_persons_own_route(gateway):
    key = _gateway_management_key(gateway, "manage")
    response = gateway.client().post("/me/api/management-keys", json={"name": "more", "access": "manage"},
                                     headers=_bearer(key))
    assert response.status_code in (401, 403), response.text
    assert "api_key" not in response.text


def test_a_management_key_is_refused_as_a_model_key(gateway):
    key = _gateway_management_key(gateway, "manage")
    response = gateway.client().get("/v1/models", headers=_bearer(key))
    assert response.status_code in (401, 403), response.text
