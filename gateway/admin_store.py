"""SQLite-backed durable store for admin / control-plane state.

This module separates *durable facts* (who exists, what they have, what was
done) from *policy decisions* (what they're allowed to do right now). The
policy evaluator lives in :mod:`gateway.policy`; this store persists the
access-plan documents (:mod:`gateway.access_plans`) and who holds them.

It also separates the *data plane* (apps making API calls, data-plane
credentials attached to an app) from the *control plane* (humans and service
accounts making admin mutations, admin credentials attached to a user or
service account).

Layout mirrors ``receipt_store.py``: stdlib ``sqlite3``, WAL mode, integrity
check on startup, short-lived connections, explicit schema version.

Storage invariants
------------------

* Raw API keys / provider secrets are NEVER stored. Callers hash the secret
  and pass us the hash + key prefix. We store the hash; the prefix is only
  used to render a non-secret display value (``svc_live_abcd…``).
* Stable generated IDs use prefixes per entity kind (``usr_``, ``svc_``,
  ``app_``, ``plan_``, ``cred_``, ``aud_``).
* OIDC users are unique by ``(issuer, subject)`` — re-logins update profile
  data but preserve the row ID, so anything pointing at the user (apps,
  credentials, role assignments) stays stable.

The HTTP surface (OIDC callback, dashboard, admin API) is intentionally out
of scope here — this module is the durable substrate those routes call into.
"""

from __future__ import annotations

from gateway import app_binding_guard, management_keys, request_connections, secret_store, session_guard, sign_in_policy
from gateway import retention as retention_contract
from gateway.access_plans import AccessPlan
from gateway.compat import get_env
from gateway.management_keys import SetupKey
from gateway.receipt_context import person_label
from gateway.sqlite_startup import check_quarantine_pending, connect, store_startup

import contextvars
import json
import os
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager, nullcontext
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

_default_db = Path(__file__).resolve().parent.parent / "data" / "admin.db"
DB_PATH = Path(get_env("AZIZAM_ADMIN_DB")) if get_env("AZIZAM_ADMIN_DB") else _default_db

SCHEMA_VERSION = 24
# Schema 7 replaced profiles with access plans (gateway.access_plan_migration).
_PRE_ACCESS_PLANS_VERSION = 6
_ACCESS_PLANS_VERSION = 7
# Schema 8 records the host each existing service credential was configured for
# (gateway.credential_origin_migration).
_CREDENTIAL_ORIGIN_VERSION = 8
# Schema 9 moves the sign-in allow-lists into sign-in rules and marks the
# administrator grants the identity provider gave
# (gateway.signin_rules_migration).
_SIGNIN_RULES_VERSION = 9
_ENGINE_RECORD_V2_VERSION = 10
# Schema 11 moves every inline secret of a stored record into the encrypted store (gateway.secret_externalize_migration).
_SECRET_REFS_VERSION = 11
# Schema 12 records the address each lifecycle driver key was configured for (gateway.driver_key_origin_migration).
_DRIVER_KEY_ORIGIN_VERSION = 12
# Schema 13 binds the credentials stored with each URL field to its effective origin (gateway.url_binding_migration).
_URL_BINDING_VERSION = 13
# Schema 14 moves operator setting ``prompt_memory`` to ``retention`` (gateway.retention_migration). An older gateway
# refuses a database at this version, so it cannot read the household policy as if it were unset.
_RETENTION_KEY_VERSION = 14
# Schema 15 adds mode-specific long-audio defaults to matching transcription records
# (gateway.stt_chunking_upgrade; the rules are registry/stt_chunking_upgrades.yml).
_STT_CHUNKING_VERSION = 15
# Schema 17 keys member rows and erasure cutoffs by preference group (gateway.retention_migration.migrate_group_keys;
# REQUEST_RETENTION.md section 12). The layout is what decides whether the rebuild runs, so it is idempotent.
# Schema 18 adds the per-credential request-history privacy permission, default off (D52).
_RETENTION_GROUPS_VERSION = 17
# Schema 19 lets a person keep a picture the gateway made for them (gateway/avatars.py). The avatar choice gains a
# word, and SQLite cannot widen a CHECK in place, so _rebuild_user_avatars rebuilds the table.
_GENERATED_AVATAR_VERSION = 19
# Schema 20 keeps the automatic default for a person with no picture (gateway/avatars.py): the make job it started,
# and when the one automatic attempt was made. Two plain columns, so an ALTER is enough.
_AVATAR_DEFAULT_VERSION = 20
# Schema 21 gives a service App its own request-history setting: off by default, and a period from the request
# history group's choices (gateway/retention.py). Two plain columns, so an ALTER is enough.
_APP_HISTORY_VERSION = 21
# Schema 22: an access plan lists the categories it includes (docs/design/CATEGORIES_AS_LABELS.md). The audiences the
# categories carried before are copied onto each plan once (gateway/access_plan_categories.py), recorded by name, so
# no version gate is needed and the step never runs again.
# The OIDC client secret lives in the encrypted secret store; the
# oidc_provider_config setting holds only this reference to it.
OIDC_CLIENT_SECRET_REF = "client_secret_ref"
# The fixed secret id makes the startup move restart-safe.
OIDC_MOVED_CLIENT_SECRET_ID = "oidc-client-secret"

SUBJECT_KINDS = ("user", "service_account", "app")
APP_KINDS = ("personal", "service")
IDENTITY_CLAIM_KINDS = ("oidc_group", "oidc_role")
# Credentials attached to an app are data-plane (a runtime client uses them
# to call /v1/chat/completions etc.). Credentials attached to a user or
# service account are control-plane (used to call admin APIs).
_DATA_PLANE_SUBJECTS = frozenset({"app"})
_CONTROL_PLANE_SUBJECTS = frozenset({"user", "service_account"})
INTERNAL_ACTIVITY_ACTIONS = frozenset({
    "operator.safe_restart",
    "operator.safe-restart",
    "safe_restart",
    "safe-restart",
    "deploy.smoke",
    "deploy_smoke",
    "service_account.deploy_smoke",
    "service-account.deploy-smoke",
})


_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  issuer TEXT NOT NULL,
  subject TEXT NOT NULL,
  email TEXT,
  display_name TEXT,
  created_at INTEGER NOT NULL,
  last_login_at INTEGER,
  UNIQUE(issuer, subject)
);

CREATE TABLE IF NOT EXISTS user_identity_claims (
  user_id TEXT NOT NULL,
  claim_kind TEXT NOT NULL,
  claim_value TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY(user_id, claim_kind, claim_value),
  FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS user_identity_claims_lookup
  ON user_identity_claims(user_id, claim_kind);

CREATE TABLE IF NOT EXISTS service_accounts (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT,
  created_at INTEGER NOT NULL,
  disabled_at INTEGER
);

-- An access plan document (gateway.access_plans). People, apps and
-- invitations refer to it by its opaque id; the name is only a label.
CREATE TABLE IF NOT EXISTS access_plans (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  plan_json TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

-- Every App has an accountable person (owner_user_id) and one assignment:
-- an access plan id, or 'person' ("Same as its person"). NULL denies every
-- request. It is left by a failed assignment write (a browser-session App is
-- repaired on the next sign-in) or by deleting the plan of an inactive App.
CREATE TABLE IF NOT EXISTS apps (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  owner_user_id TEXT NOT NULL,
  access_plan TEXT,
  created_at INTEGER NOT NULL,
  disabled_at INTEGER,
  -- A service App's request history: kept under its manager when on, for history_period (a request_history choice).
  history_keep INTEGER NOT NULL DEFAULT 0 CHECK(history_keep IN (0, 1)),
  history_period TEXT NOT NULL DEFAULT '7_days',
  FOREIGN KEY(owner_user_id) REFERENCES users(id)
);

-- The App that attributes a person's own signed-in work (the "Azizam" App).
-- It holds no credentials: browser sessions act through it without a key.
CREATE TABLE IF NOT EXISTS session_apps (
  user_id TEXT PRIMARY KEY,
  app_id TEXT NOT NULL UNIQUE,
  FOREIGN KEY(user_id) REFERENCES users(id),
  FOREIGN KEY(app_id) REFERENCES apps(id)
);

-- A service App that may say, with a signature, which person a request is for (gateway/signed_names.py).
CREATE TABLE IF NOT EXISTS app_signed_names (
  app_id TEXT PRIMARY KEY,
  program TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  created_by TEXT,
  FOREIGN KEY(app_id) REFERENCES apps(id)
);

CREATE TABLE IF NOT EXISTS credentials (
  id TEXT PRIMARY KEY,
  subject_kind TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  app_id TEXT,
  hash TEXT NOT NULL UNIQUE,
  prefix TEXT NOT NULL,
  display_name TEXT,
  scopes_json TEXT,
  created_at INTEGER NOT NULL,
  created_by TEXT,
  expires_at INTEGER,
  revoked_at INTEGER,
  last_used_at INTEGER,
  privacy_permission INTEGER NOT NULL DEFAULT 0 CHECK(privacy_permission IN (0, 1)),
  -- A key bound to a browser sign-in session; revoked when it signs out.
  session_id TEXT,
  FOREIGN KEY(app_id) REFERENCES apps(id)
);
CREATE INDEX IF NOT EXISTS credentials_subject ON credentials(subject_kind, subject_id);
CREATE INDEX IF NOT EXISTS credentials_app ON credentials(app_id);
CREATE INDEX IF NOT EXISTS credentials_active ON credentials(revoked_at);
-- The Apps and access plans a setup key made, and so may manage (gateway/management_keys.py). Any change to one
-- drops its row (the setup_key_* triggers below), and only the key's own change writes the row again.
CREATE TABLE IF NOT EXISTS setup_key_objects (
  object_id TEXT PRIMARY KEY,
  credential_id TEXT NOT NULL,
  FOREIGN KEY(credential_id) REFERENCES credentials(id)
);
-- A session App never holds a credential, whoever asks: a key on it would let
-- a key holder act as that person's signed-in work.
CREATE TRIGGER IF NOT EXISTS credentials_never_on_session_apps
BEFORE INSERT ON credentials
WHEN EXISTS (SELECT 1 FROM session_apps WHERE app_id = COALESCE(NEW.app_id, NEW.subject_id))
BEGIN
  SELECT RAISE(ABORT, 'session Apps never hold credentials');
END;
CREATE TRIGGER IF NOT EXISTS credentials_never_move_to_session_apps
BEFORE UPDATE OF app_id, subject_id ON credentials
WHEN EXISTS (SELECT 1 FROM session_apps WHERE app_id = COALESCE(NEW.app_id, NEW.subject_id))
BEGIN
  SELECT RAISE(ABORT, 'session Apps never hold credentials');
END;

CREATE TABLE IF NOT EXISTS admin_role_assignments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  role TEXT NOT NULL,
  subject_kind TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  scope_app_id TEXT,
  granted_at INTEGER NOT NULL,
  granted_by TEXT,
  provenance TEXT NOT NULL DEFAULT 'manual',
  revoked_at INTEGER,
  -- For identity-provider grants: when a sign-in last confirmed the claim.
  last_confirmed_at INTEGER,
  UNIQUE(role, subject_kind, subject_id, scope_app_id),
  FOREIGN KEY(scope_app_id) REFERENCES apps(id)
);
CREATE INDEX IF NOT EXISTS admin_role_subject
  ON admin_role_assignments(subject_kind, subject_id);

CREATE TABLE IF NOT EXISTS local_password_credentials (
  user_id TEXT PRIMARY KEY,
  verifier TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS operator_settings (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  updated_by TEXT
);
CREATE INDEX IF NOT EXISTS operator_settings_updated_at
  ON operator_settings(updated_at);

-- Each setting has an independent server-owned revision. The registry keeps
-- its existing generation contract; forms opt in to revisions per resource.
CREATE TABLE IF NOT EXISTS operator_settings_generations (
  setting_key TEXT PRIMARY KEY,
  operator_settings_generation INTEGER NOT NULL
);

-- Owner overrides of release-default config sections (docs/design/CONFIG_HOMES.md 3.2). One row per override; no row
-- means inherit the release value. A section's revision is operator_settings_generations key 'config:<section>'.
-- Values are not secret: an entry that holds a secret keeps only a secret reference (sref_...).
CREATE TABLE IF NOT EXISTS config_overrides (
  section     TEXT NOT NULL,
  pointer     TEXT NOT NULL,
  op          TEXT NOT NULL CHECK (op IN ('set', 'delete')),
  value_json  TEXT,
  base_json   TEXT,
  origin      TEXT NOT NULL,
  note        TEXT,
  change_id   TEXT NOT NULL,
  updated_at  INTEGER NOT NULL,
  updated_by  TEXT,
  PRIMARY KEY (section, pointer),
  CHECK ((op = 'delete') = (value_json IS NULL))
);
-- One row per owner change: an atomic group of entry edits, with the rows before and after for a revert.
CREATE TABLE IF NOT EXISTS config_changes (
  change_id   TEXT PRIMARY KEY,
  seq         INTEGER,
  created_at  INTEGER NOT NULL,
  kind        TEXT NOT NULL,
  actor_kind  TEXT,
  actor_id    TEXT,
  actor_label TEXT,
  note        TEXT,
  items_json  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS config_changes_created_at ON config_changes(created_at);

-- An explicit empty list is an owner decision. Keep it across catalog upgrades.
CREATE TABLE IF NOT EXISTS retention_fact_overrides (
  target_type TEXT NOT NULL CHECK(target_type IN ('engine', 'provider', 'system')),
  target_id TEXT NOT NULL,
  facts_json TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  updated_by TEXT,
  PRIMARY KEY(target_type, target_id)
);

-- Protocol descriptions the owner installed through the engine protocols route (gateway/protocol_description_store.py).
-- The row revision comes from one counter, operator_settings_generations key 'protocol_descriptions', so it is never reused.
CREATE TABLE IF NOT EXISTS protocol_descriptions (
  id TEXT PRIMARY KEY,
  document_text TEXT NOT NULL,
  revision INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  updated_by TEXT
);

CREATE TABLE IF NOT EXISTS prompt_memory_preferences (
  user_id TEXT NOT NULL,
  grp TEXT NOT NULL,
  remember INTEGER NOT NULL,
  retention TEXT NOT NULL,
  parts_json TEXT,
  updated_at INTEGER NOT NULL,
  updated_by TEXT,
  PRIMARY KEY(user_id, grp),
  FOREIGN KEY(user_id) REFERENCES users(id)
);


CREATE TABLE IF NOT EXISTS audit_events (
  id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  actor_kind TEXT,
  actor_id TEXT,
  actor_label TEXT,
  action TEXT NOT NULL,
  target_kind TEXT,
  target_id TEXT,
  metadata_json TEXT
);
CREATE INDEX IF NOT EXISTS audit_created_at ON audit_events(created_at);
CREATE INDEX IF NOT EXISTS audit_target ON audit_events(target_kind, target_id);

-- Sign-in rules (gateway.signin_rules). A person's plan is rule-given while
-- this row names it; a plan set by hand or carried by an invitation has no row.
CREATE TABLE IF NOT EXISTS signin_rule_plans (
  user_id TEXT PRIMARY KEY,
  plan_id TEXT NOT NULL,
  set_at INTEGER NOT NULL
);
-- A provider identity the owner linked to an existing person, so the same
-- person signs in with a password and with the provider.
CREATE TABLE IF NOT EXISTS oidc_identity_links (
  issuer TEXT NOT NULL,
  subject TEXT NOT NULL,
  user_id TEXT NOT NULL,
  linked_at INTEGER NOT NULL,
  linked_by TEXT,
  PRIMARY KEY(issuer, subject)
);
-- Group, role and email values a test sign-in saw for an identity that is not
-- a person yet. Real sign-ins are in user_identity_claims.
CREATE TABLE IF NOT EXISTS signin_seen_values (
  kind TEXT NOT NULL,
  value TEXT NOT NULL,
  seen_at INTEGER NOT NULL,
  PRIMARY KEY(kind, value)
);
-- A member who predates request history was told once that it is available, and dismissed that notice. A row
-- here means the notice was dismissed (REQUEST_RETENTION.md section 12, item 3). The choice itself is elsewhere.
CREATE TABLE IF NOT EXISTS request_history_notice_seen (
  person_id TEXT PRIMARY KEY,
  seen_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
"""

# Built-in identities, single-use links and sign-in state (gateway.accounts).
ACCOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS account_access (
 user_id TEXT PRIMARY KEY REFERENCES users(id), plan_id TEXT REFERENCES access_plans(id),
 disabled_at INTEGER, removed_at INTEGER, require_registered_session INTEGER NOT NULL DEFAULT 0
);
-- A person whose latest sign-in was refused. Their personal keys stop working
-- until a sign-in succeeds, which deletes the row (reversible by design).
CREATE TABLE IF NOT EXISTS account_signin_refusals (
 user_id TEXT PRIMARY KEY REFERENCES users(id), refused_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS browser_people (
 group_id TEXT NOT NULL, person_id TEXT NOT NULL REFERENCES users(id),
 family_id TEXT NOT NULL, session_json TEXT NOT NULL, PRIMARY KEY(group_id,person_id)
);
CREATE TABLE IF NOT EXISTS account_sessions (
 session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS account_session_revocations (
 session_id TEXT PRIMARY KEY, expires_at INTEGER NOT NULL
);
-- The ids a sign-in has held since its first renewal (decision D35). ``retired_at`` is when an id was
-- replaced by its successor; the row for the id in use has none. A retired id shown after the grace
-- window means a copy of the cookie exists, so the whole family is revoked, unless no later id was ever
-- used (decision D35b): then the response carrying the successor was lost and the sign-in is reissued.
-- ``used_at`` is the first request that carried the id; ``superseded`` marks an unused id that a reissue
-- replaced. Rows are added in order, so a later rowid is a later id.
CREATE TABLE IF NOT EXISTS account_session_lineage (
 session_id TEXT PRIMARY KEY, family_id TEXT NOT NULL, retired_at INTEGER, expires_at INTEGER NOT NULL,
 used_at INTEGER, superseded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS account_session_lineage_family ON account_session_lineage(family_id);
CREATE TABLE IF NOT EXISTS account_links (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
 plan_id TEXT REFERENCES access_plans(id), user_id TEXT REFERENCES users(id), email TEXT,
 created_by TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
 used_at INTEGER, revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS account_oidc_verification (
 user_id TEXT PRIMARY KEY REFERENCES users(id), email_verified INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS account_login_limits (
 bucket TEXT PRIMARY KEY, started_at INTEGER NOT NULL, attempts INTEGER NOT NULL
);
-- A person's avatar: one word from a fixed list, plus the https picture URL the sign-in
-- provider shared (gateway.avatars). A table of its own so no people list returns the URL.
CREATE TABLE IF NOT EXISTS user_avatars (
 user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
 choice TEXT NOT NULL DEFAULT 'auto'
  CHECK (choice IN ('auto','picture','generated','v1','v2','v3','v4','v5','v6','v7','v8')),
 picture_url TEXT CHECK (picture_url IS NULL OR (length(picture_url) <= 2048 AND picture_url LIKE 'https://%')),
 picture_set_at INTEGER,
 generated_template TEXT,
 generated_at INTEGER,
 default_job_id TEXT,
 default_attempted_at INTEGER,
 updated_at INTEGER NOT NULL
);
-- The names a browser keeps for its sign-in list (gateway.remembered_people). ``device_hash`` is the SHA-256 of the
-- browser's device cookie; the browser itself never sees a person id, only a tile derived from one. Times are
-- milliseconds since the epoch, so the newest sign-in on a browser is told apart from one a moment earlier.
CREATE TABLE IF NOT EXISTS remembered_people (
 device_hash TEXT NOT NULL,
 person_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 method TEXT NOT NULL CHECK (method IN ('password','sso')),
 provider_issuer TEXT,
 last_signed_in_at INTEGER NOT NULL,
 created_at INTEGER NOT NULL,
 PRIMARY KEY (device_hash, person_id)
);
"""

# Run after any migration to schema 7: these name columns only schema 7 has.
_ACCESS_PLAN_DDL = """
CREATE INDEX IF NOT EXISTS apps_owner_user ON apps(owner_user_id);
-- Trusted addresses: a keyless request from this address or range runs as
-- this App (gateway.trusted_addresses). Empty on a fresh install.
CREATE TABLE IF NOT EXISTS app_trusted_addresses (
  id TEXT PRIMARY KEY,
  app_id TEXT NOT NULL,
  address TEXT NOT NULL,
  note TEXT,
  created_at INTEGER NOT NULL,
  created_by TEXT,
  UNIQUE(app_id, address),
  FOREIGN KEY(app_id) REFERENCES apps(id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS apps_access_plan_exists_insert
BEFORE INSERT ON apps
WHEN NEW.access_plan IS NOT NULL AND NEW.access_plan <> 'person'
  AND NOT EXISTS (SELECT 1 FROM access_plans WHERE id = NEW.access_plan)
BEGIN
  SELECT RAISE(ABORT, 'access plan not found');
END;
CREATE TRIGGER IF NOT EXISTS apps_access_plan_exists_update
BEFORE UPDATE OF access_plan ON apps
WHEN NEW.access_plan IS NOT NULL AND NEW.access_plan <> 'person'
  AND NOT EXISTS (SELECT 1 FROM access_plans WHERE id = NEW.access_plan)
BEGIN
  SELECT RAISE(ABORT, 'access plan not found');
END;
CREATE TRIGGER IF NOT EXISTS access_plans_delete_unassigned
BEFORE DELETE ON access_plans
WHEN EXISTS (SELECT 1 FROM apps WHERE access_plan = OLD.id)
BEGIN
  SELECT RAISE(ABORT, 'access plan is assigned');
END;
CREATE TRIGGER IF NOT EXISTS setup_key_app_changed
AFTER UPDATE ON apps
BEGIN
  DELETE FROM setup_key_objects WHERE object_id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS setup_key_app_names_people
AFTER INSERT ON app_signed_names
BEGIN
  DELETE FROM setup_key_objects WHERE object_id = NEW.app_id;
END;
CREATE TRIGGER IF NOT EXISTS setup_key_plan_changed
AFTER UPDATE ON access_plans
BEGIN
  DELETE FROM setup_key_objects WHERE object_id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS setup_key_plan_deleted
AFTER DELETE ON access_plans
BEGIN
  DELETE FROM setup_key_objects WHERE object_id = OLD.id;
END;
"""


# ---------------------------------------------------------------------------
# connection plumbing
# ---------------------------------------------------------------------------


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")


def _exec_schema(conn: sqlite3.Connection) -> None:
    # Refuse a newer database before any DDL can touch it.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone():
        stored = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        if stored is not None and int(stored[0]) > SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                f"admin_store schema version mismatch: db={stored[0]} code={SCHEMA_VERSION}"
            )
    conn.executescript(_SCHEMA)
    conn.executescript(ACCOUNT_SCHEMA)
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    # A new database has no bindings to prove, so it takes the App-binding guards after every migration.
    # An existing database waits for the ownership cut-over (gateway/app_binding_guard.py).
    fresh = row is None
    role_columns = {column[1] for column in conn.execute("PRAGMA table_info(admin_role_assignments)")}
    # Claims stored before v4 folded case and path separators, so they could
    # match a mapping the person is not in. Sign-in stores exact claims again.
    purge_folded_claims = (row is not None and int(row[0]) < 4) or "provenance" not in role_columns
    if row is None:
        conn.execute(
            "INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,)
        )
    elif int(row[0]) > SCHEMA_VERSION:
        raise sqlite3.DatabaseError(
            f"admin_store schema version mismatch: db={row[0]} code={SCHEMA_VERSION}"
        )
    elif int(row[0]) < _ACCESS_PLANS_VERSION:
        # SQLite does not add columns through CREATE TABLE IF NOT EXISTS.
        # Keep the event-time actor label available to upgraded installations.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(audit_events)")}
        if "actor_label" not in columns:
            conn.execute("ALTER TABLE audit_events ADD COLUMN actor_label TEXT")
        # Schema 7 rebuilds tables, so it runs in its own transaction below.
        conn.execute("UPDATE schema_version SET version = ?", (_PRE_ACCESS_PLANS_VERSION,))
    # Grants made before provenance tracking stay manual. This migration is
    # intentionally idempotent even for databases with an inconsistent version.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(admin_role_assignments)")}
    if "provenance" not in columns:
        conn.execute(
            "ALTER TABLE admin_role_assignments "
            "ADD COLUMN provenance TEXT NOT NULL DEFAULT 'manual'"
        )
    if "last_confirmed_at" not in columns:
        # Additive. Grants the identity provider gave before this column
        # existed get one session length to be confirmed by a sign-in.
        conn.execute("ALTER TABLE admin_role_assignments ADD COLUMN last_confirmed_at INTEGER")
        conn.execute(
            "UPDATE admin_role_assignments SET last_confirmed_at = ? "
            "WHERE provenance = 'oidc' AND revoked_at IS NULL", (_now(),),
        )
    if purge_folded_claims:
        conn.execute("DELETE FROM user_identity_claims")
    _drop_identity_profile_grants(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(credentials)")}
    if "created_by" not in columns:
        conn.execute("ALTER TABLE credentials ADD COLUMN created_by TEXT")
    if "session_id" not in columns:
        conn.execute("ALTER TABLE credentials ADD COLUMN session_id TEXT")
        _revoke_unbound_try_keys(conn)
    if "session_timing_json" not in columns:
        conn.execute("ALTER TABLE credentials ADD COLUMN session_timing_json TEXT")
    if "privacy_permission" not in columns:
        conn.execute("ALTER TABLE credentials ADD COLUMN privacy_permission INTEGER NOT NULL DEFAULT 0 "
                     "CHECK(privacy_permission IN (0, 1))")
    conn.execute("CREATE INDEX IF NOT EXISTS credentials_session ON credentials(session_id)")
    lineage = {row[1] for row in conn.execute("PRAGMA table_info(account_session_lineage)")}
    if "used_at" not in lineage:
        # Ids recorded before first use was kept count as used: a stale cookie among them revokes the sign-in, as before.
        conn.execute("ALTER TABLE account_session_lineage ADD COLUMN used_at INTEGER")
        conn.execute("UPDATE account_session_lineage SET used_at=COALESCE(retired_at, ?)", (_now(),))
    if "superseded" not in lineage:
        conn.execute("ALTER TABLE account_session_lineage ADD COLUMN superseded INTEGER NOT NULL DEFAULT 0")
    # config_changes is ordered by its own sequence: rowid on a TEXT-primary-key table can renumber after VACUUM.
    # Additive: a table made before the column gets it, numbered by the rowid order it has now.
    if "seq" not in {row[1] for row in conn.execute("PRAGMA table_info(config_changes)")}:
        conn.execute("ALTER TABLE config_changes ADD COLUMN seq INTEGER")
    conn.execute("UPDATE config_changes SET seq = rowid WHERE seq IS NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS config_changes_seq ON config_changes(seq)")
    # Keys made on a session App before the trigger existed stop working.
    conn.execute(
        "UPDATE credentials SET revoked_at = ? WHERE revoked_at IS NULL "
        "AND COALESCE(app_id, subject_id) IN (SELECT app_id FROM session_apps)",
        (_now(),),
    )
    # Before anything reads the household default below: the setting it reads moves here.
    from gateway import retention_migration
    if row is not None and int(row[0]) < _RETENTION_KEY_VERSION:
        retention_migration.migrate(conn)
    # Schema 17: member rows and erasure cutoffs gain their preference group. The layout decides, so this is a no-op
    # on a database that has it, and it runs before any reader of those tables.
    retention_migration.migrate_group_keys(conn)
    _freeze_missing_prompt_memory_preferences(conn, _prompt_memory_default(conn))
    # Seed existing documents once. INSERT OR IGNORE preserves every revision
    # across restarts, including the registry's existing CAS generation.
    conn.execute(
        "INSERT OR IGNORE INTO operator_settings_generations("
        "setting_key, operator_settings_generation) "
        "SELECT key, 1 FROM operator_settings"
    )
    if row is not None and int(row[0]) < 5:
        from gateway.reasoning_transform_migration import migrate_registry

        migrate_registry(conn)
    if row is not None and int(row[0]) < 6:
        from gateway import stt_chunk_transform_migration

        stt_chunk_transform_migration.migrate_registry(conn)
    if row is not None and int(row[0]) < _CREDENTIAL_ORIGIN_VERSION:
        from gateway import credential_origin_migration

        credential_origin_migration.migrate_registry(conn)
        if int(row[0]) >= _ACCESS_PLANS_VERSION:
            # Older databases reach SCHEMA_VERSION when they move to access plans below.
            conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
    if row is not None and int(row[0]) < _SIGNIN_RULES_VERSION:
        from gateway import signin_rules_migration

        signin_rules_migration.migrate(conn)
        if int(row[0]) >= _ACCESS_PLANS_VERSION:
            conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
    if row is not None and int(row[0]) < _ENGINE_RECORD_V2_VERSION:
        from gateway import engine_record_v2_migration

        engine_record_v2_migration.migrate_registry(conn)
        if int(row[0]) >= _ACCESS_PLANS_VERSION:
            conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
    # Both branches allocated schema 11 independently. A named receipt makes each
    # migration run once even on a database already stamped 11 by either branch.
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migration_steps (name TEXT PRIMARY KEY)")
    if fresh:
        # Committed with the schema below, so a start that dies before the guards are installed installs them next time.
        conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (app_binding_guard.PENDING_INSTALL,))
    for name in ("secret-references-v11", "hop-timeout-v11"):
        if row is not None and int(row[0]) >= _SECRET_REFS_VERSION and conn.execute("SELECT 1 FROM schema_migration_steps WHERE name=?", (name,)).fetchone():
            continue
        if name == "secret-references-v11":
            from gateway import secret_externalize_migration

            secret_externalize_migration.migrate(conn)
        else:
            from gateway import hop_timeout_migration

            hop_timeout_migration.migrate_registry(conn)
        conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (name,))
    if row is not None and int(row[0]) < _DRIVER_KEY_ORIGIN_VERSION:
        from gateway import driver_key_origin_migration

        driver_key_origin_migration.migrate_registry(conn)
    if row is not None and int(row[0]) < _URL_BINDING_VERSION:
        from gateway import url_binding_migration

        url_binding_migration.migrate_registry(conn)
    if row is not None and int(row[0]) < _STT_CHUNKING_VERSION:
        from gateway import stt_chunking_upgrade

        stt_chunking_upgrade.migrate_registry(conn)
    if row is not None and int(row[0]) < _GENERATED_AVATAR_VERSION:
        _rebuild_user_avatars(conn)
    if row is not None and int(row[0]) < _AVATAR_DEFAULT_VERSION:
        _add_avatar_default_columns(conn)
    if row is not None and int(row[0]) < _APP_HISTORY_VERSION:
        _add_app_history_columns(conn)
    if row is not None and _ACCESS_PLANS_VERSION <= int(row[0]) < 23:
        from gateway.access_plan_migration import migrate_connection_grants
        from gateway.subscription_kinds import load_kinds
        migrate_connection_grants(conn, {kind_id: f"{kind_id}-owner" for kind_id in load_kinds()})
    if row is not None and _ACCESS_PLANS_VERSION <= int(row[0]) < SCHEMA_VERSION:
        conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
    # A transcription upgrade rule added after its record was stored names a one-time step in the data file; each runs
    # once, recorded by name, so no version gate and no step is named in code.
    from gateway import stt_chunking_upgrade

    if row is not None:
        for step in stt_chunking_upgrade.pending_steps(conn):
            stt_chunking_upgrade.migrate_registry(conn, step=step)
            conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (step,))
    # A service's state_type becomes the loaded_model_probe it meant; recorded by name, so no version gate.
    from gateway import loaded_model_probe_migration

    if not conn.execute("SELECT 1 FROM schema_migration_steps WHERE name=?",
                        (loaded_model_probe_migration.STEP_NAME,)).fetchone():
        loaded_model_probe_migration.migrate_registry(conn)
        conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)",
                     (loaded_model_probe_migration.STEP_NAME,))
    # A stored override of a bundled workflow becomes run control only; recorded by name, so no version gate. It is
    # recorded only once no kept record's run control differs from the release's, so it runs again on each start
    # until the owner settles those through the owner API.
    from gateway import workflow_overrides_migration

    if not conn.execute("SELECT 1 FROM schema_migration_steps WHERE name=?",
                        (workflow_overrides_migration.STEP_NAME,)).fetchone():
        if workflow_overrides_migration.settled(workflow_overrides_migration.migrate_registry(conn)):
            conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)",
                         (workflow_overrides_migration.STEP_NAME,))
    _grant_mesh_to_starter_plan(conn)
    conn.commit()
    # Until the ownership cut-over is applied, live App keys keep the person the audit log proves for them.
    # Afterwards the guards hold creators fixed, so the back-fill never runs again (gateway/app_binding_guard.py).
    if not fresh and not app_binding_guard.recorded(conn) and not app_binding_guard.install_pending(conn):
        _backfill_credential_creators(conn)
    current = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    if int(current[0]) == _PRE_ACCESS_PLANS_VERSION:
        _migrate_to_access_plans(conn)
        # Rebuilt tables lost their indexes and triggers; the schema restores them.
        conn.executescript(_SCHEMA)
        conn.execute("CREATE INDEX IF NOT EXISTS credentials_session ON credentials(session_id)")
    conn.executescript(_ACCESS_PLAN_DDL)
    # A fresh or cut-over database keeps the release's guards in place on every start. Any other database
    # runs in pre-cut-over mode: it starts, and the notice says what the cut-over would do.
    if fresh or app_binding_guard.recorded(conn) or app_binding_guard.install_pending(conn):
        app_binding_guard.install(conn)
    else:
        print(app_binding_guard.PENDING_NOTICE, flush=True)


MESH_STARTER_STEP = "starter-plan-mesh"


def _grant_mesh_to_starter_plan(conn: sqlite3.Connection) -> None:
    """Once: the starter plan gains 3D models, the capability it was seeded without.

    The starter grants every capability the gateway had when it was seeded. It gains ``mesh`` only while it is
    still that plan: its name is the starter's and its grants are exactly the old set, each for all items.
    Any other plan, including one an owner named or narrowed, is left alone and refuses mesh until its owner
    grants it. Runs inside the caller's transaction.
    """
    from gateway.access_plans import CAPABILITIES

    if conn.execute("SELECT 1 FROM schema_migration_steps WHERE name=?", (MESH_STARTER_STEP,)).fetchone():
        return
    from gateway import capability_ids
    from gateway.mesh_manifest import MESH_MEDIA_TYPE

    capability_added = capability_ids.MEDIA_TYPE_MODALITIES[MESH_MEDIA_TYPE]
    before = {capability for capability in CAPABILITIES if capability != capability_added}
    for plan_id, plan_json in conn.execute(
        "SELECT id, plan_json FROM access_plans WHERE name=?", (STARTER_PLAN_NAME,)
    ).fetchall():
        document = json.loads(plan_json)
        can_use = document.get("can_use") if isinstance(document.get("can_use"), dict) else {}
        if set(can_use) != before or any(can_use[capability] != {"items": "all"} for capability in before):
            continue
        can_use[capability_added] = {"items": "all"}
        conn.execute(
            "UPDATE access_plans SET plan_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(document, ensure_ascii=False, sort_keys=True), _now(), plan_id),
        )
    conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (MESH_STARTER_STEP,))


def _rebuild_user_avatars(conn: sqlite3.Connection) -> None:
    """Schema 19: copy the avatar rows into a table whose choice list includes ``generated``.

    The columns and the CHECK match ``ACCOUNT_SCHEMA``; keep the two in step. Runs inside the caller's transaction.
    """
    conn.execute(
        "CREATE TABLE user_avatars_schema19 ("
        " user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,"
        " choice TEXT NOT NULL DEFAULT 'auto'"
        "  CHECK (choice IN ('auto','picture','generated','v1','v2','v3','v4','v5','v6','v7','v8')),"
        " picture_url TEXT CHECK (picture_url IS NULL OR (length(picture_url) <= 2048 AND picture_url LIKE 'https://%')),"
        " picture_set_at INTEGER,"
        " generated_template TEXT,"
        " generated_at INTEGER,"
        " updated_at INTEGER NOT NULL)"
    )
    conn.execute(
        "INSERT INTO user_avatars_schema19(user_id, choice, picture_url, picture_set_at, updated_at) "
        "SELECT user_id, choice, picture_url, picture_set_at, updated_at FROM user_avatars"
    )
    conn.execute("DROP TABLE user_avatars")
    conn.execute("ALTER TABLE user_avatars_schema19 RENAME TO user_avatars")


def _add_avatar_default_columns(conn: sqlite3.Connection) -> None:
    """Schema 20: the automatic default's job and attempt columns. ``ACCOUNT_SCHEMA`` has them for a fresh database."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(user_avatars)").fetchall()}
    if "default_job_id" not in columns:
        conn.execute("ALTER TABLE user_avatars ADD COLUMN default_job_id TEXT")
    if "default_attempted_at" not in columns:
        conn.execute("ALTER TABLE user_avatars ADD COLUMN default_attempted_at INTEGER")


def _add_app_history_columns(conn: sqlite3.Connection) -> None:
    """Schema 21: a service App's request-history setting, off by default. ``_SCHEMA`` has the columns for a fresh
    database. A database that predates the apps table gets them when ``_SCHEMA`` creates the table."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='apps'").fetchone() is None:
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(apps)").fetchall()}
    if "history_keep" not in columns:
        conn.execute("ALTER TABLE apps ADD COLUMN history_keep INTEGER NOT NULL DEFAULT 0 CHECK(history_keep IN (0, 1))")
    if "history_period" not in columns:
        conn.execute("ALTER TABLE apps ADD COLUMN history_period TEXT NOT NULL DEFAULT '7_days'")


def access_plans_backup_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.bak.pre-access-plans")


def _migrate_to_access_plans(conn: sqlite3.Connection) -> None:
    """Schema 6 -> 7: profiles become access plans (design v4).

    A copy of the database is written beside it first. On any error nothing
    changes and the gateway refuses to start with the reason.
    """
    from gateway import access_plan_migration

    db_file = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    backup = access_plans_backup_path(db_file)
    if not backup.exists():
        secure_state_path(backup)
        target = sqlite3.connect(str(backup))
        try:
            conn.backup(target)
        finally:
            target.close()
        backup.chmod(0o600)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        report = access_plan_migration.migrate(conn)
        from gateway.subscription_kinds import load_kinds
        access_plan_migration.migrate_connection_grants(conn, {kind_id: f"{kind_id}-owner" for kind_id in load_kinds()})
        problems = conn.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise access_plan_migration.MigrationError(f"rows refer to missing rows: {problems[:5]}")
        conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
        conn.commit()
    except access_plan_migration.MigrationError as exc:
        conn.rollback()
        raise sqlite3.DatabaseError(
            f"admin.db cannot move to access plans: {exc}. Nothing was changed; "
            f"a copy is at {backup}."
        ) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    # Detailed reports contain user-controlled names and account identifiers.
    # Keep only aggregate operational facts in process logs.
    counts = {name: len(items) for name, items in report.as_dict().items()}
    print(
        "[admin_store] Access plans migration (schema 7) completed: "
        + ", ".join(f"{name}={count}" for name, count in counts.items()),
        flush=True,
    )
    print("[admin_store] pre-migration database backup is available beside the database", flush=True)


def _backfill_credential_creators(conn: sqlite3.Connection) -> None:
    """Recover legacy App-key makers with bounded, restart-safe commits.

    Audit lookup runs outside the write transaction. Unknown makers stay NULL;
    a recorded actor other than the App owner explicitly loses person scope.
    Runs only before the ownership cut-over (gateway/app_binding_guard.py).
    """
    cursor = ""
    resolved = 0
    while True:
        rows = conn.execute(
            "SELECT c.id, a.owner_user_id FROM credentials c LEFT JOIN apps a "
            "ON a.id=COALESCE(c.app_id,c.subject_id) "
            "WHERE c.subject_kind='app' AND c.created_by IS NULL AND c.id>? "
            "ORDER BY c.id LIMIT 100", (cursor,),
        ).fetchall()
        if not rows:
            break
        updates = []
        for credential_id, owner in rows:
            events = conn.execute(
                "SELECT actor_kind, actor_id FROM audit_events WHERE target_id=? "
                "AND action IN ('credential.create','credential.self_create') "
                "AND target_kind IN ('credential','account_link')", (credential_id,),
            ).fetchall()
            if events:
                creator = owner if owner and all(kind == "user" and actor == owner
                                                for kind, actor in events) else ""
                updates.append((creator, credential_id))
        if updates:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.executemany(
                    "UPDATE credentials SET created_by=? WHERE id=? AND created_by IS NULL", updates,
                ).rowcount
                resolved += changed
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        cursor = rows[-1][0]
    unresolved = conn.execute(
        "SELECT COUNT(*) FROM credentials WHERE subject_kind='app' AND created_by IS NULL"
    ).fetchone()[0]
    if resolved or unresolved:
        print(f"[admin_store] legacy App-key creators: resolved={resolved} unresolved={unresolved}", flush=True)


def _prompt_memory_default(conn: sqlite3.Connection) -> bool:
    """The household default for a person who has no saved choice: the owner's, else the bundled one."""
    default = bool(retention_contract.household_defaults()["default_remember"])
    row = conn.execute(
        "SELECT value_json FROM operator_settings WHERE key=?", (retention_contract.SETTING_KEY,)
    ).fetchone()
    if row is None:
        return default
    try:
        value = json.loads(row[0])
    except (TypeError, json.JSONDecodeError):
        return default
    if not isinstance(value, Mapping):
        return default
    return bool(retention_contract.household(value)["default_remember"])


def _insert_account_access(conn: sqlite3.Connection, user_id: str) -> None:
    """A new person starts with no access plan; the owner chooses one."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_access'").fetchone():
        conn.execute("INSERT OR IGNORE INTO account_access(user_id) VALUES (?)", (user_id,))


def _insert_prompt_memory_preference(
    conn: sqlite3.Connection, user_id: str, now: int,
) -> None:
    """A new person's rows: the household's prompts default, and request history on by default (D50)."""
    value = _prompt_memory_default(conn)
    conn.execute(
        "INSERT OR IGNORE INTO prompt_memory_preferences"
        "(user_id, grp, remember, retention, parts_json, updated_at, updated_by) VALUES (?, ?, ?, ?, NULL, ?, NULL)",
        (user_id, retention_contract.GROUP_PROMPTS, 1 if value else 0,
         retention_contract.member_defaults()["retention"], now),
    )
    history = retention_contract.bundled().member_defaults(retention_contract.REQUEST_HISTORY)
    conn.execute(
        "INSERT OR IGNORE INTO prompt_memory_preferences"
        "(user_id, grp, remember, retention, parts_json, updated_at, updated_by) VALUES (?, ?, ?, ?, NULL, ?, NULL)",
        (user_id, retention_contract.GROUP_REQUEST_HISTORY, 1 if history["remember"] else 0,
         history["retention"], now),
    )


def _freeze_missing_prompt_memory_preferences(
    conn: sqlite3.Connection, remember: bool, *, now: int | None = None,
) -> None:
    ts = _now() if now is None else int(now)
    conn.execute(
        "INSERT OR IGNORE INTO prompt_memory_preferences"
        "(user_id, grp, remember, retention, parts_json, updated_at, updated_by) "
        "SELECT id, ?, ?, ?, NULL, ?, NULL FROM users",
        (retention_contract.GROUP_PROMPTS, 1 if remember else 0,
         retention_contract.member_defaults()["retention"], ts),
    )


TRY_APP_NAME = "Try"
TRY_KEY_LABEL = "Try session"


def _revoke_unbound_try_keys(conn: sqlite3.Connection) -> None:
    """Revoke Try page keys minted before they were bound to a sign-in session.

    They never expired, and their secret lived only in a closed page, so no
    one can still use them as intended. Runs once, when the column appears.
    """
    ts = _now()
    ids = [row[0] for row in conn.execute(
        "SELECT c.id FROM credentials c JOIN apps a ON a.id = c.app_id "
        "WHERE c.subject_kind = 'app' AND c.revoked_at IS NULL AND c.display_name = ? "
        "AND lower(a.name) = lower(?) AND a.owner_user_id IS NOT NULL ORDER BY c.id",
        (TRY_KEY_LABEL, TRY_APP_NAME),
    )]
    if not ids:
        return
    conn.executemany("UPDATE credentials SET revoked_at = ? WHERE id = ?", [(ts, i) for i in ids])
    _record_audit_in_transaction(
        conn, "credential.try_session_revoke",
        actor_kind=None, actor_id=None, actor_label=None,
        target_kind="credential", target_id=None,
        metadata={"reason": "unbound_try_key", "credential_ids": ids}, now=ts,
    )


def _drop_identity_profile_grants(conn: sqlite3.Connection) -> None:
    """Drop the pre-People grant table, but never a grant someone still holds.

    People access plans (``account_access``) replaced these rows. A row left
    here would silently stop granting its plan, so refuse to start instead.
    """
    table = "legacy_identity_profile_grants"
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone():
        return
    count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    if count:
        raise sqlite3.DatabaseError(
            f"admin.db table {table} still holds {count} access-plan grant(s). "
            "Assign each listed person a plan in People (account_access), "
            f"delete the rows from {table}, then start Azizam again."
        )
    conn.execute(f"DROP TABLE {table}")


# Paths ``_conn`` already secured. Every connection used to repeat the
# mkdir/chmod/open syscalls, some on the event loop. Callers that must
# re-tighten modes (startup, recovery) call ``secure_state_path`` directly.
_SECURED_STATE_PATHS: set[Path] = set()


def secure_state_path(path: Path) -> None:
    """Create private SQLite state and tighten existing database sidecars.

    SQLite inherits database permissions for new WAL/SHM files. Precreating the
    database avoids a process-wide umask change in this multithreaded gateway.
    """
    check_quarantine_pending(path)
    from gateway import private_io
    private_io.ensure_private_dir(path.parent)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.fchmod(fd, 0o600)
        os.close(fd)
    for state_file in (path, Path(f"{path}-wal"), Path(f"{path}-shm"), Path(f"{path}-journal")):
        try:
            state_file.chmod(0o600)
        except FileNotFoundError:
            pass
    _SECURED_STATE_PATHS.add(path)


def init_db(path: Path = DB_PATH) -> None:
    """Check existing data safely, then initialize the schema.

    Idempotent: running it twice on the same file is a no-op.
    """
    with store_startup(path):
        secure_state_path(path)
        conn = sqlite3.connect(str(path), timeout=5.0)
        try:
            _apply_pragmas(conn)
            _exec_schema(conn)
            from gateway import access_plan_categories
            access_plan_categories.migrate(
                conn, path.parent / access_plan_categories.CATEGORY_STORE_NAME, now=_now(),
            )
            _migrate_extension_package_digests(conn)
            _move_oidc_client_secret_to_store(conn, path)
        finally:
            conn.close()


def _migrate_extension_package_digests(conn: sqlite3.Connection) -> None:
    """Replace the record copies a stored package index holds with their digests, once.

    The index is returned to callers, and a copy can carry a command or environment secret.
    The rewrite runs in one immediate transaction and only when the stored index still holds
    a copy, so a later start finds nothing to do.
    """
    from gateway import extension_packages

    key = extension_packages.EXTENSION_PACKAGE_INDEX_SETTING_KEY
    if conn.in_transaction:
        conn.commit()
    # Overwrite the copy's freed bytes, then fold the WAL into the file, so the raw record is not left behind.
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("BEGIN IMMEDIATE")
    rewritten = False
    try:
        row = conn.execute("SELECT value_json FROM operator_settings WHERE key=?", (key,)).fetchone()
        if row is not None:
            try:
                value = json.loads(row[0])
            except (TypeError, json.JSONDecodeError):
                value = None
            if extension_packages.needs_installed_records_migration(value):
                migrated = extension_packages.normalize_extension_package_index(value)
                payload = json.dumps(migrated, ensure_ascii=False, sort_keys=True)
                _upsert_setting_in_transaction(conn, key, payload, _now(), None)
                rewritten = True
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if rewritten:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _move_oidc_client_secret_to_store(conn: sqlite3.Connection, path: Path) -> None:
    """Move a plaintext OIDC client secret from settings into the secret store.

    The secret store writes through its own connection, so this runs after the
    schema transaction. It is idempotent: the secret id is fixed, and the
    setting changes only while it still holds the same literal. An empty
    literal is an explicit "no secret" override, not a secret, and stays.
    """
    key = "oidc_provider_config"

    def literal() -> tuple[dict[str, Any], str] | None:
        row = conn.execute("SELECT value_json FROM operator_settings WHERE key=?", (key,)).fetchone()
        try:
            value = json.loads(row[0]) if row else None
        except (TypeError, json.JSONDecodeError):
            return None
        secret = value.get("client_secret") if isinstance(value, dict) else None
        return (value, secret) if isinstance(secret, str) and secret else None

    found = literal()
    if found is None:
        return
    from gateway import secret_store

    secret_store.put_provider_secret(OIDC_MOVED_CLIENT_SECRET_ID, found[1], db_path=path)
    # Overwrite the literal's freed bytes, then fold the WAL into the file.
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = literal()
        if current is None or current[1] != found[1]:
            conn.rollback()
            return
        value = current[0]
        del value["client_secret"]
        value[OIDC_CLIENT_SECRET_REF] = OIDC_MOVED_CLIENT_SECRET_ID
        ts = _now()
        conn.execute(
            "UPDATE operator_settings SET value_json=?, updated_at=? WHERE key=?",
            (json.dumps(value, ensure_ascii=False, sort_keys=True), ts, key),
        )
        _advance_setting_revision(conn, key)
        _record_audit_in_transaction(
            conn, "operator.oidc_provider_config.secret_moved",
            actor_kind=None, actor_id=None, actor_label=None,
            target_kind="operator_setting", target_id=key,
            metadata={"secret_ref": OIDC_MOVED_CLIENT_SECRET_ID}, now=ts,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


@contextmanager
def _conn(path: Path = DB_PATH):
    if path not in _SECURED_STATE_PATHS:
        secure_state_path(path)
    def open_connection() -> sqlite3.Connection:
        conn = connect(path, timeout=5.0, check_same_thread=not request_connections.active())
        conn.row_factory = sqlite3.Row
        try:
            _apply_pragmas(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    with request_connections.scoped("admin", path, open_connection) as conn:
        try:
            yield conn
        finally:
            if conn.in_transaction:
                # A step began a write and returned or raised before settling it. A fresh connection discards that
                # write when it closes; a request-shared one would carry it (and the write lock) into the next step.
                conn.rollback()
                secret_store.transaction_ended(conn, False)


class Transaction:
    """One SQLite write transaction that several store steps share.

    A step that takes ``tx.conn`` writes inside it; nothing is visible to other
    connections until the block ends cleanly. What cannot be undone by a
    rollback (an in-memory cache, another database) is registered with
    ``after_commit`` and runs only once the commit has happened.
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._after_commit: list[Callable[[], None]] = []

    def after_commit(self, action: Callable[[], None]) -> None:
        self._after_commit.append(action)


@contextmanager
def transaction(path: Path = DB_PATH):
    """Commit every write made through the yielded ``Transaction``, or none of them."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        secret_store.transaction_begun(conn)
        tx = Transaction(conn)
        try:
            yield tx
            conn.commit()
        except BaseException:
            conn.rollback()
            secret_store.transaction_ended(conn, False)
            raise
        secret_store.transaction_ended(conn, True)
    failures: list[BaseException] = []
    for action in tx._after_commit:
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - the commit stands; every action still runs
            failures.append(exc)
    if failures:
        raise failures[0]


@contextmanager
def runtime_auth_connection(path: Path = DB_PATH):
    """Own one connection for a synchronous runtime identity lookup.

    This scope must not span an await or escape to another thread. SELECTs
    remain in autocommit, so later reads see committed changes; there is no
    request-spanning transaction or cached authorization state.
    """
    with _conn(path) as conn:
        yield conn


@contextmanager
def shared_connection(path: Path = DB_PATH):
    """The request's admin connection, for a read another module's tables need.

    Inside a request this is the connection the other admin reads use, so it
    costs no extra open. Do not write through it, or keep it past the request."""
    with _conn(path) as conn:
        yield conn


def schema_version(path: Path = DB_PATH) -> int | None:
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT version FROM schema_version LIMIT 1"
        ).fetchone()
        return int(row[0]) if row else None


# ---------------------------------------------------------------------------
# id helpers
# ---------------------------------------------------------------------------


def _gen_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _now() -> int:
    return int(time.time())


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


# ---------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------


def upsert_oidc_user(
    issuer: str,
    subject: str,
    *,
    email: str | None = None,
    display_name: str | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Insert or update a user keyed by ``(issuer, subject)``.

    Updates ``email``/``display_name``/``last_login_at`` while preserving the
    generated ``id`` so downstream references (apps, credentials, role
    assignments) stay intact. An identity the owner linked to an existing
    person signs in as that person, and changes only their last sign-in time:
    the provider does not get to rename or re-email an account it did not create.
    """
    if not issuer or not subject:
        raise ValueError("issuer and subject are required")
    with _conn(path) as conn:
        out = upsert_oidc_user_in(conn, issuer, subject, email=email, display_name=display_name, now=now)
        conn.commit()
    return out


def upsert_oidc_user_in(
    conn: sqlite3.Connection,
    issuer: str,
    subject: str,
    *,
    email: str | None = None,
    display_name: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Upsert a provider identity without committing the caller's transaction."""
    if not issuer or not subject:
        raise ValueError("issuer and subject are required")
    ts = _now() if now is None else int(now)
    row = conn.execute(
        "SELECT id FROM users WHERE issuer = ? AND subject = ?",
        (issuer, subject),
    ).fetchone()
    linked = None
    if row is None:
        linked = conn.execute(
            "SELECT user_id FROM oidc_identity_links WHERE issuer = ? AND subject = ?",
            (issuer, subject),
        ).fetchone()
    if linked is not None:
        user_id = linked["user_id"]
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (ts, user_id))
        _insert_account_access(conn, user_id)
    elif row is None:
        user_id = _gen_id("usr")
        conn.execute(
            "INSERT INTO users(id, issuer, subject, email, display_name, "
            "created_at, last_login_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, issuer, subject, email, display_name, ts, ts),
        )
        _insert_prompt_memory_preference(conn, user_id, ts)
        _insert_account_access(conn, user_id)
    else:
        user_id = row["id"]
        conn.execute(
            "UPDATE users SET email = COALESCE(?, email), "
            "display_name = COALESCE(?, display_name), last_login_at = ? "
            "WHERE id = ?",
            (email, display_name, ts, user_id),
        )
        # A person always has an access row; signing in repairs a missing one.
        _insert_account_access(conn, user_id)
    out = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_dict(out)  # type: ignore[return-value]


def get_user(user_id: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    return _row_to_dict(row)


def find_oidc_user(issuer: str, subject: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    """The person with this ``(issuer, subject)``, or None. Never creates one.

    An identity the owner linked to a person finds that person.
    """
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE issuer = ? AND subject = ?", (issuer, subject)
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT u.* FROM oidc_identity_links l JOIN users u ON u.id = l.user_id "
                "WHERE l.issuer = ? AND l.subject = ?", (issuer, subject),
            ).fetchone()
    return _row_to_dict(row)


def get_users(user_ids: Iterable[str], *, path: Path = DB_PATH) -> dict[str, dict[str, Any]]:
    """``{id: user}`` for the users that exist, in one query per 500 ids."""
    ids = sorted({str(value) for value in user_ids if value})
    out: dict[str, dict[str, Any]] = {}
    with _conn(path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for row in conn.execute(
                f"SELECT * FROM users WHERE id IN ({','.join('?' for _ in chunk)})", chunk
            ).fetchall():
                out[row["id"]] = _row_to_dict(row)  # type: ignore[assignment]
    return out


def list_users(*, path: Path = DB_PATH) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT * FROM users ORDER BY created_at ASC"
        ).fetchall()
    return [_row_to_dict(r) for r in rows]  # type: ignore[misc]


def find_user_by_email(
    email: str,
    *,
    issuer: str | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Return the user row with this email (lowercased), or None.

    When ``issuer`` is supplied the lookup is scoped to that issuer, which
    lets the local-owner sign-in path ignore an OIDC user that happens to
    share an email with the local break-glass account.
    """
    needle = (email or "").strip().lower()
    if not needle:
        return None
    sql = "SELECT * FROM users WHERE LOWER(email) = ?"
    params: list[Any] = [needle]
    if issuer is not None:
        sql += " AND issuer = ?"
        params.append(issuer)
    sql += " ORDER BY created_at ASC LIMIT 1"
    with _conn(path) as conn:
        row = conn.execute(sql, params).fetchone()
    return _row_to_dict(row)


def only_active_person_with_email(email: str, *, path: Path = DB_PATH) -> str | None:
    """The one person who has this email and may use the gateway. None when nobody or more than one has it."""
    needle = (email or "").strip().lower()
    if not needle:
        return None
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT u.id FROM users u JOIN account_access a ON a.user_id = u.id "
            "WHERE LOWER(TRIM(u.email)) = ? AND a.disabled_at IS NULL AND a.removed_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM account_signin_refusals r WHERE r.user_id = u.id) LIMIT 2", (needle,),
        ).fetchall()
    return str(rows[0][0]) if len(rows) == 1 else None


def app_signed_names(app_id: str, *, path: Path = DB_PATH) -> str | None:
    """The program whose signed names this service App may send, or None."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT n.program FROM app_signed_names n JOIN apps a ON a.id = n.app_id "
            "WHERE n.app_id = ? AND a.kind = 'service'", (app_id,)).fetchone()
    return str(row[0]) if row else None


def set_app_signed_names(app_id: str, program: str | None, *, created_by: str | None,
                         session: Any = None, path: Path = DB_PATH) -> None:
    """Let this service App send one program's signed names, or stop it (``program`` None)."""
    from gateway import session_guard
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        app = conn.execute("SELECT kind FROM apps WHERE id = ?", (app_id,)).fetchone()
        if app is None:
            raise LookupError(app_id)
        if app[0] != "service":
            raise ValueError("Only a service app can name people: your own app already makes things as you.")
        conn.execute("DELETE FROM app_signed_names WHERE app_id = ?", (app_id,))
        if program is not None:
            conn.execute("INSERT INTO app_signed_names(app_id, program, created_at, created_by) VALUES (?,?,?,?)",
                         (app_id, program, _now(), created_by))
        conn.commit()


def find_password_user_by_email(email: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    """The person with this email who has a local password, whatever their issuer.

    The owner may have been made by the identity provider and later set a
    password so they can always get in; a password row exists only for people
    who can use it.
    """
    needle = (email or "").strip().lower()
    if not needle:
        return None
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT u.* FROM users u JOIN local_password_credentials p ON p.user_id = u.id "
            "WHERE LOWER(u.email) = ? ORDER BY u.created_at ASC LIMIT 1", (needle,),
        ).fetchone()
    return _row_to_dict(row)


# ---------------------------------------------------------------------------
# local password credentials (web-first first-run owner / break-glass admin)
# ---------------------------------------------------------------------------


def set_local_password_verifier(
    user_id: str,
    verifier: str,
    *,
    session: session_guard.BrowserSession | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Store (or replace) the password verifier attached to a local user.

    ``session`` is the browser sign-in that asked for it, checked in this write's transaction
    (``gateway/session_guard.py``); none for a write no browser sign-in started.

    Raw passwords are never persisted — the caller computes the verifier
    string with :func:`gateway.local_owner.hash_password` and hands us the
    opaque result.
    """
    if not user_id:
        raise ValueError("user_id is required")
    if not verifier or not isinstance(verifier, str):
        raise ValueError("verifier is required")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        session_guard.begin_write(conn, session)
        existing = conn.execute(
            "SELECT user_id, created_at FROM local_password_credentials "
            "WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO local_password_credentials"
                "(user_id, verifier, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (user_id, verifier, ts, ts),
            )
        else:
            conn.execute(
                "UPDATE local_password_credentials "
                "SET verifier = ?, updated_at = ? WHERE user_id = ?",
                (verifier, ts, user_id),
            )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM local_password_credentials WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return _row_to_dict(row)  # type: ignore[return-value]


def claim_first_local_owner(
    *,
    issuer: str,
    subject: str,
    email: str,
    display_name: str,
    verifier: str,
    granted_by: str,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Atomically create the first local owner, or return None if claimed.

    The caller may do expensive password hashing before this helper; the helper
    owns the durable first-owner check and every write that makes the claim
    observable.
    """
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            user = claim_first_local_owner_in(
                conn,
                issuer=issuer,
                subject=subject,
                email=email,
                display_name=display_name,
                verifier=verifier,
                granted_by=granted_by,
                now=now,
            )
        except BaseException:
            conn.rollback()
            raise
        if user is None:
            conn.rollback()
            return None
        conn.commit()
    return user


def claim_first_local_owner_in(
    conn: sqlite3.Connection,
    *,
    issuer: str,
    subject: str,
    email: str,
    display_name: str,
    verifier: str,
    granted_by: str,
    now: int | None = None,
) -> dict[str, Any] | None:
    """The first-owner claim inside the caller's transaction; None, with no write, once an owner exists."""
    if not issuer or not subject:
        raise ValueError("issuer and subject are required")
    if not verifier or not isinstance(verifier, str):
        raise ValueError("verifier is required")
    ts = _now() if now is None else int(now)
    existing = conn.execute(
        "SELECT 1 FROM admin_role_assignments WHERE role = 'owner' LIMIT 1"
    ).fetchone()
    if existing is not None:
        return None

    row = conn.execute(
        "SELECT id FROM users WHERE issuer = ? AND subject = ?",
        (issuer, subject),
    ).fetchone()
    if row is None:
        user_id = _gen_id("usr")
        conn.execute(
            "INSERT INTO users(id, issuer, subject, email, display_name, "
            "created_at, last_login_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, issuer, subject, email, display_name, ts, ts),
        )
        _insert_prompt_memory_preference(conn, user_id, ts)
        _insert_account_access(conn, user_id)
    else:
        user_id = row["id"]
        conn.execute(
            "UPDATE users SET email = COALESCE(?, email), "
            "display_name = COALESCE(?, display_name), last_login_at = ? "
            "WHERE id = ?",
            (email, display_name, ts, user_id),
        )
        # A person always has an access row; signing in repairs a missing one.
        _insert_account_access(conn, user_id)

    conn.execute(
        "INSERT INTO local_password_credentials"
        "(user_id, verifier, created_at, updated_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "verifier = excluded.verifier, updated_at = excluded.updated_at",
        (user_id, verifier, ts, ts),
    )
    conn.execute(
        "INSERT INTO admin_role_assignments(role, subject_kind, "
        "subject_id, scope_app_id, granted_at, granted_by) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("owner", "user", user_id, None, ts, granted_by),
    )
    _record_audit_in_transaction(
        conn,
        "setup.local_owner_create",
        actor_kind="user",
        actor_id=user_id,
        actor_label=display_name or email or user_id,
        target_kind="user",
        target_id=user_id,
        metadata={"email": email, "via": "setup_page"},
        now=ts,
    )
    out = conn.execute(
        "SELECT * FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return _row_to_dict(out)  # type: ignore[return-value]


def get_local_password_verifier(
    user_id: str, *, path: Path = DB_PATH
) -> dict[str, Any] | None:
    if not user_id:
        return None
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM local_password_credentials WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return _row_to_dict(row)


def delete_local_password_verifier(
    user_id: str, *, path: Path = DB_PATH
) -> bool:
    """Drop the verifier for a user. Returns True if a row was removed."""
    if not user_id:
        return False
    with _conn(path) as conn:
        cur = conn.execute(
            "DELETE FROM local_password_credentials WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# OIDC runtime identity claims
# ---------------------------------------------------------------------------


def _normalize_access_value(value: object) -> str:
    return " ".join(str(value or "").strip().lower().strip("/").split())


def _normalize_identity_value(kind: str, value: object) -> str:
    # Authorization claims retain their case, separators, and full path.
    raw = str(value or "")
    if kind == "oidc_group":
        from gateway.admin_oidc import canonical_oidc_group

        return canonical_oidc_group(raw) if raw else ""
    return raw


def replace_user_identity_claims(
    user_id: str,
    claims_by_kind: Mapping[str, Iterable[str]],
    *,
    now: int | None = None,
    path: Path = DB_PATH,
) -> None:
    """Replace exact OIDC authorization claims observed for a user."""
    with _conn(path) as conn:
        replace_user_identity_claims_in(conn, user_id, claims_by_kind, now=now)
        conn.commit()


def replace_user_identity_claims_in(
    conn: sqlite3.Connection,
    user_id: str,
    claims_by_kind: Mapping[str, Iterable[str]],
    *,
    now: int | None = None,
) -> None:
    """Replace exact provider claims inside the caller's transaction."""
    if not user_id:
        raise ValueError("user_id is required")
    ts = _now() if now is None else int(now)
    rows: list[tuple[str, str]] = []
    for kind, values in claims_by_kind.items():
        if kind not in IDENTITY_CLAIM_KINDS:
            continue
        for value in values:
            normalized = _normalize_identity_value(kind, value)
            if normalized:
                rows.append((kind, normalized))

    for kind in IDENTITY_CLAIM_KINDS:
        conn.execute(
            "DELETE FROM user_identity_claims WHERE user_id = ? AND claim_kind = ?",
            (user_id, kind),
        )
    conn.executemany(
        "INSERT OR IGNORE INTO user_identity_claims"
        "(user_id, claim_kind, claim_value, updated_at) VALUES (?, ?, ?, ?)",
        [(user_id, kind, value, ts) for kind, value in rows],
    )


def list_user_identity_claims(
    user_id: str, *, path: Path = DB_PATH
) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT * FROM user_identity_claims WHERE user_id = ? "
            "ORDER BY claim_kind ASC, claim_value ASC",
            (user_id,),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]  # type: ignore[misc]


# ---------------------------------------------------------------------------
# service accounts
# ---------------------------------------------------------------------------


def create_service_account(
    name: str,
    *,
    description: str | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    if not name:
        raise ValueError("service account name is required")
    ts = _now() if now is None else int(now)
    svc_id = _gen_id("svc")
    with _conn(path) as conn:
        conn.execute(
            "INSERT INTO service_accounts(id, name, description, created_at) "
            "VALUES (?, ?, ?, ?)",
            (svc_id, name, description, ts),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM service_accounts WHERE id = ?", (svc_id,)
        ).fetchone()
    return _row_to_dict(row)  # type: ignore[return-value]


def ensure_service_account(
    name: str,
    *,
    description: str | None = None,
    allowed_roles: Iterable[str] | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Reuse an identity only if the issuer may mint its effective roles.

    ``allowed_roles=None`` is reserved for trusted local operator callers.
    Authorization precedes all mutations, including creation of a new identity.
    """
    if not name:
        raise ValueError("service account name is required")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM service_accounts WHERE name = ?", (name,)
        ).fetchone()
        if row is not None:
            if allowed_roles is not None:
                roles = {
                    str(grant[0]) for grant in conn.execute(
                        "SELECT role FROM admin_role_assignments "
                        "WHERE subject_kind='service_account' AND subject_id=? "
                        "AND revoked_at IS NULL", (row["id"],)
                    )
                }
                if roles - set(allowed_roles):
                    raise PermissionError("cannot mint a key for a higher-privilege principal")
            return _row_to_dict(row)  # type: ignore[return-value]
        svc_id = _gen_id("svc")
        conn.execute(
            "INSERT INTO service_accounts(id, name, description, created_at) "
            "VALUES (?, ?, ?, ?)", (svc_id, name, description, ts),
        )
        conn.commit()
        return _row_to_dict(conn.execute(
            "SELECT * FROM service_accounts WHERE id=?", (svc_id,)
        ).fetchone())  # type: ignore[return-value]


def get_service_account(
    svc_id: str, *, path: Path = DB_PATH
) -> dict[str, Any] | None:
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM service_accounts WHERE id = ?", (svc_id,)
        ).fetchone()
    return _row_to_dict(row)


# ---------------------------------------------------------------------------
# access plans
# ---------------------------------------------------------------------------

PERSON_ASSIGNMENT = "person"


def _plan_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = {k: row[k] for k in row.keys()}
    data["plan"] = json.loads(data.pop("plan_json"))
    return data


def _validated_plan(plan_id: str, doc: Mapping[str, Any]) -> tuple[AccessPlan, str]:
    from gateway.access_plans import plan_from_document, plan_to_document

    plan = plan_from_document({**dict(doc), "id": plan_id})
    return plan, json.dumps(plan_to_document(plan), ensure_ascii=False, sort_keys=True)


def create_access_plan(
    doc: Mapping[str, Any], *, now: int | None = None, key: SetupKey | None = None, path: Path = DB_PATH,
) -> dict[str, Any]:
    """Store a new plan document. The server assigns the id (design §3.1). ``key`` is the setup key that asked, if one
    did: it is checked, and the plan is held to its person's plan, in this transaction."""
    plan_id = _gen_id("plan")
    plan, payload = _validated_plan(plan_id, {k: v for k, v in doc.items() if k != "id"})
    name = plan.name
    ts = _now() if now is None else int(now)
    try:
        with _conn(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            management_keys.require_live(conn, key)
            management_keys.require_within_person(conn, key, plan)
            conn.execute(
                "INSERT INTO access_plans(id, name, plan_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (plan_id, name, payload, ts, ts),
            )
            management_keys.record_made(conn, key, plan_id)
            conn.commit()
            row = conn.execute("SELECT * FROM access_plans WHERE id = ?", (plan_id,)).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"access plan name {name!r} is already in use") from exc
    return _plan_row_to_dict(row)


def get_access_plan(
    plan_id: str, *, path: Path = DB_PATH, connection: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    with _conn(path) if connection is None else nullcontext(connection) as conn:
        row = conn.execute("SELECT * FROM access_plans WHERE id = ?", (plan_id,)).fetchone()
    return _plan_row_to_dict(row) if row else None


def list_access_plans(*, path: Path = DB_PATH) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        rows = conn.execute("SELECT * FROM access_plans ORDER BY name COLLATE NOCASE, id").fetchall()
    return [_plan_row_to_dict(row) for row in rows]


def list_access_plans_in(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """:func:`list_access_plans` as one open transaction sees it."""
    rows = conn.execute("SELECT * FROM access_plans ORDER BY name COLLATE NOCASE, id").fetchall()
    return [_plan_row_to_dict(row) for row in rows]


def update_access_plan(
    plan_id: str, doc: Mapping[str, Any], *, now: int | None = None, key: SetupKey | None = None, path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Replace a plan's document. The id never changes (design §2.12). A setup key (``key``) changes only a plan it
    made and only its own Apps use; a change by anyone else takes the plan out of the key's hands."""
    plan, payload = _validated_plan(plan_id, {k: v for k, v in doc.items() if k != "id"})
    name = plan.name
    ts = _now() if now is None else int(now)
    try:
        with _conn(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            management_keys.require_live(conn, key)
            management_keys.require_plan(conn, key, plan_id)
            management_keys.require_plan_held_only_by_own_apps(conn, key, plan_id)
            management_keys.require_within_person(conn, key, plan)
            cur = conn.execute(
                "UPDATE access_plans SET name = ?, plan_json = ?, updated_at = ? WHERE id = ?",
                (name, payload, ts, plan_id),
            )
            if cur.rowcount == 0:
                return None
            management_keys.record_made(conn, key, plan_id)
            conn.commit()
            row = conn.execute("SELECT * FROM access_plans WHERE id = ?", (plan_id,)).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"access plan name {name!r} is already in use") from exc
    return _plan_row_to_dict(row)


def access_plan_users(conn: sqlite3.Connection, plan_id: str) -> dict[str, list[str] | int]:
    """Active holders, pending invitations and sign-in rule assignments."""
    apps = [str(r[0]) for r in conn.execute(
        "SELECT app.name FROM apps app LEFT JOIN account_access a ON a.user_id = app.owner_user_id "
        "WHERE app.access_plan = ? AND app.disabled_at IS NULL "
        "AND a.disabled_at IS NULL AND a.removed_at IS NULL ORDER BY app.name", (plan_id,),
    )]
    people: list[str] = []
    invites = 0
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_access'").fetchone():
        people = [str(r[0] or r[1]) for r in conn.execute(
            "SELECT u.display_name, u.email FROM account_access a JOIN users u ON u.id = a.user_id "
            "WHERE a.plan_id = ? AND a.removed_at IS NULL AND a.disabled_at IS NULL ORDER BY u.created_at", (plan_id,),
        )]
        invites = conn.execute(
            "SELECT COUNT(*) FROM account_links WHERE plan_id = ? AND kind = 'invite' AND used_at IS NULL "
            "AND revoked_at IS NULL AND expires_at > ?", (plan_id, _now()),
        ).fetchone()[0]
    signin_rules = conn.execute(
        "SELECT COUNT(*) FROM signin_rule_plans WHERE plan_id = ?", (plan_id,),
    ).fetchone()[0]
    return {"people": people, "apps": apps, "invites": invites, "signin_rules": signin_rules}


def delete_access_plan(plan_id: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    """Delete a plan nobody holds. Raises ValueError naming its holders."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM access_plans WHERE id = ?", (plan_id,)).fetchone()
        if row is None:
            conn.rollback()
            return None
        users = access_plan_users(conn, plan_id)
        parts = []
        if users["people"]:
            parts.append(f"{len(users['people'])} {'person' if len(users['people']) == 1 else 'people'} "
                         f"({', '.join(users['people'][:5])})")
        if users["apps"]:
            parts.append(f"{len(users['apps'])} app{'' if len(users['apps']) == 1 else 's'} "
                         f"({', '.join(users['apps'][:5])})")
        if users["invites"]:
            parts.append(f"{users['invites']} open invitation{'' if users['invites'] == 1 else 's'}")
        rules_row = conn.execute("SELECT value_json FROM operator_settings WHERE key = 'signin_rules'").fetchone()
        given: list = []
        if rules_row is not None:
            try:
                given = [r for r in json.loads(rules_row[0]).get("rules", []) if r.get("plan") == plan_id]
            except (TypeError, ValueError, AttributeError):
                given = []
            if given:
                parts.append(f"{len(given)} sign-in rule{'' if len(given) == 1 else 's'}")
        if parts:
            conn.rollback()
            move = "Move them to another plan first." if len(parts) > (1 if given else 0) else "Choose another plan in the rule first."
            raise ValueError(f"{row['name']} is used by {' and '.join(parts)}. {move}")
        # Closed invitations and removed people keep no claim on the plan.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_access'").fetchone():
            conn.execute("UPDATE account_links SET plan_id = NULL WHERE plan_id = ?", (plan_id,))
            conn.execute("UPDATE account_access SET plan_id = NULL WHERE plan_id = ?", (plan_id,))
        # Every App still on the plan is inactive here (the App is disabled, or its
        # person is disabled or removed). A browser-session App returns to its
        # creation default, the person's own plan, which any App the person
        # creates reaches anyway. Every other App gets NULL, which denies until
        # the owner assigns a plan.
        conn.execute(
            "UPDATE apps SET access_plan = 'person' WHERE access_plan = ? "
            "AND id IN (SELECT app_id FROM session_apps)", (plan_id,),
        )
        conn.execute("UPDATE apps SET access_plan = NULL WHERE access_plan = ?", (plan_id,))
        conn.execute("DELETE FROM signin_rule_plans WHERE plan_id = ?", (plan_id,))
        conn.execute("DELETE FROM access_plans WHERE id = ?", (plan_id,))
        conn.commit()
    return _plan_row_to_dict(row)


def instance_owner_id(*, path: Path = DB_PATH) -> str | None:
    """The first person granted the owner role: the default accountable person."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT r.subject_id FROM admin_role_assignments r JOIN users u ON u.id = r.subject_id "
            "WHERE r.role = 'owner' AND r.subject_kind = 'user' AND r.revoked_at IS NULL "
            "ORDER BY r.granted_at, r.id LIMIT 1",
        ).fetchone()
    return str(row[0]) if row else None


def person_plan_id(user_id: str, *, path: Path = DB_PATH) -> str | None:
    """A person's access plan id, or None (no plan, or removed)."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT plan_id FROM account_access WHERE user_id = ? AND removed_at IS NULL", (user_id,),
        ).fetchone()
    return row[0] if row else None


def person_plan_ids(user_ids: Iterable[str], *, path: Path = DB_PATH) -> dict[str, str | None]:
    """``{user_id: plan_id}`` for people with an access row, in one query per 500 ids."""
    ids = sorted({str(value) for value in user_ids if value})
    out: dict[str, str | None] = {}
    with _conn(path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for row in conn.execute(
                f"SELECT user_id, plan_id FROM account_access WHERE removed_at IS NULL"
                f" AND user_id IN ({','.join('?' for _ in chunk)})", chunk,
            ).fetchall():
                out[row[0]] = row[1]
    return out


STARTER_PLAN_NAME = "Local only"


def seed_first_owner_plan(user_id: str, *, path: Path = DB_PATH) -> str | None:
    """Give the first owner of a fresh instance one working plan.

    Without it the owner would be refused on their own gateway until they had
    built a plan (there is no built-in default; design §2.8). The plan allows
    every local model and workflow, no paid providers, no direct engine
    access. It is an ordinary plan the owner can edit or delete; it is not a
    fallback for anyone else. Does nothing if any plan exists or the person
    already holds one. Returns the new plan id.
    """
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        plan_id = seed_first_owner_plan_in(conn, user_id)
        if plan_id is None:
            conn.rollback()
            return None
        conn.commit()
    return plan_id


def seed_first_owner_plan_in(conn: sqlite3.Connection, user_id: str, *, now: int | None = None) -> str | None:
    """Seed the first owner's plan inside the caller's transaction, without rolling it back."""
    from gateway.access_plans import AccessPlan, plan_to_document

    if conn.execute("SELECT 1 FROM access_plans LIMIT 1").fetchone() is not None:
        return None
    _insert_account_access(conn, user_id)
    if conn.execute("SELECT plan_id FROM account_access WHERE user_id = ?", (user_id,)).fetchone()[0] is not None:
        return None
    plan_id = _gen_id("plan")
    document = plan_to_document(AccessPlan(
        id=plan_id, name=STARTER_PLAN_NAME,
        # Every type of work, including ones added later; categories stay a choice (none by default).
        all_work_types=True,
        can_load_models=True,
    ))
    ts = _now() if now is None else int(now)
    conn.execute(
        "INSERT INTO access_plans(id, name, plan_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (plan_id, STARTER_PLAN_NAME, json.dumps(document, ensure_ascii=False, sort_keys=True), ts, ts),
    )
    conn.execute("UPDATE account_access SET plan_id = ? WHERE user_id = ?", (plan_id, user_id))
    return plan_id


INVITE_ACCESS_PLAN_SETTING_KEY = "invite_access_plan"


def invite_access_plan(*, path: Path = DB_PATH) -> str | None:
    """The plan preselected for new invitations; None means "Ask each time".

    A stored plan that was deleted reads as "Ask each time".
    """
    setting = get_operator_setting(INVITE_ACCESS_PLAN_SETTING_KEY, path=path)
    plan_id = (setting or {}).get("value", {}).get("plan_id") if isinstance((setting or {}).get("value"), Mapping) else None
    if plan_id and get_access_plan(str(plan_id), path=path) is not None:
        return str(plan_id)
    return None


def _check_app_assignment(conn: sqlite3.Connection, access_plan: str | None) -> None:
    if access_plan is None:
        raise ValueError("an app needs an access plan: a plan id or 'person'")
    if access_plan != PERSON_ASSIGNMENT and conn.execute(
        "SELECT 1 FROM access_plans WHERE id = ?", (access_plan,)
    ).fetchone() is None:
        raise ValueError("access plan not found")


def set_app_access_plan(app_id: str, access_plan: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    """Assign an app a plan id or 'person'. Only deleting a plan clears an assignment."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_app_assignment(conn, access_plan)
        cur = conn.execute("UPDATE apps SET access_plan = ? WHERE id = ?", (access_plan, app_id))
        if cur.rowcount == 0:
            conn.rollback()
            return None
        conn.commit()
        row = conn.execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
    return _row_to_dict(row)


# ---------------------------------------------------------------------------
# apps
# ---------------------------------------------------------------------------


def create_app(
    name: str,
    *,
    kind: str,
    owner_user_id: str,
    access_plan: str,
    now: int | None = None,
    key: SetupKey | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Create an App with its accountable person and its assignment.

    ``access_plan`` is a plan id or ``"person"`` ("Same as its person"). The
    row and its assignment commit together, so an App never exists without
    one (design §2.4). ``key`` is the setup key that asked, if one did: it
    makes a service App for its own person, on a plan it made, and nothing else.
    """
    if kind not in APP_KINDS:
        raise ValueError(f"app kind must be one of {APP_KINDS}, got {kind!r}")
    if not owner_user_id:
        raise ValueError("an app needs an accountable person (owner_user_id)")

    ts = _now() if now is None else int(now)
    app_id = _gen_id("app")
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        management_keys.require_live(conn, key)
        management_keys.require_new_app(key, kind=kind, owner_user_id=owner_user_id)
        management_keys.require_plan(conn, key, access_plan)
        _check_app_assignment(conn, access_plan)
        conn.execute(
            "INSERT INTO apps(id, kind, name, owner_user_id, access_plan, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (app_id, kind, name, owner_user_id, access_plan, ts),
        )
        management_keys.record_made(conn, key, app_id)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM apps WHERE id = ?", (app_id,)
        ).fetchone()
    return _row_to_dict(row)  # type: ignore[return-value]


def ensure_personal_app_for_user(
    user_id: str,
    *,
    name: str | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Return the user's personal app, creating one if missing.

    A user has at most one *personal* app — it's the home for their own
    data-plane keys ("the key in your editor"). A new one is "Same as its
    person". Service apps are separate and created explicitly.
    """
    if not user_id:
        raise ValueError("user_id is required")
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM apps WHERE kind = 'personal' AND owner_user_id = ? "
            "AND id NOT IN (SELECT app_id FROM session_apps) "
            "ORDER BY created_at ASC LIMIT 1",
            (user_id,),
        ).fetchone()
    if row is not None:
        return _row_to_dict(row)  # type: ignore[return-value]
    return create_app(
        name or f"personal-{user_id}",
        kind="personal",
        owner_user_id=user_id,
        access_plan=PERSON_ASSIGNMENT,
        now=now,
        path=path,
    )


def ensure_personal_app_for_user_in(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    name: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Return or provision a personal App inside the caller's transaction."""
    if not user_id:
        raise ValueError("user_id is required")
    row = conn.execute(
        "SELECT * FROM apps WHERE kind = 'personal' AND owner_user_id = ? "
        "AND id NOT IN (SELECT app_id FROM session_apps) "
        "ORDER BY created_at ASC LIMIT 1",
        (user_id,),
    ).fetchone()
    if row is not None:
        return _row_to_dict(row)  # type: ignore[return-value]
    _check_app_assignment(conn, PERSON_ASSIGNMENT)
    app_id = _gen_id("app")
    ts = _now() if now is None else int(now)
    conn.execute(
        "INSERT INTO apps(id, kind, name, owner_user_id, access_plan, created_at) "
        "VALUES (?, 'personal', ?, ?, ?, ?)",
        (app_id, name or f"personal-{user_id}", user_id, PERSON_ASSIGNMENT, ts),
    )
    row = conn.execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
    return _row_to_dict(row)  # type: ignore[return-value]


def ensure_session_app_for_user(
    user_id: str,
    *,
    name: str,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Return the keyless App for a person's signed-in work, creating it once.

    It is a personal App so receipts, jobs, and Library ownership attribute the
    work to the person, but it is not the person's key home: it never holds
    credentials and ``ensure_personal_app_for_user`` never returns it.
    """
    if not user_id:
        raise ValueError("user_id is required")
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT apps.* FROM session_apps JOIN apps ON apps.id = session_apps.app_id "
            "WHERE session_apps.user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            app_id = _gen_id("app")
            conn.execute(
                "INSERT INTO apps(id, kind, name, owner_user_id, access_plan, created_at) "
                "VALUES (?, 'personal', ?, ?, 'person', ?)",
                (app_id, name, user_id, _now() if now is None else int(now)),
            )
            conn.execute(
                "INSERT INTO session_apps(user_id, app_id) VALUES (?, ?)",
                (user_id, app_id),
            )
            row = conn.execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
        elif row["access_plan"] is None:
            # A failed assignment write leaves an App that denies; the next
            # sign-in repairs it (design §2.4).
            conn.execute("UPDATE apps SET access_plan = 'person' WHERE id = ?", (row["id"],))
            row = conn.execute("SELECT * FROM apps WHERE id = ?", (row["id"],)).fetchone()
        conn.commit()
    return _row_to_dict(row)  # type: ignore[return-value]


SESSION_APP_NAME = "Azizam"


def repair_session_app_at_signin(user_id: str, *, path: Path = DB_PATH) -> None:
    """Make sure a person who just signed in has a working session App.

    The sign-in has already committed, so a failure here must not turn it into an
    error: the person is signed in, and the next sign-in or make repairs the App.
    """
    try:
        ensure_session_app_for_user(user_id, name=SESSION_APP_NAME, path=path)
    except Exception as exc:  # noqa: BLE001 - a repair must not fail a committed sign-in
        print(f"[admin_store] session App repair after sign-in did not finish: {type(exc).__name__}", flush=True)


def get_session_app_for_user(user_id: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT apps.* FROM session_apps JOIN apps ON apps.id = session_apps.app_id "
            "WHERE session_apps.user_id = ?",
            (user_id,),
        ).fetchone()
    return _row_to_dict(row)


def is_session_app(
    app_id: str, *, path: Path = DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> bool:
    with _conn(path) if connection is None else nullcontext(connection) as conn:
        return conn.execute(
            "SELECT 1 FROM session_apps WHERE app_id = ?", (app_id,)
        ).fetchone() is not None


def session_app_ids(app_ids: Iterable[str], *, path: Path = DB_PATH) -> set[str]:
    """The given app ids that are keyless session apps, in one query per 500 ids."""
    ids = sorted({str(value) for value in app_ids if value})
    found: set[str] = set()
    with _conn(path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            found.update(row[0] for row in conn.execute(
                f"SELECT app_id FROM session_apps WHERE app_id IN ({','.join('?' for _ in chunk)})", chunk))
    return found


def get_app(
    app_id: str, *, path: Path = DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    with _conn(path) if connection is None else nullcontext(connection) as conn:
        row = conn.execute(  # names_people: the program whose signed names this App may send, or None
            "SELECT apps.*, (SELECT program FROM app_signed_names n WHERE n.app_id = apps.id) AS names_people "
            "FROM apps WHERE id = ?", (app_id,)).fetchone()
    return _row_to_dict(row)


NAME_MAX_LENGTH = 80
# Characters that change how text reads without showing: bidirectional overrides and marks.
_HIDDEN_DIRECTION_CHARACTERS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


class NameRejected(ValueError):
    """A new App name or key label the gateway will not take.

    ``code`` says why (``app_name_too_long``, ``key_label_taken``, ...) and ``status_code`` is the HTTP answer.
    ``str(error)`` is plain words for the person who typed the name.
    """

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def name_key(text: object) -> str:
    """What makes two names the same name: Unicode compatibility form, then case folded.

    SQLite's ``lower()`` folds ASCII only, so ``Caf\u00e9`` and ``CAF\u00c9`` would differ there. Every comparison of
    names (uniqueness in a write, the Try reservation, an MCP client naming an app or key) goes through this.
    """
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", str(text or "")).casefold())


def _register_name_key(conn: sqlite3.Connection) -> None:
    conn.create_function("name_key", 1, name_key, deterministic=True)


# Marks, spaces and format characters draw nothing by themselves (zero-width space, word joiner, byte-order mark).
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Zs", "Mn", "Me"})


def clean_name(value: object, *, code: str, noun: str) -> str:
    """The trimmed name, 1 to 80 characters with no control or hidden characters, or ``NameRejected``.

    ``code`` is ``app_name`` or ``key_label``; ``noun`` is the singular word for the copy ("app", "key").
    """
    text = value.strip() if isinstance(value, str) else ""
    # A name of nothing but invisible characters is no name, but a visible character may carry them (an emoji sequence).
    if not text or all(unicodedata.category(c) in _INVISIBLE_CATEGORIES for c in text):
        raise NameRejected(f"{code}_required", f"Give the {noun} a name.")
    if len(text) > NAME_MAX_LENGTH:
        raise NameRejected(f"{code}_too_long", f"A {noun} name must be {NAME_MAX_LENGTH} characters or fewer.")
    if any(unicodedata.category(c) in {"Cc", "Zl", "Zp"} or c in _HIDDEN_DIRECTION_CHARACTERS for c in text):
        raise NameRejected(f"{code}_not_allowed", f"A {noun} name can't contain line breaks or other hidden characters.")
    return text


def _check_new_app_name(conn: sqlite3.Connection, app: sqlite3.Row, name: str) -> None:
    """Refuse a name the Try page owns, or one another of the same person's active Apps already has."""
    if name == app["name"]:
        return
    try_name = name_key(TRY_APP_NAME)
    if name_key(name) == try_name or (app["kind"] == "personal" and name_key(app["name"]) == try_name):
        raise NameRejected(
            "app_name_reserved", f"The Try page uses the app named \u201c{TRY_APP_NAME}\u201d, so that name can't be given or changed.",
            status_code=409)
    if conn.execute(
        "SELECT 1 FROM apps WHERE owner_user_id = ? AND id <> ? AND disabled_at IS NULL AND name_key(name) = ? "
        "AND id NOT IN (SELECT app_id FROM session_apps)", (app["owner_user_id"], app["id"], name_key(name)),
    ).fetchone():
        raise NameRejected("app_name_taken", "Another app already has that name. Choose a different name.", status_code=409)


def _audit_in_write(conn: sqlite3.Connection, audit: Mapping[str, Any], *, target_kind: str, target_id: str,
                    metadata: Mapping[str, Any]) -> None:
    """The audit fact of a write, inside the write's own transaction. ``audit`` names the action and the actor."""
    _record_audit_in_transaction(
        conn, str(audit["action"]), actor_kind=audit.get("actor_kind"), actor_id=audit.get("actor_id"),
        actor_label=audit.get("actor_label"), target_kind=target_kind, target_id=target_id,
        metadata={**dict(audit.get("metadata") or {}), **metadata}, now=_now())


def app_binding_counts(app_id: str, *, path: Path = DB_PATH) -> dict[str, int]:
    """How many live keys (expired ones too, as the binding guard counts them) and trusted addresses an App has."""
    with _conn(path) as conn:
        keys = conn.execute(
            "SELECT COUNT(*) FROM credentials WHERE subject_kind = 'app' "
            "AND COALESCE(NULLIF(app_id, ''), subject_id) = ? AND revoked_at IS NULL", (app_id,)).fetchone()[0]
        addresses = conn.execute("SELECT COUNT(*) FROM app_trusted_addresses WHERE app_id = ?", (app_id,)).fetchone()[0]
    return {"live_keys": keys, "trusted_addresses": addresses}


class HandoverRefused(ValueError):
    """The person a service App would be handed to cannot answer for it now (the route answers 409)."""


def reassign_service_app(
    app_id: str,
    to_user_id: str,
    *,
    session: session_guard.BrowserSession | None = None,
    audit: Mapping[str, Any] | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Hand a service App to another person: the person who answers for it, and whose plan bounds it.

    This is a different act from ``update_app``, whose ``owner_user_id`` only filters. Every live key of the App is
    revoked and its trusted addresses are removed first, in the same transaction, so the App is unbound when its
    person changes and the binding guard (``apps_owner_moves_only_unbound``) allows the move. Each live binding was
    issued by the App's own person, so the new person makes a new key. The App keeps its id, name, plan choice,
    request-history setting and usage history. Only a service App moves. The new person needs an access row, must be
    neither suspended nor removed, and must not have a refused sign-in (else ``HandoverRefused``). One audit row names
    the old and the new person and the counts, in the same transaction. Returns the App, or ``None`` when it does not
    exist.
    """
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        current = conn.execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
        if current is None:
            return None
        if current["kind"] != "service":
            raise ValueError("only a service app can be handed to another person; a personal app keeps its person")
        if str(current["owner_user_id"]) == to_user_id:
            raise ValueError("that person already answers for this app")
        state = conn.execute(
            "SELECT a.disabled_at, a.removed_at, "
            "EXISTS(SELECT 1 FROM account_signin_refusals r WHERE r.user_id = a.user_id) AS refused "
            "FROM account_access a JOIN users u ON u.id = a.user_id WHERE a.user_id = ?", (to_user_id,)).fetchone()
        if state is None:
            raise HandoverRefused("that person has not signed up, so an app cannot be handed to them")
        if state["disabled_at"] is not None or state["removed_at"] is not None:
            raise HandoverRefused("an app can only be handed to an active person; that person is suspended or removed")
        if state["refused"]:
            raise HandoverRefused("that person's latest sign-in was refused, so an app cannot be handed to them yet")
        # The same set the binding guard counts: every key not revoked (expired ones too).
        revoked = conn.execute(
            "UPDATE credentials SET revoked_at = ? WHERE subject_kind = 'app' "
            "AND COALESCE(NULLIF(app_id, ''), subject_id) = ? AND revoked_at IS NULL", (_now(), app_id)).rowcount
        removed = conn.execute("DELETE FROM app_trusted_addresses WHERE app_id = ?", (app_id,)).rowcount
        conn.execute("UPDATE apps SET owner_user_id = ? WHERE id = ?", (to_user_id, app_id))
        if audit is not None:
            _audit_in_write(conn, audit, target_kind="app", target_id=app_id, metadata={
                "from_user_id": current["owner_user_id"], "to_user_id": to_user_id,
                "owner_user_id": to_user_id, "revoked_keys": revoked, "removed_addresses": removed,
                "name": current["name"]})
        conn.commit()
        row = conn.execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
    return _row_to_dict(row)


def update_app(
    app_id: str,
    *,
    name: str | None = None,
    access_plan: str | None = None,
    owner_user_id: str | None = None,
    history_keep: bool | None = None,
    history_period: str | None = None,
    session: session_guard.BrowserSession | None = None,
    key: SetupKey | None = None,
    audit: Mapping[str, Any] | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Rename an App or change its assignment. This never clears an assignment.

    ``name`` is already cleaned (``clean_name``); a name another of the person's active Apps has, or the Try
    page's, raises ``NameRejected``. ``owner_user_id`` makes the write apply only to that person's App (``None``
    when it is not there). ``history_keep`` and ``history_period`` set a shared App's request-history setting; the
    period must be one of the request history group's choices. ``session`` is the browser sign-in that asked,
    checked in this transaction. ``key`` is the setup key that asked: it moves an App it made between plans it made.
    ``audit`` (``action``, ``actor_kind``, ``actor_id``, ``actor_label``, extra ``metadata``) is written in the same
    transaction with the name the row had in it (``previous_name``), so a concurrent rename cannot make it wrong.
    """
    assignments: list[str] = []
    params: list[Any] = []
    if name is not None:
        if not name:
            raise ValueError("app name is required")
        assignments.append("name = ?")
        params.append(name)
    if access_plan is not None:
        assignments.append("access_plan = ?")
        params.append(access_plan)
    if history_keep is not None:
        assignments.append("history_keep = ?")
        params.append(1 if history_keep else 0)
    if history_period is not None:
        from gateway import retention

        if history_period not in retention.bundled().choices(retention.REQUEST_HISTORY):
            raise ValueError("the request history period must be one of the request history choices")
        assignments.append("history_period = ?")
        params.append(history_period)
    if not assignments:
        record = get_app(app_id, path=path)
        if audit is not None and record is not None:
            record_audit(str(audit["action"]), actor_kind=audit.get("actor_kind"), actor_id=audit.get("actor_id"),
                         actor_label=audit.get("actor_label"), target_kind="app", target_id=app_id,
                         metadata=audit.get("metadata"), path=path)
        return record

    params.append(app_id)
    with _conn(path) as conn:
        _register_name_key(conn)
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        management_keys.require_live(conn, key)
        management_keys.require_app(conn, key, app_id)
        current = conn.execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
        if current is None or (owner_user_id is not None and current["owner_user_id"] != owner_user_id):
            return None
        if name is not None:
            _check_new_app_name(conn, current, name)
        if access_plan is not None:
            management_keys.require_plan(conn, key, access_plan)
            _check_app_assignment(conn, access_plan)
        conn.execute(
            f"UPDATE apps SET {', '.join(assignments)} WHERE id = ?",
            params,
        )
        management_keys.record_made(conn, key, app_id)
        if audit is not None:
            _audit_in_write(conn, audit, target_kind="app", target_id=app_id, metadata={
                **({"name": name, "previous_name": current["name"]} if name is not None else {}),
                **({"request_history": {
                    **({"keep": bool(history_keep)} if history_keep is not None else {}),
                    **({"period": history_period} if history_period is not None else {}),
                }} if history_keep is not None or history_period is not None else {})})
        conn.commit()
        row = conn.execute(
            "SELECT * FROM apps WHERE id = ?", (app_id,)
        ).fetchone()
    return _row_to_dict(row)


def disable_app(
    app_id: str, *, now: int | None = None, path: Path = DB_PATH
) -> dict[str, Any] | None:
    """Mark an App disabled. Idempotent; returns the current row when found."""
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM apps WHERE id = ?", (app_id,)
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE apps SET disabled_at = COALESCE(disabled_at, ?) WHERE id = ?",
            (ts, app_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM apps WHERE id = ?", (app_id,)
        ).fetchone()
    return _row_to_dict(row)


def list_trusted_addresses(
    app_id: str | None = None, *, path: Path = DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Trusted address entries, oldest first; one App's, or every App's."""
    where, params = ("WHERE app_id = ? ", (app_id,)) if app_id is not None else ("", ())
    with _conn(path) if connection is None else nullcontext(connection) as conn:
        rows = conn.execute(
            f"SELECT * FROM app_trusted_addresses {where}ORDER BY created_at ASC, id ASC", params,
        ).fetchall()
    return [_row_to_dict(row) for row in rows]  # type: ignore[misc]


def add_trusted_address(
    app_id: str, address: str, *, note: str | None = None, created_by: str | None = None,
    max_entries: int, now: int | None = None, session: session_guard.BrowserSession | None = None,
    key: SetupKey | None = None, path: Path = DB_PATH,
) -> dict[str, Any]:
    """Add one entry (``address`` is already normalized). A session App takes none:
    a signed-in person acts through their session, never through an address.

    A trusted address lets a device in with no key, so it is a credential: ``session`` is the browser sign-in
    that asked, checked in this transaction (decision D41); ``key`` is the setup key that asked, checked there too."""
    ts = _now() if now is None else int(now)
    entry_id = _gen_id("tad")
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        management_keys.require_live(conn, key)
        management_keys.require_app(conn, key, app_id)
        management_keys.require_free_address(conn, key, address)
        if conn.execute("SELECT 1 FROM apps WHERE id = ?", (app_id,)).fetchone() is None:
            raise LookupError(f"app {app_id!r} not found")
        if conn.execute("SELECT 1 FROM session_apps WHERE app_id = ?", (app_id,)).fetchone():
            raise ValueError("A person's own signed-in app cannot be reached by address.")
        if conn.execute("SELECT 1 FROM app_trusted_addresses WHERE app_id = ? AND address = ?",
                        (app_id, address)).fetchone():
            raise ValueError(f"{address} is already trusted for this app.")
        count = conn.execute("SELECT COUNT(*) FROM app_trusted_addresses WHERE app_id = ?", (app_id,)).fetchone()[0]
        if count >= max_entries:
            raise ValueError(f"An app can have at most {max_entries} trusted addresses.")
        conn.execute(
            "INSERT INTO app_trusted_addresses(id, app_id, address, note, created_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (entry_id, app_id, address, (note or "").strip() or None, ts, created_by),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM app_trusted_addresses WHERE id = ?", (entry_id,)).fetchone()
    return _row_to_dict(row)  # type: ignore[return-value]


def delete_trusted_address(
    app_id: str, entry_id: str, *, path: Path = DB_PATH, key: SetupKey | None = None,
    session: session_guard.BrowserSession | None = None, audit: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Remove one entry; the address stops being trusted at once. None if absent.

    With ``audit`` (``action``, ``actor_kind``, ``actor_id``), the audit event is written in the same transaction as the
    removal, so a removal never happens without its event. ``session`` is checked in that transaction, as for adds.
    """
    ts = _now()
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        management_keys.require_live(conn, key)
        management_keys.require_app(conn, key, app_id)
        row = conn.execute(
            "SELECT * FROM app_trusted_addresses WHERE id = ? AND app_id = ?", (entry_id, app_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        conn.execute("DELETE FROM app_trusted_addresses WHERE id = ?", (entry_id,))
        if audit is not None:
            _record_audit_in_transaction(
                conn, audit["action"], actor_kind=audit["actor_kind"], actor_id=audit["actor_id"], actor_label=None,
                target_kind="app", target_id=app_id, metadata={"address": row["address"], "entry_id": entry_id}, now=ts,
            )
        conn.commit()
    return _row_to_dict(row)


def readd_trusted_address(
    app_id: str, entry_id: str, *, created_by: str, audit: Mapping[str, Any],
    session: session_guard.BrowserSession | None = None, now: int | None = None, path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Remove one entry and add its address again, made by ``created_by``, in one transaction.

    An App holds each address once, so the removal has to come before the add. The note carries over. The sign-in
    (``session``) is checked, and the audit event (``audit``: ``action``, ``actor_kind``, ``actor_id``) is written, in
    the same transaction, so a failed step leaves the old entry in place. Returns ``{"trusted_address": the new entry,
    "replaced_entry_id": entry_id}``, or None when the App has no such entry.
    """
    ts = _now() if now is None else int(now)
    new_id = _gen_id("tad")
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        row = conn.execute(
            "SELECT * FROM app_trusted_addresses WHERE id = ? AND app_id = ?", (entry_id, app_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        conn.execute("DELETE FROM app_trusted_addresses WHERE id = ?", (entry_id,))
        conn.execute(
            "INSERT INTO app_trusted_addresses(id, app_id, address, note, created_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (new_id, app_id, row["address"], row["note"], ts, created_by),
        )
        _record_audit_in_transaction(
            conn, audit["action"], actor_kind=audit["actor_kind"], actor_id=audit["actor_id"], actor_label=None,
            target_kind="app", target_id=app_id,
            metadata={"address": row["address"], "entry_id": new_id, "replaced_entry_id": entry_id}, now=ts,
        )
        conn.commit()
        created = conn.execute("SELECT * FROM app_trusted_addresses WHERE id = ?", (new_id,)).fetchone()
    return {"trusted_address": _row_to_dict(created), "replaced_entry_id": entry_id}


class KeepNotProvable(ValueError):
    """A binding nobody else could have made is kept by the owner only. Any other binding is replaced, or added again."""


class KeepNeedsConfirmation(ValueError):
    """The owner keeps an unproven binding only after confirming that the administrators on record could have made it."""

    def __init__(self, administrators: Mapping[str, Any]) -> None:
        super().__init__("administrators on record could also have made this binding")
        self.administrators = dict(administrators)


# What the owner does with one App key or trusted address through the ownership cut-over (D55). ``keep``: the binding is
# the person's, or can be kept now. ``replace`` (a key) and ``readd`` (an address): nobody can prove it, so it is issued or added again.
KEEP, REPLACE, READD = "keep", "replace", "readd"


def _sole_current_owner(conn: sqlite3.Connection, person_id: str) -> bool:
    """True when ``person_id`` holds the owner role now and no other person does.

    Before the cut-over the owner role could issue a key or an address on any App, so only the sole current holder can
    stand behind the owner's own binding. A service account with the owner role is the owner's control-plane key and does
    not count. A revoked grant does not count either: ``keep_administrators`` names or counts its holder instead.
    """
    holders = {row[0] for row in conn.execute(
        "SELECT DISTINCT subject_id FROM admin_role_assignments "
        "WHERE role = 'owner' AND subject_kind = 'user' AND revoked_at IS NULL")}
    return holders == {person_id} and conn.execute(
        "SELECT 1 FROM admin_role_assignments WHERE role = 'owner' AND subject_kind = 'user' AND subject_id = ? "
        "AND scope_app_id IS NULL AND revoked_at IS NULL", (person_id,),
    ).fetchone() is not None


def _accountable_person_changed(conn: sqlite3.Connection, app_id: str, person_id: str) -> bool:
    """True when an audit event shows this App's accountable person changing away from ``person_id``.

    An event on the App counts when its metadata names another ``owner_user_id``. The schema-7 migration writes one
    report that names each App whose accountable person it rewrote.
    """
    for (metadata,) in conn.execute(
        "SELECT metadata_json FROM audit_events WHERE target_kind = 'app' AND target_id = ?", (app_id,),
    ).fetchall():
        owner = json.loads(metadata or "{}").get("owner_user_id")
        if owner is not None and owner != person_id:
            return True
    for (metadata,) in conn.execute(
        "SELECT metadata_json FROM audit_events WHERE target_kind = 'admin_db' AND target_id = 'schema-7' "
        "AND action = 'access_plans.migrate'",
    ).fetchall():
        apps = json.loads(metadata or "{}").get("apps", [])
        if any(entry.get("id") == app_id and entry.get("accountable") for entry in apps):
            return True
    return False


def keep_administrators(conn: sqlite3.Connection, *, person_id: str) -> dict[str, Any]:
    """Who held the admin, superadmin or owner role at any time, other than ``person_id``, for the owner to confirm.

    Each could have issued a key or an address on any App before the cut-over, so the owner confirms them before keeping
    an unproven binding. ``people`` holds each person's display name, sorted. A person with no display name, or one whose
    name is an email address (as ``owner_display_name`` does), counts in ``unnamed_people``. ``admin_keys`` counts the
    control-plane keys (service accounts) that held the admin or superadmin role, one each, and names none of them. A
    service account that held only the owner role is the owner's control-plane key and is not counted.
    """
    people: list[str] = []
    unnamed_people = 0
    admin_keys = 0
    for kind, subject_id in conn.execute(
        "SELECT subject_kind, subject_id FROM admin_role_assignments "
        "WHERE role IN ('owner', 'admin', 'superadmin') AND (subject_kind = 'user' OR role <> 'owner') "
        "AND NOT (subject_kind = 'user' AND subject_id = ?) GROUP BY subject_kind, subject_id", (person_id,),
    ).fetchall():
        if kind != "user":
            admin_keys += 1
            continue
        row = conn.execute("SELECT display_name FROM users WHERE id = ?", (subject_id,)).fetchone()
        name = ((row[0] or "").strip() if row else "")
        if name and "@" not in name:
            people.append(name)
        else:
            unnamed_people += 1
    return {"people": sorted(people, key=str.casefold), "unnamed_people": unnamed_people, "admin_keys": admin_keys}


def _no_administrators() -> dict[str, Any]:
    return {"people": [], "unnamed_people": 0, "admin_keys": 0}


def administrators_to_confirm(administrators: Mapping[str, Any]) -> bool:
    """True when the owner has someone to confirm before keeping an unproven binding."""
    return bool(administrators["people"] or administrators["unnamed_people"] or administrators["admin_keys"])


def administrators_sentence(administrators: Mapping[str, Any]) -> str:
    """The administrators on record, in one line the owner reads.

    Each person is named. The people with no name and the administrator keys follow as counts, and an empty part is left
    out: "Helper Agent, 1 person with no name, and 23 administrator keys". The gateway and the web render it the same way.
    """
    items = list(administrators["people"])
    unnamed = administrators["unnamed_people"]
    if unnamed:
        items.append(f"{unnamed} {'person' if unnamed == 1 else 'people'} with no name")
    keys = administrators["admin_keys"]
    if keys:
        items.append(f"{keys} administrator {'key' if keys == 1 else 'keys'}")
    if len(items) <= 2:
        return " and ".join(items)
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def binding_cutover_remedy(conn: sqlite3.Connection, *, kind: str, binding: Mapping[str, Any],
                           app_id: str, person_id: str) -> dict[str, Any]:
    """The remedy for one App key (``kind="key"``) or trusted address (``kind="address"``) through the ownership cut-over.

    Returns ``{"remedy": "keep" | "replace" | "readd", "administrators": {...}}``. The remedy is ``keep`` when the binding
    already names ``person_id`` as its creator, or can be kept now. Otherwise a key is ``replace`` and an address is
    ``readd``. ``administrators`` (see ``keep_administrators``) is empty unless keeping an unproven binding needs the
    owner's confirmation.
    The keep route, the cut-over preview, and the snapshot and address lists (through ``cutover_for_bindings``) all ask
    this one function.
    ``binding`` needs ``id`` and ``created_by``.
    """
    owner = conn.execute("SELECT owner_user_id FROM apps WHERE id = ?", (app_id,)).fetchone()
    answers = (owner is not None and owner[0] == person_id
               and conn.execute("SELECT 1 FROM session_apps WHERE app_id = ?", (app_id,)).fetchone() is None)
    if answers and binding["created_by"] == person_id:
        return {"remedy": KEEP, "administrators": _no_administrators()}
    creations = _key_creations(conn, binding["id"]) if kind == "key" else _address_creations(conn, app_id, binding["id"])
    # The amended keep rule (D55): the recorded creator is unknown or the person, every audit event that made the
    # binding names the person, the person is the sole current owner, and the App never answered to anyone else.
    proven = (
        answers and binding["created_by"] in (None, "", person_id)
        and all(actor_kind == "user" and actor == person_id for actor_kind, actor in creations)
        and _sole_current_owner(conn, person_id) and not _accountable_person_changed(conn, app_id, person_id)
    )
    if not proven:
        return {"remedy": REPLACE if kind == "key" else READD, "administrators": _no_administrators()}
    return {"remedy": KEEP, "administrators": keep_administrators(conn, person_id=person_id)}


def _keep_decision(remedy: Mapping[str, Any], *, confirmed: bool) -> None:
    """Refuse a keep that the remedy does not allow, or that needs the owner's confirmation first."""
    if remedy["remedy"] != KEEP:
        raise KeepNotProvable("this binding cannot be kept")
    if administrators_to_confirm(remedy["administrators"]) and not confirmed:
        raise KeepNeedsConfirmation(remedy["administrators"])


def _key_creations(conn: sqlite3.Connection, cred_id: str) -> list[tuple[str, str | None]]:
    """The (actor kind, actor id) of every audit event that created this key."""
    return [(row[0], row[1]) for row in conn.execute(
        "SELECT actor_kind, actor_id FROM audit_events WHERE target_id = ? "
        "AND target_kind IN ('credential', 'account_link') AND action IN ('credential.create', 'credential.self_create')",
        (cred_id,),
    ).fetchall()]


def _address_creations(conn: sqlite3.Connection, app_id: str, entry_id: str) -> list[tuple[str, str | None]]:
    """The (actor kind, actor id) of every audit event that added this trusted address."""
    creations = []
    for kind, actor, metadata in conn.execute(
        "SELECT actor_kind, actor_id, metadata_json FROM audit_events "
        "WHERE action = 'app.trusted_address.add' AND target_kind = 'app' AND target_id = ?", (app_id,),
    ).fetchall():
        if json.loads(metadata or "{}").get("entry_id") == entry_id:
            creations.append((kind, actor))
    return creations


def cutover_for_bindings(
    person_id: str | None, *, keys: Iterable[Mapping[str, Any]] = (),
    addresses: Iterable[Mapping[str, Any]] = (), path: Path = DB_PATH,
) -> dict[str, dict[str, Any]]:
    """The remedy each binding the App-binding cut-over would remove has, for the person it is shown to.

    The cut-over keeps a key or address only when its recorded creator is the App's person (the preview in
    gateway/app_binding_preview.py). Every other binding is removed, so each one gets the remedy that
    ``binding_cutover_remedy`` names: ``keep`` (with the ``administrators`` to confirm, if any), ``replace`` for a key,
    or ``readd`` for an address. A binding whose stored creator is another person also gets ``made_by_name``.
    Bindings the person already holds are not in the result. None means no one can keep anything, so the result is
    empty.

    ``keys`` and ``addresses`` are rows with ``id``, ``app_id`` and ``created_by``.
    """
    if not person_id:
        return {}
    out: dict[str, dict[str, Any]] = {}
    creators: dict[str, str | None] = {}
    with _conn(path) as conn:
        for kind, rows in (("key", keys), ("address", addresses)):
            for binding in rows:
                if binding["created_by"] == person_id:
                    continue
                remedy = binding_cutover_remedy(
                    conn, kind=kind, binding=binding, app_id=binding["app_id"], person_id=person_id,
                )
                out[binding["id"]] = {"cutover": remedy["remedy"], "administrators": remedy["administrators"]}
                creators[binding["id"]] = binding["created_by"]
    # Names are read after the connection above is closed, one lookup per creator.
    labels: dict[str, str] = {}
    for binding_id, creator in creators.items():
        if creator:
            if creator not in labels:
                labels[creator] = person_label(get_user(creator, path=path) or {})
            out[binding_id]["made_by_name"] = labels[creator]
    return out


def adopt_app_credential(
    cred_id: str, *, app_id: str, person_id: str, confirmed_administrators: bool = False,
    session: session_guard.BrowserSession | None = None, now: int | None = None, path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Make ``person_id`` the creator of a live key on ``app_id`` (owner visibility §3.5: keeping an unproven key).

    Only a key nobody else could have made is kept (``KeepNotProvable`` otherwise). When administrators on record could
    also have made it, the keep needs ``confirmed_administrators`` (``KeepNeedsConfirmation`` otherwise), and the audit
    event names them. The sign-in is checked and the audit row is written in the same transaction as the change, so a
    sign-out that lands first changes nothing. A key that already names the person is returned as it is and writes
    nothing. None when no live App key with that id is on the App.
    """
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        row = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND subject_kind = 'app' AND revoked_at IS NULL "
            "AND COALESCE(NULLIF(app_id, ''), subject_id) = ?", (cred_id, app_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        if row["created_by"] == person_id:
            conn.rollback()
            return _credential_row_to_dict(row)
        remedy = binding_cutover_remedy(conn, kind="key", binding=row, app_id=app_id, person_id=person_id)
        try:
            _keep_decision(remedy, confirmed=confirmed_administrators)
        except (KeepNotProvable, KeepNeedsConfirmation):
            conn.rollback()
            raise
        conn.execute("UPDATE credentials SET created_by = ? WHERE id = ?", (person_id, cred_id))
        _record_audit_in_transaction(
            conn, "credential.adopt", actor_kind="user", actor_id=person_id, actor_label=None,
            target_kind="credential", target_id=cred_id,
            metadata={"app_id": app_id, "prefix": row["prefix"], "previous_created_by": row["created_by"],
                      "confirmed_administrators": remedy["administrators"]},
            now=ts,
        )
        conn.commit()
        row = conn.execute("SELECT * FROM credentials WHERE id = ?", (cred_id,)).fetchone()
    return _credential_row_to_dict(row)


def adopt_trusted_address(
    app_id: str, entry_id: str, *, person_id: str, confirmed_administrators: bool = False,
    session: session_guard.BrowserSession | None = None, now: int | None = None, path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Make ``person_id`` the creator of one trusted address on ``app_id`` (owner visibility §3.5).

    Same rules as ``adopt_app_credential``: only an address nobody else could have added is kept (``KeepNotProvable``),
    an address that administrators on record could have added needs their confirmation (``KeepNeedsConfirmation``),
    one transaction with the audit row, nothing written when the address already names the person, None when the App
    has no such address.
    """
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        row = conn.execute(
            "SELECT * FROM app_trusted_addresses WHERE id = ? AND app_id = ?", (entry_id, app_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        if row["created_by"] == person_id:
            conn.rollback()
            return _row_to_dict(row)
        remedy = binding_cutover_remedy(conn, kind="address", binding=row, app_id=app_id, person_id=person_id)
        try:
            _keep_decision(remedy, confirmed=confirmed_administrators)
        except (KeepNotProvable, KeepNeedsConfirmation):
            conn.rollback()
            raise
        conn.execute("UPDATE app_trusted_addresses SET created_by = ? WHERE id = ?", (person_id, entry_id))
        _record_audit_in_transaction(
            conn, "app.trusted_address.adopt", actor_kind="user", actor_id=person_id, actor_label=None,
            target_kind="app", target_id=app_id,
            metadata={"address": row["address"], "entry_id": entry_id, "previous_created_by": row["created_by"],
                      "confirmed_administrators": remedy["administrators"]},
            now=ts,
        )
        conn.commit()
        row = conn.execute("SELECT * FROM app_trusted_addresses WHERE id = ?", (entry_id,)).fetchone()
    return _row_to_dict(row)


def replace_app_credential(
    cred_id: str, *, app_id: str, person_id: str, hash: str, prefix: str, display_name: str | None,
    session: session_guard.BrowserSession | None = None, now: int | None = None, path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Issue a new App key for ``person_id`` on ``app_id`` and revoke ``cred_id``, in one transaction.

    The new key is made the way a key from the Apps page is made: the person is its creator, the App's plan
    applies unchanged, and it has no expiry. The sign-in is checked first, and the insert, the revoke and the
    audit row share one transaction, so a failure leaves the old key live and no new key behind. None when no
    live App key with that id is on the App (owner visibility §3.5).
    """
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        old = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND subject_kind = 'app' AND revoked_at IS NULL "
            "AND COALESCE(NULLIF(app_id, ''), subject_id) = ?", (cred_id, app_id),
        ).fetchone()
        if old is None:
            conn.rollback()
            return None
        record = _insert_credential_in(
            conn, subject_kind="app", subject_id=app_id, app_id=app_id, hash=hash, prefix=prefix,
            display_name=display_name, scopes=None, created_by=person_id, expires_at=None, session_id=None, ts=ts,
        )
        revoke_credential_in(conn, cred_id, now=ts)
        _record_audit_in_transaction(
            conn, "credential.replace", actor_kind="user", actor_id=person_id, actor_label=None,
            target_kind="credential", target_id=cred_id,
            metadata={"app_id": app_id, "prefix": old["prefix"], "replaced_by": record["id"], "new_prefix": prefix},
            now=ts,
        )
        conn.commit()
    return record


def enable_app(
    app_id: str, *, path: Path = DB_PATH
) -> dict[str, Any] | None:
    """Clear the disabled_at flag on an App. Idempotent; returns the current row when found."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM apps WHERE id = ?", (app_id,)
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE apps SET disabled_at = NULL WHERE id = ?",
            (app_id,),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM apps WHERE id = ?", (app_id,)
        ).fetchone()
    return _row_to_dict(row)


def list_apps(*, path: Path = DB_PATH) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT apps.*, (SELECT program FROM app_signed_names n WHERE n.app_id = apps.id) AS names_people "
            "FROM apps ORDER BY created_at ASC").fetchall()
    return [_row_to_dict(r) for r in rows]  # type: ignore[misc]


def list_apps_for_user(
    user_id: str, *, path: Path = DB_PATH
) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT apps.*, (SELECT program FROM app_signed_names n WHERE n.app_id = apps.id) AS names_people "
            "FROM apps WHERE owner_user_id = ? ORDER BY created_at ASC",
            (user_id,),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]  # type: ignore[misc]


# ---------------------------------------------------------------------------
# credentials
# ---------------------------------------------------------------------------


def create_credential_hash(
    *,
    subject_kind: str,
    subject_id: str,
    hash: str,
    prefix: str,
    app_id: str | None = None,
    display_name: str | None = None,
    scopes: Iterable[str] | None = None,
    created_by: str | None = None,
    expires_at: int | None = None,
    session_id: str | None = None,
    session_timing: Mapping[str, float | None] | None = None,
    session: session_guard.BrowserSession | None = None,
    key: SetupKey | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Persist a credential hash.

    ``session`` is the browser sign-in that started this write, ``None`` when none did (the CLI, an
    admin key, a test). Production callers pass it by name every time; the default exists for tests, and
    ``tests/test_credential_writers_check_the_session.py`` fails when a production call omits it.
    It is checked inside the write transaction, before the insert, so a sign-out that commits first
    raises ``SessionEnded`` and one that commits after finds the new key to revoke
    (``gateway/session_guard.py``). ``session_id`` is a different thing: the sign-in the key is
    bound to, so that signing out revokes it. ``key`` is the setup key that started the write, checked in the
    same place: it adds a key only to an App it made.

    Subject invariants:

    * ``subject_kind == "app"`` is a data-plane credential. ``app_id`` must
      match ``subject_id`` (the app is its own subject).
    * ``subject_kind in {"user", "service_account"}`` is a control-plane /
      admin credential. ``app_id`` must be unset — admin keys are not scoped
      to a single app at credential level (use role assignments for that).
    """
    if subject_kind not in SUBJECT_KINDS:
        raise ValueError(
            f"subject_kind must be one of {SUBJECT_KINDS}, got {subject_kind!r}"
        )
    if not subject_id:
        raise ValueError("subject_id is required")
    if not hash or not prefix:
        raise ValueError("hash and prefix are required")

    if subject_kind in _DATA_PLANE_SUBJECTS:
        if app_id is None:
            app_id = subject_id
        elif app_id != subject_id:
            raise ValueError(
                "data-plane credentials must have app_id == subject_id"
            )
    else:  # control plane
        if app_id is not None:
            raise ValueError(
                "admin credentials must not be bound to an app_id; "
                "use role assignments to scope admin access to an app"
            )

    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        session_guard.begin_write(conn, session)
        if key is not None:
            conn.execute("BEGIN IMMEDIATE")
            management_keys.require_live(conn, key)
            management_keys.require_app(conn, key, subject_id)
        record = _insert_credential_in(
            conn, subject_kind=subject_kind, subject_id=subject_id, app_id=app_id, hash=hash, prefix=prefix,
            display_name=display_name, scopes=scopes, created_by=created_by, expires_at=expires_at,
            session_id=session_id, ts=ts)
        if session_id and session_timing is not None:
            # Keep the minting cookie's lifetime facts for cookie-free Try requests.
            timing_json = json.dumps(dict(session_timing), separators=(",", ":"))
            conn.execute("UPDATE credentials SET session_timing_json=? WHERE id=?", (timing_json, record["id"]))
            record["session_timing_json"] = timing_json
        conn.commit()
    return record


def _insert_credential_in(
    conn: sqlite3.Connection, *, subject_kind: str, subject_id: str, app_id: str | None, hash: str, prefix: str,
    display_name: str | None, scopes: Iterable[str] | None, created_by: str | None, expires_at: int | None,
    session_id: str | None, ts: int,
) -> dict[str, Any]:
    """Insert one credential row inside the caller's open transaction and return it. The caller commits."""
    cred_id = _gen_id("cred")
    scopes_json = (
        json.dumps(sorted({s for s in scopes if s})) if scopes else None
    )
    if subject_kind in _DATA_PLANE_SUBJECTS and conn.execute(
        "SELECT 1 FROM session_apps WHERE app_id = ?", (app_id,)
    ).fetchone():
        raise ValueError("this App is a person's signed-in App and cannot hold API keys")
    conn.execute(
        "INSERT INTO credentials(id, subject_kind, subject_id, app_id, "
        "hash, prefix, display_name, scopes_json, "
        "created_at, created_by, expires_at, session_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cred_id,
            subject_kind,
            subject_id,
            app_id,
            hash,
            prefix,
            display_name,
            scopes_json,
            ts,
            created_by,
            expires_at,
            session_id,
        ),
    )
    row = conn.execute("SELECT * FROM credentials WHERE id = ?", (cred_id,)).fetchone()
    return _credential_row_to_dict(row)


def revoke_credential(
    cred_id: str, *, now: int | None = None, key: SetupKey | None = None, path: Path = DB_PATH
) -> bool:
    """Mark a credential revoked. Idempotent; returns True if state changed. A setup key (``key``) revokes only the
    keys of the Apps it made."""
    with _conn(path) as conn:
        if key is not None:
            conn.execute("BEGIN IMMEDIATE")
            management_keys.require_live(conn, key)
            management_keys.require_app_key(conn, key, cred_id)
        changed = revoke_credential_in(conn, cred_id, now=now)
        conn.commit()
        return changed


def revoke_credential_in(conn: sqlite3.Connection, cred_id: str, *, now: int | None = None) -> bool:
    """``revoke_credential`` inside a transaction the caller owns and commits."""
    ts = _now() if now is None else int(now)
    cur = conn.execute(
        "UPDATE credentials SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
        (ts, cred_id),
    )
    return cur.rowcount > 0


def set_app_credential_privacy_permission(
    cred_id: str,
    *,
    person_id: str,
    enabled: bool,
    session: session_guard.BrowserSession,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Change one live App key's request-history reach for its accountable person.

    Ownership, liveness, the browser session and the update are checked in one
    transaction. A caller cannot turn an owner role into authority over another
    person's key.
    """
    if session is None:
        raise ValueError("a signed-in browser session is required")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session, now=ts)
        row = conn.execute(
            "SELECT c.id, COALESCE(NULLIF(c.app_id, ''), c.subject_id) AS app_id "
            "FROM credentials c JOIN apps a ON a.id = COALESCE(NULLIF(c.app_id, ''), c.subject_id) "
            "WHERE c.id = ? AND c.subject_kind = 'app' AND c.revoked_at IS NULL "
            "AND (c.expires_at IS NULL OR c.expires_at > ?) AND a.owner_user_id = ? AND a.disabled_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM session_apps s WHERE s.app_id = a.id)",
            (cred_id, ts, person_id),
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE credentials SET privacy_permission = ? WHERE id = ?",
                     (int(enabled), cred_id))
        _record_audit_in_transaction(
            conn, "credential.privacy_permission", actor_kind="user", actor_id=person_id, actor_label=None,
            target_kind="credential", target_id=cred_id,
            metadata={"app_id": row["app_id"], "enabled": bool(enabled)}, now=ts,
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM credentials WHERE id = ?", (cred_id,)).fetchone()
    return _credential_row_to_dict(updated)


def set_person_credential_expiry(
    cred_id: str, *, person_id: str, expires_at: int | None, session: session_guard.BrowserSession,
    now: int | None = None, path: Path = DB_PATH,
) -> dict[str, Any] | None:
    """Move the end of one live key that acts as ``person_id``; ``expires_at`` None is no end. The key, its hash and its
    access stay as they are. None when the person has no such live key. The sign-in, the ownership, the change and its
    audit entry are one transaction."""
    if session is None:
        raise ValueError("a signed-in browser session is required")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session, now=ts)
        before = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND subject_kind = 'user' AND subject_id = ? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?)", (cred_id, person_id, ts)).fetchone()
        if before is None:
            return None
        conn.execute("UPDATE credentials SET expires_at = ? WHERE id = ?", (expires_at, cred_id))
        _record_audit_in_transaction(
            conn, "credential.management_key.expiry", actor_kind="user", actor_id=person_id, actor_label=None,
            target_kind="credential", target_id=cred_id,
            metadata={"prefix": before["prefix"], "expires_at_before": before["expires_at"], "expires_at": expires_at}, now=ts,
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM credentials WHERE id = ?", (cred_id,)).fetchone()
    return _credential_row_to_dict(updated)


def rename_app_credential(
    cred_id: str,
    display_name: str,
    *,
    app_id: str | None = None,
    owner_user_id: str | None = None,
    now: int | None = None,
    session: session_guard.BrowserSession | None = None,
    audit: Mapping[str, Any] | None = None,
    path: Path = DB_PATH,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Give an active App key a new label: ``(before, after)``, or ``None`` when there is no such key.
    ``before`` is the row as this transaction read it. ``audit`` is written in the same transaction (see ``update_app``).

    Only the label changes; the key, its hash and its App stay as they are, so this makes no credential and
    needs no step-up. ``display_name`` is already cleaned (``clean_name``); a label another active key of the
    same App has raises ``NameRejected``. ``app_id`` and ``owner_user_id`` narrow the match to one App and one
    accountable person. ``session`` is the browser sign-in that asked, checked in this transaction.
    """
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        _register_name_key(conn)
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        row = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND subject_kind = 'app' AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?)", (cred_id, ts),
        ).fetchone()
        if row is None:
            return None
        key_app = str(row["app_id"] or row["subject_id"] or "")
        app = conn.execute("SELECT owner_user_id FROM apps WHERE id = ?", (key_app,)).fetchone()
        if app is None or (app_id is not None and key_app != app_id) or (
                owner_user_id is not None and app["owner_user_id"] != owner_user_id):
            return None
        if display_name != row["display_name"] and conn.execute(
            "SELECT 1 FROM credentials WHERE subject_kind = 'app' AND COALESCE(NULLIF(app_id, ''), subject_id) = ? "
            "AND id <> ? AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?) "
            "AND name_key(display_name) = ?", (key_app, cred_id, ts, name_key(display_name)),
        ).fetchone():
            raise NameRejected(
                "key_label_taken", "Another key on this app already has that name. Choose a different name.", status_code=409)
        conn.execute("UPDATE credentials SET display_name = ? WHERE id = ?", (display_name, cred_id))
        if audit is not None:
            _audit_in_write(conn, audit, target_kind="credential", target_id=cred_id, metadata={
                "app_id": key_app, "prefix": row["prefix"], "name": display_name, "previous_name": row["display_name"]})
        conn.commit()
        after = conn.execute("SELECT * FROM credentials WHERE id = ?", (cred_id,)).fetchone()
    return _credential_row_to_dict(row), _credential_row_to_dict(after)


def revoke_older_session_credentials(
    app_id: str, session_id: str, *, keep: int, now: int | None = None, path: Path = DB_PATH
) -> int:
    """Revoke an App's keys bound to one sign-in, except the newest ``keep``.

    Insertion order (rowid) breaks ties between keys made in the same second.
    """
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        cur = conn.execute(
            "UPDATE credentials SET revoked_at = ? WHERE id IN ("
            "SELECT id FROM credentials WHERE app_id = ? AND session_id = ? "
            "AND revoked_at IS NULL ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
            (ts, app_id, session_id, keep),
        )
        conn.commit()
        return cur.rowcount


# Coarsen ``last_used_at`` writes: this fires on the data-plane auth hot path
# (every authenticated request), so we only persist a new timestamp when the
# stored one is missing or older than this many seconds. The portal shows a
# relative "used N ago", which doesn't need second-level precision, and this
# keeps the write rate to at most one UPDATE per key per minute under load.
TOUCH_LAST_USED_INTERVAL_SECONDS = 60
# (database, credential) -> when this process last asked to record a use. An UPDATE that
# matches no row still takes the database write lock, and every request paid for it, so
# a key already recorded inside the interval does not reach the database at all.
_LAST_TOUCH: dict[tuple[str, str], int] = {}
_LAST_TOUCH_MAX = 4096


def touch_credential_last_used(
    cred_id: str,
    *,
    now: int | None = None,
    min_interval: int = TOUCH_LAST_USED_INTERVAL_SECONDS,
    path: Path = DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> bool:
    """Record that a credential was just used (debounced).

    Updates ``last_used_at`` only when it is null or older than ``min_interval``
    seconds, so a busy key doesn't issue a write on every request. Returns True
    when a row was actually updated. Best-effort: callers on the auth hot path
    should not fail a request if this raises.
    """
    ts = _now() if now is None else int(now)
    cutoff = ts - max(0, int(min_interval))
    key = (str(path), cred_id)
    if _LAST_TOUCH.get(key, 0) > cutoff:
        return False
    with _conn(path) if connection is None else nullcontext(connection) as conn:
        cur = conn.execute(
            "UPDATE credentials SET last_used_at = ? "
            "WHERE id = ? AND (last_used_at IS NULL OR last_used_at <= ?)",
            (ts, cred_id, cutoff),
        )
        conn.commit()
        if len(_LAST_TOUCH) >= _LAST_TOUCH_MAX:
            _LAST_TOUCH.clear()
        _LAST_TOUCH[key] = ts
        return cur.rowcount > 0


def get_credential(
    cred_id: str, *, path: Path = DB_PATH
) -> dict[str, Any] | None:
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM credentials WHERE id = ?", (cred_id,)
        ).fetchone()
    return _credential_row_to_dict(row) if row else None


def person_app_credential(
    cred_id: str, person_id: str, *, path: Path = DB_PATH,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The live App key ``person_id`` answers for, and its App, in one ownership-scoped query (owner visibility §3.5).

    The key's App is the one ``app_id`` names, or ``subject_id`` for a key that predates ``app_id``, as the session-App
    trigger reads it. Only a key on an App the person owns counts, and a session App never does. A revoked key, a
    control-plane key, another person's key, a key on a session App and a key whose App is gone all give None, so
    the caller answers every one of them the same way.
    """
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT credentials.*, apps.id AS app__id, apps.kind AS app__kind, apps.name AS app__name, "
            "apps.owner_user_id AS app__owner_user_id, apps.access_plan AS app__access_plan, "
            "apps.created_at AS app__created_at, apps.disabled_at AS app__disabled_at "
            "FROM credentials JOIN apps ON apps.id = COALESCE(credentials.app_id, credentials.subject_id) "
            "WHERE credentials.id = ? AND credentials.subject_kind = 'app' AND credentials.revoked_at IS NULL "
            "AND apps.owner_user_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM session_apps WHERE session_apps.app_id = apps.id)",
            (cred_id, person_id),
        ).fetchone()
    if row is None:
        return None
    credential = _credential_row_to_dict(row)
    app_keys = [key for key in credential if key.startswith("app__")]
    app = {key.removeprefix("app__"): credential.pop(key) for key in app_keys}
    return credential, app


def find_credential_by_hash(
    hash: str, *, path: Path = DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Look up a credential by stored hash. Caller hashes the secret first."""
    with _conn(path) if connection is None else nullcontext(connection) as conn:
        row = conn.execute(
            "SELECT * FROM credentials WHERE hash = ?", (hash,)
        ).fetchone()
    return _credential_row_to_dict(row) if row else None


def find_runtime_credential_by_hash(
    hash: str, *, path: Path = DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Look up a credential and, in the same query, whether its App is a
    session App (``on_session_app``)."""
    with _conn(path) if connection is None else nullcontext(connection) as conn:
        row = conn.execute(
            "SELECT credentials.*, EXISTS(SELECT 1 FROM session_apps WHERE session_apps.app_id = "
            "COALESCE(NULLIF(credentials.app_id, ''), credentials.subject_id)) AS on_session_app "
            "FROM credentials WHERE hash = ?", (hash,)
        ).fetchone()
    if row is None:
        return None
    credential = _credential_row_to_dict(row)
    credential["on_session_app"] = bool(credential["on_session_app"])
    return credential


# One statement is one snapshot (design §2.13 a): the credential or session
# App, the App, its accountable person's account state and both plans.
_RUNTIME_ACCESS_SELECT = """
SELECT a.id AS app_id, a.name AS app_name, a.kind AS app_kind, a.owner_user_id,
       a.disabled_at AS app_disabled_at, a.access_plan,
       u.id AS person_row, u.issuer AS person_issuer,
       acc.user_id AS access_row, acc.disabled_at AS person_disabled_at,
       acc.removed_at AS person_removed_at, acc.plan_id AS person_plan_id,
       EXISTS(SELECT 1 FROM account_signin_refusals r WHERE r.user_id = a.owner_user_id) AS person_signin_refused,
       pp.plan_json AS person_plan_json,
       ap.plan_json AS app_plan_json,
       EXISTS(SELECT 1 FROM session_apps s WHERE s.app_id = a.id) AS on_session_app
FROM apps a
LEFT JOIN users u ON u.id = a.owner_user_id
LEFT JOIN account_access acc ON acc.user_id = a.owner_user_id
LEFT JOIN access_plans pp ON pp.id = acc.plan_id
LEFT JOIN access_plans ap ON ap.id = CASE WHEN a.access_plan = 'person' THEN acc.plan_id ELSE a.access_plan END
"""


def runtime_access_row(
    conn: sqlite3.Connection, *, key_hash: str | None = None, app_id: str | None = None,
) -> dict[str, Any] | None:
    """Resolve an App key (by hash) or a session App (by id) in one SELECT.

    For a key the row also carries the credential columns (``cred_*``).
    """
    if key_hash is not None:
        row = conn.execute(
            "SELECT c.id AS cred_id, c.subject_kind AS cred_subject_kind, c.revoked_at AS cred_revoked_at, "
            "c.expires_at AS cred_expires_at, c.created_by AS cred_created_by, "
            "c.session_id AS cred_session_id, c.session_timing_json AS cred_session_timing_json, "
            "c.display_name AS cred_display_name, c.privacy_permission AS cred_privacy_permission, q.* "
            "FROM credentials c "
            f"JOIN ({_RUNTIME_ACCESS_SELECT}) q ON q.app_id = COALESCE(NULLIF(c.app_id, ''), c.subject_id) "
            "WHERE c.hash = ?", (key_hash,),
        ).fetchone()
    elif app_id is not None:
        row = conn.execute(f"SELECT * FROM ({_RUNTIME_ACCESS_SELECT}) WHERE app_id = ?", (app_id,)).fetchone()
    else:
        raise ValueError("key_hash or app_id is required")
    if row is None:
        return None
    data = {k: row[k] for k in row.keys()}
    data["on_session_app"] = bool(data["on_session_app"])
    return data


def runtime_access_row_for_new_session_app(conn: sqlite3.Connection, person_id: str) -> dict[str, Any] | None:
    """The access row a person's session App has, or would have, read without creating the App.

    ``ensure_session_app_for_user`` creates a session App on the person's own plan (``access_plan = 'person'``) and
    never disabled. So its access, and its only denials, are the person's, and this reads only the person's columns
    of ``_RUNTIME_ACCESS_SELECT``. ``app_id`` is empty because the App has no id yet; access decisions do not read it.
    """
    row = conn.execute(
        "SELECT u.id AS person_row, u.issuer AS person_issuer, "
        "acc.user_id AS access_row, acc.disabled_at AS person_disabled_at, "
        "acc.removed_at AS person_removed_at, acc.plan_id AS person_plan_id, "
        "EXISTS(SELECT 1 FROM account_signin_refusals r WHERE r.user_id = u.id) AS person_signin_refused, "
        "pp.plan_json AS person_plan_json "
        "FROM users u "
        "LEFT JOIN account_access acc ON acc.user_id = u.id "
        "LEFT JOIN access_plans pp ON pp.id = acc.plan_id "
        "WHERE u.id = ?",
        (person_id,),
    ).fetchone()
    if row is None:
        return None
    data = {k: row[k] for k in row.keys()}
    data.update({"app_id": "", "app_name": None, "app_kind": "personal", "owner_user_id": person_id,
                 "app_disabled_at": None, "access_plan": PERSON_ASSIGNMENT, "app_plan_json": None,
                 "on_session_app": True})
    return data


def runtime_access_rows(conn: sqlite3.Connection, app_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """``{app_id: row}`` as ``runtime_access_row`` reads it, for many Apps in one query per 500 ids."""
    ids = sorted({str(value) for value in app_ids if value})
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for row in conn.execute(
            f"SELECT * FROM ({_RUNTIME_ACCESS_SELECT}) WHERE app_id IN ({','.join('?' for _ in chunk)})", chunk,
        ).fetchall():
            data = {k: row[k] for k in row.keys()}
            data["on_session_app"] = bool(data["on_session_app"])
            out[str(data["app_id"])] = data
    return out


def list_active_credentials(
    *,
    subject_kind: str | None = None,
    subject_id: str | None = None,
    app_id: str | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> list[dict[str, Any]]:
    """List credentials that are not revoked and not expired.

    Filters are AND-ed. ``now`` is the comparison instant for expiry; defaults
    to current time.
    """
    ts = _now() if now is None else int(now)
    clauses = ["revoked_at IS NULL", "(expires_at IS NULL OR expires_at > ?)"]
    params: list[Any] = [ts]
    if subject_kind is not None:
        clauses.append("subject_kind = ?")
        params.append(subject_kind)
    if subject_id is not None:
        clauses.append("subject_id = ?")
        params.append(subject_id)
    if app_id is not None:
        clauses.append("app_id = ?")
        params.append(app_id)
    where = " AND ".join(clauses)
    with _conn(path) as conn:
        rows = conn.execute(
            f"SELECT * FROM credentials WHERE {where} ORDER BY created_at ASC",
            params,
        ).fetchall()
    return [_credential_row_to_dict(r) for r in rows]


def list_active_credentials_for_apps(
    app_ids: Iterable[str], *, now: int | None = None, path: Path = DB_PATH,
) -> dict[str, list[dict[str, Any]]]:
    """``{app_id: active app credentials}``, as ``list_active_credentials`` returns them per app."""
    ids = sorted({str(value) for value in app_ids if value})
    ts = _now() if now is None else int(now)
    out: dict[str, list[dict[str, Any]]] = {}
    with _conn(path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            rows = conn.execute(
                "SELECT * FROM credentials WHERE subject_kind = 'app' AND revoked_at IS NULL "
                f"AND (expires_at IS NULL OR expires_at > ?) AND app_id IN ({','.join('?' for _ in chunk)}) "
                "ORDER BY created_at ASC", [ts, *chunk]).fetchall()
            for row in rows:
                out.setdefault(row["app_id"], []).append(_credential_row_to_dict(row))
    return out


def list_credentials(*, path: Path = DB_PATH) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT * FROM credentials ORDER BY created_at ASC"
        ).fetchall()
    return [_credential_row_to_dict(r) for r in rows]


def _credential_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = {k: row[k] for k in row.keys()}
    scopes = data.pop("scopes_json", None)
    if scopes:
        try:
            data["scopes"] = json.loads(scopes)
        except json.JSONDecodeError:
            data["scopes"] = []
    else:
        data["scopes"] = []
    if "privacy_permission" in data:
        data["privacy_permission"] = bool(data["privacy_permission"])
    return data


# ---------------------------------------------------------------------------
# admin roles
# ---------------------------------------------------------------------------


def assign_admin_role(
    *,
    role: str,
    subject_kind: str,
    subject_id: str,
    scope_app_id: str | None = None,
    granted_by: str | None = None,
    provenance: str = "manual",
    actor: Any = None,
    actor_kind: str = "system",
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Grant an admin role to a user or service account.

    Optional ``scope_app_id`` narrows the role to a single app — e.g.
    "owner-of(app_xyz)" rather than a global role. ``(role, subject, scope)``
    is unique; re-granting the same triple is idempotent and un-revokes if
    needed.
    """
    if subject_kind not in _CONTROL_PLANE_SUBJECTS:
        raise ValueError(
            f"admin roles can only be granted to {sorted(_CONTROL_PLANE_SUBJECTS)}, "
            f"got {subject_kind!r}"
        )
    if not role or not subject_id:
        raise ValueError("role and subject_id are required")
    if provenance not in {"manual", "oidc"}:
        raise ValueError("provenance must be manual or oidc")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        out, changed = _assign_admin_role_in(
            conn, role=role, subject_kind=subject_kind, subject_id=subject_id, scope_app_id=scope_app_id,
            granted_by=granted_by, provenance=provenance, actor=actor, actor_kind=actor_kind, ts=ts)
        if changed:
            conn.commit()
    return out


def _assign_admin_role_in(
    conn: sqlite3.Connection, *, role: str, subject_kind: str, subject_id: str, scope_app_id: str | None,
    granted_by: str | None, provenance: str, actor: Any, actor_kind: str, ts: int,
) -> tuple[dict[str, Any], bool]:
    """Grant a role inside the caller's open write transaction. Returns the assignment and whether anything
    changed; the caller commits. A refusal rolls the transaction back before it raises."""
    row = conn.execute(
        "SELECT * FROM admin_role_assignments "
        "WHERE role = ? AND subject_kind = ? AND subject_id = ? "
        "AND COALESCE(scope_app_id, '') = COALESCE(?, '')",
        (role, subject_kind, subject_id, scope_app_id),
    ).fetchone()
    confirmed = ts if provenance == "oidc" else None
    if row is not None:
        if provenance == "oidc" and row["provenance"] == "manual" and row["revoked_at"] is None:
            return _row_to_dict(row), False  # type: ignore[return-value]
        if (subject_kind == "service_account" and row["granted_by"]
                and row["granted_by"] != granted_by):
            # A key's authority belongs to whoever granted it. Re-granting
            # under another name would let a later caller take the key over.
            conn.rollback()
            raise PermissionError("this service account was granted by someone else")
        conn.execute(
            "UPDATE admin_role_assignments SET revoked_at = NULL, "
            "granted_at = ?, granted_by = ?, provenance = ?, last_confirmed_at = ? WHERE id = ?",
            (ts, granted_by, provenance, confirmed, row["id"]),
        )
        assignment_id = row["id"]
    else:
        cur = conn.execute(
            "INSERT INTO admin_role_assignments(role, subject_kind, "
            "subject_id, scope_app_id, granted_at, granted_by, provenance, last_confirmed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (role, subject_kind, subject_id, scope_app_id, ts, granted_by, provenance, confirmed),
        )
        assignment_id = cur.lastrowid
    granted = conn.execute("SELECT * FROM admin_role_assignments WHERE id=?", (assignment_id,)).fetchone()
    _audit_admin_role(conn, "admin_role.grant", granted, ts, actor=actor,
                      actor_kind=actor_kind, actor_id=granted_by)
    return _row_to_dict(granted), True  # type: ignore[return-value]


def create_admin_key_with_role(
    *,
    name: str,
    description: str | None,
    role: str,
    granted_by: str | None,
    actor: Any,
    hash: str,
    prefix: str,
    display_name: str,
    created_by: str | None,
    session: session_guard.BrowserSession | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Make a service account, grant it ``role`` and give it a key, in one transaction.

    The sign-in that asked (``session``, decision D41) is checked in this transaction first: when it has ended,
    nothing is made, no account and no role to take back. ``sqlite3.IntegrityError`` when the name is taken.
    Returns the service account, the assignment and the credential.
    """
    if not name:
        raise ValueError("service account name is required")
    if role not in {"owner", "admin"}:
        raise ValueError("role must be one of: owner, admin")
    ts = _now() if now is None else int(now)
    svc_id = _gen_id("svc")
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        conn.execute(
            "INSERT INTO service_accounts(id, name, description, created_at) VALUES (?, ?, ?, ?)",
            (svc_id, name, description, ts),
        )
        account = _row_to_dict(conn.execute("SELECT * FROM service_accounts WHERE id = ?", (svc_id,)).fetchone())
        assignment, _ = _assign_admin_role_in(
            conn, role=role, subject_kind="service_account", subject_id=svc_id, scope_app_id=None,
            granted_by=granted_by, provenance="manual", actor=actor, actor_kind="system", ts=ts)
        credential = _insert_credential_in(
            conn, subject_kind="service_account", subject_id=svc_id, app_id=None, hash=hash, prefix=prefix,
            display_name=display_name, scopes=None, created_by=created_by, expires_at=None, session_id=None, ts=ts)
        conn.commit()
    return account, assignment, credential  # type: ignore[return-value]


def reconcile_oidc_admin_roles(
    subject_id: str,
    roles: Iterable[str],
    *,
    now: int | None = None,
    path: Path = DB_PATH,
) -> list[dict[str, Any]]:
    """Replace claim-derived global grants while preserving every manual grant."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = reconcile_oidc_admin_roles_in(conn, subject_id, roles, now=now)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return result


def reconcile_oidc_admin_roles_in(
    conn: sqlite3.Connection,
    subject_id: str,
    roles: Iterable[str],
    *,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """``reconcile_oidc_admin_roles`` inside a transaction the caller owns and commits."""
    desired = set(roles)
    if not subject_id or desired - {"owner", "admin", "superadmin"}:
        raise ValueError("valid user and control-plane roles are required")
    ts = _now() if now is None else int(now)
    rows = conn.execute(
        "SELECT * FROM admin_role_assignments "
        "WHERE subject_kind='user' AND subject_id=? AND scope_app_id IS NULL",
        (subject_id,),
    ).fetchall()
    for row in rows:
        if row["provenance"] == "oidc" and row["role"] not in desired and row["revoked_at"] is None:
            conn.execute(
                "UPDATE admin_role_assignments SET revoked_at=? "
                "WHERE id=? AND revoked_at IS NULL", (ts, row["id"]),
            )
            _audit_admin_role(conn, "admin_role.revoke", row, ts,
                              actor_kind="system", actor_id="oidc")
    for role in sorted(desired):
        matching = [row for row in rows if row["role"] == role]
        if any(row["provenance"] == "manual" and row["revoked_at"] is None for row in matching):
            continue
        existing = next((row for row in matching if row["provenance"] == "oidc"), None)
        if existing is not None:
            if existing["revoked_at"] is None:
                # The claim is still true: this sign-in confirms it.
                conn.execute(
                    "UPDATE admin_role_assignments SET last_confirmed_at=? WHERE id=?",
                    (ts, existing["id"]),
                )
                continue
            conn.execute(
                "UPDATE admin_role_assignments SET revoked_at=NULL, granted_at=?, "
                "last_confirmed_at=? WHERE id=?", (ts, ts, existing["id"]),
            )
            assignment_id = existing["id"]
        else:
            cur = conn.execute(
                "INSERT INTO admin_role_assignments(role,subject_kind,subject_id,"
                "scope_app_id,granted_at,granted_by,provenance,last_confirmed_at) "
                "VALUES (?,'user',?,NULL,?,'oidc','oidc',?)", (role, subject_id, ts, ts),
            )
            assignment_id = cur.lastrowid
        granted = conn.execute("SELECT * FROM admin_role_assignments WHERE id=?", (assignment_id,)).fetchone()
        _audit_admin_role(conn, "admin_role.grant", granted, ts,
                          actor_kind="system", actor_id="oidc")
    return [_row_to_dict(row) for row in conn.execute(
        "SELECT * FROM admin_role_assignments WHERE subject_kind='user' "
        "AND subject_id=? AND revoked_at IS NULL", (subject_id,)
    )]  # type: ignore[misc]


def revoke_admin_role(
    assignment_id: int, *, actor: Any = None, actor_kind: str = "system",
    actor_id: str | None = None, now: int | None = None, path: Path = DB_PATH
) -> bool:
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM admin_role_assignments WHERE id=?", (assignment_id,)).fetchone()
        cur = conn.execute(
            "UPDATE admin_role_assignments SET revoked_at = ? "
            "WHERE id = ? AND revoked_at IS NULL",
            (ts, assignment_id),
        )
        if cur.rowcount:
            _audit_admin_role(conn, "admin_role.revoke", row, ts, actor=actor,
                              actor_kind=actor_kind, actor_id=actor_id)
        conn.commit()
        return cur.rowcount > 0


def _audit_admin_role(conn, action, row, now, *, actor=None, actor_kind="system", actor_id=None):
    _record_audit_in_transaction(
        conn, action, actor_kind=actor.actor_kind if actor else actor_kind,
        actor_id=actor.audit_actor_id if actor else actor_id,
        actor_label=actor.actor_label if actor else None,
        target_kind="admin_role_assignment", target_id=str(row["id"]),
        metadata={"role": row["role"], "subject_kind": row["subject_kind"],
                  "subject_id": row["subject_id"], "scope_app_id": row["scope_app_id"],
                  "provenance": "oidc-claim" if row["provenance"] == "oidc" else "manual"},
        now=now,
    )


def list_admin_roles(
    *,
    subject_kind: str | None = None,
    subject_id: str | None = None,
    include_revoked: bool = False,
    path: Path = DB_PATH,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if not include_revoked:
        clauses.append("revoked_at IS NULL")
    if subject_kind is not None:
        clauses.append("subject_kind = ?")
        params.append(subject_kind)
    if subject_id is not None:
        clauses.append("subject_id = ?")
        params.append(subject_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with _conn(path) as conn:
        rows = conn.execute(
            f"SELECT * FROM admin_role_assignments{where} "
            "ORDER BY granted_at ASC",
            params,
        ).fetchall()
    return [_row_to_dict(r) for r in rows]  # type: ignore[misc]


_MAX_GRANT_CHAIN = 8
OPERATOR_GRANTOR = "cli"
# An identity-provider grant lasts as long as the longest session the sign-in
# that confirmed it could open. Callers with a configured session length pass it.


def _cap_role(role: str, held: set[str]) -> str | None:
    """The role a grantor who holds ``held`` can still stand behind, if any."""
    if role in held or "owner" in held:
        return role
    if held & {"admin", "superadmin"}:
        return "admin"  # lowered to what the grantor still holds
    return None


def _held_by_grantor(
    grantor: str, *, oidc_max_age: int, now: int, path: Path, depth: int,
) -> set[str] | None:
    """Roles a grantor holds now. None means no person is behind it (the operator)."""
    if not grantor or grantor == OPERATOR_GRANTOR:
        return None
    if depth >= _MAX_GRANT_CHAIN:
        return set()
    kind, _, ident = grantor.partition(":")
    if not (kind in {"user", "service_account"} and ident):
        # An older grant recorded the bare id.
        ident = grantor
        if get_user(ident, path=path) is not None:
            kind = "user"
        elif get_service_account(ident, path=path) is not None:
            kind = "service_account"
        else:
            return set()
    return set(effective_admin_roles(
        kind, ident, oidc_max_age=oidc_max_age, now=now, path=path, _depth=depth + 1))


def effective_admin_roles(
    subject_kind: str,
    subject_id: str,
    *,
    minted_by: str | None = None,
    oidc_max_age: int | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
    _depth: int = 0,
) -> frozenset[str]:
    """The control-plane roles this subject may use right now.

    A person's roles are their active global grants (an App-scoped grant is not
    a control-plane role, for a person or a key). A grant from the identity provider counts only while
    a sign-in confirmed it within ``oidc_max_age`` seconds, so an administrator
    who is dropped from the group and never signs in again loses it.

    A service account (an admin key) holds its roles only as far as the person,
    or key, that granted them still holds them. ``minted_by`` is the minter
    recorded on the credential being used and caps it the same way. The
    operator's ``cli`` is not capped, and neither is a grant that records no
    grantor (a direct database write). A named grantor that cannot be found
    grants nothing. So an admin key stops working when the administrator who
    minted it loses the role, and an owner key made by someone who is now only
    an administrator works at administrator reach.
    """
    oidc_max_age = sign_in_policy.policy().session_cookie_max_age_seconds if oidc_max_age is None else oidc_max_age
    ts = _now() if now is None else int(now)
    rows = list_admin_roles(subject_kind=subject_kind, subject_id=subject_id, path=path)
    if subject_kind != "service_account":
        return frozenset(
            str(row["role"]) for row in rows
            if row.get("scope_app_id") is None and (
                row.get("provenance") != "oidc"
                or (row.get("last_confirmed_at") is not None
                    and int(row["last_confirmed_at"]) > ts - oidc_max_age))
        )
    kept: set[str] = set()
    for row in rows:
        if row.get("scope_app_id") is not None:
            continue  # a grant for one App is not a control-plane role
        role = str(row["role"])
        held = _held_by_grantor(str(row.get("granted_by") or ""), oidc_max_age=oidc_max_age,
                                now=ts, path=path, depth=_depth)
        capped = role if held is None else _cap_role(role, held)
        if capped is not None and minted_by:
            held = _held_by_grantor(minted_by, oidc_max_age=oidc_max_age, now=ts, path=path, depth=_depth)
            capped = capped if held is None else _cap_role(capped, held)
        if capped is not None:
            kept.add(capped)
    return frozenset(kept)


def effective_user_roles_in(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    now: int | None = None,
    oidc_max_age: int | None = None,
) -> frozenset[str]:
    """The person's current global roles as the caller's transaction sees them."""
    oidc_max_age = sign_in_policy.policy().session_cookie_max_age_seconds if oidc_max_age is None else oidc_max_age
    ts = _now() if now is None else int(now)
    rows = conn.execute(
        "SELECT role, provenance, last_confirmed_at FROM admin_role_assignments "
        "WHERE subject_kind='user' AND subject_id=? AND scope_app_id IS NULL AND revoked_at IS NULL",
        (user_id,),
    ).fetchall()
    return frozenset(
        str(row["role"]) for row in rows
        if row["provenance"] != "oidc"
        or (row["last_confirmed_at"] is not None and int(row["last_confirmed_at"]) > ts - oidc_max_age)
    )


def claim_first_owner(
    user_id: str, *, granted_by: str, now: int | None = None, path: Path = DB_PATH,
) -> bool:
    """Make this person the owner if no owner grant has ever existed.

    The check and the write share one transaction, so two first sign-ins
    cannot both win. A revoked owner grant still counts: an email cannot
    recover ownership that was taken away.
    """
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = claim_first_owner_in(conn, user_id, granted_by=granted_by, now=now)
        if not claimed:
            conn.rollback()
            return False
        conn.commit()
    return True


def claim_first_owner_in(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    granted_by: str,
    now: int | None = None,
) -> bool:
    """Claim first ownership inside the caller's transaction, without committing or rolling it back."""
    ts = _now() if now is None else int(now)
    if conn.execute("SELECT 1 FROM admin_role_assignments WHERE role = 'owner' LIMIT 1").fetchone():
        return False
    cur = conn.execute(
        "INSERT INTO admin_role_assignments(role, subject_kind, subject_id, scope_app_id, "
        "granted_at, granted_by, provenance) VALUES ('owner', 'user', ?, NULL, ?, ?, 'manual')",
        (user_id, ts, granted_by),
    )
    granted = conn.execute("SELECT * FROM admin_role_assignments WHERE id=?", (cur.lastrowid,)).fetchone()
    _audit_admin_role(conn, "admin_role.grant", granted, ts, actor_kind="system", actor_id=granted_by)
    return True


def owner_display_name(*, path: Path = DB_PATH) -> str | None:
    """Display name of the earliest active gateway owner that has a clean one.

    Returns ``None`` when no owner has one. Email addresses are sign-in
    identities, not a published contact, and must never leak through this
    field. Setup stores the local owner's email as its display name, and OIDC
    sign-in falls back to the email when there is no ``name`` claim, so a name
    that equals the user's email or contains ``@`` is skipped.
    """
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT u.display_name AS name, u.email AS email FROM admin_role_assignments r "
            "JOIN users u ON u.id = r.subject_id "
            "WHERE r.role = 'owner' AND r.subject_kind = 'user' "
            "AND r.revoked_at IS NULL AND r.scope_app_id IS NULL "
            "ORDER BY r.granted_at ASC, r.id ASC"
        ).fetchall()
    for row in rows:
        name = str(row["name"] or "").strip()
        email = str(row["email"] or "").strip()
        if not name or "@" in name or (email and name.casefold() == email.casefold()):
            continue
        return name
    return None


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


def record_audit(
    action: str,
    *,
    actor_kind: str | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    target_kind: str | None = None,
    target_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Append an audit event. Append-only; callers never update or delete."""
    if not action:
        raise ValueError("action is required")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        aud_id = _record_audit_in_transaction(
            conn,
            action,
            actor_kind=actor_kind,
            actor_id=actor_id,
            actor_label=actor_label,
            target_kind=target_kind,
            target_id=target_id,
            metadata=metadata,
            now=ts,
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM audit_events WHERE id = ?", (aud_id,)
        ).fetchone()
    return _audit_row_to_dict(row)


class _ActingKey:
    """The management key a request acts by, if any (one per request; see ``acting_key_scope``)."""
    person_id: str | None = None
    label: str | None = None
    credential_id: str | None = None


_ACTING_KEY: contextvars.ContextVar[_ActingKey | None] = contextvars.ContextVar("acting_key", default=None)


@contextmanager
def acting_key_scope():
    """Open a request's scope. The box is shared with the threads the request spawns, so a key accepted
    anywhere in it is seen by every audit row written later in the same request."""
    token = _ACTING_KEY.set(_ActingKey())
    try:
        yield
    finally:
        _ACTING_KEY.reset(token)


class ActingKeyMiddleware:
    """ASGI middleware: open ``acting_key_scope`` for each request, until its whole response is sent."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with acting_key_scope():
            await self.app(scope, receive, send)


def note_acting_key(person_id: str, label: str, credential_id: str) -> None:
    """Record that this request acts as ``person_id`` by a management key (a no-op outside a request scope)."""
    box = _ACTING_KEY.get()
    if box is not None:
        box.person_id, box.label, box.credential_id = person_id, label, credential_id


def _record_audit_in_transaction(
    conn: sqlite3.Connection,
    action: str,
    *,
    actor_kind: str | None,
    actor_id: str | None,
    actor_label: str | None,
    target_kind: str | None,
    target_id: str | None,
    metadata: Mapping[str, Any] | None,
    now: int,
) -> str:
    """Insert one audit fact into a transaction the caller owns."""
    if not action:
        raise ValueError("action is required")
    aud_id = _gen_id("aud")
    box = _ACTING_KEY.get()
    if box is not None and box.credential_id and actor_id == box.person_id:
        # Every audit row a management key writes names the key, the way the admin plane's rows do.
        actor_label = actor_label or box.label
        metadata = {**(metadata or {}), "credential_id": box.credential_id}
    payload = (
        json.dumps(dict(metadata), ensure_ascii=False, sort_keys=True)
        if metadata
        else None
    )
    conn.execute(
        "INSERT INTO audit_events(id, created_at, actor_kind, actor_id, actor_label, "
        "action, target_kind, target_id, metadata_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            aud_id,
            now,
            actor_kind,
            actor_id,
            actor_label.strip()[:256] if isinstance(actor_label, str) else None,
            action,
            target_kind,
            target_id,
            payload,
        ),
    )
    return aud_id


def list_audit(
    *,
    target_kind: str | None = None,
    target_id: str | None = None,
    actor_id: str | None = None,
    actor_ids: tuple[str, ...] | None = None,
    action_prefix: str | None = None,
    exclude_access_audit: bool = False,
    exclude_internal_activity: bool = False,
    exclude_service_account_activity: bool = False,
    before_created_at: int | None = None,
    before_id: str | None = None,
    limit: int = 100,
    path: Path = DB_PATH,
) -> list[dict[str, Any]]:
    """Query audit events with optional filters and keyset cursor pagination.

    Filters:
      target_kind / target_id — exact match (unchanged).
      actor_id               — exact match on actor_id column.
      actor_ids              — any of these actor ids, in one query (an empty tuple matches nothing).
      action_prefix          — matches action LIKE '<prefix>%'; several prefixes are separated by commas.
      before_created_at + before_id — keyset cursor; both must be supplied
        together.  Returns events strictly older than the given position using
        the composite tuple comparison ``(created_at, id) < (before_created_at,
        before_id)`` which is consistent with the ORDER BY created_at DESC,
        id DESC.

    Returns up to *limit* rows sorted newest-first.  To check whether more
    rows exist the caller should request ``limit + 1`` rows and inspect the
    result length.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if target_kind is not None:
        clauses.append("target_kind = ?")
        params.append(target_kind)
    if target_id is not None:
        clauses.append("target_id = ?")
        params.append(target_id)
    if actor_id is not None:
        clauses.append("actor_id = ?")
        params.append(actor_id)
    if actor_ids is not None:
        if not actor_ids:
            return []
        clauses.append(f"actor_id IN ({','.join('?' * len(actor_ids))})")
        params.extend(actor_ids)
    if action_prefix is not None:
        prefixes = [prefix for prefix in action_prefix.split(",") if prefix] or [""]
        clauses.append("(" + " OR ".join(["action LIKE ?"] * len(prefixes)) + ")")
        params.extend(prefix + "%" for prefix in prefixes)
    if exclude_access_audit:
        clauses.append("action NOT IN (?, ?)")
        params.extend(("media.library.everyone", "usage.summary.everyone"))
    if exclude_internal_activity:
        placeholders = ", ".join("?" for _ in INTERNAL_ACTIVITY_ACTIONS)
        clauses.append(f"action NOT IN ({placeholders})")
        params.extend(sorted(INTERNAL_ACTIVITY_ACTIONS))
    if exclude_service_account_activity:
        clauses.append("(actor_kind IS NULL OR actor_kind != ?)")
        params.append("service_account")
    if before_created_at is not None and before_id is not None:
        # Composite keyset: (created_at, id) < (before_created_at, before_id)
        # This is correct for ORDER BY created_at DESC, id DESC because we
        # want rows that are "earlier" in that ordering.
        clauses.append(
            "(created_at < ? OR (created_at = ? AND id < ?))"
        )
        params.extend([int(before_created_at), int(before_created_at), before_id])
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    with _conn(path) as conn:
        rows = conn.execute(
            f"SELECT * FROM audit_events{where} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [_audit_row_to_dict(r) for r in rows]


def count_service_account_audit(*, path: Path = DB_PATH) -> int:
    """Count service-account audit events for the activity summary group."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE actor_kind = ?",
            ("service_account",),
        ).fetchone()
    return int(row[0]) if row else 0


def get_audit_event(event_id: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    """Return one audit event by id, or None when it is not present."""
    if not event_id:
        return None
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM audit_events WHERE id = ?", (event_id,)
        ).fetchone()
    return _audit_row_to_dict(row) if row else None


def _audit_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = {k: row[k] for k in row.keys()}
    raw = data.pop("metadata_json", None)
    if raw:
        try:
            data["metadata"] = json.loads(raw)
        except json.JSONDecodeError:
            data["metadata"] = None
    else:
        data["metadata"] = None
    return data


# ---------------------------------------------------------------------------
# operator settings / runtime overrides
# ---------------------------------------------------------------------------


def put_operator_setting(
    key: str,
    value: Mapping[str, Any],
    *,
    updated_by: str | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Persist one non-secret operator override document by key."""
    setting_key = str(key or "").strip()
    if not setting_key:
        raise ValueError("operator setting key is required")
    if not isinstance(value, Mapping):
        raise ValueError("operator setting value must be a mapping")
    if setting_key == "service_registry":
        raise ValueError(
            "service_registry must be written through the registry transaction primitive"
        )
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            record = put_operator_setting_in(conn, setting_key, value, updated_by=updated_by, now=now)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if str(key).strip() == "session_policy":
        from gateway.session_policy import invalidate_asset_policy
        invalidate_asset_policy()
    return record


def put_operator_setting_in(
    conn: sqlite3.Connection,
    key: str,
    value: Mapping[str, Any],
    *,
    updated_by: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """``put_operator_setting`` inside a transaction the caller owns and commits."""
    if str(key or "").strip() == "service_registry":
        raise ValueError("service_registry must be written through the registry transaction primitive")
    setting_key, value = _canonical_setting(conn, str(key or "").strip(), value)
    ts = _now() if now is None else int(now)
    payload = json.dumps(dict(value), ensure_ascii=False, sort_keys=True)
    if setting_key == retention_contract.SETTING_KEY:
        _freeze_missing_prompt_memory_preferences(conn, _prompt_memory_default(conn), now=ts)
        if value.get("never_keep"):
            _record_prompt_erasure(conn, "*", ts)
    conn.execute(
        "INSERT INTO operator_settings(key, value_json, updated_at, updated_by) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET "
        "value_json = excluded.value_json, "
        "updated_at = excluded.updated_at, "
        "updated_by = excluded.updated_by",
        (setting_key, payload, ts, updated_by),
    )
    _advance_setting_revision(conn, setting_key)
    row = conn.execute(_SETTING_SELECT + " WHERE s.key = ?", (setting_key,)).fetchone()
    return _operator_setting_row_to_dict(row)


def _canonical_setting(
    conn: sqlite3.Connection, key: str, value: Mapping[str, Any],
) -> tuple[str, Mapping[str, Any]]:
    """The setting a write lands on. The prompts group's view (key ``prompt_memory``, the names the settings screens
    use) sets that group's values in the household policy, ``retention``, and leaves the other groups as they are."""
    if key != retention_contract.PROMPTS_VIEW_KEY:
        return key, value
    stored = get_operator_setting_in(conn, retention_contract.SETTING_KEY)
    return retention_contract.SETTING_KEY, retention_contract.apply_prompts_view(
        stored["value"] if stored else None, value,
    )


def operator_setting_revision_in(conn: sqlite3.Connection, key: str) -> str:
    """The revision of one setting as this connection sees it (``"0"`` when never written)."""
    row = conn.execute(
        "SELECT operator_settings_generation FROM operator_settings_generations WHERE setting_key=?", (key,)
    ).fetchone()
    return str(row[0]) if row else "0"


def put_operator_setting_with_audit(
    key: str,
    value: Mapping[str, Any],
    *,
    updated_by: str | None,
    audit_action: str,
    audit_actor_kind: str | None,
    audit_actor_id: str | None,
    audit_actor_label: str | None,
    audit_target_kind: str | None,
    audit_target_id: str | None,
    audit_metadata: Mapping[str, Any] | None = None,
    expected_revision: str | None = None,
    validate_in_transaction: Callable[[sqlite3.Connection], None] | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Commit one ordinary setting and its audit fact in one transaction."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            record = put_operator_setting_with_audit_in(
                conn, key, value, updated_by=updated_by, audit_action=audit_action,
                audit_actor_kind=audit_actor_kind, audit_actor_id=audit_actor_id,
                audit_actor_label=audit_actor_label, audit_target_kind=audit_target_kind,
                audit_target_id=audit_target_id, audit_metadata=audit_metadata,
                expected_revision=expected_revision, validate_in_transaction=validate_in_transaction, now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if str(key).strip() == "session_policy":
        from gateway.session_policy import invalidate_asset_policy
        invalidate_asset_policy()
    return record


def put_operator_setting_with_audit_in(
    conn: sqlite3.Connection,
    key: str,
    value: Mapping[str, Any],
    *,
    updated_by: str | None,
    audit_action: str,
    audit_actor_kind: str | None,
    audit_actor_id: str | None,
    audit_actor_label: str | None,
    audit_target_kind: str | None,
    audit_target_id: str | None,
    audit_metadata: Mapping[str, Any] | None = None,
    expected_revision: str | None = None,
    validate_in_transaction: Callable[[sqlite3.Connection], None] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """``put_operator_setting_with_audit`` inside a transaction the caller owns and commits."""
    setting_key = str(key or "").strip()
    if not setting_key:
        raise ValueError("operator setting key is required")
    if setting_key == "service_registry":
        raise ValueError(
            "service_registry must be written through the registry transaction primitive"
        )
    if not isinstance(value, Mapping):
        raise ValueError("operator setting value must be a mapping")
    ts = _now() if now is None else int(now)
    setting_key, value = _canonical_setting(conn, setting_key, value)
    if expected_revision is not None and expected_revision != operator_setting_revision_in(conn, setting_key):
        raise SettingsConflictError("Settings changed elsewhere; reload to see the latest")
    if validate_in_transaction is not None:
        validate_in_transaction(conn)
    record = put_operator_setting_in(conn, setting_key, value, updated_by=updated_by, now=ts)
    _record_audit_in_transaction(
        conn, audit_action,
        actor_kind=audit_actor_kind,
        actor_id=audit_actor_id,
        actor_label=audit_actor_label,
        target_kind=audit_target_kind,
        target_id=audit_target_id,
        metadata=audit_metadata,
        now=ts,
    )
    return record


class SettingsConflictError(ValueError):
    """An operator setting changed since the client loaded its draft."""


_SETTING_SELECT = (
    "SELECT s.*, COALESCE(g.operator_settings_generation, 0) AS revision "
    "FROM operator_settings s LEFT JOIN operator_settings_generations g ON g.setting_key=s.key"
)


def _advance_setting_revision(conn: sqlite3.Connection, key: str) -> None:
    conn.execute(
        "INSERT INTO operator_settings_generations(setting_key,operator_settings_generation) VALUES(?,1) "
        "ON CONFLICT(setting_key) DO UPDATE SET operator_settings_generation=operator_settings_generation+1",
        (key,),
    )


def operator_setting_revision(record: Mapping[str, Any] | None) -> str:
    return str(record["revision"]) if record else "0"


class OperatorSettingsGenerationConflict(ValueError):
    """A registry document changed after the caller read its ETag."""


def get_service_registry_with_generation(*, path: Path = DB_PATH) -> dict[str, Any] | None:
    """Return the one active registry document, effective (the release records under the owner's data), and its CAS value.

    ``get_service_registry_json_with_generation`` answers the stored owner-data document itself. A stored value that
    does not parse raises ValueError here (a registry PUT answers it 400); a start or a read that must keep serving
    uses ``get_service_registry_json_with_generation`` with ``service_registry._stored_document`` instead.
    """
    from gateway import registry_layers, service_registry

    record = get_service_registry_json_with_generation(path=path)
    if record is None:
        return None
    stored = json.loads(record.pop("value_json"))
    record["value"] = registry_layers.layer(stored, service_registry.release_registry()) if isinstance(stored, dict) else stored
    return record


def service_registry_generation(*, path: Path = DB_PATH) -> int:
    """Read only the registry CAS counter; remote I/O compares it before each hop."""
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT operator_settings_generation FROM operator_settings_generations WHERE setting_key='service_registry'"
        ).fetchone()
    return int(row[0]) if row else 0



def get_service_registry_json_with_generation(*, path: Path = DB_PATH) -> dict[str, Any] | None:
    """Read the encoded document and generation together, without parsing JSON."""
    # One statement, so the document and its CAS generation come from the same
    # snapshot. Two SELECTs could straddle a concurrent commit and pair stale
    # JSON with the new generation, letting a later CAS write overwrite it.
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT s.value_json, s.updated_at, s.updated_by, g.operator_settings_generation "
            "FROM operator_settings AS s "
            "LEFT JOIN operator_settings_generations AS g ON g.setting_key = s.key "
            "WHERE s.key = 'service_registry'"
        ).fetchone()
    if row is None:
        return None
    generation = row["operator_settings_generation"]
    return {
        "key": "service_registry", "value_json": row["value_json"], "updated_at": row["updated_at"],
        "updated_by": row["updated_by"],
        "operator_settings_generation": int(generation) if generation is not None else 0,
    }


def write_service_registry(
    value: Mapping[str, Any], *, updated_by: str | None = None,
    expected_generation: int, now: int | None = None,
    session: session_guard.BrowserSession | None = None,
    path: Path = DB_PATH,
    stored_form: bool = False,
    actor: Any = None,
) -> dict[str, Any]:
    """Atomically write the active registry and advance its only CAS counter.

    ``value`` is the whole effective registry the caller edited; what is stored is the part that differs from the
    release (``gateway/registry_layers.py``). ``stored_form`` says ``value`` is already that owner-data document.

    This is the sole production writer for ``operator.service_registry``.  It
    intentionally owns no artifact/reload effect: those occur after commit.
    ``session`` is the browser sign-in that asked for the write (decision D41), checked inside this
    transaction; None for a write no browser sign-in started.
    """
    if not isinstance(value, Mapping):
        raise ValueError("service registry value must be a mapping")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            session_guard.require_live(conn, session)
            next_generation = write_service_registry_in_transaction(
                conn, value, updated_by=updated_by,
                expected_generation=expected_generation, now=ts, stored_form=stored_form, actor=actor,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"key": "service_registry", "value": dict(value), "updated_at": ts,
            "updated_by": updated_by, "operator_settings_generation": next_generation}


def write_service_registry_with_audit(
    value: Mapping[str, Any],
    *,
    expected_generation: int,
    updated_by: str | None,
    audit_action: str,
    audit_actor_kind: str | None,
    audit_actor_id: str | None,
    audit_actor_label: str | None,
    audit_target_kind: str | None,
    audit_target_id: str | None,
    audit_metadata: Mapping[str, Any] | None = None,
    now: int | None = None,
    session: session_guard.BrowserSession | None = None,
    path: Path = DB_PATH,
    migration_step: str | None = None,
    stored_form: bool = False,
    also_in_transaction: Callable[[sqlite3.Connection, int], None] | None = None,
    actor: Any = None,
) -> dict[str, Any]:
    """Commit one registry revision, generation, and audit fact atomically.

    ``value`` is the whole effective registry; what is stored is the part that differs from the release
    (``stored_form``: ``value`` is already the owner-data document, as the layering migration writes it).

    This is the production writer for ordinary registry mutations.  Artifact
    publication and reload stay outside this transaction because they observe
    the committed registry rather than participating in SQLite atomicity.

    ``session`` is the browser sign-in that asked for the write (decision D41), checked inside this
    transaction: a registry write can move where a stored key is sent, and a sign-out that committed first
    must not be outrun. None for a write no browser sign-in started.

    ``migration_step`` names a one-time upgrade whose result this write is. Its name is recorded in the same
    transaction, so a step is recorded exactly when its registry revision is.

    ``also_in_transaction(conn, now)`` runs inside the same transaction, after the registry write, for a step that must
    change another stored value together with the registry (a rollback leaves both as they were).
    """
    if not isinstance(value, Mapping):
        raise ValueError("service registry value must be a mapping")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            session_guard.require_live(conn, session)
            next_generation = write_service_registry_in_transaction(
                conn,
                value,
                updated_by=updated_by,
                expected_generation=expected_generation,
                now=ts,
                stored_form=stored_form, actor=actor,
            )
            _record_audit_in_transaction(
                conn,
                audit_action,
                actor_kind=audit_actor_kind,
                actor_id=audit_actor_id,
                actor_label=audit_actor_label,
                target_kind=audit_target_kind,
                target_id=audit_target_id,
                metadata=audit_metadata,
                now=ts,
            )
            if also_in_transaction is not None:
                also_in_transaction(conn, ts)
            if migration_step is not None:
                conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (migration_step,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "key": "service_registry",
        "value": dict(value),
        "updated_at": ts,
        "updated_by": updated_by,
        "operator_settings_generation": next_generation,
    }


def migration_step_recorded(name: str, *, path: Path = DB_PATH) -> bool:
    """Whether the one-time step ``name`` has been recorded for this database (see ``write_service_registry_with_audit``)."""
    with _conn(path) as conn:
        return conn.execute("SELECT 1 FROM schema_migration_steps WHERE name=?", (name,)).fetchone() is not None


def record_migration_step(name: str, *, path: Path = DB_PATH) -> None:
    """Record the one-time step ``name`` with no rows to write (an import that found nothing to import). Idempotent."""
    with _conn(path) as conn:
        conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (name,))
        conn.commit()


def record_migration_step_at_registry_generation(name: str, *, expected_generation: int, path: Path = DB_PATH) -> None:
    """Record the one-time step ``name`` only if the registry is still at ``expected_generation``.

    For a step whose plan found nothing to write: the plan was made on that generation, so a registry written since may
    hold records the plan never saw. Raises ``OperatorSettingsGenerationConflict`` then, and records nothing. A true no-op
    bumps no generation and writes no audit entry. Idempotent."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT operator_settings_generation FROM operator_settings_generations WHERE setting_key = 'service_registry'"
            ).fetchone()
            generation = int(row[0]) if row else 0
            if generation != expected_generation:
                raise OperatorSettingsGenerationConflict(f"operator settings generation mismatch: current={generation}")
            conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (name,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def write_service_registry_in_transaction(
    conn: sqlite3.Connection,
    value: Mapping[str, Any],
    *,
    updated_by: str | None,
    expected_generation: int,
    now: int,
    stored_form: bool = False,
    actor: Any = None,
) -> int:
    """Write the registry and increment its generation in a caller-owned transaction.

    ``value`` is the whole effective registry; the document stored is the owner data in it (``stored_form``: ``value``
    is that document already). The generation counts stored writes, so its semantics are the same as before the layer.

    Lifecycle cutover/deactivation need their pointer, audit, and registry
    update to commit together.  This is deliberately the only internal escape
    hatch: callers must already hold ``BEGIN IMMEDIATE``.
    """
    generation_row = conn.execute(
        "SELECT operator_settings_generation FROM operator_settings_generations "
        "WHERE setting_key = 'service_registry'"
    ).fetchone()
    generation = int(generation_row[0]) if generation_row else 0
    if generation != expected_generation:
        raise OperatorSettingsGenerationConflict(
            f"operator settings generation mismatch: current={generation}"
        )
    # A service id owns its overrides. Remove them in the same transaction as
    # the registry change so deleting and recreating an id cannot revive facts.
    from gateway import registry_layers, service_registry

    previous = conn.execute(
        "SELECT value_json FROM operator_settings WHERE key='service_registry'"
    ).fetchone()
    release = service_registry.release_registry()
    before = json.loads(previous[0]) if previous else {}
    before = before if isinstance(before, dict) else {}
    # A service the write drops is one the effective registry had and the new one lacks, a release record included.
    old_services = registry_layers.layer(before, release).get("services", {})
    value = dict(value) if stored_form else registry_layers.unlayer(
        value, release, before,
        undeletable=lambda collection, record_id, record: collection == "services"
        and service_registry.is_litellm_service_record(record_id, record),
    )
    after_effective = registry_layers.layer(value, release)
    from gateway.model_routes import compile_model_routes, require_unreferenced_services
    require_unreferenced_services(old_services, after_effective.get("services") or {})
    compile_model_routes(after_effective.get("services") or {})
    # Every registry writer must carry owner proof to grant or change remote authority.
    # updated_by and audit labels are attribution, never authorization.
    from gateway.remote_engine import authority_record
    from gateway.engine_contract_view import connection_config
    new_services = after_effective.get('services') or {}
    for sid in set(old_services) | set(new_services):
        old_record, new_record = old_services.get(sid), new_services.get(sid)
        remote = any('remote_dispatch' in connection_config(record) for record in (old_record, new_record)
                     if isinstance(record, Mapping))
        old_authority, new_authority = authority_record(old_record), authority_record(new_record)
        disable_only = False
        if (isinstance(old_record, Mapping) and isinstance(new_record, Mapping) and old_record.get('enabled', True) is True
                and new_record.get('enabled', True) is False):
            # Restore only the enabled bits for comparison. An admin may reduce
            # availability, never change connection policy in the same write.
            restored = [dict(level) for level in new_authority]
            for previous_level, restored_level in zip(old_authority, restored):
                if restored_level.get('enabled') is False:
                    if 'enabled' in previous_level:
                        restored_level['enabled'] = previous_level['enabled']
                    else:
                        restored_level.pop('enabled', None)
            disable_only = restored == old_authority
        if remote and old_authority != new_authority and not disable_only:
            if actor is None or 'owner' not in actor.roles:
                raise PermissionError('Only the owner can change remote engine authority.')
    # Every engine write runs here under the writer lock, so a description delete cannot slip between this check and the
    # write: an engine that now names a protocol description needs the description to exist.
    from gateway import protocol_description_store
    protocol_description_store.require_new_references(conn, registry_layers.layer(before, release), after_effective)
    # The one name check every write of the registry document runs (CODE_TO_DATA_S4_S8, 3.0): a write may not give one
    # name to two owners. A clash the registry already held does not stop an unrelated write.
    service_registry.refuse_new_name_clashes(registry_layers.layer(before, release), after_effective)
    removed_ids = set(old_services) - set(after_effective.get("services") or {})
    conn.executemany(
        "DELETE FROM retention_fact_overrides WHERE target_type IN ('engine','provider') AND target_id=?",
        [(str(service_id),) for service_id in removed_ids],
    )
    next_generation = generation + 1
    from gateway.remote_engine import invalidate_registry
    database = next((row[2] for row in conn.execute('PRAGMA database_list') if row[1] == 'main'), None)
    if database:
        from gateway.engine_egress import protect_registry_write
        protect_registry_write(database, after_effective.get('services'))
        invalidate_registry(database, registry_layers.layer(before, release), after_effective)
    payload = json.dumps(dict(value), ensure_ascii=False, sort_keys=True)
    conn.execute(
        "INSERT INTO operator_settings(key, value_json, updated_at, updated_by) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
        "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        ("service_registry", payload, now, updated_by),
    )
    conn.execute(
        "INSERT INTO operator_settings_generations(setting_key, operator_settings_generation) VALUES (?, ?) "
        "ON CONFLICT(setting_key) DO UPDATE SET operator_settings_generation=excluded.operator_settings_generation",
        ("service_registry", next_generation),
    )
    return next_generation


def _upsert_setting_in_transaction(
    conn: sqlite3.Connection,
    key: str,
    payload: str,
    now: int,
    updated_by: str | None,
) -> None:
    """Write one ordinary setting and advance its revision in a caller-owned transaction."""
    conn.execute(
        "INSERT INTO operator_settings(key, value_json, updated_at, updated_by) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
        "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
        (key, payload, now, updated_by),
    )
    _advance_setting_revision(conn, key)


def write_service_registry_and_setting_with_audits(
    registry: Mapping[str, Any],
    *,
    expected_generation: int,
    updated_by: str | None,
    setting_key: str,
    setting_value: Mapping[str, Any],
    audits: Iterable[Mapping[str, Any]],
    now: int | None = None,
    session: session_guard.BrowserSession | None = None,
    path: Path = DB_PATH,
    precheck: Callable[[sqlite3.Connection], None] | None = None,
    actor: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Commit a registry revision, one ordinary setting and their audit facts atomically.

    Each audit mapping carries ``action`` plus the optional ``actor_kind``,
    ``actor_id``, ``actor_label``, ``target_kind``, ``target_id`` and
    ``metadata`` fields of :func:`record_audit`. Any failure rolls back every
    row, including the generation bump. ``precheck`` runs inside the same write
    lock, before any row is written, and may raise to refuse the whole change;
    a caller that must read other tables consistently with the write reads them
    there. Artifact publication and reload stay with the caller, after the commit.

    ``session`` is the browser sign-in that asked for the write (decision D41), checked inside this
    transaction: a registry write can move where a stored key is sent, and a sign-out that committed first
    must not be outrun. None for a write no browser sign-in started.
    """
    setting_name = str(setting_key or "").strip()
    if not setting_name or setting_name in {"service_registry", retention_contract.SETTING_KEY, retention_contract.PROMPTS_VIEW_KEY}:
        raise ValueError("an ordinary operator setting key is required")
    if not isinstance(registry, Mapping) or not isinstance(setting_value, Mapping):
        raise ValueError("registry and setting values must be mappings")
    ts = _now() if now is None else int(now)
    setting_payload = json.dumps(dict(setting_value), ensure_ascii=False, sort_keys=True)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            session_guard.require_live(conn, session)
            if precheck is not None:
                precheck(conn)
            next_generation = write_service_registry_in_transaction(
                conn,
                registry,
                updated_by=updated_by,
                expected_generation=expected_generation,
                now=ts, actor=actor,
            )
            _upsert_setting_in_transaction(conn, setting_name, setting_payload, ts, updated_by)
            for audit in audits:
                _record_audit_in_transaction(
                    conn,
                    str(audit.get("action") or ""),
                    actor_kind=audit.get("actor_kind"),
                    actor_id=audit.get("actor_id"),
                    actor_label=audit.get("actor_label"),
                    target_kind=audit.get("target_kind"),
                    target_id=audit.get("target_id"),
                    metadata=audit.get("metadata"),
                    now=ts,
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return (
        {
            "key": "service_registry",
            "value": dict(registry),
            "updated_at": ts,
            "updated_by": updated_by,
            "operator_settings_generation": next_generation,
        },
        {
            "key": setting_name,
            "value": dict(setting_value),
            "updated_at": ts,
            "updated_by": updated_by,
        },
    )


def get_operator_setting(
    key: str,
    *,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    setting_key = str(key or "").strip()
    if not setting_key:
        return None
    with _conn(path) as conn:
        row = conn.execute(
            _SETTING_SELECT + " WHERE s.key = ?", (setting_key,)
        ).fetchone()
    return _operator_setting_row_to_dict(row) if row is not None else None


def get_operator_setting_in(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    """:func:`get_operator_setting` as one open transaction sees it, including its own uncommitted writes."""
    row = conn.execute(_SETTING_SELECT + " WHERE s.key = ?", (str(key or "").strip(),)).fetchone()
    return _operator_setting_row_to_dict(row) if row is not None else None


def get_prompt_memory_preference(
    user_id: str,
    *,
    group: str = retention_contract.GROUP_PROMPTS,
    path: Path = DB_PATH,
) -> dict[str, Any] | None:
    if not user_id:
        return None
    with _conn(path) as conn:
        row = conn.execute(
            "SELECT * FROM prompt_memory_preferences WHERE user_id = ? AND grp = ?",
            (user_id, group),
        ).fetchone()
    if row is None:
        return None
    data = _row_to_dict(row)
    if data is None:
        return None
    data["remember"] = bool(data.get("remember"))
    return data


def ensure_prompt_memory_preference(
    user_id: str,
    *,
    group: str = retention_contract.GROUP_PROMPTS,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Persist the household default for a person who has no saved choice."""
    if not user_id:
        raise ValueError("user_id is required")
    existing = get_prompt_memory_preference(user_id, group=group, path=path)
    if existing is not None:
        return existing
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("PRAGMA busy_timeout=0")
        conn.execute("BEGIN IMMEDIATE")
        _insert_prompt_memory_preference(conn, user_id, ts)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM prompt_memory_preferences WHERE user_id = ? AND grp = ?", (user_id, group),
        ).fetchone()
    data = _row_to_dict(row)
    if data is None:
        raise RuntimeError("prompt memory preference initialization failed")
    data["remember"] = bool(data.get("remember"))
    return data


def _record_prompt_erasure(
    conn: sqlite3.Connection, person_id: str, cutoff: int, groups: tuple[str, ...] | None = None,
) -> None:
    """Persist retry intent and the late-write fence in the setting transaction.

    ``groups`` names the preference groups the erasure covers. None means every group: removing a person and the
    household kill switch cover every kind (REQUEST_RETENTION.md section 12).
    """
    conn.execute("CREATE TABLE IF NOT EXISTS prompt_memory_erasure_cutoffs ("
                 "person_id TEXT NOT NULL, grp TEXT NOT NULL, cutoff_at INTEGER NOT NULL, "
                 "PRIMARY KEY(person_id, grp))")
    conn.execute("CREATE TABLE IF NOT EXISTS prompt_memory_erasure_intents ("
                 "person_id TEXT NOT NULL, grp TEXT NOT NULL, cutoff_at INTEGER NOT NULL, "
                 "PRIMARY KEY(person_id, grp))")
    for group in groups or tuple(retention_contract.GROUP_KINDS):
        for table in ("prompt_memory_erasure_cutoffs", "prompt_memory_erasure_intents"):
            conn.execute(
                f"INSERT INTO {table}(person_id,grp,cutoff_at) VALUES(?,?,?) "
                "ON CONFLICT(person_id,grp) DO UPDATE SET cutoff_at=MAX(cutoff_at,excluded.cutoff_at)",
                (person_id, group, cutoff),
            )


def put_prompt_memory_preference(
    user_id: str,
    *,
    remember: bool,
    retention: str,
    updated_by: str | None = None,
    validate_in_transaction: Callable[[sqlite3.Connection], None] | None = None,
    now: int | None = None,
    group: str = retention_contract.GROUP_PROMPTS,
    parts: list[str] | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    if not user_id:
        raise ValueError("user_id is required")
    choices = retention_contract.bundled().data["groups"][group]["choices"]
    parts_json = None if parts is None else json.dumps(sorted(parts))
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT retention FROM prompt_memory_preferences WHERE user_id=? AND grp=?", (user_id, group)
        ).fetchone()
        if retention not in choices and (current is None or retention != current[0]):
            raise ValueError("retention must be one of " + ", ".join(choices))
        if validate_in_transaction is not None:
            validate_in_transaction(conn)
        if not remember:
            _record_prompt_erasure(conn, user_id, ts, groups=(group,))
        conn.execute(
            "INSERT INTO prompt_memory_preferences"
            "(user_id, grp, remember, retention, parts_json, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, grp) DO UPDATE SET "
            "remember=excluded.remember, retention=excluded.retention, parts_json=excluded.parts_json, "
            "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (user_id, group, 1 if remember else 0, retention, parts_json, ts, updated_by),
        )
        row = conn.execute(
            "SELECT * FROM prompt_memory_preferences WHERE user_id=? AND grp=?", (user_id, group)
        ).fetchone()
        conn.commit()
    # Return this write's timestamp even if a later request changes the setting.
    record = _row_to_dict(row)
    if record is None:
        raise RuntimeError("prompt memory preference write failed")
    record["remember"] = bool(record["remember"])
    return record


def list_operator_settings(*, path: Path = DB_PATH) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        rows = conn.execute(
            _SETTING_SELECT + " ORDER BY s.key ASC"
        ).fetchall()
    return [_operator_setting_row_to_dict(row) for row in rows]


def _operator_setting_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = json.loads(row["value_json"])
    except json.JSONDecodeError:
        value = {}
    if not isinstance(value, dict):
        value = {}
    return {
        "key": row["key"],
        "value": value,
        "updated_at": row["updated_at"],
        "updated_by": row["updated_by"],
        "revision": str(row["revision"]),
    }


def retention_fact_overrides(path: Path = DB_PATH) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Return owner-authored lists, including empty lists that suppress bundled facts."""
    with _conn(path) as conn:
        rows = conn.execute(
            "SELECT target_type, target_id, facts_json FROM retention_fact_overrides"
        ).fetchall()
    return {(row["target_type"], row["target_id"]): json.loads(row["facts_json"]) for row in rows}


def put_retention_fact_override(
    target_type: str, target_id: str, facts: list[dict[str, Any]], *,
    updated_by: str | None = None, path: Path = DB_PATH,
) -> None:
    if target_type not in {"engine", "provider", "system"} or not target_id or len(target_id) > 128:
        raise ValueError("Choose a retention fact destination")
    from gateway.retention_facts import validate_facts

    checked = validate_facts(facts, for_write=True)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO retention_fact_overrides(target_type,target_id,facts_json,updated_at,updated_by) "
                "VALUES(?,?,?,?,?) ON CONFLICT(target_type,target_id) DO UPDATE SET "
                "facts_json=excluded.facts_json,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                (target_type, target_id, json.dumps(checked, sort_keys=True, ensure_ascii=False), _now(), updated_by),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


# ---------------------------------------------------------------------------------------------------------------------
# Config overrides (docs/design/CONFIG_HOMES.md 3.2 and 3.6)
#
# This is storage only. What an override means (the entry index, the merge, validation) is gateway/config_layers.py,
# and the callback `validate` runs that inside the write transaction. A section's revision is the
# operator_settings_generations key 'config:<section>'.
# ---------------------------------------------------------------------------------------------------------------------

CONFIG_REVISION_PREFIX = "config:"
_CONFIG_ITEM_OPS = ("set", "delete", "reset")


class ConfigRevisionRequired(ValueError):
    """A change touches sections whose revision the caller did not send (428 ``revision_required``)."""

    def __init__(self, sections: Iterable[str]):
        self.sections = tuple(sorted(sections))
        super().__init__(f"if_match must name the revision of: {', '.join(self.sections)}")


class ConfigRevisionMismatch(ValueError):
    """A section changed after the caller read its revision (412 ``revision_mismatch``)."""

    def __init__(self, section: str, expected: str, current: str):
        self.section, self.expected, self.current = section, str(expected), str(current)
        super().__init__(f"{section} is at revision {current}, not {expected}")


class ConfigChangedSince(ValueError):
    """A revert would overwrite a later edit of the same entries (412 ``changed_since``)."""

    def __init__(self, pointers: Iterable[str]):
        self.pointers = tuple(pointers)
        super().__init__("a later change edited: " + ", ".join(self.pointers))


class ConfigChangeInvalid(ValueError):
    """The candidate config breaks a rule (422). ``problems`` are dicts with section, pointer, code, message."""

    def __init__(self, problems: Iterable[Mapping[str, Any]]):
        self.problems = [dict(problem) for problem in problems]
        super().__init__(f"{len(self.problems)} problem(s) in the candidate config")


@dataclass(frozen=True)
class ConfigItem:
    """One entry edit of a change. ``reset`` removes the override; ``base_json`` is the release value (None = no entry)."""

    section: str
    pointer: str
    op: str
    value_json: str | None = None
    base_json: str | None = None


ConfigValidator = Callable[[sqlite3.Connection, Mapping[str, list[dict[str, Any]]]], None]


def config_revision_in(conn: sqlite3.Connection, section: str) -> str:
    return operator_setting_revision_in(conn, CONFIG_REVISION_PREFIX + section)


def _config_row(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def list_config_overrides_in(conn: sqlite3.Connection, section: str | None = None) -> list[dict[str, Any]]:
    if section is None:
        found = conn.execute("SELECT * FROM config_overrides ORDER BY section, pointer").fetchall()
    else:
        found = conn.execute("SELECT * FROM config_overrides WHERE section=? ORDER BY section, pointer", (section,)).fetchall()
    return [_config_row(row) for row in found]


def list_config_overrides(section: str | None = None, *, path: Path = DB_PATH) -> list[dict[str, Any]]:
    with _conn(path) as conn:
        return list_config_overrides_in(conn, section)


def read_config_state(*, path: Path = DB_PATH) -> dict[str, Any]:
    """Every override row and every section revision from one read snapshot: ``{"rows": [...], "revisions": {...}}``."""
    with _conn(path) as conn:
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN")
        try:
            rows = list_config_overrides_in(conn)
            revisions = {
                str(row[0])[len(CONFIG_REVISION_PREFIX):]: str(row[1])
                for row in conn.execute(
                    "SELECT setting_key, operator_settings_generation FROM operator_settings_generations "
                    "WHERE setting_key LIKE ? ORDER BY setting_key", (CONFIG_REVISION_PREFIX + "%",),
                ).fetchall()
            }
        finally:
            if started:
                conn.rollback()
    return {"rows": rows, "revisions": revisions}


def read_config_section(section: str, *, path: Path = DB_PATH) -> dict[str, Any]:
    """One section's override rows and its revision from one read snapshot: ``{"rows": [...], "revision": "<n>"}``.

    A section never written has no rows and revision ``"0"``. Raises when the store cannot be read.
    """
    with _conn(path) as conn:
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN")
        try:
            return {"rows": list_config_overrides_in(conn, section), "revision": config_revision_in(conn, section)}
        finally:
            if started:
                conn.rollback()


def migration_step_done(name: str, *, path: Path = DB_PATH) -> bool:
    with _conn(path) as conn:
        return conn.execute("SELECT 1 FROM schema_migration_steps WHERE name=?", (name,)).fetchone() is not None


def mark_migration_step(name: str, *, path: Path = DB_PATH) -> None:
    """Record a one-time import that had nothing to write, so it is not tried again."""
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (name,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _config_state(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The part of a row a revert restores."""
    if row is None:
        return None
    return {"op": row["op"], "value_json": row["value_json"], "base_json": row["base_json"], "origin": row["origin"]}


def _write_config_row(
    conn: sqlite3.Connection, section: str, pointer: str, new: Mapping[str, Any] | None,
    *, change_id: str, note: str | None, updated_by: str | None, now: int,
) -> None:
    if new is None:
        conn.execute("DELETE FROM config_overrides WHERE section=? AND pointer=?", (section, pointer))
        return
    conn.execute(
        "INSERT INTO config_overrides(section,pointer,op,value_json,base_json,origin,note,change_id,updated_at,updated_by) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(section,pointer) DO UPDATE SET op=excluded.op, "
        "value_json=excluded.value_json, base_json=excluded.base_json, origin=excluded.origin, note=excluded.note, "
        "change_id=excluded.change_id, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (section, pointer, new["op"], new["value_json"], new["base_json"], new["origin"], note, change_id, now, updated_by),
    )


def _commit_config_plan(
    conn: sqlite3.Connection,
    plan: Mapping[tuple[str, str], tuple[dict[str, Any] | None, dict[str, Any] | None]],
    touched: Iterable[str],
    *,
    if_match: Mapping[str, str],
    kind: str,
    note: str | None,
    updated_by: str | None,
    actor_kind: str | None,
    actor_id: str | None,
    actor_label: str | None,
    validate: ConfigValidator | None,
    migration_step: str | None,
    now: int,
    audit: Mapping[str, Any] | None = None,
    always: bool = False,
) -> dict[str, Any]:
    """Write a planned set of entry changes in the caller's open transaction: one change, one audit fact.

    ``audit`` (``action``, ``target_kind``, ``target_id``, ``metadata``) names the audit fact in place of the generic
    ``config.change`` one: a route that had its own audit action before its setting moved here keeps it. ``always``
    makes a save that changes no row still count: the revision advances and the audit fact is written (a save of the
    same value was a new generation before, and a client holding the old revision must reload).
    """
    touched = sorted(set(touched))
    changed = {(section, pointer): pair for (section, pointer), pair in plan.items() if pair[0] != pair[1]}
    revisions = {section: config_revision_in(conn, section) for section in touched}
    if migration_step is not None:
        conn.execute("INSERT OR IGNORE INTO schema_migration_steps(name) VALUES (?)", (migration_step,))
    if not changed and not (always and audit is not None):
        return {"change_id": None, "revisions": revisions, "entry_count": 0}
    if not changed:
        for section in touched:
            _advance_setting_revision(conn, CONFIG_REVISION_PREFIX + section)
        _record_audit_in_transaction(
            conn, audit["action"], actor_kind=actor_kind, actor_id=actor_id, actor_label=actor_label,
            target_kind=audit.get("target_kind"), target_id=audit.get("target_id"), metadata=audit.get("metadata"), now=now,
        )
        return {"change_id": None, "revisions": {section: config_revision_in(conn, section) for section in touched},
                "entry_count": 0}
    rows_after: dict[str, list[dict[str, Any]]] = {}
    for section in touched:
        current = {row["pointer"]: row for row in list_config_overrides_in(conn, section)}
        for (plan_section, pointer), (_old, new) in changed.items():
            if plan_section != section:
                continue
            if new is None:
                current.pop(pointer, None)
            else:
                current[pointer] = {"section": section, "pointer": pointer, **new}
        rows_after[section] = [current[pointer] for pointer in sorted(current)]
    if validate is not None:
        validate(conn, rows_after)
    change_id = _gen_id("cfg")
    for (section, pointer), (_old, new) in sorted(changed.items()):
        _write_config_row(conn, section, pointer, new, change_id=change_id, note=note, updated_by=updated_by, now=now)
    for section in sorted({section for section, _pointer in changed}):
        _advance_setting_revision(conn, CONFIG_REVISION_PREFIX + section)
    items = [
        {"section": section, "pointer": pointer, "before": _config_state(old), "after": _config_state(new)}
        for (section, pointer), (old, new) in sorted(changed.items())
    ]
    conn.execute(
        "INSERT INTO config_changes(change_id,seq,created_at,kind,actor_kind,actor_id,actor_label,note,items_json) "
        "VALUES(?,(SELECT COALESCE(MAX(seq), 0) + 1 FROM config_changes),?,?,?,?,?,?,?)",
        (change_id, now, kind, actor_kind, actor_id, actor_label.strip()[:256] if isinstance(actor_label, str) else None,
         note, json.dumps(items, ensure_ascii=False, sort_keys=True)),
    )
    if audit is not None:
        _record_audit_in_transaction(
            conn, audit["action"], actor_kind=actor_kind, actor_id=actor_id, actor_label=actor_label,
            target_kind=audit.get("target_kind"), target_id=audit.get("target_id"), metadata=audit.get("metadata"), now=now,
        )
    else:
        _record_audit_in_transaction(
            conn, "config.change", actor_kind=actor_kind, actor_id=actor_id, actor_label=actor_label,
            target_kind="config_change", target_id=change_id,
            metadata={"kind": kind, "sections": sorted({section for section, _pointer in changed}), "entry_count": len(items)},
            now=now,
        )
    return {
        "change_id": change_id, "entry_count": len(items),
        "revisions": {section: config_revision_in(conn, section) for section in touched},
        "entries": [(item["section"], item["pointer"]) for item in items],
    }


def _check_config_revisions(conn: sqlite3.Connection, touched: Iterable[str], if_match: Mapping[str, str]) -> None:
    touched = sorted(set(touched))
    missing = [section for section in touched if section not in if_match]
    if missing:
        raise ConfigRevisionRequired(missing)
    for section in touched:
        current = config_revision_in(conn, section)
        if str(if_match[section]) != current:
            raise ConfigRevisionMismatch(section, str(if_match[section]), current)


def apply_config_change(
    items: Sequence[ConfigItem],
    *,
    if_match: Mapping[str, str],
    kind: str = "edit",
    origin: str = "api",
    note: str | None = None,
    updated_by: str | None = None,
    actor_kind: str | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    validate: ConfigValidator | None,
    session: session_guard.BrowserSession | None = None,
    migration_step: str | None = None,
    sections: Sequence[str] = (),
    audit: Mapping[str, Any] | None = None,
    always: bool = False,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Commit one owner change across any number of sections, or none of it.

    One ``BEGIN IMMEDIATE`` transaction checks the browser session (decision D41), the revision of every section the
    items touch, then lets ``validate`` judge the candidate rows, writes the rows, advances the section revisions and
    writes the change and its audit fact. Raises ``ConfigRevisionRequired`` (428), ``ConfigRevisionMismatch`` (412),
    or whatever ``validate`` raises (``ConfigChangeInvalid``, 422); nothing is written then.

    ``validate`` has no default: a caller says which rule judges the change, or passes ``None`` to say that it has
    already judged the rows.

    ``migration_step`` names a one-time import whose result this is: it is recorded in the same transaction, and a
    step already recorded makes the call a no-op (``{"skipped": True}``), so two boots cannot both import (F21).

    ``audit`` and ``always`` are for a route whose setting lived elsewhere before and keeps its own audit action and its
    revision rule (see ``_commit_config_plan``). ``sections`` names sections the change touches even when it has no
    item for them: with ``always`` and ``audit``, a save that changes nothing still advances their revision.
    """
    if not items and not (always and audit is not None and sections):
        raise ValueError("a change needs at least one item")
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            session_guard.require_live(conn, session)
            if migration_step is not None and conn.execute(
                "SELECT 1 FROM schema_migration_steps WHERE name=?", (migration_step,)
            ).fetchone():
                conn.rollback()
                return {"change_id": None, "skipped": True, "entry_count": 0, "revisions": {}}
            touched = sorted({item.section for item in items} | set(sections))
            _check_config_revisions(conn, touched, if_match)
            plan: dict[tuple[str, str], tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
            for section in touched:
                existing = {row["pointer"]: row for row in list_config_overrides_in(conn, section)}
                for item in (i for i in items if i.section == section):
                    key = (item.section, item.pointer)
                    if item.op not in _CONFIG_ITEM_OPS:
                        raise ValueError(f"op must be one of {', '.join(_CONFIG_ITEM_OPS)}")
                    if key in plan:
                        raise ValueError(f"{item.section} {item.pointer} appears twice in one change")
                    old = _config_state(existing.get(item.pointer))
                    if item.op == "reset":
                        new = None
                    elif item.op == "delete":
                        new = {"op": "delete", "value_json": None, "base_json": item.base_json, "origin": origin}
                    else:
                        if item.value_json is None:
                            raise ValueError("a set item needs a value_json (use 'null' for a literal null)")
                        new = {"op": "set", "value_json": item.value_json, "base_json": item.base_json, "origin": origin}
                    plan[key] = (old, new)
            result = _commit_config_plan(
                conn, plan, touched, if_match=if_match, kind=kind, note=note, updated_by=updated_by,
                actor_kind=actor_kind, actor_id=actor_id, actor_label=actor_label, validate=validate,
                migration_step=migration_step, now=ts, audit=audit, always=always,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return result


def revert_config_change(
    change_id: str,
    *,
    if_match: Mapping[str, str],
    note: str | None = None,
    updated_by: str | None = None,
    actor_kind: str | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    validate: ConfigValidator | None,
    session: session_guard.BrowserSession | None = None,
    now: int | None = None,
    path: Path = DB_PATH,
) -> dict[str, Any]:
    """Write the inverse of one change as a new change, under the same revision rules.

    Raises ``LookupError`` for an unknown change and ``ConfigChangedSince`` (412) when a later change edited any of
    its entries: the revert would overwrite that edit.
    """
    ts = _now() if now is None else int(now)
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            session_guard.require_live(conn, session)
            found = conn.execute("SELECT items_json FROM config_changes WHERE change_id=?", (change_id,)).fetchone()
            if found is None:
                raise LookupError(f"no config change {change_id}")
            items = json.loads(found["items_json"])
            touched = sorted({item["section"] for item in items})
            _check_config_revisions(conn, touched, if_match)
            current = {(row["section"], row["pointer"]): row for row in list_config_overrides_in(conn)}
            moved = [
                item["pointer"] for item in items
                if _config_state(current.get((item["section"], item["pointer"]))) != item["after"]
            ]
            if moved:
                raise ConfigChangedSince(moved)
            plan = {
                (item["section"], item["pointer"]): (item["after"], item["before"]) for item in items
            }
            result = _commit_config_plan(
                conn, plan, touched, if_match=if_match, kind="revert", note=note or f"revert {change_id}",
                updated_by=updated_by, actor_kind=actor_kind, actor_id=actor_id, actor_label=actor_label,
                validate=validate, migration_step=None, now=ts,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return result


def _config_change_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "change_id": row["change_id"], "created_at": row["created_at"], "kind": row["kind"],
        "actor_kind": row["actor_kind"], "actor_id": row["actor_id"], "actor_label": row["actor_label"],
        "note": row["note"], "items": json.loads(row["items_json"]),
    }


def get_config_change(change_id: str, *, path: Path = DB_PATH) -> dict[str, Any] | None:
    with _conn(path) as conn:
        row = conn.execute("SELECT * FROM config_changes WHERE change_id=?", (change_id,)).fetchone()
    return _config_change_dict(row) if row is not None else None


def list_config_changes(limit: int = 50, before: str | None = None, *, path: Path = DB_PATH) -> list[dict[str, Any]]:
    """Newest first, by the change sequence (a second can hold several). ``before`` is a change id to page from.

    Raises ``LookupError`` for a ``before`` that names no change: an empty page would read as the end of the history.
    """
    size = max(1, min(int(limit), 500))
    with _conn(path) as conn:
        if before is None:
            found = conn.execute("SELECT * FROM config_changes ORDER BY seq DESC LIMIT ?", (size,)).fetchall()
        else:
            anchor = conn.execute("SELECT seq FROM config_changes WHERE change_id = ?", (before,)).fetchone()
            if anchor is None:
                raise LookupError(f"no config change {before}")
            found = conn.execute(
                "SELECT * FROM config_changes WHERE seq < ? ORDER BY seq DESC LIMIT ?", (anchor["seq"], size),
            ).fetchall()
        return [_config_change_dict(row) for row in found]


__all__ = [
    "DB_PATH",
    "ConfigItem",
    "ConfigRevisionRequired",
    "ConfigRevisionMismatch",
    "ConfigChangedSince",
    "ConfigChangeInvalid",
    "apply_config_change",
    "revert_config_change",
    "read_config_state",
    "read_config_section",
    "migration_step_done",
    "mark_migration_step",
    "list_config_overrides",
    "list_config_changes",
    "get_config_change",
    "SCHEMA_VERSION",
    "SUBJECT_KINDS",
    "list_trusted_addresses",
    "add_trusted_address",
    "delete_trusted_address",
    "adopt_app_credential",
    "adopt_trusted_address",
    "readd_trusted_address",
    "KeepNotProvable",
    "KeepNeedsConfirmation",
    "KEEP",
    "REPLACE",
    "READD",
    "binding_cutover_remedy",
    "keep_administrators",
    "administrators_to_confirm",
    "administrators_sentence",
    "replace_app_credential",
    "cutover_for_bindings",
    "APP_KINDS",
    "IDENTITY_CLAIM_KINDS",
    "init_db",
    "secure_state_path",
    "schema_version",
    "upsert_oidc_user",
    "get_user",
    "list_users",
    "find_user_by_email",
    "claim_first_local_owner",
    "set_local_password_verifier",
    "get_local_password_verifier",
    "delete_local_password_verifier",
    "replace_user_identity_claims",
    "list_user_identity_claims",
    "create_service_account",
    "ensure_service_account",
    "get_service_account",
    "PERSON_ASSIGNMENT",
    "access_plan_users",
    "create_access_plan",
    "delete_access_plan",
    "get_access_plan",
    "list_access_plans",
    "set_app_access_plan",
    "person_plan_id",
    "INVITE_ACCESS_PLAN_SETTING_KEY",
    "invite_access_plan",
    "update_access_plan",
    "runtime_access_row",
    "create_app",
    "ensure_personal_app_for_user",
    "ensure_session_app_for_user",
    "get_session_app_for_user",
    "is_session_app",
    "get_app",
    "disable_app",
    "list_apps",
    "list_apps_for_user",
    "create_credential_hash",
    "create_admin_key_with_role",
    "revoke_credential",
    "set_app_credential_privacy_permission",
    "get_credential",
    "person_app_credential",
    "find_credential_by_hash",
    "find_oidc_user",
    "effective_admin_roles",
    "claim_first_owner",
    "find_runtime_credential_by_hash",
    "list_credentials",
    "list_active_credentials",
    "assign_admin_role",
    "reconcile_oidc_admin_roles",
    "revoke_admin_role",
    "list_admin_roles",
    "owner_display_name",
    "put_operator_setting",
    "put_operator_setting_with_audit",
    "get_service_registry_with_generation",
    "write_service_registry",
    "write_service_registry_with_audit",
    "write_service_registry_and_setting_with_audits",
    "write_service_registry_in_transaction",
    "OperatorSettingsGenerationConflict",
    "get_operator_setting",
    "retention_fact_overrides",
    "put_retention_fact_override",
    "list_operator_settings",
    "get_prompt_memory_preference",
    "ensure_prompt_memory_preference",
    "put_prompt_memory_preference",
    "record_audit",
    "list_audit",
    "get_audit_event",
]


def bind_subscription_connection(owner_id: str, connection_id: str, service_id: str, config: Mapping[str, Any], *,
                                 session: session_guard.BrowserSession | None, path: Path) -> str | None:
    """Seed a credential service and grant only the connecting person's own plan."""
    # Isolated mechanism tests may have only a secret store. A real admin store
    # always has account_access; do not initialize a second control plane there.
    with sqlite3.connect(str(path)) as probe:
        if not probe.execute("SELECT 1 FROM sqlite_master WHERE name='account_access'").fetchone():
            return None
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        session_guard.require_live(conn, session)
        assignment = conn.execute("SELECT plan_id FROM account_access WHERE user_id=?", (owner_id,)).fetchone()
        plan_id = assignment[0] if assignment else None
        if plan_id:
            row = conn.execute("SELECT name, plan_json FROM access_plans WHERE id=?", (plan_id,)).fetchone()
            doc = json.loads(row[1])
            if connection_id not in doc.get("connections", []):
                shared = conn.execute("SELECT 1 FROM account_access WHERE plan_id=? AND user_id<>?", (plan_id, owner_id)).fetchone()
                shared = shared or conn.execute("SELECT 1 FROM apps WHERE access_plan=?", (plan_id,)).fetchone()
                doc["connections"] = sorted(set(doc.get("connections", [])) | {connection_id})
                if shared:
                    plan_id = _gen_id("plan")
                    doc.update(id=plan_id, name=f"{row[0]} ({owner_id})")
                    conn.execute("INSERT INTO access_plans(id,name,plan_json,created_at,updated_at) VALUES(?,?,?,?,?)",
                                 (plan_id, doc["name"], json.dumps(doc, sort_keys=True), _now(), _now()))
                    conn.execute("UPDATE account_access SET plan_id=? WHERE user_id=?", (plan_id, owner_id))
                else:
                    conn.execute("UPDATE access_plans SET plan_json=?,updated_at=? WHERE id=?",
                                 (json.dumps(doc, sort_keys=True), _now(), plan_id))
        _seed_connection_service_in(conn, owner_id, connection_id, service_id, config)
        conn.commit()
    return plan_id


def _seed_connection_service_in(conn: sqlite3.Connection, owner_id: str, connection_id: str, service_id: str,
                                config: Mapping[str, Any]) -> bool:
    """Inside the caller's open write transaction: seed the credential service of ``connection_id``.

    Returns True when a row was written, False when the service is already there. Raises ``ValueError`` when the
    service id belongs to another service. It touches no access plan.
    """
    from gateway import service_registry
    stored = conn.execute("SELECT value_json FROM operator_settings WHERE key='service_registry'").fetchone()
    document = json.loads(stored[0]) if stored else {}
    services = document.setdefault("services", {})
    existing = services.get(service_id)
    if existing is not None and existing.get("config", {}).get("credential_source", {}).get("connection_id") != connection_id:
        raise ValueError("The connection service id is already used by another service.")
    if existing is not None:
        return False
    services[service_id] = service_registry.normalize_service_record(service_id, {
        "id": service_id, "name": service_id, "kind": "provider", "enabled": True, "config": dict(config)})
    generation = conn.execute("SELECT operator_settings_generation FROM operator_settings_generations WHERE setting_key='service_registry'").fetchone()
    write_service_registry_in_transaction(conn, document, updated_by=owner_id,
                                         expected_generation=generation[0] if generation else 0,
                                         now=_now(), stored_form=True)
    return True


def backfill_connection_service(owner_id: str, connection_id: str, service_id: str, config: Mapping[str, Any], *,
                                path: Path) -> bool:
    """Seed the credential service of a connection the gateway already holds, and nothing else.

    The gateway repairing its own registry at start: no browser sign-in asks for it, so nothing is checked against
    one. No access plan is read or written. A registry that already has a service for this connection (under any
    service id) is left alone. Returns True when a row was written. Raises ``ValueError`` when the service id belongs
    to another service.
    """
    with sqlite3.connect(str(path)) as probe:
        if not probe.execute("SELECT 1 FROM sqlite_master WHERE name='operator_settings'").fetchone():
            return False
    with _conn(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        stored = conn.execute("SELECT value_json FROM operator_settings WHERE key='service_registry'").fetchone()
        services = (json.loads(stored[0]) if stored else {}).get("services") or {}
        if any((row.get("config") or {}).get("credential_source", {}).get("connection_id") == connection_id
               for row in services.values()):
            conn.rollback()
            return False
        written = _seed_connection_service_in(conn, owner_id, connection_id, service_id, config)
        conn.commit()
    return written
