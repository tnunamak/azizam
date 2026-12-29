"""A live spoken call on a connected plan: who may open one, what is sent, what comes back, and how the sign-in moves here."""
import asyncio
import base64
import json

import httpx
import pytest

from gateway import subscription_kinds, subscription_oauth, subscription_store
from gateway.connections.moved_sign_in import MovedSignIn
from gateway.protocols import live_calls
from gateway.provider_connections import SubscriptionError
from tests.support import access as acc
from tests.support.fake_upstream.scripted import ScriptedUpstream

KIND = subscription_kinds.load_kinds()["chatgpt-voice"]
CONNECTION = "chatgpt-voice-owner"
CALLS = "/backend-api/codex/realtime/calls"
NOW = 1_000_000.0
OFFER, ANSWER = "v=0\r\noffer", "v=0\r\nanswer"
SESSION = {"model": "gpt-live-1.1", "instructions": "Be kind.", "delegation": {"type": "client"},
           "audio": {"output": {"voice": "sol"}}, "input": [{"type": "message"}]}


def access_token(name="one", ends=NOW + 864_000):
    claims = {"exp": ends, "sub": "acct", "https://api.openai.com/auth": {"chatgpt_account_id": "workspace-1"}}
    return f"{name}.{base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')}.sig"


def record(**changes):
    return {"client_id": KIND.oauth["client_id"], "access_token": access_token(), "refresh_token": "refresh-1", **changes}


class Request:
    class url:
        path = live_calls.PATH

    def __init__(self, body):
        self.raw = body if isinstance(body, bytes) else json.dumps(body).encode()

    async def stream(self):
        yield self.raw


@pytest.fixture
def plan(tmp_path):
    from gateway import receipt_store

    receipt_store.init_db()
    upstream = ScriptedUpstream()
    store = subscription_store.SubscriptionStore(lambda: tmp_path / "subscriptions.db", clock=lambda: NOW)
    service = subscription_oauth.SubscriptionService(store, {KIND.id: KIND}, http=upstream.client,
                                                     mechanisms={KIND.mechanism: MovedSignIn()}, clock=lambda: NOW)
    upstream.routes[("POST", CALLS)] = lambda request: httpx.Response(
        201, text=ANSWER, headers={"location": "/v1/realtime/calls/rtc_123", "x-codex-primary-used-percent": "12",
                                   "x-codex-primary-window-minutes": "300"})
    return service, upstream


def connect(service):
    return asyncio.run(service.import_record("owner_1", KIND.id, record(), session=None))


def ask(service, body=None, *, person=(CONNECTION,), app=(CONNECTION,)):
    plans = [acc.plan_for(name, connections=list(held)) for name, held in (("plan_person", person), ("plan_app", app))]
    identity = acc.identity(acc.access(*plans))
    response = asyncio.run(live_calls.open_call(
        Request(body if body is not None else {"session": SESSION, "transport": {"type": "webrtc", "sdp": OFFER}}), identity, service))
    return response, json.loads(response.body)


def test_a_call_is_opened_with_the_plan_and_answered_in_the_public_shape(plan):
    service, upstream = plan
    view = connect(service)
    assert view["status"] == "connected" and view["opens"] == "calls" and "models" not in view and "refresh-1" not in json.dumps(view)
    response, body = ask(service)
    assert response.status_code == 200 and "x-azizam-dropped-params" not in response.headers
    assert body == {"session": {"id": "rtc_123", "model": "gpt-live-1.1-codex"},
                    "transport": {"type": "webrtc", "sdp": ANSWER}, "protocol": "frameless_bidi"}
    [sent] = [call for call in upstream.calls if call.url.path == CALLS]
    assert dict(sent.url.params) == {"intent": "quicksilver", "architecture": "avas"}
    assert sent.headers["authorization"] == f"Bearer {access_token()}" and sent.headers["chatgpt-account-id"] == "workspace-1"
    assert sent.headers["user-agent"] == "Azizam" and sent.headers["originator"] == "azizam"
    assert sent.headers["session-id"] == sent.headers["thread-id"] == sent.headers["x-session-id"]
    assert "x-openai-internal-codex-residency" not in sent.headers
    assert json.loads(sent.content) == {"sdp": OFFER, "session": {
        "model": "gpt-live-1.1-codex", "instructions": "Be kind.", "delegation": {"type": "client"},
        "audio": {"output": {"voice": "sol"}}, "initial_items": [{"type": "message"}]}}
    assert service.store.connection(KIND.id)["usage"]["windows"][0]["used_percent"] == 12


def test_the_call_is_on_the_receipt_and_counted_for_the_plan(plan):
    from gateway import receipt_store

    service, _ = plan
    connect(service)
    response, _ = ask(service)
    kept = receipt_store.get(response.headers["x-azizam-request-id"], audience="internal")
    [attempt] = kept["metadata"]["route_attempts"]
    assert kept["status"] == "succeeded" and attempt["outcome"] == "committed" and attempt["connection_id"] == CONNECTION
    text = json.dumps(kept)
    assert OFFER not in text and ANSWER not in text and "Be kind." not in text and access_token() not in text


def test_a_voice_the_plan_does_not_have_is_left_out_and_said(plan):
    service, upstream = plan
    connect(service)
    session = {**SESSION, "audio": {"output": {"voice": "cedar"}}, "tools": []}
    response, _ = ask(service, {"session": session, "transport": {"type": "webrtc", "sdp": OFFER}})
    assert response.headers["x-azizam-dropped-params"] == "session.tools,session.audio"
    assert "audio" not in json.loads(upstream.calls[-1].content)["session"]


@pytest.mark.parametrize("person, app, side", [((), (), "person"), ((), (CONNECTION,), "person"), ((CONNECTION,), (), "app")])
def test_both_access_plans_must_hold_the_connection(plan, person, app, side):
    service, upstream = plan
    connect(service)
    response, body = ask(service, person=person, app=app)
    assert response.status_code == 403 and body["error"]["code"] == "not_in_access_plan"
    assert body["error"]["details"]["side"] == side
    assert not [call for call in upstream.calls if call.url.path == CALLS]


def test_without_a_connection_it_says_so(plan):
    service, _ = plan
    response, body = ask(service)
    assert response.status_code == 503 and body["error"]["code"] == "live_calls_not_connected"
    connect(service)
    asyncio.run(service.disconnect(KIND.id, session=None))
    response, body = ask(service)
    assert response.status_code == 503 and body["error"]["code"] == "plan_not_connected"


@pytest.mark.parametrize("body, status, param", [
    (b"{", 400, None), ([], 400, "session"), ({"session": {}}, 400, "transport.type"),
    ({"session": {}, "transport": {"type": "webrtc", "sdp": "hello"}}, 400, "transport.sdp"),
    (b'{"session": {"instructions": "\\ud800"}, "transport": {"type": "webrtc", "sdp": "v=0"}}', 400, None),
    (b'{"session": {"input": [NaN]}, "transport": {"type": "webrtc", "sdp": "v=0"}}', 400, None),
    (b" " * (live_calls.MAX_BODY_BYTES + 1), 413, None)])
def test_a_request_it_cannot_read_is_refused_before_the_plan_is_asked(plan, body, status, param):
    service, upstream = plan
    connect(service)
    response, answer = ask(service, body)
    assert response.status_code == status and answer["error"].get("param") == param
    assert not [call for call in upstream.calls if call.url.path == CALLS]


def test_a_field_with_an_odd_name_never_costs_the_caller_the_answer(plan):
    service, upstream = plan
    connect(service)
    upstream.routes[("POST", CALLS)] = lambda request: httpx.Response(201, text=ANSWER)
    odd = {"голос": 1, "a\r\nx: y": 1, "b" * 900: 1, **{f"f{n:02}": 1 for n in range(30)}}
    response, body = ask(service, {"session": odd, "transport": {"type": "webrtc", "sdp": "v=0"}})
    assert response.status_code == 200 and body["transport"]["sdp"] == ANSWER
    assert response.headers["x-azizam-dropped-params"] == ",".join(f"session.f{n:02}" for n in range(20))


def test_the_plans_own_notice_reaches_the_person_and_nothing_else_does(plan):
    service, upstream = plan
    connect(service)
    notice = "Voice is unavailable until usage resets in 6 hours."
    refused = {"voice_limit_message": {"description_markdown": notice + "\n"}, "internal": "secret detail"}
    upstream.routes[("POST", CALLS)] = lambda request: httpx.Response(429, json=refused)
    response, body = ask(service)
    assert response.status_code == 429 and body["error"]["code"] == "plan_usage_limit_exceeded"
    assert body["error"]["message"] == body["voice_limit_message"]["description_markdown"] == notice
    assert "secret detail" not in json.dumps(body)
    for odd in (b"oops", b"[]", b'{"voice_limit_message": {"description_markdown": 5}}'):
        upstream.routes[("POST", CALLS)] = lambda request, odd=odd: httpx.Response(500, content=odd)
        response, body = ask(service)
        assert response.status_code == 502 and set(body) == {"error"}
    upstream.routes[("POST", CALLS)] = lambda request: httpx.Response(200, text="<html>")
    assert ask(service)[0].status_code == 502


def test_a_refused_token_is_renewed_once_by_the_gateway(plan):
    service, upstream = plan
    connect(service)
    fresh = access_token("two")
    upstream.routes[("POST", "/oauth/token")] = lambda request: httpx.Response(
        200, json={"access_token": fresh, "refresh_token": "refresh-2"})
    upstream.routes[("POST", CALLS)] = lambda request: (
        httpx.Response(201, text=ANSWER) if request.headers["authorization"] == f"Bearer {fresh}" else httpx.Response(401))
    response, _ = ask(service)
    assert response.status_code == 200
    [renewal] = [call for call in upstream.calls if call.url.path == "/oauth/token"]
    form = dict(httpx.QueryParams(renewal.content.decode()))
    assert form == {"grant_type": "refresh_token", "client_id": KIND.oauth["client_id"], "refresh_token": "refresh-1"}
    kept = service.store.load_tokens(KIND.id, origin=KIND.upstream_origin)
    # The answer named no lifetime: the end comes from the token itself, so it is not renewed every hour.
    assert kept["refresh_token"] == "refresh-2" and kept["expires_at"] == NOW + 864_000


def test_the_sign_in_is_moved_here_and_never_made_here(plan):
    service, _ = plan
    assert asyncio.run(service.status()) == []
    with pytest.raises(SubscriptionError, match="moved here once"):
        asyncio.run(service.start("owner_1", KIND.id, session=None))
    for wrong in (record(client_id="other"), record(refresh_token=""), record(access_token=5)):
        with pytest.raises(SubscriptionError, match="not a usable sign-in record"):
            asyncio.run(service.import_record("owner_1", KIND.id, wrong, session=None))
    connect(service)
    assert [row["kind"] for row in asyncio.run(service.status())] == [KIND.id]
    with pytest.raises(SubscriptionError, match="already connected"):
        connect(service)
    asyncio.run(service.disconnect(KIND.id, session=None))
    assert asyncio.run(service.status()) == []


def test_a_chat_request_never_reaches_a_connection_that_opens_calls():
    from gateway.provider_protocols import REQUEST_PROTOCOLS, RequestError

    with pytest.raises(RequestError, match="only opens live calls"):
        REQUEST_PROTOCOLS[KIND.protocol].check_request("chat", {}, KIND, "any")
