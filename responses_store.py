"""SQLite-backed persistence for the OpenAI Responses API.

The Responses API supports server-side conversation state. The runtime
defaults to `store: true` for people whose prompt memory is enabled;
callers without a person must opt in and have a stable credential scope.
Stored responses let a later request with `previous_response_id` chain off
the conversation. We also need this for
GET/DELETE /v1/responses/{id}.

Layout mirrors metrics_store.py: stdlib sqlite3, WAL mode, integrity check
on startup, short-lived reader connections, one long-lived writer is
optional but not required (this store sees << 1 write/sec).

Saved conversations remain until explicit deletion or a privacy erasure request.
"""

from __future__ import annotations

import json
import responses_translator
from gateway.compat import get_env
from gateway.sqlite_startup import connect, store_startup
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

_default_db = Path(__file__).parent / "data" / "responses.db"
DB_PATH = Path(get_env("AZIZAM_RESPONSES_DB", _default_db))

SCHEMA_VERSION = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS responses (
  id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  model TEXT,
  previous_response_id TEXT,
  request_json TEXT NOT NULL,
  response_json TEXT NOT NULL,
  api_key_name TEXT,
  person_id TEXT,
  app_id TEXT,
  owner_key_hash TEXT
);
CREATE INDEX IF NOT EXISTS responses_created_at ON responses(created_at);
CREATE INDEX IF NOT EXISTS responses_previous ON responses(previous_response_id);

-- Which saved responses hold an item id, so an item_reference is an index lookup.
CREATE TABLE IF NOT EXISTS response_items (
  item_id TEXT NOT NULL,
  response_id TEXT NOT NULL,
  PRIMARY KEY (item_id, response_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS response_items_response ON response_items(response_id);
CREATE TRIGGER IF NOT EXISTS responses_drop_items AFTER DELETE ON responses
BEGIN
  DELETE FROM response_items WHERE response_id = OLD.id;
END;

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
"""


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA busy_timeout=5000;")


def _exec_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(responses)")}
    for column in ("person_id", "app_id", "owner_key_hash"):
        if column not in columns:
            conn.execute(f"ALTER TABLE responses ADD COLUMN {column} TEXT")
    # Older rows have no trustworthy identity. Leave their scope unset; the
    # runtime hides them instead of guessing ownership from display names.
    row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    if row is not None and row[0] < 3:
        # Index the items of conversations saved before the index existed.
        for response_id, request_json, response_json in conn.execute(
            "SELECT id, request_json, response_json FROM responses"
        ):
            _index_items(conn, response_id, _safe_loads(request_json), _safe_loads(response_json))
    if row is None:
        conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
    else:
        conn.execute("UPDATE schema_version SET version=?", (SCHEMA_VERSION,))
    conn.commit()


def init_db(path: Path = DB_PATH) -> None:
    """Check existing data safely, then initialize the schema."""
    with store_startup(path):
        from gateway import private_io
        private_io.prepare_private_database(path)
        conn = sqlite3.connect(str(path), timeout=5.0)
        try:
            _apply_pragmas(conn)
            _exec_schema(conn)
        finally:
            conn.close()


def _index_items(conn: sqlite3.Connection, response_id: str, request_json: Any, response_json: Any) -> None:
    items = responses_translator.stored_items(request_json, response_json, response_id=response_id)
    conn.execute("DELETE FROM response_items WHERE response_id=?", (response_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO response_items (item_id, response_id) VALUES (?, ?)",
        [(item["id"], response_id) for item in items],
    )


@contextmanager
def _conn(path: Path = DB_PATH):
    conn = connect(path, timeout=5.0)
    try:
        _apply_pragmas(conn)
        yield conn
    finally:
        conn.close()


def save(
    response_id: str,
    *,
    created_at: int,
    model: Optional[str],
    previous_response_id: Optional[str],
    request_json: dict,
    response_json: dict,
    api_key_name: Optional[str] = None,
    person_id: Optional[str] = None,
    app_id: Optional[str] = None,
    owner_key_hash: Optional[str] = None,
    path: Path = DB_PATH,
) -> None:
    """Persist a response. INSERT OR REPLACE so retries are idempotent."""
    encoded_request = json.dumps(request_json, ensure_ascii=False)
    encoded_response = json.dumps(response_json, ensure_ascii=False)
    if not any(isinstance(value, str) and value.strip() for value in (app_id, owner_key_hash)):
        raise ValueError("Saved responses require a stable App or credential scope")
    with _conn(path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO responses "
            "(id, created_at, model, previous_response_id, request_json, response_json, api_key_name, "
            "person_id, app_id, owner_key_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                response_id,
                int(created_at),
                model,
                previous_response_id,
                encoded_request,
                encoded_response,
                api_key_name,
                person_id,
                app_id,
                owner_key_hash,
            ),
        )
        _index_items(conn, response_id, request_json, response_json)
        conn.commit()


def get(response_id: str, path: Path = DB_PATH) -> Optional[dict]:
    """Return the stored row as a dict, or None."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT id, created_at, model, previous_response_id, request_json, response_json, api_key_name, "
            "person_id, app_id, owner_key_hash "
            "FROM responses WHERE id = ?",
            (response_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "created_at": row[1],
            "model": row[2],
            "previous_response_id": row[3],
            "request_json": _safe_loads(row[4]),
            "response_json": _safe_loads(row[5]),
            "api_key_name": row[6],
            "person_id": row[7],
            "app_id": row[8],
            "owner_key_hash": row[9],
        }


def find_item(item_id: str, visible: Callable[[dict], bool], path: Path = DB_PATH) -> Optional[dict]:
    """The newest saved item with *item_id* in a response that *visible* allows.

    Only the responses the index names for this id are read.
    """
    with _conn(path) as conn:
        rows = conn.execute(
            # CROSS JOIN makes SQLite start from the index, not from the responses.
            "SELECT r.id, r.person_id, r.app_id, r.owner_key_hash FROM response_items i "
            "CROSS JOIN responses r ON r.id = i.response_id WHERE i.item_id = ? "
            "ORDER BY r.created_at DESC, r.rowid DESC",
            (item_id,),
        ).fetchall()
    for response_id, person_id, app_id, owner_key_hash in rows:
        if not visible({"person_id": person_id, "app_id": app_id, "owner_key_hash": owner_key_hash}):
            continue
        row = get(response_id, path=path)
        if row is None:
            continue
        for item in reversed(responses_translator.stored_items(
            row["request_json"], row["response_json"], response_id=response_id
        )):
            if item["id"] == item_id:
                return item
    return None


def delete(response_id: str, path: Path = DB_PATH) -> bool:
    """Delete a stored response. Returns True if the row existed."""
    with _conn(path) as conn:
        cur = conn.execute("DELETE FROM responses WHERE id = ?", (response_id,))
        conn.commit()
        return cur.rowcount > 0


def delete_all(path: Path = DB_PATH) -> int:
    """Discard stored conversations when the household disables prompt retention."""
    with _conn(path) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        cur = conn.execute("DELETE FROM responses")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return cur.rowcount


def delete_all_before(cutoff: int, path: Path = DB_PATH) -> int:
    with _conn(path) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        cur = conn.execute("DELETE FROM responses WHERE created_at<=?", (int(cutoff),))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return cur.rowcount


def delete_person(person_id: str, path: Path = DB_PATH) -> int:
    """Discard one person's stored conversations without removing media."""
    return _delete_person_rows(person_id, None, path)


def delete_person_before(person_id: str, cutoff: int, path: Path = DB_PATH) -> int:
    """Discard this person's conversations started at or before an erasure."""
    return _delete_person_rows(person_id, cutoff, path)


def _delete_person_rows(person_id: str, cutoff: int | None, path: Path) -> int:
    if not Path(path).exists():
        return 0
    with _conn(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(responses)")}
        if "person_id" not in columns:
            # An absent store has no conversations. Pre-scope legacy rows
            # have no trustworthy person and remain invisible until pruning.
            return 0
        conn.execute("PRAGMA secure_delete=ON")
        if cutoff is None:
            cur = conn.execute("DELETE FROM responses WHERE person_id=?", (person_id,))
        else:
            cur = conn.execute(
                "DELETE FROM responses WHERE person_id=? AND created_at<=?", (person_id, cutoff),
            )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return cur.rowcount


def walk_chain(response_id: str, *, path: Path = DB_PATH) -> list[dict]:
    """Walk previous_response_id pointers oldest-first.

    Returns every stored row from the earliest ancestor to the given id
    (inclusive). Stops when a pointer dangles: the oldest row then still names
    a previous response, which tells the caller that the chain is not whole.
    """
    chain: list[dict] = []
    cur_id: Optional[str] = response_id
    seen: set[str] = set()
    while cur_id and cur_id not in seen:
        seen.add(cur_id)
        row = get(cur_id, path=path)
        if row is None:
            break
        chain.append(row)
        cur_id = row.get("previous_response_id")
    chain.reverse()
    return chain


def count(path: Path = DB_PATH) -> int:
    with _conn(path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM responses").fetchone()
        return int(row[0]) if row else 0


def _safe_loads(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None
