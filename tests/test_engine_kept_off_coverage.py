"""An engine the owner takes out of use gets no new work, whichever way the work arrives.

Every engine of a synthetic registry is marked out of use, one request of each kind is sent, and the test fails if any
request reaches an engine or starts one. The engines are fakes; the routes, routing and admission are the real ones.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

import proxy
from gateway import custom_voices, engine_modes, workflow_run
from tests.support import mesh_harness
from tests.support.access import authenticated, identity, plan_for
from tests.support.graph_service import set_derived
from tests.test_dispatch_admission import CASES, EXTRA_ROUTES, dispatch_env  # noqa: F401 - fixture
from tests.support.fake_upstream import fake_upstreams  # noqa: F401 - fixture
from tests.test_realtime_transcription_route import RealtimeTranscriptionCase

WHY = "Reserved for the test"
REAL_OVERRIDE_DOCS = proxy._operator_override_docs  # dispatch_env replaces it
SAYS = "The owner has kept this out of use since "


def _all_ids() -> set[str]:
    return {"test-service", *(proxy.config.get("backends") or {})}


def _run_a_mode(monkeypatch) -> None:
    """A mode that names every engine is running, and the real overlay lays it over the marks (there are none)."""
    ids = tuple(sorted(_all_ids()))
    running = engine_modes.Running("test", "Test", WHY, ids, "run-1", int(proxy.time.time()) - 60)
    monkeypatch.setattr(proxy, "CURRENT_MODE", SimpleNamespace(read=lambda: running, get=lambda: running))
    monkeypatch.setattr(proxy, "_operator_override_docs", REAL_OVERRIDE_DOCS)
    monkeypatch.setattr(proxy.ADMIN_STORE, "operator_overrides", lambda: {})


@pytest.fixture
def all_off(monkeypatch):
    """Every engine is out of use, and any attempt to start one is recorded."""
    started: list[str] = []

    async def ensure_target(service_id, *_a, **_kw):
        started.append(service_id)
        return True

    monkeypatch.setattr(proxy, "ensure_target", ensure_target)
    _run_a_mode(monkeypatch)
    return started


def _said(response) -> str:
    error = response.json()["error"]
    return error if isinstance(error, str) else error["message"]


@pytest.mark.parametrize("name,path,body", CASES + [(path, path, body) for path, body in EXTRA_ROUTES])
def test_a_direct_request_is_refused_with_the_owners_sentence_and_reaches_no_engine(
        dispatch_env, all_off, monkeypatch, name, path, body):  # noqa: F811
    client, calls = dispatch_env
    _run_a_mode(monkeypatch)
    monkeypatch.setattr(proxy, "_resolve_request_target", lambda *_a, **_kw: SimpleNamespace(logical_service_id="test-service"))
    monkeypatch.setattr(proxy, "_stt_execution_snapshot", lambda *_a: SimpleNamespace(service_id="test-service", deadline_seconds=60))
    monkeypatch.setattr(proxy.decision_provider_execution, "openai_decisions_provider",
                        lambda *_a, **_kw: SimpleNamespace(id="test-service", configured=True))
    response = client.post(path, json=body)
    assert response.status_code == 503, response.text
    assert _said(response).startswith(SAYS) and WHY in _said(response), response.text
    assert int(response.headers["retry-after"]) > 0
    assert not calls
    assert all_off == []


def test_every_chat_format_says_the_sentence_when_a_routed_model_is_refused(monkeypatch):
    """The Anthropic, Responses and Ollama routes re-shape the chat route's answer and copy none of its words."""
    running = engine_modes.Running("test", "Test", WHY, ("test-service",), "run-1", int(proxy.time.time()) - 60)
    monkeypatch.setattr(proxy, "CURRENT_MODE", SimpleNamespace(known=lambda: running))
    refused = {"error": {"message": "anything", "code": "route_unavailable", "reason": "service_maintenance"}}
    assert proxy._upstream_reply_message(refused, 503) == running.sentence
    assert proxy._upstream_reply_message({"error": {"message": "anything", "code": "route_unavailable"}}, 503) != running.sentence
    monkeypatch.setattr(proxy, "CURRENT_MODE", SimpleNamespace(known=lambda: None))
    assert "anything" not in proxy._upstream_reply_message(refused, 503)


def test_ranking_documents_is_refused_before_its_engine_starts(dispatch_env, all_off, monkeypatch):  # noqa: F811
    client, _calls = dispatch_env
    _run_a_mode(monkeypatch)
    monkeypatch.setattr(proxy, "resolve_stable_alias", lambda *_a: SimpleNamespace(
        engine="test-rerank", engine_spec={}, service="test-service", upstream_model="test-rerank"))
    response = client.post("/v1/rerank", json={"model": "test", "query": "q", "documents": ["a", "b"]})
    assert response.status_code == 503, response.text
    assert WHY in _said(response)
    assert proxy._ensure_speech_service_ready.await_count == 0


@pytest.fixture
def voice_engine(monkeypatch):
    """One managed speech engine that is down, behind the voice design, voice check and transcript helpers."""
    monkeypatch.setitem(proxy.config, "backends", {**proxy.config["backends"], "voice-box": {
        "host": "127.0.0.1", "port": 9, "enabled": True, "capabilities": ["audio", "speech"]}})
    monkeypatch.setattr(proxy, "_voice_settings", lambda: {"quality_engine": "voice", "design_engine": "voice"})
    monkeypatch.setattr(proxy, "_speech_engine_endpoint", lambda _engine: ("voice-box", "http://127.0.0.1:9"))
    monkeypatch.setattr(proxy, "_service_has_managed_lifecycle", lambda _service: True)
    sent: list[str] = []

    async def invoke(_connection, op, _request):
        sent.append(op)
        return SimpleNamespace(status=503, json=lambda: {}, raw=b"")

    monkeypatch.setattr(proxy, "_tts_adapter", lambda _service: SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(proxy, "_stt_adapter", lambda _service: SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(proxy.asyncio, "sleep", AsyncMock())
    _run_a_mode(monkeypatch)
    return sent


def test_designing_a_voice_starts_no_engine(voice_engine, all_off):
    with pytest.raises(custom_voices.VoiceError):
        asyncio.run(proxy._design_voice("female", "Hello", 1))
    assert (voice_engine, all_off) == ([], [])


def test_checking_a_voice_sample_starts_no_engine(voice_engine, all_off, tmp_path):
    assert "error" in asyncio.run(proxy._probe_voice_quality(tmp_path / "clip.wav"))
    assert (voice_engine, all_off) == ([], [])


def test_the_transcript_of_a_voice_sample_uses_no_engine(voice_engine, all_off, monkeypatch, tmp_path):
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"RIFF")
    monkeypatch.setattr(proxy, "_transcription_service", lambda: ("voice-box", proxy.config["backends"]["voice-box"]))
    monkeypatch.setattr(proxy.stt_chunking.SttExecutionConfig, "from_service", classmethod(lambda cls, **_kw: SimpleNamespace()))
    with pytest.raises(custom_voices.VoiceError):
        asyncio.run(proxy._reference_transcript(None, {}, clip))
    assert (voice_engine, all_off) == ([], [])


def test_every_start_of_an_on_demand_engine_is_refused(voice_engine, all_off):
    refused = asyncio.run(proxy._ensure_speech_service_ready("voice-box", label="Speech"))
    assert refused is not None and refused.status_code == 503
    assert WHY in json.loads(bytes(refused.body))["error"]["message"]
    assert all_off == []


@pytest.mark.parametrize("state,code", [("disabled", "service_disabled"), ("draining", "service_maintenance")])
def test_an_owners_own_mark_is_refused_with_its_own_reason_and_no_private_note(voice_engine, all_off, monkeypatch, state, code):
    monkeypatch.setattr(proxy, "CURRENT_MODE", SimpleNamespace(read=lambda: None, get=lambda: None))
    monkeypatch.setattr(proxy.ADMIN_STORE, "operator_overrides", lambda: {
        "service_availability": {"voice-box": {"state": state, "reason": "a private note"}}})
    refused = asyncio.run(proxy._ensure_speech_service_ready("voice-box", label="Speech"))
    error = json.loads(bytes(refused.body))["error"]
    assert (error["reason"], error["message"]) == (code, proxy.availability_reasons.REASONS[code])
    assert proxy._kept_off_sentence(refused) == error["message"] and all_off == []


def test_status_drops_a_mode_that_ended_even_when_the_receipts_cannot_be_read(monkeypatch):
    held = {"voice-box": {"operator_hold": {"state": "maintenance"}, "up": True}}

    async def cached_status(_config):
        return {"_availability_evidence": held}

    def unreadable(*_a, **_kw):
        raise OSError("busy")
    monkeypatch.setattr(proxy.status_endpoint, "get_cached_status", cached_status)
    monkeypatch.setattr(proxy, "evidence_with_current_receipts", unreadable)
    monkeypatch.setattr(proxy, "CURRENT_MODE", SimpleNamespace(read=lambda: None, get=lambda: None))
    monkeypatch.setattr(proxy.ADMIN_STORE, "operator_overrides", lambda: {})
    payload = asyncio.run(proxy._status_payload_with_availability())
    assert payload["_availability_evidence"] == {"voice-box": {"up": True}}


def test_no_path_can_start_an_engine_that_is_out_of_use(monkeypatch):
    from gateway import lifecycle_drivers
    monkeypatch.setitem(proxy.config, "backends", {**proxy.config["backends"], "voice-box": {
        "host": "127.0.0.1", "port": 9, "enabled": True}})
    _run_a_mode(monkeypatch)
    driver = SimpleNamespace(ensure_ready=AsyncMock(return_value=True), owns_process=True, request_started=lambda _svc: None)
    monkeypatch.setattr(lifecycle_drivers, "driver_for_service", lambda *_a, **_kw: driver)
    waits: list[str] = []
    monkeypatch.setattr(proxy.CARDS.rules, "hold", waits.append)
    with pytest.raises(proxy.EngineKeptOff):
        asyncio.run(proxy.ensure_target("voice-box", None))
    driver.ensure_ready.assert_not_called()
    assert waits == []  # refused at once, not after a wait for room on the card


def _bindings():
    """One binding of every workflow the gateway ships or the fixture household holds, by the service it names."""
    snapshot = proxy.GATEWAY_REGISTRY_PROVIDER.current()
    for entry in snapshot.workflows.values():
        for key, binding in entry.bindings.items():
            yield entry.id, key, binding


def test_no_picture_video_music_or_3d_workflow_can_start(monkeypatch):
    """Runs and queued runs ask the same question (``target_gate`` and the pinned binding check)."""
    mesh_harness.install_owner_mesh(monkeypatch)
    assert any(workflow.startswith("mesh.") for workflow, _key, _binding in _bindings())
    _run_a_mode(monkeypatch)
    port = proxy._WorkflowRunPort().available
    open_ways = [f"{workflow}:{key}" for workflow, key, binding in _bindings() if port.binding_problem(binding) is None]
    assert open_ways == []
    silent = [f"{workflow}:{key}" for workflow, key, binding in _bindings()
              if port.binding_problem(binding) in workflow_run.SERVICE_REASONS and WHY not in (port.held_message(binding) or "")]
    assert silent == []


# A plan that may only use engines that are already running. Its check comes before the engine's, and "this isn't running
# and your plan can't start it" is not why the engine cannot answer.


def test_a_plan_that_starts_nothing_hears_the_owners_sentence_for_chat(monkeypatch):
    _run_a_mode(monkeypatch)
    client = TestClient(proxy.app)
    with authenticated(identity(plan_for("current-loaded", load=False))):
        answers = {model: client.post("/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
                   for model in ("default", "current")}
    for model, response in answers.items():
        assert (response.status_code, WHY in _said(response)) == (503, True), (model, response.text)


def test_a_plan_that_starts_nothing_is_let_through_to_the_sentence_for_pictures(monkeypatch):
    set_derived(monkeypatch, "GRAPH_ENABLED", True)
    _run_a_mode(monkeypatch)
    caller = proxy.AuthContext(identity(plan_for("existing-only", caps=("image",), load=False)))
    assert proxy._workflow_target_policy_decision(caller, capability=proxy._GRAPH_CAPABILITY, requested="krea2-turbo",
                                                  resolved="krea2-turbo") is None


# A conversation and a live transcription hold a socket, not a request.


def _realtime(monkeypatch):
    monkeypatch.setitem(proxy.config, "backends", {**proxy.config["backends"], "realtime": {
        "host": "127.0.0.1", "port": 8765, "capabilities": ["realtime"], "enabled": True}})
    _run_a_mode(monkeypatch)
    return TestClient(proxy.app)


def test_a_live_conversation_is_refused_with_the_sentence(all_off, monkeypatch):
    client = _realtime(monkeypatch)
    connect = AsyncMock()
    monkeypatch.setattr(proxy, "ws_connect", connect)
    monkeypatch.setattr(proxy, "_enforce_runtime_route_policy", lambda *_a, **_kw: None)
    with authenticated(identity(plan_for("all"))), pytest.raises(WebSocketDenialResponse) as refused:
        with client.websocket_connect("/v1/realtime"):
            pass
    assert refused.value.status_code == 503 and WHY in _said(refused.value)
    connect.assert_not_called()
    assert all_off == []


class LiveTranscription(RealtimeTranscriptionCase):
    def test_a_live_transcription_reaches_no_engine_and_says_why(self) -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            _run_a_mode(monkeypatch)
            sock = self.connect()
            self.replay("I", sock)
            failed = sock.of("conversation.item.input_audio_transcription.failed")
            self.assertTrue(failed, sock.events)
            self.assertIn(WHY, failed[0]["error"]["message"])
            self.assertEqual(self.engine.requests, [])
            self.ensure.assert_not_called()
