"""A synthetic stem separator for the declared-job tests: one audio file in, N named audio files out.

The engine is a plain ASGI app on the fake upstream router. It speaks the wire of ``registry/protocols/audio-separate.yml``:
``POST /v1/separate`` (multipart ``audio`` and ``model``), ``GET /v1/jobs/{id}`` (state and the stem names) and
``GET /v1/jobs/{id}/stems/{name}`` (one tiny valid WAV per stem), ``DELETE /v1/jobs/{id}`` to cancel. It records exactly
what it received, so a test can compare the bytes that reached it with the bytes the caller bound. Nothing here patches
product code.
"""
from __future__ import annotations

import email.parser
import email.policy
import json
import struct
import time
from pathlib import Path

from tests.support.declared_file_engine import WAV, headers, submit  # noqa: F401
from tests.test_owner_engine_chain_smell import EmptyModelCatalog, SmellEngine, _add_engine, _write_headers
from tests.test_signin_who_can_enter import csrf_for

DESCRIPTION = Path(__file__).resolve().parents[2] / "registry" / "protocols" / "audio-separate.yml"
ENGINE_ADDRESS = "127.0.0.1:18303"
STEMS = {2: ["vocals", "accompaniment"], 4: ["vocals", "drums", "bass", "other"],
         6: ["vocals", "drums", "bass", "guitar", "piano", "other"]}


def stem_wav(index: int) -> bytes:
    """A real mono 8 kHz WAV of ``index + 2`` silent samples, so every stem has distinct bytes and a valid header."""
    count = index + 2
    data = b"\x00\x00" * count
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


class StemsEngine(SmellEngine):
    """Separates every upload into ``stems`` named files and records each submit, fetch and cancel it gets."""

    def __init__(self, stems: list[str] | None = None) -> None:
        super().__init__()
        self.stems = list(stems if stems is not None else STEMS[4])
        self.state = "ready"
        self.submits: list[dict[str, dict]] = []
        self.fetches: list[str] = []
        self.cancels: list[str] = []
        self.refuse: int | None = None  # submit answers this status, with words only the engine knows
        self.media: dict[str, bytes] = {}  # stem name -> FLAC bytes to serve in place of the WAV
        self.models: list[str] = []
        self.unloads = 0

    def files(self) -> dict[str, bytes]:
        return {name: stem_wav(index) for index, name in enumerate(self.stems)}

    async def _reply(self, send, status: int, content: bytes, media_type: str) -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", media_type.encode()), (b"content-length", str(len(content)).encode())]})
        await send({"type": "http.response.body", "body": content})

    async def __call__(self, scope, receive, send):
        method, path = scope["method"], scope["path"]
        if method == "POST" and path == "/v1/separate":
            body = b""
            while True:
                message = await receive()
                body += message.get("body", b"")
                if not message.get("more_body"):
                    break
            parsed = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                b"Content-Type: " + dict(scope["headers"])[b"content-type"] + b"\r\n\r\n" + body)
            parts = {}
            for part in parsed.iter_parts():
                parts[part.get_param("name", header="content-disposition")] = {
                    "filename": part.get_filename(), "content_type": part.get_content_type(),
                    "bytes": part.get_payload(decode=True)}
            self.submits.append(parts)
            if self.refuse is not None:
                said = json.dumps({"error": {"message": "private detail /srv/engine"}}).encode()
                await self._reply(send, self.refuse, said, "application/json")
                return
            await self._reply(send, 200, json.dumps({"job": {"id": "sep-1"}}).encode(), "application/json")
            return
        if method == "GET" and path == "/v1/models":
            listed = {"object": "list", "data": [{"id": model, "object": "model"} for model in self.models]}
            await self._reply(send, 200, json.dumps(listed).encode(), "application/json")
            return
        if method == "GET" and path == "/v1/jobs/sep-1":
            answer = {"state": self.state, "stems": self.stems if self.state == "ready" else []}
            await self._reply(send, 200, json.dumps(answer).encode(), "application/json")
            return
        if method == "GET" and path.startswith("/v1/jobs/sep-1/stems/"):
            name = path.rsplit("/", 1)[1]
            self.fetches.append(name)
            files = self.files()
            if name in self.media:
                await self._reply(send, 200, self.media[name], "audio/flac")
                return
            if name in files:
                await self._reply(send, 200, files[name], "audio/wav")
                return
        if method == "POST" and path == "/v1/unload":
            self.unloads += 1
            await self._reply(send, 200, b"{}", "application/json")
            return
        if method == "DELETE" and path == "/v1/jobs/sep-1":
            self.cancels.append(path)
            await self._reply(send, 200, b"{}", "application/json")
            return
        await self._reply(send, 404, b"{}", "application/json")


def start_engine(client, fake_upstreams, *, stems: list[str] | None = None, models=("stems-a",)) -> StemsEngine:
    """Add an engine record that names the shipped description and turn it on, through the owner routes the web UI uses."""
    engine = StemsEngine(stems)
    engine.models = list(models)
    fake_upstreams.router.add(ENGINE_ADDRESS, engine)
    fake_upstreams.router.add("127.0.0.1:4011", EmptyModelCatalog())
    created = _add_engine(
        client, capabilities=["audio.separate"],
        models=[{"id": model, "public_name": model} for model in models],
        values={"address": f"http://{ENGINE_ADDRESS}", "dispatch": "protocol", "protocol_description": "audio-separate"})
    assert created.status_code == 201, created.text
    enabled = client.patch("/admin/api/operator/services/smell-box", headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    return engine


def separate(asset_id: str, model: str = "stems-a") -> dict:
    return {"intent": "audio.separate", "model": model, "input": {}, "files": {"audio": {"asset_id": asset_id}}}


def app_and_key(client, owner_id, plan_id, name: str = "stems-app", kind: str = "service") -> tuple[str, str]:
    """An app and one key for it: ``(app id, api key)``."""
    app = client.post("/admin/api/apps", headers=csrf_for(client),
                      json={"name": name, "kind": kind, "access_plan": plan_id, "owner_user_id": owner_id})
    assert app.status_code == 201, app.text
    app_id = app.json()["app"]["id"]
    key = client.post(f"/admin/api/apps/{app_id}/keys", headers=csrf_for(client), json={"display_name": "k"})
    assert key.status_code == 201, key.text
    return app_id, key.json()["credential"]["api_key"]


def song_in_library(app_id: str, content: bytes = WAV) -> str:
    """A song already in the app's Library, stored the way a finished job stores a file."""
    import proxy
    from gateway.ownership import principal_key
    return proxy.store_asset_bytes(content, kind="aud", suffix=".wav", owner_key_hash=principal_key("app", app_id))


def wait(public, key, submitted):
    """Poll the job until it ends (``canceled`` is the public spelling) and return its document."""
    job = None
    for _ in range(200):
        response = public.get("/gateway/v1/media/jobs/" + submitted["id"], headers=headers(key))
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] in {"succeeded", "failed", "canceled"}:
            return job
        time.sleep(0.1)
    raise AssertionError(job)
