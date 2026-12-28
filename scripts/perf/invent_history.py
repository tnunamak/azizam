#!/usr/bin/env python3
"""Build large, offline, explicitly invented performance fixtures; never point at a live state."""
from __future__ import annotations

import argparse
import hashlib
import io
from itertools import accumulate
import json
import os
import random
import re
import shutil
import sqlite3
import stat
import struct
import sys
import time
import wave
import zlib
from pathlib import Path

DAY = 86400
SIZES = {"month": (30, 5000, 1000), "year": (365, 60000, 12000), "five-years": (1826, 300000, 60000)}
BATCH = 20000
RECEIPT = ("request_id", "created_at", "protocol", "intent", "path", "app_profile", "app_id",
           "api_key_name", "status", "job_id", "parent_request_id", "receipt_json")
JOB = ("job_id", "request_id", "intent", "workflow", "backend", "status", "progress", "error",
       "created_at", "updated_at", "app_profile", "api_key_name", "parent_request_id", "job_json",
       "maker_person_id", "maker_credential_id", "maker_connection_id")
EVENT = ("job_id", "created_at", "event_type", "payload_json", "sequence", "source", "attempt_number")
ORIGIN = ("asset_id", "job_id", "origin_id")
TABLES = {"main.receipts": RECEIPT, "media.media_jobs": JOB, "media.media_job_events": EVENT,
          "media.media_job_asset_origins": ORIGIN}
NULL_RECEIPT = """accepted_inputs api_key_name app_profile attempt_number backend client_address client_hint
connection_id cost effective_output_limit fallback_reasons finished_at_ms first_output_at_ms ignored_inputs
input_parts job_id latency_ms manifest_hash manifest_id manifest_version metadata parent_request_id
policy_decision policy_reasons policy_sources queued_at_ms rejected_inputs requested_workflow resolved_workflow
retention started_at_ms usage warnings""".split()
KINDS = ("chat.completions", "text.embeddings", "audio.speech", "speech.transcription",
         "image.generate", "video.generate", "audio.generate")
WEIGHTS = (70, 10, 4, 4, 9, 2, 1)
MEDIA_WEIGHTS = (0, 0, 20, 0, 70, 8, 2)
PATHS = dict(zip(KINDS, ("/v1/chat/completions", "/v1/embeddings", "/v1/audio/speech",
                        "/v1/audio/transcriptions", "/v1/images/generations",
                        "/v1/videos", "/v1/audio/generations")))


def json_text(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def invented_id(seed: int, kind: str, index: int) -> str:
    return kind + "_invent_" + hashlib.sha256(f"{seed}:{kind}:{index}".encode()).hexdigest()[:32]


def regular(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except FileNotFoundError:
        return False


def load_people(path: Path) -> tuple[list[str], list[tuple[str, str]]]:
    document = json.loads(path.read_text(encoding="utf-8"))
    people = [row["id"] for row in document["people"]]
    apps = [(row["id"], row["person"]) for row in document["apps"]]
    if (not people or not apps or len(set(people)) != len(people)
            or len({a for a, _ in apps}) != len(apps)
            or any(not isinstance(p, str) or not re.fullmatch(r"usr_[A-Za-z0-9_-]+", p) for p in people)
            or any(not isinstance(a, str) or not re.fullmatch(r"app_[A-Za-z0-9_-]+", a)
                   or p not in people for a, p in apps)):
        raise ValueError("people.json must contain unique invented people and apps with known people")
    return people, apps


def connect(state: Path, mode: str) -> sqlite3.Connection:
    # Both paths already exist. Neither SQLite open may create a missing DB.
    query = "?mode=" + mode + ("&immutable=1" if mode == "ro" else "")
    db = sqlite3.connect((state / "receipts.db").as_uri() + query, uri=True)
    try:
        db.execute("ATTACH DATABASE ? AS media", ((state / "media_jobs.db").as_uri() + query,))
        return db
    except BaseException:
        db.close()
        raise


def validate_db(db: sqlite3.Connection, now: int) -> None:
    required = {**TABLES, "main.receipt_history": ("singleton", "floor"),
                "media.media_job_events": ("id", *EVENT)}
    for qualified, columns in required.items():
        schema, table = qualified.split(".")
        actual = {row[1] for row in db.execute(f"PRAGMA {schema}.table_info({table})")}
        if not set(columns) <= actual:
            raise ValueError(f"required table or column missing: {qualified}")
    if db.execute("SELECT singleton FROM receipt_history").fetchall() != [(1,)]:
        raise ValueError("fixture must have one receipt_history singleton")
    for table, column in (("main.receipts", "request_id"), ("media.media_jobs", "job_id")):
        if db.execute(f"SELECT count(*) FROM (SELECT 1 FROM {table} LIMIT 1001)").fetchone()[0] > 1000:
            raise ValueError(f"{table} already contains more than 1000 rows")
        if db.execute(f"SELECT 1 FROM {table} WHERE {column} GLOB '*_invent_*' LIMIT 1").fetchone():
            raise ValueError("this folder already contains an invented history")
    for table, column in (("main.receipts", "created_at"), ("media.media_jobs", "updated_at")):
        if db.execute(f"SELECT 1 FROM {table} WHERE {column}>? LIMIT 1", (now,)).fetchone():
            raise ValueError("existing fixture contains a time after --now")
    # The supplied trigger only assigns an event sequence; an unexpected trigger
    # could change unrelated rows, contrary to the add-only fixture contract.
    for schema in ("main", "media"):
        touched = {q.split(".")[1] for q in required if q.startswith(schema + ".")}
        for name, table, sql in db.execute(
            f"SELECT name,tbl_name,sql FROM {schema}.sqlite_master WHERE type='trigger'"
        ):
            if table not in touched:
                continue
            expected = (
                "CREATE TRIGGER media_job_event_assign_sequence AFTER INSERT ON media_job_events "
                "WHEN NEW.sequence IS NULL BEGIN UPDATE media_job_events SET sequence = "
                "(SELECT COALESCE(MAX(sequence), 0) + 1 FROM media_job_events WHERE job_id = NEW.job_id) "
                "WHERE id = NEW.id; END"
            )
            if not (schema == "media" and name == "media_job_event_assign_sequence"
                    and table == "media_job_events"
                    and "".join(sql.lower().split()).rstrip(";") == "".join(expected.lower().split())):
                raise ValueError(f"unexpected trigger on fixture table {table}")


def preflight(state: Path, requests: int, items: int, files: bool, now: int) -> Path:
    if state.is_symlink() or not state.is_dir() or not regular(state / "invented"):
        raise ValueError("state must be an offline invented folder with a regular invented marker")
    state = state.resolve()
    for name in ("receipts.db", "media_jobs.db"):
        if not regular(state / name):
            raise ValueError(f"state must contain regular, unlinked {name}")
        if any(os.path.lexists(state / (name + suffix)) for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError("database sidecars exist; use a closed offline invented copy")
    images = state / "images"
    if files and (images.is_symlink() or not images.is_dir() or stat.S_IMODE(images.stat().st_mode) != 0o700):
        raise ValueError("invented images folder must already exist with mode 700")
    if requests < 1 or items < 0 or items > 4 * requests:
        raise ValueError("requests must be positive and items must be between zero and four per request")
    estimate = 8 * 1024 * 1024 + requests * 8192 + items * (8192 if files else 4096)
    if shutil.disk_usage(state).free < estimate:
        raise ValueError("too little free disk for the invented history estimate")
    # Read-only validation precedes opening a writable connection.
    db = connect(state, "ro")
    try:
        validate_db(db, now)
    finally:
        db.close()
    return state


def usage(rng: random.Random, intent: str) -> dict | None:
    # The fixture token shape is centralized here; this is fabricated usage.
    if intent not in ("chat.completions", "text.embeddings"):
        return None
    prompt = rng.randint(20, 6000)
    completion = rng.randint(10, 1800) if intent == "chat.completions" else 0
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def cost(rng: random.Random, remote: bool) -> dict | None:
    # Fabricated cost shape, not a bill or a metered call.
    return {"usd": round(rng.uniform(0.001, 0.12), 5), "cost_class": "paid"} if remote else None


def daily_weights(rng: random.Random, start: int, days: int) -> list[float]:
    empty = {week for week in range(days // 7) if rng.random() < 0.04}
    if days >= 21 and not empty:
        empty.add(rng.randrange(days // 7))
    weights = []
    for index in range(days):
        weekday = (start // DAY + index + 3) % 7
        weights.append(0.0 if index // 7 in empty else
                       (1.0 + 3.0 * index / max(1, days - 1)) * (1.5 if weekday >= 5 else 1.0))
    if not any(weights):
        weights[-1] = 1
    return weights


def png_bytes(label: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Fixture\0" + label) + chunk(b"IDAT", zlib.compress(b"\x00\x22\x77\xaa"))
            + chunk(b"IEND", b""))


def wav_bytes(label: bytes) -> bytes:
    # 400 zero samples at 8kHz is exactly 0.05 seconds of silence, not music.
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setparams((1, 2, 8000, 400, "NONE", "not compressed"))
        file.writeframes(b"\x00" * 800)
    junk = b"JUNK" + struct.pack("<I", len(label)) + label + (b"\x00" if len(label) % 2 else b"")
    data = out.getvalue() + junk
    return data[:4] + struct.pack("<I", len(data) - 8) + data[8:]


def write_new(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(data)


def asset(state: Path, seed: int, index: int, intent: str, at: int, files: bool) -> dict:
    label = f"invented:{seed}:{index}".encode("ascii")
    if intent == "image.generate":
        prefix, suffix, mime, data = "img_", "png", "image/png", png_bytes(label)
    elif intent == "video.generate":
        prefix, suffix, mime, data = "vid_", "mp4", "video/mp4", b"INVENTED VIDEO FIXTURE\0" + label
    else:
        prefix, suffix, mime, data = "aud_", "wav", "audio/wav", wav_bytes(label)
    digest = hashlib.sha256(data).hexdigest()
    ident = prefix + digest
    if files:
        write_new(state / "images" / f"{digest}.{suffix}", data)
        note = {"asset_id": ident, "owner_key_hashes": [], "updated_at": at}
        write_new(state / "images" / f"{digest}.meta.json", json_text(note).encode("utf-8"))
    return {"asset_id": ident, "media_type": mime}


def receipt_row(seed: int, index: int, created: int, started: int, finished: int, app: str, person: str,
                intent: str, status: str, job_id: str | None, parent: str | None, model: str,
                workflow: str | None, rng: random.Random) -> tuple:
    ident = invented_id(seed, "req", index)
    remote = intent == "chat.completions" and rng.random() < 0.1
    values = dict.fromkeys(NULL_RECEIPT)
    values.update(request_id=ident, accepted_at_ms=created * 1000, started_at_ms=started * 1000,
                  finished_at_ms=finished * 1000, updated_at_ms=finished * 1000, app_id=app,
                  maker_person_id=person, owner_key_hash="app:" + app, source_kind="app", source_label="App",
                  protocol="openai", intent=intent, path=PATHS[intent], requested_model=model,
                  resolved_model=model, remote=remote, status=status, stream=False, visibility="internal",
                  job_id=job_id, parent_request_id=parent, usage=usage(rng, intent), cost=cost(rng, remote),
                  requested_workflow=workflow, resolved_workflow=workflow, latency_ms=(finished-created)*1000)
    return (ident, created, "openai", intent, PATHS[intent], None, app, None, status, job_id, parent,
            json_text(values))


def job_row(job_id: str, req: str, created: int, started: int, finished: int, app: str, person: str,
            intent: str, workflow: str, parent: str | None, assets: list[dict]) -> tuple:
    owner = "app:" + app
    values = dict(accepted_at=created, api_key_name=None, app_id=app, app_profile=None, assets=assets,
                  attempt_number=1, backend=None, cancel_requested=False, created_at=created,
                  creating_receipt_id=req, error=None, error_category=None, error_code=None,
                  finished_at=finished, first_output_at=finished,
                  input_hash=hashlib.sha256(req.encode()).hexdigest(), intent=intent, job_id=job_id,
                  last_healthy_at=None, maker_connection_id=None, maker_credential_id=None,
                  maker_person_id=person, metadata={}, owner_key_hash=owner, owner_scope=owner,
                  parent_request_id=parent, previous_attempts=[], progress=100, queue_position=None,
                  queued_at=None, request_id=req, retryable=None, started_at=started, status="succeeded",
                  updated_at=finished, upstream_http_status=None, workflow=workflow)
    return (job_id, req, intent, workflow, None, "succeeded", 100, None, created, finished, None, None,
            parent, json_text(values), person, None, None)


def event_rows(job_id: str, created: int, finished: int, rng: random.Random):
    n = rng.randint(4, 8)
    for i in range(n):
        at = created + (finished - created) * i // (n - 1)
        kind = "accepted" if i == 0 else "started" if i == 1 else "finished" if i == n - 1 else "progress"
        yield (job_id, at, kind, json_text({"progress": 100*i//(n-1)}), i + 1, "invented", 1)


def generate(state: Path, people: list[str], apps: list[tuple[str, str]], days: int, requests: int,
             items: int, seed: int, now: int, files: bool):
    rng = random.Random(seed)
    start = now - days * DAY
    weights = daily_weights(rng, start, days)
    cumulative = list(accumulate(weights))
    active_days = [i for i, weight in enumerate(weights) if weight]
    bursts = rng.sample(active_days, min(3, len(active_days)))
    by_person = {person: [a for a, p in apps if p == person] for person in people}
    active_people = [p for p in people if by_person[p]]
    main = active_people[0]
    jobs_left = min(requests, items, max((items + 3)//4, (2*items + 4)//5))
    remaining_items = items
    usual_weights = [max(0, requests*w - jobs_left*m) for w, m in zip(WEIGHTS, MEDIA_WEIGHTS)]
    previous = {}
    asset_index = 0
    for index in range(requests):
        burst = index < requests // 50
        day = bursts[index % len(bursts)] if burst else rng.choices(range(days), cum_weights=cumulative)[0]
        hour = rng.choices(range(24), [1]*6 + [3]*11 + [8]*6 + [3])[0]
        created = start + day*DAY + hour*3600 + rng.randrange(3600)
        started = min(now, created+rng.randint(0, 30))
        finished = min(now, started+rng.randint(1, 120))
        person = main if burst or rng.random() < 0.5 else rng.choice(active_people[1:] or active_people)
        choices = by_person[person]
        app = choices[0] if burst else rng.choices(choices, [1/(i+1)**2 for i in range(len(choices))])[0]
        # Spread jobs through the request stream rather than reserve a contiguous prefix.
        is_job = jobs_left > 0 and rng.randrange(requests-index) < jobs_left
        intent = rng.choices(KINDS, MEDIA_WEIGHTS if is_job else usual_weights)[0]
        status = "succeeded" if is_job else rng.choices(("succeeded", "failed", "cancelled"), (96, 3, 1))[0]
        req = invented_id(seed, "req", index)
        job = invented_id(seed, "mj", index) if is_job else None
        parent = previous[app][0] if app in previous and previous[app][1] <= created and rng.random() < 0.02 else None
        previous[app] = (req, created)
        # Earlier years use earlier groups of the thirty invented model names.
        era = min(4, max(0, (created-start)//(365*DAY)))
        model = f"family-model-{era*6+rng.randrange(6):02d}"
        workflow = f"family-workflow-{rng.randrange(60):02d}" if is_job else None
        yield "main.receipts", receipt_row(seed, index, created, started, finished, app, person, intent,
                                            status, job, parent, model, workflow, rng)
        if is_job:
            low = max(1, remaining_items-4*(jobs_left-1))
            high = min(4, remaining_items-(jobs_left-1))
            count = rng.randint(low, high)
            assets = [asset(state, seed, i, intent, finished, files) for i in range(asset_index, asset_index+count)]
            asset_index += count
            remaining_items -= count
            jobs_left -= 1
            yield "media.media_jobs", job_row(job, req, created, started, finished, app, person, intent,
                                              workflow, parent, assets)
            for row in event_rows(job, created, finished, rng):
                yield "media.media_job_events", row
            for item in assets:
                yield "media.media_job_asset_origins", (item["asset_id"], job, req)
        yield None, None  # request boundary: never separate its linked rows


def flush(db: sqlite3.Connection, buffers: dict[str, list], counts: dict[str, int]) -> None:
    with db:
        for table, columns in TABLES.items():
            rows = buffers[table]
            if rows:
                sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
                db.executemany(sql, (row for row in rows))
        oldest = db.execute("SELECT min(created_at) FROM receipts").fetchone()[0]
        if oldest is not None:
            db.execute("UPDATE receipt_history SET floor=? WHERE singleton=1", (oldest,))
    for table, rows in buffers.items():
        counts[table] += len(rows)
        rows.clear()


def build(state: Path, people: list[str], apps: list[tuple[str, str]], days: int, requests: int, items: int,
          seed: int, now: int, files: bool) -> dict:
    started = time.monotonic()
    if now < days * DAY or now > 253402300799:
        raise ValueError("--now must be a supported Unix time after the history starts")
    state = preflight(state, requests, items, files, now)
    counts = dict.fromkeys(TABLES, 0)
    buffers = {table: [] for table in TABLES}
    db = connect(state, "rw")
    try:
        db.execute("PRAGMA foreign_keys=ON")
        validate_db(db, now)
        buffered = 0
        for table, row in generate(state, people, apps, days, requests, items, seed, now, files):
            if table is not None:
                buffers[table].append(row)
                buffered += 1
            elif buffered >= BATCH:
                flush(db, buffers, counts)
                buffered = 0
        if buffered:
            flush(db, buffers, counts)
        first, last = db.execute("SELECT min(created_at), max(created_at) FROM receipts").fetchone()
    finally:
        db.close()  # foreign_keys is a connection-local PRAGMA; no persistent setting changed.
    size = sum((state/name).stat().st_size for name in ("receipts.db", "media_jobs.db"))
    if files:
        size += sum(entry.stat().st_size for entry in (state / "images").iterdir() if regular(entry))
    return {"rows": counts, "first": first, "last": last, "bytes": size, "seconds": time.monotonic()-started}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--people", type=Path, required=True)
    parser.add_argument("--size", choices=SIZES, required=True)
    parser.add_argument("--requests", type=int)
    parser.add_argument("--items", type=int)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--now", type=int, default=None)
    parser.add_argument("--no-files", action="store_true")
    args = parser.parse_args(argv)
    days, requests, items = SIZES[args.size]
    requests = requests if args.requests is None else args.requests
    items = items if args.items is None else args.items
    now = int(time.time()) if args.now is None else args.now
    try:
        people, apps = load_people(args.people)
        result = build(args.state, people, apps, days, requests, items, args.seed, now, not args.no_files)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        reason = " ".join(str(exc).splitlines())
        print(f"Invented history refused: {reason}.", file=sys.stderr)
        return 2
    print(json_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
