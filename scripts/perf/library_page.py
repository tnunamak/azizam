"""Measure one Library page in a fresh, invented family. No server or live state.

Run ./venv/bin/python -m scripts.perf.library_page --items 30500
The two people have separate histories. Only the first uses the shared App.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from fastapi import Request

from gateway import (admin_store, asset_metadata, asset_types, directory_index, me_media, media_jobs, media_metadata,
                     prompt_memory, provenance, receipt_store, request_connections)
from scripts.perf import invent_history as invent

NOW = 1_790_000_000


class Family:
    """Small edge cases alongside scalable ordinary history. Only create new directories."""

    def __init__(self, root: Path, items: int, others: int):
        root.mkdir(mode=0o700)
        self.images = root / "images"
        self.images.mkdir(mode=0o700)
        self.admin = root / "admin.db"
        self.jobs = root / "media_jobs.db"
        self.receipts = root / "receipts.db"
        admin_store.init_db(self.admin)
        media_jobs.init_db(self.jobs)
        prompt_memory.init_db(path=self.jobs)
        receipt_store.init_db(self.receipts)
        self.people = [
            admin_store.upsert_oidc_user("fixture", name, email=f"{name}@example.test", path=self.admin)["id"]
            for name in ("alice", "bob")
        ]
        self.apps = [
            admin_store.create_app(name, kind=kind, owner_user_id=person, access_plan="person", path=self.admin)["id"]
            for name, kind, person in (("First", "personal", self.people[0]), ("Second", "personal", self.people[1]),
                                       ("Shared", "service", self.people[1]))
        ]
        with closing(invent.connect(root, "rw")) as db:
            # One upload, one cache output and one video complete the first person's count.
            for seed, count in enumerate((items - 3, others)):
                person = self.people[seed]
                buffers = {name: [] for name in invent.TABLES}
                rows = invent.generate(root, [person], [(self.apps[seed], person)], 1826,
                                       count, count, seed, NOW, True)
                for table, row in rows:
                    if table:
                        buffers[table].append(row)
                    elif len(buffers["main.receipts"]) >= 2000:
                        invent.flush(db, buffers, Counter())
                invent.flush(db, buffers, Counter())
            with db:
                db.execute("""INSERT INTO media.asset_prompts(asset_id, person_id, prompt_text, created_at)
                    SELECT o.asset_id, j.maker_person_id, 'A lake at sunset ' || j.created_at, j.created_at
                    FROM media.media_job_asset_origins o JOIN media.media_jobs j USING(job_id)
                    WHERE o.rowid % 3 = 0""")
        self._examples()

    @classmethod
    def api_history(cls, root: Path):
        """566 visible items among 5,016 files. Most were made through an API without a job."""
        family = cls(root, 59, 446)
        family.add_api_files(507, 4000, shared=4000)
        return family

    def add_api_files(self, mine: int, others: int, *, shared: int):
        """Some files pass the viewer's owner-key check but were made by someone else."""
        rng = random.Random(12)
        buffers = {name: [] for name in invent.TABLES}
        for i in range(mine + others):
            person = int(i >= mine)
            maker = self.people[person]
            owner = self.people[int(i >= mine + shared)]
            at = NOW - i - 10
            row = invent.receipt_row(12, i, at, at, at + 1, self.apps[person], maker,
                                     "image.generate", "succeeded", None, None, "sky", None, rng)
            buffers["main.receipts"].append(row)
            data = invent.png_bytes(row[0].encode())
            digest = hashlib.sha256(data).hexdigest()
            prefix, suffix = ("ast_", ".custom") if i % 32 == 0 else ("img_", ".png")
            note = {"asset_id": prefix + digest, "owner_key_hashes": ["user:" + owner],
                    "origin": {"request_id": row[0]}, "updated_at": at}
            if owner == maker:
                note["maker_person_ids"] = [maker]
            else:
                note["owner_key_hashes"].append("user:" + maker)
            invent.write_new(self.images / (digest + suffix), data)
            invent.write_new(self.images / (digest + ".meta.json"), json.dumps(note).encode())
        with closing(invent.connect(self.images.parent, "rw")) as db:
            invent.flush(db, buffers, Counter())

    def _examples(self):
        alice, bob = self.people
        self.ids = {}
        for name in ("input", "output", "upload", "poster", "hidden", "deleted", "video"):
            data = invent.png_bytes(name.encode())
            if name == "video":
                data = b"INVENTED VIDEO"
            if name in ("poster", "upload"):
                data = media_metadata.embed_png_text(data, {
                    provenance.PROVENANCE_KEY: json.dumps({"created_at": "2028-01-01T00:00:00Z"})})
            digest = hashlib.sha256(data).hexdigest()
            ident = ("vid_" if name == "video" else "img_") + digest
            self.ids[name] = ident
            note = {"asset_id": ident}
            if name in ("input", "output", "upload", "poster"):
                note.update(maker_person_ids=[alice], owner_key_hashes=["user:" + alice],
                            claims={"user:" + alice: {"at": NOW, "name": name}})
            if name == "output":
                note["origin"] = {"sources": [{"asset_id": self.ids["input"]}]}
            if name == "deleted":
                note.update(maker_person_ids=[bob])
            suffix = ".mp4" if name == "video" else ".png"
            invent.write_new(self.images / (digest + suffix), data)
            invent.write_new(self.images / (digest + ".meta.json"), json.dumps(note).encode())

        with closing(sqlite3.connect(self.jobs)) as db, db:
            # Same video made twice. Its most recent job also has a hidden and a deleted sibling.
            for index, names in enumerate((("video",), ("video", "hidden", "deleted"))):
                assets = [{"asset_id": self.ids[name]} for name in names]
                assets[0]["poster_asset_id"] = self.ids["poster"]
                row = invent.job_row(f"job_{index}", f"request_{index}", NOW - 5, NOW - 4, NOW - 2 + index,
                                     self.apps[2], alice, "video.generate", "film", None, assets)
                db.execute(f"INSERT INTO media_jobs ({','.join(invent.JOB)}) VALUES ({','.join('?' for _ in row)})", row)
            media_jobs.hide_assets_in(db, alice, [(self.ids["hidden"], "job_1")])
            prompt_memory.insert_prompt_in(db, dict(asset_id=self.ids["video"], person_id=alice,
                                                    prompt_text="Moonlit river", created_at=NOW))
        admin_store.record_audit("media.asset.delete", actor_id=alice, target_id=self.ids["deleted"],
                                 now=NOW, path=self.admin)

    def sidecar(self, ident):
        return asset_metadata.read(self.images / (ident[4:] + ".meta.json"))

    def path(self, ident):
        if ident.startswith("ast_"):
            names = directory_index.names(self.images)
            name = directory_index.stored_name(names if names is not None else os.listdir(self.images), ident[4:])
            return self.images / (name or ident[4:] + ".bin")
        # The fixture has exactly one suffix for each prefix. Give the listing the benefit of
        # perfect path resolution, without booting the proxy or probing several candidates.
        return self.images / (ident[4:] + {"img": ".png", "vid": ".mp4", "aud": ".wav"}[ident[:3]])

    def providers(self):
        return dict(admin_db_path=self.admin, media_jobs_path=self.jobs, receipts_path=self.receipts,
                    prompt_memory_path=self.jobs, signed_url_builder=lambda _, ident, mode: f"/{ident}/{mode}",
                    asset_path_resolver=self.path, asset_media_type_resolver=lambda _, p: asset_types.media_type_for_suffix(p.suffix),
                    asset_catalog_provider=me_media.LibraryCatalog(self.images),
                    asset_metadata_reader=self.sidecar)

    def page(self, query=b"", person=0):
        with request_connections.request_scope():
            request = Request({"type": "http", "query_string": query})
            return me_media._list_media(request, scope=me_media._member_media_scope(self.people[person], self.admin),
                                        **self.providers())


def timed(label, fn):
    wall, cpu = time.perf_counter(), time.process_time()
    value = fn()
    print(f"{label}: {(time.perf_counter()-wall)*1000:.1f} ms wall, {(time.process_time()-cpu)*1000:.1f} ms CPU")
    return value


def profile(family: Family):
    """Exclusive wall times on a separate pass. Nested calls only count against the innermost timer."""
    costs, counts = Counter(), Counter()
    active = []
    listed = []

    def measure(label, fn):
        def wrapped(*args, **kwargs):
            active.append(label)
            start = time.perf_counter_ns()
            try:
                result = fn(*args, **kwargs)
                if label == "poster and input exclusion":
                    listed.extend(result)
                return result
            finally:
                elapsed = time.perf_counter_ns() - start
                active.pop()
                costs[label] += elapsed
                if active:
                    costs[active[-1]] -= elapsed
                counts[label] += 1
        return wrapped

    with ExitStack() as stack:
        for module, name, label in (
            (me_media, "_media_entries", "entries"),
            (me_media, "_scoped_jobs", "scope and join"),
            (media_jobs, "recent", "jobs"),
            (media_jobs, "_safe_loads", "job JSON"),
            (receipt_store, "get_many", "receipts"),
            (receipt_store, "_safe_loads", "receipt JSON"),
            (prompt_memory, "get_person_prompts", "prompts"),
            (me_media, "_deleted_asset_ids", "deletions"),
            (media_jobs, "hidden_assets", "hidden"),
            (me_media, "_embedded_provenance_cached", "embedded tags and stat"),
            (me_media, "_source_projection", "sources"),
            (me_media, "_listed_entries", "poster and input exclusion"),
            (me_media, "_entry_page", "filters"),
            (me_media, "_build_job_item", "build"),
            (me_media, "_build_cache_item", "build"),
            (family, "path", "paths"),
            (family, "sidecar", "unseen and page sidecars"),
        ):
            stack.enter_context(patch.object(module, name, measure(label, getattr(module, name))))
        # Time the catalog separately from sorting.
        stack.enter_context(patch.object(me_media.LibraryCatalog, "scan", measure("catalog", me_media.LibraryCatalog.scan)))
        stack.enter_context(patch.object(me_media, "sorted", measure("sort", sorted), create=True))
        page = measure("page and facets", family.page)()
    for label, ns in costs.most_common():
        print(f"{label:30s} {ns/1e6:8.2f} ms {counts[label]:6d} calls")
    print("listed", len(listed))
    # These comprehensions live inline in _list_media. Time a replay separately.
    models, kinds = timed("facets alone (replay)", lambda: (
        sorted({entry.model for entry in listed if entry.model}),
        [asset_types.kind_names(k) for k in sorted({entry.kind for entry in listed})],
    ))
    assert models == page["models"] and kinds == page["kinds"]
    return page


def file_costs(family):
    """Optimistic file-only passes with the exact paths already known, warm OS cache and no parsing."""
    with closing(sqlite3.connect(family.jobs)) as db:
        mine = {r[0][4:] for r in db.execute("""
            SELECT asset_id FROM media_job_asset_origins JOIN media_jobs USING(job_id)
            WHERE maker_person_id=?""", (family.people[0],))}
    names = timed("listdir", lambda: os.listdir(family.images))
    pictures = [n for n in names if n.endswith(".png") and n[:64] in mine]
    unseen = [n for n in names if n.endswith(".meta.json") and n[:64] not in mine]

    def read(paths):
        for path in paths:
            fd = os.open(path, os.O_RDONLY, dir_fd=directory)
            try:
                os.read(fd, 4096)
            finally:
                os.close(fd)

    def stat(paths):
        for path in paths:
            os.stat(path, dir_fd=directory)

    directory = os.open(family.images, os.O_RDONLY)
    try:
        both = pictures + unseen
        for _ in range(2):
            for label, paths in (("job pictures", pictures), ("other sidecars", unseen)):
                timed(f"read {len(paths)} {label}", lambda: read(paths))
            timed("stat both sets", lambda: stat(both))
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--items", type=int, choices=(566, 1000, 5700, 30500), required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        print("load", os.getloadavg())
        root = Path(tmp) / "family"
        if args.items == 566:
            family = timed("fixture", lambda: Family.api_history(root))
        else:
            others = {1000: 1000, 5700: 6300, 30500: 29500}[args.items]
            family = timed("fixture", lambda: Family(root, args.items, others))
        first = timed("first", family.page)
        assert timed("repeat", family.page) == first
        timed("next", lambda: family.page(b"cursor=" + first["next_cursor"].encode()))
        assert profile(family) == first
        file_costs(family)


if __name__ == "__main__":
    main()
