"""SQLite-backed durable store for route receipts.

Receipts keep routing, usage and spend metadata. This module persists
the *internal* audience shape of a receipt so admin/client views can be derived
later by re-filtering, without ever having stored raw prompts, image bytes,
secrets, or request bodies.

Layout mirrors ``responses_store.py``: stdlib ``sqlite3``, WAL mode, integrity
check on startup, short-lived connections. Single writer is not required —
receipt write volume is low (one per gateway request).

Public surface
--------------

- ``init_db(path)``                — create the file, run schema, integrity-check
- ``begin(receipt_or_dict, ...)``  — durably accept an outer receipt once
- ``finalize(receipt_or_dict, ...)`` — atomically terminalize an accepted receipt
- ``record(receipt_or_dict, ...)`` — legacy terminal-only compatibility write
- ``get(request_id, ...)``         — fetch one receipt as a dict (by audience)
- ``recent(limit, ...)``           — list recent receipts (by audience)
- ``prune(retain_s, ...)``         — delete rows older than the retention window
- ``history_floor(path)``         — persisted start of complete receipt history
- ``count(...)``                   — total row count

The on-disk shape stores the full internal dict as JSON. ``get`` and ``recent``
re-render the dict through ``RouteReceipt.to_dict``-equivalent filtering for
the requested audience.
"""

from __future__ import annotations

from gateway import receipt_telemetry, request_connections, request_history_slot
from gateway.compat import get_env
from gateway.sqlite_startup import connect, connect_readonly, store_startup

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Mapping

from gateway.receipts import PHASE_FIELDS, REPORTED_COST_PATH, RouteReceipt, serialize_receipt_for_audience, validate_retention
from gateway.redaction import assert_safe_mapping, assert_safe_top_level
from gateway.ownership import stored_owner_key

_default_db = Path(__file__).resolve().parent.parent / "data" / "receipts.db"
DB_PATH = Path(get_env("AZIZAM_RECEIPTS_DB")) if get_env("AZIZAM_RECEIPTS_DB") else _default_db

# Usage and spend history is durable by default. Expiry is an owner choice.
RETAIN_S = None
RETENTION_SETTING_KEY = "receipt_retention"
RETENTION_DAYS = (None, 365, 90, 30)
STALE_AFTER_MS = 5 * 60 * 1000

# v2 adds the ``app_id`` column: the durable id of the owning App, so a user
# can be shown ONLY their own receipts. ``app_profile`` (a shared permission
# profile id) and ``api_key_name`` (a non-unique App name) are NOT safe owner
# keys; ``app_id`` is. Existing unattributed rows keep a NULL app_id so
# owner history survives without guessing a member identity.
SCHEMA_VERSION = 2

_AUDIENCES = ("internal", "admin", "client")
# The kinds a receipt counts input parts by (gateway.receipt_telemetry): what ``recent(input_kind=...)`` accepts.
INPUT_KINDS = frozenset(receipt_telemetry.KINDS) | {"other"}
_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "disconnected", "timed_out", "rejected"})
#: A route that opens its receipt before it reads the body learns the model the caller asked for later: that field may be
#: filled once while the accepted value is empty. Once it holds a value it is immutable like the others.
_FILL_ONCE_FIELDS = frozenset({"requested_model"})
_IMMUTABLE_ACCEPTED_FIELDS = frozenset(
    {
        "request_id", "protocol", "path", "intent", "app_profile", "app_id",
        "api_key_name", "connection_id", "requested_model", "stream",
        "effective_output_limit", "accepted_at_ms", "parent_request_id", "visibility", "owner_key_hash",
        "source_kind", "source_label", "client_hint",
        "attempt_number",
    }
)

#: What the Usage totals read from a request, as paths into its receipt. The totals of a month read only these.
_USAGE_FACTS = (
    "job_id", "app_id", "owner_key_hash", "connection_id", "app_profile", "client_hint", "metadata.client_hint",
    "source_kind", "source_label", "status", "intent", "path", "resolved_model", "requested_model", "model",
    "metadata.model", ".".join(REPORTED_COST_PATH), "cost.usd", "cost.cost_class", "remote",
    "metadata.decisions.remote", "backend", "metadata.terminal_reason",
)
# SQLite uses an index on an expression only for the same expression, so the index and its reader share this text.
_USAGE_COLUMNS = (
    # A row that is no JSON object holds no receipt; its value here is NULL.
    "CASE WHEN json_valid(receipt_json) THEN CASE json_type(receipt_json) WHEN 'object' THEN json_extract(receipt_json, "
    + ", ".join(f"'$.{name}'" for name in _USAGE_FACTS) + ") END END, "
    "CASE WHEN json_valid(receipt_json) THEN json_type(receipt_json, '$.started_at_ms') END"
)

# The key a request was sent with and the person who made it, for the indexes below and for ``recent``, which must share
# this text.
_OWNER_KEY = "CASE WHEN json_valid(receipt_json) THEN json_extract(receipt_json, '$.owner_key_hash') END"
MAKER = "CASE WHEN json_valid(receipt_json) THEN json_extract(receipt_json, '$.maker_person_id') END"
# SQLite joins at most 500 SELECTs. A person with more apps and keys than this gets the slower single query.
_MAX_OWNER_WALKS = 400
# Reading a row by its number costs more than reading it from the usage index, so past this many the index wins.
_MAX_OWN_USAGE_ROWS = 2000

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS receipts (
  request_id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  protocol TEXT,
  intent TEXT,
  path TEXT,
  app_profile TEXT,
  app_id TEXT,
  api_key_name TEXT,
  status TEXT,
  job_id TEXT,
  parent_request_id TEXT,
  receipt_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS receipts_created_at ON receipts(created_at);
CREATE INDEX IF NOT EXISTS receipts_app_profile ON receipts(app_profile);
-- The newest requests of one app, one key and one person: ``recent`` walks these and stops after a page. They hold
-- parent_request_id, so a walk opens no receipt to leave out the inner ones.
DROP INDEX IF EXISTS receipts_app_id;
CREATE INDEX IF NOT EXISTS receipts_app_recent ON receipts(app_id, created_at, request_id, parent_request_id);
CREATE INDEX IF NOT EXISTS receipts_owner_key_recent ON receipts({_OWNER_KEY}, created_at, request_id, parent_request_id);
CREATE INDEX IF NOT EXISTS receipts_maker_recent ON receipts({MAKER}, created_at, request_id, parent_request_id);
CREATE INDEX IF NOT EXISTS receipts_job_id ON receipts(job_id);
CREATE INDEX IF NOT EXISTS receipts_parent ON receipts(parent_request_id);
-- A row whose JSON is malformed holds no link and must not stop a write or the index.
-- Only a speech attempt that a failed one handed over holds this link: a few rows, so the index is small, and opening an
-- old receipt finds the attempt that took it over without reading everything newer (374 ms at 300k rows, 0.02 ms with it).
CREATE INDEX IF NOT EXISTS receipts_fallback_from ON receipts(CASE WHEN json_valid(receipt_json) THEN json_extract(receipt_json, '$.metadata.stt.fallback_from') END)
  WHERE CASE WHEN json_valid(receipt_json) THEN json_extract(receipt_json, '$.metadata.stt.fallback_from') END IS NOT NULL;
-- The Usage totals of a month read this index and no receipt (71k requests: 0.15 s, against 3.7 s for reading each one).
-- An index keeps the facts it was made with, so a change of _USAGE_FACTS needs a new name.
DROP INDEX IF EXISTS receipts_usage;
CREATE INDEX IF NOT EXISTS receipts_usage_2 ON receipts(created_at, request_id, {_USAGE_COLUMNS})
  WHERE parent_request_id IS NULL;

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
"""


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA busy_timeout=5000;")


def _exec_schema(conn: sqlite3.Connection) -> None:
    # Add columns before creating their indexes. Existing history stays intact;
    # a missing owning-App id remains NULL and is excluded from member feeds.
    # Inspect and add columns under one write lock: a second initializer waits,
    # then sees the columns instead of failing on a duplicate ALTER. The
    # CREATE ... IF NOT EXISTS script after the commit is safe to repeat.
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);")
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        db_version = int(row[0]) if row is not None else None
        if db_version is not None and db_version > SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                f"receipt_store schema version mismatch: db={db_version} "
                f"code={SCHEMA_VERSION} (downgrade not supported)"
            )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(receipts)")}
        if columns:
            for column in ("protocol", "intent", "path", "app_profile", "app_id",
                           "api_key_name", "status", "job_id", "parent_request_id"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE receipts ADD COLUMN {column} TEXT")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    conn.executescript(_SCHEMA)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM schema_version")  # one row, even after concurrent first runs
    conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
    conn.commit()

    # This additive metadata survives retention changes without recreating v2
    # receipts. A pre-upgrade store may already have lost history to pruning;
    # do not promise coverage before its earliest survivor (or now if empty).
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("""CREATE TABLE IF NOT EXISTS receipt_history (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        floor INTEGER NOT NULL
    )""")
    earliest = conn.execute("SELECT MIN(created_at) FROM receipts").fetchone()[0]
    conn.execute("INSERT OR IGNORE INTO receipt_history(singleton, floor) VALUES (1, ?)",
                 (earliest if earliest is not None else int(time.time()),))
    conn.commit()


def init_db(path: Path = DB_PATH) -> None:
    """Check existing data safely, then initialize the schema."""
    with store_startup(path):
        from gateway import private_io
        private_io.prepare_private_database(path)
        conn = sqlite3.connect(str(path), timeout=5.0)
        try:
            # Fresh databases can reclaim pages without a full rebuild. Existing
            # files need the explicit offline compaction command to enable this.
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            _apply_pragmas(conn)
            _exec_schema(conn)
        finally:
            conn.close()


@contextmanager
def reader(path: Path = DB_PATH):
    """Read-only receipt access; inside a request it shares the request's receipt connection."""
    if request_connections.active() and Path(path).exists():
        with _conn(Path(path)) as conn:
            yield conn
    else:
        conn = connect_readonly(path)
        try:
            yield conn
        finally:
            conn.close()


@contextmanager
def _conn(path: Path = DB_PATH):
    def open_connection() -> sqlite3.Connection:
        conn = connect(path, timeout=5.0, check_same_thread=not request_connections.active())
        try:
            _apply_pragmas(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    with request_connections.scoped("receipts", path, open_connection) as conn:
        yield conn


def _coerce_to_internal_dict(receipt_or_dict: Any) -> dict[str, Any]:
    if isinstance(receipt_or_dict, RouteReceipt):
        data = receipt_or_dict.to_dict("internal")
    elif isinstance(receipt_or_dict, Mapping):
        data = dict(receipt_or_dict)
    else:
        raise TypeError(
            f"receipt must be RouteReceipt or mapping, got {type(receipt_or_dict).__name__}"
        )
    if data.get("app_id") or data.get("owner_key_hash"):
        data["owner_key_hash"] = stored_owner_key(data.get("owner_key_hash"), app_id=data.get("app_id"))
    return data


def _assert_safe(data: Mapping[str, Any]) -> None:
    """Reject obviously unsafe shapes before we hit disk.

    Cheap structural check — not a substitute for callers building receipts
    correctly. Delegates the forbidden-key vocabulary to ``gateway.redaction``
    so receipts and media jobs share one contract.
    """
    if "request_id" not in data or not data["request_id"]:
        raise ValueError("receipt missing request_id")
    assert_safe_top_level("receipt", data)
    if "retention" in data:
        validate_retention(data["retention"])
    if "retention_facts" in data:
        hashes = data["retention_facts"]
        if (not isinstance(hashes, list) or len(set(map(str, hashes))) != len(hashes)
                or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in hashes)):
            raise ValueError("receipt retention_facts must be distinct SHA-256 revisions")
    metadata = data.get("metadata")
    if metadata is None:
        return
    assert_safe_mapping("receipt.metadata", metadata)


def _assert_lifecycle_data(data: Mapping[str, Any], *, terminal: bool) -> None:
    _assert_safe(data)
    status = data.get("status")
    if terminal:
        if status not in _TERMINAL_STATUSES:
            raise ValueError(f"receipt terminal status must be one of {sorted(_TERMINAL_STATUSES)}")
    elif status != "in_progress":
        raise ValueError("receipt begin status must be in_progress")
    cap = data.get("effective_output_limit")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 0):
        raise ValueError("receipt effective_output_limit must be a non-negative integer or None")
    for field in ("accepted_at_ms", "updated_at_ms"):
        value = data.get(field)
        if terminal and field == "accepted_at_ms" and value is None:
            # A concurrent/retried finalizer may reconstruct only terminal
            # facts; the accepted timestamp is restored from the begun row.
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"receipt {field} must be a non-negative integer")


def _row_values(data: Mapping[str, Any], *, created_at: int) -> tuple[Any, ...]:
    return (
        data["request_id"], created_at, data.get("protocol"), data.get("intent"),
        data.get("path"), data.get("app_profile"), data.get("app_id"),
        data.get("api_key_name"), data.get("status"), data.get("job_id"),
        data.get("parent_request_id"), json.dumps(data, ensure_ascii=False, sort_keys=True),
    )


def begin(
    receipt: RouteReceipt | Mapping[str, Any],
    *,
    now_ms: int | None = None,
    path: Path = DB_PATH,
) -> str:
    """Insert an accepted outer receipt once, without replacing an existing row."""
    if isinstance(receipt, RouteReceipt):
        receipt.begin(now_ms=now_ms)
    data = _coerce_to_internal_dict(receipt)
    if not isinstance(receipt, RouteReceipt):
        timestamp = int(now_ms if now_ms is not None else time.time() * 1000)
        data = dict(data)
        data["status"] = "in_progress"
        data.setdefault("accepted_at_ms", timestamp)
        data.setdefault("updated_at_ms", timestamp)
        data.setdefault("attempt_number", 1)
    _assert_lifecycle_data(data, terminal=False)
    created_at = int(data["accepted_at_ms"] // 1000)
    with _conn(path) as conn:
        conn.execute(
            "INSERT INTO receipts (request_id, created_at, protocol, intent, path, app_profile, "
            "app_id, api_key_name, status, job_id, parent_request_id, receipt_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(request_id) DO NOTHING",
            _row_values(data, created_at=created_at),
        )
        conn.commit()
    return str(data["request_id"])


def update_phases(receipt: RouteReceipt, *, path: Path = DB_PATH) -> None:
    """Checkpoint observed phases without replacing concurrent terminal facts."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT receipt_json FROM receipts WHERE request_id=? AND status='in_progress'",
                           (receipt.request_id,)).fetchone()
        if row is None:
            return
        data = json.loads(row[0])
        if data.get("attempt_number") is None:
            return
        for name in PHASE_FIELDS:
            if data.get(name) is None:
                data[name] = getattr(receipt, name)
        conn.execute("UPDATE receipts SET receipt_json=? WHERE request_id=?",
                     (json.dumps(data, ensure_ascii=False, sort_keys=True), receipt.request_id))
        conn.commit()


GATEWAY_RESTARTED = "gateway_restarted"


def open_request_ids(*, path: Path = DB_PATH) -> frozenset[str]:
    """The request ids of every receipt in progress now. Startup recovery takes this snapshot before the gateway accepts
    a request: those receipts belong to the stopped gateway, and a receipt opened after the snapshot is a live request's,
    whatever its timestamp says. Ownership is by identity, so a clock that steps cannot move a receipt to the other side.
    A store that is down is no fault at startup: the snapshot is empty and nothing is closed."""
    try:
        with _conn(path) as conn:
            return frozenset(row[0] for row in conn.execute("SELECT request_id FROM receipts WHERE status='in_progress'"))
    except Exception:  # noqa: BLE001
        logging.getLogger("azizam.receipts").warning("open receipts were not listed", exc_info=True)
        return frozenset()


def close_recovered(request_id: str, status: str, reason: str, *, among: Collection[str] | None = None,
                    path: Path = DB_PATH) -> bool:
    """At startup, close the receipt of a job a stopped gateway left open: with the job's outcome when recovery finished
    it (``succeeded`` from a committed result), else failed. A receipt that is already closed stays as it is, and one
    that was never begun, or a store that is down, is no fault at startup.

    ``among`` is the snapshot from ``open_request_ids`` taken when recovery began: only a receipt named in it is closed,
    so a request opened after that point keeps its receipt and finalizes it itself."""
    if not request_id or (among is not None and request_id not in among):
        return False
    try:
        return finalize({"request_id": request_id, "status": status, "updated_at_ms": int(time.time() * 1000),
                         "metadata": {"terminal_reason": reason}}, path=path)
    except Exception:  # noqa: BLE001
        logging.getLogger("azizam.receipts").warning("recovered job receipt was not closed", exc_info=True)
        return False


def close_orphan(request_id: str, *, among: Collection[str] | None = None, path: Path = DB_PATH) -> bool:
    """Close the receipt of a job that a stopped gateway left running: failed, with the reason."""
    return close_recovered(request_id, "failed", GATEWAY_RESTARTED, among=among, path=path)


def close_orphans_on_paths(paths: Iterable[str], *, among: Collection[str] | None = None, path: Path = DB_PATH) -> int:
    """At startup, close every receipt still in progress on the given request paths as failed, with the reason: the
    request that held it is gone with the stopped gateway, whether or not a job exists or still runs. Only a receipt
    named in ``among`` is closed (see ``close_recovered``). Returns how many."""
    wanted = tuple(paths)
    if not wanted:
        return 0
    try:
        with _conn(path) as conn:
            marks = ",".join("?" * len(wanted))
            ids = [row[0] for row in conn.execute(
                f"SELECT request_id FROM receipts WHERE status='in_progress' AND path IN ({marks})", wanted)]
    except Exception:  # noqa: BLE001 - a store that is down is no fault at startup
        logging.getLogger("azizam.receipts").warning("open receipts were not listed", exc_info=True)
        return 0
    return sum(1 for request_id in ids if close_orphan(request_id, among=among, path=path))


def touch(receipt: RouteReceipt | Mapping[str, Any], *, now_ms: int | None = None, path: Path = DB_PATH) -> bool:
    """Say that the work behind an in-progress receipt is still going: refresh its ``updated_at_ms``, so it is not read as
    ``stale_incomplete``. A receipt that is closed, or was never begun, is left as it is (returns False)."""
    request_id = receipt.request_id if isinstance(receipt, RouteReceipt) else str(receipt.get("request_id") or "")
    timestamp = int(now_ms if now_ms is not None else time.time() * 1000)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT receipt_json FROM receipts WHERE request_id=? AND status='in_progress'",
                           (request_id,)).fetchone()
        data = _safe_loads(row[0]) if row is not None else None
        if not isinstance(data, dict):
            return False
        data["updated_at_ms"] = timestamp
        conn.execute("UPDATE receipts SET receipt_json=? WHERE request_id=? AND status='in_progress'",
                     (json.dumps(data, ensure_ascii=False, sort_keys=True), request_id))
        conn.commit()
    return True


def finalize(
    receipt: RouteReceipt | Mapping[str, Any],
    *,
    now_ms: int | None = None,
    path: Path = DB_PATH,
) -> bool:
    """CAS-terminalize one begun receipt; terminal duplicates are no-ops."""
    if isinstance(receipt, RouteReceipt):
        if receipt.status not in _TERMINAL_STATUSES:
            raise ValueError("finish receipt with a terminal status before finalizing")
        receipt.updated_at_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    data = _coerce_to_internal_dict(receipt)
    request_history_slot.observe(data.get("request_id"), data.get("path"), data.get("parent_request_id"))
    _assert_lifecycle_data(data, terminal=True)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT created_at, receipt_json, status FROM receipts WHERE request_id = ?",
            (data["request_id"],),
        ).fetchone()
        if row is None:
            raise ValueError("cannot finalize receipt that was not begun")
        accepted = _safe_loads(row[1])
        if not isinstance(accepted, Mapping):
            raise ValueError("cannot finalize malformed stored receipt")
        merged = dict(data)
        for field in _IMMUTABLE_ACCEPTED_FIELDS:
            if field in accepted and not (field in _FILL_ONCE_FIELDS and accepted[field] is None):
                merged[field] = accepted[field]
        # The maker decides who reads the full retention entry, so the accepted value wins, absent or not.
        if accepted.get("maker_person_id") is None:
            merged.pop("maker_person_id", None)
        else:
            merged["maker_person_id"] = accepted["maker_person_id"]
        for field in PHASE_FIELDS:
            if accepted.get(field) is not None:
                merged[field] = accepted[field]
        if accepted.get("attempt_number") is None:
            # A legacy in-progress row has no trustworthy attempt boundary.
            merged.update(dict.fromkeys((*PHASE_FIELDS, "attempt_number")))
        if merged.get("attempt_number") is not None and merged.get("finished_at_ms") is None:
            merged["finished_at_ms"] = data["updated_at_ms"]
        linked_metadata = accepted.get("metadata")
        if isinstance(linked_metadata, Mapping) and "result_bundle" in linked_metadata:
            # Publication owns this field. A request's in-memory receipt can predate
            # the link, so terminalizing it must not erase or replace the stored summary.
            merged["metadata"] = {**(merged.get("metadata") or {}),
                                  "result_bundle": linked_metadata["result_bundle"]}
        cost = accepted.get("cost")
        if isinstance(cost, Mapping) and cost.get("reconciliation_status") == "settled":
            # A reconciled cost recorded before the terminal write outranks the caller's estimate.
            merged = _with_cost(merged, cost)
        _assert_lifecycle_data(merged, terminal=True)
        cur = conn.execute(
            "UPDATE receipts SET protocol=?, intent=?, path=?, app_profile=?, app_id=?, api_key_name=?, "
            "status=?, job_id=?, parent_request_id=?, receipt_json=? "
            "WHERE request_id=? AND status='in_progress'",
            (
                merged.get("protocol"), merged.get("intent"), merged.get("path"),
                merged.get("app_profile"), merged.get("app_id"), merged.get("api_key_name"),
                merged["status"], merged.get("job_id"), merged.get("parent_request_id"),
                json.dumps(merged, ensure_ascii=False, sort_keys=True), merged["request_id"],
            ),
        )
        conn.commit()
    return cur.rowcount == 1


def _filter_for_audience(
    data: Mapping[str, Any], audience: str, *, viewer_person_id: str | None = None,
) -> dict[str, Any]:
    if audience not in _AUDIENCES:
        raise ValueError(f"audience must be one of {_AUDIENCES}")
    # Only the maker the receipt names reads the full entry (and, for a transcription, why it failed). Owning the App
    # the request came through is not enough.
    retention_detail = audience == "internal" or bool(
        viewer_person_id and data.get("maker_person_id") == viewer_person_id)
    return serialize_receipt_for_audience(
        _with_source(data), audience, from_store=True, retention_detail=retention_detail,
    )


def _with_source(data: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(data)
    app_id = out.get("app_id")
    source_kind = out.get("source_kind")
    if isinstance(app_id, str) and app_id:
        out["source_kind"] = str(source_kind or "app")
        if not out.get("source_label"):
            out["source_label"] = out.get("api_key_name") or "App"
    elif not source_kind:
        out["source_kind"] = "local-network"
        if not out.get("source_label"):
            out["source_label"] = "Local network · no key"
    label = out.get("source_label")
    out["source"] = {
        "kind": str(out.get("source_kind") or "unknown"),
        "label": str(label or "Unknown source"),
        "app_id": app_id if isinstance(app_id, str) and app_id else None,
        "client_hint": out.get("client_hint") if isinstance(out.get("client_hint"), str) else None,
    }
    return out


def _project_incomplete(
    data: Mapping[str, Any],
    *,
    now_ms: int | None,
    stale_after_ms: int,
) -> dict[str, Any]:
    """Render stale accepted work honestly without writing a guessed outcome."""
    out = dict(data)
    if out.get("status") != "in_progress":
        return out
    updated_at_ms = out.get("updated_at_ms")
    current_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    if (
        isinstance(updated_at_ms, int)
        and not isinstance(updated_at_ms, bool)
        and current_ms - updated_at_ms >= stale_after_ms
    ):
        out["status"] = "stale_incomplete"
    return out


def record(
    receipt: RouteReceipt | Mapping[str, Any],
    *,
    created_at: int | None = None,
    path: Path = DB_PATH,
) -> str:
    """Persist a receipt. Returns the stored request_id.

    Uses INSERT OR REPLACE so retries with the same request_id are idempotent.
    """
    data = _coerce_to_internal_dict(receipt)
    request_history_slot.observe(data.get("request_id"), data.get("path"), data.get("parent_request_id"))
    _assert_safe(data)
    ts = int(created_at if created_at is not None else time.time())
    with _conn(path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO receipts "
            "(request_id, created_at, protocol, intent, path, app_profile, "
            " app_id, api_key_name, status, job_id, parent_request_id, "
            " receipt_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                data["request_id"],
                ts,
                data.get("protocol"),
                data.get("intent"),
                data.get("path"),
                data.get("app_profile"),
                data.get("app_id"),
                data.get("api_key_name"),
                data.get("status"),
                data.get("job_id"),
                data.get("parent_request_id"),
                json.dumps(data, ensure_ascii=False, sort_keys=True),
            ),
        )
        conn.commit()
    return data["request_id"]


def update_retention(request_id: str, entry: Mapping[str, Any], *, path: Path = DB_PATH) -> bool:
    """Set one content kind's outcome on a stored receipt, after its write has resolved (section 13.3).

    The other kinds' entries stay as they are. The value is checked by the same validator the receipt uses, so the
    stored entry can only be one the receipt vocabulary allows.
    """
    if not request_id:
        raise ValueError("request_id is required")
    if not path.exists():
        return False
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT receipt_json FROM receipts WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            conn.rollback()
            return False
        data = _safe_loads(row[0])
        if not isinstance(data, Mapping):
            conn.rollback()
            raise ValueError("cannot update malformed stored receipt")
        kept = [item for item in (data.get("retention") or []) if item.get("kind") != entry.get("kind")]
        data = {**data, "retention": validate_retention([*kept, dict(entry)])}
        _assert_safe(data)
        conn.execute(
            "UPDATE receipts SET receipt_json = ? WHERE request_id = ?",
            (json.dumps(data, ensure_ascii=False, sort_keys=True), request_id),
        )
        conn.commit()
        return True


def file_under(request_ids: Collection[str], answer_id: str, *, path: Path = DB_PATH) -> int:
    """File ended tries that another model took over from under the request that counts; returns how many still run.

    One question is then one request in every list and total. A try that succeeded, went to a paid provider or cost
    money stays a request of its own, so no answer and no amount, known now or later, leaves the totals.
    """
    ids = sorted({item for item in request_ids if item and item != answer_id})
    if not ids or not answer_id or not path.exists():
        return 0
    which = f"request_id IN ({','.join('?' for _ in ids)}) AND parent_request_id IS NULL"
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM receipts WHERE request_id = ? AND parent_request_id IS NULL", (answer_id,)).fetchone() is None:
            conn.rollback()
            return 0
        conn.execute(
            "UPDATE receipts SET parent_request_id = ?, receipt_json = json_set(receipt_json, '$.parent_request_id', ?) "
            f"WHERE {which} AND status NOT IN ('succeeded', 'ok', 'in_progress') AND CASE WHEN json_valid(receipt_json) THEN "
            "COALESCE(json_extract(receipt_json, '$.remote'), 0) = 0 AND COALESCE(json_extract(receipt_json, '$.cost.usd'), 0) = 0 "
            "AND COALESCE(json_extract(receipt_json, '$.cost.cost_class'), '') NOT LIKE 'paid%' ELSE 0 END",
            (answer_id, answer_id, *ids),
        )
        running = conn.execute(f"SELECT COUNT(*) FROM receipts WHERE {which} AND status = 'in_progress'", ids).fetchone()[0]
        conn.commit()
        return int(running)


def merge_job_metadata(job_id: str, entries: Mapping[str, Any], *, path: Path = DB_PATH) -> int:
    """Set ``entries`` in the ``metadata`` of every stored receipt that belongs to ``job_id``. Idempotent: the same
    entries written twice are the same write. The result is checked by the same guard as any receipt. Returns how many
    receipts were updated (0 when none is stored yet)."""
    if not job_id:
        raise ValueError("job_id is required")
    if not path.exists():
        return 0
    updated = 0
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            stored = conn.execute("SELECT request_id, receipt_json FROM receipts WHERE job_id = ?", (job_id,)).fetchall()
            for request_id, raw in stored:
                data = _safe_loads(raw)
                if not isinstance(data, Mapping):
                    raise ValueError("cannot update malformed stored receipt")
                data = {**data, "metadata": {**(data.get("metadata") or {}), **entries}}
                _assert_safe(data)
                conn.execute("UPDATE receipts SET receipt_json = ? WHERE request_id = ?",
                             (json.dumps(data, ensure_ascii=False, sort_keys=True), request_id))
                updated += 1
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return updated


def note_kept_recording(request_id: str, until_ms: int, *, path: Path = DB_PATH) -> None:
    """Say on a failed transcription's stored receipt that its recording is in the person's history, and until when."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT receipt_json FROM receipts WHERE request_id = ?", (request_id,)).fetchone()
        data = _safe_loads(row[0]) if row is not None else None
        stt = (data.get("metadata") or {}).get("stt") if isinstance(data, Mapping) else None
        if not isinstance(stt, Mapping):
            conn.rollback()
            return
        data = {**data, "metadata": {**data["metadata"], "stt": {**stt, "kept": {"until_ms": int(until_ms)}}}}
        _assert_safe(data)
        conn.execute("UPDATE receipts SET receipt_json = ? WHERE request_id = ?",
                     (json.dumps(data, ensure_ascii=False, sort_keys=True), request_id))
        conn.commit()


def update_cost(
    request_id: str,
    cost: Mapping[str, Any],
    *,
    path: Path = DB_PATH,
) -> bool:
    """Replace the cost block on an existing persisted receipt."""

    if not request_id:
        raise ValueError("request_id is required")
    if not isinstance(cost, Mapping):
        raise TypeError("cost must be a mapping")
    assert_safe_mapping("receipt.cost", cost)
    if not path.exists():
        return False
    with _conn(path) as conn:
        # Read under the write lock, as finalize and update_phases do, so a
        # terminal write cannot land between this read and the update.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT receipt_json FROM receipts WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return False
        data = _safe_loads(row[0])
        if not isinstance(data, Mapping):
            conn.rollback()
            raise ValueError("cannot update malformed stored receipt")
        updated = _with_cost(data, cost)
        _assert_safe(updated)
        conn.execute(
            "UPDATE receipts SET receipt_json = ? WHERE request_id = ?",
            (json.dumps(updated, ensure_ascii=False, sort_keys=True), request_id),
        )
        conn.commit()
        return True


def record_dispatch(
    request_id: str,
    *,
    backend: str | None,
    started_at_ms: int,
    remote: bool,
    path: Path = DB_PATH,
) -> bool:
    """Record where a stored receipt's work ran and when it began. The first dispatch wins.

    ``remote`` can only turn on, so a request a provider served stays remote. The cost is
    not copied: the receipt that recorded it keeps it, so one request's spend is not counted twice.
    """
    if not request_id:
        raise ValueError("request_id is required")
    if not path.exists():
        return False
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT receipt_json FROM receipts WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return False
        data = _safe_loads(row[0])
        if not isinstance(data, Mapping):
            conn.rollback()
            raise ValueError("cannot update malformed stored receipt")
        if data.get("started_at_ms") is not None:
            conn.rollback()
            return False
        updated = {
            **data,
            "backend": backend,
            "started_at_ms": int(started_at_ms),
            "remote": bool(data.get("remote")) or bool(remote),
        }
        _assert_safe(updated)
        conn.execute(
            "UPDATE receipts SET receipt_json = ? WHERE request_id = ?",
            (json.dumps(updated, ensure_ascii=False, sort_keys=True), request_id),
        )
        conn.commit()
        return True


def _with_cost(data: Mapping[str, Any], cost: Mapping[str, Any]) -> dict[str, Any]:
    """Copy ``data`` with a reconciled cost block; only cost-owned fields change."""
    updated = dict(data)
    updated["remote"] = True
    updated["cost"] = dict(cost)
    metadata = updated.get("metadata")
    if isinstance(metadata, Mapping):
        metadata = dict(metadata)
        decisions = metadata.get("decisions")
        if isinstance(decisions, Mapping):
            decisions = dict(decisions)
            decisions["cost_usd"] = cost.get("usd")
            metadata["decisions"] = decisions
            updated["metadata"] = metadata
    return updated


_FALLBACK_FROM = "CASE WHEN json_valid(receipt_json) THEN json_extract(receipt_json, '$.metadata.stt.fallback_from') END"


def _followers(conn: sqlite3.Connection, rows: Iterable[tuple[str, Mapping[str, Any], int]]) -> dict[str, str]:
    """``{request_id: later request id}`` for the speech attempts among ``rows`` that a later attempt names.

    A later attempt of one request names the attempt before it (``metadata.stt.fallback_from``) when it is written, and
    the earlier receipt is never written again, so the reader joins the two. The later receipt is created at or after
    the earliest row asked about, which bounds the look-up to the page.
    """
    asked = {rid: created for rid, data, created in rows
             if isinstance(data.get("metadata"), Mapping) and isinstance(data["metadata"].get("stt"), Mapping)}
    if not asked:
        return {}
    floor, ids, found = min(asked.values()), sorted(asked), {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for earlier, later in conn.execute(
            f"SELECT {_FALLBACK_FROM}, request_id FROM receipts "
            f"WHERE created_at >= ? AND {_FALLBACK_FROM} IN ({','.join('?' for _ in chunk)})",
            [int(floor), *chunk],
        ):
            found.setdefault(earlier, later)
    return found


def _followed(data: Mapping[str, Any], later: str | None) -> Mapping[str, Any]:
    """``data`` with the request id of the attempt that took over, as a read-time fact; never stored."""
    if not later:
        return data
    metadata = dict(data["metadata"])
    metadata["stt"] = {**metadata["stt"], "fallback_to": later}
    return {**data, "metadata": metadata}


def usage_facts(
    since: int, *, app_ids: Iterable[str] | None = None, owner_key_hashes: Iterable[str] | None = None,
    path: Path = DB_PATH,
) -> list[tuple[int, str, dict[str, Any]]]:
    """``(created_at, request_id, facts)`` of every top-level request stored since then, newest first.

    With ``app_ids`` or ``owner_key_hashes``, rows of other apps and keys may be left out: it saves the read of
    everybody's requests for a person who made few. The caller still decides which rows it may use.

    ``facts`` has the shape of a receipt, with only what the Usage totals read. Requests with the same facts share one
    object, so a caller can judge each kind of request once; do not change it. A malformed receipt is left out.
    """
    order = "ORDER BY created_at DESC, request_id DESC"
    with reader(path) as conn:
        own = None if app_ids is None and owner_key_hashes is None else _own_rows(
            conn, since, app_ids or (), owner_key_hashes or ())
        if own is None:
            rows = conn.execute(
                f"SELECT created_at, request_id, {_USAGE_COLUMNS} FROM receipts INDEXED BY receipts_usage_2 "
                f"WHERE created_at >= ? AND parent_request_id IS NULL {order}", (since,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT created_at, request_id, {_USAGE_COLUMNS} FROM receipts "
                f"WHERE rowid IN ({','.join(map(str, own))}) {order}",
            ).fetchall()
    shared: dict[tuple[str, str | None], dict[str, Any]] = {}
    out = []
    for created_at, request_id, values, started in rows:
        if values is None:
            continue
        facts = shared.get((values, started))
        if facts is None:
            facts = shared[values, started] = _usage_receipt(json.loads(values), started)
        out.append((created_at, request_id, facts))
    return out


def _own_rows(
    conn: sqlite3.Connection, since: int, app_ids: Iterable[str], owner_key_hashes: Iterable[str],
) -> set[int] | None:
    """The rows of these apps and keys since then, or None when one read of all rows is quicker or safer."""
    rows: set[int] = set()
    # The indexes are named: with many keys the planner reads every request of the period instead.
    for index, column, owners in (("receipts_app_recent", "app_id", list(dict.fromkeys(app_ids))),
                                  ("receipts_owner_key_recent", _OWNER_KEY, list(dict.fromkeys(owner_key_hashes)))):
        if not owners:
            continue
        if len(owners) > _MAX_OWN_USAGE_ROWS:  # more names than SQLite is sure to take in one query
            return None
        try:
            rows.update(row[0] for row in conn.execute(
                f"SELECT rowid FROM receipts INDEXED BY {index} WHERE {column} IN ({','.join('?' for _ in owners)}) AND created_at >= ? "
                "AND parent_request_id IS NULL LIMIT ?", (*owners, since, _MAX_OWN_USAGE_ROWS + 1),
            ))
        except sqlite3.OperationalError:  # a store without the index: read all rows, as before
            return None
        if len(rows) > _MAX_OWN_USAGE_ROWS:
            return None
    return rows


def _usage_receipt(values: list[Any], started: str | None) -> dict[str, Any]:
    receipt: dict[str, Any] = {}
    for name, value in zip(_USAGE_FACTS, values, strict=True):
        *parents, leaf = name.split(".")
        holder = receipt
        for parent in parents:
            holder = holder.setdefault(parent, {})
        holder[leaf] = value
    if started is not None:  # A receipt from before start times were recorded has no such key.
        receipt["started_at_ms"] = None if started == "null" else 1
    return receipt


def stored(request_ids: Iterable[str], *, path: Path = DB_PATH) -> list[dict[str, Any]]:
    """The receipts as they are stored, with ``_stored_at``: internal use only, nothing is filtered or projected."""
    ids = sorted(set(request_ids))
    out = []
    with reader(path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for raw, created_at in conn.execute(
                f"SELECT receipt_json, created_at FROM receipts WHERE request_id IN ({','.join('?' for _ in chunk)})", chunk,
            ):
                if isinstance(data := _safe_loads(raw), dict):
                    out.append({**data, "_stored_at": created_at})
    return out


def maker_facts(request_ids: Iterable[str], *, path: Path = DB_PATH) -> dict[str, dict[str, Any]]:
    """The two stored fields that decide who made an asset, before loading a full receipt.

    Internal receipt projection changes neither field. Invalid retention entries are
    omitted independently. Read from the JSON just as get_many does, even if the
    separate App column disagrees. For nonstandard JSON defer to the normal reader.
    """
    ids = sorted(set(request_ids))
    result = {}
    fallback = []
    with _conn(path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for key, raw in conn.execute(
                "SELECT request_id, CASE WHEN json_valid(receipt_json) AND NOT instr(receipt_json, char(0)) THEN "
                "json_extract(receipt_json, '$.app_id', '$.maker_person_id') END "
                f"FROM receipts WHERE request_id IN ({','.join('?' for _ in chunk)})", chunk,
            ):
                pair = _safe_loads(raw) if raw is not None else None
                if not isinstance(pair, list):  # Python refuses some damaged records that SQLite reads
                    fallback.append(key)
                    continue
                app, maker = pair
                result[key] = {"app_id": app, "maker_person_id": maker}
    if fallback:
        result.update(get_many(fallback, path=path))
    return result


def get_many(
    request_ids: Iterable[str],
    *,
    audience: str = "internal",
    viewer_person_id: str | None = None,
    now_ms: int | None = None,
    stale_after_ms: int = STALE_AFTER_MS,
    path: Path = DB_PATH,
) -> dict[str, dict[str, Any]]:
    """Return ``{request_id: receipt}`` as ``get`` would, in one query per 500 ids."""
    ids = sorted({value for value in request_ids if value})
    out: dict[str, dict[str, Any]] = {}
    with _conn(path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            rows = conn.execute(
                "SELECT request_id, receipt_json, created_at FROM receipts "
                f"WHERE request_id IN ({','.join('?' for _ in chunk)})",
                chunk,
            ).fetchall()
            loaded = [(row[0], data, int(row[2])) for row in rows if isinstance(data := _safe_loads(row[1]), Mapping)]
            later = _followers(conn, loaded)
            for request_id, data, created_at in loaded:
                data = _followed(data, later.get(request_id))
                receipt = _filter_for_audience(
                    _project_incomplete(data, now_ms=now_ms, stale_after_ms=stale_after_ms), audience,
                    viewer_person_id=viewer_person_id,
                )
                receipt.setdefault("_stored_at", created_at)
                out[request_id] = receipt
    return out


def get(
    request_id: str,
    *,
    audience: str = "internal",
    viewer_person_id: str | None = None,
    now_ms: int | None = None,
    stale_after_ms: int = STALE_AFTER_MS,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Return the stored receipt filtered for ``audience``, or None."""
    found = get_with_created_at(
        request_id, audience=audience, viewer_person_id=viewer_person_id,
        now_ms=now_ms, stale_after_ms=stale_after_ms, path=path,
    )
    return None if found is None else found[0]


def get_with_created_at(
    request_id: str,
    *,
    audience: str = "internal",
    viewer_person_id: str | None = None,
    now_ms: int | None = None,
    stale_after_ms: int = STALE_AFTER_MS,
    path: Path = DB_PATH,
) -> tuple[dict[str, Any], float] | None:
    """Return ``(receipt, created_at)``; ``created_at`` is the table column, as the lists show it."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT receipt_json, created_at FROM receipts WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        data = _safe_loads(row[0]) if row else None
        if not isinstance(data, Mapping):
            return None
        data = _followed(data, _followers(conn, [(request_id, data, int(row[1]))]).get(request_id))
    out = _filter_for_audience(
        _project_incomplete(data, now_ms=now_ms, stale_after_ms=stale_after_ms), audience,
        viewer_person_id=viewer_person_id,
    )
    out.setdefault("_stored_at", int(row[1]))
    return out, row[1]


def recent(
    limit: int = 50,
    *,
    audience: str = "internal",
    viewer_person_id: str | None = None,
    app_profile: str | None = None,
    app_ids: list[str] | None = None,
    owner_key_hashes: list[str] | None = None,
    maker_person_id: str | None = None,
    include_null_app_id: bool = False,
    since_s: int | None = None,
    input_kind: str | None = None,
    model: str | None = None,
    before: tuple[int, str] | None = None,
    outer_only: bool = True,
    now_ms: int | None = None,
    stale_after_ms: int = STALE_AFTER_MS,
    path: Path = DB_PATH,
) -> list[dict[str, Any]]:
    """Return up to ``limit`` most-recent receipts, newest first.

    Optional filters: ``app_profile`` (exact match), ``app_ids`` (member-scope:
    return only receipts whose ``app_id`` is in this allow-list), and
    ``since_s`` (only receipts written within the last N seconds). ``input_kind``
    keeps requests that carried at least one input part of that kind (text, image,
    audio, video, file) and ``model`` those asked for, or served by, that model id. ``before`` is a
    keyset cursor, ``(created_at, request_id)`` of the last row a caller read: only
    rows that sort after it in this order are returned.

    ``app_ids`` is a positive membership filter. An empty list returns no rows
    unless ``include_null_app_id`` is set for an owner-only instance feed.
    Scoped member views must leave ``include_null_app_id`` false so NULL-app
    receipts are never attributed to a person.
    """
    if limit <= 0:
        return []
    if (
        app_ids is not None or owner_key_hashes is not None
    ) and not app_ids and not owner_key_hashes and not include_null_app_id:
        # The caller explicitly owns no Apps — never fall through to an
        # unfiltered query (that would leak everyone's receipts).
        return []
    clauses: list[str] = []
    params: list[Any] = []
    # Each app and each key whose requests may be returned: any one of them admits a row.
    owners: list[tuple[str, list[Any]]] = [("app_id = ?", [app_id]) for app_id in dict.fromkeys(app_ids or ())]
    owners += [(f"{_OWNER_KEY} = ?", [key]) for key in dict.fromkeys(owner_key_hashes or ())]
    if include_null_app_id and (app_ids is not None or owner_key_hashes is not None):
        owners.append(("app_id IS NULL", []))
    if app_profile is not None:
        clauses.append("app_profile = ?")
        params.append(app_profile)
    if maker_person_id is not None:
        clauses.append(f"{MAKER} = ?")
        params.append(maker_person_id)
    if since_s is not None:
        clauses.append("created_at >= ?")
        params.append(int(time.time()) - int(since_s))
    if input_kind is not None:
        if input_kind not in INPUT_KINDS:
            raise ValueError(f"input_kind must be one of {sorted(INPUT_KINDS)}")
        clauses.append("json_extract(receipt_json, ?) > 0")
        params.append(f"$.input_parts.counts.{input_kind}")
    if model is not None:
        clauses.append("(json_extract(receipt_json, '$.requested_model') = ? OR json_extract(receipt_json, '$.resolved_model') = ?)")
        params.extend([model, model])
    if before is not None:
        clauses.append("(created_at < ? OR (created_at = ? AND request_id < ?))")
        params.extend([int(before[0]), int(before[0]), str(before[1])])
    if outer_only:
        # The unary plus keeps SQLite on the created_at index. Without it the planner takes the
        # parent_request_id index and sorts every top-level receipt to return a handful.
        clauses.append("+parent_request_id IS NULL")
    newest = " ORDER BY created_at DESC, request_id DESC LIMIT ?"
    if owners and len(owners) <= _MAX_OWNER_WALKS:
        # The newest ``limit`` of each owner, each read in order from its index, hold the newest ``limit`` of all.
        # One query for all of them reads and parses every receipt in the store (540 ms at 110k rows, 1 ms with this).
        walks = " UNION ".join(
            f"SELECT * FROM (SELECT rowid FROM receipts WHERE {' AND '.join([owned, *clauses])}{newest})" for owned, _ in owners)
        params = [value for _, owned in owners for value in [*owned, *params, int(limit)]]
        clauses = [f"rowid IN ({walks})"]
    elif owners:
        clauses.insert(0, "(" + " OR ".join(owned for owned, _ in owners) + ")")
        params = [*(value for _, owned in owners for value in owned), *params]
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    # Newest first with no owner filter: walk the created_at index and stop after `limit` rows.
    # Left to itself the planner flips between that and a full scan with a full sort on the
    # value of LIMIT (3 and 5 plan differently), so the index is named.
    ordered = (" INDEXED BY receipts_created_at"
               if not owners and maker_person_id is None else "")

    with _conn(path) as conn:
        query = f"SELECT receipt_json, created_at FROM receipts{ordered}{where}{newest}"
        try:
            rows = conn.execute(query, params).fetchall()
        except sqlite3.OperationalError:
            if not ordered:
                raise
            rows = conn.execute(query.replace(ordered, "", 1), params).fetchall()  # a database without the index

        loaded = [(data["request_id"], data, int(created_at)) for receipt_json, created_at in rows
                  if isinstance(data := _safe_loads(receipt_json), Mapping) and isinstance(data.get("request_id"), str)]
        later = _followers(conn, loaded)
    out: list[dict[str, Any]] = []
    for request_id, data, created_at in loaded:
        data = _followed(data, later.get(request_id))
        filtered = _filter_for_audience(
            _project_incomplete(data, now_ms=now_ms, stale_after_ms=stale_after_ms), audience,
            viewer_person_id=viewer_person_id,
        )
        filtered.setdefault("_stored_at", int(created_at))
        out.append(filtered)
    return out


PLAN_TOKEN_SPANS = {"day": 86_400, "week": 7 * 86_400}
_PLAN_TOKEN_FIELDS = ("input_tokens", "output_tokens")
# Counts the plan reports only on some routes: a total shows one only when a counted attempt reported it.
_PLAN_TOKEN_REPORTED_FIELDS = ("cached_input_tokens", "cache_write_tokens", "reasoning_tokens")

# Each sent attempt names the connection it ran on (gateway.model_routes), so a plan attempt that
# refused before a paid winner still counts on its plan, and the winner is counted once.
_PLAN_ATTEMPTS = (
    "SELECT r.request_id, r.created_at, json_extract(a.value, '$.usage'), json_extract(a.value, '$.generation') "
    "FROM receipts r, json_each(r.receipt_json, '$.metadata.route_attempts') a "
    "WHERE r.created_at BETWEEN ? AND ? AND json_extract(a.value, '$.connection_id') = ?")
# A receipt written before attempts named their connection counts its request usage once. Its last
# attempt ran on metadata.connection_id; a skipped last attempt sent nothing.
_PLAN_LEGACY = (
    "SELECT request_id, created_at, json_extract(receipt_json, '$.usage'), NULL FROM receipts "
    "WHERE created_at BETWEEN ? AND ? AND json_extract(receipt_json, '$.metadata.connection_id') = ? "
    "AND NOT EXISTS (SELECT 1 FROM json_each(receipt_json, '$.metadata.route_attempts') a "
    "WHERE json_extract(a.value, '$.connection_id') IS NOT NULL) "
    "AND coalesce(json_extract(receipt_json, '$.metadata.route_attempts[#-1].outcome'), '') != 'skipped'")


def _usage_counts(usage_json: Any) -> dict[str, int]:
    usage = json.loads(usage_json) if isinstance(usage_json, str) else None
    return {key: value for key, value in usage.items() if type(value) is int and value >= 0} if isinstance(usage, dict) else {}


def _add_counts(window: dict[str, Any], usage: Mapping[str, int]) -> None:
    if "input_tokens" not in usage or "output_tokens" not in usage:
        window["incomplete_attempts"] += 1
    for field in _PLAN_TOKEN_FIELDS:
        window[field] += usage.get(field, 0)
    for field in _PLAN_TOKEN_REPORTED_FIELDS:
        if field in usage:
            window[field] = window.get(field, 0) + usage[field]


def plan_token_totals(connection_id: str, *, now: int | None = None, path: Path = DB_PATH,
                      generation: int | None = None, signed_in_at: int | None = None) -> dict[str, Any]:
    """Requests and tokens the receipts counted on one plan connection in the last 24 hours and 7 days.

    Every sent attempt on the connection counts once with the upstream's own usage figures; a receipt
    from before attempts named their connection counts its request usage and is reported as legacy.
    ``incomplete_attempts`` counts attempts without both input and output counts, which the totals
    understate. ``covered_since`` is when the kept receipts start within the window (later than the
    window's start after pruning or on a new install); None means no receipt was read, not zero use.

    With ``generation``, ``sign_in`` holds the same windows for that sign-in alone, from
    ``signed_in_at``: only attempts stamped with that generation count. A count with no stamp cannot
    belong to it and is reported in ``unattributed_requests``; another sign-in's attempts are left out.
    """
    now = int(time.time()) if now is None else int(now)
    spans = {name: now - seconds for name, seconds in PLAN_TOKEN_SPANS.items()}

    def empty(**extra: Any) -> dict[str, Any]:
        return {"requests": 0, **{field: 0 for field in _PLAN_TOKEN_FIELDS}, **extra,
                "incomplete_attempts": 0, "covered_since": None}

    totals: dict[str, Any] = {name: empty(legacy_requests=0) for name in spans}
    totals["read_at"] = now
    sign_in: dict[str, Any] | None = None
    if generation is not None:
        since = int(signed_in_at or 0)
        sign_in = {"generation": generation, "since": since, **{name: empty(unattributed_requests=0) for name in spans}}
        totals["sign_in"] = sign_in
    if not Path(path).exists():
        return totals
    with reader(path) as conn:
        oldest = conn.execute("SELECT MIN(created_at) FROM receipts").fetchone()[0]
        params = (min(spans.values()), now, connection_id)
        counted = [(*row, False) for row in conn.execute(_PLAN_ATTEMPTS, params)]
        counted += [(*row, True) for row in conn.execute(_PLAN_LEGACY, params)]
    if oldest is None:
        return totals
    for name, start in spans.items():
        window = totals[name]
        window["covered_since"] = max(start, int(oldest))
        requests = set()
        for request_id, created_at, usage_json, _stamp, legacy in counted:
            if created_at < start:
                continue
            requests.add(request_id)
            window["legacy_requests"] += legacy
            _add_counts(window, _usage_counts(usage_json))
        window["requests"] = len(requests)
        if sign_in is None:
            continue
        mine = sign_in[name]
        start = max(start, sign_in["since"])
        mine["covered_since"] = max(start, int(oldest))
        requests, unattributed = set(), set()
        for request_id, created_at, usage_json, stamp, _legacy in counted:
            if created_at < start:
                continue
            if stamp is None:
                unattributed.add(request_id)
            elif stamp == generation:
                requests.add(request_id)
                _add_counts(mine, _usage_counts(usage_json))
        mine["requests"], mine["unattributed_requests"] = len(requests), len(unattributed - requests)
    return totals


def retention_days(admin_path: Path) -> int | None:
    """Read the owner choice on each maintenance run, including after restart."""
    from gateway import admin_store

    record = admin_store.get_operator_setting(RETENTION_SETTING_KEY, path=admin_path)
    days = record["value"].get("retention_days") if record else None
    if (days is not None and type(days) is not int) or days not in RETENTION_DAYS:
        raise ValueError("invalid receipt retention setting")
    return days


def prune(retain_s: int | None = RETAIN_S, path: Path = DB_PATH,
          *, fact_store_path: Path | None = None) -> int:
    """Delete expired history and release facts from the configured media store."""
    if retain_s is None:
        return 0
    cutoff = int(time.time()) - int(retain_s)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        expired_ids = _expired_ids(conn, cutoff)
        deleted = _delete_before(conn, cutoff)
        conn.commit()
    _release_expired_fact_refs(expired_ids, fact_store_path)
    return deleted


def history_floor(path: Path = DB_PATH) -> int:
    """Earliest known-complete receipt history; persisted independently of expiry."""
    with _conn(path) as conn:
        return conn.execute("SELECT floor FROM receipt_history WHERE singleton = 1").fetchone()[0]


def _delete_before(conn: sqlite3.Connection, cutoff: int | None) -> int:
    """Advance coverage in the same transaction as deletion, never backward."""
    deleted = conn.execute("DELETE FROM receipts WHERE created_at < ?", (cutoff,)).rowcount
    if deleted:
        conn.execute("UPDATE receipt_history SET floor = MAX(floor, ?) WHERE singleton = 1",
                     (cutoff,))
    return deleted


def _expired_ids(conn: sqlite3.Connection, cutoff: int | None) -> list[str]:
    if cutoff is None:
        return []
    return [row[0] for row in conn.execute("SELECT request_id FROM receipts WHERE created_at < ?", (cutoff,))]


def _release_expired_fact_refs(ids: list[str], fact_store_path: Path | None) -> bool:
    """Release metadata after receipt expiry commits; failure never restores history."""
    if not ids:
        return True
    if fact_store_path is None or not Path(fact_store_path).exists():
        logging.getLogger(__name__).warning("Receipt fact cleanup skipped: fact store path is missing")
        return True
    from gateway import media_jobs

    try:
        for offset in range(0, len(ids), 100):
            if offset:
                # Maintenance runs in a worker. Release the write lock long
                # enough for waiting request writers before the next batch.
                time.sleep(0.01)
            media_jobs.release_fact_reference_batch("receipt", ids[offset:offset + 100], path=fact_store_path)
    except Exception as error:
        logging.getLogger(__name__).warning("Receipt fact cleanup pending: %s", type(error).__name__)
        return False
    return True


def _sweep_orphan_fact_refs(path: Path, fact_store_path: Path | None) -> None:
    if fact_store_path is None or not Path(fact_store_path).exists():
        logging.getLogger(__name__).warning("Receipt fact orphan sweep pending: fact store path is missing")
        return
    from gateway import media_jobs

    after = ""
    try:
        # Facts commit just before their receipt on some write paths. A new
        # source is not an orphan until that bounded write window has passed.
        older_than = int(time.time()) - 300
        while ids := media_jobs.receipt_fact_source_ids(after=after, older_than=older_than, path=fact_store_path):
            after = ids[-1]
            with _conn(path) as conn:
                live = {row[0] for row in conn.execute(
                    "SELECT request_id FROM receipts WHERE request_id IN (" + ",".join("?" for _ in ids) + ")", ids,
                )}
            if not _release_expired_fact_refs([item for item in ids if item not in live], fact_store_path):
                return
    except Exception as error:
        logging.getLogger(__name__).warning("Receipt fact orphan sweep pending: %s", type(error).__name__)


def retention_preview(days: int | None, *, path: Path = DB_PATH) -> dict[str, Any]:
    cutoff = int(time.time()) - days * 86400 if days is not None else None
    with _conn(path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM receipts WHERE created_at < ?", (cutoff,)).fetchone()[0]
    return {"cutoff": cutoff, "delete_count": count}


class RetentionPreviewChanged(ValueError):
    """The owner must see a fresh count before saving."""


def save_retention(
    days: int | None, preview: Mapping[str, Any] | None,
    save_setting: Callable[[], Any], *, path: Path = DB_PATH,
    fact_store_path: Path | None = None,
    on_cleanup_failure: Callable[[], Any] | None = None,
) -> int:
    """Validate the preview under a write lock, save the choice, then delete.

    Holding the receipt lock also serializes hourly maintenance with saves.
    The two files cannot commit atomically: if deletion fails after the setting
    commits, maintenance retries the persisted choice at startup or hourly.
    """
    cutoff = None
    if days is not None:
        if not isinstance(preview, Mapping) or set(preview) != {"cutoff", "delete_count"}:
            raise RetentionPreviewChanged("Preview receipt deletion before saving.")
        cutoff = preview["cutoff"]
        count = preview["delete_count"]
        latest = int(time.time()) - days * 86400
        if (type(cutoff) is not int or type(count) is not int or count < 0
                or not latest - 900 <= cutoff <= latest):
            raise RetentionPreviewChanged("Preview expired. Review the new deletion count.")
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if cutoff is not None:
            count = conn.execute("SELECT COUNT(*) FROM receipts WHERE created_at < ?", (cutoff,)).fetchone()[0]
            if count != preview["delete_count"]:
                raise RetentionPreviewChanged("Receipt count changed. Review the new deletion count.")
        save_setting()
        expired_ids = _expired_ids(conn, cutoff)
        deleted = _delete_before(conn, cutoff)
        conn.commit()
    if not _release_expired_fact_refs(expired_ids, fact_store_path) and on_cleanup_failure is not None:
        on_cleanup_failure()
    return deleted


def maintain(admin_path: Path, *, path: Path = DB_PATH,
             fact_store_path: Path | None = None) -> int:
    """Apply saved expiry and reclaim at most 256 free pages off request paths."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        days = retention_days(admin_path)
        cutoff = int(time.time()) - days * 86400 if days is not None else None
        expired_ids = _expired_ids(conn, cutoff)
        deleted = _delete_before(conn, cutoff)
        conn.commit()
        conn.execute("PRAGMA incremental_vacuum(256)").fetchall()
    _release_expired_fact_refs(expired_ids, fact_store_path)
    _sweep_orphan_fact_refs(path, fact_store_path)
    return deleted


def compact(path: Path) -> dict[str, int | bool]:
    """Explicit offline maintenance; never called by the gateway or its API.

    SQLite holds the necessary locks during the rebuild, so concurrent writers
    wait or report busy rather than losing rows. Schedule during quiet hours.
    """
    if not path.is_file():
        raise ValueError("receipt database does not exist")
    with _conn(path) as conn:
        before = (conn.execute("PRAGMA page_count").fetchone()[0]
                  * conn.execute("PRAGMA page_size").fetchone()[0])
        before_files = _file_bytes(path)
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")
        after = (conn.execute("PRAGMA page_count").fetchone()[0]
                 * conn.execute("PRAGMA page_size").fetchone()[0])
        checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        after_files = _file_bytes(path)
    # Keep the original logical byte fields for existing command consumers.
    return {"before_bytes": before, "after_bytes": after,
            "before_logical_bytes": before, "after_logical_bytes": after,
            **{f"before_{key}": value for key, value in before_files.items()},
            **{f"after_{key}": value for key, value in after_files.items()},
            "checkpoint_pending": bool(checkpoint[0])}


def _file_bytes(path: Path) -> dict[str, int]:
    main = path.stat().st_size
    try:
        wal = Path(str(path) + "-wal").stat().st_size
    except FileNotFoundError:
        wal = 0
    return {"main_bytes": main, "wal_bytes": wal, "physical_bytes": main + wal}


def count(path: Path = DB_PATH, *, outer_only: bool = True) -> int:
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM receipts" + (" WHERE parent_request_id IS NULL" if outer_only else "")
        ).fetchone()
        return int(row[0]) if row else 0


def schema_version(path: Path = DB_PATH) -> int | None:
    with _conn(path) as conn:
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        return int(row[0]) if row else None


def _safe_loads(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


__all__ = [
    "DB_PATH",
    "RETAIN_S",
    "STALE_AFTER_MS",
    "SCHEMA_VERSION",
    "init_db",
    "get_many",
    "begin",
    "finalize",
    "record",
    "get",
    "recent",
    "prune",
    "history_floor",
    "retention_days",
    "retention_preview",
    "save_retention",
    "maintain",
    "compact",
    "count",
    "schema_version",
]
