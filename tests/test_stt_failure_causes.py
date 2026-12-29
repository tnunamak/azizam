"""Every failed speech-to-text request names its cause: the receipt, the error body and the journal agree.

Faults are injected through the real route (``/v1/audio/transcriptions`` on the app, the dispatcher, the adapter, the
chunk loop, the real ffmpeg on a small synthetic recording). The fake engine sits on the wire, so a fault can come
before, during or after the request body goes out. Each case asserts the HTTP status and code (unchanged by the cause),
the cause, the stage and the piece, the receipt's ``stt`` facts, and the one journal line.
"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import threading
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import Response
from starlette.requests import Request

import proxy
from gateway import off_loop_spawn, problem_reports, stt_chunking, stt_failure
from gateway.backends.cancellation import CancellationRegistry, CancellationRegistryFull
from tests.speech_tier_helpers import SttCase, _multipart, _wav_bytes
from tests.support.access import access_context
from tests.support.fake_upstream import HostRouter

SECONDS = 0.9
FIELDS = [("model", "stt-fast"), ("prompt", "never-in-a-log-or-a-body")]
CHUNKING = {"enabled": True, "threshold_seconds": 0.3, "target_seconds": 0.25, "search_seconds": 0.05,
            "max_segment_seconds": 0.3, "setup_failure_policy": "error"}
OK = {"text": "piece"}
PIECES = 4  # what 0.9 s is cut into at a 0.25 s target (a clean run asserts it)
SECRET = "/etc/secret-key token-live-123"  # stands for anything an exception or an engine can say that must stay in


class _Rig(SttCase):
    def runTest(self) -> None:  # unittest needs one method name to build the case
        pass


class _Reports:
    """A stand-in for the problem-report store: it records what it is given."""

    def __init__(self):
        self.incidents = []

    def note_failure(self, caller, info):
        pass

    async def submit(self, caller, args):
        self.incidents.append(dict(args))
        return {"status": "recorded"}


@pytest.fixture
def rig(capsys, monkeypatch):
    monkeypatch.setattr(stt_failure, "RETRY_DELAYS_S", (0, 0))
    case = _Rig()
    case.setUp()
    # One engine and no tier behind it, so a failed attempt is the request's failure and nothing else answers it.
    for other in ("stt", "stt-parakeet-gpu", "stt-canary"):
        case.cfg["backends"].pop(other, None)
    case.finalized = []
    proxy.receipt_store.finalize.side_effect = lambda receipt: case.finalized.append(receipt) or True
    reports = _Reports()
    case.incidents = reports.incidents
    with patch.object(proxy, "PROBLEM_REPORTS", reports), patch.object(stt_failure, "memory_pressure_avg10", return_value=0.0):
        yield case
    case.doCleanups()


# -- the engine, on the wire --------------------------------------------------------------------------------------

class Wire(httpx.AsyncBaseTransport):
    """What stands where the network is: the engine decides what it reads of the request and what it answers.

    (httpx's own mock transport reads the whole request first, so a fault before or during the body cannot be made.)
    """

    def __init__(self, engine):
        self.engine = engine

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.engine(request)


def use_wire(rig, engine) -> None:
    """Every request the gateway sends to an engine on this machine (the rig's engines are all on 127.0.0.1) meets ``engine``."""
    monkeypatch = pytest.MonkeyPatch()
    rig.addCleanup(monkeypatch.undo)
    HostRouter(monkeypatch).add_transport("127.0.0.1", Wire(engine))


# ``phase``: where in the request the fault comes. before: the connection is refused. during: part of the body has gone
# out. after: the whole body has gone out, and the engine had it.
Fault = namedtuple("Fault", "phase make")


class Engine:
    """A fake engine: the n-th request meets ``faults[n]``; every other request is answered with a clean transcript."""

    def __init__(self, faults=None, *, sticky=False):
        self.n = 0
        self.faults = faults or {}
        self.sticky = sticky  # once a fault has come, every later request meets it too (a part sent again fails again)
        self.last = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.n += 1
        fault = self.faults.get(self.n) or (self.last if self.sticky else None)
        self.last = fault or self.last
        if fault is None:
            await request.aread()
            return httpx.Response(200, json=OK)
        if fault.phase == "during":
            async for _part in request.stream:
                break
        elif fault.phase == "after":
            await request.aread()
        return fault.make()


def replying(make):
    """An engine that takes the whole request, then answers ``make(request)``."""
    async def engine(request):
        await request.aread()
        return make(request)
    return engine


def raising(error):
    def make():
        raise error
    return make


def at_piece(piece, phase, make):
    return Engine({piece: Fault(phase, make)}, sticky=True)


def call(rig, engine=None, *, chunking=None, seconds=SECONDS, fields=FIELDS, audio=None):
    rig.cfg["backends"]["stt-nemotron"]["chunking"].update(CHUNKING, **(chunking or {}))
    use_wire(rig, engine if engine is not None else Engine())
    response = rig._post(list(fields), audio=audio if audio is not None else _wav_bytes(16000, 1, seconds))
    assert len(rig.finalized) == 1
    return response, rig.finalized[0]


def body_error(response) -> dict:
    return json.loads(response.content)["error"]


def journal(capsys) -> list[str]:
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("[stt] failed")]


def check(capsys, response, receipt, *, http, cause, stage, piece=None, pieces=None, retryable, detail=None, done=None):
    """The answer, the receipt and the journal all say the same thing."""
    assert (response.status_code, body_error(response)["code"]) == http, response.content
    error = body_error(response)
    expected = {"cause": cause, "stage": stage, "piece": piece, "pieces": pieces, "retryable": retryable}
    assert {key: error[key] for key in expected} == expected
    stt = receipt.metadata["stt"]
    assert stt["failure"] == {**expected, "detail": detail or {}}
    if pieces is None:
        assert "plan" not in stt and "progress" not in stt
    else:
        assert stt["plan"]["pieces"] == pieces
        assert stt["progress"]["pieces_done"] == (piece - 1 if done is None else done)
    assert "chunked" not in stt
    lines = journal(capsys)
    assert len(lines) == 1, lines
    assert f"request_id={receipt.request_id} cause={cause} stage={stage}" in lines[0]
    assert (f"piece={piece}/{pieces}" in lines[0]) == (piece is not None)
    assert "never-in-a-log-or-a-body" not in lines[0] + response.text + json.dumps(stt)  # the prompt text stays out


# -- the engine fails at a piece ------------------------------------------------------------------------------------

def _status(code):
    return lambda: httpx.Response(code, json={"error": {"message": "refused"}})


# fault -> (phase, make, the answer's (status, code or None for the engine's own), cause, stage, retryable, detail).
# Before the whole body is out the engine cannot have done the work, so a failure is safe to send again (stage send).
# After it, the engine may have, whatever it then did (timed out, dropped the connection, answered 5xx): nothing is
# safe to ask again blindly, because a priced engine would charge twice.
ENGINE_FAULTS = {
    "connect refused": ("before", raising(httpx.ConnectError("refused")), (502, "stt_backend_unavailable"),
                        "engine_unavailable", "send", True, {}),
    "reset during the upload": ("during", raising(httpx.WriteError("reset")), (502, "stt_backend_connection_lost"),
                                "engine_connection_lost", "send", True, {}),
    "write timeout during the upload": ("during", raising(httpx.WriteTimeout("slow")), (504, "stt_request_timeout"),
                                        "engine_timeout", "send", True, {}),
    "reset after the upload": ("after", raising(httpx.ReadError("reset")), (502, "stt_backend_connection_lost"),
                               "engine_connection_lost", "read", False, {}),
    "timeout after the upload": ("after", raising(httpx.ReadTimeout("slow")), (504, "stt_request_timeout"),
                                 "engine_timeout", "read", False, {}),
    "engine 500": ("after", _status(500), (500, None), "engine_refused", "read", False, {"status": 500}),
    "engine 503": ("after", _status(503), (503, None), "engine_refused", "read", True, {"status": 503}),
    "engine 429": ("after", _status(429), (429, None), "engine_refused", "read", True, {"status": 429}),
    "engine 400": ("after", _status(400), (400, None), "engine_refused", "read", False, {"status": 400}),
    "oversize reply": ("after", lambda: httpx.Response(200, content=b'{"text":"' + b"x" * 5000 + b'"}'),
                       (502, "stt_chunk_attempt_failed"), "response_too_large", "read", False, {}),
    "bad json": ("after", lambda: httpx.Response(200, content=b"not json"),
                 (502, "invalid_stt_chunk_response"), "invalid_backend_payload", "read", False, {}),
}


def _engine_fault(rig, capsys, fault, piece):
    phase, make, http, cause, stage, retryable, detail = ENGINE_FAULTS[fault]
    response, receipt = call(rig, at_piece(piece, phase, make), chunking={"max_response_bytes": 2000})
    code = http[1] or body_error(response)["code"]  # an engine's own error keeps whatever code it carries
    check(capsys, response, receipt, http=(http[0], code), cause=cause, stage=stage, piece=piece,
          pieces=PIECES, retryable=retryable, detail=detail)


@pytest.mark.parametrize("piece", [1, 3, PIECES], ids=["first", "middle", "last"])
def test_the_piece_that_failed_is_named_whichever_it_is(rig, capsys, piece):
    _engine_fault(rig, capsys, "connect refused", piece)


@pytest.mark.parametrize("fault", [name for name in ENGINE_FAULTS if name != "connect refused"])
def test_an_engine_fault_names_its_cause_stage_and_whether_it_can_be_sent_again(rig, capsys, fault):
    _engine_fault(rig, capsys, fault, 3)


@pytest.mark.parametrize("status,code,words,cause", [
    (400, "unknown", "No speech detected.", "no_speech"),
    (422, "no_speech", "Recording refused.", "no_speech"),
    (400, "unknown", "Silence detection is unavailable.", "engine_refused"),
    (503, "no_speech", "No speech detected.", "engine_refused"),
])
def test_a_refused_recording_names_only_the_recognized_cause(rig, status, code, words, cause):
    response, receipt = call(rig, replying(lambda request: httpx.Response(
        status, json={"error": {"message": f"{words} {SECRET}", "code": code}})), seconds=0.2)
    error = body_error(response)
    assert response.status_code == status
    assert error["cause"] == receipt.metadata["stt"]["failure"]["cause"] == cause
    if cause == "no_speech":
        assert error["message"] == "The speech engine could not detect speech in the audio."
    assert SECRET not in response.text + json.dumps(receipt.metadata["stt"])


def test_an_engine_redirect_keeps_its_status_and_names_its_cause_whatever_its_body_is(rig, capsys):
    """A redirect is not followed or passed on: the caller gets the cause in an error object, never the engine's words."""
    response, receipt = call(rig, replying(lambda request: httpx.Response(
        302, headers={"location": "http://elsewhere/"}, content=b"private upstream detail " + SECRET.encode())),
        seconds=0.2)  # short: it goes to the engine whole
    error = body_error(response)
    assert response.status_code == 302 and (error["cause"], error["stage"], error["retryable"]) == ("engine_refused", "read", False)
    assert "location" not in response.headers and SECRET not in response.text and "private upstream" not in response.text
    assert receipt.metadata["stt"]["failure"]["cause"] == "engine_refused" and len(journal(capsys)) == 1


def test_an_engine_answer_that_is_a_redirect_is_a_refusal_with_its_status(rig, capsys):
    response, receipt = call(rig, at_piece(2, "after", lambda: httpx.Response(302, headers={"location": "http://elsewhere/"})))
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"], failure["piece"], failure["retryable"], failure["detail"]) == (
        "engine_refused", "read", 2, False, {"status": 302})
    assert receipt.status == "failed" and len(journal(capsys)) == 1


# -- a media tool fails at a stage ---------------------------------------------------------------------------------

# What replaces the media command (an argv), or what is raised in place of starting it.
MEDIA_FAULTS = {
    "exit 1": ["sh", "-c", "exit 1"],
    "killed": ["sh", "-c", "kill -9 $$"],
    "no memory to spawn": OSError(errno.ENOMEM, "x"),
    "no space to spawn": OSError(errno.ENOSPC, "x"),
}
# (kind of command, which one of its kind) -> the answer for each fault: (status, code, cause, retryable, detail).
# The engine takes 16 kHz WAV only, so a recording is first probed and converted ("normalize", the first probe and the
# first decode), then probed and decoded again to plan its cut ("plan", the second of each). A tool that refuses the
# file in a decode (or the normalizing probe) means the caller's file is not audio (400); one that was killed did not
# refuse anything, so it keeps its own cause though the answer stays the same. A tool that could not start raised its
# OSError before and raises it still, so the caller gets the answer it always got (502 stt_proxy_error) and the errno
# names the cause. A failed cut is the request's failure, whichever piece.
SETUP = (502, "stt_media_setup_failed")
ATTEMPT = (502, "stt_chunk_attempt_failed")
PROXY = (502, "stt_proxy_error")
NOT_AUDIO = (400, "invalid_value")
# (the planning step turns an OSError into a setup failure itself, so there a spawn failure answers 502 stt_media_setup_failed)
# What memory looked like (the test server has plenty) when a failure was read as low memory.
CALM = {"psi_avg10": 0.0, "mem_available_gib": 64.0}
SPAWN_FAILS = {"no memory to spawn": (*PROXY, "low_memory", False, {"errno": "ENOMEM", **CALM}),
               "no space to spawn": (*PROXY, "disk_full", False, {"errno": "ENOSPC"})}
SPAWN_WHILE_PLANNING = {"no memory to spawn": (*SETUP, "low_memory", False, {"errno": "ENOMEM", **CALM}),
                        "no space to spawn": (*SETUP, "disk_full", False, {"errno": "ENOSPC"})}
REFUSED = {"exit 1": (*NOT_AUDIO, "invalid_audio", False, {}),
           "killed": (*NOT_AUDIO, "media_tool_failed", False, {"signal": "SIGKILL"})}
MEDIA_ANSWERS = {
    ("probe", 1): {**REFUSED, **SPAWN_FAILS},
    ("decode", 1): {**REFUSED, **SPAWN_FAILS},
    ("probe", 2): {"exit 1": (*SETUP, "media_tool_failed", False, {"exit_code": 1}),
                   "killed": (*SETUP, "media_tool_failed", False, {"signal": "SIGKILL"}), **SPAWN_WHILE_PLANNING},
    ("decode", 2): {**REFUSED, **SPAWN_WHILE_PLANNING},
    ("extract", 3): {"exit 1": (*ATTEMPT, "media_tool_failed", False, {"exit_code": 1}),
                     "killed": (*ATTEMPT, "media_tool_failed", False, {"signal": "SIGKILL"}), **SPAWN_FAILS},
}


class FaultingMedia:
    """Makes the n-th media command of a kind fail: ``probe`` (ffprobe), ``decode`` (the planning decode) or ``extract``
    (the n-th cut of a piece). The rest run for real."""

    def __init__(self, kind, nth, fault):
        self.kind, self.nth, self.fault = kind, nth, fault
        self.counts = {"probe": 0, "decode": 0, "extract": 0}
        self.real = off_loop_spawn.start

    async def __call__(self, argv, **kwargs):
        kind = "probe" if argv[0] == "ffprobe" else "extract" if any("atrim=" in arg for arg in argv) else "decode"
        self.counts[kind] += 1
        if kind == self.kind and self.counts[kind] == self.nth:
            if isinstance(self.fault, OSError):
                raise self.fault
            return await self.real(self.fault, **kwargs)
        return await self.real(argv, **kwargs)


@pytest.mark.parametrize("fault", list(MEDIA_FAULTS))
@pytest.mark.parametrize("kind,nth", list(MEDIA_ANSWERS))
def test_a_media_tool_fault_names_its_cause_and_stage(rig, capsys, kind, nth, fault):
    status, code, cause, retryable, detail = MEDIA_ANSWERS[kind, nth][fault]
    with patch.object(off_loop_spawn, "start", FaultingMedia(kind, nth, MEDIA_FAULTS[fault])):
        response, receipt = call(rig)
    per_piece = kind == "extract"
    check(capsys, response, receipt, http=(status, code), cause=cause, stage=kind, piece=nth if per_piece else None,
          pieces=PIECES if per_piece else None, retryable=retryable, detail=detail)


def test_a_whole_file_check_that_cannot_decode_the_file_is_a_decode_failure(rig, capsys):
    """A recording that is not cut is still decoded once to check its length: that decode, not the probe, failed."""
    with patch.object(off_loop_spawn, "start", FaultingMedia("decode", 2, MEDIA_FAULTS["exit 1"])):
        response, receipt = call(rig, chunking={"enabled": False})
    check(capsys, response, receipt, http=NOT_AUDIO, cause="invalid_audio", stage="decode", retryable=False)


def test_a_child_killed_while_memory_is_short_is_a_low_memory_failure(rig, capsys):
    with patch.object(off_loop_spawn, "start", FaultingMedia("extract", 2, MEDIA_FAULTS["killed"])), \
         patch.object(stt_failure, "killed_for_memory", return_value=True):
        # (The rule itself is tested in test_stt_memory_short.py: with pressure high from the start the request would be
        # refused or held before any part is cut.)
        response, receipt = call(rig)
    check(capsys, response, receipt, http=ATTEMPT, cause="low_memory", stage="extract", piece=2,
          pieces=receipt.metadata["stt"]["plan"]["pieces"], retryable=False, detail={"signal": "SIGKILL", **CALM})


class _NeverAnswers:
    """A child that starts and then says nothing, until it is killed."""

    returncode = None

    def __init__(self):
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()

    def kill(self):
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    async def wait(self):
        return self.returncode

    def close(self):
        self.closed = True


def test_a_media_tool_that_runs_too_long_is_a_media_tool_timeout(rig, capsys):
    async def start(argv, **kwargs):
        return _NeverAnswers()

    with patch.object(off_loop_spawn, "start", start):
        response, receipt = call(rig, chunking={"backend_timeout_seconds": 0.3})
    check(capsys, response, receipt, http=SETUP, cause="media_tool_timeout", stage="probe", retryable=False)


# -- the piece's own file cannot be read: the 12-01 incident -----------------------------------------------------

def _open_with_a_broken_piece(piece_name, failure):
    real_open = Path.open

    def opener(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if self.name == piece_name and "b" in (args[0] if args else kwargs.get("mode", "")):
            failure(handle)
        return handle
    return opener


class _BrokenFile(io.BytesIO):
    def __init__(self, code):
        super().__init__(b"RIFF")
        self.code = code

    def read(self, *args):
        raise OSError(self.code, "x")


def _piece_file_fails(code):
    real_open = Path.open

    def opener(self, *args, **kwargs):
        if self.name == "segment-002.wav" and "b" in (args[0] if args else ""):
            return _BrokenFile(code)
        return real_open(self, *args, **kwargs)
    return opener


def test_a_closed_file_under_the_third_piece_is_a_file_cause_at_send_that_can_be_sent_again(rig, capsys):
    """The upload handle of piece 3 is closed under httpx (a stray close of its fd): reading it raises EBADF.
    Reopening the file recovers from that, so it is the one file error that is retryable."""
    with patch.object(Path, "open", _open_with_a_broken_piece("segment-002.wav", lambda handle: os.close(handle.fileno()))):
        response, receipt = call(rig)
    check(capsys, response, receipt, http=ATTEMPT, cause="file_unreadable", stage="send", piece=3,
          pieces=PIECES, retryable=True, detail={"errno": "EBADF"})
    # A handle closed under the gateway is a bug (a stray close crashed it on 12-18): one incident for the request,
    # though every try of the piece met it.
    [incident] = rig.incidents
    assert "errno EBADF" in incident["summary"] and "piece 3 of" in incident["summary"]


def test_a_closed_file_that_sending_again_cures_still_tells_the_operator(rig):
    """The retry hides a stray close from the person; the operator still hears of it, once."""
    real_open, opened = Path.open, []

    def opener(self, *args, **kwargs):  # the first try's handle reads as closed; the try after it reads the file
        if self.name == "segment-002.wav" and "b" in (args[0] if args else "") and not opened:
            opened.append(self)
            return _BrokenFile(errno.EBADF)
        return real_open(self, *args, **kwargs)
    with patch.object(Path, "open", opener):
        response, _receipt = call(rig)
    assert response.status_code == 200, response.content
    [incident] = rig.incidents
    assert "errno EBADF" in incident["summary"] and "being sent again" in incident["summary"]


@pytest.mark.parametrize("code,cause,retryable", [
    (errno.EIO, "file_unreadable", False),    # a file that cannot be read stays unreadable
    (errno.ENOENT, "file_unreadable", False),
    (errno.ENOSPC, "disk_full", False),
])
def test_a_file_error_that_reopening_does_not_cure_is_not_retryable(rig, capsys, code, cause, retryable):
    with patch.object(Path, "open", _piece_file_fails(code)):
        response, receipt = call(rig)
    check(capsys, response, receipt, http=ATTEMPT, cause=cause, stage="send", piece=3,
          pieces=PIECES, retryable=retryable, detail={"errno": errno.errorcode[code]})


# -- an unknown exception ------------------------------------------------------------------------------------------

def _unknown_at_send():
    raise ValueError(SECRET)


def test_an_unknown_exception_at_a_piece_is_an_internal_error_with_its_class_and_place_only(rig, capsys):
    response, receipt = call(rig, at_piece(3, "after", _unknown_at_send))
    error = body_error(response)
    assert error["code"] == "stt_chunk_attempt_failed" and error["cause"] == "internal_error"
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["stage"], failure["piece"], failure["pieces"], failure["retryable"]) == ("read", 3, PIECES, False)
    assert failure["detail"]["exception"] == "ValueError"
    assert failure["detail"]["site"].startswith("test_stt_failure_causes.py:")
    out = capsys.readouterr().out
    assert "exception=ValueError site=test_stt_failure_causes.py:" in out
    assert SECRET not in out + response.text + json.dumps(receipt.metadata)
    [incident] = rig.incidents
    assert "ValueError" in incident["summary"] and "piece 3 of" in incident["summary"] and SECRET not in incident["summary"]


@pytest.mark.parametrize("where,stage,piece", [
    ("plan_quietest_frame_segments", "plan", None),
    ("merge_transcription_payloads", "merge", None),
    ("_parse_mergeable_chunk_payload", "read", 1),
    ("parse_bounded_multipart", "receive", None),
])
def test_an_unknown_exception_at_any_other_stage_reaches_the_edge_as_an_internal_error(rig, capsys, where, stage, piece):
    with patch.object(stt_chunking, where, side_effect=KeyError(SECRET)):
        response, receipt = call(rig)
    error = body_error(response)
    assert (response.status_code, error["code"], error["cause"], error["stage"], error["piece"]) == (
        502, "stt_proxy_error", "internal_error", stage, piece)
    out = capsys.readouterr().out
    assert "exception=KeyError" in out and SECRET not in out + response.text + json.dumps(receipt.metadata)
    assert len(rig.incidents) == 1


# -- the other typed failures --------------------------------------------------------------------------------------

def test_a_reply_that_cannot_be_merged_is_a_merge_failure(rig, capsys):
    with patch.object(stt_chunking, "merge_transcription_payloads", side_effect=stt_chunking.SttChunkResponseError("x")):
        response, receipt = call(rig)
    check(capsys, response, receipt, http=(502, "invalid_stt_chunk_response"), cause="merge_failed",
          stage="merge", pieces=PIECES, retryable=False, done=PIECES)


def _upload(rig, body, ctype="multipart/form-data; boundary=B"):
    use_wire(rig, Engine())
    return rig.client.post("/v1/audio/transcriptions", content=body, headers={"content-type": ctype})


def test_an_upload_without_a_file_is_rejected_at_receive(rig, capsys):
    response = _upload(rig, b'--B\r\nContent-Disposition: form-data; name="model"\r\n\r\nstt-fast\r\n--B--\r\n')
    receipt = rig.finalized[0]
    assert (response.status_code, body_error(response)["code"]) == (400, "missing_file")
    assert (receipt.metadata["stt"]["failure"]["cause"], receipt.metadata["stt"]["failure"]["stage"]) == ("upload_rejected", "receive")
    assert len(journal(capsys)) == 1


def test_a_body_that_is_not_valid_multipart_is_rejected_not_a_bug(rig, capsys):
    """The parser's own error is the caller's malformed upload: the answer is what it always was, the cause is not a bug."""
    response = _upload(rig, b"--B\r\nbad header\r\n\r\nx\r\n--B--\r\n")
    receipt = rig.finalized[0]
    assert (response.status_code, body_error(response)["code"]) == (502, "stt_proxy_error")
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"], failure["retryable"]) == ("upload_rejected", "receive", False)
    assert len(journal(capsys)) == 1 and rig.incidents == []


def test_an_upload_over_the_limit_is_rejected_at_receive(rig, capsys):
    response, receipt = call(rig, chunking={"max_input_bytes": 1000})
    check(capsys, response, receipt, http=(413, "stt_upload_limit"), cause="upload_rejected",
          stage="receive", retryable=False)


def test_a_full_concurrency_gate_is_a_busy_failure_that_can_be_retried(rig, capsys):
    busy = stt_chunking.SttConcurrencyUnavailable("full")
    with patch.object(stt_chunking.GLOBAL_STT_RESOURCE_GATE, "acquire", side_effect=busy):
        response, receipt = call(rig)
    check(capsys, response, receipt, http=(503, "resource_admission_denied"), cause="capacity_busy",
          stage="receive", retryable=True)


def test_a_request_the_service_refuses_is_a_configuration_refusal(rig, capsys):
    response, receipt = call(rig, fields=[*FIELDS, ("stream", "true"), ("response_format", "srt")])
    check(capsys, response, receipt, http=(400, "unsupported_stream_response_format"),
          cause="configuration_refused", stage="receive", retryable=False)


def test_a_long_recording_that_cannot_be_cut_is_a_split_incompatibility(rig, capsys):
    response, receipt = call(rig, chunking={"enabled": False})
    error = body_error(response)
    assert (response.status_code, error["code"], error["cause"], error["stage"]) == (
        422, "stt_audio_cannot_be_split", "split_incompatible", "decode")
    assert receipt.metadata["stt"]["failure"]["detail"] == {"reason": "unsupported_request"}


def test_a_failed_cleanup_at_the_end_of_the_request_is_a_cleanup_failure(rig, capsys):
    real = stt_chunking._unlink_chunk_path

    def unlink(path):
        if path.name.startswith("segment-") and path.suffix == ".wav":  # the pieces; not the verification files
            raise OSError(errno.EIO, "x")
        real(path)

    with patch.object(stt_chunking, "_unlink_chunk_path", unlink):
        response, receipt = call(rig)
    check(capsys, response, receipt, http=(502, "stt_cleanup_failed"), cause="cleanup_failed", stage="cleanup",
          pieces=PIECES, retryable=False, done=PIECES)


def test_a_deadline_in_flight_names_the_piece_it_hit(rig, capsys):
    response, receipt = call(rig, at_piece(2, "before", raising(stt_chunking.SttDeadlineExceeded("late"))))
    check(capsys, response, receipt, http=(504, "stt_request_deadline"), cause="deadline", stage="send", piece=2,
          pieces=PIECES, retryable=False)


def test_a_client_that_goes_away_is_a_cancelled_failure_with_no_body(rig, capsys):
    response, receipt = call(rig, at_piece(2, "before", raising(stt_chunking.SttCancelled("gone"))))
    assert response.status_code == 499
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"], failure["piece"], failure["pieces"]) == ("cancelled", "send", 2, PIECES)
    assert receipt.status == "cancelled" and len(journal(capsys)) == 1


def post_file_first(rig, fields):
    """Post a recording whose ``model`` field comes after the audio, delivered in small messages: the dispatcher cannot
    read the model before it has the whole body, so the attempt itself learns it (the "file first" path)."""
    body, ctype = _multipart(fields, _wav_bytes(16000, 1, 1.5), file_first=True)
    messages = [{"type": "http.request", "body": body[index:index + 1000], "more_body": index + 1000 < len(body)}
                for index in range(0, len(body), 1000)]

    async def receive():
        if messages:
            return messages.pop(0)
        await asyncio.Future()

    async def scenario():
        request = Request({"type": "http", "method": "POST", "path": "/v1/audio/transcriptions",
                           "headers": [(b"content-type", ctype.encode())]}, receive)
        return await proxy._dispatch_selected_stt_route(request, access_context(), operation="transcriptions")

    with patch.object(proxy.speech_stream, "PEEK_LIMIT_BYTES", 500):  # the model is past what the dispatcher looks at
        response = asyncio.run(scenario())
    return httpx.Response(response.status_code, content=response.body, headers=dict(response.headers))


# -- the dispatcher refuses before any piece goes out -------------------------------------------------------------

def _refusal(code, *, retry_after="5", **error):
    headers = {"Retry-After": retry_after} if retry_after else {}
    return Response(content=json.dumps({"error": {"message": "no", "type": "service_unavailable", "code": code, **error}}),
                    status_code=503, media_type="application/json", headers=headers)


def _answered(rig, capsys, response, *, http, cause, stage, retryable, status="failed"):
    """The answer, the one journal line and the saved receipt (a logged request id always has one) agree."""
    error = body_error(response)
    assert (response.status_code, error["code"]) == http
    assert (error["cause"], error["stage"], error["retryable"]) == (cause, stage, retryable)
    [line] = journal(capsys)
    assert f"cause={cause} stage={stage}" in line
    [receipt] = rig.finalized
    assert f"request_id={receipt.request_id} " in line
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"], failure["retryable"]) == (cause, stage, retryable)
    assert receipt.status == status


def test_an_admission_refusal_names_the_engine_it_did_not_admit(rig, capsys):
    use_wire(rig, Engine())
    with patch.object(proxy, "_dispatch_admission_response", return_value=_refusal("capacity")):
        response = rig._post(list(FIELDS))
    _answered(rig, capsys, response, http=(503, "capacity"), cause="engine_not_admitted", stage="send", retryable=True,
              status="rejected")


def test_an_admission_refusal_that_the_operator_set_is_not_one_to_send_again(rig, capsys):
    """A disabled kind of work is not a wait: nothing changes by asking again (the real admission, not a stand-in)."""
    use_wire(rig, Engine())
    with patch.object(proxy, "_effective_media_job_admission_cfg", return_value={"disabled_intents": ["speech.transcription"]}):
        response = rig._post(list(FIELDS))
    _answered(rig, capsys, response, http=(503, "resource_admission_denied"), cause="engine_not_admitted", stage="send",
              retryable=False, status="rejected")


@pytest.mark.parametrize("code,cause,status", [("backend_unavailable", "engine_unavailable", "failed"),
                                               ("lease_refused", "engine_not_admitted", "rejected")])
def test_a_final_readiness_refusal_is_named(rig, capsys, code, cause, status):
    async def not_ready(*args, **kwargs):
        return _refusal(code)

    use_wire(rig, Engine())
    with patch.object(proxy, "_ensure_speech_service_ready", not_ready):
        response = rig._post(list(FIELDS))
    _answered(rig, capsys, response, http=(503, code), cause=cause, stage="send", retryable=True, status=status)


@pytest.mark.parametrize("code,cause,status", [("backend_unavailable", "engine_unavailable", "failed"),
                                               ("lease_refused", "engine_not_admitted", "rejected")])
def test_a_readiness_refusal_after_a_file_first_upload_is_named_too(rig, capsys, code, cause, status):
    async def not_ready(*args, **kwargs):
        return _refusal(code)

    use_wire(rig, Engine())
    with patch.object(proxy, "_ensure_speech_service_ready", not_ready):
        response = post_file_first(rig, list(FIELDS))
    _answered(rig, capsys, response, http=(503, code), cause=cause, stage="send", retryable=True, status=status)


def test_a_readiness_wait_that_outlasts_the_deadline_is_a_deadline_at_send(rig, capsys):
    async def never(*args, **kwargs):
        await asyncio.Event().wait()

    rig.cfg["backends"]["stt-nemotron"]["chunking"].update(deadline_seconds=0.2, backend_timeout_seconds=0.2)
    use_wire(rig, Engine())
    with patch.object(proxy, "_ensure_speech_service_ready", never):
        response = rig._post(list(FIELDS))
    _answered(rig, capsys, response, http=(504, "stt_request_deadline"), cause="deadline", stage="send",
              retryable=False, status="timed_out")


@pytest.mark.parametrize("first", [False, True], ids=["dispatched", "file first"])
def test_a_service_the_operator_took_down_after_dispatch_is_named(rig, capsys, first):
    use_wire(rig, Engine())
    with patch.object(proxy, "_service_availability_response",
                      return_value=_refusal("backend_unavailable", retry_after="10", reason="service_disabled")):
        response = post_file_first(rig, list(FIELDS)) if first else rig._post(list(FIELDS))
    # An operator's "off" is not a wait.
    _answered(rig, capsys, response, http=(503, "backend_unavailable"), cause="engine_unavailable", stage="send",
              retryable=False, status="rejected")


def test_a_service_in_maintenance_is_a_wait_and_can_be_sent_again(rig, capsys):
    use_wire(rig, Engine())
    with patch.object(proxy, "_service_availability_response",
                      return_value=_refusal("backend_unavailable", retry_after="10", reason="service_maintenance")):
        response = rig._post(list(FIELDS))
    _answered(rig, capsys, response, http=(503, "backend_unavailable"), cause="engine_unavailable", stage="send",
              retryable=True, status="rejected")


def test_a_service_with_no_address_is_a_configuration_refusal_before_anything_is_read(rig, capsys):
    """The model name is not read yet here: the refusal is the same one the request gets when the model arrives later."""
    use_wire(rig, Engine())
    refusal = stt_chunking.SttNotConfigured("The STT service 'stt' is not configured.")
    with patch.object(proxy, "_stt_execution_snapshot", side_effect=refusal):
        response = rig._post(list(FIELDS))
    _answered(rig, capsys, response, http=(503, "stt_not_configured"), cause="configuration_refused", stage="receive",
              retryable=False)


def test_a_service_with_invalid_limits_is_the_same_refusal_whichever_door_it_came_through(rig, capsys):
    refusal = stt_chunking.SttConfigurationError("STT chunking configuration must be an object")

    async def scenario():
        body, ctype = _multipart(list(FIELDS), b"audio")
        request = Request({"type": "http", "method": "POST", "path": "/v1/audio/transcriptions",
                           "headers": [(b"content-type", ctype.encode())]}, lambda: asyncio.sleep(0))
        with patch.object(proxy, "_stt_execution_snapshot", side_effect=refusal):
            return await proxy.proxy_stt_request(request, proxy.NO_AUTH_CONTEXT)

    answer = asyncio.run(scenario())
    response = httpx.Response(answer.status_code, content=answer.body)
    _answered(rig, capsys, response, http=(503, "stt_configuration_invalid"), cause="configuration_refused",
              stage="receive", retryable=False)


def test_a_file_first_upload_the_plan_denies_is_rejected_not_failed_and_keeps_its_access_code(rig, capsys):
    class Decision:
        code, side, sources = "not_in_access_plan", "person", ()

        def __init__(self, denied):
            self.denied = denied
            self.reasons = ["target policy denied"] if denied else []

    use_wire(rig, Engine())
    with patch.object(proxy, "_apply_selected_stt_policy", side_effect=lambda receipt, _auth, **_: Decision(receipt.backend == "stt-nemotron")):
        response = post_file_first(rig, [("model", "stt-fast")])
    assert (response.status_code, body_error(response)["code"]) == (403, "not_in_access_plan")
    [receipt] = rig.finalized
    assert receipt.status == "rejected" and "failure" not in receipt.metadata.get("stt", {}) and journal(capsys) == []


def test_a_full_cancellation_registry_is_a_busy_failure(rig, capsys):
    class Full:
        def register(self, request_id):
            raise CancellationRegistryFull

    use_wire(rig, Engine())
    with patch.object(proxy, "cancellation_registry", return_value=Full()):
        response = rig._post(list(FIELDS))
    _answered(rig, capsys, response, http=(503, "stt_cancellation_capacity"), cause="capacity_busy", stage="receive", retryable=True)


def test_a_request_whose_deadline_passed_before_any_work_is_a_deadline_failure(rig, capsys):
    response, receipt = call(rig, chunking={"backend_timeout_seconds": 1e-9, "deadline_seconds": 1e-9})
    check(capsys, response, receipt, http=(504, "stt_request_deadline"), cause="deadline", stage="receive",
          retryable=False)


# -- one failure per request, after the final outcome ------------------------------------------------------------

def _by_port(gpu, cpu):
    async def engine(request):
        await request.aread()
        return (gpu if request.url.port == 8017 else cpu)(request)
    return engine


def _refuse(request):
    raise httpx.ConnectError("refused")


def test_a_fallback_that_recovers_is_not_a_failed_request(capsys):
    case = _Rig()
    case.setUp()
    try:
        use_wire(case, _by_port(_refuse, lambda r: httpx.Response(200, json={"text": "cpu"})))
        proxy.receipt_store.begin.reset_mock()
        response = case._post([("model", "whisper-1")])
        assert (response.status_code, response.json()["text"]) == (200, "cpu")
        first = proxy.receipt_store.begin.call_args_list[0].args[0]
        # The attempt that failed says why on its own receipt; the journal has no failure, for the request did not fail.
        assert first.metadata["stt"]["failure"]["cause"] == "engine_unavailable"
        assert journal(capsys) == []
        # The engine that served it names the attempt before it; the attempt before names nothing, and is never rewritten.
        second = proxy.receipt_store.begin.call_args_list[1].args[0]
        assert second.metadata["stt"]["fallback_from"] == first.request_id
        assert "fallback_from" not in first.metadata["stt"] and "fallback_to" not in first.metadata["stt"]
        # Read back through both audiences, the first attempt says it was moved on, not lost.
        import tempfile
        from gateway import receipt_store as real_store
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "receipts.db"
            real_store.init_db(db)
            for attempt, status in ((first, "failed"), (second, "succeeded")):
                real_store.record({**attempt.to_dict(), "status": status, "maker_person_id": "person-maker"}, path=db)
            moved = stt_failure.reader_facts({**first.metadata["stt"], "fallback_to": second.request_id}, owner=False)
            assert moved["failure"]["moved"] and "advice" not in moved["failure"]
            owner = real_store.get(first.request_id, audience="admin", path=db)["stt"]["failure"]
            member = real_store.get(first.request_id, audience="client", viewer_person_id="person-maker", path=db)["stt"]["failure"]
            assert owner["moved_to"] == second.request_id and owner["moved"] == member["moved"]
            assert "moved_to" not in member and second.request_id not in json.dumps(member)
            assert "failure" not in real_store.get(second.request_id, audience="admin", path=db).get("stt", {})
    finally:
        case.doCleanups()


def test_when_no_fallback_serves_the_request_the_journal_has_one_line_for_the_last_engine(capsys):
    case = _Rig()
    case.setUp()
    try:
        use_wire(case, _by_port(_refuse, lambda r: httpx.Response(500, json={"error": {"message": "x"}})))
        response = case._post([("model", "whisper-1")])
        assert response.status_code == 500
        [line] = journal(capsys)
        assert "cause=engine_refused" in line and "status=500" in line
    finally:
        case.doCleanups()


def test_an_engine_error_followed_by_a_failed_cleanup_is_one_failure_the_engines_and_the_cleanup_is_logged(rig, capsys):
    real = stt_chunking._unlink_chunk_path

    def unlink(path):
        if path.name.startswith("segment-") and path.suffix == ".wav":
            raise OSError(errno.EIO, "x")
        real(path)

    written = []
    record = stt_failure.record_on_receipt
    with patch.object(stt_chunking, "_unlink_chunk_path", unlink), \
         patch.object(stt_failure, "record_on_receipt", side_effect=lambda stt, site, failure=None: (
             written.append(failure and failure.cause), record(stt, site, failure))[1]):
        response, receipt = call(rig, at_piece(2, "after", _status(500)))
    out = capsys.readouterr().out
    assert (response.status_code, body_error(response)["cause"]) == (500, "engine_refused")  # the engine's answer, as it was
    assert receipt.metadata["stt"]["failure"]["cause"] == "engine_refused"
    assert [cause for cause in written if cause] == ["engine_refused"]  # the failure is written once: the first cause wins
    assert out.count("[stt] failed") == 1 and "cause=engine_refused" in out
    assert "STT cleanup failed" in out  # the cleanup failure is in the log, and nowhere else


# -- a native stream fails after its status line has gone out ------------------------------------------------------

DELTA = b'data: {"type":"transcript.text.delta","delta":"hi"}\n\n'


def _stream(rig, events, *, error=None, chunking=True):
    """Post a native streaming request; the engine writes ``events`` (raw chunks) and then raises ``error``."""
    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            for event in events:
                yield event
            if error is not None:
                raise error

    use_wire(rig, replying(lambda request: httpx.Response(200, stream=Events(), headers={"content-type": "text/event-stream"})))
    if chunking:
        rig.cfg["backends"]["stt-nemotron"]["chunking"].update(CHUNKING)
    response = rig._post([*FIELDS, ("stream", "true")], audio=_wav_bytes(16000, 1, 0.2))
    return response, rig.finalized[0]


def _error_event(response) -> dict:
    events = [block for block in response.content.split(b"\n\n") if block.strip()]
    return json.loads(events[-1].removeprefix(b"data: "))["error"]


def _nothing_leaks(response, receipt, rig, capsys, caplog):
    """The secret is in no body, no receipt, no incident, no output and no log record (the exception is not handed on)."""
    out = capsys.readouterr()
    everything = response.text + json.dumps(receipt.metadata, default=str) + json.dumps(rig.incidents) + out.out + out.err
    everything += "".join(record.getMessage() + str(record.exc_info) for record in caplog.records)
    assert SECRET not in everything


@pytest.mark.parametrize("error,cause,incidents", [
    (httpx.ReadError(SECRET), "engine_connection_lost", 0),
    (ValueError(SECRET), "internal_error", 1),
])
def test_a_stream_that_breaks_ends_in_our_own_error_event_and_hands_no_exception_on(rig, capsys, caplog, error, cause, incidents):
    response, receipt = _stream(rig, [DELTA], error=error)
    assert response.status_code == 200 and response.content.startswith(DELTA)  # the first event reached the caller
    event = _error_event(response)
    assert (event["cause"], event["stage"], event["code"]) == (cause, "read", "stt_stream_failed")
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"]) == (cause, "read") and receipt.status == "failed"
    assert len(journal(capsys)) == 1 and len(rig.incidents) == incidents
    _nothing_leaks(response, receipt, rig, capsys, caplog)


@pytest.mark.parametrize("chunks", [
    [DELTA, b'data: {"error":{"message":"' + SECRET.encode() + b'"}}\n\n', DELTA],
    [DELTA, b'event: error\ndata: ' + SECRET.encode() + b'\n\n'],
    [DELTA, b'data: {"type":"error","error":{"message":"' + SECRET.encode()[:6], SECRET.encode()[6:] + b'"}}\r\n\r\n', DELTA],
], ids=["error object", "event: error", "split across chunks"])
def test_an_error_event_the_engine_writes_is_replaced_by_ours_and_ends_the_stream(rig, capsys, caplog, chunks):
    response, receipt = _stream(rig, chunks)
    assert response.content.startswith(DELTA) and response.content.count(DELTA) == 1  # nothing after the error goes on
    event = _error_event(response)
    assert (event["cause"], event["stage"], event["retryable"]) == ("engine_refused", "read", False)
    assert receipt.metadata["stt"]["failure"]["cause"] == "engine_refused" and receipt.status == "failed"
    assert len(journal(capsys)) == 1 and rig.incidents == []
    _nothing_leaks(response, receipt, rig, capsys, caplog)


def test_an_error_event_after_a_byte_order_mark_is_still_replaced_by_ours(rig, capsys, caplog):
    response, receipt = _stream(rig, [b"\xef\xbb\xbfevent: error\ndata: " + SECRET.encode() + b"\n\n", DELTA])
    assert DELTA not in response.content and SECRET not in response.text
    assert _error_event(response)["cause"] == "engine_refused" and receipt.status == "failed"
    _nothing_leaks(response, receipt, rig, capsys, caplog)


def test_a_stream_that_ends_in_the_middle_of_an_event_is_not_a_success(rig, capsys):
    response, receipt = _stream(rig, [DELTA, b'data: {"type":"transcript.text.done","text":"hal'])
    assert response.content.startswith(DELTA) and b"transcript.text.done" not in response.content  # half an event is not sent on
    event = _error_event(response)
    assert (event["cause"], event["stage"], event["retryable"]) == ("engine_connection_lost", "read", False)
    assert receipt.metadata["stt"]["failure"]["cause"] == "engine_connection_lost" and receipt.status == "failed"
    assert len(journal(capsys)) == 1


def test_an_event_over_the_size_limit_is_refused_wherever_the_chunk_breaks(rig, capsys):
    big = b"data: " + b"x" * (stt_failure.EVENT_LIMIT_BYTES + 10) + b"\n\n"
    response, receipt = _stream(rig, [DELTA + big + DELTA])  # one chunk holds three whole events
    assert response.content.startswith(DELTA) and response.content.count(DELTA) == 1 and b"xxxx" not in response.content
    assert _error_event(response)["cause"] == "response_too_large" and receipt.status == "failed"


def test_events_that_are_not_errors_pass_through_unchanged(rig, capsys):
    done = b'data: {"type":"transcript.text.done","text":"hi"}\n\n'
    response, receipt = _stream(rig, [DELTA[:20], DELTA[20:] + done[:7], done[7:]])
    assert response.content == DELTA + done and receipt.status == "succeeded" and journal(capsys) == []


def _open_stream(rig):
    """The native stream as core opens it, to be read and closed by the test (as a server does with a client)."""
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DELTA
            await asyncio.Event().wait()

    use_wire(rig, replying(lambda request: httpx.Response(200, stream=Slow())))
    rig.cfg["model_aliases"]["transcriptions"]["engines"]["nemotron-streaming"].pop("upload_format", None)
    body, ctype = _multipart([*FIELDS, ("stream", "true")], b"audio")
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if messages:
            return messages.pop(0)
        await asyncio.Event().wait()

    request = Request({"type": "http", "method": "POST", "path": "/v1/audio/transcriptions",
                       "headers": [(b"content-type", ctype.encode())]}, receive)
    execution = proxy._stt_execution_snapshot("transcriptions", "stt-nemotron")
    receipt = proxy._stt_receipt(request=request, auth_context=proxy.NO_AUTH_CONTEXT, operation="transcriptions",
                                 service_id=execution.service_id)
    return request, execution, receipt


def test_a_stream_the_caller_closes_is_recorded_as_cancelled_before_it_is_torn_down(rig, capsys):
    async def scenario():
        request, execution, receipt = _open_stream(rig)
        with patch.object(proxy, "cancellation_registry", return_value=CancellationRegistry()):
            response = await proxy.proxy_stt_request(request, proxy.NO_AUTH_CONTEXT, execution_snapshot=execution,
                                                     route_receipt=receipt)
            assert hasattr(response, "body_iterator"), (response.status_code, response.body)
            assert await anext(response.body_iterator) == DELTA
            await response.body_iterator.aclose()
        return receipt

    receipt = asyncio.run(scenario())
    assert receipt.metadata["stt"]["failure"]["cause"] == "cancelled" and len(journal(capsys)) == 1
    assert receipt.status == "cancelled"  # the cause and the status agree: the client closed it, nothing failed


# -- the incident for a bug: the real store, off the event loop ----------------------------------------------------

def _store(tmp_path, **kwargs):
    return problem_reports.ProblemReports(tmp_path / "reports.db", destinations=lambda: [], **kwargs)


def _internal_error():
    try:
        raise KeyError(SECRET)
    except KeyError as error:
        return stt_failure.classify(error, stt_failure.RunSite(), stage="plan")


def test_an_incident_is_written_to_the_real_store_on_a_worker_thread(tmp_path):
    store = _store(tmp_path)
    where = []
    real = store._upsert
    store._upsert = lambda *args, **kwargs: (where.append(threading.current_thread()), real(*args, **kwargs))[1]

    async def scenario():
        with patch.object(proxy, "PROBLEM_REPORTS", store):
            proxy._file_stt_incident("req_1", _internal_error())
            await proxy.drain_stt_incidents()
        return threading.current_thread()

    loop_thread = asyncio.run(scenario())
    [report] = store.list()
    assert "KeyError" in report["summary"] and "req_1" in report["summary"] and SECRET not in json.dumps(report)
    assert report["target"] == "stt.transcribe" and where and where[0] is not loop_thread


def _other_internal_error():
    try:
        raise ValueError(SECRET)
    except ValueError as error:
        return stt_failure.classify(error, stt_failure.RunSite(), stage="plan")


def test_the_same_bug_seen_again_is_one_incident_counted_and_a_failure_to_file_is_told(tmp_path, capsys):
    store = _store(tmp_path, hourly_limit=1)

    async def scenario():
        with patch.object(proxy, "PROBLEM_REPORTS", store):
            proxy._file_stt_incident("req_1", _internal_error())
            proxy._file_stt_incident("req_2", _internal_error())  # the same bug: it is counted on the one report
            await proxy.drain_stt_incidents()
            with patch.object(store, "submit", side_effect=RuntimeError(SECRET)):
                proxy._file_stt_incident("req_3", _internal_error())
                await proxy.drain_stt_incidents()

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "incident for req_3 not filed: RuntimeError" in out and SECRET not in out
    [report] = store.list()
    assert report["count"] == 2


def test_a_bug_not_seen_before_is_filed_whatever_the_hours_other_reports_used_up(tmp_path, capsys):
    """The cap is for an app that floods the store with its own words; the gateway's bugs are one report each."""
    store = _store(tmp_path, hourly_limit=1)

    async def scenario():
        with patch.object(proxy, "PROBLEM_REPORTS", store):
            proxy._file_stt_incident("req_1", _internal_error())
            proxy._file_stt_incident("req_2", _other_internal_error())
            await proxy.drain_stt_incidents()

    asyncio.run(scenario())
    assert len(store.list()) == 2 and "not filed" not in capsys.readouterr().out


def test_the_words_for_a_bug_do_not_promise_a_report_that_may_not_have_been_filed():
    assert "was filed" not in stt_failure.owner_sentence("internal_error")


# -- what a failed request is not --------------------------------------------------------------------------------

def test_a_successful_run_reports_its_plan_and_progress_and_no_failure(rig, capsys):
    response, receipt = call(rig)
    stt = receipt.metadata["stt"]
    assert response.status_code == 200
    assert stt["plan"]["pieces"] == stt["progress"]["pieces_done"] == PIECES
    assert stt["plan"]["target_s"] == 0.25 and stt["progress"]["seconds_done"] == pytest.approx(SECONDS, abs=0.01)
    assert stt["plan"]["total_s"] == pytest.approx(SECONDS, abs=0.01)  # the recording's length, for the page's "of 17:31"
    assert "failure" not in stt and "chunked" not in stt and journal(capsys) == []
    assert rig.incidents == []


def test_a_recording_that_is_not_cut_reports_no_plan(rig, capsys):
    response, receipt = call(rig, seconds=0.2)
    assert response.status_code == 200
    assert {"plan", "progress", "failure"}.isdisjoint(receipt.metadata["stt"])


def test_the_admin_view_of_a_receipt_carries_the_facts_and_only_well_formed_ones():
    from gateway.receipts import sanitize_admin_metadata
    good = {"field_count": 2, "file_count": 1, "attempts_started": 3, "plan": {"pieces": 18, "target_s": 60.0},
            "progress": {"pieces_done": 2, "seconds_done": 120.0},
            "failure": {"cause": "engine_timeout", "stage": "send", "piece": 3, "pieces": 18, "retryable": True,
                        "detail": {"status": 504, "note": "free text is dropped"}}}
    out = sanitize_admin_metadata({"stt": good})["stt"]
    assert out["failure"]["detail"] == {"status": 504} and out["plan"] == good["plan"] and out["progress"] == good["progress"]
    for broken in ({"cause": "made_up"}, {"stage": "nowhere"}, {"retryable": "yes"}, {"piece": 0}):
        assert "failure" not in sanitize_admin_metadata({"stt": {**good, "failure": {**good["failure"], **broken}}})["stt"]
    assert "progress" not in sanitize_admin_metadata({"stt": {**good, "plan": None}})["stt"]
    assert sanitize_admin_metadata({"stt": {"field_count": 1}}) == {}  # an older receipt: nothing invented
