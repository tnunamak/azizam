"""What people and jobs see of a Library file that is only on the owner's storage: the same as before, or why not."""
from __future__ import annotations

import asyncio
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import httpx
import pytest

from gateway import library_files
from gateway.library_store import Place, S3Store
from tests.library_storage_rig import flac, glb, jpg, png
from tests.support.declared_file_engine import app_key, headers, refine, start_engine, submit, wait
from tests.support.fake_upstream import fake_upstreams  # noqa: F401
from tests.test_library_storage_api import connect, copy_all, library  # noqa: F401
from tests.test_owner_engine_chain_smell import owner, smell_engine  # noqa: F401
from tests.test_signin_who_can_enter import csrf_for, gateway  # noqa: F401


def leave_only_there(owner_client, storage, *asset_ids):
    import proxy

    connect(owner_client, storage)
    copy_all()
    for asset_id in asset_ids:
        path = proxy.asset_cache_path(asset_id)
        path.unlink()
        assert library_files.kept(path)


def listed(client):
    answer = client.get("/me/api/media")
    assert answer.status_code == 200, answer.text
    return {item["asset_id"]: item for item in answer.json()["assets"]}


@pytest.fixture
def mine(owner, library):  # noqa: F811
    """The signed-in owner, and three files of theirs that are only on the storage."""
    import proxy

    client, _, owner_id, _ = owner
    made = {}
    for name, content, kind, ending in (("song", flac(b"x" * 500), "aud", ".flac"), ("picture", jpg(), "img", ".jpg"),
                                        ("model", glb(), "ast", ".glb")):
        made[name] = proxy.store_asset_bytes(content, kind=kind, suffix=ending, owner_key_hash=f"user:{owner_id}",
                                             maker_person_id=owner_id)
    before = listed(client)
    assert set(before) == set(made.values())
    leave_only_there(client, library, *made.values())
    return client, library, made, before


def test_the_library_shows_the_same_and_every_file_opens(mine):
    client, _, made, before = mine
    now = listed(client)
    for asset_id, item in before.items():
        for side in (item, now[asset_id]):      # whether the file itself was read for facts; a stored one holds none
            side["provenance"].pop("complete")
        shown = {key for key in item if "url" not in key}       # a signed address is new each time
        assert {key: now[asset_id][key] for key in shown} == {key: item[key] for key in shown}
    for asset_id in made.values():
        assert client.get(now[asset_id]["download_url"]).status_code == 200


def test_a_player_can_ask_for_a_part_first(mine):
    client, _, made, _ = mine
    part = client.get(listed(client)[made["song"]]["download_url"], headers={"Range": "bytes=0-3"})
    assert (part.status_code, part.content) == (206, b"fLaC")


def test_a_preview_is_made_of_a_picture_that_is_away(mine):
    client, _, made, _ = mine
    preview = client.get(listed(client)[made["picture"]]["thumbnail_url"])
    assert preview.status_code == 200 and preview.headers["content-type"].startswith("image/")


def test_a_silent_storage_does_not_hold_up_the_rest(owner, library, monkeypatch):  # noqa: F811
    """A page asks for many previews at once, and the computer with the storage is off."""
    import proxy

    client, _, owner_id, _ = owner
    assets = [proxy.store_asset_bytes(png(shade), kind="img", suffix=".png", owner_key_hash=f"user:{owner_id}",
                                      maker_person_id=owner_id) for shade in range(40)]
    leave_only_there(client, library, *assets)
    links = [item["thumbnail_url"] for item in listed(client).values()]
    with socket.socket() as taken:      # nothing listens there
        taken.bind(("127.0.0.1", 0))
        silent = S3Store(Place(f"http://127.0.0.1:{taken.getsockname()[1]}", "b"), "key", "secret", connect_s=1, attempts=1)
        fetch, goes_on, tries = silent.fetch, threading.Event(), []

        def slow(key, target, *, size):
            tries.append(key)
            assert goes_on.wait(30)
            return fetch(key, target, size=size)

        monkeypatch.setattr(silent, "fetch", slow)
        before = proxy.LIBRARY_FILES.connected
        proxy.LIBRARY_FILES.connected = replace(before, store=silent)

        async def page():
            asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(3))      # what every other request shares
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy.app), base_url="http://testserver") as http:
                previews = [asyncio.create_task(http.get(link)) for link in links]
                while len(tries) < 3:
                    await asyncio.sleep(0.01)
                try:
                    await asyncio.wait_for(asyncio.to_thread(int), 10)
                finally:
                    goes_on.set()
                return {answer.status_code for answer in await asyncio.gather(*previews)}

        assert asyncio.run(page()) == {404}
        assert len(tries) == 3      # the others were told at once
    proxy.LIBRARY_FILES.connected = before
    assert client.get(links[0]).status_code == 200


def test_a_deleted_file_goes_from_the_storage_too(mine):
    client, storage, made, _ = mine
    answer = client.delete(f"/me/api/media/{made['song']}", headers={**csrf_for(client), "x-azizam-user-action": "1"})
    assert answer.status_code == 200, answer.text
    assert made["song"] not in listed(client)
    copy_all()
    assert [key for key in storage.objects if key.endswith(".flac")] == []


def test_with_the_storage_off_the_list_stays_and_a_file_says_why(mine):
    client, storage, made, before = mine
    storage.down = True
    now = listed(client)
    assert set(now) == set(before)
    answer = client.get(now[made["song"]]["download_url"])
    assert answer.status_code == 503 and answer.headers["retry-after"]
    assert answer.json()["error"]["code"] == "library_storage_unreachable"


def test_a_job_gets_its_input_file_from_the_storage(owner, gateway, fake_upstreams, library):  # noqa: F811
    import proxy

    client, _, owner_id, plan_id = owner
    engine = start_engine(client, fake_upstreams)
    key = app_key(client, owner_id, plan_id)
    app_id = next(app["id"] for app in client.get("/admin/api/apps").json()["apps"] if app["name"] == "smell-app")
    picture = proxy.store_asset_bytes(png(), kind="img", suffix=".png", owner_key_hash=f"app:{app_id}")
    leave_only_there(client, library, picture)
    with gateway.client() as public:
        library.down = True
        refused = submit(public, key, refine(image=picture))
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "library_storage_unreachable"
        assert engine.refines == [] and public.get("/gateway/v1/media/jobs", headers=headers(key)).json()["jobs"] == []
        library.down = False
        taken = submit(public, key, refine(image=picture))
        assert taken.status_code == 202, taken.text
        assert wait(public, key, taken.json())["status"] == "succeeded"
    assert len(engine.refines) == 1


def test_the_sweep_of_engine_results_reads_the_stored_file_or_keeps_the_engines(mine):
    import proxy

    _, storage, made, _ = mine
    digest = made["song"].removeprefix("aud_")
    storage.down = True
    with pytest.raises(OSError):        # "no such file" would let the engine's last copy be taken for a deleted one
        proxy._library_file(digest)
    storage.down = False
    assert proxy._library_file(digest).read_bytes().startswith(b"fLaC")
    assert proxy._library_file("0" * 64) is None
