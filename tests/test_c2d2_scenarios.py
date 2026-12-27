"""C2D2 route oracles, partial: S1, S3, S6 (expected to fail until built), and the typo half of S7.

S1 (a library asset bound to a named engine file input of a public job) passes; the refusals are in test_declared_job_files.py.
S2's multi-result fetch grammar exists; its ordered pair scenario is covered here.
S4 and S5 go through speech: ordered engine lists exist for speech, transcriptions, rerank and decisions.
The other half of S7 requires the audio job request shape; the smell JSON
fixture alone does not establish that contract. Do not replace these gaps
with unconditional xfails or product-function monkeypatches.
"""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import urlsplit

import pytest

from tests.support import declared_file_engine
from tests.support.fake_upstream import fake_upstreams  # noqa: F401
from tests.test_signin_who_can_enter import csrf_for, gateway  # noqa: F401
from tests.test_owner_engine_chain_smell import (
    HOST, MOLECULE, SMELL, SmellEngine, _add_engine, _app_key, _enabled_engine,
    _install_description, _write_headers, owner, smell_engine,
)  # noqa: F401 - imported fixtures are deliberately registered here

# A real, tiny PNG, not JSON wearing an image content type.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB1sAAAAASUVORK5CYII="
)
VECTOR = [0.25, -1.5, 3.0, 0.0]


class PngEngine(SmellEngine):
    def __init__(self, content=PNG, media_type="image/png"):
        super().__init__()
        self.result_content = content
        self.result_media_type = media_type

    async def __call__(self, scope, receive, send):
        if scope["method"] == "GET" and scope["path"] == "/v1/infer/smell-1/molecule":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", self.result_media_type.encode()),
                                    (b"content-length", str(len(self.result_content)).encode())]})
            await send({"type": "http.response.body", "body": self.result_content})
            return
        await super().__call__(scope, receive, send)


def _headers(key):
    # Fixture-generated credential; no actual external account or model API.
    return {"Authorization": "Bearer " + key}


def _job(public, key, engine):
    response = public.post("/gateway/v1/media/jobs", headers=_headers(key),
                           json={"intent": "smell.infer", "model": "smell-1",
                                 "input": {"vector": VECTOR}})
    assert response.status_code == 202, response.text
    submitted = response.json()
    for _ in range(500):
        response = public.get("/gateway/v1/media/jobs/" + submitted["id"],
                              headers=_headers(key))
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] in {"succeeded", "failed", "cancelled"}:
            break
        time.sleep(0.02)
    assert job["status"] == "succeeded", json.dumps({'job': job, 'paths': getattr(engine, 'paths', None)}, sort_keys=True)
    assert engine.posts == [{"input": {"vector": VECTOR}}]
    return submitted, job


class PairEngine(SmellEngine):
    """The existing synthetic wire, with two ordered result handles."""

    def __init__(self):
        super().__init__()
        self.fetches = []
        self.wav = bytes.fromhex(
            "524946462600000057415645666d74201000000001000100"
            "401f0000803e00000200100064617461020000000000"
        )

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        responses = {
            "/v1/infer/smell-1": (
                json.dumps({"state": "ready", "files": ["a", "b"]}).encode(),
                "application/json",
            ),
            "/v1/infer/smell-1/files/a": (PNG, "image/png"),
            "/v1/infer/smell-1/files/b": (self.wav, "audio/wav"),
        }
        if scope["method"] == "GET" and path in responses:
            content, media_type = responses[path]
            if "/files/" in path:
                self.fetches.append(path)
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", media_type.encode()),
                                    (b"content-length", str(len(content)).encode())]})
            await send({"type": "http.response.body", "body": content})
            return
        await super().__call__(scope, receive, send)


def test_s2_one_job_returns_png_and_wav_in_engine_order(owner, gateway, fake_upstreams):
    client, _, owner_id, plan_id = owner
    installed = client.put(
        "/admin/api/engine-protocols/d0-smell-pair",
        content=SMELL.with_name("smell-pair.yml").read_text(encoding="utf-8"),
        headers={**csrf_for(client), "Content-Type": "application/yaml",
                 "If-None-Match": "*"},
    )
    assert installed.status_code == 201, installed.text
    engine = PairEngine()
    fake_upstreams.router.add("127.0.0.1:18302", engine)
    created = _add_engine(
        client, capabilities=["smell.infer"],
        models=[{"id": "smell-1", "public_name": "smell-1"}],
        values={"address": "http://127.0.0.1:18302", "dispatch": "protocol",
                "protocol_description": "d0-smell-pair"},
    )
    assert created.status_code == 201, created.text
    enabled = client.patch("/admin/api/operator/services/smell-box",
                           headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted, job = _job(public, key, engine)
        assert engine.fetches == ["/v1/infer/smell-1/files/a", "/v1/infer/smell-1/files/b"]
        assert len(job["assets"]) == 2, job
        assert [(asset["kind"], asset["media_type"], asset["size_bytes"])
                for asset in job["assets"]] == [
                    ("image", "image/png", len(PNG)),
                    ("audio", "audio/wav", len(engine.wav)),
                ], job
        assert job["assets"][0]["asset_id"] != job["assets"][1]["asset_id"], job
        # Metadata alone cannot prove that each fetched body survived storage.
        for asset, expected in zip(job["assets"], (PNG, engine.wav), strict=True):
            # The content route needs a signed URL; the asset record carries it.
            record = public.get("/gateway/v1/assets/" + asset["asset_id"], headers=_headers(key))
            assert record.status_code == 200, record.text
            signed = urlsplit(record.json()["content_url"])
            path = signed.path + "?" + signed.query
            content = public.get(path)
            evidence = (path, content.status_code, content.content[:160])
            assert content.status_code == 200, evidence
            assert content.headers.get("content-type", "").startswith(
                asset["media_type"]
            ), (content.headers.get("content-type"), evidence)
            assert content.content == expected, evidence



def test_s1_library_png_binds_to_a_named_file_input_of_a_public_job(owner, gateway, fake_upstreams):
    """A job's PNG lands in the Library; a second public job binds it to the file input its operation declares, and the
    engine receives those bytes, byte for byte, under that input's name with the PNG's media type."""
    client, _, owner_id, plan_id = owner
    engine = declared_file_engine.start_engine(client, fake_upstreams)
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        asset_id = declared_file_engine.make_asset(public, key)
        # The first job ran the JSON operation: the engine got no file.
        assert engine.refines == []
        response = declared_file_engine.submit(
            public, key, declared_file_engine.refine(image=asset_id))
        assert response.status_code == 202, response.text
        second_job = declared_file_engine.wait(public, key, response.json())
        assert second_job["status"] == "succeeded", second_job
        (received,) = engine.refines
        assert set(received) == {"vector", "image"}, sorted(received)
        assert received["image"]["bytes"] == PNG
        assert received["image"]["content_type"] == "image/png"
        assert len(second_job["assets"]) == 1, second_job


def test_s3_one_png_is_an_image_asset(owner, gateway, fake_upstreams):
    client, _, owner_id, plan_id = owner
    assert _install_description(client).status_code == 201
    engine = PngEngine()
    fake_upstreams.router.add("127.0.0.1:18302", engine)
    created = _add_engine(
        client, capabilities=["smell.infer"],
        models=[{"id": "smell-1", "public_name": "smell-1"}],
        values={"address": "http://127.0.0.1:18302", "dispatch": "protocol",
                "protocol_description": "d0-smell"},
    )
    assert created.status_code == 201, created.text
    enabled = client.patch("/admin/api/operator/services/smell-box",
                           headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted, job = _job(public, key, engine)
        content = public.get(submitted["content_url"], headers=_headers(key))
        assert content.status_code == 200, content.text
        assert content.content == PNG
        assert len(job["assets"]) == 1, job
        asset = job["assets"][0]
        assert asset["media_type"] == "image/png", asset
        assert asset["size_bytes"] == len(PNG), asset
        assert asset["kind"] != "file", "a fetched PNG must have kind=image, not file"
        assert asset["kind"] == "image", asset


@pytest.mark.parametrize(
    "payload, media_type, expected_kind",
    [
        pytest.param(
            # Mono PCM WAV with one silent sample.
            bytes.fromhex(
                "524946462600000057415645666d74201000000001000100"
                "401f0000803e00000200100064617461020000000000"
            ),
            "audio/wav", "audio", id="wav",
        ),
        pytest.param(
            b"\x00unclassified-result\xff\x01",
            "application/octet-stream", "file", id="unknown",
        ),
    ],
)
def test_s3_non_image_results_keep_bytes_type_size_and_kind(
    owner, gateway, fake_upstreams, payload, media_type, expected_kind,
):
    # Partial coverage: successful MP4/GLB fixtures still require qualification.
    # Do not turn failed jobs into passes or replace storage with a mock.
    client, _, owner_id, plan_id = owner
    assert _install_description(client).status_code == 201
    engine = PngEngine(content=payload, media_type=media_type)
    fake_upstreams.router.add("127.0.0.1:18302", engine)
    created = _add_engine(
        client, capabilities=["smell.infer"],
        models=[{"id": "smell-1", "public_name": "smell-1"}],
        values={"address": "http://127.0.0.1:18302", "dispatch": "protocol",
                "protocol_description": "d0-smell"},
    )
    assert created.status_code == 201, created.text
    enabled = client.patch("/admin/api/operator/services/smell-box",
                           headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted, job = _job(public, key, engine)
        content = public.get(submitted["content_url"], headers=_headers(key))
        assert content.status_code == 200, content.text
        assert content.content == payload
        assert len(job["assets"]) == 1, job
        asset = job["assets"][0]
        assert asset["media_type"] == media_type, asset
        assert asset["size_bytes"] == len(payload), asset
        assert asset["kind"] == expected_kind, asset


def test_s6_owner_opted_in_remote_engine_serves_a_job(owner, gateway, fake_upstreams, monkeypatch):
    from tests.support.remote_protocol import gateway_case, add_remote
    client, _, owner_id, plan_id = owner
    engine = gateway_case(gateway, monkeypatch, fake_upstreams)
    assert _install_description(client).status_code == 201
    created = add_remote(client)
    assert created.status_code == 201, created.text
    enabled = client.patch("/admin/api/operator/services/smell-box",
                           headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted, job = _job(public, key, engine)
        content = public.get(submitted["content_url"], headers=_headers(key))
        assert content.status_code == 200 and content.content == b'remote-result'
    assert engine.connections == [('93.184.216.34', 443)] * 3
    assert engine.tls == ['engine.example'] * 3
    records = client.get("/admin/api/activity/requests")
    assert records.status_code == 200, records.text
    receipts = [row["receipt"] for row in records.json()["records"]
                if row["receipt"].get("job_id") == submitted["id"]]
    assert len(receipts) == 1
    assert receipts[0]["status"] == "succeeded"
    assert receipts[0]["backend"] == "smell-box"


def test_s1_a_remote_engine_is_refused_files_before_any_asset_is_read(owner, gateway, fake_upstreams, monkeypatch):
    """Files to a remote engine are refused at submit with a cause no access plan can change, and nothing is sent."""
    from tests.support.remote_protocol import gateway_case, add_remote
    client, _, owner_id, plan_id = owner
    engine = gateway_case(gateway, monkeypatch, fake_upstreams)
    assert _install_description(client).status_code == 201
    assert add_remote(client).status_code == 201
    enabled = client.patch("/admin/api/operator/services/smell-box",
                           headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        refused = public.post("/gateway/v1/media/jobs", headers=_headers(key),
                              json={"intent": "smell.infer", "model": "smell-1", "input": {"vector": VECTOR},
                                    "files": {"image": {"asset_id": "img_" + "0" * 32}}})
        assert refused.status_code == 403, refused.text
        error = refused.json()["error"]
        assert (error["code"], error["param"]) == ("file_disclosure_refused", "files")
        assert "remote" in error["message"] and "access plan" not in error["message"]
        listed = public.get("/gateway/v1/media/jobs", headers=_headers(key))
        assert listed.status_code == 200 and listed.json()["jobs"] == []
    assert engine.connections == []


def test_s7_unknown_capability_is_rejected_before_storage(owner):
    # Already true at f09015d73 for protocol engines: a task the installed description does not declare is refused
    # on write (400 invalid_engine, field capabilities) and nothing is stored. This test keeps it true.
    client, *_ = owner
    assert _install_description(client).status_code == 201
    created = _add_engine(
        client, capabilities=["smel.infer"],
        models=[{"id": "smell-1", "public_name": "smell-1"}],
    )
    assert created.status_code == 400, created.text
    error = created.json()["error"]
    assert (error["code"], error["field"]) == ("invalid_engine", "capabilities"), error
    state = client.get("/admin/api/operator/service-registry")
    assert state.status_code == 200, state.text
    # Rejected writes must leave no engine behind; use the same registry view
    # returned by the owner service route.
    assert '"smell-box"' not in json.dumps(state.json())


def _two_voices(gateway, fake_upstreams, monkeypatch, tmp_path):
    """Two speech servers added as records, and one public name that lists them in order, all through the owner's API."""
    from tests.support.fake_upstream import load_scenario
    from tests.test_added_speech_engine_serves_speech import _rig, _wav
    owner, key, first = _rig(gateway, fake_upstreams, monkeypatch, tmp_path)
    second = fake_upstreams.loopback(load_scenario("openai-compatible/speech-buffered", wav_hex=_wav().hex()))
    added = owner.post("/admin/api/operator/services", headers=_write_headers(owner), json={
        "name": "attic-voice", "base_url": second.base_url, "protocol": "inline-tts",
        "capabilities": ["audio", "speech"], "models": [{"public": "attic-model", "upstream": "fake-speech-2"}]})
    assert added.status_code == 201, added.text
    revision = owner.get("/admin/api/config/sections/model_aliases").json()["revision"]
    items = [{"section": "model_aliases", "pointer": f"/speech/engines/{name}", "op": "set",
              "value": {"service": name, "model": model}}
             for name, model in (("garage-voice", "fake-speech-1"), ("attic-voice", "fake-speech-2"))]
    items.append({"section": "model_aliases", "pointer": "/speech/stable/house-voice", "op": "set",
                  "value": ["garage-voice", "attic-voice"]})
    written = owner.patch("/admin/api/config/changes", headers=_write_headers(owner),
                          json={"items": items, "if_match": {"model_aliases": revision}})
    assert written.status_code == 200, written.text
    return owner, key, first, second


def test_s4_a_public_name_the_owner_gives_reaches_its_engine_without_a_restart(gateway, fake_upstreams, monkeypatch, tmp_path):
    from tests.test_added_speech_engine_serves_speech import _speak
    owner, key, first, second = _two_voices(gateway, fake_upstreams, monkeypatch, tmp_path)
    spoken = _speak(owner, key, "house-voice")
    assert spoken.status_code == 200, spoken.text
    assert [call.json["model"] for call in first.calls("speech")] == ["fake-speech-1"]
    assert not second.calls("speech")
    assert _speak(owner, key, "attic-voice").status_code == 200
    assert [call.json["model"] for call in second.calls("speech")] == ["fake-speech-2"]
    # A name that points at nothing is refused on write, and nothing is stored.
    section = owner.get("/admin/api/config/sections/model_aliases").json()
    refused = owner.patch("/admin/api/config/changes", headers=_write_headers(owner), json={
        "items": [{"section": "model_aliases", "pointer": "/rerank/stable/house-rank", "op": "set", "value": ["nobody"]}],
        "if_match": {"model_aliases": section["revision"]}})
    assert refused.status_code == 422, refused.text
    assert owner.get("/admin/api/config/sections/model_aliases").json()["revision"] == section["revision"]


def test_s5_the_next_engine_of_the_list_serves_and_a_named_engine_never_hands_over(gateway, fake_upstreams, monkeypatch, tmp_path):
    """Speech and similar calls have ordered lists. A job has one engine and no list; that a job whose submit was lost
    is not sent again is proven in test_smell_infer_offering.py."""
    from tests.test_added_speech_engine_serves_speech import _speak
    owner, key, first, second = _two_voices(gateway, fake_upstreams, monkeypatch, tmp_path)
    assert _speak(owner, key, "house-voice").status_code == 200
    assert len(first.calls("speech")) == 1 and not second.calls("speech")
    off = owner.patch("/admin/api/operator/services/garage-voice", headers=_write_headers(owner), json={"enabled": False})
    assert off.status_code == 200, off.text
    spoken = _speak(owner, key, "house-voice")
    assert spoken.status_code == 200, spoken.text
    assert [call.json["model"] for call in second.calls("speech")] == ["fake-speech-2"]
    named = _speak(owner, key, "garage-voice")
    assert named.status_code >= 400, named.text
    assert len(second.calls("speech")) == 1 and len(first.calls("speech")) == 1


# The resolver alone, without the app: the order it gives and what it leaves out.
def test_a_declared_alias_resolves_one_service_without_mutating_policy():
    import copy
    from gateway.alias_policy import AliasPolicyResolutionError, resolve_request_target

    config = {"backends": {"fixture-service": {"models": [
        {"id": "base", "transforms": ["base-transform"]},
        {"id": "public-alias", "base_model_id": "base",
         "policy_overlay": ["alias-transform"]},
    ]}}}
    before = copy.deepcopy(config)
    target = resolve_request_target("public-alias", runtime_config=config,
                                    aliases_only=True, required=True)
    assert target is not None
    assert (target.requested_model, target.logical_service_id, target.base_model_id) == (
        "public-alias", "fixture-service", "base")
    assert target.base_transform_specs == ("base-transform",)
    assert target.alias_overlay_specs == ("alias-transform",)
    # A reference cannot silently resolve against a different declared service.
    with pytest.raises(AliasPolicyResolutionError, match="no declared logical alias policy"):
        resolve_request_target("public-alias", runtime_config=config,
                               service_id="other-service", aliases_only=True, required=True)
    assert config == before


def test_an_engine_that_is_not_available_is_skipped_and_the_order_stays():
    import copy
    from gateway.stable_aliases import resolve_alias

    config = {"smell.infer": {
        "stable": {"public-alias": ["first", "second", "third"]},
        "engines": {
            "first": {"service": "service-a", "model": "model-a"},
            "second": {"service": "service-b", "model": "model-b"},
            "third": {"service": "service-c", "model": "model-c"},
        },
    }}
    before = copy.deepcopy(config)
    all_ready = resolve_alias(config, "smell.infer", "public-alias",
                              engine_available=lambda _id, _spec: True)
    assert all_ready is not None
    assert (all_ready.engine, all_ready.service, all_ready.upstream_model) == (
        "first", "service-a", "model-a")
    assert all_ready.fallbacks == (("second", "service-b"), ("third", "service-c"))
    assert all_ready.skipped_engines == ()
    assert all_ready.fallback_declared is True

    unavailable_first = resolve_alias(
        config, "smell.infer", "public-alias",
        engine_available=lambda engine_id, _spec: engine_id != "first")
    assert unavailable_first is not None
    assert (unavailable_first.engine, unavailable_first.service,
            unavailable_first.upstream_model) == ("second", "service-b", "model-b")
    assert unavailable_first.skipped_engines == ("first",)
    assert unavailable_first.fallbacks == (("third", "service-c"),)
    assert unavailable_first.fallback_declared is True
    assert config == before


def test_a_direct_engine_name_does_not_inherit_the_fallbacks_of_an_alias():
    from gateway.stable_aliases import AliasUnavailableError, resolve_alias

    config = {"smell.infer": {
        "stable": {"public-alias": ["first", "second"]},
        "engines": {
            "first": {"service": "service-a", "model": "model-a"},
            "second": {"service": "service-b", "model": "model-b"},
        },
    }}
    direct = resolve_alias(config, "smell.infer", "first")
    assert direct is not None
    assert direct.engine == "first"
    assert direct.fallbacks == ()
    assert direct.fallback_declared is False
    with pytest.raises(AliasUnavailableError) as refused:
        resolve_alias(config, "smell.infer", "first",
                      engine_available=lambda engine_id, _spec: engine_id == "second")
    assert refused.value.code == "model_not_deployed"
    assert refused.value.fallback_declared is False



def test_s2_partial_conservative_single_wav_result_is_audio(owner, gateway, fake_upstreams):
    """Multiple ordered heterogeneous job assets still need an end-to-end oracle."""
    # Conservative assumption: the demonstrated v1 description fetches one file.
    import struct

    samples = bytes(2)
    wav = (b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVEfmt "
           + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
           + b"data" + struct.pack("<I", len(samples)) + samples)
    client, _, owner_id, plan_id = owner
    assert _install_description(client).status_code == 201
    engine = PngEngine(content=wav, media_type="audio/wav")
    fake_upstreams.router.add("127.0.0.1:18302", engine)
    created = _add_engine(
        client, capabilities=["smell.infer"],
        models=[{"id": "smell-1", "public_name": "smell-1"}],
        values={"address": "http://127.0.0.1:18302", "dispatch": "protocol",
                "protocol_description": "d0-smell"},
    )
    assert created.status_code == 201, created.text
    enabled = client.patch("/admin/api/operator/services/smell-box",
                           headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted, job = _job(public, key, engine)
        content = public.get(submitted["content_url"], headers=_headers(key))
        assert content.status_code == 200, content.text
        assert content.content == wav
        assert len(job["assets"]) == 1, job
        asset = job["assets"][0]
        assert asset["media_type"] == "audio/wav", asset
        assert asset["size_bytes"] == len(wav), asset
        assert asset["kind"] == "audio", asset


def test_s6_remote_policy_owner_authentication_production_path(owner, gateway, monkeypatch):
    """Store policy data on a local record; this grants no remote egress."""
    from tests.test_signin_who_can_enter import signed_in
    from gateway import remote_engine
    monkeypatch.setattr(remote_engine, 'PRODUCTION_READY', True)

    client, _, owner_id, plan_id = owner
    assert _install_description(client).status_code == 201
    assert _add_engine(client).status_code == 201
    state = client.get("/admin/api/operator/service-registry").json()
    connection = dict(state["service_registry"]["services"]["smell-box"]["config"]["connection"])
    connection["remote_dispatch"] = {"enabled": True}
    connection['address'] = 'https://engine.example'
    path = "/admin/api/operator/services/smell-box"
    body = {"connection": connection, 'base_url': 'https://engine.example', 'address': 'https://engine.example',
            'host': 'engine.example', 'port': 443, 'scheme': 'https', 'native_passthrough': False, 'cost_class': 'free-local'}
    with gateway.client() as anonymous:
        assert anonymous.patch(path, json=body).status_code in {401, 403}
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        assert public.patch(path, headers=_headers(key), json=body).status_code in {401, 403}
    admin, _ = signed_in(gateway, sub="remote-policy-admin", email="admin@example.test", groups=["/Trusted"])
    denied = admin.patch(path, headers=_write_headers(admin), json=body)
    assert denied.status_code == 403, denied.text
    assert client.get("/admin/api/operator/service-registry").json() == state
    accepted = client.patch(path, headers=_write_headers(client), json=body)
    assert accepted.status_code == 200, accepted.text
    from gateway import admin_store
    stored = admin_store.get_service_registry_with_generation(path=gateway.path)["value"]["services"]["smell-box"]
    assert stored["config"]["connection"]["remote_dispatch"] == {"enabled": True}
    # Bulk writes must not let an administrator relabel a service's billing class.
    before_bulk = client.get('/admin/api/operator/service-registry').json()['service_registry']
    edited = json.loads(json.dumps(before_bulk))
    edited['services']['smell-box']['config']['provider_type'] = 'local'
    denied_bulk = admin.put('/admin/api/operator/service-registry', headers=_write_headers(admin), json=edited)
    assert denied_bulk.status_code == 403, denied_bulk.text
    assert client.get('/admin/api/operator/service-registry').json()['service_registry'] == before_bulk


def test_s6_remote_without_owner_opt_in_keeps_existing_refusal(owner, gateway, monkeypatch, fake_upstreams):
    client, _, owner_id, plan_id = owner
    assert _install_description(client).status_code == 201
    response = _add_engine(client, values={
        "address": "https://remote.example.test", "dispatch": "protocol",
        "protocol_description": "d0-smell"})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == (
        "protocol dispatch does not enforce paid-provider access or spend limits; "
        "use the existing provider route")
    state = client.get("/admin/api/operator/service-registry")
    assert "smell-box" not in state.json()["service_registry"]["services"]
    # Publish a local-only registry snapshot before starting the public gateway.
    assert _add_engine(client).status_code == 201
    from gateway import remote_engine
    from tests.test_owner_engine_chain_smell import EmptyModelCatalog
    for host in ('127.0.0.1:7890', '127.0.0.1:4011'):
        if host not in fake_upstreams.router._routes:
            fake_upstreams.router.add(host, EmptyModelCatalog())
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        # Keep display timestamps and cached host facts fixed across this comparison.
        import status_endpoint
        fixed_time = time.time()
        monkeypatch.setattr(time, 'time', lambda: fixed_time)
        monkeypatch.setattr(status_endpoint, '_SNAPSHOT', {})
        monkeypatch.setattr(status_endpoint, '_SNAPSHOT_CLOSED', True)
        monkeypatch.setattr(remote_engine, 'PRODUCTION_READY', False)
        models_before = public.get('/v1/models', headers=_headers(key))
        schema_before = public.get('/openapi.json')
        monkeypatch.setattr(remote_engine, 'PRODUCTION_READY', True)
        models_after = public.get('/v1/models', headers=_headers(key))
        schema_after = public.get('/openapi.json')
        assert models_before.status_code == models_after.status_code == 200
        assert schema_before.status_code == schema_after.status_code == 200
        assert models_before.content == models_after.content
        assert schema_before.content == schema_after.content


def test_s6_remote_generic_job_lifecycle_and_leases_production_path(owner, gateway, fake_upstreams):
    """Qualify the local generic runner before giving it any remote authority."""
    client, _, owner_id, plan_id = owner
    assert _install_description(client).status_code == 201
    created = _add_engine(client, capabilities=["smell.infer"],
                          values={"address": "http://127.0.0.1:18303", "dispatch": "protocol", "protocol_description": "d0-smell"},
                          models=[{"id": "smell-1", "public_name": "smell-1"}])
    assert created.status_code == 201, created.text
    configured = client.patch("/admin/api/operator/services/smell-box", headers=_write_headers(client), json={
        "protocol": "d0-smell",
        "residency": {"domain": "scenario-domain", "transition": {"enabled": True, "activation": "pass_through"}},
        "enabled": True})
    assert configured.status_code == 200, configured.text
    proxy = gateway.proxy
    policy = proxy._transition_policy("smell-box")
    assert policy.enabled and policy.pass_through
    seen = []

    class LeasedEngine(SmellEngine):
        async def __call__(self, scope, receive, send):
            proxy._require_egress_lease("smell-box")
            seen.append((scope["method"], scope["path"], proxy._swap_drain.in_flight("smell-box")))
            await super().__call__(scope, receive, send)

    engine = LeasedEngine()
    fake_upstreams.router.add("127.0.0.1:18303", engine)
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        # A closed serving gate must terminate the admitted job before any upstream request.
        submitted, job = _job(public, key, engine)
        content = public.get(submitted["content_url"], headers=_headers(key))
        assert content.status_code == 200 and content.content == MOLECULE
        successful_requests = list(seen)
        gates = proxy._transition_gates()
        gates.force("scenario-domain", "closed")
        denied = public.post("/gateway/v1/media/jobs", headers=_headers(key), json={
            "intent": "smell.infer", "model": "smell-1", "input": {"vector": VECTOR}})
        assert denied.status_code == 202, denied.text
        for _ in range(500):
            refused = public.get("/gateway/v1/media/jobs/" + denied.json()["id"], headers=_headers(key))
            assert refused.status_code == 200, refused.text
            if refused.json()["status"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.02)
        assert refused.json()["status"] == "failed", refused.text
        assert seen == successful_requests
    assert [(method, path) for method, path, _ in seen] == [
        ("POST", "/v1/infer"), ("GET", "/v1/infer/smell-1"), ("GET", "/v1/infer/smell-1/molecule")]
    assert all(count == 1 for _, _, count in seen), seen
    assert proxy._swap_drain.in_flight("smell-box") == 0
    records = client.get("/admin/api/activity/requests")
    assert records.status_code == 200, records.text
    receipts = [row["receipt"] for row in records.json()["records"] if row["receipt"].get("job_id") == submitted["id"]]
    assert len(receipts) == 1
    assert (receipts[0]["status"], receipts[0]["backend"]) == ("succeeded", "smell-box")


def test_s6_only_owner_can_enable_remote_dispatch(owner, gateway, monkeypatch):
    test_s6_remote_policy_owner_authentication_production_path(owner, gateway, monkeypatch)


def test_s6_remote_job_observation_poll_asset_security(owner, gateway, fake_upstreams, monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    from tests.support.remote_protocol import gateway_case, add_remote
    import yaml
    client, _, owner_id, plan_id = owner
    recorder = gateway_case(gateway, monkeypatch, fake_upstreams)
    raw = yaml.safe_load(SMELL.read_text())
    raw['auth'] = {'inference': {'kind': 'bearer'}, 'control': {'kind': 'bearer'}}
    raw['operations']['select'] = {'class': 'control', 'request': {'method': 'POST', 'path': '/select'},
                                    'response': {'framing': 'json'}}
    installed = client.put('/admin/api/engine-protocols/d0-smell', content=yaml.safe_dump(raw),
                           headers={**csrf_for(client), 'Content-Type': 'application/yaml', 'If-None-Match': '*'})
    assert installed.status_code == 201, installed.text
    created = add_remote(client, observations=True)
    assert created.status_code == 201, created.text
    connection = created.json()['service_registry']['services']['smell-box']['config']['connection']
    monkeypatch.setenv('REMOTE_JOB_TEST_CREDENTIAL', 'synthetic-service-job')
    connection['credentials'] = {cls: {'secret_ref': 'os.environ/REMOTE_JOB_TEST_CREDENTIAL',
                                      'origin': 'https://engine.example', 'header': 'Authorization', 'scheme': 'Bearer'}
                                  for cls in ('inference', 'control')}
    enabled = client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client),
                           json={'connection': connection, 'enabled': True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted, job = _job(public, key, recorder)
        content = public.get(submitted['content_url'], headers=_headers(key))
        assert content.status_code == 200 and content.content == b'remote-result'
        assert len(recorder.connections) == 4
        def json_response(payload):
            encoded = json.dumps(payload).encode()
            return (b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ' +
                    str(len(encoded)).encode() + b'\r\n\r\n' + encoded)
        recorder.responses.extend([
            json_response({'value': 'smell-1'}), json_response({'job': {'id': 'j'}}),
            json_response({'state': 'ready'}),
            b'HTTP/1.1 302 Found\r\nLocation: https://169.254.169.254/\r\nContent-Length: 0\r\n\r\n'])
        denied_job = public.post('/gateway/v1/media/jobs', headers=_headers(key), json={
            'intent': 'smell.infer', 'model': 'smell-1', 'input': {'vector': VECTOR}})
        assert denied_job.status_code == 202, denied_job.text
        for _ in range(100):
            denied_status = public.get('/gateway/v1/media/jobs/' + denied_job.json()['id'], headers=_headers(key)).json()
            if denied_status['status'] in {'succeeded', 'failed', 'canceled'}:
                break
            time.sleep(0.01)
        assert denied_status['status'] == 'failed' and denied_status['assets'] == [], denied_status
    sent = b''.join(recorder.writes)
    assert b'synthetic-service-job' in sent
    assert key.encode() not in sent
    assert 'synthetic-service-job' not in caplog.text
    assert len(recorder.connections) == 8  # four requests per job; no redirect target connection
    assert all(peer == ('93.184.216.34', 443) for peer in recorder.connections)
    records = client.get('/admin/api/activity/requests').json()['records']
    receipts = [row['receipt'] for row in records if row['receipt'].get('job_id') == submitted['id']]
    assert len(receipts) == 1 and receipts[0]['status'] == 'succeeded'
    from gateway import admin_store, media_jobs
    internal = media_jobs.get(submitted['id'], audience='internal', path=media_jobs.DB_PATH)
    assert internal['metadata']['remote_binding']['policy_generation']


def test_s6_remote_opt_out_cancels_running_job(owner, gateway, fake_upstreams, monkeypatch):
    from tests.support.remote_protocol import gateway_case, add_remote
    client, _, owner_id, plan_id = owner
    recorder = gateway_case(gateway, monkeypatch, fake_upstreams)
    recorder.pending = True
    assert _install_description(client).status_code == 201
    created = add_remote(client)
    assert created.status_code == 201, created.text
    enabled = client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client), json={'enabled': True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        response = public.post('/gateway/v1/media/jobs', headers=_headers(key), json={
            'intent': 'smell.infer', 'model': 'smell-1', 'input': {'vector': VECTOR}})
        assert response.status_code == 202, response.text
        job_id = response.json()['id']
        for _ in range(100):
            if any(b'GET /v1/infer/j ' in chunk for chunk in recorder.writes):
                break
            time.sleep(0.01)
        assert any(b'GET /v1/infer/j ' in chunk for chunk in recorder.writes)
        connection = created.json()['service_registry']['services']['smell-box']['config']['connection']
        connection['remote_dispatch']['enabled'] = False
        revoked = client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client), json={'connection': connection})
        assert revoked.status_code == 200, revoked.text
        count = len(recorder.connections)
        for _ in range(100):
            job = public.get('/gateway/v1/media/jobs/' + job_id, headers=_headers(key)).json()
            if job['status'] in {'succeeded', 'failed', 'canceled'}:
                break
            time.sleep(0.01)
        assert job['status'] == 'canceled', job
        assert len(recorder.connections) == count and not job['assets']
        refused = public.post('/gateway/v1/media/jobs', headers=_headers(key), json={
            'intent': 'smell.infer', 'model': 'smell-1', 'input': {'vector': VECTOR}})
        assert refused.status_code == 502, refused.text
        assert len(recorder.connections) == count
    receipts = [row['receipt'] for row in client.get('/admin/api/activity/requests').json()['records']
                if row['receipt'].get('job_id') == job_id]
    assert len(receipts) == 1 and receipts[0]['status'] == 'cancelled'



def test_s6_unrelated_registry_generation_leaves_running_remote_job(owner, gateway, fake_upstreams, monkeypatch):
    from tests.support.remote_protocol import gateway_case, add_remote
    client, _, owner_id, plan_id = owner
    recorder = gateway_case(gateway, monkeypatch, fake_upstreams)
    recorder.pending = True
    assert _install_description(client).status_code == 201
    assert add_remote(client).status_code == 201
    assert client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client),
                        json={'enabled': True}).status_code == 200
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted = public.post('/gateway/v1/media/jobs', headers=_headers(key), json={
            'intent': 'smell.infer', 'model': 'smell-1', 'input': {'vector': VECTOR}})
        assert submitted.status_code == 202, submitted.text
        job_id = submitted.json()['id']
        for _ in range(100):
            if '/v1/infer/j' in recorder.paths:
                break
            time.sleep(.01)
        assert '/v1/infer/j' in recorder.paths
        before = client.get('/admin/api/operator/service-registry').json()
        changed = client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client),
                               json={'description': 'Updated display metadata'})
        assert changed.status_code == 200, changed.text
        after = client.get('/admin/api/operator/service-registry').json()
        assert after != before
        recorder.pending = False
        for _ in range(200):
            job = public.get('/gateway/v1/media/jobs/' + job_id, headers=_headers(key)).json()
            if job['status'] in {'succeeded', 'failed', 'canceled'}:
                break
            time.sleep(.01)
        assert job['status'] == 'succeeded', job
        assert job['assets']


@pytest.mark.parametrize('writer', ['registry_put', 'config_patch', 'config_import', 'service_patch', 'service_add'])
def test_s6_non_owner_cannot_write_remote_policy_through_any_api(owner, gateway, writer):
    from tests.test_signin_who_can_enter import signed_in
    client, _, _, _ = owner
    assert _install_description(client).status_code == 201
    from tests.support.remote_protocol import add_remote
    assert add_remote(client).status_code == 201
    before = client.get('/admin/api/operator/service-registry').json()['service_registry']
    edited = json.loads(json.dumps(before))
    connection = edited['services']['smell-box']['config']['connection']
    connection['remote_dispatch'] = {'enabled': True, 'limits': {'total_s': 2}}
    admin, _ = signed_in(gateway, sub='remote-writer-admin', email='admin@example.test', groups=['/Trusted'])
    routes = {
        'registry_put': ('PUT', '/admin/api/operator/service-registry', edited),
        'config_patch': ('PATCH', '/admin/api/config/changes', {'items': [{'section': 'registry', 'value': edited}]}),
        'config_import': ('POST', '/admin/api/config/import', {'document': edited}),
        'service_patch': ('PATCH', '/admin/api/operator/services/smell-box', {'connection': connection}),
        'service_add': ('POST', '/admin/api/operator/services', {'name': 'remote-new', 'base_url': 'https://engine.example', 'protocol': 'd0-smell', 'cost_class': 'free-local', 'enabled': False, 'connection': connection}),
    }
    method, path, body = routes[writer]
    response = admin.request(method, path, headers=_write_headers(admin), json=body)
    assert response.status_code == 403, response.text
    assert client.get('/admin/api/operator/service-registry').json()['service_registry'] == before


def test_s6_public_job_get_strips_remote_binding_for_non_internal_audiences(owner, gateway, fake_upstreams, monkeypatch):
    from gateway import media_jobs
    from tests.support.remote_protocol import gateway_case, add_remote
    client, _, owner_id, plan_id = owner
    recorder = gateway_case(gateway, monkeypatch, fake_upstreams)
    assert _install_description(client).status_code == 201
    assert add_remote(client).status_code == 201
    enabled = client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client), json={'enabled': True})
    assert enabled.status_code == 200, enabled.text
    key = _app_key(client, owner_id, plan_id)
    with gateway.client() as public:
        submitted, _ = _job(public, key, recorder)
        response = public.get('/gateway/v1/media/jobs/' + submitted['id'], headers=_headers(key))
        assert response.status_code == 200, response.text
        internal = media_jobs.get(submitted['id'], audience='internal', path=media_jobs.DB_PATH)
        binding = internal['metadata']['remote_binding']
        assert binding['origin'] == 'https://engine.example:443'
        assert binding['service_id'] == 'smell-box'
        assert 'metadata' not in response.json()
        assert 'remote_binding' not in response.text and 'engine.example' not in response.text
        assert 'service_id' not in response.json()
        for audience in ('client', 'admin'):
            visible = media_jobs.get(submitted['id'], audience=audience, path=media_jobs.DB_PATH)
            assert 'metadata' not in visible
            assert 'remote_binding' not in json.dumps(visible)



@pytest.mark.parametrize('field', ['enabled', 'disabled'])
def test_s6_admin_can_disable_remote_service_but_only_owner_can_reenable(owner, gateway, field):
    from tests.support.remote_protocol import add_remote
    from tests.test_signin_who_can_enter import signed_in
    client, _, _, _ = owner
    assert _install_description(client).status_code == 201
    assert add_remote(client).status_code == 201
    path = '/admin/api/operator/services/smell-box'
    assert client.patch(path, headers=_write_headers(client), json={'enabled': True}).status_code == 200
    admin, _ = signed_in(gateway, sub='remote-disable-admin', email='admin@example.test', groups=['/Trusted'])
    disabled = admin.patch(path, headers=_write_headers(admin), json={field: field == 'disabled'})
    assert disabled.status_code == 200, disabled.text
    before = client.get('/admin/api/operator/service-registry').json()['service_registry']
    assert before['services']['smell-box']['enabled'] is False
    denied = admin.patch(path, headers=_write_headers(admin), json={field: field != 'disabled'})
    assert denied.status_code == 403, denied.text
    assert client.get('/admin/api/operator/service-registry').json()['service_registry'] == before
    assert client.patch(path, headers=_write_headers(client), json={'enabled': True}).status_code == 200


@pytest.mark.parametrize('reload_fails', [False, True])
def test_s6_registry_write_protects_next_legacy_send_before_hot_reload(owner, gateway, monkeypatch, reload_fails):
    import asyncio
    from gateway import engine_egress
    from gateway.engine_protocol.errors import ProtocolError
    from tests.support.remote_protocol import add_remote, SocketRecorder
    client, _, _, _ = owner
    assert _install_description(client).status_code == 201
    assert _add_engine(client).status_code == 201
    before = engine_egress._live
    assert not engine_egress.is_remote_destination('https://engine.example')
    if reload_fails:
        def fail():
            raise RuntimeError('synthetic reload failure')
        monkeypatch.setattr(gateway.proxy.ADMIN_STORE, 'on_service_registry_changed', fail)
    registry = client.get('/admin/api/operator/service-registry').json()['service_registry']
    config = registry['services']['smell-box']['config']
    config.update({'cost_class': 'free-local', 'native_passthrough': False,
                   'host': 'engine.example', 'port': 443, 'scheme': 'https',
                   'address': 'https://engine.example', 'base_url': 'https://engine.example'})
    config['connection'].update({'address': 'https://engine.example', 'remote_dispatch': {'enabled': True}})
    response = client.put('/admin/api/operator/service-registry', headers=_write_headers(client), json=registry)
    assert response.status_code == (500 if reload_fails else 200), response.text
    if reload_fails:
        assert response.json()['error']['code'] == 'registry_saved_not_applied'
    assert engine_egress._live is not before
    recorder = SocketRecorder(monkeypatch)
    async def send():
        async with engine_egress.async_client() as legacy:
            with pytest.raises(ProtocolError):
                await legacy.get('https://engine.example/health', extensions=engine_egress.probe())
    asyncio.run(send())
    assert not recorder.connections and not recorder.writes


@pytest.mark.parametrize('writer', ['plain', 'audit', 'coupled', 'transaction'])
def test_s6_every_registry_writer_refreshes_legacy_remote_protection(owner, gateway, writer):
    from types import SimpleNamespace
    from gateway import admin_store, engine_egress
    client, _, _, _ = owner
    assert _install_description(client).status_code == 201
    assert _add_engine(client).status_code == 201
    current = admin_store.get_service_registry_with_generation(path=gateway.path)
    registry = current['value']
    cfg = registry['services']['smell-box']['config']
    cfg['connection'].update({'address': 'https://engine.example', 'remote_dispatch': {'enabled': True}})
    cfg.update({'cost_class': 'free-local', 'native_passthrough': False,
                'host': 'engine.example', 'port': 443, 'scheme': 'https',
                'address': 'https://engine.example', 'base_url': 'https://engine.example'})
    before = engine_egress._live
    common = {'expected_generation': current['operator_settings_generation'], 'updated_by': 'test-owner',
              'actor': SimpleNamespace(roles={'owner'})}
    if writer == 'plain':
        admin_store.write_service_registry(registry, path=gateway.path, **common)
    elif writer == 'audit':
        admin_store.write_service_registry_with_audit(registry, path=gateway.path, audit_action='test',
            audit_actor_kind='user', audit_actor_id='test-owner', audit_actor_label=None,
            audit_target_kind='test', audit_target_id='test', **common)
    elif writer == 'coupled':
        admin_store.write_service_registry_and_setting_with_audits(registry, path=gateway.path,
            setting_key='test', setting_value={}, audits=[], **common)
    else:
        with admin_store._conn(gateway.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            admin_store.write_service_registry_in_transaction(conn, registry, now=1, **common)
            conn.commit()
    assert engine_egress._live is not before
    import httpx
    from gateway.engine_protocol.errors import ProtocolError
    with pytest.raises(ProtocolError):
        engine_egress.check_request(httpx.Request('GET', 'https://engine.example/health'))


@pytest.mark.parametrize('wire', ['http', 'websocket'])
def test_s6_cli_opt_in_refuses_next_legacy_send_without_reload(owner, gateway, monkeypatch, wire):
    import asyncio
    import subprocess
    import sys
    from gateway import engine_egress
    from gateway.engine_protocol.errors import ProtocolError
    from tests.support.remote_protocol import SocketRecorder
    client, _, _, _ = owner
    assert _install_description(client).status_code == 201
    assert _add_engine(client).status_code == 201
    assert not engine_egress.is_remote_destination('https://engine.example')
    old_address = client.get('/admin/api/operator/service-registry').json()['service_registry']['services']['smell-box']['config']['connection']['address']
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from gateway import admin_store
path = Path(sys.argv[1])
current = admin_store.get_service_registry_with_generation(path=path)
value = current['value']
config = value['services']['smell-box']['config']
config.update({'cost_class': 'free-local', 'native_passthrough': False, 'host': 'engine.example',
 'port': 443, 'scheme': 'https', 'address': 'https://engine.example', 'base_url': 'https://engine.example'})
config['connection'].update({'address': 'https://engine.example', 'remote_dispatch': {'enabled': True}})
admin_store.write_service_registry(value, path=path, actor=SimpleNamespace(roles={'owner'}),
 updated_by='synthetic-cli', expected_generation=current['operator_settings_generation'])
"""
    result = subprocess.run([sys.executable, '-c', script, str(gateway.path)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert not engine_egress.is_remote_destination('https://engine.example')
    recorder = SocketRecorder(monkeypatch)
    async def check():
        if wire == 'websocket':
            from gateway.engine_protocol.node_graph import NodeGraphAdapter
            from gateway.engine_protocol.types import Connection
            with pytest.raises(ProtocolError):
                await anext(NodeGraphAdapter().watch(Connection(address=old_address)))
        else:
            async with engine_egress.async_client() as legacy:
                for address in (old_address, 'https://engine.example'):
                    with pytest.raises(ProtocolError):
                        await legacy.get(address + '/health')
    asyncio.run(check())
    assert engine_egress.is_remote_destination('https://engine.example')
    assert not recorder.connections and not recorder.writes



@pytest.mark.parametrize('io', ['read', 'write'])
def test_s6_external_process_revoke_stops_next_socket_io_without_watcher(owner, gateway, io):
    import asyncio
    import subprocess
    import sys
    from gateway.remote_engine import factory_from_store
    from gateway.remote_engine_budget import GuardedStream
    from tests.support.remote_protocol import add_remote
    client, _, _, _ = owner
    assert _install_description(client).status_code == 201
    assert add_remote(client).status_code == 201
    assert client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client), json={'enabled': True}).status_code == 200
    factory = factory_from_store()
    assert factory.db_path == gateway.path
    bound = factory.transport(factory.admit('smell-box'))
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from gateway import admin_store
path = Path(sys.argv[1])
current = admin_store.get_service_registry_with_generation(path=path)
value = current['value']
value['services']['smell-box']['config']['connection']['remote_dispatch']['enabled'] = False
admin_store.write_service_registry(value, path=path, actor=SimpleNamespace(roles={'owner'}),
    updated_by='synthetic-cli', expected_generation=current['operator_settings_generation'])
"""
    result = subprocess.run([sys.executable, '-c', script, str(gateway.path)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert not bound.revoked and bound.monitor is None  # no shared-memory callback or watcher can help
    calls = []
    class Stream:
        async def read(self, *args, **kwargs):
            calls.append('read')
            return b''
        async def write(self, *args, **kwargs):
            calls.append('write')
    async def check():
        stream = GuardedStream(Stream(), bound)
        with pytest.raises(asyncio.CancelledError):
            await (stream.read(1024) if io == 'read' else stream.write(b'synthetic'))
    asyncio.run(check())
    assert not calls



@pytest.mark.parametrize('pre_layering', [False, True])
def test_s6_startup_migrations_preserve_remote_authority(owner, gateway, pre_layering):
    from gateway import admin_store, service_registry as sr, registry_layers, workflow_schema_migration
    from gateway.remote_engine import authority_record, factory_from_store
    from tests.registry_test_helpers import write_legacy_registry_for_test
    from tests.test_workflow_schema_migration import _owner_record, _v1
    from tests.support.remote_protocol import add_remote
    client, _, _, _ = owner
    assert _install_description(client).status_code == 201
    assert add_remote(client).status_code == 201
    assert client.patch('/admin/api/operator/services/smell-box', headers=_write_headers(client), json={'enabled': True}).status_code == 200
    current = admin_store.get_service_registry_with_generation(path=gateway.path)
    if pre_layering:
        stored = current['value']
    else:
        stored = json.loads(admin_store.get_service_registry_json_with_generation(path=gateway.path)['value_json'])
    stored.setdefault('workflows', {})['review.workflow'] = _owner_record('review.workflow', _v1())
    write_legacy_registry_for_test(stored, path=gateway.path)
    steps = (registry_layers.LAYERING_STEP, workflow_schema_migration.STEP, sr.WORKFLOW_RECORD_STEP)
    with admin_store._conn(gateway.path) as conn:
        conn.executemany('DELETE FROM schema_migration_steps WHERE name=?', [(name,) for name in steps])
        conn.commit()
    before = admin_store.get_service_registry_with_generation(path=gateway.path)['value']['services']['smell-box']
    factory = factory_from_store()
    capability = factory.admit('smell-box')
    boot, problem = gateway.proxy._boot_effective_runtime_config(dict(gateway.proxy.config))
    assert problem is None, problem
    after = admin_store.get_service_registry_with_generation(path=gateway.path)['value']['services']['smell-box']
    assert authority_record(after) == authority_record(before)
    assert boot['backends']['smell-box']['connection']['remote_dispatch']['enabled'] is True
    assert all(admin_store.migration_step_recorded(name, path=gateway.path) for name in steps)
    factory.check(capability, service_id='smell-box', address='https://engine.example')
    generation = admin_store.service_registry_generation(path=gateway.path)
    again, problem = gateway.proxy._boot_effective_runtime_config(dict(gateway.proxy.config))
    assert problem is None and again['backends']['smell-box']['enabled'] is True
    assert admin_store.service_registry_generation(path=gateway.path) == generation

