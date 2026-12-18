"""A transcription reply has the shape the caller asked for, whatever the engine sent back.

Some engines answer every request with a JSON object and add their own fields beside the text. The OpenAI contract
says response_format=text returns the bare text, and a JSON reply carries the transcript fields only. The service
record already declares the extra fields to drop as response transform rows (data); a whole-file reply now runs them
too, not only a chunked one.
"""
import asyncio
import dataclasses
import json
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import Request

import proxy
from gateway import stt_chunking
from gateway.stt_chunk_transform_migration import TIMING_DIAGNOSTIC_ROW
from tests.support.access import access_context
from tests.support.fake_upstream.transport import HandlerTransport, HostRouter
from tests.test_stt_chunking import _config, _multipart_body

JSON = {"content-type": "application/json"}
ENGINE_REPLY = json.dumps({"text": "salaam", "timing": {"wall_ms": 12.5}}).encode()


def _reply(body: bytes, headers=JSON) -> stt_chunking.UpstreamResponse:
    return stt_chunking.UpstreamResponse(200, body, headers)


def test_text_asked_and_json_answered_gives_the_bare_text():
    response = proxy._stt_response_from_upstream(_reply(ENGINE_REPLY), response_format="text")
    assert response.body == b"salaam\n"
    assert response.headers["content-type"] == "text/plain; charset=utf-8"


def test_text_asked_and_text_answered_passes_byte_for_byte():
    response = proxy._stt_response_from_upstream(_reply(b"salaam", {"content-type": "text/plain"}), response_format="text")
    assert response.body == b"salaam"


def test_the_service_rows_drop_the_engine_fields_from_a_json_reply():
    response = proxy._stt_response_from_upstream(_reply(ENGINE_REPLY), response_format="json",
                                                 response_transforms=[TIMING_DIAGNOSTIC_ROW])
    assert json.loads(response.body) == {"text": "salaam"}


def test_with_no_row_the_engine_reply_is_unchanged_to_the_byte():
    body = b'{"text":  "salaam",  "timing": {"wall_ms": 12.5}}'
    assert proxy._stt_response_from_upstream(_reply(body), response_format="json").body == body


def test_a_row_that_cannot_run_leaves_the_reply_as_the_engine_sent_it():
    broken = {"kind": "clamp", "phase": "response", "param": "text", "min": 0, "max": 1}
    response = proxy._stt_response_from_upstream(_reply(ENGINE_REPLY), response_transforms=[broken])
    assert response.status_code == 200
    assert json.loads(response.body)["text"] == "salaam"


def test_empty_json_text_still_becomes_one_space():
    response = proxy._stt_response_from_upstream(_reply(b'{"text": ""}'), response_format="json")
    assert json.loads(response.body) == {"text": " "}


def _route(tmp_path, monkeypatch, response_format: str) -> object:
    router = HostRouter(monkeypatch)

    async def run():
        body, content_type = _multipart_body(fields=(("model", "whisper-1"), ("response_format", response_format)))
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Future()

        async def engine(request):
            return httpx.Response(200, content=ENGINE_REPLY, headers=JSON)

        router.add_transport("127.0.0.1:9876", HandlerTransport(engine))
        config = _config(tmp_path, enabled=False)  # a whole-file reply, not a chunk plan
        config = dataclasses.replace(config, backend_config={**config.backend_config, "transforms": [TIMING_DIAGNOSTIC_ROW]})
        request = Request({"type": "http", "method": "POST", "path": "/v1/audio/transcriptions",
                           "headers": [(b"content-type", content_type.encode())]}, receive)
        with (
            patch.dict(proxy.config["backends"]),
            patch.object(proxy, "_stt_execution_snapshot", return_value=config),
            patch.object(stt_chunking, "probe_audio", new=AsyncMock(return_value=stt_chunking.ProbedAudio(2, 8000, 1))),
            patch.object(proxy.receipt_store, "begin"),
            patch.object(proxy.receipt_store, "finalize", return_value=True),
        ):
            proxy.config["backends"].pop("stt-parakeet-gpu", None)
            return await proxy.proxy_stt_request(request, access_context())

    return asyncio.run(run())


def test_the_route_returns_text_when_text_was_asked(tmp_path, monkeypatch):
    response = _route(tmp_path, monkeypatch, "text")
    assert response.status_code == 200
    assert response.body == b"salaam\n"


def test_the_route_runs_the_service_rows_on_a_whole_file_json_reply(tmp_path, monkeypatch):
    response = _route(tmp_path, monkeypatch, "json")
    assert response.status_code == 200, response.body
    assert json.loads(response.body) == {"text": "salaam"}
