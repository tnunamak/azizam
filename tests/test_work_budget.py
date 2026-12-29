"""Work budgets: a request's SQLite statements and subprocesses must not grow with the data.

Counts, not seconds: a count is the same on a loaded host and on a fast one. Each
test runs one request at a small and a large data size. Equal counts mean no
per-item query or probe; a bounded count keeps the constant part honest.
(docs/design/TEST_STRATEGY.md; scripts/perf/ measures the same counts on real data.)
"""
from __future__ import annotations

import json
import random
import sqlite3
import time
from unittest.mock import patch
from tests.support.app_keys import accountable_person
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway import admin_store, me_media, media_jobs, ownership, receipt_store
from gateway.admin_oidc import AdminSession
from gateway.receipts import RouteReceipt
from tests.support.work import count_work


class UsageFixture:
    """Alice's apps and audio assets: each asset has a job, a receipt, a file and a sidecar."""

    def __init__(self, root: Path) -> None:
        self.cache = root / "cache"
        self.cache.mkdir()
        self.admin, self.jobs, self.receipts = root / "admin.db", root / "jobs.db", root / "receipts.db"
        admin_store.init_db(self.admin)
        media_jobs.init_db(self.jobs)
        receipt_store.init_db(self.receipts)
        self.alice = admin_store.upsert_oidc_user("iss", "alice", email="alice@example.test", path=self.admin)
        self.apps = [admin_store.create_app(f"App {n}", kind="personal", owner_user_id=self.alice["id"],
                                             access_plan="person", path=self.admin)
                     for n in range(3)]
        self.count = 0
        self.assets: list[str] = []
        app = FastAPI()
        app.include_router(me_media.create_me_media_router(
            session_provider=lambda request: AdminSession(
                subject=self.alice["id"], email=self.alice["email"], role="none",
                issued_at=time.time(), expires_at=time.time() + 3600),
            signed_url_builder=lambda request, asset_id, mode: f"http://t/{mode}/{asset_id}",
            asset_path_resolver=lambda asset_id: self.cache / f"{asset_id.split('_', 1)[1]}.mp3",
            asset_media_type_resolver=lambda asset_id, path: "audio/mpeg",
            asset_deleter=lambda asset_id, **_: False,
            asset_catalog_provider=lambda: list(self.assets),
            asset_metadata_reader=lambda asset_id: {
                "owner_key_hashes": [ownership.principal_key("app", self.apps[0]["id"])]},
            admin_db_path=self.admin, media_jobs_path=self.jobs,
            receipts_path=self.receipts, prompt_memory_path=self.jobs,
        ))
        self.client = TestClient(app)

    def add_audio(self, *, with_job: bool = True) -> str:
        self.count += 1
        asset_id = f"aud_{self.count:064x}"
        request_id = f"req_{self.count}"
        now = int(time.time())
        (self.cache / f"{self.count:064x}.mp3").write_bytes(b"not really audio")
        self.assets.append(asset_id)
        if with_job:
            app = self.apps[self.count % len(self.apps)]
            receipt_store.record(RouteReceipt(
                protocol="openai.audio", intent="audio.generate", path="/v1/audio/generate",
                request_id=request_id, app_id=app["id"], requested_model="music", resolved_model="music",
                status="succeeded", accepted_at_ms=now * 1000,
            ), path=self.receipts)
            media_jobs.create(media_jobs.MediaJob(
                request_id=request_id, intent="audio.generate", status=media_jobs.STATUS_SUCCEEDED,
                created_at=now, updated_at=now, progress=100,
                assets=[{"asset_id": asset_id, "kind": "audio", "model": "music"}],
            ), path=self.jobs)
        return asset_id

    def usage(self):
        response = self.client.get("/me/api/usage/summary")
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture()
def usage(tmp_path: Path) -> UsageFixture:
    me_media._EMBEDDED_MEMO.clear()
    return UsageFixture(tmp_path)


def test_usage_summary_work_does_not_grow_with_the_assets(usage: UsageFixture) -> None:
    for _ in range(6):
        usage.add_audio()
    with count_work() as small:
        body = usage.usage()
    for _ in range(54):
        usage.add_audio()
    with count_work() as large:
        grown = usage.usage()
    assert body["media_count"] == 6 and grown["media_count"] == 60
    assert small.statements > 10, small  # the counter saw the request
    assert large.statements == small.statements, f"{small.statements} statements for 6 assets, {large.statements} for 60"
    assert large.processes == small.processes == 0, (small.commands, large.commands)


def test_usage_summary_does_not_probe_files_that_a_job_already_describes(usage: UsageFixture) -> None:
    for _ in range(5):
        usage.add_audio()
    with count_work() as work:
        usage.usage()
    assert work.processes == 0, work.commands


def test_usage_summary_probes_a_file_no_job_knows_once(usage: UsageFixture) -> None:
    usage.add_audio(with_job=False)
    with count_work() as first:
        usage.usage()
    with count_work() as again:
        usage.usage()
    assert first.processes == 1 and again.processes == 0, (first.commands, again.commands)


# -- category gate: one store read per read request ----------------------------

def test_category_gate_asks_the_store_once_per_read_request(tmp_path: Path) -> None:
    from gateway import category_enforcement, request_connections
    from gateway.policy import PolicyRequest
    from tests.test_category_enforcement import Identity, _activate, _snapshot

    path = tmp_path / "categories.db"
    _activate(path, _snapshot())
    category_enforcement.configure(path)
    try:
        request = PolicyRequest(protocol="openai.images", intent="image.generate", workflow="flux")
        who = Identity("mia", "family-app")

        def checks(count: int) -> int:
            with count_work() as work, request_connections.request_scope():
                for _ in range(count):
                    category_enforcement.visible(who, request)
            return work.statements

        checks(1)  # opens the gate's own watch connection
        few, many = checks(2), checks(200)
        assert many == few, f"{few} statements for 2 checks in one read request, {many} for 200"
        # An activation made after the request started is seen by the next one.
        with request_connections.request_scope():
            category_enforcement.visible(who, request)
        from gateway.category_api import snapshot_to_json
        from gateway.category_store import CategoryStore

        store = CategoryStore(path)
        base = store.get_active().revision
        later = store.create_candidate(snapshot_to_json(_snapshot(value="adult")), base, "owner-1", "tighten")
        store.activate(later.revision, base)
        with request_connections.request_scope():
            assert category_enforcement.visible(who, request) is False
    finally:
        category_enforcement.configure(None)


# -- provider presets: parsed once, again only when a file changes ---------------

def test_provider_catalog_is_parsed_once_until_a_file_changes(tmp_path: Path) -> None:
    from unittest.mock import patch

    import yaml

    from gateway import provider_catalog

    source = provider_catalog.CATALOG_DIR
    for file in source.glob("*.yml"):
        (tmp_path / file.name).write_text(file.read_text(encoding="utf-8"), encoding="utf-8")
    with patch.object(yaml, "safe_load", wraps=yaml.safe_load) as parse:
        first = provider_catalog.load_provider_catalog(tmp_path)
        parsed = parse.call_count
        again = provider_catalog.load_provider_catalog(tmp_path)
        assert parse.call_count == parsed > 0 and again == first
        victim = next(tmp_path.glob("*.yml"))
        victim.write_text(victim.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
        provider_catalog.load_provider_catalog(tmp_path)
        assert parse.call_count == parsed * 2


# -- categories API: the store is integrity-checked once per file ------------------

def test_categories_api_checks_the_store_file_once(tmp_path: Path) -> None:
    import sqlite3
    from unittest.mock import patch

    from gateway import category_api

    path = tmp_path / "categories.db"
    category_api._VERIFIED_STORES.clear()
    seen: list[str] = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.set_trace_callback(seen.append)
        return connection

    with patch.object(sqlite3, "connect", connect):
        for _ in range(5):
            category_api._verified_store(path)
    assert sum("integrity_check" in statement for statement in seen) == 1, seen
    path.unlink()  # a replaced file is a new file and is checked again
    with patch.object(sqlite3, "connect", connect):
        category_api._verified_store(path)
        category_api._verified_store(path)
    assert sum("integrity_check" in statement for statement in seen) == 2


# -- credential use stamp: a key used inside the interval does not write -------------

def test_a_busy_key_is_stamped_once_per_interval(tmp_path: Path) -> None:
    import sqlite3
    from unittest.mock import patch

    db = tmp_path / "admin.db"
    admin_store.init_db(db)
    user = admin_store.upsert_oidc_user("iss", "u", email="u@example.test", path=db)
    app = admin_store.create_app("A", kind="personal", owner_user_id=user["id"], access_plan="person", path=db)
    key = admin_store.create_credential_hash(
        subject_kind="app", subject_id=app["id"], app_id=app["id"], hash="h" * 64, prefix="masked", path=db, created_by=accountable_person(db, app["id"]))
    seen: list[str] = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.set_trace_callback(seen.append)
        return connection

    with patch.object(sqlite3, "connect", connect):
        results = [admin_store.touch_credential_last_used(key["id"], now=5000 + n, path=db) for n in range(30)]
        later = admin_store.touch_credential_last_used(key["id"], now=5000 + 90, path=db)
    assert results.count(True) == 1 and later is True
    writes = [statement for statement in seen if statement.startswith("UPDATE credentials")]
    assert len(writes) == 2, f"{len(writes)} UPDATEs for 31 uses in two intervals"


# -- request scope: which GET paths share one connection per store ------------------

@pytest.mark.parametrize(("path", "scoped"), [
    ("/me/api/home", True),
    ("/me/api/media/aud_x/download", True),  # a JSON document with a signed link, not bytes
    ("/openai/v1/models", True),
    ("/anthropic/v1/models", True),
    ("/gateway/v1/receipts", True),
    ("/v1/assets/aud_x/content", False),  # streams a file: no connection is held for its length
    ("/v1/audio/voices/v/sample", False),
    ("/admin/api/status", True),
    ("/health", False),
])
def test_which_get_paths_get_a_request_scope(path: str, scoped: bool) -> None:
    from gateway import request_connections

    seen: list[bool] = []

    async def app(scope, receive, send):
        seen.append(request_connections.active())

    import asyncio

    asyncio.run(request_connections.RequestConnectionsMiddleware(app)(
        {"type": "http", "method": "GET", "path": path}, None, None))
    assert seen == [scoped], path


def test_a_write_started_in_the_context_of_a_read_does_not_get_the_answers_the_read_remembered() -> None:
    import asyncio

    from gateway import request_connections

    seen: list[str] = []

    async def app(scope, receive, send):
        seen.append(request_connections.memo("rules", lambda: scope["method"]))
        if scope["method"] == "GET":
            await asyncio.create_task(middleware({**scope, "method": "POST"}, None, None))
            seen.append(request_connections.memo("rules", lambda: "asked again"))

    middleware = request_connections.RequestConnectionsMiddleware(app)
    asyncio.run(middleware({"type": "http", "method": "GET", "path": "/v1/models"}, None, None))
    assert seen == ["GET", "POST", "GET"]


# -- PNG provenance: the text chunks are found without reading the picture -----------

def _png_with(text_before: dict[str, str], text_after: dict[str, str], idat: int = 1000) -> bytes:  # idat: noise bytes
    import struct
    import zlib

    from gateway import media_metadata

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    body = media_metadata._PNG_SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    for key, value in text_before.items():
        body += media_metadata._make_png_text_chunk(key, value)
    body += chunk(b"IDAT", zlib.compress(__import__("os").urandom(idat)))
    for key, value in text_after.items():
        body += media_metadata._make_png_text_chunk(key, value)
    return body + chunk(b"IEND", b"")


@pytest.mark.parametrize("before,after", [
    ({}, {}), ({"azizam": "a"}, {}), ({}, {"azizam": "late"}), ({"a": "1", "b": "2"}, {"a": "3"}),
    ({"é": "ü"}, {"long": "x" * 5000}),
])
def test_png_text_chunks_from_a_path_equal_those_of_the_bytes(tmp_path: Path, before, after) -> None:
    from gateway import media_metadata

    path = tmp_path / "x.png"
    path.write_bytes(_png_with(before, after))
    assert media_metadata.png_text_chunks_from_path(path) == media_metadata.png_text_chunks(path.read_bytes())


def test_png_text_chunks_from_a_path_fail_like_the_bytes_on_a_truncated_file(tmp_path: Path) -> None:
    from gateway import media_metadata

    whole = _png_with({"azizam": "a"}, {})
    for cut in (len(whole) - 5, len(whole) - 40, 20, 8):
        path = tmp_path / f"cut{cut}.png"
        path.write_bytes(whole[:cut])
        try:
            expected = media_metadata.png_text_chunks(whole[:cut])
        except media_metadata.MediaMetadataError:
            with pytest.raises(media_metadata.MediaMetadataError):
                media_metadata.png_text_chunks_from_path(path)
        else:
            assert media_metadata.png_text_chunks_from_path(path) == expected
    notpng = tmp_path / "n.png"
    notpng.write_bytes(b"GIF89a....")
    assert media_metadata.png_text_chunks_from_path(notpng) == {}


def test_reading_provenance_does_not_read_the_picture(tmp_path: Path) -> None:
    import builtins
    from unittest.mock import patch

    from gateway import media_metadata

    path = tmp_path / "big.png"
    path.write_bytes(_png_with({"azizam": "kept"}, {}, idat=2_000_000))
    real_open, read = builtins.open, [0]

    class Counting:
        def __init__(self, handle):
            self._handle = handle

        def read(self, n=-1):
            data = self._handle.read(n)
            read[0] += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

    def opener(file, *args, **kwargs):
        handle = real_open(file, *args, **kwargs)
        return Counting(handle) if str(file) == str(path) else handle

    with patch.object(builtins, "open", opener):
        assert media_metadata.png_text_chunks_from_path(path) == {"azizam": "kept"}
    assert read[0] < 300, f"read {read[0]} bytes of a {path.stat().st_size}-byte picture"


# -- service checks: one TLS context, and a kept answer instead of a new connection --

def test_a_client_for_a_service_check_builds_no_certificate_context() -> None:
    import ssl
    from unittest.mock import patch

    import httpx

    import proxy

    built: list[int] = []
    real = ssl.create_default_context

    def spy(*args, **kwargs):
        built.append(1)
        return real(*args, **kwargs)

    with patch.object(ssl, "create_default_context", spy):
        contexts = {id(proxy.tls_context()) for _ in range(5)}
        for _ in range(5):
            httpx.AsyncClient(verify=proxy.tls_context())
    assert len(contexts) == 1 and built == [], "a check built its own certificate context"


def test_a_service_resource_check_is_kept_until_it_expires_or_its_settings_change(monkeypatch) -> None:
    import asyncio

    import proxy

    config = {"port": 9}
    probes: list[dict] = []

    async def probe(bcfg):
        probes.append(dict(bcfg))
        return {"status": "available"}

    now = [1000.0]
    monkeypatch.setattr(proxy, "_service_resource_probe_config", lambda service_id: dict(config))
    monkeypatch.setattr(proxy, "_probe_service_resource_fact", probe)
    monkeypatch.setattr(proxy.time, "monotonic", lambda: now[0])
    ask = lambda: asyncio.run(proxy._service_resource_runtime_fact("svc"))  # noqa: E731
    assert [ask() for _ in range(5)] == [{"status": "available"}] * 5 and len(probes) == 1
    now[0] += proxy._HEALTH_EVIDENCE_TTL_S + 1
    ask()
    assert len(probes) == 2, "an expired answer was reused"
    config["port"] = 10
    ask()
    assert len(probes) == 3, "an answer was reused after the service's settings changed"


# -- asset files: listed once until the directory changes ------------------------------

def _asset_dir(tmp_path: Path, count: int) -> Path:
    import json
    import os

    cache = tmp_path / "assets"
    cache.mkdir()
    for n in range(count):
        digest = f"{n:064x}"
        (cache / f"{digest}.mp3").write_bytes(b"x")
        (cache / f"{digest}.meta.json").write_text(json.dumps({"asset_id": f"aud_{digest}"}), encoding="utf-8")
    old = 1_700_000_000
    os.utime(cache, (old, old))  # a directory that settled long ago
    return cache


def test_the_asset_catalog_reads_each_sidecar_once_until_the_directory_changes(tmp_path: Path) -> None:
    import os
    from pathlib import Path as P
    from unittest.mock import patch

    from gateway import directory_index, me_media

    directory_index.forget()
    cache = _asset_dir(tmp_path, 40)
    catalog = me_media.create_asset_catalog_provider(cache)
    reads: list[str] = []
    real = P.open

    def counting(self, *args, **kwargs):
        reads.append(self.name)
        return real(self, *args, **kwargs)

    with patch.object(P, "open", counting):
        first = catalog()
        after_first = len(reads)
        for _ in range(5):
            assert catalog() == first
        assert len(reads) == after_first == 40, f"{len(reads)} sidecar reads for 6 catalog calls"
        digest = f"{99:064x}"  # a new asset appears; the directory's time moves on
        (cache / f"{digest}.mp3").write_bytes(b"x")
        (cache / f"{digest}.meta.json").write_text('{"asset_id": "aud_%s"}' % digest, encoding="utf-8")
        os.utime(cache, (1_700_000_100, 1_700_000_100))
        assert f"aud_{digest}" in catalog() and len(catalog()) == 41


def test_a_directory_that_just_changed_is_listed_again_not_trusted(tmp_path: Path) -> None:
    from gateway import directory_index

    directory_index.forget()
    cache = tmp_path / "fresh"
    cache.mkdir()
    (cache / "a").write_bytes(b"x")
    assert directory_index.names(cache) is None  # changed a moment ago: the caller checks the files itself
    import os
    os.utime(cache, (1_700_000_000, 1_700_000_000))
    assert directory_index.names(cache) == frozenset({"a"})
    assert directory_index.names(tmp_path / "missing") is None


def test_a_request_asks_the_filesystem_for_a_directory_once_even_while_files_arrive(tmp_path: Path) -> None:
    from unittest.mock import patch

    from gateway import directory_index, me_media

    directory_index.forget()
    cache = _asset_dir(tmp_path, 40)
    (cache / "new.png").write_bytes(b"x")  # the directory changed a moment ago
    catalog = me_media.create_asset_catalog_provider(cache)
    asked: list[str] = []
    real = directory_index._current
    with patch.object(directory_index, "_current", lambda directory: asked.append(str(directory)) or real(directory)):
        with directory_index.held():
            first = directory_index.names(cache)
            (cache / "later.png").write_bytes(b"x")
            with directory_index.held():
                assert all(directory_index.names(cache) is first for _ in range(100))
            assert first is not None and "new.png" in first and "later.png" not in first
            assert directory_index.names(tmp_path / "missing") is None
            assert len(asked) == 2 and len(catalog()) == 40
        assert directory_index.names(cache) is None, "outside the block nothing is kept"
        # Unchanged sidecars are reused even when other files appear and disappear.
        with patch.object(Path, "open", side_effect=AssertionError("a sidecar was read again")), directory_index.held():
            (cache / "later.png").unlink()
            assert len(catalog()) == 40


def test_finding_an_asset_file_costs_no_probe_once_the_directory_is_listed(tmp_path: Path, monkeypatch) -> None:
    from pathlib import Path as P
    from unittest.mock import patch

    import proxy
    from gateway import directory_index

    directory_index.forget()
    cache = _asset_dir(tmp_path, 30)
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", cache)
    probes: list[str] = []
    real = P.exists

    def counting(self, *args, **kwargs):
        probes.append(self.name)
        return real(self, *args, **kwargs)

    joined = []
    join = P.__truediv__

    def join_path(self, name):
        if self == cache:
            joined.append(name)
        return join(self, name)

    with patch.object(P, "exists", counting), patch.object(P, "__truediv__", join_path):
        found = [proxy.asset_cache_path(f"aud_{n:064x}") for n in range(30)]
        found += [proxy.asset_cache_path(f"aud_{n:064x}") for n in range(30)]
    assert [path.name for path in found[:30]] == [f"{n:064x}.mp3" for n in range(30)]
    assert joined == [path.name for path in found], "only build paths for the chosen files"
    assert probes == [], f"{len(probes)} exists() probes for 60 lookups"
    first_suffix = proxy._ASSET_SUFFIXES_BY_KIND["aud"][0]
    assert proxy.asset_cache_path(f"aud_{12345:064x}").name == f"{12345:064x}{first_suffix}"  # absent: the first candidate


# -- setup progress: the newest external request is found without scanning the history -----

def _external_evidence_steps(path: Path, rows: int) -> tuple[dict, int]:
    import sqlite3
    from unittest.mock import patch

    from gateway import home_api, sqlite_startup

    steps = [0]
    real = sqlite_startup.connect_readonly

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1) or 0, 100)
        return connection

    receipt_store.init_db(path)
    for n in range(rows):
        source = "gateway-ui" if n < rows - 5 else "app"  # the newest few are an external app's
        receipt_store.record(RouteReceipt(
            protocol="openai.chat", intent="chat", path="/v1/chat/completions", request_id=f"req_ext_{rows}_{n}",
            requested_model="m", resolved_model="m", status="succeeded", source_kind=source,
            accepted_at_ms=(1_700_000_000 + n) * 1000,
        ), path=path, created_at=1_700_000_000 + n)
    with patch.object(sqlite_startup, "connect_readonly", connect):
        evidence, unattributed = home_api._external_client_evidence(path)
    return {**evidence, "unattributed": unattributed}, steps[0]


def test_the_newest_external_request_is_found_in_constant_work(tmp_path: Path) -> None:
    small, small_steps = _external_evidence_steps(tmp_path / "small.db", 200)
    large, large_steps = _external_evidence_steps(tmp_path / "large.db", 4000)
    assert small["recorded"] and large["recorded"]
    assert small["observed_at_s"] == 1_700_000_000 + 199 and large["observed_at_s"] == 1_700_000_000 + 3999
    assert large_steps <= small_steps + 5, f"{small_steps} steps for 200 receipts, {large_steps} for 4000"


# -- receipt queries: the plan must not read every top-level receipt ---------------------

def test_receipt_queries_use_the_created_at_index_not_the_parent_index(tmp_path: Path) -> None:
    import time as _time

    from gateway import availability

    db = tmp_path / "receipts.db"
    receipt_store.init_db(db)
    now = int(_time.time())
    for n in range(300):
        receipt_store.record(RouteReceipt(
            protocol="openai.chat", intent="chat", path="/v1/chat/completions", request_id=f"req_plan_{n}",
            requested_model="m", resolved_model="m", status="succeeded", accepted_at_ms=(now - n) * 1000,
        ), path=db, created_at=now - n)
    seen: list[str] = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.set_trace_callback(seen.append)
        return connection

    with patch.object(sqlite3, "connect", connect):
        for limit in (1, 3, 5, 50):  # the planner has chosen differently for different limits
            receipt_store.recent(limit=limit, path=db)
        availability.evidence_from_receipt_store(db)
    queries = [statement for statement in seen if "FROM receipts" in statement and "parent_request_id" in statement]
    assert len(queries) >= 5, queries
    with sqlite3.connect(db) as conn:
        for statement in queries:
            plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement))
            assert "receipts_parent" not in plan, f"reads every top-level receipt: {statement[:90]} -> {plan}"
            assert "receipts_created_at" in plan, plan


def test_a_persons_newest_requests_are_found_without_reading_everybodys(tmp_path, monkeypatch):
    """What a person made, through their apps, their keys or any app, comes from an index: never from every receipt."""
    db = tmp_path / "receipts.db"
    receipt_store.init_db(db)
    apps, keys, people = [f"app_{n}" for n in range(4)], [f"hash_{n}" for n in range(4)], ["usr_a", "usr_b"]
    now, pick, rows = int(time.time()), random.Random(7), []
    for n in range(240):
        row = {"request_id": f"req_{n:03d}", "app_id": pick.choice([*apps, None]), "owner_key_hash": pick.choice([*keys, None]),
               "maker_person_id": pick.choice([*people, None]), "parent_request_id": pick.choice([None, None, "req_000"])}
        rows.append({**row, "created_at": now - pick.randrange(90)})  # many share a second: the id decides
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO receipts(request_id, created_at, app_id, parent_request_id, receipt_json) VALUES (?,?,?,?,?)",
                         (row["request_id"], rows[-1]["created_at"], row["app_id"], row["parent_request_id"], json.dumps(row)))
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO receipts(request_id, created_at, app_id, receipt_json) VALUES ('req_bad', ?, 'app_other', '{')", (now + 5,))
    rows.sort(key=lambda row: (row["created_at"], row["request_id"]), reverse=True)

    def expected(limit, app_ids=(), owner_key_hashes=(), include_null_app_id=False, maker_person_id=None, outer_only=True):
        owned = [row for row in rows if (not (app_ids or owner_key_hashes or include_null_app_id))
                 or row["app_id"] in app_ids or row["owner_key_hash"] in owner_key_hashes
                 or include_null_app_id and row["app_id"] is None]
        return [row["request_id"] for row in owned if (maker_person_id is None or row["maker_person_id"] == maker_person_id)
                and not (outer_only and row["parent_request_id"])][:limit]

    scopes = [{"app_ids": apps[:1]}, {"owner_key_hashes": keys[:2]}, {"app_ids": apps[1:3], "owner_key_hashes": keys[2:]},
              {"app_ids": [*apps, "app_none"], "owner_key_hashes": keys, "include_null_app_id": True},
              {"maker_person_id": "usr_a"}, {"app_ids": apps[:2], "owner_key_hashes": keys[:1], "maker_person_id": "usr_b"},
              {"app_ids": apps[:2], "outer_only": False}]
    seen: list[str] = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.set_trace_callback(seen.append)
        return connection

    def check():
        for scope in scopes:
            for limit in (1, 7, 500):
                found = [row["request_id"] for row in receipt_store.recent(limit=limit, path=db, **scope)]
                assert found == expected(limit, **scope), (scope, limit)

    with patch.object(sqlite3, "connect", connect):
        check()
    queries = [statement for statement in seen if "SELECT receipt_json, created_at FROM receipts" in statement]
    assert len(queries) == 3 * len(scopes)
    with sqlite3.connect(db) as conn:
        for statement in queries:
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
            assert not [step for step in plan if step.startswith("SCAN receipts")], (statement[:200], plan)
    monkeypatch.setattr(receipt_store, "_MAX_OWNER_WALKS", 1)  # a person with very many apps and keys: slower, never different
    check()


def test_unusual_asset_suffixes_cost_one_directory_walk_per_listing(tmp_path, monkeypatch):
    from unittest.mock import patch

    import proxy
    from gateway import directory_index

    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", tmp_path)
    ids = [f"ast_{i:064x}" for i in range(8)]
    for ident in ids:
        for suffix in (".tmp", ".meta.json", ".xyz", ".custom"):
            (tmp_path / (ident[4:] + suffix)).touch()
    with directory_index.held(), patch.object(directory_index, "stored_digest", wraps=directory_index.stored_digest) as parse:
        found = [proxy.asset_cache_path(ident).name for ident in ids]
        assert found == [ident[4:] + ".custom" for ident in ids]
        assert parse.call_count == len(ids) * 4
    (tmp_path / found[0]).unlink()
    with directory_index.held():
        assert proxy.asset_cache_path(ids[0]).suffix == ".xyz"
