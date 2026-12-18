"""A workflow sends a caller's file to an engine described only as data, and returns the engine's JSON as a named result.

The engine is an operator's http-v1 description (written at test time to the operator protocol folder) that takes one
multipart file and answers JSON; a service record names that description. The route, the run core, the engine lookup,
the pinned runtime, the http-v1 executor and the job store are the real ones; the engine is a loopback ASGI app that
records what it got. Every name a contract or a description uses is made up here, so no product code can know one.
"""
from __future__ import annotations

import asyncio
import email.parser
import email.policy
import json
from types import MappingProxyType

import pytest

import proxy
from gateway import media_jobs, receipt_store, request_spool
from gateway.workflow_runtime_types import ExecutionProfile, MediaAccept
from tests.support.fake_upstream.loopback import LoopbackServer
from tests.support.gateway import gateway_client, use_admin_db
from tests.test_workflow_run import Projections, Provider
from tests.workflow_runtime_fakes import FakeSnapshot, entry

WORKFLOW = "music.analyze.fixture"
INTENT = "music.analyze"
BINDING = "file-measure"
PROTOCOL = "file-measure-test"
SERVICE = "measure-svc"
ROUTE = f"/gateway/v1/workflows/{WORKFLOW}/run"
# A real mono WAV with one silent sample: bytes the gateway's own type measurement recognises.
WAV = bytes.fromhex("524946462600000057415645666d74201000000001000100401f0000803e00000200100064617461020000000000")
ANSWER = {"duration_seconds": 1.5, "marks": [0.25, 0.75], "label": "fixture"}

CONTRACT = {
    "schema_version": 2, "id": WORKFLOW, "version": "1", "intent": INTENT, "capability": "music",
    "inputs": {"sound": {"type": "asset", "accepts": ["audio/wav"], "required": True}},
    "outputs": {"measure": {"media_type": "application/json", "schema": {
        "type": "object", "properties": {
            "duration_seconds": {"type": "number", "minimum": 0, "required": True},
            "marks": {"type": "array", "items": {"type": "number", "minimum": 0}, "max_items": 64, "required": True},
            "label": {"type": "string", "required": True}}}}},
    "bindings": {BINDING: {"selectors": {"measure": {"source": "measure", "decode": "json"}}}},
}

DESCRIPTION = f"""
protocol_version: 1
id: {PROTOCOL}
title: File in, JSON out (test fixture)
executor: http-v1
binding: {BINDING}
binding_fields:
  selectors: {{kind: selectors, required: true}}
result_selectors:
  version: 1
  identity: [source]
  kind_field: decode
  fields:
    source: {{type: text, required: true}}
    decode: {{type: enum, default: json, values: [json, base64, binary], kinds: {{json: json, base64: assets, binary: assets}}}}
operations:
  {INTENT}:
    class: generate
    files:
      sound: {{accepts: ["audio/*"], required: true}}
    request:
      method: POST
      path: /v1/measure
      body:
        encoding: multipart
        parts:
          - {{name: file, kind: file, from: /files/sound, required: true}}
    response:
      framing: json
      select: {{measure: /analysis}}
"""


class Engine:
    """Answers ``POST /v1/measure`` with ``answer`` and records each multipart part it got."""

    def __init__(self) -> None:
        self.answer: object = {"analysis": ANSWER}
        self.received: list[dict[str, dict]] = []

    async def __call__(self, scope, receive, send):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        if scope["method"] != "POST" or scope["path"] != "/v1/measure":
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        headers = dict(scope["headers"])
        parsed = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + headers[b"content-type"] + b"\r\n\r\n" + body)
        self.received.append({part.get_param("name", header="content-disposition"): {
            "filename": part.get_filename(), "content_type": part.get_content_type(), "bytes": part.get_payload(decode=True)}
            for part in parsed.iter_parts()})
        content = json.dumps(self.answer).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(content)).encode())]})
        await send({"type": "http.response.body", "body": content})


class FileProjections(Projections):
    def execution_profile(self, e, binding_key, *, limits):
        return ExecutionProfile(adapter_id=binding_key, adapter_facet="", resource_class="fake-class",
                                accepts={"sound": MediaAccept(("audio/wav",), max_bytes=1 << 20, min_items=1, max_items=1)})


@pytest.fixture
def engine(monkeypatch, tmp_path):
    use_admin_db(monkeypatch, tmp_path)
    media = tmp_path / "media_jobs.db"
    media_jobs.init_db(media)
    monkeypatch.setattr(media_jobs, "DB_PATH", media)
    receipt_store.init_db(receipt_store.DB_PATH)
    monkeypatch.setattr(proxy, "_WORKFLOW_RUN_SPOOL_ROOT", tmp_path / "spool")
    monkeypatch.setattr(proxy, "_WORKFLOW_JOB_SPOOL", request_spool.JobSpool(tmp_path / "spool"))
    monkeypatch.setattr(proxy, "_workflow_core_cache", None)
    monkeypatch.setattr(proxy, "IMAGE_MEDIA_JOB_PAYLOAD_DIR", tmp_path / "payloads")
    monkeypatch.setattr(proxy, "WORKFLOW_SNAPSHOTS", Provider(FakeSnapshot(1, MappingProxyType({WORKFLOW: entry(CONTRACT)}))))
    monkeypatch.setattr(proxy, "WORKFLOW_PROJECTIONS", FileProjections())
    protocols = tmp_path / "protocols"
    protocols.mkdir()
    (protocols / f"{PROTOCOL}.yml").write_text(DESCRIPTION, encoding="utf-8")
    monkeypatch.setenv("AZIZAM_PROTOCOLS_DIR", str(protocols))
    fake = Engine()
    server = LoopbackServer(fake).start()
    record = {"host": "127.0.0.1", "port": server.port, "protocol": PROTOCOL, "enabled": True, "timeout": 30}
    monkeypatch.setitem(proxy.config, "backends", {**(proxy.config.get("backends") or {}), SERVICE: record})
    yield fake
    server.stop()


def run(**kwargs):
    async def go():
        async with gateway_client() as client:
            return await client.post(ROUTE, headers={"Prefer": "wait=20"}, **kwargs)
    return asyncio.run(go())


def test_the_callers_file_reaches_the_engine_and_its_json_is_the_named_result(engine):
    response = run(data={"inputs": "{}"}, files={"sound": ("take.wav", WAV, "audio/wav")})
    assert response.status_code == 200, response.text
    job = response.json()
    assert job["status"] == "succeeded", job
    (got,) = engine.received
    assert got["file"]["bytes"] == WAV
    assert got["file"]["content_type"] == "audio/wav"
    assert got["file"]["filename"] == "input.wav"   # the gateway names the file; the caller's name stays with the caller
    (result,) = job["results"]
    assert (result["output"], result["media_type"]) == ("measure", "application/json")
    # The value the job route serves its maker (GET .../results/measure; the route's own tests cover who may read it).
    with media_jobs.connection(media_jobs.DB_PATH) as conn:
        (stored,) = conn.execute("SELECT j.value FROM result_stage s JOIN result_json j ON j.ref = s.ref "
                                 "WHERE s.job_id = ? AND s.name = 'measure' AND s.state = 'published'",
                                 (job["job_id"],)).fetchone()
    assert json.loads(bytes(stored)) == ANSWER


def test_an_answer_that_does_not_fit_the_output_schema_publishes_nothing(engine):
    engine.answer = {"analysis": {"duration_seconds": -1, "marks": [0.25], "label": "fixture"}}
    response = run(data={"inputs": "{}"}, files={"sound": ("take.wav", WAV, "audio/wav")})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed", response.json()
    assert len(engine.received) == 1


def test_a_run_without_the_file_is_refused_and_the_engine_hears_nothing(engine):
    response = run(json={"inputs": {}})
    assert response.status_code == 422, response.text
    assert engine.received == []


def test_the_operators_description_lets_the_workflow_save(engine, tmp_path):
    from gateway import workflow_registry_store

    assert workflow_registry_store.contract_problems(CONTRACT) == []
    (tmp_path / "protocols" / f"{PROTOCOL}.yml").unlink()
    codes = {problem.code for problem in workflow_registry_store.contract_problems(CONTRACT)}
    assert "binding_unknown" in codes, codes


def test_a_stored_record_of_the_workflow_loads_while_the_description_is_installed(engine, tmp_path):
    from gateway import service_registry
    from gateway.manifests import ContractErrors

    assert service_registry.normalize_workflow_record(WORKFLOW, CONTRACT)["id"] == WORKFLOW
    (tmp_path / "protocols" / f"{PROTOCOL}.yml").unlink()
    with pytest.raises(ContractErrors):
        service_registry.normalize_workflow_record(WORKFLOW, CONTRACT)
