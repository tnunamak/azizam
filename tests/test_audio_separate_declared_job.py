"""One song in, named stems out, through the generic declared media job: ``audio.separate``.

The route under test is ``POST /gateway/v1/media/jobs`` and the MCP ``job`` tool. The operation comes from the shipped
description ``registry/protocols/audio-separate.yml``; the engine is a synthetic one (``tests/support/stems_engine.py``).
No product code names the operation, a separator or a stem.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from gateway.engine_protocol import description
from tests.support.fake_upstream import fake_upstreams  # noqa: F401
from tests.support.stems_engine import (
    ENGINE_ADDRESS, STEMS, WAV, StemsEngine, app_and_key, headers, separate, song_in_library, start_engine, stem_wav, submit, wait,
)
from tests.test_owner_engine_chain_smell import EmptyModelCatalog, SmellEngine, _write_headers, owner, smell_engine  # noqa: F401
from tests.test_signin_who_can_enter import csrf_for, gateway  # noqa: F401

SHIPPED = Path(__file__).resolve().parent.parent / "registry" / "protocols" / "audio-separate.yml"


@pytest.fixture
def rig(owner, gateway, fake_upstreams):  # noqa: F811 - fixtures
    client, _, owner_id, plan_id = owner
    app_id, key = app_and_key(client, owner_id, plan_id)
    return client, gateway, fake_upstreams, app_id, key


def _models(public, key):
    listed = public.get("/v1/models", headers=headers(key))
    assert listed.status_code == 200, listed.text
    return {row["id"]: row for row in listed.json()["data"]}


def _run(public, key, asset, model="stems-a"):
    response = submit(public, key, separate(asset, model))
    assert response.status_code == 202, response.text
    return response.json(), wait(public, key, response.json())


def test_a_the_description_parses_and_the_operation_is_listed_only_when_an_engine_declares_it(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    parsed = description.parse_description_text(SHIPPED.read_text(encoding="utf-8"), source=str(SHIPPED))
    operation = parsed.operations["audio.separate"]
    assert operation.job is not None and set(operation.files) == {"audio"}
    assert parsed.id in description.load_registry()
    start_engine(client, fake_upstreams)
    with gateway.client() as public:
        assert _models(public, key)["stems-a"]["azizam_operations"] == ["audio.separate"]
        off = client.patch("/admin/api/operator/services/smell-box", headers=_write_headers(client), json={"enabled": False})
        assert off.status_code == 200, off.text
        assert "stems-a" not in _models(public, key)
        refused = submit(public, key, separate("aud_" + "0" * 64))
        assert 400 <= refused.status_code < 500, refused.text


def test_b_the_librarys_bytes_reach_the_engine_as_the_audio_part(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    song = song_in_library(app_id)
    with gateway.client() as public:
        _, job = _run(public, key, song)
    assert job["status"] == "succeeded", job
    (received,) = engine.submits
    assert received["audio"]["bytes"] == WAV and received["audio"]["content_type"] == "audio/wav"
    assert received["model"]["bytes"] == b"stems-a"


def test_c_four_stems_come_back_as_four_library_assets_in_engine_order_each_with_its_name(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    with gateway.client() as public:
        _, job = _run(public, key, song_in_library(app_id))
        assert job["status"] == "succeeded", job
        assert engine.fetches == STEMS[4]
        assert [asset["name"] for asset in job["assets"]] == STEMS[4], job
        assert len({asset["asset_id"] for asset in job["assets"]}) == 4
        assert [asset["media_type"] for asset in job["assets"]] == ["audio/wav"] * 4
        for index, asset in enumerate(job["assets"]):
            # Each Library asset holds its own stem's bytes: the order and the files survive storage together.
            record = public.get("/gateway/v1/assets/" + asset["asset_id"], headers=headers(key))
            assert record.status_code == 200, record.text
            signed = urlsplit(record.json()["content_url"])
            content = public.get(signed.path + "?" + signed.query)
            assert content.status_code == 200, content.text
            assert content.content == stem_wav(index)


def test_c2_the_content_read_lists_every_stem_by_name_with_a_signed_link_to_its_own_bytes(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    start_engine(client, fake_upstreams)
    with gateway.client() as public:
        submitted, job = _run(public, key, song_in_library(app_id))
        assert job["status"] == "succeeded", job
        listed = public.get(f"/gateway/v1/media/jobs/{submitted['id']}/content", headers=headers(key))
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["object"] == "list" and body["job_id"] == submitted["id"], body
        assert [row["name"] for row in body["data"]] == STEMS[4], body
        assert [row["asset_id"] for row in body["data"]] == [asset["asset_id"] for asset in job["assets"]]
        assert [row["media_type"] for row in body["data"]] == ["audio/wav"] * 4
        for index, row in enumerate(body["data"]):
            assert row["url"] == row["content_url"], row
            signed = urlsplit(row["url"])
            content = public.get(signed.path + "?" + signed.query)
            assert content.status_code == 200, content.text
            assert content.content == stem_wav(index)


def test_d_a_failed_job_leaves_no_assets_and_fetches_nothing(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    engine.state = "failed"
    with gateway.client() as public:
        _, job = _run(public, key, song_in_library(app_id))
    assert job["status"] == "failed", job
    assert job["assets"] == [] and engine.fetches == []


def _until(predicate):
    for _ in range(200):
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("the engine never got what the test waits for")


def test_e_a_cancel_reaches_the_engine_and_keeps_no_assets(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    engine.state = "working"
    with gateway.client() as public:
        submitted = submit(public, key, separate(song_in_library(app_id)))
        assert submitted.status_code == 202, submitted.text
        _until(lambda: engine.submits)
        cancelled = public.post(f"/gateway/v1/media/jobs/{submitted.json()['id']}/cancel", headers=headers(key))
        assert cancelled.status_code == 202, cancelled.text
        job = wait(public, key, submitted.json())
    assert job["status"] == "canceled", job
    assert job["assets"] == []
    _until(lambda: engine.cancels)
    assert engine.cancels == ["/v1/jobs/sep-1"] and engine.fetches == []


def _tool(public, key, name, arguments):
    response = public.post("/mcp", headers={**headers(key), "mcp-protocol-version": "2025-11-25"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": name, "arguments": arguments}})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_the_mcp_job_tool_reads_the_finished_stems_and_cancels_a_running_job(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    with gateway.client() as public:
        done, _ = _run(public, key, song_in_library(app_id))
        result = _tool(public, key, "job", {"job_id": done["id"], "job_profile": "media_job", "wait_seconds": 5})
        assert not result.get("isError"), result
        assert result["structuredContent"]["status"] == "succeeded", result
        assert [asset["name"] for asset in result["structuredContent"]["assets"]] == STEMS[4], result
        assert [asset["media_type"] for asset in result["structuredContent"]["assets"]] == ["audio/wav"] * 4
        engine.state = "working"
        running = submit(public, key, separate(song_in_library(app_id)))
        assert running.status_code == 202, running.text
        _until(lambda: len(engine.submits) == 2)
        stopped = _tool(public, key, "job", {"job_id": running.json()["id"], "job_profile": "media_job", "cancel": True})
        assert not stopped.get("isError"), stopped
        _until(lambda: engine.cancels)
        assert wait(public, key, running.json())["status"] == "canceled"


def test_f_swapping_the_offering_changes_only_the_model_part(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams, models=("stems-a", "stems-b"))
    with gateway.client() as public:
        song = song_in_library(app_id)
        assert _run(public, key, song, "stems-a")[1]["status"] == "succeeded"
        assert _run(public, key, song, "stems-b")[1]["status"] == "succeeded"
    first, second = engine.submits
    assert set(first) == set(second) == {"audio", "model"}
    assert first["audio"] == second["audio"]
    assert (first["model"]["bytes"], second["model"]["bytes"]) == (b"stems-a", b"stems-b")


def test_g_the_library_titles_each_part_by_its_name(rig, owner):  # noqa: F811 - fixture
    client, gateway, fake_upstreams, _, _ = rig
    # A person's own key: what it makes is in that person's Library.
    app_id, key = app_and_key(client, owner[2], owner[3], name="my-songs", kind="personal")
    engine = start_engine(client, fake_upstreams)
    # A FLAC part, as the shipped service sends: it is stored and played as FLAC.
    engine.media = {"drums": subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "flac", "pipe:1"],
                                            input=stem_wav(9), capture_output=True, check=True).stdout}
    with gateway.client() as public:
        _, job = _run(public, key, song_in_library(app_id))
    assert job["status"] == "succeeded", job
    ids = {asset["name"]: asset["asset_id"] for asset in job["assets"]}
    listed = client.get("/me/api/media", params={"limit": 50})
    assert listed.status_code == 200, listed.text
    rows = {row["asset_id"]: row for row in listed.json()["assets"]}
    for name, asset_id in ids.items():
        row = rows[asset_id]
        assert row["title"].startswith(f"{name} · "), row["title"]
        assert row["kind"] == "audio" and row["file_name"].startswith(name + "."), row
    assert rows[ids["drums"]]["media_type"] == "audio/flac"


def test_h_a_refused_submit_tells_the_caller_why_in_the_descriptions_words(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    engine.refuse = 503
    with gateway.client() as public:
        _, job = _run(public, key, song_in_library(app_id))
    assert job["status"] == "failed", job
    said = json.dumps(job)
    assert "not running or short of memory" in said and "private detail" not in said, job


def test_i_an_owner_adds_the_engine_from_the_suggestion_row_and_separates(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = StemsEngine()
    engine.models = ["two-parts"]
    fake_upstreams.router.add(ENGINE_ADDRESS, engine)
    fake_upstreams.router.add("127.0.0.1:4011", EmptyModelCatalog())
    address = f"http://{ENGINE_ADDRESS}"
    checked = client.post("/admin/api/engines/check", headers=csrf_for(client),
                          json={"definition": "audio-separator", "values": {"address": address}})
    assert checked.status_code == 200, checked.text
    check = checked.json()["check"]
    assert check["outcome"] == "ok", check["findings"]
    assert [row["id"] for row in check["models"]] == ["two-parts"], check
    created = client.post("/admin/api/operator/services", headers=_write_headers(client), json={
        "definition": "audio-separator", "name": "song-parts", "values": {"address": address},
        "capabilities": [row["id"] for row in check["capabilities"] if row["ticked"]], "models": check["models"]})
    assert created.status_code == 201, created.text
    with gateway.client() as public:
        _, job = _run(public, key, song_in_library(app_id), "two-parts")
    assert job["status"] == "succeeded", job
    assert engine.submits[0]["model"]["bytes"] == b"two-parts"


def test_j_an_agent_finds_the_operation_over_mcp_and_runs_it(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    with gateway.client() as public:
        song = song_in_library(app_id)
        listed = _tool(public, key, "capabilities", {"query": "audio.separate"})["structuredContent"]["workflows"]
        assert [row["target"] for row in listed] == ["audio.separate"], listed
        detail = _tool(public, key, "capabilities", {"target": "audio.separate"})["structuredContent"]
        assert detail["inputs"]["properties"]["model"]["enum"] == ["stems-a"], detail
        assert detail["inputs"]["required"] == ["model", "audio"], detail
        ran = _tool(public, key, "run", {"target": "audio.separate", "inputs": {"model": "stems-a", "audio": song},
                                         "wait_seconds": 20})
        assert not ran.get("isError"), ran
        assert ran["structuredContent"]["status"] == "succeeded", ran
        assert [asset["name"] for asset in ran["structuredContent"]["assets"]] == STEMS[4], ran
    assert engine.submits[0]["audio"]["bytes"] == WAV


def test_k_a_song_is_uploaded_and_then_separated(rig):
    client, gateway, fake_upstreams, app_id, key = rig
    engine = start_engine(client, fake_upstreams)
    with gateway.client() as public:
        uploaded = public.post("/v1/assets", headers=headers(key), files={"file": ("song.wav", stem_wav(3), "audio/wav")})
        assert uploaded.status_code == 200, uploaded.text
        meta = uploaded.json()
        assert meta["id"].startswith("aud_") and meta["media_type"] == "audio/wav", meta
        _, job = _run(public, key, meta["id"])
    assert job["status"] == "succeeded", job
    assert engine.submits[0]["audio"]["bytes"] == stem_wav(3)


def _library(client):
    listed = client.get("/me/api/media", params={"limit": 50})
    assert listed.status_code == 200, listed.text
    return {row["asset_id"]: row for row in listed.json()["assets"]}


def _delete(client, asset_id):
    answer = client.delete(f"/me/api/media/{asset_id}", headers={**csrf_for(client), "x-azizam-user-action": "1"})
    assert answer.status_code == 200, answer.text


def _upload(public, key, name, content):
    answer = public.post("/v1/assets", headers=headers(key), files={"file": (name, content, "audio/wav")})
    assert answer.status_code == 200, answer.text
    return answer.json()["id"]


def test_l_an_uploaded_song_keeps_its_name_and_date_and_its_parts_are_named_after_it(rig, owner):  # noqa: F811 - fixture
    client, gateway, fake_upstreams, _, _ = rig
    _, key = app_and_key(client, owner[2], owner[3], name="my-songs", kind="personal")
    start_engine(client, fake_upstreams)
    before = int(time.time())
    with gateway.client() as public:
        song = _upload(public, key, "C:\\music\\My song.wav", stem_wav(9))
        _, job = _run(public, key, song)
    rows = _library(client)
    assert (rows[song]["derived_title"], rows[song]["file_name"]) == ("My song", "My song.wav")
    assert before <= rows[song]["created_at"] <= time.time()
    drums = next(rows[asset["asset_id"]] for asset in job["assets"] if asset["name"] == "drums")
    assert (drums["derived_title"], drums["file_name"]) == ("Drums · My song", "My song - drums.wav")
    assert drums["source_assets"][0]["name"] == "My song"


def test_m_a_deleted_song_uploaded_again_and_a_part_made_after_its_deletion_are_shown(rig, owner):  # noqa: F811 - fixture
    client, gateway, fake_upstreams, _, _ = rig
    _, key = app_and_key(client, owner[2], owner[3], name="my-songs", kind="personal")
    engine = start_engine(client, fake_upstreams)
    with gateway.client() as public:
        song = _upload(public, key, "first.wav", stem_wav(9))
        _, first = _run(public, key, song)
        drums, bass = (next(a["asset_id"] for a in first["assets"] if a["name"] == name) for name in ("drums", "bass"))
        # A second split is running when the person deletes a part of the first one: its own copy is new.
        engine.state = "working"
        second = submit(public, key, separate(song)).json()
        _until(lambda: len(engine.submits) == 2)
        _delete(client, drums)
        assert drums not in _library(client) and bass in _library(client)
        time.sleep(1.1)  # times are kept in whole seconds
        engine.state = "ready"
        assert wait(public, key, second)["status"] == "succeeded"
        assert drums in _library(client)
        # A part deleted after it was made stays gone.
        _delete(client, bass)
        assert bass not in _library(client)
        _delete(client, song)
        assert song not in _library(client)
        time.sleep(1.1)
        assert _upload(public, key, "again.wav", stem_wav(9)) == song
    assert _library(client)[song]["derived_title"] == "again"
