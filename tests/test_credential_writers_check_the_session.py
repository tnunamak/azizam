"""Nothing a browser sign-in creates is made after that sign-in ended (decision D41).

The review of round 3 signed out everywhere just before the insert and still got an active permanent
App key, an admin App key and (by the same hole) a lasting MCP grant. The fix is one helper
(gateway/session_guard.py) that every writer of such a credential calls inside its own transaction.

Three kinds of test keep it that way:

* discovery: every function in production code that writes a credential table is either a guarded writer
  or listed here with the reason no browser sign-in starts it. A new writer fails until someone decides;
* callers: every production call of a guarded writer names its ``session=``, and a literal ``None`` is
  allowed only where no browser can be asking;
* behaviour: each guarded writer refuses a revoked sign-in and writes nothing, and each route that makes
  a credential refuses one that was signed out between the cookie check and the insert.
"""
from __future__ import annotations

import ast
from tests.support.app_keys import accountable_person, unguarded
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from gateway import accounts, admin_store, engine_protocol_admin, mcp_oauth_store, protocol_description_store, secret_store, session_guard, signin_admin
from gateway.session_guard import BrowserSession, SessionEnded
from tests.support import call_graph
from tests.support.access import store_plan
from tests.test_session_lifecycle import (  # noqa: F401  (sg is a fixture, and needs gateway)
    COOKIE, HELPER, OWNER, PASSWORD, SIGNING_KEY, asks_again, cookie_session, csrf, forge, gateway, owner_client,
    person_id, put_cookie, registry, set_password, sg, signed_in_state, stale_owner, through_provider,
)

ACT = {"x-azizam-user-action": "1"}

# -- discovery --------------------------------------------------------------------------------------

# A string that creates a credential (or replaces a password), in any table that holds one.
CREATES = re.compile(
    r"(INSERT\s+(OR\s+\w+\s+)?INTO|REPLACE\s+INTO)\s+"
    r"(credentials|mcp_oauth_grants|mcp_oauth_codes|mcp_oauth_tokens|account_links|local_password_credentials"
    r"|provider_secrets|app_trusted_addresses|oidc_identity_links)\b"
    r"|UPDATE\s+local_password_credentials\b|DELETE\s+FROM\s+provider_secrets\b",
    re.IGNORECASE,
)

# Writers a browser sign-in can start. Each takes ``session`` and runs it through gateway/session_guard.py
# inside its own transaction.
GUARDED = {
    "gateway/admin_store.py::bind_subscription_connection": "connection service binding and owner-only connection grant, guarded in the registry write transaction",

    "gateway/admin_store.py::create_credential_hash": "App keys, Try keys, admin keys",
    "gateway/admin_store.py::create_admin_key_with_role": "a dashboard admin key with its service account and role, in one transaction",
    "gateway/admin_store.py::replace_app_credential": "a new App key on the signed-in person's App, in place of an old one, in one transaction",
    "gateway/admin_store.py::set_local_password_verifier": "the owner's password",
    "gateway/accounts.py::create_link": "invitation and password-reset links",
    "gateway/mcp_oauth_store.py::Store.create_grant": "an MCP connection (consent)",
    # A registry save can move where a stored key is sent (the credential binding), so the writers of the
    # registry are credential writers too. They are found by their call of write_service_registry_in_transaction.
    "gateway/secret_store.py::put_provider_secret": "a provider key, an engine key, the secret entries of a record, the OIDC client secret",
    "gateway/secret_store.py::delete_provider_secret": "removing a stored secret",
    "gateway/admin_store.py::add_trusted_address": "a trusted address lets a device in with no key",
    "gateway/admin_store.py::readd_trusted_address": "an address added again on the signed-in person's App, in place of the old entry, in one transaction",
    "gateway/signin_admin.py::link_identity": "an identity-provider login bound to the owner's account",
    "gateway/admin_store.py::write_service_registry": "a registry save",
    "gateway/admin_store.py::write_service_registry_with_audit": "a registry save with its audit fact",
    "gateway/admin_store.py::write_service_registry_and_setting_with_audits": "a registry save with a setting and audit facts",
}

# Writers no browser sign-in starts, with why.
EXEMPT = {
    "gateway/config_api.py::create_config_router.import_config.build.write_registry": "runs inside admin_store.apply_config_change, which checks the sign-in in the same transaction before it judges the change",
    "gateway/app_binding_guard.py::self_test": "inserts its fixtures inside a savepoint that is rolled back before the install returns; no row survives",
    "gateway/admin_store.py::_insert_credential_in": "inserts inside the open transaction of its two callers, both guarded above",
    "gateway/admin_store.py::_seed_connection_service_in": "writes inside the open transaction of its two callers: bind_subscription_connection (guarded above) and backfill_connection_service",
    "gateway/admin_store.py::backfill_connection_service": "the gateway seeding the credential service of a connection it already holds, at start; no browser asks, it moves no credential and changes no access plan",
    "gateway/accounts.py::accept_invite_in": "the holder of an invitation link; no sign-in exists yet, the new person's first key is made with the account",
    "gateway/accounts.py::reset_password": "the holder of a reset link; every sign-in of the person ends with it",
    "gateway/admin_store.py::claim_first_local_owner_in": "first-run setup before any sign-in exists",
    "gateway/mcp_oauth_store.py::Store.save_code": "follows create_grant in the same consent (grant checked there); a code only redeems a grant",
    "gateway/mcp_oauth_store.py::Store.save_token": "the client redeeming a code or refresh token of a grant; no browser is involved",
}

# Where production code passes ``session=None`` on purpose.
NO_BROWSER = {
    "gateway/admin_runtime.py::create_admin_service_account_key": "the operator's CLI",
    "gateway/service_registry.py::ensure_service_registry": "the gateway seeding or backfilling its own registry at start",
    "gateway/workflow_schema_migration.py::ensure": "the gateway converting its own stored workflow records at start (it moves no credential)",
    "gateway/workflow_variant_migration.py::ensure": "the gateway writing the edit partners of its own stored workflow records at start (it moves no credential)",
    "gateway/service_registry.py::ensure_workflow_record_step": (
        "the gateway's one-time workflow-record-1 step at start, inside ensure_service_registry: it adds state, published, "
        "incarnation and record_revision to stored workflow records and moves no credential"),
}

# The guarded writers by the name callers use, and the keyword that carries the sign-in.
REGISTRY_WRITERS = {"bind_subscription_connection", "write_service_registry", "write_service_registry_with_audit",
                    "write_service_registry_and_setting_with_audits"}
SECRET_STORE_WRITERS = {"put_provider_secret", "delete_provider_secret"}
CALLED_AS = ({"create_credential_hash", "create_admin_key_with_role", "set_local_password_verifier", "create_link",
              "create_grant", "replace_app_credential"} | REGISTRY_WRITERS)
# Writers whose plain name another function also has (the runtime's own ``add_trusted_address(actor=...)``), called
# by their dotted names.
CALLED_AS_DOTTED = {"admin_store.add_trusted_address", "signin_admin.link_identity"}
# Calls into the secret store by their dotted names. A secret written for a browser carries its sign-in; the few
# calls that do not are listed in NO_SESSION_SECRET_CALLS.
SECRET_CALLS = {"secret_store.put_provider_secret", "secret_store.delete_provider_secret",
                "secret_refs.store", "secret_refs.putter", "secret_refs.delete"}


def _dotted(func: ast.AST) -> str:
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f"{func.value.id}.{func.attr}"
    return getattr(func, "id", getattr(func, "attr", ""))


def _functions(tree: ast.AST):
    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield f"{prefix}{child.name}", child
                yield from visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.ClassDef):
                yield from visit(child, f"{prefix}{child.name}.")
            else:
                yield from visit(child, prefix)

    yield from visit(tree, "")


def _own_nodes(function):
    """The function's nodes without those of the functions defined inside it."""
    for child in ast.iter_child_nodes(function):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield child
        yield from _own_nodes(child)


EXECUTE = {"execute", "executemany", "executescript"}
# Helpers that write inside the caller's open transaction; whoever calls one is a writer.
IN_TRANSACTION_WRITES = {"write_service_registry_in_transaction", "_insert_credential_in", "_seed_connection_service_in"}


def _module_strings(tree: ast.AST) -> dict[str, str]:
    """The module-level names bound to a plain string."""
    return {target.id: node.value.value
            for node in getattr(tree, "body", []) if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
            for target in node.targets if isinstance(target, ast.Name)}


def _assembled(node: ast.AST, strings: dict[str, str]) -> str:
    """The text of a SQL argument as far as its parts are written out; ``{}`` stands for a part that is not."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _assembled(node.left, strings) + _assembled(node.right, strings)
    if isinstance(node, ast.Name) and node.id in strings:
        return strings[node.id]
    return "{}"


def _is_literal_sql(node: ast.AST) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)) or (
        isinstance(node, ast.JoinedStr) and all(isinstance(v, ast.Constant) for v in node.values))


def _execute_calls(function):
    for node in _own_nodes(function):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in EXECUTE
                and node.args):
            yield node


def writers_in(source: str, rel: str) -> set[str]:
    """Functions that write a credential table: by a string that says so, by SQL put together from written-out
    parts, or (the registry) by a call of ``write_service_registry_in_transaction``."""
    tree = ast.parse(source)
    strings = _module_strings(tree)
    found = set()
    for qualname, function in _functions(tree):
        hit = any(isinstance(node, ast.Constant) and isinstance(node.value, str) and CREATES.search(node.value)
                  for node in _own_nodes(function))
        hit = hit or any(CREATES.search(_assembled(call.args[0], strings)) for call in _execute_calls(function))
        hit = hit or any(isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", ""))
                         in IN_TRANSACTION_WRITES for node in _own_nodes(function))
        if hit and qualname.rsplit(".", 1)[-1] not in {"write_service_registry_in_transaction"}:
            found.add(f"{rel}::{qualname}")
    return found


def writers() -> set[str]:
    found = set()
    for file in call_graph.production_files():
        found |= writers_in(file.read_text(), str(file.relative_to(call_graph.ROOT)))
    return found


# SQL that is not one written-out string, in the modules that write credential tables, with why it cannot hide a
# credential write. Each function is listed, not each call; the strings in it are still searched (``writers_in``).
DYNAMIC_SQL = {
    "gateway/app_binding_guard.py::install": "runs each guard's DROP and CREATE from the module's own GUARDS constant; writes no credential row",
    "gateway/app_binding_guard.py::_refused": "runs one forbidden statement from self_test inside its rolled-back savepoint; only the self-test's fixtures are written",
    "gateway/app_binding_guard.py::self_test": "runs the forbidden and permitted statements listed in its own tuples inside a savepoint that is rolled back before it returns",
    "gateway/admin_store.py::_exec_schema": "executes the module's own schema and migration text",
    "gateway/admin_store.py::_drop_identity_profile_grants": "drops and counts retired tables by a name from a fixed tuple",
    "gateway/admin_store.py::get_users": "SELECT with a placeholder per id",
    "gateway/admin_store.py::find_user_by_email": "SELECT; the statement is chosen from two written-out ones",
    "gateway/admin_store.py::person_plan_ids": "SELECT with a placeholder per id",
    "gateway/admin_store.py::session_app_ids": "SELECT with a placeholder per id",
    "gateway/admin_store.py::update_app": "UPDATE apps, columns from a fixed set",
    "gateway/admin_store.py::list_trusted_addresses": "SELECT with an optional WHERE",
    "gateway/admin_store.py::runtime_access_row": "SELECT over the fixed runtime-access view",
    "gateway/admin_store.py::runtime_access_rows": "SELECT over the fixed runtime-access view",
    "gateway/admin_store.py::list_active_credentials": "SELECT with an optional WHERE",
    "gateway/admin_store.py::list_active_credentials_for_apps": "SELECT with a placeholder per app",
    "gateway/admin_store.py::list_admin_roles": "SELECT with an optional WHERE",
    "gateway/admin_store.py::list_audit": "SELECT with an optional WHERE",
    "gateway/admin_store.py::put_operator_setting_in": "SELECT of the fixed setting columns",
    "gateway/admin_store.py::get_operator_setting": "SELECT of the fixed setting columns",
    "gateway/admin_store.py::get_operator_setting_in": "SELECT of the fixed setting columns",
    "gateway/admin_store.py::list_operator_settings": "SELECT of the fixed setting columns",
    "gateway/admin_store.py::_record_prompt_erasure": "INSERT into one of two prompt-erasure tables named in a fixed tuple",
    "gateway/secret_store.py::put_provider_secret": "the INSERT is a local literal bound to a name just above the call, run on the caller's or its own connection",
    "gateway/signin_admin.py::_connection_rows": "a SELECT helper: callers pass written-out SELECT statements",
    "gateway/accounts.py::initialize": "executes the module's own schema text",
    "gateway/accounts.py::require_live_session_in": "SELECT from one of two fixed table names",
    "gateway/accounts.py::revoke_family_in": "DELETE and UPDATE that revoke; a placeholder per session id",
    "gateway/mcp_oauth_store.py::grants_in": "SELECT with a placeholder per person",
    "gateway/mcp_oauth_store.py::Store._conn": "executes the module's own schema text",
    "gateway/mcp_oauth_store.py::Store.revoke_grant": "UPDATE that revokes, with an optional person filter",
}


def dynamic_sql_in(source: str, rel: str) -> set[str]:
    tree = ast.parse(source)
    return {f"{rel}::{qualname}" for qualname, function in _functions(tree)
            for call in _execute_calls(function) if not _is_literal_sql(call.args[0])}


def credential_modules() -> list[str]:
    return sorted({key.split("::")[0] for key in set(GUARDED) | set(EXEMPT)})


def test_sql_in_the_modules_that_write_credentials_is_written_out_or_listed_with_a_reason():
    found = set()
    for rel in credential_modules():
        found |= dynamic_sql_in((call_graph.ROOT / rel).read_text(), rel)

    assert sorted(found - set(DYNAMIC_SQL)) == [], (
        "These functions run SQL that is not one written-out string, in a module that writes credential tables, "
        "so the writer search cannot read it. Write the statement out, or list the function in DYNAMIC_SQL with why "
        "it cannot write a credential.")
    assert sorted(set(DYNAMIC_SQL) - found) == [], "a listed function no longer builds its SQL"


def test_discovery_sees_a_new_writer_however_it_is_spelled():
    source = (
        "class Store:\n"
        "    def mint(self, conn):\n"
        "        conn.execute('insert  into   credentials(id) values (?)', (1,))\n"
        "    def other(self, conn):\n"
        "        def inner():\n"
        "            conn.execute(\"INSERT OR REPLACE INTO mcp_oauth_grants VALUES (1)\")\n"
        "        conn.execute('UPDATE local_password_credentials SET verifier=?', (1,))\n"
        "    def reads(self, conn):\n"
        "        conn.execute('SELECT * FROM credentials')\n"
        "        conn.execute('UPDATE credentials SET revoked_at=1')\n")

    assert writers_in(source, "x.py") == {"x.py::Store.mint", "x.py::Store.other.inner", "x.py::Store.other"}


def test_discovery_reads_sql_put_together_from_written_out_parts():
    source = (
        "TABLE = 'credentials'\n"
        "PREFIX = 'INSERT INTO '\n"
        "def joined(conn):\n"
        "    conn.execute('INSERT INTO ' + 'credentials(id) VALUES (?)', (1,))\n"
        "def named(conn):\n"
        "    conn.execute(PREFIX + 'mcp_oauth_grants(id) VALUES (?)', (1,))\n"
        "def f_string(conn):\n"
        "    conn.execute(f'INSERT INTO credentials(id) VALUES ({1})')\n"
        "def registry(conn):\n"
        "    write_service_registry_in_transaction(conn, {})\n"
        "def innocent(conn):\n"
        "    conn.execute('SELECT ' + '1')\n")

    assert writers_in(source, "x.py") == {"x.py::joined", "x.py::named", "x.py::f_string", "x.py::registry"}


def test_discovery_flags_sql_it_cannot_read():
    source = (
        "def opaque(conn, parts):\n"
        "    conn.execute(' '.join(parts), (1,))\n"
        "def variable(conn, sql):\n"
        "    conn.execute(sql)\n"
        "def literal(conn):\n"
        "    conn.execute('SELECT 1')\n"
        "    conn.execute(f'SELECT 2')\n"
        "def interpolated(conn, name):\n"
        "    conn.execute(f'SELECT * FROM {name}')\n")

    assert dynamic_sql_in(source, "x.py") == {"x.py::opaque", "x.py::variable", "x.py::interpolated"}


def test_every_writer_of_a_credential_is_guarded_or_has_a_reason_no_browser_starts_it():
    found = writers()

    assert sorted(found - set(GUARDED) - set(EXEMPT)) == [], (
        "These functions write a credential and are neither guarded by gateway/session_guard.py nor listed as "
        "started by no browser sign-in. Take a `session` and call session_guard.begin_write / require_live in the "
        "write's transaction, or add the function to EXEMPT with the reason.")
    assert sorted((set(GUARDED) | set(EXEMPT)) - found) == [], "a listed writer no longer writes a credential"


def test_a_guarded_writer_calls_the_shared_helper_not_its_own_check():
    for key in GUARDED:
        rel, qualname = key.split("::")
        function = dict(_functions(ast.parse((call_graph.ROOT / rel).read_text())))[qualname]
        names = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                 for n in ast.walk(function) if isinstance(n, ast.Call)}
        assert names & {"begin_write", "require_live"}, f"{key} does not go through session_guard"
        assert "session" in {a.arg for a in function.args.kwonlyargs + function.args.args}, key


def test_every_production_call_of_a_guarded_writer_names_its_session():
    bare, literal = [], []
    for file in call_graph.production_files():
        rel = str(file.relative_to(call_graph.ROOT))
        tree = ast.parse(file.read_text())
        for qualname, function in [("<module>", tree), *_functions(tree)]:
            for node in _own_nodes(function):
                if not isinstance(node, ast.Call):
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name not in CALLED_AS and _dotted(node.func) not in CALLED_AS_DOTTED:
                    continue
                keywords = {k.arg: k.value for k in node.keywords}
                if "session" not in keywords:
                    bare.append(f"{rel}:{node.lineno} {name}")
                elif isinstance(keywords["session"], ast.Constant) and keywords["session"].value is None:
                    if f"{rel}::{qualname}" not in NO_BROWSER:
                        literal.append(f"{rel}:{node.lineno} {name} in {qualname}")

    assert bare == [], "a guarded writer is called without `session=` (pass the sign-in, or None where none asks): " + ", ".join(bare)
    assert literal == [], "session=None where a browser can be asking; add the function to NO_BROWSER with the reason: " + ", ".join(literal)


# Calls into the secret store that carry no sign-in, with why: clean-up that must run when the sign-in has ended, a
# follow-on of a save that was already checked, or a start-up migration. Keyed ``file::function#call``.
NO_SESSION_SECRET_CALLS = {
    "gateway/secret_refs.py::delete#secret_store.delete_provider_secret": "the helper for clean-up; callers decide (see below)",
    "gateway/provider_admin.py::create_provider_admin_router.add_provider#secret_store.delete_provider_secret":
        "removes the key this same request stored when the save after it failed",
    "gateway/provider_admin.py::create_provider_admin_router.remove_provider#secret_store.delete_provider_secret":
        "removes a removed provider's key after the checked registry save",
    "gateway/engine_admin.py::EngineService._write#secret_store.delete_provider_secret":
        "removes what this request stored when the save failed, and the secrets the save replaced",
    "gateway/admin_runtime.py::AdminSQLiteStore.update_oidc_config_setting_in#secret_store.delete_provider_secret":
        "drops the replaced secret inside the transaction that was just checked",
    "gateway/admin_store.py::_move_oidc_client_secret_to_store#secret_store.put_provider_secret": "a start-up migration",
    "gateway/secret_externalize_migration.py::migrate#secret_refs.putter": "a start-up migration",
}


def test_every_production_call_into_the_secret_store_carries_its_sign_in_or_is_listed():
    bare, listed_seen = [], set()
    for file in call_graph.production_files():
        rel = str(file.relative_to(call_graph.ROOT))
        tree = ast.parse(file.read_text())
        for qualname, function in _functions(tree):
            for node in _own_nodes(function):
                if not isinstance(node, ast.Call) or _dotted(node.func) not in SECRET_CALLS:
                    continue
                if _dotted(node.func) == "secret_refs.delete":
                    continue   # clean-up helper: its one call into the store is listed above
                key = f"{rel}::{qualname}#{_dotted(node.func)}"
                if any(k.arg == "session" for k in node.keywords):
                    continue
                if key in NO_SESSION_SECRET_CALLS:
                    listed_seen.add(key)
                else:
                    bare.append(f"{rel}:{node.lineno} {key}")

    assert bare == [], (
        "These calls store or delete a secret and carry no `session=`. Pass the browser sign-in, or list the call in "
        "NO_SESSION_SECRET_CALLS with why it must not carry one: " + "; ".join(bare))
    assert sorted(set(NO_SESSION_SECRET_CALLS) - listed_seen) == [], "a listed call no longer exists"


# Every table the gateway creates, sorted by what a signed-out session writing to it could do.
CREDENTIAL_TABLES = {
    "credentials", "local_password_credentials", "account_links", "mcp_oauth_grants", "mcp_oauth_codes",
    "mcp_oauth_tokens", "provider_secrets", "app_trusted_addresses", "oidc_identity_links",
}
# Tables that hold or grant something but whose writers are listed, not guarded, with why.
REVIEWED_UNGUARDED_TABLES = {
    "browser_people": "server-held session snapshots, scoped by an HttpOnly random browser cookie. Sign-in joins require fresh identity proof in the sign-in transaction; switching checks the live family and current roles in one transaction. Rotation only updates an existing live family; removal revokes its family first",
    "admin_role_assignments": "grants authority, not a secret or a way in. The one browser path, the dashboard's admin key, grants the "
                              "role to a fresh service account in the same transaction that checks the sign-in and inserts the key "
                              "(create_admin_key_with_role), so a signed-out request grants nothing. The other writers are the CLI, "
                              "the first-owner claims at setup and the provider-claim reconcile at sign-in; no signed-in browser asks",
    "mcp_oauth_clients": "dynamic client registration is a public endpoint: no browser sign-in asks for it, and a client holds no access until a person consents (create_grant)",
    "mcp_oauth_requests": "a pending authorization request; it grants nothing until the consent, which is guarded",
    "service_accounts": "a name for an admin key's owner; the key itself is in `credentials`, guarded",
    "account_access": "a person's plan and state, not a secret",
    "session_apps": "the App a sign-in acts through; it cannot hold keys or trusted addresses",
    "setup_key_objects": "which Apps and plans a setup key made, so which it may manage. No browser sign-in writes a row: only "
                         "record_made does, in the write a setup key itself asked for, after that transaction checked that the "
                         "key is live and its person is still the owner (gateway/management_keys.py)",
    "operator_settings": "settings; the ones that hold a secret keep it in provider_secrets, and the registry and OIDC writers are guarded",
}
NOT_CREDENTIAL_TABLES = {
    # Which program's signed names a shared app may send (gateway/signed_names.py). The row alone names nobody: the secret
    # that checks a signature is in provider_secrets, and both writes recheck the sign-in in their own transaction
    # (raced in tests/test_secret_writes_check_the_session.py).
    "app_signed_names",
    # The owner's plan connection (gateway/subscription_store.py): subscription_connections (who connected, the account's
    # name, expiry times, the model list), subscription_attempts (a pending sign-in's state and nonce, plus the id of the
    # browser sign-in that began it) and subscription_hosts (this gateway's host id). No row holds a token or a verifier:
    # those are in provider_secrets, a credential table, and every write there carries the sign-in (see the behaviour
    # tests at the end of this file). A row written without them connects nothing.
    "subscription_connections", "subscription_attempts", "subscription_hosts",
    # Owner-installed engine protocol descriptions (gateway/protocol_description_store.py): protocol text only. The parser
    # refuses a header whose name looks like a credential and an auth block names a kind (bearer, header, query, none),
    # never a value. The writer route is owner-only, and both writers recheck the sign-in inside their transaction
    # (the barrier tests below), as a registry save does.
    "protocol_descriptions",
    # Agent problem reports (gateway/problem_reports.py): untrusted report text, a fingerprint, a count and the
    # reporting App's id. A row grants nothing and holds no secret; text is scrubbed before it is stored.
    "problem_reports",
    # request history content: written only by the retention writer, under its lock, never by a credential
    "kept_requests",
    # A person's "Not now" on the one-time History notice: one row per person and when it was dismissed. It holds no
    # secret and grants nothing. The route needs a signed-in session and the same write check as a settings choice, and
    # it writes only that session's own person (gateway/request_history_api.py).
    "request_history_notice_seen",
    "access_plans", "account_login_limits", "account_oidc_verification", "account_session_lineage",
    "account_session_revocations", "account_sessions", "account_signin_refusals", "apps", "asset_prompts",
    "audit_events", "media_hidden_assets",
    # A failure a person put away: person, job and time. It only stops Home from listing that failure. The route writes it for
    # the signed-in person's own jobs (gateway/me_media.py), and the row goes with the job or the person.
    "media_job_dismissals",
    # The media input resolver's bookkeeping: which stored input file an ingest made, and which request or job holds it.
    # File ids, holder ids and the owner a created file is owed back to. Only gateway/media_input_leases.py writes them.
    # They grant nothing: a row at most owes the removal of one owner's claim on a file the ingest itself made.
    "media_input_created", "media_input_effect", "media_input_lease",
    # Which creating request made each media asset: asset, job and request ids only. Library deletes read it to find the
    # requests behind an asset. Only the media job store writes it, on save and in the schema backfill. It grants nothing.
    # What a finished job produced (S2.3): stage rows name assets, the bundle row holds the summary, and the value
    # table holds a job's JSON result under the job's owner and maker scope. Only gateway/result_bundle.py writes
    # them, from a job's own run. None grants access or holds a credential.
    "result_bundle", "result_json", "result_stage",
    "media_job_asset_origins", "media_job_events", "media_job_prompt_erasure_cutoffs", "media_jobs",
    "media_jobs_migrations", "media_jobs_schema_version",
    # Pinned workflow definitions and each job's envelope (gateway/definition_store.py): digests, ids and definition bytes.
    # Holds no credential or authority; only the definition store writes them, and nothing reads them to grant access.
    "definition_blob", "definition_ref", "job_envelope",
    # The run core's idempotency claims (owner scope, maker, key, holder, job id) and deleted-job tombstones (job id and
    # time), in the media job store (gateway/media_jobs.py). A claim can only refuse a second create for the same key;
    # a tombstone can only hide a job. Neither holds a secret or grants access.
    "workflow_run_claim", "workflow_job_tombstone",
    # A person's Library erasures, by creating request: ids and a time. A later history write for an erased request is
    # refused. It can refuse a write but never grant one, and holds no secret. Written only by the Library delete paths.
    "media_library_erasure_fences", "media_volume_identity", "operator_settings_generations",
    # Dated retention descriptions and their source links hold no credential or authority.
    "retention_fact_destinations", "retention_fact_overrides", "retention_fact_references", "retention_fact_revisions",
    # Copies of Library files on the owner's own storage: file names, object keys, digests and times, no access key
    # (gateway/library_copies.py). Written by the copier and the Library's delete paths. A row grants nothing.
    "library_copies",
    # Measurement job payloads contain experiment settings and reports, not credentials or authority.
    "measurements",
    # The resource-arbitration shadow ledger: operation refs, resource generations and kernel-versus-pool comparisons.
    # It holds no secret and grants nothing; the pool decides admission, the ledger only records (gateway/arbitration/store.py).
    "operations", "resource_generations", "comparisons",
    # The admission scheduler's ticket ledger (gateway/arbitration/store.py): one row per admission request, with its
    # caller, resources and phase. It holds no secret and grants nothing; the authority is off, and a ticket only records
    # what the scheduler decided for a request.
    "admission_tickets",
    # The record of the graphics card check (gateway/arbitration/store.py): counts of its decisions by day, the most memory each
    # engine was seen to hold, and the plan it worked with. Engine names and amounts only; it grants nothing.
    "card_decisions", "card_waits", "card_peaks", "card_plan",
    # Owner overrides of release-default config sections and their change log. An entry that holds a secret keeps only a
    # secret reference; the values grant nothing by themselves. The one writer (apply_config_change / revert_config_change)
    # checks the browser session in its transaction anyway (decision D41).
    "config_overrides", "config_changes",
    "policy_active", "policy_audit", "policy_snapshots", "prompt_memory_erasure_cutoffs",
    "prompt_memory_erasure_intents", "prompt_memory_preferences", "prompt_metadata_migration",
    "prompt_metadata_migration_attempts", "prompt_purge_done", "prompt_purge_queue", "provider_spend",
    "receipt_history", "receipts", "schema_migration_steps", "schema_version", "signin_rule_plans",
    # remembered_people: which people a browser keeps on its sign-in list, by a hash of the browser's device cookie.
    # A row signs no one in: a tile names it, and the person's own password or provider sign-in still has to match
    # (gateway/remembered_people.py). The cookie itself is never stored.
    "remembered_people",
    # user_avatars: the choice of a generated or a sign-in picture and the picture's https URL the provider
    # shared. It holds no secret and moves none; the URL is only ever fetched by the SSRF-guarded fetcher
    # (decision D36 asks about credentials and where they are sent, so no step-up and no require_live here).
    "signin_seen_values", "user_avatars", "user_identity_claims", "users", "video_job_records",
    # transition_gate: one row per engine domain, its gate state (open, closed, failed_closed, reconciling) and the
    # operation that set it (gateway/transition_gate.py). It holds no secret and names no person. A closed or failed
    # gate refuses engine transitions; nothing in it grants access to data or makes a key.
    # transition_op: one row per engine transition: its kind, target, step, state, the caller's idempotency key and
    # request hash, and an adapter evidence id (gateway/transition_gate.py). transition_snapshot and
    # transition_snapshot_pointer: the ledger of an engine's saved-state files and which one is current
    # (gateway/transition_snapshots.py). None holds a secret or names a person, and no row grants access or makes a
    # key; the transition executor writes them for owner requests and for wakes.
    "transition_gate", "transition_op", "transition_snapshot", "transition_snapshot_pointer",
}


def test_every_table_is_classified_so_a_new_credential_table_is_not_missed():
    created = set()
    for file in call_graph.production_files():
        created |= set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", file.read_text()))
    classified = CREDENTIAL_TABLES | set(REVIEWED_UNGUARDED_TABLES) | NOT_CREDENTIAL_TABLES

    assert sorted(created - classified) == [], (
        "A table is new. Say what writing to it could do: add it to CREDENTIAL_TABLES (and to CREATES, so its "
        "writers are found and guarded), to REVIEWED_UNGUARDED_TABLES with why, or to NOT_CREDENTIAL_TABLES.")
    assert sorted(classified - created) == [], "a classified table is no longer created"
    assert CREDENTIAL_TABLES <= set(re.findall(r"\|?([a-z_]+)", CREATES.pattern)), "a credential table is missing from CREATES"


GUARDED_NAMES = {"create_credential_hash", "create_admin_key_with_role", "create_link", "set_local_password_verifier",
                 "create_grant", "replace_app_credential"}


def test_routes_that_make_a_credential_are_found_through_their_helpers():
    """The routes below reach a guarded writer; the call graph that finds them is the same one the step-up
    coverage test uses. If discovery broke, this fails before the guarantee is silently empty."""
    import proxy

    reaching = {}
    for route in proxy.app.routes:
        for method in getattr(route, "methods", None) or ():
            endpoint = getattr(route, "endpoint", None)
            if method in {"HEAD", "OPTIONS"} or endpoint is None:
                continue
            reached = {fn.__name__ for fn in call_graph.reach(endpoint)}
            if reached & GUARDED_NAMES:
                reaching[(method, re.sub(r"\{[^}]+\}", "*", route.path))] = sorted(
                    reached & GUARDED_NAMES)

    assert {("POST", "/me/api/apps/*/keys"), ("POST", "/me/api/try-key"), ("POST", "/admin/api/apps/*/keys"),
            ("POST", "/admin/api/admin-keys"), ("POST", "/setup/first-app"), ("POST", "/admin/api/invites"),
            ("POST", "/admin/api/people/*/reset"), ("POST", "/admin/api/signin/owner-password")} <= set(reaching), sorted(reaching)


# -- each guarded writer refuses a revoked sign-in ---------------------------------------------------

@pytest.fixture
def world(tmp_path):
    db = tmp_path / "admin.db"
    admin_store.init_db(db)
    accounts.initialize(db)
    user = admin_store.upsert_oidc_user("https://idp.test", "person", email="person@example.test", path=db)
    app = admin_store.ensure_personal_app_for_user(user["id"], name="Mine", path=db)
    plan = store_plan("Plan", path=db, models=["m"])
    store = mcp_oauth_store.Store(lambda: db)
    client = store.put_client(client_id="c1", kind="registered", name="Client", redirect_uris=["https://c.example/cb"],
                              grant_types=["authorization_code"], auth_method="none", secret_hash=None, metadata={})
    state = {"n": 0}

    def sign_in(session_id):
        accounts.register_session(user["id"], session_id, int(time.time()) + 3600, path=db)
        return BrowserSession(user["id"], session_id, session_id)

    def count(table):
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def make_key(session):
        state["n"] += 1
        return admin_store.create_credential_hash(
            subject_kind="app", subject_id=app["id"], hash=f"h{state['n']}", prefix="opk_x", session=session, path=db, created_by=accountable_person(db, app["id"]))

    def make_link(session):
        return accounts.create_link("invite", user["id"], path=db, plan_id=plan["id"], session=session)

    def make_password(session):
        return admin_store.set_local_password_verifier(user["id"], "verifier", session=session, path=db)

    def make_grant(session):
        return store.create_grant(person_id=user["id"], client=client, redirect_uri="https://c.example/cb",
                                  resource="https://gw.example/mcp", scope="mcp", session=session)

    def end(session):
        accounts.revoke_session(session.session_id, int(time.time()) + 3600, path=db, family_id=session.family_id)

    def generation():
        record = admin_store.get_service_registry_with_generation(path=db)
        return 0 if record is None else record["operator_settings_generation"]

    def audit(session=None):
        return {"audit_action": "t", "audit_actor_kind": "user", "audit_actor_id": "u", "audit_actor_label": "u",
                "audit_target_kind": "operator_setting", "audit_target_id": "service_registry", "session": session}

    def make_registry_plain(session):
        return admin_store.write_service_registry({"services": {}}, expected_generation=generation(),
                                                  session=session, path=db)

    def make_registry_audited(session):
        return admin_store.write_service_registry_with_audit(
            {"services": {}}, expected_generation=generation(), updated_by="u", path=db, **audit(session))

    def make_registry_and_setting(session):
        return admin_store.write_service_registry_and_setting_with_audits(
            {"services": {}}, expected_generation=generation(), updated_by="u", setting_key="some_setting",
            setting_value={"a": 1}, audits=[{"action": "t"}], session=session, path=db)

    def make_admin_key(session):
        state["n"] += 1
        return admin_store.create_admin_key_with_role(
            name=f"robot-{state['n']}", description=None, role="admin", granted_by=user["id"], actor=None,
            hash=f"ah{state['n']}", prefix="oak_x", display_name="robot key", created_by=user["id"],
            session=session, path=db)

    def make_secret(session):
        state["n"] += 1
        return secret_store.put_provider_secret(f"secret-{state['n']}", "a-secret-value", db_path=db, session=session)

    def make_trusted_address(session):
        state["n"] += 1
        return admin_store.add_trusted_address(app["id"], f"10.0.0.{state['n']}", max_entries=50, session=session, path=db, created_by=accountable_person(db, app["id"]))

    def make_replacement(session):
        state["n"] += 1
        old = admin_store.create_credential_hash(
            subject_kind="app", subject_id=app["id"], hash=f"old{state['n']}", prefix="opk_old",
            created_by=accountable_person(db, app["id"]), path=db)["id"]
        return admin_store.replace_app_credential(
            old, app_id=app["id"], person_id=user["id"], hash=f"rep{state['n']}", prefix="opk_rep",
            display_name=None, session=session, path=db)

    def replacements():
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT COUNT(*) FROM credentials WHERE hash LIKE 'rep%'").fetchone()[0]

    def make_readd(session):
        # The legacy address is written the way a database holds it before the cut-over: guards off, no creator.
        # The write under test is the re-add, which makes the person its creator.
        state["n"] += 1
        unguarded(db)
        entry = f"tad_legacy{state['n']}"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("INSERT INTO app_trusted_addresses(id, app_id, address, created_at, created_by) "
                         "VALUES (?, ?, ?, 1, NULL)", (entry, app["id"], f"10.9.0.{state['n']}"))
            conn.commit()
        return admin_store.readd_trusted_address(
            app["id"], entry, created_by=user["id"],
            audit={"action": "app.trusted_address.readd", "actor_kind": "user", "actor_id": user["id"]},
            session=session, path=db)

    def readded():
        # Counts the addresses this person made. A re-add replaces an entry, so the whole table does not grow.
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT COUNT(*) FROM app_trusted_addresses WHERE created_by = ?",
                                (user["id"],)).fetchone()[0]

    def make_identity_link(session):
        state["n"] += 1
        return signin_admin.link_identity(db, "https://idp.test", f"other-{state['n']}", user["id"], linked_by=user["id"],
                                          session=session)

    def make_connection_binding(session):
        state["n"] += 1
        connection_id = f"connection-{state['n']}"
        return admin_store.bind_subscription_connection(user["id"], connection_id, f"connection-service-{state['n']}",
            {"remote_provider": True, "credential_source": {"kind": "connection", "connection_id": connection_id},
             "request_protocol": "openai-responses-plan", "billing_mode": "plan"}, session=session, path=db)

    # writer name -> (make, a number that grows by one with each write)
    writes = {
        "bind_subscription_connection": (make_connection_binding, generation),
        "create_admin_key_with_role": (make_admin_key, lambda: count("service_accounts")),
        "put_provider_secret": (make_secret, lambda: count("provider_secrets")),
        "add_trusted_address": (make_trusted_address, lambda: count("app_trusted_addresses")),
        "readd_trusted_address": (make_readd, readded),
        "link_identity": (make_identity_link, lambda: count("oidc_identity_links")),
        "create_credential_hash": (make_key, lambda: count("credentials")),
        "replace_app_credential": (make_replacement, replacements),
        "create_link": (make_link, lambda: count("account_links")),
        "set_local_password_verifier": (make_password, lambda: count("local_password_credentials")),
        "create_grant": (make_grant, lambda: count("mcp_oauth_grants")),
        "write_service_registry": (make_registry_plain, generation),
        "write_service_registry_with_audit": (make_registry_audited, generation),
        "write_service_registry_and_setting_with_audits": (make_registry_and_setting, generation),
    }
    return type("World", (), {"db": db, "sign_in": staticmethod(sign_in), "count": staticmethod(count),
                              "end": staticmethod(end), "writes": writes})


TESTED = sorted(CALLED_AS | {"put_provider_secret", "add_trusted_address", "link_identity", "readd_trusted_address"})


def test_every_guarded_writer_has_a_behaviour_test():
    guarded = {key.split("::")[1].rsplit(".", 1)[-1] for key in GUARDED}

    assert guarded == set(TESTED) | {"delete_provider_secret"}


def test_deleting_a_secret_after_sign_out_deletes_nothing(world):
    secret_store.put_provider_secret("doomed", "a-secret-value", db_path=world.db)
    live = world.sign_in("live-session")
    ended = world.sign_in("ended-session")
    world.end(ended)

    with pytest.raises(SessionEnded):
        secret_store.delete_provider_secret("doomed", db_path=world.db, session=ended)
    assert world.count("provider_secrets") == 1

    secret_store.delete_provider_secret("doomed", db_path=world.db, session=live)
    assert world.count("provider_secrets") == 0


def test_clean_up_of_a_secret_runs_even_when_the_sign_in_has_ended(world):
    secret_store.put_provider_secret("orphan", "a-secret-value", db_path=world.db)
    world.end(world.sign_in("ended-session"))

    secret_store.delete_provider_secret("orphan", db_path=world.db)       # no sign-in: clean-up

    assert world.count("provider_secrets") == 0


def _refused(error: BaseException) -> bool:
    return isinstance(error, SessionEnded) or (isinstance(error, accounts.AccountError) and error.code == "login_required")


@pytest.mark.parametrize("writer", TESTED)
def test_a_guarded_writer_writes_for_a_live_sign_in_and_nothing_for_an_ended_one(world, writer):
    write, counter = world.writes[writer]
    live = world.sign_in("live-session")
    ended = world.sign_in("ended-session")

    write(live)
    after_live = counter()
    world.end(ended)
    with pytest.raises((SessionEnded, accounts.AccountError)) as caught:
        write(ended)

    assert _refused(caught.value), caught.value
    assert counter() == after_live


@pytest.mark.parametrize("writer", TESTED)
def test_a_guarded_writer_with_no_sign_in_writes(world, writer):
    write, counter = world.writes[writer]
    before = counter()

    write(None)

    assert counter() == before + 1 or writer == "set_local_password_verifier"   # the password row is replaced, not added


@pytest.mark.parametrize("writer", TESTED)
def test_a_signed_out_everywhere_person_cannot_write_through_any_of_their_sessions(world, writer):
    write, counter = world.writes[writer]
    session = world.sign_in("everywhere-session")
    before = counter()
    accounts.revoke_person_sessions(session.user_id, path=world.db)

    with pytest.raises((SessionEnded, accounts.AccountError)) as caught:
        write(session)

    assert _refused(caught.value)
    assert counter() == before


# -- the two sequences the review ran, and the routes beside them ------------------------------------

def sign_out_just_before(sg, monkeypatch, module, name, subject):
    """Run sign-out-everywhere right before ``module.name`` writes: after the request passed its cookie check."""
    original = getattr(module, name)

    def revoke_then_write(*args, **kwargs):
        accounts.revoke_person_sessions(subject, path=sg.path)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, revoke_then_write)


def test_a_permanent_app_key_is_not_made_after_sign_out_everywhere(sg, monkeypatch):
    client = owner_client(sg)
    headers = {**csrf(client), **ACT}
    app_id = client.post("/me/api/apps", json={"name": "mine"}, headers=headers).json()["app"]["id"]
    sign_out_just_before(sg, monkeypatch, admin_store, "create_credential_hash", cookie_session(client).subject)

    response = client.post(f"/me/api/apps/{app_id}/keys", json={"label": "late"}, headers=headers)

    assert response.status_code == 401, response.text
    assert sg.rows("SELECT * FROM credentials WHERE app_id=?", (app_id,)) == []


def test_an_admin_app_key_is_not_made_after_sign_out_everywhere(sg, monkeypatch):
    client = owner_client(sg)
    headers = {**csrf(client), **ACT}
    app_id = client.post("/me/api/apps", json={"name": "mine"}, headers=headers).json()["app"]["id"]
    sign_out_just_before(sg, monkeypatch, admin_store, "create_credential_hash", cookie_session(client).subject)

    response = client.post(f"/admin/api/apps/{app_id}/keys", json={"label": "late"}, headers=headers)

    assert response.status_code == 401, response.text
    assert sg.rows("SELECT * FROM credentials WHERE app_id=?", (app_id,)) == []


def test_an_admin_automation_key_is_not_made_after_sign_out_everywhere(sg, monkeypatch):
    client = owner_client(sg)
    headers = {**csrf(client), **ACT}
    sign_out_just_before(sg, monkeypatch, admin_store, "create_admin_key_with_role", cookie_session(client).subject)

    response = client.post("/admin/api/admin-keys", json={"name": "late-robot", "role": "admin"}, headers=headers)

    assert response.status_code == 401, response.text
    assert sg.rows("SELECT * FROM credentials WHERE subject_kind='service_account'") == []
    # Nothing was made, so there is nothing to take back: no account, no role (not even a revoked one), no grant fact.
    assert sg.rows("SELECT * FROM service_accounts WHERE name='late-robot'") == []
    assert sg.rows("SELECT * FROM admin_role_assignments WHERE subject_kind='service_account'") == []
    assert sg.rows("SELECT * FROM audit_events WHERE action='admin_role.grant' AND metadata_json LIKE '%service_account%'") == []


def test_a_try_key_is_not_made_after_sign_out_everywhere(sg, monkeypatch):
    client = owner_client(sg)
    sign_out_just_before(sg, monkeypatch, admin_store, "create_credential_hash", cookie_session(client).subject)

    response = client.post("/me/api/try-key", json={}, headers={**csrf(client), **ACT})

    assert response.status_code == 401, response.text
    assert sg.rows("SELECT * FROM credentials WHERE session_id IS NOT NULL") == []


def test_an_invitation_is_not_made_after_sign_out_everywhere(sg, monkeypatch):
    client = owner_client(sg)
    plan = store_plan("Invite plan", path=sg.path, models=["m"])
    sign_out_just_before(sg, monkeypatch, accounts, "create_link", cookie_session(client).subject)

    response = client.post("/admin/api/invites", json={"access_plan": plan["id"]}, headers=csrf(client))

    assert response.status_code == 401, response.text
    assert sg.rows("SELECT * FROM account_links") == []


def test_the_owner_password_is_not_set_after_sign_out_everywhere(sg, monkeypatch):
    client = owner_client(sg)
    before = sg.rows("SELECT verifier FROM local_password_credentials")
    sign_out_just_before(sg, monkeypatch, admin_store, "set_local_password_verifier", cookie_session(client).subject)

    response = client.post("/admin/api/signin/owner-password", json={"password": "a brand new long password"},
                           headers=csrf(client))

    assert response.status_code == 401, response.text
    assert sg.rows("SELECT verifier FROM local_password_credentials") == before


# -- a session that ran out is not live, whatever registration is required --------------------------

def _conn(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def test_a_writer_refuses_a_session_whose_stored_row_has_run_out(world):
    write, counter = world.writes["create_credential_hash"]
    session = world.sign_in("ran-out")
    with closing(_conn(world.db)) as conn:
        conn.execute("UPDATE account_sessions SET expires_at=? WHERE session_id=?", (int(time.time()) - 1, "ran-out"))
        conn.commit()
        assert [row[0] for row in conn.execute("SELECT require_registered_session FROM account_access")] in ([], [0])
    before = counter()

    with pytest.raises(SessionEnded):
        write(session)

    assert counter() == before


@pytest.mark.parametrize("column, make", [
    ("row", lambda s, at: s),
    ("cookie idle deadline", lambda s, at: BrowserSession(s.user_id, s.session_id, s.family_id, expires_at=at)),
    ("cookie absolute deadline", lambda s, at: BrowserSession(s.user_id, s.session_id, s.family_id, absolute_expires_at=at)),
])
def test_the_deadline_is_inclusive_at_the_boundary(world, column, make):
    deadline = int(time.time()) + 1000
    session = world.sign_in("boundary")
    with closing(_conn(world.db)) as conn:
        conn.execute("UPDATE account_sessions SET expires_at=? WHERE session_id=?", (deadline, "boundary"))
        conn.commit()
        checked = make(session, deadline)

        session_guard.require_live(conn, checked, now=deadline - 1)       # the last second it is live
        with pytest.raises(SessionEnded):
            session_guard.require_live(conn, checked, now=deadline)       # at the deadline it is not
        with pytest.raises(SessionEnded):
            session_guard.require_live(conn, checked, now=deadline + 1)


def test_a_retired_ids_stored_row_that_ran_out_is_refused_too(world):
    session = world.sign_in("old-id")
    accounts.rotate_session(session.user_id, "old-id", "old-id", "new-id", old_expires_at=int(time.time()) + 100,
                            expires_at=int(time.time()) + 1000, path=world.db)
    with closing(_conn(world.db)) as conn:
        conn.execute("UPDATE account_session_lineage SET expires_at=? WHERE session_id=?", (int(time.time()) - 5, "new-id"))
        conn.commit()
        with pytest.raises(SessionEnded):
            session_guard.require_live(conn, BrowserSession(session.user_id, "new-id", "old-id"))


def test_a_permanent_key_is_not_made_by_a_request_whose_session_ran_out_while_it_was_in_flight(sg, monkeypatch):
    client = owner_client(sg)
    headers = {**csrf(client), **ACT}
    app_id = client.post("/me/api/apps", json={"name": "mine"}, headers=headers).json()["app"]["id"]
    sid = cookie_session(client).session_id
    original = admin_store.create_credential_hash

    def expire_then_write(*args, **kwargs):
        with accounts.connection(sg.path) as conn:
            conn.execute("UPDATE account_sessions SET expires_at=? WHERE session_id=?", (int(time.time()) - 1, sid))
        return original(*args, **kwargs)

    monkeypatch.setattr(admin_store, "create_credential_hash", expire_then_write)

    response = client.post(f"/me/api/apps/{app_id}/keys", json={"label": "late"}, headers=headers)

    assert response.status_code == 401, response.text
    assert sg.rows("SELECT * FROM credentials WHERE app_id=?", (app_id,)) == []


# -- a request that carries a retired session id (documented in docs/ops/SIGN_IN_SESSIONS.md) --------

def test_a_credential_write_with_an_id_in_its_grace_window_is_refused_and_works_with_the_new_cookie(sg):
    """The session is fine, but a retired id only serves reads: the write answers 401 and writes nothing. The web
    client sends it once more, and that second request carries the cookie the browser holds by then."""
    from dataclasses import replace

    from gateway.admin_oidc import encode_session_cookie
    from tests.test_session_lifecycle import COOKIE

    client = owner_client(sg)
    headers = {**csrf(client), **ACT}
    app_id = client.post("/me/api/apps", json={"name": "mine"}, headers=headers).json()["app"]["id"]
    old = cookie_session(client)
    now = int(time.time())
    assert accounts.rotate_session(old.subject, old.session_id, old.family_id, "renewed-id",
                                   old_expires_at=now + 100, expires_at=now + 1000, path=sg.path)

    during_grace = client.post(f"/me/api/apps/{app_id}/keys", json={"label": "late"}, headers=headers)

    assert during_grace.status_code == 401 and during_grace.json()["error"]["code"] == "login_required"
    assert sg.rows("SELECT * FROM credentials WHERE app_id=?", (app_id,)) == []

    renewed = replace(old, session_id="renewed-id", family=old.family_id, expires_at=now + 1000)
    client.cookies.set(COOKIE, encode_session_cookie(renewed, signing_key=SIGNING_KEY))

    retried = client.post(f"/me/api/apps/{app_id}/keys", json={"label": "late"}, headers=headers)

    assert retried.status_code == 201, retried.text


# -- protocol descriptions: written by the owner's browser, checked in the same transaction --------------

def _protocol_text(name="barrier-proto"):
    import yaml
    return yaml.safe_dump({
        "protocol_version": 1, "id": name, "title": "Barrier protocol", "executor": "http-v1",
        "operations": {"models": {"class": "inventory", "request": {"method": "GET", "path": "/models"},
                                  "response": {"framing": "json", "select": {"ids": "/data/*/id"}}}}})


def _protocol_state(sg):
    return (sg.rows("SELECT id, revision FROM protocol_descriptions"),
            sg.rows("SELECT * FROM operator_settings_generations WHERE setting_key=?", (protocol_description_store.GENERATION_KEY,)))


def test_a_protocol_description_is_not_installed_after_sign_out_everywhere(sg, monkeypatch):
    client = owner_client(sg)
    before = _protocol_state(sg)
    sign_out_just_before(sg, monkeypatch, protocol_description_store, "put", cookie_session(client).subject)

    response = client.put("/admin/api/engine-protocols/barrier-proto", content=_protocol_text(),
                          headers={**csrf(client), "Content-Type": "application/yaml", "If-None-Match": "*"})

    assert response.status_code == 401, response.text
    assert _protocol_state(sg) == before


def test_a_protocol_description_is_not_removed_after_sign_out_everywhere(sg, monkeypatch):
    protocol_description_store.put("barrier-proto", _protocol_text(), expect=None, path=sg.path)
    client = owner_client(sg)
    before = _protocol_state(sg)
    revision = before[0][0]["revision"]
    sign_out_just_before(sg, monkeypatch, protocol_description_store, "delete", cookie_session(client).subject)

    response = client.delete("/admin/api/engine-protocols/barrier-proto",
                             headers={**csrf(client), "If-Match": engine_protocol_admin._tag(revision)})

    assert response.status_code == 401, response.text
    assert _protocol_state(sg) == before


def test_an_admin_key_still_writes_a_protocol_description_with_no_session(sg):
    revision = protocol_description_store.put("barrier-proto", _protocol_text(), expect=None, path=sg.path, session=None)
    assert revision >= 1


# -- the owner's plan connection (gateway/subscription_store.py) ---------------------------------------------------

def _plan_store(world, tmp_path):
    from gateway import subscription_store
    return subscription_store.SubscriptionStore(
        lambda: tmp_path / "subscriptions.db", clock=lambda: 1_000_000.0, secrets_path=lambda: world.db)


def _save_plan(store, session):
    store.save_connection(kind="chatgpt", connected_by="owner", client_id="client", host_id="host",
                          tokens={"access_token": "access-1", "refresh_token": "refresh-1", "expires_at": 2_000_000},
                          origin="https://api.example.test", scopes=["a"], email=None, subject=None, session=session)


def _begin_plan_attempt(store, session):
    return store.begin_attempt(owner_id="owner", kind="chatgpt", state="state-1",
                               mechanism_state={"nonce": "n", "verifier": "verifier-1", "client_id": "client",
                                                "host_id": "host", "redirect_uri": "http://127.0.0.1/callback"},
                               ttl=600, session=session)


def test_the_plan_tokens_are_not_stored_after_the_sign_in_ended(world, tmp_path):
    store = _plan_store(world, tmp_path)
    live, ended = world.sign_in("live-session"), world.sign_in("ended-session")
    world.end(ended)

    with pytest.raises(SessionEnded):
        _save_plan(store, ended)
    assert world.count("provider_secrets") == 0
    assert store.connection("chatgpt") is None

    _save_plan(store, live)
    assert world.count("provider_secrets") == 1
    assert store.load_tokens("chatgpt", origin="https://api.example.test")["refresh_token"] == "refresh-1"


def test_the_plan_tokens_are_not_deleted_after_the_sign_in_ended(world, tmp_path):
    store = _plan_store(world, tmp_path)
    live, ended = world.sign_in("live-session"), world.sign_in("ended-session")
    _save_plan(store, live)
    world.end(ended)

    with pytest.raises(SessionEnded):
        store.drop_tokens("chatgpt", session=ended)
    assert world.count("provider_secrets") == 1

    store.drop_tokens("chatgpt", session=live)
    assert world.count("provider_secrets") == 0


def test_a_plan_sign_in_attempt_is_not_started_after_the_sign_in_ended(world, tmp_path):
    store = _plan_store(world, tmp_path)
    ended = world.sign_in("ended-session")
    world.end(ended)

    with pytest.raises(SessionEnded):
        _begin_plan_attempt(store, ended)
    assert world.count("provider_secrets") == 0


def test_a_plan_callback_without_a_browser_is_still_bound_to_the_sign_in_that_started_it(world, tmp_path):
    """The local listener has no browser request: it finishes with the sign-in that began the attempt."""
    store = _plan_store(world, tmp_path)
    starter = world.sign_in("starter-session")
    _begin_plan_attempt(store, starter)
    world.end(starter)

    attempt = store.take_attempt(state="state-1")

    assert attempt is not None and attempt.session is not None and attempt.session.session_id == "starter-session"
    with pytest.raises(SessionEnded):
        _save_plan(store, attempt.session)
    assert world.count("provider_secrets") == 0


def test_a_plan_token_refresh_with_no_browser_writes(world, tmp_path):
    store = _plan_store(world, tmp_path)
    _save_plan(store, world.sign_in("live-session"))
    world.end(world.sign_in("other-session"))

    store.save_tokens("chatgpt", {"access_token": "access-2", "refresh_token": "refresh-2", "expires_at": 3_000_000},
                      origin="https://api.example.test", session=None)

    assert store.load_tokens("chatgpt", origin="https://api.example.test")["refresh_token"] == "refresh-2"


# -- the check works on any caller's connection ------------------------------------------------------

def _pairs(cursor, row):
    return ("custom", *row)


@pytest.mark.parametrize("rows", [None, sqlite3.Row, _pairs], ids=["plain tuples", "named rows", "a custom factory"])
@pytest.mark.parametrize("live", [True, False], ids=["live", "ended"])
def test_the_check_does_not_depend_on_or_change_the_callers_rows(world, rows, live):
    session = world.sign_in("any-connection")
    if not live:
        world.end(session)
    with closing(sqlite3.connect(world.db)) as conn, closing(sqlite3.connect(world.db)) as other:
        conn.row_factory = rows
        opened = conn.execute("SELECT 1 UNION ALL SELECT 2")   # a cursor the caller is still reading
        first = tuple(opened.fetchone())
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE callers_write(x)")
        if live:
            session_guard.require_live(conn, session)
        else:
            with pytest.raises(SessionEnded):
                session_guard.require_live(conn, session)
        assert conn.row_factory is rows
        assert (first[-1], tuple(opened.fetchone())[-1]) == (1, 2)
        assert conn.in_transaction   # the check neither commits nor rolls back what the caller has open
        assert other.execute("SELECT count(*) FROM sqlite_master WHERE name='callers_write'").fetchone() == (0,)
        conn.rollback()


def test_begin_write_on_plain_rows_opens_for_a_live_session_and_closes_for_an_ended_one(world):
    session = world.sign_in("plain-rows")
    with closing(sqlite3.connect(world.db)) as conn:
        session_guard.begin_write(conn, session)
        assert conn.in_transaction and conn.row_factory is None
        conn.rollback()
        world.end(session)
        with pytest.raises(SessionEnded):
            session_guard.begin_write(conn, session)
        assert not conn.in_transaction and conn.row_factory is None


def test_an_unexpected_failure_in_the_check_gives_the_connection_back(world, monkeypatch):
    session = world.sign_in("broken")
    def broken(*args, **kwargs):
        raise RuntimeError("the check broke")
    monkeypatch.setattr(accounts, "require_live_session_in", broken)
    with closing(sqlite3.connect(world.db)) as conn:
        with pytest.raises(RuntimeError):
            session_guard.begin_write(conn, session)
        assert not conn.in_transaction and conn.row_factory is None
