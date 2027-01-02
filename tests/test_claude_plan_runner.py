"""The Claude plan through the gateway: the cli-sign-in mechanism and the claude-code-runner protocol.

Every run starts a fake binary (tests/support/fake_claude.py) that speaks the real binary's stream-json, so no test
needs a sign-in or the network.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import admin_catalog, admin_store, model_routes, receipts, registry_snapshot, service_registry
from gateway import subscription_kinds, subscription_oauth, subscription_store, transport_budgets
from gateway.alias_policy import resolve_request_target
from gateway.connections import cli_sign_in
from gateway.protocols import claude_code_runner
from gateway.provider_connections import SubscriptionError
from tests.support import access as acc
from tests.support.fake_upstream.route_dispatch import request_for

KIND = subscription_kinds.load_kinds()["claude"]
FAKE = Path(__file__).resolve().parent / "support" / "fake_claude.py"
SECRET = "sk-ant-oat01-" + "Q" * 40  # token-shaped: must never leave the config home
EMAIL = "owner@private.test"
MODEL = "claude-test-opus"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _receipts_table():
    from gateway import receipt_store
    receipt_store.init_db()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from gateway import media_fetch
    monkeypatch.setattr(media_fetch, "safe_fetch_media", lambda *a, **kw: pytest.fail("plan must read its own links"))
    bin_dir, homes = tmp_path / "bin", tmp_path / "homes"
    bin_dir.mkdir()
    wrapper = bin_dir / "claude"
    wrapper.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FAKE)!r}, run_name='__main__')\n")
    wrapper.chmod(0o755)
    home = homes / "claude-code" / "owner"
    home.mkdir(parents=True)
    (home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": SECRET}}))
    monkeypatch.setenv(cli_sign_in.HOMES_ENV, str(homes))
    monkeypatch.setenv(cli_sign_in.BIN_DIR_ENV, str(bin_dir))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "Z" * 30)  # the gateway's own environment
    monkeypatch.setattr(subscription_oauth, "SIGNED_OUT_RECHECK_SECONDS", 0)
    claude_code_runner.RUNNER.forget_sessions()
    claude_code_runner.RUNNER._running.clear()
    store = subscription_store.SubscriptionStore(lambda: tmp_path / "subscriptions.db")
    service = subscription_oauth.SubscriptionService(store, {"claude": KIND})
    return SimpleNamespace(home=home, service=service, store=store, tmp=tmp_path,
                           scenario=lambda **plan: (home / "scenario.json").write_text(json.dumps(plan)))


def calls(env) -> list[dict]:
    path = env.home / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def runs(env) -> list[dict]:
    return [call for call in calls(env) if "-p" in call["argv"] and any(
        line.get("type") == "user" for line in call.get("stdin", []))]


def connect(env, owner="owner_1"):
    return run(env.service.start(owner, "claude", session=None))


def granted(**identity):
    plan = acc.plan_for("plan_granted", connections=["claude-owner"])
    return acc.identity(plan, **identity), acc.access(plan)


async def dispatch(env, body, *, surface="chat", identity=None, access=None, kind=KIND, disconnected=None):
    sid = kind.model_prefix
    connection_id = env.store.connection_id(kind.id)
    env.service.kinds = {"claude": kind}
    services = {sid: {"id": sid, "enabled": True, "config": {
        "credential_source": {"kind": "cli-session", "connection_id": connection_id},
        "request_protocol": kind.protocol, "billing_mode": kind.billing_mode, "models": []}}}
    discovered = env.store.connection(kind.id)
    snapshot = registry_snapshot.build({"services": services}, registry_snapshot.BundledRelease({}), generation=1,
                                       connection_models={connection_id: {"models": dict(discovered["efforts"])}})
    target = resolve_request_target(body["model"], runtime_config={"backends": {sid: snapshot.services[sid]["config"]}},
                                    route_index=snapshot.model_routes)
    if identity is None:
        identity, access = granted()
    current = replace(identity, access=access)

    async def fresh():
        return current

    async def admit(edge, receipt):
        return None

    async def prepare(edge, original):
        return original

    return await model_routes.dispatch_routes(
        snapshot=snapshot, target=target, request=request_for(body, surface=surface, disconnected=disconnected), body=body,
        surface=surface, identity=current, fresh_identity=fresh, admission=admit, prepare_body=prepare,
        subscriptions=env.service, runtime=SimpleNamespace(enabled=False), ledger_path=None)


def body_of(response) -> dict:
    return json.loads(response.body)


async def read_stream(response) -> str:
    return b"".join([chunk async for chunk in response.body_iterator]).decode()


def spy_receipts(monkeypatch) -> list:
    seen = []
    original = receipts.RouteReceipt

    class Spy(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            seen.append(self)

    monkeypatch.setattr(receipts, "RouteReceipt", Spy)
    return seen


def with_runner(**settings):
    row = {**KIND.row, "runner": {**KIND.row["runner"], **settings}}
    return subscription_kinds.normalize_kind(row, source="test")


def alive(pid: int) -> bool:
    """Read from /proc (the hermetic guard forbids signalling from a test). A zombie is not running."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(")")[1].split()[0] != "Z"
    except OSError:
        return False


# ------------------------------------------------------------------------------------------------ the row

def test_the_row_loads_with_the_two_new_modules():
    assert KIND.mechanism == "cli-sign-in" and KIND.protocol == "claude-code-runner" and KIND.billing_mode == "plan"
    assert "terms" in KIND.grant_note
    broken = {key: value for key, value in KIND.row.items() if key != "runner"}
    with pytest.raises(ValueError, match="runner"):
        subscription_kinds.normalize_kind(broken, source="test")


# ------------------------------------------------------------------------------------------------ connect

def test_connect_checks_the_binarys_own_sign_in_and_keeps_no_email(env):
    view = connect(env)
    assert view["status"] == "connected" and view["sign_in"] == "browser" and view["plan_type"] == "max"
    assert view["models"] == ["claude-test-opus", "claude-test-haiku"]  # the disabled row is not offered
    assert view["model_details"][1] == {"slug": "claude-test-haiku", "efforts": ["low", "medium", "high"]}
    dumped = json.dumps(view) + Path(env.tmp / "subscriptions.db").read_bytes().decode("latin-1")
    assert EMAIL not in dumped and "org-private" not in dumped and SECRET not in dumped
    status = next(call for call in calls(env) if call["argv"][:2] == ["auth", "status"])
    assert status["env"]["CLAUDE_CONFIG_DIR"] == str(env.home)


@pytest.mark.parametrize("auth", [{"loggedIn": False}, {"authMethod": "api_key"}])
def test_connect_opens_browser_when_the_binary_has_no_plan_sign_in(env, auth):
    env.scenario(auth=auth)
    async def check():
        started = await env.service.start("owner", "claude", session=None)
        try:
            assert started["authorize_url"].startswith("https://claude.ai/oauth/authorize?")
            assert env.store.connection("claude") is None
        finally:
            await env.service.close()
    run(check())


def test_connect_without_the_binary_is_a_named_refusal(env, monkeypatch):
    monkeypatch.setenv(cli_sign_in.BIN_DIR_ENV, str(env.tmp / "empty"))
    monkeypatch.setenv("PATH", str(env.tmp / "empty"))
    monkeypatch.setattr(cli_sign_in, "_resolve_executable", lambda *args: None)
    with pytest.raises(SubscriptionError) as refused:
        connect(env)
    assert refused.value.code == "plan_runner_unavailable"


def test_cancelled_status_check_reaps_its_program(env, monkeypatch):
    env.scenario(status_delay=0.5)

    async def check():
        started = asyncio.Event()
        children = []
        spawn = asyncio.create_subprocess_exec

        async def capture(*args, **kwargs):
            child = await spawn(*args, **kwargs)
            children.append(child)
            started.set()
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
        handle = cli_sign_in.runner_handle(KIND, env.store.state_dir())
        task = asyncio.create_task(cli_sign_in.read_status(KIND, handle))
        try:
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert children[0].returncode is not None
            assert children[0].stdout.at_eof()
        finally:
            # The stand-in ends naturally even when this assertion fails.
            for child in children:
                await child.communicate()

    run(check())


def test_control_answer_drains_its_program_output(env, monkeypatch):
    env.scenario(control_tail_bytes=1_000_000)

    async def check():
        children = []
        spawn = asyncio.create_subprocess_exec

        async def capture(*args, **kwargs):
            # Make pipe backpressure deterministic after the first small reply.
            kwargs["limit"] = 2048
            child = await spawn(*args, **kwargs)
            children.append(child)
            readline = child.stdout.readline

            async def first_line():
                line = await readline()
                await asyncio.sleep(0.05)
                return line

            monkeypatch.setattr(child.stdout, "readline", first_line)
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
        handle = cli_sign_in.runner_handle(KIND, env.store.state_dir())
        try:
            answer = await asyncio.wait_for(
                claude_code_runner.RUNNER._ask(KIND, SimpleNamespace(value=handle), {"subtype": "initialize"}), 2)
            assert answer is not None
            assert children[0].returncode is not None
            assert children[0].stdout.at_eof()
        finally:
            for child in children:
                await child.communicate()

    run(check())


def test_the_owner_status_offers_browser_sign_in_without_a_home(env):
    view = run(env.service.status_one("claude"))
    assert view["status"] == "not_connected" and view["sign_in"] == "browser"
    assert "sign_in_command" not in view
    assert str(env.home) not in json.dumps(view)


def test_owner_connect_grants_only_the_owner_and_seeds_a_cli_session_service(env):
    path = env.tmp / "admin.db"
    admin_store.init_db(path)
    owner = admin_store.upsert_oidc_user("https://issuer.test", "owner", path=path)["id"]
    other = admin_store.upsert_oidc_user("https://issuer.test", "other", path=path)["id"]
    shared = admin_store.create_access_plan(acc.plan_document("Shared"), path=path)
    with sqlite3.connect(path) as db:
        for user in (owner, other):
            db.execute("INSERT OR REPLACE INTO account_access(user_id,plan_id) VALUES(?,?)", (user, shared["id"]))
    env.store._secrets_path = lambda: path
    connect(env, owner=owner)
    assigned = admin_store.person_plan_id(owner, path=path)
    assert assigned != shared["id"]
    assert admin_store.get_access_plan(assigned, path=path)["plan"]["connections"] == ["claude-owner"]
    assert admin_store.person_plan_id(other, path=path) == shared["id"]
    assert admin_store.get_access_plan(shared["id"], path=path)["plan"]["connections"] == []
    record = service_registry.load_service_registry(path=path)["services"][KIND.model_prefix]
    assert record["config"]["credential_source"] == {"kind": "cli-session", "connection_id": "claude-owner"}
    assert record["config"]["request_protocol"] == "claude-code-runner"


def test_the_grant_carries_the_terms_note_for_the_operator(env):
    connect(env)
    choices = env.service.provider_choices()
    assert choices == [{"id": "claude-owner", "label": "Claude plan", "available": True, "grant_note": KIND.grant_note}]
    contract = admin_catalog.access_plan_editor_contract({"services": {}, "workflows": {}}, choices)
    assert contract["connections"][0]["grant_note"] == KIND.grant_note


def test_disconnect_leaves_the_binarys_own_sign_in_alone(env):
    connect(env)
    view = run(env.service.disconnect("claude", session=None))
    assert view["status"] == "disconnected" and "revoked_upstream" not in view
    assert (env.home / ".credentials.json").exists()


# ------------------------------------------------------------------------------------------------ access

def test_a_plan_without_the_connection_is_refused_before_anything_runs(env):
    connect(env)
    plan = acc.plan_for("plan_default")
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
                            identity=acc.identity(plan), access=acc.access(plan)))
    assert response.status_code == 403 and body_of(response)["error"]["code"] == "not_in_access_plan"
    assert runs(env) == []


# ------------------------------------------------------------------------------------------------ one turn

def test_a_chat_turn_runs_the_binary_locked_down(env):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "messages": [
        {"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]}))
    assert response.status_code == 200, response.body
    out = body_of(response)
    assert out["object"] == "chat.completion" and out["choices"][0]["message"]["content"] == "echo: hi"
    assert out["choices"][0]["finish_reason"] == "stop" and out["model"] == MODEL
    assert response.headers["x-azizam-billing"] == "plan" and response.headers["x-azizam-provider"] == "claude"
    [call] = runs(env)
    argv = call["argv"]
    for flags in (["--tools", ""], ["--disallowedTools", "*"], ["--setting-sources", ""], ["--permission-mode", "dontAsk"],
                  ["--permission-prompts", "none"], ["--model", MODEL], ["--input-format", "stream-json"],
                  ["--output-format", "stream-json"]):
        assert any(argv[i:i + 2] == flags for i in range(len(argv))), flags
    assert "--strict-mcp-config" in argv and "--disable-slash-commands" in argv and "--mcp-config" not in argv
    assert "--resume" not in argv and "--effort" not in argv
    assert call["system"] == "be brief"
    assert call["stdin"][0]["message"]["content"] == [{"type": "text", "text": "hi"}]
    # A minimal environment built from nothing: no key of the gateway's reaches the binary.
    assert "ANTHROPIC_API_KEY" not in call["env"] and call["env"]["CLAUDE_CONFIG_DIR"] == str(env.home)
    assert call["env"]["HOME"] != str(Path.home()) and call["cwd_entries"] == []
    # The prompt file is gone and the slot is free once the run ends.
    assert not Path(argv[argv.index("--system-prompt-file") + 1]).exists()
    assert claude_code_runner.RUNNER.running("claude") == 0


def test_no_system_prompt_uses_the_rows_neutral_default(env):
    connect(env)
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert runs(env)[0]["system"] == KIND.row["runner"]["default_system_prompt"]


def test_streamed_chat_carries_the_text_and_ends_with_done_and_usage(env):
    connect(env)
    async def streamed():  # the run's pipes belong to one event loop: dispatch and read in the same one
        response = await dispatch(env, {"model": MODEL, "stream": True, "stream_options": {"include_usage": True},
                                        "messages": [{"role": "user", "content": "stream me"}]})
        return await read_stream(response)

    text = run(streamed())
    chunks = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]
    content = "".join(choice["delta"].get("content") or "" for chunk in chunks for choice in chunk["choices"])
    assert content == "echo: stream me"
    assert text.rstrip().endswith("data: [DONE]")
    assert chunks[-1]["usage"]["prompt_tokens"] > 0


def test_chat_usage_names_the_prompt_cache_writes(env):
    connect(env)
    out = body_of(run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})))
    # fresh 5 + written 2 ("hi") + read 0 (the fake's counts): a Messages caller can then tell writes from fresh input
    assert out["usage"]["prompt_tokens"] == 7
    assert out["usage"]["prompt_tokens_details"] == {"cached_tokens": 0, "cache_creation_tokens": 2}


def test_responses_surface_returns_a_response_object(env):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "instructions": "be brief", "input": "hello"}, surface="responses"))
    out = body_of(response)
    assert out["object"] == "response" and out["status"] == "completed"
    assert out["output"][0]["content"][0]["text"] == "echo: hello"
    assert runs(env)[0]["system"] == "be brief"


def test_usage_goes_into_the_receipt_without_dollars(env, monkeypatch):
    connect(env)
    seen = spy_receipts(monkeypatch)
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    receipt = seen[-1]
    assert receipt.cost == {"usd": None, "source": "plan", "provider": "claude", "cost_class": "plan", "mode": "plan"}
    # fresh 5 + written 2 ("hi") + read 0; output 7; thinking 1 (the fake's counts)
    assert receipt.usage == {"input_tokens": 7, "cached_input_tokens": 0, "output_tokens": 7, "reasoning_tokens": 1,
                             "cache_write_tokens": 2}
    assert receipt.metadata["request_protocol"] == "claude-code-runner" and receipt.metadata["connection_id"] == "claude-owner"


@pytest.mark.parametrize("asked,sent,dropped", [("high", "high", False), ("minimal", "low", True)])
def test_reasoning_effort_becomes_the_binarys_effort(env, asked, sent, dropped):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "reasoning_effort": asked, "messages": [{"role": "user", "content": "hi"}]}))
    argv = runs(env)[0]["argv"]
    assert argv[argv.index("--effort") + 1] == sent
    assert ("reasoning_effort" in response.headers.get("x-azizam-dropped-params", "")) is dropped


def test_an_effort_the_model_does_not_take_is_a_named_400(env):
    connect(env)
    response = run(dispatch(env, {"model": "claude-test-haiku", "reasoning_effort": "max",
                                  "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 400 and body_of(response)["error"]["code"] == "plan_unsupported_reasoning_effort"
    assert runs(env) == []


def test_an_effort_that_is_not_a_plain_word_never_reaches_the_command_line(env):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "reasoning_effort": "--help",
                                  "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 400 and body_of(response)["error"]["code"] == "plan_unsupported_reasoning_effort"
    assert runs(env) == []


def test_a_lone_surrogate_is_a_named_400_not_a_gateway_error(env):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi \ud800"}]}))
    assert response.status_code == 400 and body_of(response)["error"]["code"] == "plan_unsupported_content"
    assert runs(env) == []


def test_sampling_fields_are_dropped_and_disclosed(env):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "max_tokens": 50, "temperature": 0.2,
                                  "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 200
    assert set(response.headers["x-azizam-dropped-params"].split(",")) == {"max_tokens", "temperature"}


# ------------------------------------------------------------------------------------------------ no tools

@pytest.mark.parametrize("extra", [
    {"tool_choice": "required"},
])
def test_required_tool_choice_is_refused_before_anything_runs(env, extra):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], **extra}))
    assert response.status_code == 400 and body_of(response)["error"]["code"] == "plan_tool_choice_unsupported"
    assert runs(env) == []


@pytest.mark.parametrize("message", [
    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]},
    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "ftp://example.test/a.png"}}]},
    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}] * 21},
    {"role": "system", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}]},
])
def test_a_picture_that_cannot_be_sent_is_refused_in_the_words_chat_clients_know(env, message):
    """Hermes looks for these words; it then leaves the picture out and asks again, so the chat goes on."""
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "messages": [message, *([] if message["role"] == "user" else [
        {"role": "user", "content": "hi"}])]}))
    error = body_of(response)["error"]
    assert response.status_code == 400 and error["code"] == "plan_unsupported_content"
    assert "image_url is not supported" in error["message"]
    assert runs(env) == []


@pytest.mark.parametrize("scenario", [{"tools": ["Bash"]}, {"mcp_servers": [{"name": "x", "status": "connected"}]},
                                      {"api_key_source": "ANTHROPIC_API_KEY"}])
def test_a_run_that_starts_with_tools_or_a_key_is_stopped(env, scenario):
    connect(env)
    env.scenario(**scenario)
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 502 and body_of(response)["error"]["code"] == "plan_runner_unsafe"
    assert "echo" not in response.body.decode()


def test_text_before_the_init_event_is_refused_and_never_sent(env):
    connect(env)
    env.scenario(init_late="after_text")

    async def streamed():
        response = await dispatch(env, {"model": MODEL, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        return response.status_code, await read_stream(response)

    status, text = run(streamed())
    assert "echo" not in text and "plan_runner_unsafe" in text
    assert claude_code_runner.RUNNER.running("claude") == 0


def test_a_run_that_never_sends_the_init_event_is_refused(env):
    connect(env)
    env.scenario(init_late="always", partial=False)  # init never comes; the result does
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 502 and body_of(response)["error"]["code"] == "plan_runner_unsafe"
    assert "echo" not in response.body.decode()


# ------------------------------------------------------------------------------------------------ refusals

def test_a_usage_limit_is_a_named_429(env):
    connect(env)
    env.scenario(mode="rate_limit")
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 429 and body_of(response)["error"]["code"] == "plan_usage_limit_exceeded"
    assert "usage limit reached" not in response.body.decode()  # the gateway's words, never the binary's


def test_a_signed_out_binary_is_a_named_refusal_and_health_notes_it(env):
    connect(env)
    env.scenario(mode="logged_out")
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 503 and body_of(response)["error"]["code"] == "plan_connection_invalid"
    assert "Not logged in" not in response.body.decode()
    assert env.store.connection("claude")["last_error_code"] == "plan_connection_invalid"


def test_a_binary_that_dies_without_a_result_is_a_named_502(env):
    connect(env)
    env.scenario(mode="exit_early")
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 502 and body_of(response)["error"]["code"] == "plan_upstream_error"


# ------------------------------------------------------------------------------------------------ sessions

def test_a_later_turn_resumes_a_copy_of_the_session_and_reads_the_cache(env, monkeypatch):
    connect(env)
    seen = spy_receipts(monkeypatch)
    first = body_of(run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})))
    reply = first["choices"][0]["message"]["content"]
    second = run(dispatch(env, {"model": MODEL, "messages": [
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": reply}, {"role": "user", "content": "again"}]}))
    assert body_of(second)["choices"][0]["message"]["content"] == "echo: again"
    one, two = runs(env)
    old = one["argv"][one["argv"].index("--session-id") + 1]
    argv = two["argv"]
    assert argv[argv.index("--resume") + 1] == old and "--fork-session" in argv
    assert argv[argv.index("--session-id") + 1] != old
    assert two["stdin"][0]["message"]["content"] == [{"type": "text", "text": "again"}]  # only the new turn
    assert seen[-1].usage["cached_input_tokens"] > 0
    # A third turn continues from the second turn's session, not the first one.
    third = run(dispatch(env, {"model": MODEL, "messages": [
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": reply}, {"role": "user", "content": "again"},
        {"role": "assistant", "content": "echo: again"}, {"role": "user", "content": "more"}]}))
    assert third.status_code == 200
    argv3 = runs(env)[2]["argv"]
    assert argv3[argv3.index("--resume") + 1] == argv[argv.index("--session-id") + 1]


def test_the_conversation_key_takes_any_tool_text():
    """A tool's description is not checked for broken characters: they must not fail the request."""
    assert claude_code_runner._conversation_key([[{"description": "\ud800"}]], [("user", "hi")])


def _tiny_replay_png(red: int) -> str:
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = (bytes.fromhex("89504e470d0a1a0a") + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes([0, red, 0, 0]))) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode("ascii")


@pytest.mark.parametrize("surface", ["chat", "responses"])
@pytest.mark.parametrize("resumed", [False, True])
def test_rebuilt_picture_results_keep_order_and_original_turn_keys(surface, resumed):
    first, second = _tiny_replay_png(12), _tiny_replay_png(34)
    def url(data):
        return "data:image/png;base64," + data

    if surface == "chat":
        parts = [{"type": "text", "text": "before"},
                 {"type": "image_url", "image_url": {"url": url(first)}},
                 {"type": "text", "text": "between"},
                 {"type": "image_url", "image_url": {"url": url(second)}},
                 {"type": "text", "text": "after"}]
        payload = claude_code_runner._chat_payload({"messages": [{"role": "user", "content": "look"},
            {"role": "tool", "tool_call_id": "call1", "content": parts}]})
    else:
        parts = [{"type": "input_text", "text": "before"},
                 {"type": "input_image", "image_url": url(first)},
                 {"type": "input_text", "text": "between"},
                 {"type": "input_image", "image_url": url(second)},
                 {"type": "input_text", "text": "after"}]
        payload = claude_code_runner._responses_payload({"input": [{"role": "user", "content": "look"},
            {"type": "function_call_output", "call_id": "call1", "output": parts}]})
    turns = payload["turns"]
    assert turns[-1] == ("result", json.dumps(["call1", parts], sort_keys=True))
    original = list(turns)
    scope = ["fixture"]
    # The historical key is the chained hash of the original turn text, never the presentation.
    def old_digest(*parts):
        return hashlib.sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")).hexdigest()
    key = old_digest(scope)
    for role, text in turns:
        key = old_digest(key, role, text.strip())
    blocks = claude_code_runner._transcript_blocks(turns, resumed=resumed)
    pictures = [i for i, block in enumerate(blocks) if block["type"] == "image"]
    assert len(pictures) == 2
    a, b = pictures
    assert blocks[a] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": first}}
    assert blocks[b]["source"]["data"] == second
    assert "before" in blocks[a - 1]["text"] and "[picture 1]" in blocks[a - 1]["text"]
    assert "between" in blocks[b - 1]["text"] and "[picture 2]" in blocks[b - 1]["text"]
    assert "after" in blocks[b + 1]["text"]
    assert first not in "".join(p["text"] for p in blocks if p["type"] == "text")
    assert second not in "".join(p["text"] for p in blocks if p["type"] == "text")
    assert turns == original
    assert claude_code_runner._conversation_key(scope, turns) == key


@pytest.mark.parametrize("resumed", [False, True])
def test_rebuilt_plain_results_keep_legacy_blocks_and_bad_data_is_only_a_mark(resumed):
    plain = [{"type": "text", "text": "ordinary"},
             {"type": "text", "text": "https://example.test/picture.png"}]
    turns = [("user", "look"), ("result", json.dumps(["call1", plain], sort_keys=True))]
    header = ("The conversation went on" if resumed else "The conversation so far") + ", oldest turn first. Go on from the last result."
    texts = [header, *[f"[{role}]\n{text}" for role, text in turns]]
    assert claude_code_runner._transcript_blocks(turns, resumed=resumed) == [
        {"type": "text", "text": text} for text in (["\n\n".join(texts)] if resumed else texts)]
    bad = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!"}},
           {"type": "input_image", "image_url": "data:image/png;base64,abc"}]
    blocks = claude_code_runner._transcript_blocks([("result", json.dumps(["call2", bad]))], resumed=resumed)
    text = "".join(p["text"] for p in blocks)
    assert "[picture 1 unavailable]" in text and "[picture 2 unavailable]" in text
    assert "base64," not in text


def _picture(kind: str, size=(40, 30)) -> bytes:
    import io
    import random

    from PIL import Image

    noise = random.Random(5)
    out = io.BytesIO()
    picture = Image.frombytes("RGB", size, noise.randbytes(size[0] * size[1] * 3))
    picture.save(out, kind, **({"save_all": True, "append_images": [picture]} if kind == "MPO" else {}))
    return out.getvalue()


def test_a_picture_the_model_service_would_refuse_is_only_a_mark(monkeypatch):
    good = _tiny_replay_png(12)
    def blocks(url):
        parts = [{"type": "image_url", "image_url": {"url": url}}]
        return claude_code_runner._transcript_blocks([("result", json.dumps(["call", parts]))], resumed=True)
    assert [b["type"] for b in blocks("data:image/PNG;base64," + good)] == ["text", "image", "text"]
    assert blocks("data:image/PNG;base64," + good)[1]["source"]["media_type"] == "image/png"
    def b64(data):
        return base64.b64encode(data).decode("ascii")
    # The type is what the bytes are, not what the label says.
    for kind, media in (("PNG", "image/png"), ("JPEG", "image/jpeg"), ("GIF", "image/gif"), ("WEBP", "image/webp"),
                        ("MPO", "image/jpeg")):
        for label in ("image/png", "image/svg+xml"):
            assert blocks(f"data:{label};base64," + b64(_picture(kind)))[1]["source"]["media_type"] == media
    refused = [b"<html>502 Bad Gateway</html>", base64.b64decode("AAAA"), _picture("PNG")[:12], _picture("BMP"),
               _picture("PNG", (8001, 1)), *(whole[:len(whole) // 2] for whole in map(_picture, ("PNG", "JPEG", "WEBP")))]
    for data in refused:
        (text,) = blocks("data:image/png;base64," + b64(data))
        assert "[picture 1 unavailable]" in text["text"]
    assert blocks("data:image/png;base64," + b64(_picture("PNG", (8000, 1))))[1]["type"] == "image"
    with monkeypatch.context() as patch:
        patch.setattr(claude_code_runner, "_MAX_REPLAY_IMAGE_PIXELS", 40 * 30 - 1)
        assert [b["type"] for b in blocks("data:image/png;base64," + b64(_picture("PNG")))] == ["text"]
    monkeypatch.setattr(claude_code_runner, "_MAX_ONE_REPLAY_IMAGE_BYTES", len(good) - 1)
    assert [b["type"] for b in blocks("data:image/png;base64," + good)] == ["text"]


def _rebuilt_chat(env, *pictures, current=False):
    parts = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}} for data in pictures]
    return run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "look"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call1", "type": "function",
                                                               "function": {"name": "shot", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call1", "content": parts},
        *([] if current else [{"role": "user", "content": "look again"}])]}))


def _sent(entry):
    return entry["stdin"][0]["message"]["content"]


def test_new_tool_pictures_survive_replay_limits_and_keep_good_siblings(env, monkeypatch):
    connect(env)
    monkeypatch.setattr(claude_code_runner, "_MAX_ONE_REPLAY_IMAGE_BYTES", 1)
    data = _tiny_replay_png(12)
    assert _rebuilt_chat(env, data, current=True).status_code == 200
    assert [b["source"]["data"] for b in _sent(runs(env)[0]) if b["type"] == "image"] == [data]
    env.scenario(refuse_pictures=True)
    assert _rebuilt_chat(env, data, current=True).status_code >= 400
    env.scenario()
    monkeypatch.setattr(claude_code_runner, "_MAX_ONE_IMAGE_BYTES", len(data))
    assert _rebuilt_chat(env, data, "!!!", data * 4, current=True).status_code == 200
    sent = _sent(runs(env)[-1])
    assert [b["source"]["data"] for b in sent if b["type"] == "image"] == [data]
    text = "".join(b.get("text", "") for b in sent)
    assert "picture could not be read" in text and "picture too large to show" in text and "base64," not in text


def test_a_chat_whose_pictures_are_refused_goes_on_once_without_them(env):
    connect(env)
    env.scenario(refuse_pictures=True)
    response = _rebuilt_chat(env, _tiny_replay_png(1), _tiny_replay_png(2))
    assert response.status_code == 200 and body_of(response)["choices"][0]["message"]["content"]
    first, second = runs(env)
    assert [b["type"] for b in _sent(first)].count("image") == 2
    assert {b["type"] for b in _sent(second)} == {"text"}
    text = "".join(b["text"] for b in _sent(second))
    assert "[picture 1 not replayed]" in text and "[picture 2 not replayed]" in text and "base64," not in text


def _asked(*parts, surface="chat"):
    """A user message: each part is text, or the base64 of a picture (``png:``) or an address."""
    out = []
    for part in parts:
        url = "data:image/png;base64," + part[4:] if part.startswith("png:") else part if part.startswith("https:") else None
        if surface == "responses":
            out.append({"type": "input_image", "image_url": url} if url else {"type": "input_text", "text": part})
        else:
            out.append({"type": "image_url", "image_url": {"url": url}} if url else {"type": "text", "text": part})
    return {"role": "user", "content": out}


@pytest.mark.parametrize("surface", ["chat", "responses"])
def test_a_picture_in_a_message_and_the_text_message_after_it_are_answered(env, surface):
    connect(env)
    red, where = _tiny_replay_png(1), "https://example.test/a.png"
    first = _asked("look", "png:" + red, "and", where, surface=surface)
    def ask(messages):
        response = run(dispatch(env, {"model": MODEL, **({"input": messages, "store": False} if surface == "responses"
                                                        else {"messages": messages})},
                                **({"surface": "responses"} if surface == "responses" else {})))
        assert response.status_code == 200
        body = body_of(response)
        return body["choices"][0]["message"]["content"] if surface == "chat" else body["output"][0]["content"][0]["text"]
    reply = ask([first])
    assert _sent(runs(env)[0]) == [
        {"type": "text", "text": "look"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": red}},
        {"type": "text", "text": "and"},
        {"type": "image", "source": {"type": "url", "url": where}}]
    ask([first, {"role": "assistant", "content": reply}, {"role": "user", "content": "thanks"}])
    # The session holds the picture: only the new words go, on a copy of that session.
    assert _sent(runs(env)[1]) == [{"type": "text", "text": "thanks"}]
    assert "--resume" in runs(env)[1]["argv"]


@pytest.mark.parametrize("surface", ["chat", "responses"])
def test_an_answer_follows_the_schema_that_the_app_sent(env, surface):
    connect(env)
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    named = {"name": "reply", "strict": True, "schema": schema}
    body = {"messages": [{"role": "user", "content": "hi"}], "response_format": {"type": "json_schema", "json_schema": named}} \
        if surface == "chat" else {"input": "hi", "text": {"format": {"type": "json_schema", **named}}}
    response = run(dispatch(env, {"model": MODEL, **body}, surface=surface))
    assert response.status_code == 200
    reply = body_of(response)
    text = reply["choices"][0]["message"]["content"] if surface == "chat" else reply["output"][0]["content"][0]["text"]
    assert json.loads(text) == {"answer": "echo: hi"}  # the JSON alone, without the words that came before it
    argv = runs(env)[0]["argv"]
    assert json.loads(argv[argv.index("--json-schema") + 1]) == schema
    # With every tool denied by name the real binary (2.1.358) denies its own answer tool and answers in words.
    assert "--disallowedTools" not in argv and argv[argv.index("--tools") + 1] == ""


def test_words_are_not_passed_on_as_the_json_that_was_asked_for(env):
    connect(env)
    (env.tmp / "bin" / "claude").write_text(f"""#!{sys.executable}
import json, sys
sys.stdin.readline()
print(json.dumps({{"type": "system", "subtype": "init", "tools": ["StructuredOutput"], "mcp_servers": [], "apiKeySource": "none"}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": "I cannot.", "usage": {{}}}}))
""")
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}],
                                  "response_format": {"type": "json_object"}}))
    assert response.status_code == 502 and "I cannot." not in response.body.decode()


@pytest.mark.parametrize("fmt", [{"type": "grammar"}, {"type": "json_schema"}, {"type": "json_schema", "json_schema": {
    "schema": {"type": "nonsense"}}}, {"type": "json_schema", "json_schema": {"schema": {"$schema": 123}}}, {"type": "json_schema", "json_schema": {
    "schema": {"description": "x" * 100_001}}}])
def test_an_answer_format_that_cannot_be_kept_is_refused(env, fmt):
    connect(env)
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "response_format": fmt}))
    assert response.status_code == 400 and body_of(response)["error"]["param"] == "response_format"
    assert runs(env) == []


def test_a_pdf_goes_to_the_model_and_another_file_is_refused():
    pdf = "data:application/pdf;base64," + base64.b64encode(b"%PDF-1.4 made up").decode()
    def turns(data):
        found = claude_code_runner._chat_payload({"messages": [{"role": "user", "content": [
            {"type": "text", "text": "read"}, {"type": "file", "file": {"filename": "a.pdf", "file_data": data}}]}]})["turns"]
        claude_code_runner._check_turns(found, "messages")
        return found
    assert claude_code_runner._responses_payload({"input": [{"role": "user", "content": [
        {"type": "input_text", "text": "read"}, {"type": "input_file", "file_url": None, "file_data": pdf}]}]})["turns"] == turns(pdf)
    block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf.split(",")[1]}}
    assert claude_code_runner._transcript_blocks(turns(pdf), resumed=False) == [{"type": "text", "text": "read"}, block]
    later = claude_code_runner._transcript_blocks([*turns(pdf), ("assistant", "ok"), ("user", "more")], resumed=False)
    assert block in later and any("[file 1]" in part.get("text", "") for part in later)
    assert turns(pdf.replace(";base64", ";name=a.pdf;base64"))[0][0] == "user-parts"
    for data in ("data:text/plain;base64,YQ==", "data:application/pdf;base64,AAAA", "data:application/pdf;base64,JVBERi0xLjQ====",
                 None):
        with pytest.raises(claude_code_runner.RequestError):
            turns(data)


def test_an_older_picture_goes_along_when_a_chat_is_rebuilt_and_a_broken_one_is_a_mark(env):
    connect(env)
    good, broken = _tiny_replay_png(1), "AAAA"
    response = run(dispatch(env, {"model": MODEL, "messages": [
        _asked("one", "png:" + good, "png:" + broken), {"role": "assistant", "content": "seen elsewhere"},
        {"role": "user", "content": "and now?"}]}))
    assert response.status_code == 200
    sent = _sent(runs(env)[0])
    assert [b["source"]["data"] for b in sent if b["type"] == "image"] == [good]
    text = "".join(b["text"] for b in sent if b["type"] == "text")
    assert "[user]\none" in text and "[picture 1]" in text and "[picture 2 unavailable]" in text and "[user]\nand now?" in text


def test_a_message_whose_picture_the_service_refuses_is_answered_without_it(env):
    connect(env)
    env.scenario(refuse_pictures=True)
    assert run(dispatch(env, {"model": MODEL, "messages": [_asked("look", "png:" + _tiny_replay_png(1))]})).status_code == 200
    first, second = runs(env)
    assert [b["type"] for b in _sent(first)] == ["text", "image"]
    assert _sent(second) == [{"type": "text", "text": 'look"[picture 1 not replayed]"'}]


_DEAD_ADDRESS_BINARY = """#!{python}
import io, json, runpy, sys
line = sys.stdin.readline()
if "-p" in sys.argv and ("--resume" in sys.argv or '"type": "url"' in line):  # the session holds an address too
    session = sys.argv[sys.argv.index("--session-id") + 1]
    text = "API Error: 400 Unable to download the file. Please verify the URL and try again."
    print(json.dumps({{"type": "system", "subtype": "init", "session_id": session, "tools": [], "mcp_servers": [],
                      "apiKeySource": "none"}}))
    print(json.dumps({{"type": "assistant", "message": {{"model": "<synthetic>", "content": [{{"type": "text", "text": text}}]}},
                      "parent_tool_use_id": None, "error": "unknown"}}))
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "result": text,
                      "api_error_status": 400, "usage": {{}}}}))
    sys.exit(1)
sys.stdin = io.StringIO(line)
runpy.run_path({fake!r}, run_name="__main__")
"""


def test_a_chat_goes_on_when_the_address_of_a_picture_has_died(env):
    """The binary sends its whole session each time, so the service opens an old address again (seen with 2.1.358)."""
    connect(env)
    first = _asked("https://example.test/a.png", "png:" + _tiny_replay_png(1), "look")
    reply = body_of(run(dispatch(env, {"model": MODEL, "messages": [first]})))["choices"][0]["message"]["content"]
    (env.tmp / "bin" / "claude").write_text(_DEAD_ADDRESS_BINARY.format(python=sys.executable, fake=str(FAKE)))
    chat = [first, {"role": "assistant", "content": reply}, {"role": "user", "content": "and now?"}]
    assert run(dispatch(env, {"model": MODEL, "messages": chat})).status_code == 200
    rebuilt = runs(env)[-1]
    assert "--resume" not in rebuilt["argv"]
    assert [b["source"]["type"] for b in _sent(rebuilt) if b["type"] == "image"] == ["base64"]  # the other picture stays
    assert "[picture 1 unavailable]" in "".join(b.get("text", "") for b in _sent(rebuilt))
    # A new address that cannot be opened must be reported, even with an old one in the session.
    chat += [{"role": "assistant", "content": "ok"}, _asked("https://example.test/c.png", "and this?")]
    failed = run(dispatch(env, {"model": MODEL, "messages": chat}))
    assert failed.status_code == 400 and "image_url" in body_of(failed)["error"]["message"]


@pytest.mark.parametrize("part,field,mark", [
    ({"type": "input_image", "image_url": "https://example.test/a.png"}, "image_url", "picture"),
    ({"type": "input_file", "file_url": "https://example.test/a.pdf"}, "file_url", "file"),
])
def test_dead_tool_address_is_named_now_and_marked_in_history(env, part, field, mark):
    connect(env)
    (env.tmp / "bin" / "claude").write_text(_DEAD_ADDRESS_BINARY.format(python=sys.executable, fake=str(FAKE)))
    items = [{"role": "user", "content": "look"}, {"type": "function_call_output", "call_id": "c", "output": [part]}]
    request = {"model": MODEL, "input": items}
    failed = run(dispatch(env, request, surface="responses"))
    assert failed.status_code == 400 and field in body_of(failed)["error"]["message"]
    assert "example.test" not in failed.body.decode()
    items.extend([{"role": "assistant", "content": "ok"}, {"role": "user", "content": "go on"}])
    assert run(dispatch(env, request, surface="responses")).status_code == 200
    assert f"[{mark} 1 unavailable]" in "".join(b.get("text", "") for b in _sent(runs(env)[-1]))


def test_a_schema_nested_too_deep_is_refused_by_name():
    schema: dict = {"type": "object"}
    for _ in range(3000):
        schema = {"type": "object", "properties": {"x": schema}}
    with pytest.raises(claude_code_runner.RequestError):
        claude_code_runner._answer_schema({"type": "json_schema", "schema": schema}, param="text")


@pytest.mark.parametrize("label", ["DATA:image/png;base64,", "data:image/PNG;BASE64,", "data:image/png;charset=utf-8;base64,"])
def test_every_spelling_of_a_data_url_is_a_picture(label):
    data = _tiny_replay_png(1)
    turns = claude_code_runner._chat_payload({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": label + data}}]}]})["turns"]
    claude_code_runner._check_turns(turns, "messages")
    assert [b["source"]["data"] for b in claude_code_runner._transcript_blocks(turns, resumed=False)] == [data]


def test_all_pictures_of_the_newest_message_go_beyond_the_limits_for_older_ones(monkeypatch):
    data = [_tiny_replay_png(i) for i in range(12)]
    monkeypatch.setattr(claude_code_runner, "_MAX_REPLAY_IMAGE_BYTES", 1)
    monkeypatch.setattr(claude_code_runner, "_MAX_ONE_REPLAY_IMAGE_BYTES", 1)
    turns = claude_code_runner._chat_payload({"messages": [_asked(*("png:" + d for d in data))]})["turns"]
    claude_code_runner._check_turns(turns, "messages")
    assert [b["source"]["data"] for b in claude_code_runner._transcript_blocks(turns, resumed=False)] == data


def test_a_refused_chat_without_pictures_is_not_tried_again(env):
    connect(env)
    env.scenario(refuse_pictures=True, refuse_all=True)
    assert _rebuilt_chat(env, "!!!").status_code >= 400
    assert len(runs(env)) == 1
    # With pictures: one more try, and its refusal is the answer.
    assert _rebuilt_chat(env, _tiny_replay_png(1)).status_code >= 400
    assert len(runs(env)) == 3


def test_an_input_image_whose_address_is_an_object_is_a_picture_too():
    data = _tiny_replay_png(7)
    part = {"type": "input_image", "image_url": {"url": "data:image/png;base64," + data}}
    blocks = claude_code_runner._transcript_blocks([("result", json.dumps(["call", [part]]))], resumed=True)
    assert [b["type"] for b in blocks] == ["text", "image", "text"]
    assert blocks[1]["source"]["data"] == data
    assert "base64," not in "".join(b["text"] for b in blocks if b["type"] == "text")


def test_a_refused_picture_is_left_out_at_once_the_next_time(env):
    connect(env)
    env.scenario(refuse_pictures=True)
    assert _rebuilt_chat(env, _tiny_replay_png(1)).status_code == 200
    assert len(runs(env)) == 2
    claude_code_runner.RUNNER._sessions.clear()  # the chat is rebuilt from its start again
    assert _rebuilt_chat(env, _tiny_replay_png(1)).status_code == 200
    assert len(runs(env)) == 3
    assert {b["type"] for b in _sent(runs(env)[2])} == {"text"}
    # Another picture of the same chat is still sent.
    env.scenario()
    claude_code_runner.RUNNER._sessions.clear()
    assert _rebuilt_chat(env, _tiny_replay_png(1), _tiny_replay_png(2)).status_code == 200
    sent = [b["source"]["data"] for b in _sent(runs(env)[3]) if b["type"] == "image"]
    assert sent == [_tiny_replay_png(2)]


def test_a_chat_that_fails_without_its_pictures_too_marks_none(env):
    connect(env)
    env.scenario(refuse_all=True)
    assert _rebuilt_chat(env, _tiny_replay_png(1)).status_code >= 400
    env.scenario()
    assert _rebuilt_chat(env, _tiny_replay_png(1)).status_code == 200
    assert [b["type"] for b in _sent(runs(env)[-1])].count("image") == 1


def test_refused_pictures_are_bounded_in_both_directions():
    book = claude_code_runner._RefusedPictures(conversations=2, each=2)
    book.add("a", ["1", "2", "3"])
    assert book.of("a") == {"2", "3"}
    book.add("b", ["1"])
    book.add("c", ["1"])
    assert book.of("a") == frozenset() and book.of("b") == book.of("c") == {"1"}


def test_a_session_that_goes_while_pictures_are_read_keeps_its_end(env, monkeypatch):
    connect(env)
    runner = claude_code_runner.RUNNER
    turns = [("user", "look"), ("call", '["call1","shot",{}]'), ("result", '["call1", "done"]')]
    payload = {"turns": turns, "model": MODEL, "system": "s"}
    credential = SimpleNamespace(connection_id="c", generation=1, value=SimpleNamespace(home=env.home, workdir=env.tmp))
    first = run(runner._plan(KIND, payload, credential))
    runner._sessions.put(claude_code_runner._conversation_key(first.scope, turns[:2]), "s1", time.monotonic(), 60, None, "last")
    read = claude_code_runner._transcript_blocks
    monkeypatch.setattr(claude_code_runner, "_transcript_blocks",
                        lambda *args, **kwargs: (runner._sessions.clear(), read(*args, **kwargs))[1])
    plan = run(runner._plan(KIND, payload, credential))
    assert (plan.resume, plan.resume_at) == ("s1", "last")


def test_replayed_pictures_are_bounded_by_count_and_encoded_bytes(monkeypatch):
    data = [_tiny_replay_png(i) for i in range(10)]
    parts = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + image}} for image in data]
    turns = [("result", json.dumps(["call", parts], sort_keys=True))]
    blocks = claude_code_runner._transcript_blocks(turns, resumed=True)
    assert len(blocks) <= 17
    assert [p["source"]["data"] for p in blocks if p["type"] == "image"] == data[-8:]
    assert "[picture 1 not replayed]" in blocks[0]["text"]
    monkeypatch.setattr(claude_code_runner, "_MAX_REPLAY_IMAGE_BYTES", len(data[-1]))
    blocks = claude_code_runner._transcript_blocks(turns, resumed=True)
    assert [p["source"]["data"] for p in blocks if p["type"] == "image"] == data[-1:]


def test_pictures_are_read_away_from_the_event_loop_and_only_a_few_broken_ones(env, monkeypatch):
    import threading

    connect(env)
    readers = []

    def cut_off(_block):
        readers.append(threading.current_thread())
        return False

    monkeypatch.setattr(claude_code_runner, "_is_whole_picture", cut_off)
    assert _rebuilt_chat(env, *map(_tiny_replay_png, range(20))).status_code == 200
    # run() keeps the event loop on this thread: a slow picture must not hold up the other requests.
    assert readers and threading.current_thread() not in readers
    assert len(readers) == claude_code_runner._MAX_PICTURES_READ
    text = "".join(b["text"] for b in _sent(runs(env)[0]))
    assert "[picture 20 unavailable]" in text and "[picture 1 not replayed]" in text


def test_turns_another_model_answered_are_added_to_the_session_as_a_transcript(env):
    connect(env)
    messages = [{"role": "user", "content": "hi"}]
    reply = body_of(run(dispatch(env, {"model": MODEL, "messages": messages})))["choices"][0]["message"]["content"]
    messages += [{"role": "assistant", "content": reply}, {"role": "user", "content": "asked elsewhere"},
                 {"role": "assistant", "content": "answered elsewhere"}, {"role": "user", "content": "again"}]
    assert run(dispatch(env, {"model": MODEL, "messages": messages})).status_code == 200
    one, two = runs(env)
    assert two["argv"][two["argv"].index("--resume") + 1] == one["argv"][one["argv"].index("--session-id") + 1]
    # One block, however many turns: the plan's cache looks back only 20 blocks for what the session already sent.
    (part,) = two["stdin"][0]["message"]["content"]
    assert part["text"].split("\n\n")[1:] == [
        "[user]\nasked elsewhere", "[assistant]\nanswered elsewhere", "[user]\nagain"]


def test_an_expired_session_loses_its_file_and_nothing_outside_the_session_directory(env):
    connect(env)
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    (kept,) = session_files(env)
    session = kept.stem
    outside = env.tmp / "outside"
    outside.mkdir()
    (outside / f"{session}.jsonl").write_text("do not touch")  # same name, reached through a linked directory
    (env.home / "projects" / "linked").symlink_to(outside, target_is_directory=True)
    (env.home / f"{session}.jsonl").write_text("do not touch")  # same name, in the config home itself
    target = env.tmp / "target.txt"
    target.write_text("do not touch")
    (env.home / "projects" / "fake-project" / f"{uuid.uuid4()}.jsonl").symlink_to(target)
    book = claude_code_runner.RUNNER._sessions
    (key,) = list(book._entries)
    ttl = float(KIND.row["runner"]["session_ttl_seconds"])
    assert book.find(key, time.monotonic()) == session and kept.exists()  # still live: kept
    assert book.find(key, time.monotonic() + ttl + 5) is None
    assert not kept.exists()
    assert (outside / f"{session}.jsonl").read_text() == "do not touch"
    assert (env.home / f"{session}.jsonl").read_text() == "do not touch"
    assert target.read_text() == "do not touch"


def test_a_run_that_fails_leaves_no_session_file(env):
    connect(env)
    env.scenario(fail_after_write=True)
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 429
    assert session_files(env) == []  # the binary wrote it, but nothing can resume it


def test_the_session_book_deletes_a_file_when_a_session_is_dropped_replaced_or_pushed_out(tmp_path):
    home = tmp_path / "home"
    folder = home / "projects" / "p"
    folder.mkdir(parents=True)
    ids = [str(uuid.uuid4()) for _ in range(5)]
    for sid in ids:
        (folder / f"{sid}.jsonl").write_text("x")
    book = claude_code_runner._SessionBook(limit=2)
    book.put("a", ids[0], 0.0, 100.0, home)
    book.put("b", ids[1], 0.0, 100.0, home)
    book.put("c", ids[2], 0.0, 100.0, home)  # over the limit: "a" is pushed out
    assert not (folder / f"{ids[0]}.jsonl").exists() and (folder / f"{ids[1]}.jsonl").exists()
    book.drop("b")
    assert not (folder / f"{ids[1]}.jsonl").exists()
    book.put("c", ids[3], 0.0, 100.0, home)  # the key now names a newer session: the older file goes
    assert not (folder / f"{ids[2]}.jsonl").exists() and (folder / f"{ids[3]}.jsonl").exists()
    book.put("d", ids[4], 1.0, 5.0, home)
    book.sweep(50.0)  # "d" expired at 6; "c" lasts to 100
    assert not (folder / f"{ids[4]}.jsonl").exists() and (folder / f"{ids[3]}.jsonl").exists()
    book.clear()
    assert not (folder / f"{ids[3]}.jsonl").exists()


def test_the_first_run_after_a_restart_clears_only_old_files_of_the_gateway_s_own_folder(env, monkeypatch):
    connect(env)
    monkeypatch.setattr(claude_code_runner.RUNNER, "_swept", set())
    ttl = float(KIND.row["runner"]["session_ttl_seconds"])
    workdir = cli_sign_in.runner_handle(KIND, env.store.state_dir()).workdir
    own = env.home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workdir))
    other = env.home / "projects" / "-home-someone-code"
    own.mkdir(parents=True)
    other.mkdir()

    def file(folder: Path, name: str, age: float) -> Path:
        path = folder / name
        path.write_text("x")
        os.utime(path, (time.time() - age,) * 2)
        return path

    stale = file(own, f"{uuid.uuid4()}.jsonl", 2 * ttl + 60)
    kept = [file(own, f"{uuid.uuid4()}.jsonl", ttl + 60), file(own, "notes.jsonl", 9 * ttl),
            file(other, f"{uuid.uuid4()}.jsonl", 9 * ttl)]
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert not stale.exists() and all(path.exists() for path in kept)

    linked = env.home / "projects" / "-linked"
    linked.symlink_to(other)
    claude_code_runner._delete_stale_session_files(env.home, Path("/linked"), ttl)
    assert kept[-1].exists()  # a folder that is a link is left alone


def test_a_session_id_that_is_not_a_uuid_deletes_nothing(tmp_path):
    home = tmp_path / "home"
    (home / "projects" / "p").mkdir(parents=True)
    (home / "projects" / "p" / "keep.jsonl").write_text("x")
    book = claude_code_runner._SessionBook()
    book.put("a", "*", 0.0, 100.0, home)
    book.put("b", "../projects/p/keep", 0.0, 100.0, home)
    book.clear()
    assert (home / "projects" / "p" / "keep.jsonl").exists()


def test_sessions_never_cross_callers(env):
    connect(env)
    first = body_of(run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})))
    reply = first["choices"][0]["message"]["content"]
    identity, access = granted(app_id="app_other", key_hash="sha256:other")
    run(dispatch(env, {"model": MODEL, "messages": [
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": reply}, {"role": "user", "content": "again"}]},
        identity=identity, access=access))
    second = runs(env)[1]
    assert "--resume" not in second["argv"]
    texts = [block["text"] for block in second["stdin"][0]["message"]["content"]]
    assert texts[1:] == ["[user]\nhi", f"[assistant]\n{reply}", "[user]\nagain"]  # the turns as a transcript


def test_an_edited_history_starts_a_new_session(env):
    connect(env)
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    run(dispatch(env, {"model": MODEL, "messages": [
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": "something else"},
        {"role": "user", "content": "again"}]}))
    assert "--resume" not in runs(env)[1]["argv"]


def test_a_lost_session_falls_back_to_a_new_one(env):
    connect(env)
    first = body_of(run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})))
    for path in (env.home / "projects" / "fake-project").iterdir():
        path.unlink()
    second = run(dispatch(env, {"model": MODEL, "messages": [
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": first["choices"][0]["message"]["content"]},
        {"role": "user", "content": "again"}]}))
    assert second.status_code == 200 and body_of(second)["choices"][0]["message"]["content"] == "echo: again"
    tried, fresh = runs(env)[1:]
    assert "--resume" in tried["argv"] and "--resume" not in fresh["argv"]
    assert claude_code_runner.RUNNER.running("claude") == 0


def session_files(env) -> list[Path]:
    return sorted((env.home / "projects").glob("*/*.jsonl"))


def test_the_binary_may_finish_its_session_file_after_the_result(env):
    connect(env)
    env.scenario(write_after_result=0.5)  # prints the result, then writes the file and exits by itself
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 200
    assert len(session_files(env)) == 1  # not cut short by a SIGTERM sent at the result
    assert claude_code_runner.RUNNER.running("claude") == 0


def test_a_binary_that_will_not_exit_after_the_result_is_still_ended(env):
    connect(env)
    env.scenario(write_after_result=60)
    started = time.monotonic()
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 200
    budgets = transport_budgets.section("plan_runner")
    assert time.monotonic() - started < budgets["exit_wait_seconds"] + budgets["kill_grace_seconds"] + 5
    assert session_files(env) == []  # it never finished the file; it was ended, not waited for


# ------------------------------------------------------------------------------------------------ lifetime

def test_cancel_kills_the_process_group(env):
    connect(env)
    env.scenario(mode="hang")

    async def scenario():
        gone = asyncio.Event()
        task = asyncio.create_task(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
                                            disconnected=gone))
        for _ in range(200):
            if (env.home / "hang.json").exists():
                break
            await asyncio.sleep(0.05)
        pids = json.loads((env.home / "hang.json").read_text())
        assert alive(pids["pid"]) and alive(pids["child"])
        gone.set()
        response = await task
        return response, pids

    response, pids = run(scenario())
    assert response.status_code == 499
    for _ in range(100):
        if not alive(pids["pid"]) and not alive(pids["child"]):
            break
        import time
        time.sleep(0.05)
    assert not alive(pids["pid"]) and not alive(pids["child"])
    assert claude_code_runner.RUNNER.running("claude") == 0


def test_a_run_past_its_time_limit_is_stopped(env):
    connect(env)
    env.scenario(mode="hang")
    response = run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
                            kind=with_runner(timeout_seconds=1)))
    assert response.status_code == 504 and body_of(response)["error"]["code"] == "plan_upstream_timeout"
    pids = json.loads((env.home / "hang.json").read_text())
    assert not alive(pids["pid"]) and not alive(pids["child"])
    assert claude_code_runner.RUNNER.running("claude") == 0


def test_runs_over_the_cap_are_refused_by_name(env):
    connect(env)
    env.scenario(mode="hang")
    kind = with_runner(max_concurrent=1, timeout_seconds=5)

    async def scenario():
        gone = asyncio.Event()
        first = asyncio.create_task(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "1"}]},
                                             kind=kind, disconnected=gone))
        for _ in range(200):
            if (env.home / "hang.json").exists():
                break
            await asyncio.sleep(0.05)
        second = await dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "2"}]}, kind=kind)
        gone.set()
        await first
        return second

    second = run(scenario())
    assert second.status_code == 429 and body_of(second)["error"]["code"] == "plan_runner_busy"
    assert len(runs(env)) == 1
    assert claude_code_runner.RUNNER.running("claude") == 0


# ------------------------------------------------------------------------------------------------ secrets

def test_no_token_or_email_reaches_logs_receipts_or_views(env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    seen = spy_receipts(monkeypatch)
    view = connect(env)
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    env.scenario(mode="logged_out")
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    run(env.service.refresh_models("claude"))
    texts = [caplog.text, json.dumps(view, default=str), json.dumps(run(env.service.status()), default=str)]
    texts += [json.dumps({"usage": receipt.usage, "metadata": receipt.metadata, "cost": receipt.cost}, default=str)
              for receipt in seen]
    for text in texts:
        assert SECRET not in text and "sk-ant" not in text and EMAIL not in text


def test_model_discovery_reads_only_model_rows(env):
    connect(env)
    models = run(env.service.refresh_models("claude"))
    assert models == {"claude-test-opus": ["low", "medium", "high", "xhigh", "max"], "claude-test-haiku": ["low", "medium", "high"]}
    discovery = [call for call in calls(env) if call.get("stdin") and call["stdin"][0].get("type") == "control_request"]
    assert discovery and "--tools" in discovery[-1]["argv"]


# ------------------------------------------------------------------------------------------------ real ingresses

@pytest.mark.parametrize("path,body", [
    ("/v1/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}),
    ("/v1/responses", {"model": MODEL, "input": "hi"}),
    ("/v1/messages", {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}),
])
@pytest.mark.parametrize("stream", [False, True])
def test_each_public_route_reaches_the_plan_and_refuses_without_the_grant(env, monkeypatch, path, body, stream):
    import proxy
    from fastapi.testclient import TestClient
    from tests.support.fake_upstream.route_dispatch import loopback_sender

    connect(env)
    sid = KIND.model_prefix
    services = {sid: {"id": sid, "enabled": True, "config": {
        "credential_source": {"kind": "cli-session", "connection_id": "claude-owner"},
        "request_protocol": KIND.protocol, "billing_mode": "plan", "models": []}}}
    snapshot = registry_snapshot.build({"services": services}, registry_snapshot.BundledRelease({}), generation=1,
                                       connection_models={"claude-owner": {"models": dict(env.store.connection("claude")["efforts"])}})
    monkeypatch.setattr(proxy, "GATEWAY_REGISTRY_PROVIDER", registry_snapshot.Provider(snapshot))
    monkeypatch.setattr(proxy, "SUBSCRIPTIONS", env.service)
    monkeypatch.setattr(proxy, "_forward_chat_completions", loopback_sender(proxy.app))

    def post(connections):
        plan = acc.plan_for("plan_app", connections=connections)
        with acc.authenticated(acc.identity(plan, person_id="usr_app")):
            return TestClient(proxy.app).post(path, json={**body, "stream": stream},
                                              headers={"authorization": "Bearer k", "x-api-key": "k"})

    refused = post([])
    assert refused.status_code == 403, refused.text
    assert runs(env) == []
    served = post(["claude-owner"])
    assert served.status_code == 200, served.text
    # A stream carries the answer in pieces (the fake sends "echo" then ": hi").
    assert ("echo" in served.text and ": hi" in served.text) if stream else "echo: hi" in served.text
    assert len(runs(env)) == 1


# --------------------------------------------------------------------------------------- plan usage windows

USAGE_NOW = 1_800_000_000
USAGE_WINDOWS = {"five_hour": {"utilization": 0.05, "resetsAt": USAGE_NOW + 300},
                 "seven_day": {"utilization": 0.83, "resetsAt": USAGE_NOW + 7000}}
USAGE_SNAPSHOT = {"captured_at": USAGE_NOW, "windows": [
    {"used_percent": 5.0, "window_minutes": 300, "resets_at": USAGE_NOW + 300,
     "id": "five_hour", "scope": "Account", "source": "runner", "captured_at": USAGE_NOW},
    {"used_percent": 83.0, "window_minutes": 10080, "resets_at": USAGE_NOW + 7000,
     "id": "seven_day", "scope": "Account", "source": "runner", "captured_at": USAGE_NOW}]}


def usage_limits(env):
    return run(env.service.status_one("claude")).get("usage_limits")


def usage_request(env, *, stream=False):
    async def request():
        response = await dispatch(env, {"model": MODEL, "stream": stream,
                                       "messages": [{"role": "user", "content": "hi"}]})
        if stream and hasattr(response, "body_iterator"):
            await read_stream(response)
        return response
    return run(request())


@pytest.mark.parametrize("stream", [False, True])
def test_runner_records_last_usage_windows_for_the_connection(env, monkeypatch, stream):
    connect(env)
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(rate_limit_events=[
        {"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.01, "resetsAt": USAGE_NOW}}},
        {"status": "allowed_warning", "unifiedWindows": USAGE_WINDOWS}])
    assert usage_request(env, stream=stream).status_code == 200
    assert usage_limits(env) == USAGE_SNAPSHOT
    row = env.store.connection("claude")
    assert row["usage"] == {**USAGE_SNAPSHOT, "generation": row["generation"]}


def test_runner_without_usage_keeps_the_last_reading_and_writes_nothing(env, monkeypatch):
    connect(env)
    env.store.record_usage("claude", USAGE_SNAPSHOT)
    writes = []
    monkeypatch.setattr(env.store, "record_usage", lambda *args: writes.append(args))
    env.scenario()
    assert usage_request(env).status_code == 200
    assert usage_limits(env) == USAGE_SNAPSHOT
    assert writes == []


@pytest.mark.parametrize("bad", [
    {"utilization": -0.1, "resetsAt": USAGE_NOW},
    {"utilization": "bad", "resetsAt": USAGE_NOW},
    {"utilization": float("nan"), "resetsAt": USAGE_NOW},
    {"utilization": float("inf"), "resetsAt": USAGE_NOW},
    {"utilization": 10.01, "resetsAt": USAGE_NOW},
    *[{"utilization": 0.1, "resetsAt": reset} for reset in
      ["soon", "1800000000", 1800000000.0, True, 0, -1, USAGE_NOW + 366 * 86400 + 1]],
    None, [],
])
def test_runner_drops_bad_usage_windows_without_failing(env, monkeypatch, bad):
    connect(env)
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(rate_limit_events=[{"status": "allowed", "unifiedWindows": {
        "five_hour": bad, "seven_day": USAGE_WINDOWS["seven_day"],
        "unknown_window": {"utilization": 0.1, "resetsAt": USAGE_NOW}}}])
    assert usage_request(env).status_code == 200
    assert usage_limits(env) == {"captured_at": USAGE_NOW, "windows": USAGE_SNAPSHOT["windows"][1:]}


@pytest.mark.parametrize("stream", [False, True])
def test_runner_usage_limit_still_refuses_and_records_usage(env, monkeypatch, stream):
    connect(env)
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(mode="rate_limit", rate_limit_events=[{"status": "rejected", "unifiedWindows": USAGE_WINDOWS}])
    response = usage_request(env, stream=stream)
    assert response.status_code == 429
    assert body_of(response)["error"]["code"] == "plan_usage_limit_exceeded"
    assert usage_limits(env) == USAGE_SNAPSHOT


@pytest.mark.parametrize("window_id", ["seven_day_overage_included", "seven_day_opus", "seven_day_sonnet"])
def test_runner_records_other_known_weekly_windows_and_over_limit_use(env, monkeypatch, window_id):
    connect(env)
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(rate_limit_events=[{"unifiedWindows": {
        window_id: {"utilization": 1.2, "resetsAt": USAGE_NOW}}}])
    assert usage_request(env).status_code == 200
    models = {"seven_day_opus": {"models": "Opus"}, "seven_day_sonnet": {"models": "Sonnet"}}.get(window_id, {})
    assert usage_limits(env) == {"captured_at": USAGE_NOW, "windows": [
        {"used_percent": 120.0, "window_minutes": 10080, "resets_at": USAGE_NOW, **models, "id": window_id,
         "scope": "Model" if models else "Overage", "source": "runner", "captured_at": USAGE_NOW}]}


@pytest.mark.parametrize("last_info", [{}, {"unifiedWindows": {}}, {"unifiedWindows": []}, None])
def test_runner_a_later_event_without_usable_windows_keeps_this_runs_earlier_reading(env, monkeypatch, last_info):
    connect(env)
    env.store.record_usage("claude", {"captured_at": 1, "windows": [
        {"used_percent": 1.0, "window_minutes": 300, "resets_at": 2}]})
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(rate_limit_events=[{"unifiedWindows": USAGE_WINDOWS}, last_info])
    assert usage_request(env).status_code == 200
    assert usage_limits(env)["windows"] == USAGE_SNAPSHOT["windows"]


def test_runner_usage_store_failure_never_fails_the_answer(env, monkeypatch):
    connect(env)
    def broken(*args):
        raise sqlite3.OperationalError("unavailable")
    monkeypatch.setattr(env.store, "record_usage", broken)
    env.scenario(rate_limit_events=[{"unifiedWindows": USAGE_WINDOWS}])
    assert usage_request(env).status_code == 200


def test_runner_identical_usage_readings_reuse_the_note_dedupe(env, monkeypatch):
    connect(env)
    writes = []
    keep = env.store.record_usage
    monkeypatch.setattr(env.store, "record_usage", lambda *args: writes.append(args) or keep(*args))
    # One clock reading: under load the two requests can straddle a second, and a new capture time is a new reading.
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(rate_limit_events=[{"unifiedWindows": USAGE_WINDOWS}])
    assert usage_request(env).status_code == 200
    assert usage_request(env).status_code == 200
    assert len(writes) == 1
    assert writes[0][0] == "claude-owner"


def test_runner_reading_names_the_sign_in_and_a_late_earlier_one_is_refused(env, monkeypatch):
    connect(env)
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(rate_limit_events=[{"unifiedWindows": USAGE_WINDOWS}])
    assert usage_request(env).status_code == 200
    row = env.store.connection("claude")
    assert row["usage"]["generation"] == row["generation"]
    env.store.record_usage("claude", {"captured_at": USAGE_NOW - 1, "generation": row["generation"], "windows": [
        {"used_percent": 1.0, "window_minutes": 300, "resets_at": USAGE_NOW}]})
    assert usage_limits(env) == USAGE_SNAPSHOT


def test_usage_window_identity_and_fields_are_provider_data():
    mappings = [
        {"key": "base", "id": "account", "scope": "Account", "window_minutes": 90,
         "used_field": "percent", "reset_field": "reset", "scale": 1},
        {"key": "extra", "id": "overage", "scope": "Overage", "window_minutes": 90,
         "used_field": "percent", "reset_field": "reset", "scale": 1},
    ]
    result = claude_code_runner._usage_snapshot(
        {key: {"percent": 25, "reset": USAGE_NOW + 100} for key in ("base", "extra")},
        now=USAGE_NOW, mappings=mappings)
    assert [w["id"] for w in result["windows"]] == ["account", "overage"]
    assert [w["scope"] for w in result["windows"]] == ["Account", "Overage"]
    assert all(w["used_percent"] == 25 and w["window_minutes"] == 90 for w in result["windows"])


@pytest.mark.parametrize("stream", [False, True])
def test_chat_request_preserves_distinct_weekly_window_identity_in_owner_status(env, monkeypatch, stream):
    connect(env)
    monkeypatch.setattr(claude_code_runner.time, "time", lambda: USAGE_NOW)
    env.scenario(rate_limit_events=[{"status": "allowed", "unifiedWindows": {
        "seven_day": {"utilization": 0.25, "resetsAt": USAGE_NOW + 7000},
        "seven_day_overage_included": {"utilization": 0.50, "resetsAt": USAGE_NOW + 7000},
        "seven_day_opus": {"utilization": 0.75, "resetsAt": USAGE_NOW + 7000}}}])
    assert usage_request(env, stream=stream).status_code == 200
    windows = usage_limits(env)["windows"]
    assert [(window["id"], window["scope"], window["used_percent"]) for window in windows] == [
        ("seven_day", "Account", 25.0), ("seven_day_overage_included", "Overage", 50.0),
        ("seven_day_opus", "Model", 75.0)]
    assert all(window["window_minutes"] == 10080 and window["source"] == "runner"
               and window["captured_at"] == USAGE_NOW for window in windows)
    assert windows[2]["models"] == "Opus"


# ----------------------------------------------------------- the plan's numbers of now, and the end of its sign-in

def in_an_hour(hours=1) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + hours * 3600))


def limits(models=(), **used) -> dict:
    """`rate_limits` as Claude Code 2.1.354 answers: a limit the plan has not got is null."""
    def row(percent, resets_at):
        return {"utilization": percent, "resets_at": resets_at}
    return {"five_hour": None, "seven_day": None, "seven_day_opus": None, "seven_day_sonnet": None, "cinder_cove": None,
            "extra_usage": {"is_enabled": False, "utilization": None}, "spend": {"percent": 0, "limit": None},
            **{key: row(*value) for key, value in used.items()},
            "model_scoped": [{"display_name": name, **row(*value)} for name, *value in models]}


def look(env) -> dict:
    """The owner opens the page, and the look at the plan that starts beside it ends."""
    async def opened():
        first = (await env.service.status())[0]
        for task in list(env.service._looking.values()):
            await task
        return first, await env.service.status_one("claude")
    return run(opened())


def asked(env) -> list[str]:
    return [line["request"]["subtype"] for call in calls(env) for line in call.get("stdin", []) if line["type"] == "control_request"]


def test_the_page_gets_every_limit_as_the_program_reads_it_now(env):
    connect(env)
    soon, later = in_an_hour(2), in_an_hour(50)
    env.scenario(rate_limits=limits(five_hour=(41, soon), seven_day=(90, later), seven_day_sonnet=("bad", later),
                                    models=[("Fable", 55, later), ("", 7, later), (None, 7, later)]))
    first, view = look(env)
    assert first["usage_read"] == "reading" and "usage_limits" not in first  # the page did not wait for the program
    assert view["usage_read"] == "read"
    shown = {w["id"]: (w["used_percent"], w["window_minutes"], w.get("models"), w["resets_at"] is not None)
             for w in view["usage_limits"]["windows"]}
    assert shown == {"five_hour": (41, 300, None, True), "seven_day": (90, 10080, None, True),
                     "seven_day_fable": (55, 10080, "Fable", True)}
    assert not runs(env)  # no message went to the plan


def test_a_limit_the_plan_no_longer_has_leaves_the_page(env):
    connect(env)
    env.scenario(rate_limits=limits(five_hour=(41, in_an_hour()), seven_day=(50, in_an_hour(50))))
    look(env)
    env.scenario(rate_limits=limits(seven_day=(51, in_an_hour(50))))
    env.service._looked.clear()
    assert [w["id"] for w in look(env)[1]["usage_limits"]["windows"]] == ["seven_day"]


def test_the_program_is_asked_once_in_five_minutes_however_often_the_page_reads(env):
    connect(env)
    env.scenario(rate_limits=limits(five_hour=(41, in_an_hour())))
    look(env), look(env)
    assert asked(env).count("get_usage") == 1
    at = time.time() + 301
    env.service._clock = lambda: at
    look(env)
    assert asked(env).count("get_usage") == 2


def test_a_plan_that_gives_no_numbers_keeps_the_last_ones_and_says_so(env):
    connect(env)
    env.scenario(rate_limits=limits(five_hour=(41, in_an_hour())))
    _, before = look(env)
    env.scenario(rate_limits=None)
    env.service._looked.clear()
    _, view = look(env)
    assert view["usage_limits"] == before["usage_limits"] and view["usage_read"] == "no_answer"
    # A new sign-in starts without the old one's silence.
    env.scenario(rate_limits=limits(five_hour=(5, in_an_hour())))
    connect(env)
    first, view = look(env)
    assert (first["usage_read"], view["usage_read"]) == ("reading", "read")


def test_only_the_question_for_the_numbers_may_use_the_network_beyond_the_run(env):
    connect(env)
    env.scenario(rate_limits=limits(five_hour=(41, in_an_hour())))
    look(env)
    run(dispatch(env, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}))
    switch = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"
    question = [c["env"] for c in calls(env) if '"get_usage"' in json.dumps(c.get("stdin", []))]
    others = [c["env"] for c in calls(env) if '"get_usage"' not in json.dumps(c.get("stdin", []))]
    assert question and all(not e[switch] and e["DISABLE_TELEMETRY"] == e["DISABLE_ERROR_REPORTING"] == "1" for e in question)
    assert others and all(e[switch] == "1" for e in others)


def test_an_old_sign_in_s_silence_is_not_said_of_a_new_one(env):
    connect(env)
    env.scenario(rate_limits=None)
    assert look(env)[1]["usage_read"] == "no_answer"
    connect(env)
    assert run(env.service.status_one("claude"))["usage_read"] == "read"


@pytest.mark.parametrize("broken", ["_check_sign_in", "_read_usage"])
def test_a_look_that_breaks_does_not_leave_the_page_asking(env, monkeypatch, broken):
    async def breaks(_row):
        raise RuntimeError("broken")
    connect(env)
    monkeypatch.setattr(env.service, broken, breaks)
    _, view = look(env)
    assert (view["status"], view["usage_read"]) == ("connected", "no_answer")


def test_an_answer_that_names_one_limit_keeps_the_others_with_their_own_time(env, monkeypatch):
    connect(env)
    env.scenario(rate_limits=limits(five_hour=(41, in_an_hour()), seven_day=(50, in_an_hour(50))))
    _, view = look(env)
    read_at = view["usage_limits"]["captured_at"]
    reset = view["usage_limits"]["windows"][1]["resets_at"]
    env.store.record_usage("claude", {"captured_at": read_at + 60, "generation": view["generation"], "windows": [
        {"id": "seven_day", "used_percent": 51, "window_minutes": 10080, "resets_at": reset, "captured_at": read_at + 60}]})
    windows = {w["id"]: w for w in env.store.connection("claude")["usage"]["windows"]}
    assert (windows["seven_day"]["used_percent"], windows["five_hour"]["used_percent"]) == (51, 41)
    assert windows["five_hour"]["captured_at"] == read_at
    # A limit that reset since is not carried on.
    env.store.record_usage("claude", {"captured_at": read_at + 7200, "generation": view["generation"], "windows": [
        {"id": "seven_day", "used_percent": 52, "window_minutes": 10080, "resets_at": reset, "captured_at": read_at + 7200}]})
    assert [w["id"] for w in env.store.connection("claude")["usage"]["windows"]] == ["seven_day"]


def test_the_end_of_the_sign_in_is_known_from_the_start_and_follows_the_program(env):
    days = 24
    env.scenario(auth={"loginExpiresAt": in_an_hour(30 * days)})
    view = connect(env)
    assert abs(view["sign_in_ends_at"] - time.time() - 30 * 86400) < 60 and view["sign_in_ends_soon"] is False
    env.scenario(auth={"loginExpiresAt": in_an_hour(6 * days)})
    assert look(env)[1]["sign_in_ends_soon"] is True
    env.scenario(auth={"loginExpiresAt": "soon"})
    env.service._looked.clear()
    assert "sign_in_ends_at" not in look(env)[1]


def test_signing_in_again_before_the_end_opens_a_real_sign_in(env):
    env.scenario(auth={"loginExpiresAt": in_an_hour(30 * 24)})
    connect(env)
    env.scenario(auth={"loginExpiresAt": in_an_hour(6 * 24)})

    async def again():
        started = await env.service.start("owner_1", "claude", session=None)
        await env.service.close()
        return started
    assert run(again())["authorize_url"].startswith("https://claude.ai/oauth/authorize")
    assert env.store.connection("claude")["status"] == "connected"  # leaving it unfinished changes nothing


def test_opening_the_page_finds_a_sign_in_that_ended(env):
    connect(env)
    changes = []
    env.service.changed = lambda: changes.append(1)
    env.scenario(auth={"loggedIn": False})
    _, view = look(env)
    assert (view["status"], view["reconnect_reason"]) == ("needs_reconnect", "refresh_refused") and changes == [1]
    assert "get_usage" not in asked(env) and "usage_read" not in view
    # Signing in again brings it back.
    env.scenario()
    assert connect(env)["status"] == "connected"


def test_a_program_that_says_signed_out_for_a_moment_ends_nothing(env, monkeypatch):
    connect(env)
    answers = iter([False, True])  # its sign-in file was half written when it was first asked

    async def check(_ctx):
        return {"signed_in": next(answers), "ends_at": None}
    monkeypatch.setattr(env.service.mechanisms[KIND.mechanism], "check", check)
    assert look(env)[1]["status"] == "connected" and next(answers, None) is None


@pytest.mark.parametrize("says", [None, "no", 0])
def test_an_answer_that_does_not_say_signed_out_ends_nothing(env, says):
    connect(env)
    env.scenario(auth={"loggedIn": says})
    assert look(env)[1]["status"] == "connected"


def test_a_program_that_cannot_be_asked_ends_nothing(env, monkeypatch):
    connect(env)
    monkeypatch.setenv(cli_sign_in.BIN_DIR_ENV, str(env.tmp / "nowhere"))
    monkeypatch.setitem(KIND.row["runner"], "search_dirs", [])
    monkeypatch.setenv("PATH", str(env.tmp / "nowhere"))
    assert look(env)[1]["status"] == "connected"


def test_a_late_check_cannot_end_a_newer_sign_in(env):
    connect(env)
    old = env.store.connection("claude")
    connect(env)
    env.scenario(auth={"loggedIn": False})
    assert run(env.service._check_sign_in(old)) is False
    assert env.store.connection("claude")["status"] == "connected"


def test_after_the_sign_in_ended_an_app_hears_why_and_the_plan_is_not_tried_again(env):
    connect(env)
    env.scenario(mode="logged_out", auth={"loggedIn": False})
    ask = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}

    async def first():
        response = await dispatch(env, ask)
        for task in list(env.service._looking.values()):
            await task
        return response
    assert body_of(run(first()))["error"]["code"] == "plan_connection_invalid"
    assert env.store.connection("claude")["status"] == "needs_reconnect"
    tried = len(runs(env))
    response = run(dispatch(env, ask))
    assert response.status_code == 503 and body_of(response)["error"] == {
        "code": "plan_connection_invalid", "message": "The gateway's Claude sign-in ended. The owner needs to sign in again."}
    assert len(runs(env)) == tried


@pytest.mark.parametrize("change", [{"every_seconds": 5}, {"at": []}, {"windows": [{"key": "five_hour"}]}, {"model_windows": {}}, {"surprise": 1}, {"request": {}}, {"env": {"A": 1}}, {"env": []}])
def test_a_wrong_usage_read_row_is_refused_at_load(change):
    runner = {**KIND.row["runner"], "usage_read": {**KIND.row["runner"]["usage_read"], **change}}
    with pytest.raises(ValueError, match="usage_read"):
        claude_code_runner.RUNNER.validate({**KIND.row, "runner": runner}, source="test")


def test_a_broken_file_in_an_old_tool_result_is_a_mark_and_not_its_bytes():
    for part in ({"type": "file", "file": {"file_data": "data:application/pdf;base64,JVBE"}},
                 {"type": "input_file", "file_data": "data:application/pdf;base64,JVBE"}):
        blocks = claude_code_runner._transcript_blocks(
            [("result", json.dumps(["c1", [part, {"type": "text", "text": "a"}]]))], resumed=False)
        said = blocks[-1]["text"].split("\n", 1)[1]
        assert "file 1 unavailable" in said and "JVBE" not in said
        assert json.loads(said)[0] == "c1" and json.loads(said)[1][1] == {"type": "text", "text": "a"}


def test_user_file_url_is_a_document_and_only_web_addresses_are_sent(env):
    connect(env)
    url = "http://example.test/report.pdf"
    part = {"type": "input_file", "file_url": url}
    request = {"model": MODEL, "input": [{"role": "user", "content": [part]}]}
    assert run(dispatch(env, request, surface="responses")).status_code == 200
    assert _sent(runs(env)[0]) == [{"type": "document", "source": {"type": "url", "url": url}}]
    part["file_url"] = "file:///file.pdf"
    failed = run(dispatch(env, request, surface="responses"))
    assert failed.status_code == 400 and body_of(failed)["error"]["param"] == "file_url"
    assert len(runs(env)) == 1


@pytest.mark.parametrize("surface", ["chat", "responses"])
def test_non_strict_answers_still_require_json_but_may_differ_from_the_schema(env, surface):
    connect(env)
    fmt = {"name": "reply", "schema": {"type": "object", "required": ["absent"]}}
    request = ({"messages": [{"role": "user", "content": "hi"}],
                "response_format": {"type": "json_schema", "json_schema": fmt}} if surface == "chat"
               else {"input": "hi", "text": {"format": {"type": "json_schema", "strict": False, **fmt}}})
    request["model"] = MODEL
    assert run(dispatch(env, request, surface=surface)).status_code == 200
    env.scenario(schema_answer="plain words")
    failed = run(dispatch(env, request, surface=surface))
    assert failed.status_code == 502 and body_of(failed)["error"]["code"] == "plan_answer_schema_mismatch"


def test_answer_reference_is_checked_before_and_after_the_run(env):
    connect(env)
    schema = {"type": "object", "$defs": {"value": {"type": "string"}},
              "properties": {"answer": {"$ref": "#/$defs/value"}}, "required": ["answer"]}
    request = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}],
               "response_format": {"type": "json_schema", "json_schema": {"name": "reply", "strict": True, "schema": schema}}}
    assert run(dispatch(env, request)).status_code == 200
    argv = runs(env)[0]["argv"]
    assert json.loads(argv[argv.index("--json-schema") + 1]) == schema
    schema["$defs"]["value"] = {"type": "integer"}  # the fake still returns a string
    failed = run(dispatch(env, request))
    assert failed.status_code == 502 and body_of(failed)["error"]["code"] == "plan_answer_schema_mismatch"
    schema["$defs"].clear()
    invalid = run(dispatch(env, request))
    assert invalid.status_code == 400 and "$ref" in body_of(invalid)["error"]["message"]
    assert len(runs(env)) == 2
