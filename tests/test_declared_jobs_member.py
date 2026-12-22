"""A signed-in person runs a job an engine declares from the website: what they are offered, and whose the results are.

The browser has no route of its own for this. It reads the offers from the catalog Try already loads
(``/me/api/models/catalog?for=try``), submits with the Try key of its sign-in to the public job route, and reads the
job and the results through the person's own routes.
"""
from __future__ import annotations

import json
import time

import pytest

from gateway import admin_store, receipt_store
from tests.support.access import store_plan
from tests.support.fake_upstream import fake_upstreams  # noqa: F401
from tests.support.stems_engine import STEMS, app_and_key, headers, separate, song_in_library, start_engine, stem_wav, submit, wait
from tests.test_owner_engine_chain_smell import _write_headers, owner, smell_engine  # noqa: F401
from tests.test_signin_who_can_enter import csrf_for, gateway  # noqa: F401


def try_key(client) -> str:
    minted = client.post("/me/api/try-key", headers={**csrf_for(client), "x-azizam-user-action": "1"}, json={})
    assert minted.status_code == 201, minted.text
    return minted.json()["credential"]["api_key"]


def offers(client) -> list[dict]:
    listed = client.get("/me/api/models/catalog?for=try")
    assert listed.status_code == 200, listed.text
    return listed.json()["jobs"]


@pytest.fixture
def rig(owner, gateway, fake_upstreams):  # noqa: F811 - fixtures
    receipt_store.init_db(receipt_store.DB_PATH)  # the service makes it at startup, which these tests skip
    client, _, owner_id, plan_id = owner
    return client, gateway, fake_upstreams, owner_id, plan_id


def use_in_try(client, asset_id: str, **extra):
    return client.post(f"/me/api/media/{asset_id}/use-in-try",
                       headers={**csrf_for(client), "x-azizam-user-action": "1"}, **extra)


def test_a_song_from_the_library_is_split_and_the_parts_are_in_the_same_persons_library(rig):
    client, gateway, fake_upstreams, owner_id, plan_id = rig
    # The song was made by another app of this person, not by Try.
    app_id, _ = app_and_key(client, owner_id, plan_id, name="my-songs", kind="personal")
    song = song_in_library(app_id)
    start_engine(client, fake_upstreams)
    key = try_key(client)
    with gateway.client() as public:
        # Try's key answers for its own app only, so the person gives it this one song first.
        refused = submit(public, key, separate(song))
        assert (refused.status_code, refused.json()["error"]["code"]) == (400, "file_asset_not_found"), refused.text
        assert use_in_try(client, song).json() == {"asset_id": song}
        submitted = submit(public, key, separate(song))
        assert submitted.status_code == 202, submitted.text
        wait(public, key, submitted.json())
    # The person's own route reads the job with no key.
    job = client.get(f"/me/api/jobs/{submitted.json()['id']}").json()["job"]
    assert job["status"] == "succeeded" and [a["name"] for a in job["assets"]] == STEMS[4], job
    rows = {row["asset_id"]: row for row in client.get("/me/api/media?limit=50").json()["assets"]}
    assert song in rows
    for asset in job["assets"]:
        row = rows[asset["asset_id"]]
        assert row["part_name"] == row["derived_title"] == asset["name"].capitalize(), row
        assert [source["asset_id"] for source in row["source_assets"]] == [song], row
        assert row["takes_text"] is False


def test_a_deleted_part_comes_back_when_the_song_is_split_again(rig):
    client, gateway, fake_upstreams, owner_id, plan_id = rig
    app_id, app_key = app_and_key(client, owner_id, plan_id, name="my-songs", kind="personal")
    song = song_in_library(app_id, stem_wav(77))  # its own bytes: a file other tests own too is never removed
    start_engine(client, fake_upstreams)
    key = try_key(client)
    shown = lambda: {row["asset_id"]: row for row in client.get("/me/api/media?limit=50").json()["assets"]}  # noqa: E731
    made_by = shown()[song]["source"]["label"]
    assert use_in_try(client, song).status_code == 200

    def split() -> list[str]:
        with gateway.client() as public:
            submitted = submit(public, key, separate(song))
            wait(public, key, submitted.json())
        return [asset["asset_id"] for asset in client.get(f"/me/api/jobs/{submitted.json()['id']}").json()["job"]["assets"]]

    first = split()
    deleted = client.delete(f"/me/api/media/{first[0]}", headers={**csrf_for(client), "x-azizam-user-action": "1"})
    assert deleted.status_code == 200 and first[0] not in shown(), deleted.text
    time.sleep(1.1)  # the audit log and the jobs keep whole seconds
    assert split() == first and first[0] in shown()  # the same bytes, made again
    # Lending the song to Try changed neither who made it nor that its own app can delete it for good.
    assert shown()[song]["source"]["label"] == made_by
    with gateway.client() as public:
        assert public.delete(f"/v1/assets/{song}", headers=headers(app_key)).json()["physical_removed"] is True


def test_only_the_signed_in_person_gives_try_an_item_and_only_their_own(rig):
    client, gateway, _, owner_id, plan_id = rig
    app_id, app_key = app_and_key(client, owner_id, plan_id, name="my-songs", kind="personal")
    song = song_in_library(app_id)
    assert (use_in_try(client, song).status_code, use_in_try(client, song).json()["error"]["code"]) == (409, "try_key_required")
    try_key(client)
    stranger = admin_store.upsert_oidc_user("https://idp.example.test", "stranger", email="stranger@example.test", path=gateway.path)
    theirs = admin_store.create_app("their-songs", kind="personal", owner_user_id=stranger["id"], access_plan=plan_id, path=gateway.path)
    other = song_in_library(theirs["id"], stem_wav(9))
    for asset_id in (other, "aud_" + "0" * 64, "not-an-asset"):  # one answer, so nobody learns what exists
        assert (use_in_try(client, asset_id).status_code, use_in_try(client, asset_id).json()["error"]["code"]) == (404, "asset_not_found")
    assert client.post(f"/me/api/media/{song}/use-in-try").status_code == 403  # no proof that the person asked
    # An app's key cannot give the item to Try: only the person can.
    assert gateway.client().post(f"/me/api/media/{song}/use-in-try", headers=headers(app_key)).status_code == 401


def test_try_offers_the_job_with_its_words_models_and_files_and_nothing_about_the_engine(rig):
    client, _, fake_upstreams, _, _ = rig
    assert offers(client) == []
    start_engine(client, fake_upstreams, models=("stems-a", "two-parts"))
    (offer,) = offers(client)
    assert offer == {
        "id": "audio.separate", "label": "Song parts",
        "words": {"action": "Split into parts", "help": offer["words"]["help"], "choice": offer["words"]["choice"],
                  "running": offer["words"]["running"]},
        "models": [{"id": "stems-a"}, {"id": "two-parts", "name": "Vocals and instruments"}],
        "files": [{"name": "audio", "accepts": ["audio/*"], "required": True}],
    }
    for internal in ("smell-box", "127.0.0.1", "audio-separate", "/v1/separate"):
        assert internal not in json.dumps(offer)
    off = client.patch("/admin/api/operator/services/smell-box", headers=_write_headers(client), json={"enabled": False})
    assert off.status_code == 200, off.text
    assert offers(client) == []


def test_a_person_is_offered_a_job_only_when_the_plan_try_runs_on_allows_it(rig):
    client, gateway, fake_upstreams, owner_id, _ = rig
    start_engine(client, fake_upstreams)
    key = try_key(client)
    assert [offer["id"] for offer in offers(client)] == ["audio.separate"]
    # Splitting a song is Music work: a plan that lists its work allows it with Music, and only the music models it names.
    app = next(app for app in admin_store.list_apps_for_user(owner_id, path=gateway.path) if app["name"] == "Try")
    song = "aud_" + "0" * 64  # nobody's, so a job the plan allows is refused for its file and not for the plan
    for name, plan, allowed in (("No music", {"caps": ("chat", "speech")}, False),
                                ("Music", {"caps": ("chat", "music")}, True),
                                ("This separator", {"caps": ("music",), "models": ["stems-a"]}, True),
                                ("Another music model", {"caps": ("music",), "models": ["songs-b"]}, False)):
        admin_store.set_app_access_plan(app["id"], store_plan(name, path=gateway.path, **plan)["id"], path=gateway.path)
        assert [offer["id"] for offer in offers(client)] == (["audio.separate"] if allowed else []), name
        with gateway.client() as public:  # the offer and the job route agree
            assert (submit(public, key, separate(song)).status_code != 403) is allowed, name


def test_a_song_splitter_is_music_and_never_a_chat_model(rig):
    client, gateway, fake_upstreams, owner_id, plan_id = rig
    start_engine(client, fake_upstreams)
    _, key = app_and_key(client, owner_id, plan_id)
    with gateway.client() as public:
        (listed,) = [row for row in public.get("/v1/models", headers=headers(key)).json()["data"] if row["id"] == "stems-a"]
    assert listed["azizam_operations"] == ["audio.separate"] and "type" not in listed, listed
    (row,) = [row for row in client.get("/me/api/models/catalog?for=try").json()["models"] if row["id"] == "stems-a"]
    assert row["capability"] == "music" and "type" not in row, row
    # The owner can name it in a plan that lists its music models.
    editor = client.get("/admin/api/access-plans/editor").json()
    offered = {work["id"] for work in editor["capabilities"] for item in work["items"] if item["id"] == "stems-a"}
    assert offered == {"music"}, offered


def test_a_model_that_also_runs_a_job_keeps_what_its_owner_declared(monkeypatch):
    import proxy
    from gateway import declared_operation_job
    monkeypatch.setattr(proxy, "litellm_known_model_names", lambda _registry: frozenset({"both", "plain"}))
    monkeypatch.setattr(declared_operation_job, "declared", lambda _registry: [("engine", "both", "audio.separate")])
    monkeypatch.setattr(proxy, "_declared_model_metadata_index", lambda _services: {
        "both": {"type": "language", "input_modalities": ["text", "image"], "output_modalities": ["text"], "tags": ["vision"]}})
    index = proxy._catalog_model_metadata([], {"services": {}}, [])
    assert index["both"]["type"] == index["plain"]["type"] == "language" and index["both"]["tags"] == ["vision"], index


@pytest.mark.parametrize("tasks", [5, [{"task": ["audio.separate"]}]])
def test_a_damaged_engine_record_hides_only_its_own_jobs(rig, tasks):
    import proxy
    from gateway import declared_operation_job
    client, _, fake_upstreams, _, _ = rig
    start_engine(client, fake_upstreams)
    registry = json.loads(json.dumps(proxy.ADMIN_STORE.get_service_registry(), default=dict))
    good = declared_operation_job.declared(registry)
    assert good == [("smell-box", "stems-a", "audio.separate")]
    damaged = {**registry["services"]["smell-box"], "offerings": [{"id": "broken", "tasks": tasks}]}
    assert declared_operation_job.declared({"services": {"damaged": damaged, **registry["services"]}}) == good
    assert declared_operation_job.declared({"services": {**registry["services"], "empty": None}}) == good


def test_the_offers_are_only_in_the_catalog_that_names_what_try_may_run(rig):
    client, gateway, fake_upstreams, _, _ = rig
    start_engine(client, fake_upstreams)
    assert "jobs" not in client.get("/me/api/models/catalog").json()
    with gateway.client() as stranger:
        assert stranger.get("/me/api/models/catalog?for=try").status_code == 401
