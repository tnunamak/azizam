"""A shared app says who made something (docs/design/SIGNED_NAMES.md): whose name counts, and what it is used for."""
from __future__ import annotations

import base64
import json
import threading
import time

import pytest
from authlib.jose import JsonWebToken
from starlette.datastructures import Headers
from starlette.requests import Request

import proxy
from gateway import admin_store, me_media, prompt_memory, receipt_store, signed_names
from tests.support.access import service_app
from tests.test_prompt_memory_identity_r2 import _library, _person_for, _png, hh  # noqa: F401 - the household fixture

HEADER = "X-OpenWebUI-User-Jwt"
SECRET_SETTING = "FORWARD_USER_INFO_HEADER_JWT_SECRET"


def _token(secret: str, *, algorithm: str = "HS256", **changes) -> str:
    now = int(time.time())
    claims = {"sub": "u1", "email": "robin@x.test", "name": "Robin", "role": "user", "iss": "open-webui",
              "iat": now, "exp": now + 300, **changes}
    claims = {key: value for key, value in claims.items() if value is not None}
    return JsonWebToken([algorithm]).encode({"alg": algorithm}, claims, secret).decode()


@pytest.fixture
def chat(hh):  # noqa: F811
    """A shared chat app that the owner lets name people, with its key and its new secret."""
    app = service_app("Chat", path=hh.admin)
    hh.app = app["id"]
    hh.key = hh.store.create_credential(app_id=app["id"], data={}, actor=_person_for(hh.admin, app["id"]))["api_key"]
    answer = hh.store.set_signed_names(app_id=app["id"], program="open_webui", actor=hh.owner_ctx)
    hh.secret = answer["settings"][SECRET_SETTING]
    return hh


def _named(hh, *tokens: str, app: str | None = None, header: str = HEADER):  # noqa: F811
    raw = [(header.lower().encode(), token.encode()) for token in tokens]
    return signed_names.person_named(app or hh.app, Headers(raw=raw), path=hh.admin)


def test_a_good_name_is_the_person_with_that_email(chat):
    assert _named(chat, _token(chat.secret)) == chat.robin["id"]
    assert _named(chat, _token(chat.secret, email=" Robin@X.test ")) == chat.robin["id"]


@pytest.mark.parametrize("changes", [
    {"email": "stranger@x.test"}, {"email": None}, {"email": ""}, {"email": ["robin@x.test"]},
    {"iss": "another-program"}, {"iss": None},
    {"exp": None}, {"iat": None}, {"exp": "9999999999"}, {"exp": float("inf")},
    # A time is counted from the moment the case runs: a long run collects the cases many minutes earlier.
    lambda now: {"iat": now - 1000, "exp": now - 700},  # ended
    lambda now: {"iat": now + 600, "exp": now + 900},  # not yet made
    lambda now: {"exp": now + 100_000},  # lives longer than the program's row allows
    lambda now: {"nbf": now + 600},
])
def test_a_wrong_claim_names_nobody(chat, changes):
    claims = changes(int(time.time())) if callable(changes) else changes
    assert _named(chat, _token(chat.secret, **claims)) is None


def test_a_wrong_signature_or_form_names_nobody(chat):
    good = _token(chat.secret)
    head, body, _ = good.split(".")
    unsigned = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    assert _named(chat, _token("another-secret-of-some-length-000000")) is None
    assert _named(chat, _token(chat.secret, algorithm="HS512")) is None
    assert _named(chat, f"{unsigned}.{body}.") is None
    assert _named(chat, f"{head}.{body}.") is None
    assert _named(chat, "not a token") is None
    assert _named(chat, good, good) is None  # two names are no name
    assert _named(chat, _token(chat.secret, pad="x" * 5000)) is None
    assert _named(chat, "robin@x.test", header="X-OpenWebUI-User-Email") is None


def test_only_the_app_the_owner_chose_can_name_people(chat):
    other = service_app("Radio", path=chat.admin)
    assert _named(chat, _token(chat.secret), app=other["id"]) is None
    chat.store.set_signed_names(app_id=other["id"], program="open_webui", actor=chat.owner_ctx)
    assert _named(chat, _token(chat.secret), app=other["id"]) is None  # each app has its own secret


def test_a_person_who_cannot_come_in_or_shares_an_email_is_not_named(chat):
    token = _token(chat.secret)
    with admin_store._conn(chat.admin) as conn:
        conn.execute("UPDATE account_access SET disabled_at = 1 WHERE user_id = ?", (chat.robin["id"],))
        conn.commit()
    assert _named(chat, token) is None
    with admin_store._conn(chat.admin) as conn:
        conn.execute("UPDATE account_access SET disabled_at = NULL WHERE user_id = ?", (chat.robin["id"],))
        conn.commit()
    assert _named(chat, token) == chat.robin["id"]
    admin_store.upsert_oidc_user("another-issuer", "robin2", email="ROBIN@x.test", path=chat.admin)
    assert _named(chat, token) is None


def test_a_new_secret_ends_the_old_one_and_off_ends_both(chat):
    old = _token(chat.secret)
    again = chat.store.set_signed_names(app_id=chat.app, program="open_webui", actor=chat.owner_ctx)
    assert _named(chat, old) is None
    new = _token(again["settings"][SECRET_SETTING])
    assert _named(chat, new) == chat.robin["id"]
    answer = chat.store.set_signed_names(app_id=chat.app, program=None, actor=chat.owner_ctx)
    assert answer["program"] is None and answer["settings"] == {}
    assert _named(chat, new) is None


def test_two_changes_at_once_leave_one_answer_that_works(chat, monkeypatch):
    """The setting and its secret are two writes. A second change waits for the first, so the last answer is the good one."""
    first_is_halfway, second_started, answers = threading.Event(), threading.Event(), {}
    real = signed_names.secret_store.put_provider_secret

    def slow(*args, **kwargs):
        real(*args, **kwargs)
        if not first_is_halfway.is_set():
            first_is_halfway.set()
            second_started.wait(5)
            time.sleep(0.2)  # time for the second change to get in between, if it could

    monkeypatch.setattr(signed_names.secret_store, "put_provider_secret", slow)

    def change(name):
        answers[name] = signed_names.turn_on(chat.app, "open_webui", created_by=None, path=chat.admin)[SECRET_SETTING]
        order.append(name)

    order: list[str] = []
    first = threading.Thread(target=change, args=("first",))
    first.start()
    assert first_is_halfway.wait(5)
    second = threading.Thread(target=change, args=("second",))
    second.start()
    second_started.set()
    first.join(10), second.join(10)
    assert order == ["first", "second"]
    assert _named(chat, _token(answers["second"])) == chat.robin["id"] and _named(chat, _token(answers["first"])) is None


def test_only_the_owner_sets_it_and_only_on_a_service_app(chat):
    admin = _person_for(chat.admin, chat.robin_app["id"])
    helper = type(admin)(subject=chat.robin["id"], actor_id=chat.robin["id"], actor_kind="user", roles=frozenset({"admin"}))
    with pytest.raises(PermissionError):
        chat.store.set_signed_names(app_id=chat.app, program="open_webui", actor=helper)
    with pytest.raises(ValueError):
        chat.store.set_signed_names(app_id=chat.robin_app["id"], program="open_webui", actor=chat.owner_ctx)
    with pytest.raises(ValueError):
        chat.store.set_signed_names(app_id=chat.app, program="unknown", actor=chat.owner_ctx)
    assert chat.store.set_signed_names(app_id="app_missing", program="open_webui", actor=chat.owner_ctx) is None
    # The secret is in the answer that made it and nowhere else: not in the app, the reads or the activity record.
    seen = [admin_store.get_app(chat.app, path=chat.admin), chat.store.signed_names(app_id=chat.app),
            admin_store.list_audit(path=chat.admin)]
    assert chat.secret not in json.dumps(seen, default=str)


def _request(key: str, *headers: tuple[str, str]) -> Request:
    raw = [(b"authorization", f"Bearer {key}".encode()), *((name.lower().encode(), value.encode()) for name, value in headers)]
    return Request({"type": "http", "method": "POST", "path": "/v1/images/generations", "query_string": b"",
                    "headers": raw, "client": ("127.0.0.1", 1), "server": ("x", 80), "scheme": "http", "state": {}})


def _make(auth, prompt: str = "a fox in the snow"):
    delivery = proxy._begin_media_delivery(auth)
    try:
        assert proxy._note_media_metadata_body({"prompt": prompt}) is None
        return delivery, proxy.store_asset_bytes(_png(), kind="img", suffix=".png", owner_key_hash=proxy._asset_owner_key(auth))
    finally:
        proxy.media_delivery._CONTEXT.set(None)


def _ids(hh, person) -> set[str]:  # noqa: F811
    return {item["asset_id"] for item in _library(hh, me_media._member_media_scope(person["id"], hh.admin))}


def test_what_a_named_person_makes_is_in_their_library_and_no_one_elses(chat):
    auth = proxy.authenticate_request(_request(chat.key, (HEADER, _token(chat.secret))), "/v1/images/generations")
    delivery, asset_id = _make(auth)
    assert asset_id in _ids(chat, chat.robin)
    assert asset_id not in _ids(chat, chat.owner)
    # The app still reads the file it made, and with no name too.
    assert proxy._asset_access_allowed(asset_id, auth)
    plain = proxy.authenticate_request(_request(chat.key), "/v1/images/generations")
    assert proxy._asset_access_allowed(asset_id, plain)
    # The name is the maker of the file and nothing else: no person for the request, and no words kept.
    assert auth.identity.person_id is None and proxy._auth_person_id(auth) is None
    assert delivery.prompt_decision.keep is False and delivery.prompt_decision.person_id is None
    assert prompt_memory.get_person_prompts(chat.robin["id"]) == {}
    assert "a fox in the snow" not in json.dumps(_library(chat, me_media._member_media_scope(chat.robin["id"], chat.admin)), default=str)


@pytest.mark.parametrize("through_the_shared_app", [True, False])
def test_the_person_gets_the_file_and_not_the_apps_receipt(chat, through_the_shared_app):
    """The receipt is the app's: a number the person cannot open would only show them an error."""
    from tests.test_prompt_memory_identity_r2 import _robin_key
    headers = [(HEADER, _token(chat.secret))] if through_the_shared_app else []
    auth = proxy.authenticate_request(
        _request(chat.key if through_the_shared_app else _robin_key(chat), *headers), "/v1/images/generations")
    _, asset_id = _make(auth)
    proxy._write_asset_metadata(asset_id, {**proxy._read_asset_metadata(asset_id), "origin": {"request_id": "req_1"}})
    receipt_store.record({"request_id": "req_1", "app_id": auth.identity.app_id, "maker_person_id": auth.identity.person_id, "finished_at_ms": 1_797_972_448_627,
                          "owner_key_hash": proxy._asset_owner_key(auth)}, path=chat.receipts)
    [item] = _library(chat, me_media._member_media_scope(chat.robin["id"], chat.admin))
    number = None if through_the_shared_app else "req_1"
    assert (item["asset_id"], item["request_id"], item["provenance"]["request_id"]) == (asset_id, number, number)
    assert item["source"]["app_id"] == auth.identity.app_id
    assert item["created_at"] == 1_797_972_448, "a file with no date sinks to the end of the Library"


@pytest.mark.parametrize("header", [None, (HEADER, "nonsense"), ("X-OpenWebUI-User-Email", "robin@x.test")])
def test_without_a_good_name_the_request_runs_and_no_library_gets_the_file(chat, header):
    auth = proxy.authenticate_request(_request(chat.key, *([header] if header else [])), "/v1/images/generations")
    assert isinstance(auth, proxy.AuthContext) and auth.identity.named_person_id is None
    _, asset_id = _make(auth)
    assert asset_id not in _ids(chat, chat.robin) | _ids(chat, chat.owner)


def test_a_persons_own_key_cannot_make_something_as_someone_else(chat):
    from tests.test_prompt_memory_identity_r2 import _robin_key
    token = _token(chat.secret, email="owner@x.test")
    auth = proxy.authenticate_request(_request(_robin_key(chat), (HEADER, token)), "/v1/images/generations")
    assert auth.identity.person_id == chat.robin["id"] and auth.identity.named_person_id is None


def test_a_job_that_runs_later_keeps_the_name_only_for_a_service_app(chat):
    from gateway.runtime_auth import hash_api_key
    from tests.test_prompt_memory_identity_r2 import _robin_key
    stored = {"key_hash": hash_api_key(chat.key), "app_id": chat.app, "named_person_id": chat.robin["id"]}
    later = proxy._auth_context_from_image_job_payload({"auth": stored})
    assert later.identity.named_person_id == chat.robin["id"] and later.identity.person_id is None
    own = {"key_hash": hash_api_key(_robin_key(chat)), "app_id": chat.robin_app["id"], "named_person_id": chat.owner["id"]}
    assert proxy._auth_context_from_image_job_payload({"auth": own}).identity.named_person_id is None


def test_the_token_never_reaches_an_engine_or_the_request_history():
    from gateway.outbound_request import BACKEND_HEADER_ALLOWLIST
    from gateway.request_history import allowed_request_headers
    assert not signed_names.header_names() & BACKEND_HEADER_ALLOWLIST
    assert allowed_request_headers({HEADER: "a token"}) == {}
