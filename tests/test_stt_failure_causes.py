"""Every failed speech-to-text request names its cause: the receipt, the error body and the journal agree.

Faults are injected through the real route (``/v1/audio/transcriptions`` on the app, the dispatcher, the adapter, the
chunk loop, the real ffmpeg on a small synthetic recording): the fake engine fails at a chosen piece, or a media tool
is made to fail at a chosen stage. Each case asserts the HTTP status and code (unchanged by the cause), the cause,
the stage and the piece, the receipt's ``stt`` facts, and the one journal line.
"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import types
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

import proxy
from gateway import off_loop_spawn, stt_chunking, stt_failure
from tests.speech_tier_helpers import SttCase, _wav_bytes

SECONDS = 0.9
FIELDS = [("model", "stt-fast"), ("prompt", "never-in-a-log-or-a-body")]
CHUNKING = {"enabled": True, "threshold_seconds": 0.3, "target_seconds": 0.25, "search_seconds": 0.05,
            "max_segment_seconds": 0.3, "setup_failure_policy": "error"}
OK = {"text": "piece"}
PIECES = 4  # what 0.9 s is cut into at a 0.25 s target (a clean run asserts it)


class _Rig(SttCase):
    def runTest(self) -> None:  # unittest needs one method name to build the case
        pass


@pytest.fixture
def rig(capsys):
    case = _Rig()
    case.setUp()
    # One engine and no tier behind it, so a failed attempt is the request's failure and nothing else answers it.
    for other in ("stt", "stt-parakeet-gpu", "stt-canary"):
        case.cfg["backends"].pop(other, None)
    case.finalized = []
    proxy.receipt_store.finalize.side_effect = lambda receipt: case.finalized.append(receipt) or True
    case.incidents = []

    async def submit(caller, args):
        case.incidents.append(dict(args))
        return {"status": "recorded"}

    recorder = types.SimpleNamespace(note_failure=lambda caller, info: None, submit=submit)
    with patch.object(proxy, "PROBLEM_REPORTS", recorder), patch.object(stt_failure, "memory_pressure_avg10", return_value=0.0):
        yield case
    case.doCleanups()


class Engine:
    """A fake engine: ``fault(n, request)`` returns an httpx response or raises for the n-th request, else a clean answer."""

    def __init__(self, fault=None):
        self.n = 0
        self.fault = fault

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.n += 1
        if self.fault is not None:
            answer = self.fault(self.n, request)
            if answer is not None:
                return answer
        return httpx.Response(200, json=OK)


def raising(error):
    def make():
        raise error
    return make


def at_piece(piece, make):
    return lambda n, request: make() if n == piece else None


def call(rig, engine=None, *, chunking=None, seconds=SECONDS, fields=FIELDS, audio=None):
    rig.cfg["backends"]["stt-nemotron"]["chunking"].update(CHUNKING, **(chunking or {}))
    rig.use_upstream(engine if engine is not None else Engine())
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

ENGINE_FAULTS = {
    "connect refused": (raising(httpx.ConnectError("refused")),
                        (502, "stt_backend_unavailable"), "engine_unavailable", "send", True, {}),
    "reset": (raising(httpx.ReadError("reset")),
              (502, "stt_backend_connection_lost"), "engine_connection_lost", "send", True, {}),
    "timeout": (raising(httpx.ReadTimeout("slow")),
                (504, "stt_request_timeout"), "engine_timeout", "send", True, {}),
    "engine 500": (lambda: httpx.Response(500, json={"error": {"message": "boom"}}),
                   (500, None), "engine_refused", "send", True, {"status": 500}),
    "engine 400": (lambda: httpx.Response(400, json={"error": {"message": "no"}}),
                   (400, None), "engine_refused", "send", False, {"status": 400}),
    "oversize reply": (lambda: httpx.Response(200, content=b'{"text":"' + b"x" * 5000 + b'"}'),
                       (502, "stt_chunk_attempt_failed"), "response_too_large", "read", False, {}),
    "bad json": (lambda: httpx.Response(200, content=b"not json"),
                 (502, "invalid_stt_chunk_response"), "invalid_backend_payload", "read", False, {}),
}


@pytest.mark.parametrize("which", ["first", "middle", "last"])
@pytest.mark.parametrize("fault", list(ENGINE_FAULTS))
def test_an_engine_fault_at_a_piece_names_its_cause_stage_and_piece(rig, capsys, fault, which):
    make, http, cause, stage, retryable, detail = ENGINE_FAULTS[fault]
    pieces = PIECES
    piece = {"first": 1, "middle": 3, "last": pieces}[which]
    response, receipt = call(rig, Engine(at_piece(piece, make)), chunking={"max_response_bytes": 2000})
    code = http[1] or body_error(response)["code"]  # an engine's own error keeps whatever code it carries
    check(capsys, response, receipt, http=(http[0], code), cause=cause, stage=stage, piece=piece,
          pieces=pieces, retryable=retryable, detail=detail)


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
# refuse anything, so it keeps its own cause though the answer stays the same. A tool that could not start is not the
# file's fault. A failed cut is the request's failure, whichever piece.
SETUP = (502, "stt_media_setup_failed")
ATTEMPT = (502, "stt_chunk_attempt_failed")
NOT_AUDIO = (400, "invalid_value")
SPAWN = {"no memory to spawn": (*SETUP, "low_memory", True, {"errno": "ENOMEM"}),
         "no space to spawn": (*SETUP, "disk_full", False, {"errno": "ENOSPC"})}
REFUSED = {"exit 1": (*NOT_AUDIO, "invalid_audio", False, {}),
           "killed": (*NOT_AUDIO, "media_tool_failed", False, {"signal": "SIGKILL"}), **SPAWN}
MEDIA_ANSWERS = {
    ("probe", 1): REFUSED,
    ("decode", 1): REFUSED,
    ("probe", 2): {"exit 1": (*SETUP, "media_tool_failed", False, {"exit_code": 1}),
                   "killed": (*SETUP, "media_tool_failed", False, {"signal": "SIGKILL"}), **SPAWN},
    ("decode", 2): REFUSED,
    **{("extract", n): {"exit 1": (*ATTEMPT, "media_tool_failed", False, {"exit_code": 1}),
                        "killed": (*ATTEMPT, "media_tool_failed", False, {"signal": "SIGKILL"}),
                        "no memory to spawn": (*ATTEMPT, "low_memory", True, {"errno": "ENOMEM"}),
                        "no space to spawn": (*ATTEMPT, "disk_full", False, {"errno": "ENOSPC"})}
       for n in (1, 3, PIECES)},
}


class FaultingMedia:
    """Makes the n-th media command of a kind fail: ``probe`` (ffprobe), ``decode`` (the planning decode) or ``extract``
    (the n-th cut of a piece). The rest run for real."""

    def __init__(self, kind, nth, fault):
        self.kind, self.nth, self.fault = kind, nth, fault
        self.counts = {"probe": 0, "decode": 0, "extract": 0}
        self.real = off_loop_spawn.start

    async def __call__(self, argv, **kwargs):
        kind = "probe" if argv[0] == "ffprobe" else "extract" if "-af" in argv else "decode"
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


def test_a_child_killed_while_memory_is_short_is_a_low_memory_failure(rig, capsys):
    with patch.object(off_loop_spawn, "start", FaultingMedia("extract", 2, MEDIA_FAULTS["killed"])), \
         patch.object(stt_failure, "memory_pressure_avg10", return_value=90.0):
        response, receipt = call(rig)
    check(capsys, response, receipt, http=ATTEMPT, cause="low_memory", stage="extract", piece=2,
          pieces=receipt.metadata["stt"]["plan"]["pieces"], retryable=True, detail={"signal": "SIGKILL"})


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


def test_a_closed_file_under_the_third_piece_is_a_file_cause_at_send(rig, capsys):
    """The upload handle of piece 3 is closed under httpx (a stray close of its fd): reading it raises EBADF."""
    pieces = PIECES
    with patch.object(Path, "open", _open_with_a_broken_piece("segment-002.wav", lambda handle: os.close(handle.fileno()))):
        response, receipt = call(rig)
    check(capsys, response, receipt, http=ATTEMPT, cause="file_unreadable", stage="send", piece=3,
          pieces=pieces, retryable=True, detail={"errno": "EBADF"})


def test_a_full_disk_while_reading_a_piece_is_a_disk_cause(rig, capsys):
    class FullDisk(io.BytesIO):
        def read(self, *args):
            raise OSError(errno.ENOSPC, "x")

    real_open = Path.open

    def opener(self, *args, **kwargs):
        if self.name == "segment-001.wav" and "b" in (args[0] if args else ""):
            return FullDisk(b"RIFF")
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", opener):
        response, receipt = call(rig)
    pieces = receipt.metadata["stt"]["plan"]["pieces"]
    check(capsys, response, receipt, http=ATTEMPT, cause="disk_full", stage="send", piece=2,
          pieces=pieces, retryable=False, detail={"errno": "ENOSPC"})


# -- an unknown exception ------------------------------------------------------------------------------------------

SECRET = "/etc/secret-key token-live-123"


def _unknown_at_send():
    raise ValueError(SECRET)


def test_an_unknown_exception_at_a_piece_is_an_internal_error_with_its_class_and_place_only(rig, capsys):
    pieces = PIECES
    response, receipt = call(rig, Engine(at_piece(3, _unknown_at_send)))
    error = body_error(response)
    assert error["code"] == "stt_chunk_attempt_failed" and error["cause"] == "internal_error"
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["stage"], failure["piece"], failure["pieces"], failure["retryable"]) == ("send", 3, pieces, False)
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


def test_an_internal_error_that_cannot_be_filed_still_answers_and_says_so(rig, capsys):
    async def refuse(caller, args):
        raise RuntimeError(SECRET)

    with patch.object(proxy.PROBLEM_REPORTS, "submit", refuse), \
         patch.object(stt_chunking, "plan_quietest_frame_segments", side_effect=KeyError("x")):
        response, receipt = call(rig)
    out = capsys.readouterr().out
    assert response.status_code == 502 and body_error(response)["cause"] == "internal_error"
    assert "incident for " + receipt.request_id + " not filed: RuntimeError" in out and SECRET not in out


# -- the other typed failures --------------------------------------------------------------------------------------

def test_a_reply_that_cannot_be_merged_is_a_merge_failure(rig, capsys):
    with patch.object(stt_chunking, "merge_transcription_payloads", side_effect=stt_chunking.SttChunkResponseError("x")):
        response, receipt = call(rig)
    pieces = receipt.metadata["stt"]["plan"]["pieces"]
    check(capsys, response, receipt, http=(502, "invalid_stt_chunk_response"), cause="merge_failed",
          stage="merge", pieces=pieces, retryable=False, done=pieces)


def test_an_upload_without_a_file_is_rejected_at_receive(rig, capsys):
    rig.use_upstream(Engine())
    body = b'--B\r\nContent-Disposition: form-data; name="model"\r\n\r\nstt-fast\r\n--B--\r\n'
    response = rig.client.post("/v1/audio/transcriptions", content=body, headers={"content-type": "multipart/form-data; boundary=B"})
    receipt = rig.finalized[0]
    assert (response.status_code, body_error(response)["code"]) == (400, "missing_file")
    assert receipt.metadata["stt"]["failure"]["cause"] == "upload_rejected"
    assert receipt.metadata["stt"]["failure"]["stage"] == "receive"
    assert len(journal(capsys)) == 1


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
        422, "stt_audio_cannot_be_split", "split_incompatible", "probe")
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


@pytest.mark.parametrize("raised,http,cause", [
    (raising(stt_chunking.SttDeadlineExceeded("late")), (504, "stt_request_deadline"), "deadline"),
])
def test_a_deadline_in_flight_names_the_piece_it_hit(rig, capsys, raised, http, cause):
    pieces = PIECES
    response, receipt = call(rig, Engine(at_piece(2, raised)))
    check(capsys, response, receipt, http=http, cause=cause, stage="send", piece=2, pieces=pieces,
          retryable=False)


def test_a_client_that_goes_away_is_a_cancelled_failure_with_no_body(rig, capsys):
    pieces = PIECES
    response, receipt = call(rig, Engine(at_piece(2, raising(stt_chunking.SttCancelled("gone")))))
    assert response.status_code == 499
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"], failure["piece"], failure["pieces"]) == ("cancelled", "send", 2, pieces)
    assert receipt.status == "cancelled" and len(journal(capsys)) == 1


# -- the dispatcher and the stream ---------------------------------------------------------------------------------

def test_a_request_whose_deadline_passed_before_any_work_is_a_deadline_failure(rig, capsys):
    response, receipt = call(rig, chunking={"backend_timeout_seconds": 1e-9, "deadline_seconds": 1e-9})
    check(capsys, response, receipt, http=(504, "stt_request_deadline"), cause="deadline", stage="receive",
          retryable=False)


def test_a_stream_the_engine_drops_part_way_is_a_lost_connection_recorded_at_read(rig, capsys):
    class Drops(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"transcript.text.delta","delta":"hi"}\n\n'
            raise httpx.ReadError("reset")

    rig.use_upstream(lambda request: httpx.Response(200, stream=Drops(), headers={"content-type": "text/event-stream"}))
    rig.cfg["backends"]["stt-nemotron"]["chunking"].update(CHUNKING)
    with pytest.raises(Exception):
        rig._post([*FIELDS, ("stream", "true")], audio=_wav_bytes(16000, 1, 0.2))
    [receipt] = rig.finalized
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"], failure["retryable"]) == ("engine_connection_lost", "read", True)
    assert len(journal(capsys)) == 1 and rig.incidents == []


# -- what a failed request is not --------------------------------------------------------------------------------

def test_a_successful_run_reports_its_plan_and_progress_and_no_failure(rig, capsys):
    response, receipt = call(rig)
    stt = receipt.metadata["stt"]
    assert response.status_code == 200
    assert stt["plan"]["pieces"] == stt["progress"]["pieces_done"] == PIECES
    assert stt["plan"]["target_s"] == 0.25 and stt["progress"]["seconds_done"] == pytest.approx(SECONDS, abs=0.01)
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
