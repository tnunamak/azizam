"""A management key acts as its person on /me/api, with no admin role needed (docs/design/HEADLESS_MANAGEMENT_KEYS.md, slice 2).

Through the real gateway app: a member with no admin role renames their own App, mints and revokes an App
key, and reads their Library and receipts with a bearer key. The same key cannot touch another person's data,
a read key cannot write, an ended key is refused, a key never makes a key or reads a browser session, and a
browser session still needs its action header.
"""

from __future__ import annotations

import pytest

from gateway import admin_store, receipt_store, user_runtime
from tests.test_management_keys import _bearer, _management_key, _person
from gateway.admin_oidc import csrf_token_for_session, decode_session_cookie
from tests.test_signin_who_can_enter import OWNER, SIGNING_KEY, gateway, signed_in  # noqa: F401  (gateway is a fixture)


@pytest.fixture(autouse=True)
def _receipts(gateway):
    receipt_store.init_db(receipt_store.DB_PATH)


def _member_app(g, email="sam@example.test"):
    member = _person(g.path, email, role=None)
    app = admin_store.create_app("Desk", kind="personal", owner_user_id=member["id"], access_plan="person", path=g.path)
    return member, app


def test_a_member_with_no_admin_role_runs_their_own_app_by_key(gateway):
    member, app = _member_app(gateway)
    key = _management_key(gateway.path, member)
    client = gateway.client()

    renamed = client.patch(f"/me/api/apps/{app['id']}", json={"name": "Studio"}, headers=_bearer(key))
    assert renamed.status_code == 200, renamed.text
    assert admin_store.get_app(app["id"], path=gateway.path)["name"] == "Studio"

    made = client.post(f"/me/api/apps/{app['id']}/keys", json={"label": "runtime"}, headers=_bearer(key))
    assert made.status_code in (200, 201), made.text
    credential_id = made.json()["credential"]["id"]
    assert client.patch(f"/me/api/credentials/{credential_id}", json={"display_name": "ci"}, headers=_bearer(key)).status_code == 200
    revoked = client.post(f"/me/api/credentials/{credential_id}/revoke", headers=_bearer(key))
    assert revoked.status_code == 200, revoked.text
    assert admin_store.list_active_credentials(subject_kind="app", app_id=app["id"], path=gateway.path) == []

    for path in ("/me/api/home", "/me/api/media", "/me/api/activity", "/me/api/management-keys"):
        assert client.get(path, headers=_bearer(key)).status_code == 200, path
    missing = client.get("/me/api/receipts/req_does_not_exist", headers=_bearer(key))
    assert missing.status_code == 404
    # The audit names the person and that a key did it is the same row a session leaves: the person is the actor.
    audit = [row for row in admin_store.list_audit(path=gateway.path) if row["target_id"] == app["id"]]
    assert audit and all(row["actor_id"] == member["id"] for row in audit)


def test_a_member_key_never_reaches_another_persons_data(gateway):
    member, _mine = _member_app(gateway)
    other, theirs = _member_app(gateway, "ana@example.test")
    their_key_id = admin_store.create_credential_hash(
        subject_kind="app", subject_id=theirs["id"], hash="h" * 64, prefix="opk_x", display_name="theirs",
        created_by=other["id"], path=gateway.path)["id"]
    key = _management_key(gateway.path, member)
    client = gateway.client()

    for method, path, body in (
        ("PATCH", f"/me/api/apps/{theirs['id']}", {"name": "mine now"}),
        ("DELETE", f"/me/api/apps/{theirs['id']}", None),
        ("POST", f"/me/api/apps/{theirs['id']}/keys", {"label": "x"}),
        ("PATCH", f"/me/api/credentials/{their_key_id}", {"label": "x"}),
        ("POST", f"/me/api/credentials/{their_key_id}/revoke", None),
    ):
        response = client.request(method, path, json=body, headers=_bearer(key))
        assert response.status_code in (403, 404), (method, path, response.status_code)
    assert admin_store.get_app(theirs["id"], path=gateway.path)["name"] == "Desk"
    assert admin_store.list_active_credentials(subject_kind="app", app_id=theirs["id"], path=gateway.path)
    # The member's own list holds only the member's keys.
    listed = client.get("/me/api/management-keys", headers=_bearer(key)).json()
    assert {row["id"] for row in listed["keys"]} == {
        row["id"] for row in user_runtime.list_management_keys(user_runtime.KeySession(
            subject=member["id"], email=member["email"], role="none", issued_at=1, expires_at=2), path=gateway.path)}


def test_a_read_key_reads_and_its_writes_answer_read_only_key(gateway):
    member, app = _member_app(gateway)
    key = _management_key(gateway.path, member, access="read")
    client = gateway.client()
    assert client.get("/me/api/home", headers=_bearer(key)).status_code == 200
    for method, path in (("PATCH", f"/me/api/apps/{app['id']}"), ("POST", f"/me/api/apps/{app['id']}/keys"),
                         ("DELETE", f"/me/api/apps/{app['id']}"), ("POST", "/me/api/apps")):
        response = client.request(method, path, json={"name": "x"}, headers=_bearer(key))
        assert (response.status_code, response.json()["error"]["code"]) == (403, "read_only_key"), (method, path)
    assert admin_store.get_app(app["id"], path=gateway.path)["name"] == "Desk"


def test_an_ended_key_is_refused(gateway):
    member, app = _member_app(gateway)
    expired = user_runtime.mint_management_key(
        user_runtime.KeySession(subject=member["id"], email=member["email"], role="none", issued_at=1, expires_at=2),
        name="old", expires_in_days=1, now=1_000, path=gateway.path)
    client = gateway.client()
    assert client.get("/me/api/home", headers=_bearer(expired["api_key"])).status_code == 401
    assert client.patch(f"/me/api/apps/{app['id']}", json={"name": "x"}, headers=_bearer(expired["api_key"])).status_code == 401


def test_a_disabled_person_s_key_is_refused(gateway):
    from gateway import accounts

    member, _app = _member_app(gateway)
    key = _management_key(gateway.path, member)
    accounts.change_person(member["id"], "test", disabled=True, path=gateway.path)
    assert gateway.client().get("/me/api/home", headers=_bearer(key)).status_code == 401


def test_a_key_cannot_make_a_key_or_read_a_browser_session(gateway):
    member, _app = _member_app(gateway)
    key = _management_key(gateway.path, member)
    client = gateway.client()
    made = client.post("/me/api/management-keys", json={"name": "more"}, headers=_bearer(key))
    assert (made.status_code, made.json()["error"]["code"]) == (403, "key_cannot_make_keys")
    assert "api_key" not in made.text
    own = client.get("/me/api/management-keys", headers=_bearer(key)).json()["keys"][0]
    longer = client.patch(f"/me/api/management-keys/{own['id']}", json={"expires_in_days": "never"}, headers=_bearer(key))
    assert (longer.status_code, longer.json()["error"]["code"]) == (403, "key_cannot_make_keys")
    assert client.get("/me/api/management-keys", headers=_bearer(key)).json()["keys"][0]["expires_at"] == own["expires_at"]
    tried = client.post("/me/api/try-key", json={}, headers=_bearer(key))
    assert tried.status_code == 401
    session = client.get("/me/api/session", headers=_bearer(key))
    assert session.status_code == 200 and session.json()["authenticated"] is False
    ended = client.get("/me/api/session/end-token", headers=_bearer(key))
    assert ended.status_code in (200, 401) and ended.json().get("csrf_token", "") == ""
    assert client.post("/logout", headers=_bearer(key), follow_redirects=False).status_code in (401, 403)


def test_a_member_key_has_no_admin_reach_and_is_no_model_key(gateway):
    member, _app = _member_app(gateway)
    key = _management_key(gateway.path, member)
    client = gateway.client()
    denied = client.get("/admin/api/apps", headers=_bearer(key))
    assert (denied.status_code, denied.json()["error"]["code"]) == (403, "admin_forbidden")
    assert client.post("/admin/api/admin-keys", json={"name": "x", "role": "owner"}, headers=_bearer(key)).status_code == 403
    assert client.get("/v1/models", headers=_bearer(key)).status_code in (401, 403)


def test_a_session_request_still_needs_its_action_header(gateway):
    client, response = signed_in(gateway, sub="owner", email=OWNER)
    assert response.status_code == 302, response.text
    owner = gateway.user(OWNER)
    app = admin_store.create_app("Desk", kind="personal", owner_user_id=owner["id"], access_plan="person", path=gateway.path)
    refused = client.patch(f"/me/api/apps/{app['id']}", json={"name": "Studio"})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] in {"user_action_header_required", "member_origin_forbidden"}
    # A key sent along with the cookie never replaces the cookie's checks.
    key = _management_key(gateway.path, owner)
    mixed = client.patch(f"/me/api/apps/{app['id']}", json={"name": "Studio"}, headers=_bearer(key))
    assert mixed.status_code == 403
    assert admin_store.get_app(app["id"], path=gateway.path)["name"] == "Desk"


@pytest.mark.parametrize("access", ["manage", "read"])
def test_an_owners_key_works_on_both_planes(gateway, access):
    client, response = signed_in(gateway, sub="owner", email=OWNER)
    assert response.status_code == 302
    key = _management_key(gateway.path, gateway.user(OWNER), access=access)
    assert gateway.client().get("/me/api/home", headers=_bearer(key)).status_code == 200
    assert gateway.client().get("/admin/api/apps", headers=_bearer(key)).status_code == 200


def test_a_key_that_renames_an_app_is_named_in_the_audit_and_a_browser_session_is_not(gateway):
    member, app = _member_app(gateway)
    key = _management_key(gateway.path, member)
    client = gateway.client()
    assert client.patch(f"/me/api/apps/{app['id']}", json={"name": "Studio"}, headers=_bearer(key)).status_code == 200
    rows = [r for r in admin_store.list_audit(path=gateway.path) if r["target_id"] == app["id"] and r["action"] == "app.self_rename"]
    assert len(rows) == 1
    credential = next(c for c in admin_store.list_active_credentials(subject_kind="user", path=gateway.path)
                      if c["subject_id"] == member["id"])
    person = member.get("display_name") or member.get("email")
    assert rows[0]["actor_label"] == f"{person} \u00b7 key build agent"
    assert rows[0]["metadata"]["credential_id"] == credential["id"]
    # A browser session renames the same App: its row has no key label and no credential id.
    browser, signed = signed_in(gateway, sub="owner", email=OWNER)
    assert signed.status_code == 302
    owner = gateway.user(OWNER)
    mine = admin_store.create_app("Desk", kind="personal", owner_user_id=owner["id"], access_plan="person", path=gateway.path)
    session = decode_session_cookie(browser.cookies.get("opx_admin_session"),
                                    signing_key=SIGNING_KEY)
    done = browser.patch(f"/me/api/apps/{mine['id']}", json={"name": "Studio"},
                         headers={"x-azizam-user-action": "1", "x-azizam-csrf": csrf_token_for_session(session, signing_key=SIGNING_KEY)})
    assert done.status_code == 200, done.text
    row = next(r for r in admin_store.list_audit(path=gateway.path) if r["target_id"] == mine["id"] and r["action"] == "app.self_rename")
    assert row["actor_label"] is None and "credential_id" not in (row["metadata"] or {})


def test_using_a_management_key_sets_its_last_used_time(gateway):
    member, _app = _member_app(gateway)
    key = _management_key(gateway.path, member)
    client = gateway.client()
    before = client.get("/me/api/management-keys", headers=_bearer(key)).json()["keys"][0]
    assert client.get("/me/api/home", headers=_bearer(key)).status_code == 200
    after = client.get("/me/api/management-keys", headers=_bearer(key)).json()["keys"][0]
    assert after["last_used_at"] is not None
