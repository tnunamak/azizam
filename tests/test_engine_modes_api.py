"""Modes through the real gateway: the owner's API, and one engine's work before, during and after a mode."""
from __future__ import annotations

import json
import time

import pytest

import proxy
from gateway import engine_modes, receipt_store
from tests.support.fake_upstream import fake_upstreams  # noqa: F401 - fixture
from tests.support.stems_engine import app_and_key, headers, separate, song_in_library, start_engine, submit, wait
from tests.test_owner_engine_chain_smell import owner, smell_engine  # noqa: F401 - fixtures
from tests.test_signin_who_can_enter import csrf_for, gateway, owner_and_admin  # noqa: F401 - gateway is a fixture

URL = "/admin/api/engine-modes"
TRAINING = {"name": "Reserved for training", "engines": ["smell-box"], "reason": "The card is reserved for training"}


@pytest.fixture
def rig(owner, gateway, fake_upstreams, monkeypatch):  # noqa: F811 - fixtures
    monkeypatch.setattr(engine_modes, "BUSY_S", 0.02)
    receipt_store.init_db()  # the gateway does this at its start, which this client skips; Status reads the file
    client, _, owner_id, plan_id = owner
    app_id, key = app_and_key(client, owner_id, plan_id)
    return client, gateway, start_engine(client, fake_upstreams), app_id, key


def send(client, method, path="", body=None, *, status=200, **extra):
    response = client.request(method, URL + path, json=body, headers={**csrf_for(client), **extra})
    assert response.status_code == status, response.text
    return response.json()


def error(client, method, path="", body=None, *, status, **extra):
    return send(client, method, path, body, status=status, **extra)["error"]["code"]


def test_the_owner_makes_changes_and_deletes_a_mode(rig):
    client, *_ = rig
    assert client.get(URL).json() | {"revision": ""} == {"modes": [], "running": None, "revision": ""}
    made = send(client, "POST", body=TRAINING, status=201)
    assert made["modes"] == [{"id": "reserved-for-training", **TRAINING}] and made["running"] is None
    again = send(client, "POST", body=TRAINING, status=201)
    assert [mode["id"] for mode in again["modes"]] == ["reserved-for-training", "reserved-for-training-2"]
    changed = send(client, "PUT", "/reserved-for-training-2", {**TRAINING, "name": "Games night", "reason": ""})
    assert {mode["id"]: mode["name"] for mode in changed["modes"]} == {
        "reserved-for-training": "Reserved for training", "reserved-for-training-2": "Games night"}
    left = send(client, "DELETE", "/reserved-for-training-2")
    assert [mode["id"] for mode in left["modes"]] == ["reserved-for-training"]


@pytest.mark.parametrize("body,code", [
    ({**TRAINING, "name": " "}, "invalid_request"), ({**TRAINING, "engines": []}, "invalid_request"),
    ({**TRAINING, "engines": ["nothing-here"]}, "unknown_engine"), ({**TRAINING, "reason": "x" * 201}, "invalid_request"),
    ({**TRAINING, "until": 5}, "invalid_request"), ([], "invalid_request")])
def test_a_mode_that_makes_no_sense_is_refused(rig, body, code):
    assert error(rig[0], "POST", body=body, status=400) == code


def test_a_change_made_from_an_old_view_is_refused(rig):
    client, *_ = rig
    old = client.get(URL).json()["revision"]
    send(client, "POST", body=TRAINING, status=201, **{"If-Match": old})
    assert error(client, "POST", body=TRAINING, status=412, **{"If-Match": old}) == "settings_conflict"


def test_the_end_time_is_a_reminder_unless_the_owner_asks_for_more(rig):
    client, *_ = rig
    send(client, "POST", body=TRAINING, status=201)
    assert error(client, "POST", "/reserved-for-training/start", {"ends_at": 5}, status=400) == "invalid_request"
    ends_at = int(time.time()) + 3600
    on = send(client, "POST", "/reserved-for-training/start", {"ends_at": ends_at})["running"]
    assert on["ends_at"] == ends_at
    # Pressing it again changes the reminder and does not start the mode over.
    same = send(client, "POST", "/reserved-for-training/start")["running"]
    assert same["run_id"] == on["run_id"]
    assert (same["started_at"], same["ends_at"], same["switch_back"]) == (on["started_at"], None, False)
    for wrong in ({"switch_back": True}, {"ends_at": ends_at, "switch_back": 1}, {"ends_at": None, "switch_back": True}):
        assert error(client, "POST", "/reserved-for-training/start", wrong, status=400) == "invalid_request"
    itself = send(client, "POST", "/reserved-for-training/start", {"ends_at": ends_at, "switch_back": True})["running"]
    assert (itself["started_at"], itself["switch_back"]) == (on["started_at"], True)
    # A reminder again: the earlier wish is not kept without being said.
    assert send(client, "POST", "/reserved-for-training/start", {"ends_at": ends_at})["running"]["switch_back"] is False


def test_only_the_owner_changes_modes(rig, gateway):  # noqa: F811 - fixture
    client, *_ = rig
    send(client, "POST", body=TRAINING, status=201)
    with gateway.client() as stranger:
        assert stranger.get(URL).status_code in (401, 403)
        assert stranger.post(URL + "/normal", json={}).status_code in (401, 403)


def test_a_mode_that_runs_cannot_be_deleted(rig):
    client, *_ = rig
    send(client, "POST", body=TRAINING, status=201)
    send(client, "POST", "/reserved-for-training/start")
    assert error(client, "DELETE", "/reserved-for-training", status=409) == "mode_running"
    assert error(client, "POST", "/no-such-mode/start", status=404) == "mode_not_found"


def _models(public, key):
    return {row["id"]: row for row in public.get("/v1/models", headers=headers(key)).json()["data"]}


def test_only_an_automatic_end_is_promised_to_callers(rig):
    client, gateway, _, app_id, key = rig
    song = song_in_library(app_id)
    send(client, "POST", body=TRAINING, status=201)
    ends_at = int(time.time()) + 7200
    with gateway.client() as public:
        for switch_back in (True, False):
            on = send(client, "POST", "/reserved-for-training/start", {"ends_at": ends_at, "switch_back": switch_back})["running"]
            assert on["ends_at"] == ends_at
            refused = submit(public, key, separate(song))
            assert refused.status_code == 503
            message = refused.json()["error"]
            listed = _models(public, key)["stems-a"]["azizam_availability"]
            assert message["message"] == listed["message"] == on["sentence"]
            assert TRAINING["reason"] in message["message"]
            if switch_back:
                assert message["resumes_at"] == listed["resumes_at"]
                assert refused.headers["retry-after"] == "3600"
            else:
                assert "resumes_at" not in message and "resumes_at" not in listed
                assert message["message"].endswith("No end time is set.")
                assert refused.headers["retry-after"] == "30"


def test_the_engine_takes_no_new_work_finishes_what_it_does_and_works_again_afterwards(rig):
    client, gateway, engine, app_id, key = rig  # noqa: F811 - fixture
    song = song_in_library(app_id)
    send(client, "POST", body=TRAINING, status=201)
    with gateway.client() as public:
        engine.state = "working"
        running = submit(public, key, separate(song))
        assert running.status_code == 202, running.text
        _until(lambda: engine.submits)

        on = send(client, "POST", "/reserved-for-training/start")["running"]
        assert " been paused since " in on["sentence"]
        assert on["sentence"].endswith(": The card is reserved for training. No end time is set.")
        assert [row["state"] for row in on["engines"]] == ["finishing"]

        refused = submit(public, key, separate(song))
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["message"] == on["sentence"]
        assert int(refused.headers["retry-after"]) > 0
        listed = _models(public, key)["stems-a"]["azizam_availability"]
        assert (listed["state"], listed["message"]) == ("unavailable", on["sentence"])
        _until(lambda: _engine(client).get("work") == 1, lambda: (_engine(client), proxy._work_on("smell-box"), proxy.MODE_KEEPER._run_id))

        engine.state = "ready"
        assert wait(public, key, running.json())["status"] == "succeeded"
        assert len(engine.submits) == 1
        _until(lambda: _engine(client)["state"] == "not_managed")

        assert send(client, "POST", "/normal")["running"] is None
        assert "message" not in _models(public, key)["stems-a"].get("azizam_availability", {})
        after = submit(public, key, separate(song))
        assert after.status_code == 202, after.text
        assert wait(public, key, after.json())["status"] == "succeeded"


def test_the_engine_works_again_at_the_end_time_without_a_press(rig):
    client, gateway, _engine_box, app_id, key = rig  # noqa: F811 - fixture
    song = song_in_library(app_id)
    send(client, "POST", body=TRAINING, status=201)
    with gateway.client() as public:  # the mode is followed while the gateway runs
        send(client, "POST", "/reserved-for-training/start", {"ends_at": int(time.time()) + 3, "switch_back": True})
        assert submit(public, key, separate(song)).status_code == 503
        _until(lambda: client.get(URL).json()["running"] is None)
        assert "message" not in _models(public, key)["stems-a"].get("azizam_availability", {})
        after = submit(public, key, separate(song))
        assert after.status_code == 202, after.text


def test_an_engine_that_cannot_be_stopped_gives_its_memory_back_while_the_mode_keeps_it_off(rig):
    client, gateway, engine, *_ = rig
    registry = client.get("/admin/api/operator/service-registry")
    document = registry.json()["service_registry"]
    config = document["services"]["smell-box"]["config"]
    config["resources"] = {"gpu": {"devices": [0]}}
    config["protocol_operations"] = {"unload_all": {"method": "POST", "path": "/v1/unload"}}
    document["services"]["smell-box"]["residency"] = {"unload": {"op": "unload_all", "args": {}, "verify": "none"}}
    saved = client.put("/admin/api/operator/service-registry", json=document,
                       headers={**csrf_for(client), "If-Match": registry.headers["etag"]})
    assert saved.status_code == 200, saved.text
    send(client, "POST", body=TRAINING, status=201)
    with gateway.client():  # the mode is followed while the gateway runs
        send(client, "POST", "/reserved-for-training/start")
        _until(lambda: _engine(client)["state"] == "not_managed")
    assert (_engine(client)["memory"], engine.unloads) == ("given_back", 1)


def test_status_shows_the_same_sentence(rig):
    client, *_ = rig
    send(client, "POST", body=TRAINING, status=201)
    sentence = send(client, "POST", "/reserved-for-training/start")["running"]["sentence"]
    shown = client.get("/admin/api/status")
    assert shown.status_code == 200, shown.text
    assert sentence in json.dumps(shown.json(), ensure_ascii=False)
    send(client, "POST", "/normal")
    assert sentence not in json.dumps(client.get("/admin/api/status").json(), ensure_ascii=False)


def test_status_provider_failure_logs_only_exception_type(rig, monkeypatch, caplog):
    import status_endpoint

    async def fail(_config):
        raise RuntimeError("fixture details")

    monkeypatch.setattr(status_endpoint, "get_cached_status", fail)
    client, *_ = rig
    with caplog.at_level("ERROR", logger="gateway.admin_api"):
        shown = client.get("/admin/api/status")
    assert shown.status_code == 200, shown.text
    assert shown.json()["status"]["current_health"]["state"] == "unavailable"
    assert "admin status provider failed: RuntimeError" in caplog.text
    assert "fixture details" not in caplog.text


def _engine(client):
    return client.get(URL).json()["running"]["engines"][0]


def _until(predicate, seen=lambda: None):
    for _ in range(200):
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"it never happened; last seen: {seen()}")
