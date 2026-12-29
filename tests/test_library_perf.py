"""Library list: paging, scope, query count, previews (thumbnails) and Server-Timing."""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from PIL import Image

import proxy
from gateway import admin_store, me_media, media_jobs, media_metadata, provenance, receipt_store, thumbnails
from gateway.admin_oidc import AdminSession
from gateway.receipts import RouteReceipt
from gateway.server_timing import ServerTimingMiddleware
from gateway import request_connections, request_source
from scripts.perf.library_page import Family


def _png(width: int = 1600, height: int = 1200) -> bytes:
    image = Image.effect_noise((width, height), 90).convert("RGB")
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class Library:
    """A router over temporary stores. Assets are files named by digest."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.cache = root / "cache"
        self.cache.mkdir()
        self.admin, self.jobs, self.receipts = root / "admin.db", root / "jobs.db", root / "receipts.db"
        admin_store.init_db(self.admin)
        media_jobs.init_db(self.jobs)
        receipt_store.init_db(self.receipts)
        self.alice = admin_store.upsert_oidc_user("iss", "alice", email="alice@example.test", path=self.admin)
        self.bob = admin_store.upsert_oidc_user("iss", "bob", email="bob@example.test", path=self.admin)
        self.app_a = admin_store.create_app("Alice", kind="personal", owner_user_id=self.alice["id"],
                                            access_plan="person", path=self.admin)
        self.app_b = admin_store.create_app("Bob", kind="personal", owner_user_id=self.bob["id"],
                                            access_plan="person", path=self.admin)
        self.user = self.alice
        self.count = 0
        app = FastAPI()
        app.add_middleware(ServerTimingMiddleware)
        app.include_router(me_media.create_me_media_router(
            session_provider=lambda request: AdminSession(
                subject=self.user["id"], email=self.user["email"], role="none",
                issued_at=time.time(), expires_at=time.time() + 3600),
            signed_url_builder=lambda request, asset_id, mode: f"http://t/{mode}/{asset_id}",
            asset_path_resolver=self.path_of,
            asset_media_type_resolver=lambda asset_id, path: "image/png",
            asset_deleter=lambda asset_id, **_: False,
            asset_catalog_provider=lambda: [],
            asset_metadata_reader=lambda asset_id: {},
            admin_db_path=self.admin, media_jobs_path=self.jobs,
            receipts_path=self.receipts, prompt_memory_path=self.jobs,
        ))
        self.client = TestClient(app)

    def path_of(self, asset_id: str) -> Path:
        return self.cache / f"{asset_id.split('_', 1)[1]}.png"

    def add(self, app: dict, *, created_at: int, model: str = "image", kind: str = "image", png: bytes | None = None) -> str:
        self.count += 1
        asset_id = f"{'img' if kind == 'image' else 'aud'}_{self.count:064x}"
        request_id = f"req_{self.count}"
        self.path_of(asset_id).write_bytes(png or _png(8, 8))
        receipt_store.record(RouteReceipt(
            protocol="openai.images", intent="image.generate", path="/v1/images/generations",
            request_id=request_id, app_id=app["id"], requested_model=model, resolved_model=model,
            status="succeeded", accepted_at_ms=created_at * 1000,
        ), path=self.receipts)
        with request_source.acting_as(app_id=app["id"], person_id=app["owner_user_id"] if app["kind"] == "personal" else None):
            media_jobs.create(media_jobs.MediaJob(
                request_id=request_id, app_id=app["id"], intent="image.generate", status=media_jobs.STATUS_SUCCEEDED,
                created_at=created_at, updated_at=created_at, progress=100,
                assets=[{"asset_id": asset_id, "kind": kind, "model": model}],
            ), path=self.jobs)
        return asset_id

    def ids(self, query: str = "") -> list[str]:
        response = self.client.get(f"/me/api/media?{query}")
        assert response.status_code == 200, response.text
        return [item["asset_id"] for item in response.json()["assets"]]

    def walk(self, query: str = "", limit: int = 4) -> list[str]:
        seen: list[str] = []
        cursor = ""
        while True:
            response = self.client.get(f"/me/api/media?limit={limit}&{query}&cursor={cursor}")
            assert response.status_code == 200, response.text
            body = response.json()
            seen += [item["asset_id"] for item in body["assets"]]
            cursor = body["next_cursor"] or ""
            if not cursor:
                return seen


@pytest.fixture()
def library(tmp_path: Path) -> Library:
    return Library(tmp_path)


def test_cursor_walk_visits_each_asset_once_newest_first_with_ties(library: Library) -> None:
    ids = [library.add(library.app_a, created_at=1_700_000_000 + (index // 3)) for index in range(14)]
    walked = library.walk()
    assert sorted(walked) == sorted(ids) and len(walked) == len(set(walked))
    keys = [(1_700_000_000 + ids.index(asset) // 3, asset) for asset in walked]
    assert keys == sorted(keys, reverse=True)


def test_cursor_is_stable_when_newer_assets_arrive_between_pages(library: Library) -> None:
    older = [library.add(library.app_a, created_at=1_700_000_000 + index) for index in range(9)]
    first = library.client.get("/me/api/media?limit=4").json()
    library.add(library.app_a, created_at=1_800_000_000)
    rest = library.client.get(f"/me/api/media?limit=100&cursor={first['next_cursor']}").json()
    paged = [item["asset_id"] for item in first["assets"]] + [item["asset_id"] for item in rest["assets"]]
    assert paged == sorted(older, key=lambda asset: older.index(asset), reverse=True)


def test_filters_narrow_the_pages_and_facets_cover_the_whole_library(library: Library) -> None:
    for index in range(6):
        library.add(library.app_a, created_at=1_700_000_000 + index, model="alpha" if index % 2 else "beta")
    library.add(library.app_a, created_at=1_700_000_100, kind="audio", model="gamma")
    assert len(library.walk("model=alpha")) == 3
    assert len(library.walk("kind=audio")) == 1
    window = library.ids("start=2023-11-14&end=2023-11-14&limit=100")
    assert window and set(window) <= set(library.ids("limit=100"))
    body = library.client.get("/me/api/media?model=alpha&limit=1").json()
    assert body["models"] == ["alpha", "beta", "gamma"] and body["has_more"] is True
    assert library.client.get("/me/api/media?cursor=not-a-cursor").status_code == 400


def test_scope_stays_own_and_removed_scope_keys_are_rejected(library: Library) -> None:
    mine = library.add(library.app_a, created_at=1_700_000_000)
    theirs = library.add(library.app_b, created_at=1_700_000_001)
    assert library.ids("limit=100") == [mine]
    assert library.client.get("/me/api/media?scope=everyone").status_code == 400
    assert library.client.get("/me/api/media?person=" + library.bob["id"]).status_code == 400
    assert library.client.get(f"/me/api/media/{theirs}").status_code == 404
    library.user = library.bob
    assert library.ids("limit=100") == [theirs]
    assert library.client.get(f"/me/api/media/{mine}").status_code == 404


def _statements(library: Library, query: str) -> int:
    seen: list[str] = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    with patch.object(sqlite3, "connect", connect):
        assert library.client.get(query).status_code == 200
    return len(seen)


def test_list_query_count_does_not_grow_with_the_library(library: Library) -> None:
    for index in range(8):
        library.add(library.app_a, created_at=1_700_000_000 + index)
    small = _statements(library, "/me/api/media?limit=5")
    for index in range(8, 120):
        library.add(library.app_a, created_at=1_700_000_000 + index)
    large = _statements(library, "/me/api/media?limit=5")
    assert small > 10, small  # the trace saw the requests
    assert large == small, f"{small} statements for 8 assets, {large} for 120"


def test_one_item_is_the_same_as_in_the_full_listing_and_the_others_are_not_built(library: Library, monkeypatch) -> None:
    mine = [library.add(library.app_a, created_at=1_700_000_000 + index, model=f"m{index}") for index in range(6)]
    theirs = library.add(library.app_b, created_at=1_700_000_100)
    # The same file from a second, later job, and a job that only names another file as its source.
    for request_id, made, used in (("again", mine[0], None), ("edit", f"img_{'e' * 64}", mine[1])):
        with request_source.acting_as(app_id=library.app_a["id"], person_id=library.alice["id"]):
            media_jobs.create(media_jobs.MediaJob(
                request_id=request_id, app_id=library.app_a["id"], intent="image.edit", status=media_jobs.STATUS_SUCCEEDED,
                created_at=1_700_000_200, updated_at=1_700_000_200, metadata={"source_asset_id": used},
                assets=[{"asset_id": made, "kind": "image", "model": "later"}]), path=library.jobs)
    # Files with no job: an upload of Alice's, one of Bob's, and one whose record is gone.
    uploads = {f"img_{letter * 64}": owner for letter, owner in (("a", library.alice), ("b", library.bob))}
    for asset_id in uploads:
        library.path_of(asset_id).write_bytes(_png(8, 8))
    built: list[str] = []
    real = me_media._asset_created_at
    monkeypatch.setattr(me_media, "_asset_created_at", lambda path, *rest: (built.append(str(path)), real(path, *rest))[1])

    read: list[list[dict]] = []
    recent = media_jobs.recent
    monkeypatch.setattr(media_jobs, "recent", lambda *args, **kwargs: (read.append(recent(*args, **kwargs)), read[-1])[1])

    def entries(only: str | None = None) -> list[me_media._Entry]:
        return me_media._media_entries(
            request=None, scope=me_media._member_media_scope(library.alice["id"], library.admin),
            signed_url_builder=lambda request, asset_id, mode: f"http://t/{mode}/{asset_id}",
            asset_path_resolver=library.path_of, asset_media_type_resolver=lambda asset_id, path: "image/png",
            asset_catalog_provider=lambda: [*uploads, f"img_{'c' * 64}"],
            asset_metadata_reader=lambda asset_id: {"maker_person_ids": [uploads[asset_id]["id"]]} if asset_id in uploads else {},
            admin_db_path=library.admin, media_jobs_path=library.jobs, receipts_path=library.receipts,
            prompt_memory_path=library.jobs, only=only)

    whole = {entry.asset_id: entry for entry in entries()}
    assert set(whole) == {*mine, f"img_{'e' * 64}", f"img_{'a' * 64}"} and whole[mine[0]].model == "later"
    for asset_id, entry in whole.items():
        built.clear()
        [alone] = entries(asset_id)
        assert len(built) == 1  # not one per item of the Library
        assert {job["job_id"] for job in read[-1]} == {job["job_id"] for job in read[0] if asset_id in json.dumps(job)}
        assert alone.sort_key == entry.sort_key and alone.build(True) == entry.build(True)
    for absent in (theirs, f"img_{'b' * 64}", f"img_{'c' * 64}", f"img_{'d' * 64}", mine[0][:-1], "%"):
        assert entries(absent) == []


@pytest.mark.parametrize("ascii_only", [False, True])
def test_a_job_is_found_by_text_with_other_letters_however_its_record_was_written(library: Library, ascii_only: bool) -> None:
    library.add(library.app_a, created_at=1_700_000_000)
    with sqlite3.connect(library.jobs) as conn:
        record = json.loads(conn.execute("SELECT job_json FROM media_jobs").fetchone()[0])
        record["assets"][0]["asset_id"] = "img_caf\u00e9"
        conn.execute("UPDATE media_jobs SET job_json=?", (json.dumps(record, ensure_ascii=ascii_only),))
    assert len(media_jobs.recent(mentioning="img_caf\u00e9", path=library.jobs)) == 1
    assert media_jobs.recent(mentioning="img_cafe", path=library.jobs) == []


def test_server_timing_reports_db_build_and_total(library: Library) -> None:
    library.add(library.app_a, created_at=1_700_000_000)
    header = library.client.get("/me/api/media").headers["server-timing"]
    names = [part.split(";")[0].strip() for part in header.split(",")]
    assert names == ["db", "build", "total"] and all("dur=" in part for part in header.split(","))
    assert "server-timing" in library.client.get("/me/api/jobs").headers


def test_items_carry_a_thumbnail_url_only_when_the_file_exists(library: Library) -> None:
    present = library.add(library.app_a, created_at=1_700_000_001)
    gone = library.add(library.app_a, created_at=1_700_000_000)
    library.path_of(gone).unlink()
    items = {item["asset_id"]: item for item in library.client.get("/me/api/media?limit=10").json()["assets"]}
    assert items[present]["thumbnail_url"] == f"http://t/thumb/{present}"
    assert items[gone]["thumbnail_url"] is None


# -- previews ---------------------------------------------------------------

def test_thumbnail_is_small_webp_without_metadata_and_is_made_once(tmp_path: Path) -> None:
    source = tmp_path / ("a" * 64 + ".png")
    source.write_bytes(_png())
    with patch.object(thumbnails, "_make", wraps=thumbnails._make) as make:
        first = thumbnails.thumbnail_for(source)
        again = thumbnails.thumbnail_for(source)
    assert first == again == tmp_path / "thumbs" / f"{'a' * 64}.{thumbnails.THUMB_EDGE}.webp"
    assert make.call_count == 1
    with Image.open(first) as image:
        assert image.format == "WEBP" and max(image.size) == thumbnails.THUMB_EDGE
        assert not image.getexif() and "workflow" not in image.info
    assert first.stat().st_size < source.stat().st_size / 5


def test_thumbnail_never_enlarges_and_is_remade_when_the_asset_changes(tmp_path: Path) -> None:
    source = tmp_path / ("b" * 64 + ".png")
    source.write_bytes(_png(120, 80))
    with Image.open(thumbnails.thumbnail_for(source)) as image:
        assert image.size == (120, 80)
    time.sleep(0.01)
    source.write_bytes(_png(900, 300))
    with Image.open(thumbnails.thumbnail_for(source)) as image:
        assert image.size == (thumbnails.THUMB_EDGE, 160)


def test_thumbnail_refuses_audio_and_missing_or_broken_files(tmp_path: Path) -> None:
    assert thumbnails.thumbnail_for(tmp_path / "missing.png") is None
    audio = tmp_path / "x.mp3"
    audio.write_bytes(b"ID3")
    assert thumbnails.thumbnail_for(audio) is None
    broken = tmp_path / ("c" * 64 + ".png")
    broken.write_bytes(b"not an image")
    assert thumbnails.thumbnail_for(broken) is None
    assert not (tmp_path / "thumbs").exists() or not list((tmp_path / "thumbs").glob("*.tmp"))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_video_thumbnail_comes_from_the_first_frame(tmp_path: Path) -> None:
    video = tmp_path / ("d" * 64 + ".mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=5:duration=1",
                    "-pix_fmt", "yuv420p", str(video)], check=True)
    with Image.open(thumbnails.thumbnail_for(video)) as image:
        assert max(image.size) == thumbnails.THUMB_EDGE


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_video_thumbnail_uses_the_frame_at_a_tenth_of_a_second_when_the_clip_is_that_long(tmp_path: Path) -> None:
    # Frame 0 is red, frame 1 (at 0.2 s) is blue: a 0.1 s seek must not land on frame 0.
    video = tmp_path / ("f" * 64 + ".mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:size=64x64:rate=10:duration=0.1",
                    "-f", "lavfi", "-i", "color=c=blue:size=64x64:rate=10:duration=1",
                    "-filter_complex", "[0][1]concat=n=2:v=1:a=0", "-pix_fmt", "yuv420p", str(video)], check=True)
    with Image.open(thumbnails.thumbnail_for(video)) as image:
        red, _, blue = image.convert("RGB").getpixel((32, 32))
    assert blue > red


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_video_thumbnail_falls_back_to_frame_zero_for_a_clip_shorter_than_a_tenth_of_a_second(tmp_path: Path) -> None:
    video = tmp_path / ("1" * 64 + ".mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=green:size=64x64:rate=10:duration=0.1",
                    "-pix_fmt", "yuv420p", str(video)], check=True)
    assert thumbnails.thumbnail_for(video) is not None


def test_unreadable_video_gives_no_thumbnail(tmp_path: Path) -> None:
    video = tmp_path / ("2" * 64 + ".mp4")
    video.write_bytes(b"not a video")
    assert thumbnails.thumbnail_for(video) is None


def test_removing_a_thumbnail_is_quiet_when_there_is_none(tmp_path: Path) -> None:
    source = tmp_path / ("e" * 64 + ".png")
    source.write_bytes(_png(64, 64))
    thumbnails.remove_thumbnail(source)
    made = thumbnails.thumbnail_for(source)
    thumbnails.remove_thumbnail(source)
    assert not made.exists()


# -- the signed thumbnail route ----------------------------------------------

@pytest.fixture()
def gateway_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "images"
    cache.mkdir()
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", cache)
    monkeypatch.setattr(proxy, "_image_url_signing_secret", b"test-secret")
    return cache


def _signed(asset_id: str, mode: str, *, expires: int | None = None) -> str:
    expires = expires or int(time.time()) + 600
    return f"/v1/assets/{asset_id}/thumbnail?expires={expires}&sig={proxy._sign_asset_token(asset_id, expires, mode)}"


def test_thumbnail_route_serves_cached_webp_for_a_valid_signature(gateway_cache: Path) -> None:
    asset_id = "img_" + "1" * 64
    (gateway_cache / f"{'1' * 64}.png").write_bytes(_png())
    client = TestClient(proxy.app)
    response = client.get(_signed(asset_id, thumbnails.THUMB_MODE))
    assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
    assert "max-age" in response.headers["cache-control"]
    assert len(response.content) < (gateway_cache / f"{'1' * 64}.png").stat().st_size / 5
    again = client.get(_signed(asset_id, thumbnails.THUMB_MODE), headers={"if-none-match": response.headers["etag"]})
    assert again.status_code == 304


@pytest.mark.parametrize("mode", ["none", "full", None])
def test_content_signatures_do_not_open_the_thumbnail_route(gateway_cache: Path, mode: str | None) -> None:
    asset_id = "img_" + "2" * 64
    (gateway_cache / f"{'2' * 64}.png").write_bytes(_png(64, 64))
    assert TestClient(proxy.app).get(_signed(asset_id, mode)).status_code == 403  # type: ignore[arg-type]


def test_thumbnail_route_refuses_bad_expired_and_foreign_signatures(gateway_cache: Path) -> None:
    asset_id, other = "img_" + "3" * 64, "img_" + "4" * 64
    (gateway_cache / f"{'3' * 64}.png").write_bytes(_png(64, 64))
    (gateway_cache / f"{'4' * 64}.png").write_bytes(_png(64, 64))
    client = TestClient(proxy.app)
    assert client.get(_signed(asset_id, thumbnails.THUMB_MODE, expires=int(time.time()) - 5)).status_code == 403
    assert client.get(f"/v1/assets/{asset_id}/thumbnail?expires={int(time.time()) + 60}&sig=bad").status_code == 403
    assert client.get(f"/v1/assets/{asset_id}/thumbnail?expires=soon&sig=x").status_code == 400
    # A signature made for one asset opens no other.
    foreign = _signed(other, thumbnails.THUMB_MODE).replace(other, asset_id)
    assert client.get(foreign).status_code == 403
    audio = "aud_" + "5" * 64
    (gateway_cache / f"{'5' * 64}.mp3").write_bytes(b"ID3")
    assert client.get(_signed(audio, thumbnails.THUMB_MODE)).status_code == 404


def test_thumbnail_url_is_stable_within_the_signing_window(gateway_cache: Path) -> None:
    from starlette.requests import Request
    request = Request({"type": "http", "headers": [(b"host", b"t")], "scheme": "http", "server": ("t", 80), "path": "/", "query_string": b""})
    asset_id = "img_" + "6" * 64
    first = proxy.build_signed_asset_url(request, asset_id, thumbnails.THUMB_MODE)
    assert first == proxy.build_signed_asset_url(request, asset_id, thumbnails.THUMB_MODE)
    assert "/thumbnail?expires=" in first and "md=" not in first
    expires = int(first.split("expires=")[1].split("&")[0])
    assert proxy.image_signed_url_ttl() <= expires - time.time() <= 2 * proxy.image_signed_url_ttl()


def test_family_pages_and_changes_without_a_folder_change(tmp_path, monkeypatch):
    family = Family(tmp_path / "family", 31, 11)
    ids = family.ids
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", family.images)
    alice, bob = family.people
    viewer = alice

    def session(_request):
        return AdminSession(subject=viewer, email="fixture@example.test", role="none",
                            issued_at=time.time(), expires_at=time.time() + 3600)

    def metadata_path(ident):
        return family.images / (ident[4:] + ".meta.json")

    app = FastAPI()
    app.add_middleware(request_connections.RequestConnectionsMiddleware)
    app.include_router(me_media.create_me_media_router(
        session_provider=session, asset_deleter=me_media.conservative_asset_deleter(
            metadata_reader=family.sidecar, asset_path_resolver=family.path,
            metadata_path_resolver=metadata_path, prompt_memory_path=family.jobs,
            metadata_writer=lambda ident, data: metadata_path(ident).write_text(json.dumps(data)),
        ), **{**family.providers(), "asset_metadata_reader": proxy._read_asset_metadata},
    ))
    url = "/me/api/media"
    with TestClient(app) as client:
        def page(**params):
            response = client.get(url, params=params)
            assert response.status_code == 200
            return response.json()

        first = page()
        opened = []
        real_open = Path.open

        def count_open(path, *args, **kwargs):
            if path.name.endswith(".meta.json"):
                opened.append(path)
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", count_open):
            assert first == page() == family.page()
            assert opened == []
        assets = first["assets"] + page(cursor=first["next_cursor"])["assets"]
        assert len(assets) == len({a["id"] for a in assets}) == 31
        assert assets[0]["id"] == ids["upload"]  # Embedded date overrides claim time.
        assert {a["id"] for a in assets} & set(ids.values()) == {ids["video"], ids["upload"], ids["output"]}
        assert [a["job_id"] for a in page(q="MOONLIT")["assets"]] == ["job_1"]
        for name in ("poster", "input"):
            assert client.get(f"{url}/{ids[name]}").status_code == 200

        viewer = bob
        theirs = page()["assets"]
        assert len(theirs) == 12
        assert {a["id"] for a in theirs} & set(ids.values()) == {ids["deleted"]}
        assert client.get(f"{url}/{ids['video']}").status_code == 404

        # A different maker, same names, directory timestamp and SQLite databases.
        viewer = alice
        upload = ids["upload"]
        edited = proxy._read_asset_metadata(upload)
        edited["maker_person_ids"].clear()
        edited["claims"]["user:" + alice]["name"] = "changed"
        note = family.sidecar(upload)
        assert note["maker_person_ids"] == [alice]
        assert note["claims"]["user:" + alice]["name"] == "upload"
        before = family.images.stat().st_mtime_ns
        original = metadata_path(upload).stat()
        note["maker_person_ids"] = [bob]
        metadata_path(upload).write_text(json.dumps(note))
        assert metadata_path(upload).stat().st_size == original.st_size
        assert family.images.stat().st_mtime_ns == before
        assert upload not in {a["id"] for a in page(limit=100)["assets"]}
        viewer = bob
        assert page()["assets"][0]["id"] == upload

        # An atomic replacement can preserve both length and modification time.
        previous = metadata_path(upload).stat()
        note["maker_person_ids"] = [alice]
        proxy._write_asset_metadata(upload, note)
        os.utime(metadata_path(upload), ns=(previous.st_atime_ns, previous.st_mtime_ns))
        assert metadata_path(upload).stat().st_ino != previous.st_ino
        assert upload not in {a["id"] for a in page()["assets"]}

        # Changing only a picture's tags can bring an old job onto the first page.
        before = family.images.stat().st_mtime_ns
        viewer = alice
        old = next(a for a in reversed(assets) if a["job_id"] and a["kind"] == "image")
        path = family.path(old["id"])
        original_png = path.read_bytes()
        path.write_bytes(media_metadata.embed_png_text(original_png, {
            provenance.PROVENANCE_KEY: json.dumps({"created_at": "2029-01-01T00:00:00Z"})}))
        assert family.images.stat().st_mtime_ns == before
        assert page(limit=1)["assets"][0]["id"] == old["id"]
        # The same path, size and modification time can refer to a replacement picture.
        previous = path.stat()
        replacement = tmp_path / "replacement.png"
        replacement.write_bytes(media_metadata.embed_png_text(original_png, {
            provenance.PROVENANCE_KEY: json.dumps({"created_at": "2009-01-01T00:00:00Z"})}))
        assert replacement.stat().st_size == previous.st_size
        os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        replacement.replace(path)
        assert page(limit=1)["assets"][0]["id"] == upload

        # Removing the output makes its input visible immediately.
        assert client.delete(f"{url}/{ids['output']}").status_code == 200
        after = {a["id"] for a in page(limit=100)["assets"]}
        assert ids["output"] not in after and ids["input"] in after


def test_library_checks_only_relevant_sidecars_twice(tmp_path):
    family = Family(tmp_path / "family", 31, 100)
    family.add_api_files(50, 8, shared=5)
    with patch.object(family, "sidecar", wraps=family.sidecar) as read:
        actual = family.page()
    # Nobody else's files or unclaimed files need a second lookup. Only the
    # candidate uploads and the files on the page can need a full sidecar.
    assert read.call_count <= len(actual["assets"]) + 10
    # A caller with independent providers gets the complete catalog and does
    # the same candidate check using its own reader.
    providers = family.providers()
    providers["asset_catalog_provider"] = me_media.create_asset_catalog_provider(family.images)
    with patch.object(family, "providers", return_value=providers):
        assert family.page() == actual


def test_page_parses_dates_once_and_only_for_matching_items(library: Library):
    for index in range(5):
        library.add(library.app_a, created_at=1_700_000_000 + index, model="one")
    url = "/me/api/media"
    with patch.object(me_media, "_date_to_epoch", wraps=me_media._date_to_epoch) as parse:
        result = library.client.get(url, params={"limit": 1, "date_from": "2023-11-14", "end": "2023-11-14"})
        assert result.status_code == 200 and result.json()["has_more"]
        assert parse.call_count == 2
    assert library.client.get(url, params={"model": "none", "start": "bad"}).status_code == 200
    assert library.client.get(url, params={"model": "one", "start": "bad"}).status_code == 400
    assert library.client.get(url, params={"start": "2025-01-01", "end": "bad"}).status_code == 200


def test_files_without_jobs_share_receipt_queries_and_keep_the_maker_check(tmp_path):
    def measure(count):
        family = Family(tmp_path / str(count), 12, 6)
        family.add_api_files(count, 8, shared=5)
        opens, reads = [], []
        connect = receipt_store.connect

        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            opens.append(1)
            conn.set_trace_callback(lambda sql: reads.append(sql) if "FROM receipts WHERE request_id" in sql else None)
            return conn

        # A GET shares connections. Background callers get the same bounded number of batches.
        with patch.object(receipt_store, "connect", traced):
            page = family.page(b"limit=100")
            scoped = len(opens), len(reads)
            opens.clear()
            reads.clear()
            assert me_media._list_media(
                Request({"type": "http", "query_string": b"limit=100"}),
                scope=me_media._member_media_scope(family.people[0], family.admin), **family.providers(),
            ) == page
        assert len(page["assets"]) == count + 12
        assert len(family.page(b"limit=100", person=1)["assets"]) == 6 + 1 + 8
        return scoped, (len(opens), len(reads))

    assert measure(8) == measure(80) == ((1, 3), (3, 3))


def test_one_library_item_checks_only_its_own_files(tmp_path, monkeypatch):
    family = Family(tmp_path / "family", 20, 10)
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", family.images)
    providers = family.providers()
    providers.pop("signed_url_builder")
    providers.update(asset_metadata_reader=proxy._read_asset_metadata, asset_path_resolver=proxy.asset_cache_path)
    alice, bob = family.people
    upload = family.ids["upload"]
    with (patch.object(me_media.LibraryCatalog, "scan", side_effect=AssertionError("scanned the whole catalog")),
          patch.object(me_media.prompt_memory, "get_person_prompts", side_effect=AssertionError("read all prompts")),
          patch.object(admin_store, "list_audit", wraps=admin_store.list_audit) as audit):
        assert me_media.owned_library_asset(alice, upload, **providers)["id"] == upload
        assert audit.call_args.kwargs["target_id"] == upload
        assert me_media.owned_library_asset(alice, family.ids["video"], **providers)["prompt"] == "Moonlit river"
        assert me_media.owned_library_asset(alice, family.ids["deleted"], **providers) is None
        assert me_media.owned_library_asset(bob, upload, **providers) is None
        assert me_media.owned_library_asset(alice, "aud_" + upload[4:], **providers) is None
        note = proxy._read_asset_metadata(upload)
        del note["asset_id"]
        proxy._write_asset_metadata(upload, note)
        assert me_media.owned_library_asset(alice, upload, **providers)["id"] == upload


def test_unstamped_uploads_use_receipt_makers_before_loading_full_receipts(tmp_path):
    family = Family(tmp_path / "family", 12, 6)
    alice, bob = family.people
    shared = family.apps[2]
    receipts = {
        "shared": (shared, None),
        "other": (None, bob),
        "unknown": (None, None),
        "mine": (None, alice),
        "personal": (family.apps[1], None),
        "invalid": (None, bob),
        "nul": (None, bob),
        "huge": (None, bob),
    }
    for key, (app, maker) in receipts.items():
        receipt_store.record(RouteReceipt(
            protocol="openai.images", intent="image.generate", path="/v1/images/generations",
            request_id=key, app_id=app, maker_person_id=maker, status="succeeded",
        ), path=family.receipts)
    with sqlite3.connect(family.receipts) as db:
        db.execute("UPDATE receipts SET receipt_json='bad' WHERE request_id='invalid'")
        db.execute("UPDATE receipts SET receipt_json=receipt_json || char(0) || 'x' WHERE request_id='nul'")
        db.execute("UPDATE receipts SET receipt_json=? WHERE request_id='huge'", ('{"app_id":' + "9" * 5000 + "}",))
    expected = set()
    cases = [("shared", None, False), ("other", None, False), ("unknown", None, True),
             ("mine", None, True), ("personal", None, False), ("gone", None, True),
             ("invalid", None, True), ("nul", None, True), ("huge", None, True), ("mine", "other", False), ("other", "mine", True)]
    for i, (key, embedded, visible) in enumerate(cases * 4):
        digest = f"{i:064x}"
        ident = "img_" + digest
        picture = _png(8, 8)
        if embedded:
            picture = media_metadata.embed_png_text(picture, {
                provenance.PROVENANCE_KEY: json.dumps({"request_id": embedded})})
        family.path(ident).write_bytes(picture)
        note = {"asset_id": ident, "owner_key_hashes": ["user:" + alice], "origin": {"request_id": key}}
        text = json.dumps(note)
        if key == "gone":  # too deep for an ordinary copy
            text = text[:-1] + ', "x": ' + "[" * 900 + "]" * 900 + "}"
        (family.images / (digest + ".meta.json")).write_text(text)
        if visible:
            expected.add(ident)

    with patch.object(receipt_store, "get_many", wraps=receipt_store.get_many) as full:
        result = family.page(b"limit=100")
    assert len(result["assets"]) == 12 + len(expected)
    assert expected <= {entry["id"] for entry in result["assets"]}
    fetched = {key for call in full.call_args_list for key in call.args[0]}
    assert "mine" in fetched and not fetched.intersection({"shared", "other", "personal"})
    with patch.object(receipt_store, "maker_facts", side_effect=receipt_store.get_many):
        assert family.page(b"limit=100") == result
