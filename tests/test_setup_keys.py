"""A setup key sets up new apps and nothing else (gateway/management_keys.py, docs/design/HEADLESS_MANAGEMENT_KEYS.md).

It is a management key with ``apps`` access. It makes service Apps and the access plans for them, and manages only
what it made. Each test here is one way an agent, or a thief, that holds such a key could try to get more.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from gateway import accounts, admin_store, management_keys, receipt_store, signed_names, user_runtime
from gateway.admin_api import AdminAuthError
from gateway.runtime_auth import hash_api_key
from gateway.user_runtime import UserPortalError
from tests.support.access import plan_document, store_plan
from tests.support.fake_upstream import fake_upstreams, scenario_from_data  # noqa: F401  (a fixture)
from tests.support.gateway import register_litellm
from tests.test_headless_access import _registered_routes
from tests.test_management_keys import _bearer, _management_key, _person, _session
from tests.test_signin_who_can_enter import OWNER, gateway, signed_in  # noqa: F401  (gateway is a fixture)

MODELS = ("garage-chat", "other-chat")
# What the owner's own access plan allows in these tests: enough to pass on, and a limit on each thing.
OWN_PLAN = {"caps": ("chat", "image"), "paid": ["openai"], "load": False, "usd_per_day": "5", "categories": ["general"]}


def _plan(name: str = "Notes plan", **changes) -> dict:
    return plan_document(name, **{"caps": ("chat",), "load": False, "usd_per_day": "1", "categories": [], **changes})


class World:
    """The owner, a setup key of theirs, and things that the key did not make."""

    def __init__(self, g) -> None:
        self.g, self.path = g, g.path
        browser, response = signed_in(g, sub="owner", email=OWNER)
        assert response.status_code == 302, response.text
        browser.close()
        self.owner = g.user(OWNER)
        self.own_plan = store_plan("The owner's plan", path=self.path, **OWN_PLAN)
        accounts.change_person(self.owner["id"], "test", plan_id=self.own_plan["id"], path=self.path)
        minted = user_runtime.mint_management_key(_session(self.owner), name="setup agent", access="apps", path=self.path)
        self.key, self.key_id = minted["api_key"], minted["id"]
        self.client = g.client()
        by_hand = {"owner_user_id": self.owner["id"], "path": self.path}
        self.foreign_plan = store_plan("Kitchen plan", path=self.path, caps=("chat",))["id"]
        self.foreign_app = admin_store.create_app("Kitchen", kind="service", access_plan=self.foreign_plan, **by_hand)["id"]
        self.personal_app = admin_store.create_app("My laptop", kind="personal", access_plan="person", **by_hand)["id"]
        self.foreign_key = admin_store.create_credential_hash(
            subject_kind="app", subject_id=self.foreign_app, app_id=self.foreign_app, hash=hash_api_key("opk_kitchen"),
            prefix="opk_kitchen", created_by=self.owner["id"], path=self.path)["id"]
        self.foreign_address = admin_store.add_trusted_address(
            self.foreign_app, "192.0.2.0/24", created_by=self.owner["id"], max_entries=5, path=self.path)["id"]

    def call(self, method: str, path: str, body=None, *, key: str | None = None):
        return self.client.request(method, path, json=body, headers=_bearer(key or self.key), follow_redirects=False)

    def ok(self, method: str, path: str, body=None) -> dict:
        response = self.call(method, path, body)
        assert response.status_code in (200, 201), response.text
        return response.json()

    def make_plan(self, name: str = "Notes plan", **changes) -> str:
        return self.ok("POST", "/admin/api/access-plans", _plan(name, **changes))["access_plan"]["id"]

    def make_app(self, plan_id: str, name: str = "Notes") -> str:
        return self.ok("POST", "/admin/api/apps", {"name": name, "kind": "service", "access_plan": plan_id})["app"]["id"]

    def make_key(self, app_id: str) -> dict:
        return self.ok("POST", f"/admin/api/apps/{app_id}/keys", {"label": "runtime"})["credential"]

    def state(self) -> dict:
        return {table: self.g.rows(f"SELECT * FROM {table} ORDER BY 1") for table in
                ("apps", "access_plans", "app_trusted_addresses", "setup_key_objects", "admin_role_assignments")} | {
            "credentials": self.g.rows("SELECT id, app_id, revoked_at FROM credentials ORDER BY id")}


@pytest.fixture
def world(gateway):
    receipt_store.init_db(receipt_store.DB_PATH)
    return World(gateway)


def _refusal(response) -> tuple[int, str | None]:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        error = None
    return response.status_code, error.get("code") if isinstance(error, dict) else None


# -- start to end -----------------------------------------------------------------------------------

def test_an_agent_sets_up_an_app_from_plan_to_first_answer_and_the_app_outlives_the_key(world, fake_upstreams, monkeypatch):
    """The calls docs/ops/HEADLESS_ACCESS.md tells an agent to make, in that order, with a stand-in engine."""
    engine = fake_upstreams.asgi(scenario_from_data({
        "protocol": "openai-compatible", "name": "setup-key", "provenance": {"source": "hand-written", "reference": "item 113"},
        "exchanges": [
            {"id": "models", "repeat": True, "required": False, "match": {"method": "GET", "path": "/v1/models"},
             "response": {"status": 200, "json": {"object": "list", "data": [{"id": m, "object": "model"} for m in MODELS]}}},
            {"id": "chat", "repeat": True, "match": {"method": "POST", "path": "/v1/chat/completions"},
             "response": {"status": 200, "json": {
                 "id": "chatcmpl-setup", "object": "chat.completion", "created": 1767225600, "model": MODELS[0],
                 "choices": [{"index": 0, "message": {"role": "assistant", "content": "It works."}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}}}]}), host="litellm.fk.test")
    register_litellm(monkeypatch, world.path, engine.base_url)
    monkeypatch.setattr(world.g.proxy, "currently_loaded_model", lambda *a, **k: f"/models/{MODELS[0]}")  # it runs already

    # The plan is the guide's own example, so the guide cannot drift from what the gateway accepts.
    guide = (Path(__file__).parents[1] / "docs/ops/HEADLESS_ACCESS.md").read_text()
    example = re.search(r"/admin/api/access-plans\" --data '(\{.*?\n\})'", guide, re.DOTALL).group(1)
    plan = json.loads(example.replace("MODEL_NAME", MODELS[0]))
    plan_id = world.ok("POST", "/admin/api/access-plans", plan)["access_plan"]["id"]
    app_id = world.make_app(plan_id)
    made = world.make_key(app_id)
    app_key = made["api_key"]

    def chat(model):
        return world.call("POST", "/v1/chat/completions", {"model": model, "messages": [{"role": "user", "content": "Hi"}]},
                          key=app_key)

    listed = world.call("GET", "/v1/models", key=app_key)
    assert listed.status_code == 200, listed.text
    names = {row["id"] for row in listed.json()["data"]}
    assert MODELS[0] in names and MODELS[1] not in names
    answer = chat(MODELS[0])
    assert answer.status_code == 200, answer.text
    assert answer.json()["choices"][0]["message"]["content"] == "It works."
    assert _refusal(chat(MODELS[1])) == (403, "not_in_access_plan")

    # The rest of what the key may manage on its own App.
    address = world.ok("POST", f"/admin/api/apps/{app_id}/trusted-addresses", {"address": "198.51.100.7"})["trusted_address"]
    assert [row["id"] for row in world.ok("GET", f"/admin/api/apps/{app_id}/trusted-addresses")["trusted_addresses"]] == [address["id"]]
    world.ok("DELETE", f"/admin/api/apps/{app_id}/trusted-addresses/{address['id']}")
    spare = world.make_key(app_id)
    world.ok("DELETE", f"/admin/api/credentials/{spare['id']}")
    assert world.call("GET", "/v1/models", key=spare["api_key"]).status_code == 401
    world.ok("PUT", f"/admin/api/access-plans/{plan_id}", _plan(models=[MODELS[0]], usd_per_day="2"))
    second = world.make_plan("Second plan", models=[MODELS[0]])
    assert world.ok("PATCH", f"/admin/api/apps/{app_id}", {"access_plan": second})["app"]["access_plan"] == second
    assert chat(MODELS[0]).status_code == 200

    # The history names the key, so the owner can see what it did.
    labels = {row["actor_label"] for row in admin_store.list_audit(path=world.path)
              if row["action"] in {"app.create", "access_plan.create", "credential.create"}}
    assert len(labels) == 1 and labels.pop().endswith("· key setup agent")

    # Revoking the key ends its power at once and leaves the App working.
    user_runtime.revoke_management_key(_session(world.owner), world.key_id, path=world.path)
    assert world.call("GET", "/admin/api/apps").status_code == 401
    assert world.call("POST", f"/admin/api/apps/{app_id}/keys", {}).status_code == 401
    assert chat(MODELS[0]).status_code == 200


# -- every route refuses by default -----------------------------------------------------------------

def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "probe-id", re.sub(r"\{(?:reservation_id|event_id)\}", "1", path))


def _walk(world, monkeypatch, routes, key: str, *, like: tuple[dict, ...]) -> list[tuple]:
    """Call each route with the key. It must never get a person from it, and must refuse it as a setup key, or answer
    as it answers a caller who sends one of the headers in ``like``. Answers what went wrong."""
    let_through = []
    real = management_keys.authorize

    def watched(credential, request, *, path):
        answer = real(credential, request, path=path)
        let_through.append(request.method)
        return answer

    monkeypatch.setattr(management_keys, "authorize", watched)
    client = TestClient(world.g.proxy.app, base_url="https://ai.example", client=("127.0.0.1", 50000),
                        raise_server_exceptions=False)
    problems = []
    try:
        for method, path in routes:
            let_through.clear()
            send = lambda headers: client.request(  # noqa: E731
                method, _concrete(path), json=None if method == "GET" else {}, headers=headers, follow_redirects=False)
            answer = send(_bearer(key))
            client.cookies.clear()
            status, code = _refusal(answer)
            refused = status in (401, 403) and code in {"setup_key_only", "key_cannot_make_keys"}
            if let_through or status >= 500 or not (refused or (status, code) in [_refusal(send(other)) for other in like]):
                problems.append((method, path, status, code, "acted as its person" if let_through else ""))
            client.cookies.clear()
    finally:
        client.close()
        monkeypatch.setattr(management_keys, "authorize", real)
    return problems


def test_every_route_of_the_gateway_refuses_a_setup_key_unless_it_is_listed(world, monkeypatch):
    # Mounted routes and WebSockets too; a mount it cannot look into fails it.
    registered = [(method, path) for method, path, _handler in _registered_routes(world.g.proxy.app.routes)]
    routes = [route for route in registered if route[0] not in {"HEAD", "OPTIONS", "WEBSOCKET"}]
    assert len(routes) > 250, "the route walk found too few routes"
    assert management_keys.SETUP_KEY_ROUTES <= set(routes), "the list names a route that does not exist"
    before = world.state()
    unlisted = [route for route in routes if route not in management_keys.SETUP_KEY_ROUTES]
    problems = _walk(world, monkeypatch, unlisted, world.key, like=({}, _bearer("opk_no_such_key")))
    assert not problems, "\n".join(map(str, problems))
    sockets = [path for method, path in registered if method == "WEBSOCKET"]
    assert sockets
    for path in sockets:
        with pytest.raises(WebSocketDenialResponse) as denied:
            with world.client.websocket_connect(path, headers=_bearer(world.key)):
                pytest.fail(f"{path} opened a session for a setup key")
        assert denied.value.status_code in (401, 403), path
    assert world.state() == before


def test_a_route_added_later_is_refused_until_someone_lists_it(world, monkeypatch):
    app = world.g.proxy.app

    def person_route(request: Request):
        return {"person": world.g.proxy._require_user_session(request).subject}

    def owner_route(request: Request):  # as every admin router does it (gateway/admin_api.py::_guard)
        try:
            return {"roles": sorted(world.g.proxy.ADMIN_AUTH(request).roles)}
        except AdminAuthError as refused:
            return JSONResponse({"error": {"code": refused.code}}, status_code=refused.status_code)

    added = [APIRoute("/me/api/added-later", person_route), APIRoute("/admin/api/apps/{app_id}/added-later", owner_route)]
    monkeypatch.setattr(app.router, "routes", [*added, *app.router.routes])
    manage = _management_key(world.path, world.owner)
    for path in ("/me/api/added-later", f"/admin/api/apps/{world.foreign_app}/added-later"):
        assert world.call("GET", path, key=manage).status_code == 200  # the route works, for a key that may use it
        assert _refusal(world.call("GET", path)) == (403, "setup_key_only")


def test_each_listed_route_checks_the_object_in_its_address(world):
    """A listed route that names an App, a plan or a key answers for things the key did not make as for things that
    do not exist, and changes nothing."""
    checked = {"app_id", "plan_id", "credential_id"}
    foreign = {
        "app_id": (world.foreign_app, world.personal_app), "plan_id": (world.foreign_plan, world.own_plan["id"]),
        "credential_id": (world.foreign_key, world.key_id),
    }
    bodies = {"PUT": _plan("Taken over"), "PATCH": {"access_plan": "person"}, "POST": {"address": "198.51.100.9"}}
    before, seen = world.state(), 0
    for method, path in sorted(management_keys.SETUP_KEY_ROUTES):
        names = set(re.findall(r"\{(\w+)\}", path))
        # An entry is looked up inside its App, which is checked; any other name needs a check of its own.
        assert names <= checked | {"entry_id"} and (not names or names & checked), (method, path)
        for name in names & checked:
            as_missing = None
            for value in ("no-such-id", *foreign[name]):
                answer = world.call(method, path.replace(f"{{{name}}}", value).replace("{entry_id}", world.foreign_address),
                                    bodies.get(method))
                told = answer.text.replace(value, "ID")
                as_missing = as_missing or told
                assert answer.status_code == 404 and told == as_missing, (method, path, answer.text)
                seen += 1
    assert seen >= 24
    assert world.state() == before


def test_listings_hold_only_what_the_key_made_and_name_nobody(world):
    assert world.ok("GET", "/admin/api/apps") == {"apps": []}
    assert world.ok("GET", "/admin/api/access-plans") == {"access_plans": []}
    assert world.ok("GET", "/admin/api/credentials") == {"credentials": []}
    plan_id = world.make_plan()
    app_id = world.make_app(plan_id)
    key_id = world.make_key(app_id)["id"]
    answers = {name: world.call("GET", f"/admin/api/{name}") for name in ("apps", "access-plans", "credentials")}
    assert [row["id"] for row in answers["apps"].json()["apps"]] == [app_id]
    assert [row["id"] for row in answers["access-plans"].json()["access_plans"]] == [plan_id]
    assert [row["id"] for row in answers["credentials"].json()["credentials"]] == [key_id]
    single = world.call("GET", f"/admin/api/access-plans/{plan_id}")
    for answer in (*answers.values(), single):
        for private in (OWNER, world.owner["display_name"] or OWNER, "Kitchen", "The owner's plan"):
            assert private not in answer.text
    # Another setup key of the same person sees none of it.
    other = _management_key(world.path, world.owner, access="apps")
    assert world.call("GET", "/admin/api/apps", key=other).json() == {"apps": []}
    assert _refusal(world.call("PATCH", f"/admin/api/apps/{app_id}", {"access_plan": plan_id}, key=other)) == (404, "app_not_found")


# -- no more power ----------------------------------------------------------------------------------

def test_only_the_owner_can_make_a_setup_key(world):
    for role in (None, "admin"):
        person = _person(world.path, f"{role}@example.test", role=role)
        with pytest.raises(UserPortalError) as refused:
            user_runtime.mint_management_key(_session(person), name="x", access="apps", path=world.path)
        assert (refused.value.status_code, refused.value.code) == (403, "owner_required")


def test_a_setup_key_makes_no_other_management_key(world):
    before = world.state()
    for path, body in (("/me/api/management-keys", {"name": "more", "access": "manage"}),
                       ("/me/api/management-keys", {"name": "more", "access": "apps"}),
                       ("/admin/api/admin-keys", {"name": "more", "role": "owner"})):
        answer = world.call("POST", path, body)
        assert answer.status_code == 403 and "api_key" not in answer.text, answer.text
    claimed = world.client.post("/setup/claim", data={"admin_key": world.key}, follow_redirects=False)
    assert claimed.status_code == 403 and "set-cookie" not in claimed.headers
    assert world.state() == before


def test_scopes_asked_for_on_an_app_key_give_no_management_access(world, monkeypatch):
    app_id = world.make_app(world.make_plan())

    def app_key(*scopes):
        body = {"label": "x", "scopes": list(scopes)}
        return world.ok("POST", f"/admin/api/apps/{app_id}/keys", body)["credential"]["api_key"]

    levels = management_keys.ACCESS_LEVELS
    plain, everything = world.make_key(app_id)["api_key"], app_key(*levels, "owner", "admin")
    each = {level: app_key(level) for level in levels}
    before = world.state()
    for level, key in each.items():
        for method, path, body in (("GET", "/admin/api/apps", None), ("GET", "/admin/api/credentials", None),
                                   ("GET", "/me/api/management-keys", None), ("POST", "/admin/api/access-plans", _plan("Mine")),
                                   ("POST", f"/admin/api/apps/{app_id}/keys", {}), ("POST", "/admin/api/admin-keys", {"name": "x"}),
                                   ("POST", "/me/api/management-keys", {"name": "x", "access": "manage"})):
            assert world.call(method, path, body, key=key).status_code in (401, 403), (level, method, path)
    # On every route of both planes it is answered as a key of the same App that asked for no scopes.
    planes = [(method, path) for method, path, _handler in _registered_routes(world.g.proxy.app.routes)
              if path.startswith(("/admin/api", "/me/api")) and method not in {"HEAD", "OPTIONS"}]
    assert management_keys.SETUP_KEY_ROUTES <= set(planes)
    problems = _walk(world, monkeypatch, planes, everything, like=(_bearer(plain),))
    assert not problems, "\n".join(map(str, problems))
    assert world.state() == before


def test_a_setup_key_manages_every_key_and_address_of_an_app_in_its_reach(world):
    """Also those the owner added by hand, as the guide says; adding one does not take the App from the key."""
    app_id = world.make_app(world.make_plan())
    by_hand = admin_store.create_credential_hash(
        subject_kind="app", subject_id=app_id, app_id=app_id, hash=hash_api_key("opk_by_hand"), prefix="opk_by_hand",
        created_by=world.owner["id"], path=world.path)["id"]
    entry = admin_store.add_trusted_address(
        app_id, "198.51.100.7", created_by=world.owner["id"], max_entries=5, path=world.path)["id"]
    assert [row["id"] for row in world.ok("GET", "/admin/api/credentials")["credentials"]] == [by_hand]
    world.ok("DELETE", f"/admin/api/credentials/{by_hand}")
    world.ok("DELETE", f"/admin/api/apps/{app_id}/trusted-addresses/{entry}")
    assert admin_store.get_credential(by_hand, path=world.path)["revoked_at"] is not None
    assert admin_store.list_trusted_addresses(app_id, path=world.path) == []
    world.make_key(app_id)


def test_a_setup_key_is_no_model_key(world):
    for path in ("/v1/models", "/gateway/v1/capabilities"):
        assert world.call("GET", path).status_code in (401, 403)


WIDER = {
    "can_use": {"caps": ("chat", "video")}, "paid_providers": {"paid": ["anthropic"]}, "connections": {"connections": ["conn-x"]},
    "provider_fallback": {"fallback": True}, "caps": {"usd_per_day": "6"}, "can_load_models": {"load": True},
    "receipt_detail": {"receipts": "full"}, "media_metadata": {"metadata": "full"}, "categories": {"categories": ["general", "mature"]},
    "direct_engine_access": {"engines": ["garage"], "operations": ["GET /health"]},
}


def test_a_plan_wider_than_the_persons_own_is_refused_field_by_field(world):
    assert set(WIDER) == set(plan_document()) - {"name"}, "a new field of an access plan needs a row here"
    mine = world.make_plan()
    before = world.state()
    wider = [(field, _plan("Wide", **change)) for field, change in WIDER.items()]
    wider += [("can_use", {**_plan("Wide"), "can_use": "all"}), ("caps", _plan("Wide", usd_per_day=None)),
              ("categories", _plan("Wide", categories="all"))]
    for field, document in wider:
        for method, path in (("POST", "/admin/api/access-plans"), ("PUT", f"/admin/api/access-plans/{mine}")):
            answer = world.call(method, path, document)
            assert _refusal(answer) == (403, "wider_than_your_plan"), (field, method, answer.text)
            assert field in answer.json()["error"]["message"], answer.text
    assert world.state() == before
    # The widest it may give is its person's plan itself.
    world.make_plan("As wide", **OWN_PLAN)


def test_direct_engine_access_is_refused_even_when_the_person_has_it(world):
    direct = {"engines": ["garage"], "operations": ["GET /health"]}
    plan = store_plan("Direct", path=world.path, **OWN_PLAN, **direct)
    accounts.change_person(world.owner["id"], "test", plan_id=plan["id"], path=world.path)
    assert _refusal(world.call("POST", "/admin/api/access-plans", _plan(**direct))) == (403, "wider_than_your_plan")


def test_a_person_with_no_plan_gives_none(world):
    accounts.change_person(world.owner["id"], "test", plan_id=None, path=world.path)
    assert _refusal(world.call("POST", "/admin/api/access-plans", _plan())) == (403, "wider_than_your_plan")


def test_an_app_is_a_service_app_of_the_keys_person_on_a_plan_the_key_made(world):
    member = _person(world.path, "sam@example.test", role=None)
    plan_id = world.make_plan()
    before = world.state()
    base = {"name": "Notes", "kind": "service", "access_plan": plan_id}
    for change in ({"kind": "personal"}, {"owner_user_id": member["id"]}, {"access_plan": "person"},
                   {"access_plan": world.own_plan["id"]}, {"access_plan": world.foreign_plan}):
        answer = world.call("POST", "/admin/api/apps", {**base, **change})
        assert answer.status_code in (400, 403, 404), (change, answer.text)
    assert world.state() == before


def test_changing_an_app_changes_its_plan_and_nothing_else(world):
    member = _person(world.path, "sam@example.test", role=None)
    plan_id = world.make_plan()
    app_id = world.make_app(plan_id)
    before = world.state()
    for body in ({}, {"name": "Other"}, {"owner_user_id": member["id"]}, {"request_history": {"keep": True}},
                 {"access_plan": plan_id, "owner_user_id": member["id"]}, {"access_plan": plan_id, "name": "Other"}):
        assert _refusal(world.call("PATCH", f"/admin/api/apps/{app_id}", body)) == (403, "setup_key_only"), body
    for plan in ("person", world.own_plan["id"], world.foreign_plan):
        assert _refusal(world.call("PATCH", f"/admin/api/apps/{app_id}", {"access_plan": plan})) == (404, "access_plan_not_found")
    assert world.state() == before


def test_an_address_that_another_app_trusts_cannot_be_taken(world):
    app_id = world.make_app(world.make_plan())
    path = f"/admin/api/apps/{app_id}/trusted-addresses"
    for address in ("192.0.2.0/24", "192.0.2.7"):  # the same range, and a narrower one, which would win
        assert _refusal(world.call("POST", path, {"address": address})) == (409, "address_in_use")
    world.ok("POST", path, {"address": "198.51.100.0/24"})
    world.ok("POST", path, {"address": "198.51.100.7"})  # narrower than its own App's range


# -- a person has the last word ---------------------------------------------------------------------

@pytest.mark.parametrize("holder", ["person", "invite", "sign-in rule", "setting", "another app", "app handed over"])
def test_a_plan_that_something_else_uses_now_cannot_be_changed(world, holder):
    plan_id = world.make_plan()
    app_id = world.make_app(plan_id)
    path = f"/admin/api/access-plans/{plan_id}"
    world.ok("PUT", path, _plan(usd_per_day="2"))
    member = _person(world.path, "sam@example.test", role=None)
    if holder == "person":
        accounts.change_person(member["id"], "test", plan_id=plan_id, path=world.path)
    elif holder == "invite":
        accounts.create_link("invite", world.owner["id"], path=world.path, plan_id=plan_id, email="new@example.test")
    elif holder == "sign-in rule":
        with accounts.connection(world.path) as conn:
            conn.execute("INSERT INTO signin_rule_plans(user_id, plan_id, set_at) VALUES (?, ?, 1)", (member["id"], plan_id))
            conn.commit()
    elif holder == "setting":
        world.g.set_rules([{"id": "domain", "field": "domain", "values": ["example.test"], "admit": True, "admin": False,
                            "plan": plan_id}])
    elif holder == "another app":
        admin_store.create_app("By hand", kind="service", owner_user_id=world.owner["id"], access_plan=plan_id, path=world.path)
    else:
        _hand_over(world, app_id)
    before = world.state()
    assert _refusal(world.call("PUT", path, _plan(usd_per_day="3"))) == (409, "access_plan_shared")
    assert world.state() == before


def _move_app(world, app_id):
    admin_store.update_app(app_id, access_plan=world.own_plan["id"], path=world.path)


def _move_app_and_back(world, app_id):
    plan_id = admin_store.get_app(app_id, path=world.path)["access_plan"]
    _move_app(world, app_id)
    admin_store.update_app(app_id, access_plan=plan_id, path=world.path)


def _rename_app(world, app_id):
    admin_store.update_app(app_id, name="Renamed by hand", path=world.path)


def _turn_app_off_and_on(world, app_id):
    admin_store.disable_app(app_id, path=world.path)
    admin_store.enable_app(app_id, path=world.path)


def _turn_signed_names_on(world, app_id):
    signed_names.turn_on(app_id, next(iter(signed_names.programs())), created_by=world.owner["id"], path=world.path)


def _widen_plan(world, app_id):
    plan_id = admin_store.get_app(app_id, path=world.path)["access_plan"]
    admin_store.update_access_plan(plan_id, _plan("Widened by hand", usd_per_day="4"), path=world.path)


def _widen_plan_past_the_store(world, app_id):
    """A writer that knows nothing of setup keys, as adding a connection to a person's plan is one."""
    with accounts.connection(world.path) as conn:
        conn.execute("UPDATE access_plans SET plan_json = json_set(plan_json, '$.connections', json('[\"conn-x\"]')) "
                     "WHERE id = (SELECT access_plan FROM apps WHERE id = ?)", (app_id,))
        conn.commit()


def _hand_over(world, app_id):
    with accounts.connection(world.path) as conn:
        member = conn.execute("SELECT id FROM users WHERE id != ?", (world.owner["id"],)).fetchone()[0]
    admin_store.reassign_service_app(app_id, member, path=world.path)


APP_CHANGES = [_move_app, _move_app_and_back, _rename_app, _turn_app_off_and_on, _turn_signed_names_on, _hand_over]
PLAN_CHANGES = [_widen_plan, _widen_plan_past_the_store]


@pytest.mark.parametrize("change", APP_CHANGES + PLAN_CHANGES)
def test_an_app_leaves_the_key_when_a_person_changes_it_or_its_plan(world, change):
    """A new key or address gives what the App's plan gives, so the key may add none once a person chose that."""
    _person(world.path, "sam@example.test", role=None)
    plan_id, fresh = world.make_plan(), world.make_plan("Fresh")
    app_id = world.make_app(plan_id)
    app = f"/admin/api/apps/{app_id}"
    # What the key changes itself stays its own.
    world.ok("PUT", f"/admin/api/access-plans/{plan_id}", _plan(usd_per_day="0.5"))
    world.ok("PATCH", app, {"access_plan": fresh})
    world.ok("PATCH", app, {"access_plan": plan_id})
    credential_id = world.make_key(app_id)["id"]
    entry = world.ok("POST", f"{app}/trusted-addresses", {"address": "198.51.100.7"})["trusted_address"]["id"]

    change(world, app_id)
    before = world.state()
    for method, path, body in (("POST", f"{app}/keys", {"label": "late"}),
                               ("POST", f"{app}/trusted-addresses", {"address": "198.51.100.8"}),
                               ("GET", f"{app}/trusted-addresses", None),
                               ("DELETE", f"{app}/trusted-addresses/{entry}", None),
                               ("PATCH", app, {"access_plan": fresh})):
        assert _refusal(world.call(method, path, body)) == (404, "app_not_found"), (method, path)
    assert _refusal(world.call("DELETE", f"/admin/api/credentials/{credential_id}")) == (404, "credential_not_found")
    assert world.ok("GET", "/admin/api/apps") == {"apps": []}
    assert world.ok("GET", "/admin/api/credentials") == {"credentials": []}
    if change in PLAN_CHANGES:
        assert _refusal(world.call("PUT", f"/admin/api/access-plans/{plan_id}", _plan())) == (404, "access_plan_not_found")
        # Nor does a new App get what the person put in the plan.
        late = {"name": "Late", "kind": "service", "access_plan": plan_id}
        assert _refusal(world.call("POST", "/admin/api/apps", late)) == (404, "access_plan_not_found")
    assert world.state() == before


# -- between the check and the write ----------------------------------------------------------------

def _end_key(world, app_id):
    user_runtime.revoke_management_key(_session(world.owner), world.key_id, path=world.path)


def _expire_key(world, app_id):
    with accounts.connection(world.path) as conn:
        conn.execute("UPDATE credentials SET expires_at = ? WHERE id = ?", (int(time.time()) - 1, world.key_id))
        conn.commit()


def _disable_person(world, app_id):
    with accounts.connection(world.path) as conn:
        conn.execute("UPDATE account_access SET disabled_at = 1 WHERE user_id = ?", (world.owner["id"],))
        conn.commit()


def _demote_person(world, app_id):
    for row in admin_store.list_admin_roles(subject_kind="user", subject_id=world.owner["id"], path=world.path):
        admin_store.revoke_admin_role(row["id"], path=world.path)


@contextmanager
def _restored(world):
    """Put the database back afterwards, so that each case starts from the same one."""
    with closing(sqlite3.connect(":memory:")) as copy, closing(sqlite3.connect(world.path)) as live:
        live.backup(copy)
        yield
        copy.backup(live)


@pytest.mark.parametrize("now", ["admin", "member"])
def test_a_key_reads_nothing_once_its_person_is_no_longer_the_owner(world, now):
    plan_id = world.make_plan()
    app_id = world.make_app(plan_id)
    ids = {"plan_id": plan_id, "app_id": app_id}
    reads = [path.format(**ids) for method, path in sorted(management_keys.SETUP_KEY_ROUTES) if method == "GET"]
    assert len(reads) == 5
    for path in reads:
        world.ok("GET", path)
    _demote_person(world, app_id)
    if now == "admin":
        admin_store.assign_admin_role(role="admin", subject_kind="user", subject_id=world.owner["id"], path=world.path)
    for path in reads:
        assert _refusal(world.call("GET", path)) == (401, "management_key_ended"), path


KEY_CHANGES = [_end_key, _expire_key, _disable_person, _demote_person]


@pytest.mark.parametrize("change", KEY_CHANGES + APP_CHANGES + PLAN_CHANGES)
def test_a_write_checks_the_key_again_in_its_own_transaction(world, monkeypatch, change):
    """The request passed every check, and then the key, its person, the App or its plan changed before the write."""
    _person(world.path, "sam@example.test", role=None)
    plan_id = world.make_plan()
    second = world.make_plan("Second plan")
    app_id = world.make_app(plan_id)
    credential_id = world.make_key(app_id)["id"]
    entry = world.ok("POST", f"/admin/api/apps/{app_id}/trusted-addresses", {"address": "198.51.100.7"})["trusted_address"]["id"]
    app = f"/admin/api/apps/{app_id}"
    on_the_app = {
        ("PATCH", "/admin/api/apps/{app_id}"): (app, {"access_plan": second}),
        ("POST", "/admin/api/apps/{app_id}/keys"): (f"{app}/keys", {"label": "late"}),
        ("POST", "/admin/api/apps/{app_id}/trusted-addresses"): (f"{app}/trusted-addresses", {"address": "198.51.100.8"}),
        ("DELETE", "/admin/api/apps/{app_id}/trusted-addresses/{entry_id}"): (f"{app}/trusted-addresses/{entry}", None),
        ("DELETE", "/admin/api/credentials/{credential_id}"): (f"/admin/api/credentials/{credential_id}", None),
    }
    anywhere = {
        ("POST", "/admin/api/access-plans"): ("/admin/api/access-plans", _plan("Late plan")),
        ("PUT", "/admin/api/access-plans/{plan_id}"): (f"/admin/api/access-plans/{plan_id}", _plan(usd_per_day="0.5")),
        ("POST", "/admin/api/apps"): ("/admin/api/apps", {"name": "Late", "kind": "service", "access_plan": plan_id}),
    }
    writes = {route for route in management_keys.SETUP_KEY_ROUTES if route[0] != "GET"}
    assert set(on_the_app) | set(anywhere) == writes, "a new write of a setup key needs a row here"

    real, after = management_keys.authorize, {}

    def then_changed(credential, request, *, path):
        answer = real(credential, request, path=path)
        change(world, app_id)
        after["state"] = world.state()
        return answer

    monkeypatch.setattr(management_keys, "authorize", then_changed)
    cases = on_the_app if change in APP_CHANGES else {**on_the_app, **anywhere}
    if change in PLAN_CHANGES:  # a plan of its own that nobody changed is still the key's to make
        del cases[("POST", "/admin/api/access-plans")]
    for route, (path, body) in cases.items():
        with _restored(world):
            answer = world.call(route[0], path, body)
            if change is _hand_over:  # an App key and an address are also the accountable person's alone (not_your_app)
                assert answer.status_code in (403, 404), (route, answer.text)
            elif change not in KEY_CHANGES:
                assert answer.status_code == 404, (route, answer.text)
            else:
                assert _refusal(answer) == (401, "management_key_ended"), (route, answer.text)
            assert world.state() == after["state"], route
