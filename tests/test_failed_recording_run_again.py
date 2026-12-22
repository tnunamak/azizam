"""A transcription that fails keeps its recording in the person's own history, and can be run again from there.

docs/design/STT_FAILURE_CAUSE_AND_HOLD.md 4.3 and 4.4. Requests run through the real app with a member's own key; only
the speech engine is a stand-in. The history rig is the one of tests/test_request_history_e2e_matrix.py.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Response

import proxy
from gateway import admin_store, held_recordings, request_history
from tests.support.gateway import gateway_client
from tests.test_request_history_e2e_matrix import (  # noqa: F401 - two are fixtures
    HandlerTransport, _kept_rows, _mint_member_key, _receipts, _wav, fake_upstreams, world,
)

AUDIO = _wav()
FIELDS = {"model": "matrix-speech", "prompt": "names: Ada, Grace", "language": "en"}


@pytest.fixture
def speech(world, fake_upstreams):  # noqa: F811 - the fixtures
    """The world with a speech engine that can be switched off; ``heard`` holds each upload it read."""
    engine = SimpleNamespace(works=False, heard=[])

    async def answer(request):
        body = await request.aread()
        engine.heard.append(body)
        return httpx.Response(200, json={"text": "the words"}) if engine.works else httpx.Response(500, json={"error": {"message": "broke"}})

    fake_upstreams.router.add_transport("speech.fk.test", HandlerTransport(answer))
    proxy.config["backends"]["matrix-speech"]["host"] = "speech.fk.test"
    world.engine = engine
    return world


def _call(w, method, path, *, key=None, headers=None, **kwargs):
    async def run():
        async with gateway_client() as client:
            client.headers.pop("authorization", None)  # the helper's own App key: ``key=False`` means no key at all
            auth = {} if key is False else {"authorization": f"Bearer {key or w.key}"}
            return await client.request(method, path, headers={**auth, **(headers or {})}, **kwargs)
    return asyncio.run(run())


def _transcribe(w, *, fields=FIELDS, audio=AUDIO, **kwargs):
    return _call(w, "POST", "/v1/audio/transcriptions", data=dict(fields),
                 files={"file": ("dictation.wav", io.BytesIO(audio), "audio/wav")}, **kwargs)


def _held(w):
    base = held_recordings.root(w.media)
    return sorted(path.name for path in base.iterdir()) if base.exists() else []


def _failed_record(w):
    response = _transcribe(w)
    assert response.status_code >= 500, response.text
    (row,) = _kept_rows(w.media)
    return response, row["record_id"]


def test_a_failed_recording_is_kept_whole_and_every_reader_is_told_where(speech):
    response, record_id = _failed_record(speech)
    assert _held(speech) == [record_id]
    error = response.json()["error"]
    assert ". The recording is kept in your Azizam history" in error["message"] and ".." not in error["message"]
    assert error["recording_kept_until"] > time.time()
    record = _call(speech, "GET", f"/gateway/v1/requests/{record_id}").json()
    assert record["recording"] == {"bytes": len(AUDIO), "kept_until": error["recording_kept_until"], "filename": "dictation.wav"}
    assert record["recording"]["kept_until"] <= record["kept_until"], "a recording outlives its record"
    download = _call(speech, "GET", f"/gateway/v1/requests/{record_id}/recording")
    assert download.content == AUDIO and "dictation.wav" in download.headers["content-disposition"]
    (receipt,) = _receipts(speech)
    assert receipt["metadata"]["stt"]["kept"] == {"until_ms": error["recording_kept_until"] * 1000}
    assert _call(speech, "GET", f"/gateway/v1/receipts/{receipt['request_id']}").status_code == 200


def test_running_it_again_sends_the_same_recording_and_words_as_a_new_request(speech):
    _response, record_id = _failed_record(speech)
    speech.engine.works = True
    again = _call(speech, "POST", f"/gateway/v1/requests/{record_id}/run-again")
    assert (again.status_code, again.json()["text"]) == (200, "the words")
    sent = speech.engine.heard[-1]
    assert AUDIO in sent and b"names: Ada, Grace" in sent and b'name="language"' in sent
    assert _held(speech) == [], "a recording that was transcribed is still kept"
    rows = _kept_rows(speech.media)
    assert len(rows) == 2 and {row["person_id"] for row in rows} == {speech.person}
    assert len({receipt["request_id"] for receipt in _receipts(speech)}) == 2
    assert _call(speech, "GET", f"/gateway/v1/requests/{record_id}").json()["recording"] is None
    assert _call(speech, "POST", f"/gateway/v1/requests/{record_id}/run-again").status_code == 404


def test_a_run_that_fails_again_keeps_the_one_recording(speech):
    _response, record_id = _failed_record(speech)
    again = _call(speech, "POST", f"/gateway/v1/requests/{record_id}/run-again")
    assert again.status_code >= 500 and _held(speech) == [record_id]
    assert "Azizam history" not in again.json()["error"]["message"]


def test_an_engine_that_cannot_start_still_keeps_the_recording(speech, monkeypatch):
    async def off(*_a, **_kw):
        return Response(json.dumps({"error": {"message": "It is off.", "code": "backend_unavailable"}}), status_code=503,
                        media_type="application/json")
    monkeypatch.setattr(proxy, "_ensure_speech_service_ready", off)
    response, record_id = _failed_record(speech)
    assert response.status_code == 503 and speech.engine.heard == []
    assert _call(speech, "GET", f"/gateway/v1/requests/{record_id}/recording").content == AUDIO


def test_a_browser_session_runs_it_again_as_the_signed_in_person(speech, monkeypatch):
    _response, record_id = _failed_record(speech)
    monkeypatch.setattr(proxy, "_person_session_from_request", lambda _r: SimpleNamespace(subject=speech.person))
    monkeypatch.setattr(proxy, "_oidc_session_from_request", lambda _r: SimpleNamespace(subject=speech.person))
    monkeypatch.setattr(proxy, "_csrf_token_for_oidc_session", lambda _s: "page-token")
    page = {"origin": "http://gateway.test", "sec-fetch-site": "same-origin", "x-azizam-user-action": "1"}
    refused = _call(speech, "POST", f"/gateway/v1/requests/{record_id}/run-again", key=False, headers=page)
    assert refused.status_code == 403 and _held(speech) == [record_id], "a write without the page's own token ran"
    speech.engine.works = True
    again = _call(speech, "POST", f"/gateway/v1/requests/{record_id}/run-again", key=False,
                  headers={**page, "x-azizam-csrf": "page-token"})
    assert again.json() == {"text": "the words"}
    app = admin_store.get_session_app_for_user(speech.person, path=speech.db)
    assert [(row["person_id"], row["origin_kind"]) for row in _kept_rows(speech.media) if row["app_id"] == app["id"]] == [
        (speech.person, "session")]


@pytest.mark.parametrize("why", ["forget_header", "forget_body", "member_off", "not_a_failure_to_keep", "success", "full"])
def test_nothing_is_kept_when_the_person_or_the_outcome_says_no(speech, monkeypatch, why):
    fields, headers = dict(FIELDS), {}
    if why == "forget_header":
        headers["x-azizam-prompts"] = "forget"
    elif why == "forget_body":
        fields["extensions"] = json.dumps({"com.azizam.prompts": {"mode": "forget"}})
    elif why == "member_off":
        request_history.set_member_choice(speech.person, keep=False, retention_id="7_days", parts=["accepted"],
                                          admin_path=speech.db, path=speech.media, now=int(time.time()))
    elif why == "not_a_failure_to_keep":
        fields["model"] = "no-such-model"
    elif why == "success":
        speech.engine.works = True
    else:
        monkeypatch.setattr(held_recordings, "rules", lambda: {
            "retention": "7_days", "max_bytes_per_person": len(AUDIO) - 1, "max_bytes": 1 << 40})
    response = _transcribe(speech, fields=fields, headers=headers)
    assert _held(speech) == [] and (response.status_code == 200) == (why == "success")
    assert "Azizam history" not in response.text
    assert all("kept" not in (receipt["metadata"].get("stt") or {}) for receipt in _receipts(speech))


def test_another_person_cannot_read_run_or_find_it(speech):
    _response, record_id = _failed_record(speech)
    other = admin_store.upsert_oidc_user("https://fixture.test", "someone-else", path=speech.db)["id"]
    key = _mint_member_key(speech.db, other)
    for method, tail in (("GET", ""), ("GET", "/recording"), ("POST", "/run-again")):
        assert _call(speech, method, f"/gateway/v1/requests/{record_id}{tail}", key=key).status_code == 404
    assert _held(speech) == [record_id]


@pytest.mark.parametrize("how", ["record", "all", "member_off", "expiry", "lost_record"])
def test_the_recording_goes_when_its_record_goes(speech, how):
    _response, record_id = _failed_record(speech)
    now = int(time.time())
    if how == "record":
        request_history.delete_row(record_id, path=speech.media)
    elif how == "all":
        request_history.delete_all_for_person(speech.person, admin_path=speech.db, path=speech.media, now=now)
    elif how == "member_off":
        request_history.set_member_choice(speech.person, keep=False, retention_id="7_days", parts=["accepted"],
                                          admin_path=speech.db, path=speech.media, now=now)
    elif how == "expiry":
        request_history.maintain(admin_path=speech.db, path=speech.media, now=now + 7 * 86_400 + 1)
    else:
        with request_history.write_transaction(speech.media) as conn:
            conn.execute("DELETE FROM kept_requests")
        request_history.maintain(admin_path=speech.db, path=speech.media, now=now)
        assert _held(speech) == [record_id], "a recording whose record is being written was removed"
        directory = held_recordings.root(speech.media) / record_id
        os.utime(directory, (now - 3600, now - 3600))
        request_history.maintain(admin_path=speech.db, path=speech.media, now=now)
    assert _held(speech) == []


def test_the_sweep_removes_what_a_crash_left_and_keeps_a_live_one(speech):
    _response, record_id = _failed_record(speech)
    base = held_recordings.root(speech.media)
    left = base / ".staged-left"
    left.mkdir()
    for directory in (left, base / record_id):
        os.utime(directory, (time.time() - 3600,) * 2)
    request_history.maintain(admin_path=speech.db, path=speech.media, now=int(time.time()))
    assert _held(speech) == [record_id]


def test_a_hold_that_is_interrupted_still_frees_the_transcription_slot(speech, monkeypatch):
    def interrupted(*_a, **_kw):
        raise asyncio.CancelledError
    before = proxy.stt_chunking.GLOBAL_STT_RESOURCE_GATE.active_count
    monkeypatch.setattr(proxy, "_stt_hold_recording", interrupted)
    with contextlib.suppress(asyncio.CancelledError):  # how the caller hears of it is not the point here
        _transcribe(speech)
    assert proxy.stt_chunking.GLOBAL_STT_RESOURCE_GATE.active_count == before == 0
