"""The cause set, its words and the guards around it (``gateway/stt_failure.py``)."""

from __future__ import annotations

import ast
import errno
import json
import re
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import yaml

from python_multipart.exceptions import MultipartParseError

from gateway import stt_chunking, stt_failure
from gateway.engine_protocol.errors import TransportFailure

def _Transport(kind):
    return TransportFailure(kind, "no answer")


ROOT = Path(__file__).resolve().parent.parent
STT_MODULES = ("gateway/stt_chunking.py", "gateway/engine_protocol/chunked_stt.py", "gateway/stt_failure.py")


# -- the words are data, and match the code's closed set ------------------------------------------------------------

def test_every_cause_has_words_and_the_file_names_no_other_cause():
    document = yaml.safe_load((ROOT / "registry/stt_failure_causes.yml").read_text(encoding="utf-8"))
    assert set(document["causes"]) == set(stt_failure.CAUSES)
    for cause in stt_failure.CAUSES:
        assert stt_failure.person_sentence(cause).endswith((".", "?")) and stt_failure.owner_sentence(cause).endswith(".")
        assert isinstance(stt_failure.default_retryable(cause), bool)


def _write(tmp_path, mutate):
    document = yaml.safe_load((ROOT / "registry/stt_failure_causes.yml").read_text(encoding="utf-8"))
    mutate(document)
    path = tmp_path / "causes.yml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


@pytest.mark.parametrize("mutate,message", [
    (lambda d: d["causes"].update(made_up=d["causes"]["deadline"]), "unknown cause 'made_up'"),
    (lambda d: d["causes"].pop("deadline"), "cause 'deadline' has no row"),
    (lambda d: d["causes"]["deadline"].pop("person"), "exactly retryable, person and owner"),
    (lambda d: d["causes"]["deadline"].update(extra="x"), "exactly retryable, person and owner"),
    (lambda d: d["causes"]["deadline"].update(retryable="no"), "retryable must be true or false"),
    (lambda d: d["causes"]["deadline"].update(owner="  "), "owner must be a sentence"),
    (lambda d: d.update(memory_stop_avg10=0), "memory_stop_avg10"),
    (lambda d: d.update(schema_version=2), "schema_version"),
    (lambda d: d.update(stray=1), "unknown key 'stray'"),
    (lambda d: d.update(retry_advice="  "), "retry_advice must be a sentence"),
    (lambda d: d.update(transient_causes=["made_up"]), "transient_causes must list known causes"),
    (lambda d: d.pop("transient_causes"), "transient_causes must list known causes"),
])
def test_a_causes_file_that_does_not_match_the_closed_set_is_refused_at_load(tmp_path, mutate, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        stt_failure._load(_write(tmp_path, mutate))


# -- a failure carries safe facts only ------------------------------------------------------------------------------

def test_detail_keeps_only_the_named_safe_facts():
    detail = stt_failure.safe_detail({
        "errno": "EBADF", "exit_code": 1, "signal": "SIGKILL", "status": 503, "exception": "ValueError",
        "site": "chunked_stt.py:212", "reason": "split_failed",
        "path": "/var/lib/app/secret.wav", "note": "free text",
    })
    assert set(detail) == {"errno", "exit_code", "signal", "status", "exception", "site", "reason"}
    for bad in ({"errno": "bad errno"}, {"exit_code": 256}, {"exit_code": True}, {"signal": "kill"}, {"status": 99},
                {"exception": "Value Error"}, {"site": "/etc/passwd:1"}, {"site": "a.py:1 extra"}, {"reason": "Not Fixed"}):
        assert stt_failure.safe_detail(bad) == {}, bad


def test_an_unknown_exception_is_its_class_and_innermost_place_never_its_text():
    def inner():
        raise ValueError("/etc/key token-live-123")

    with pytest.raises(ValueError) as caught:
        inner()
    described = stt_failure.describe(caught.value)
    assert described.cause == "internal_error"
    assert described.detail["exception"] == "ValueError"
    assert described.detail["site"].startswith("test_stt_failure_module.py:")
    assert "token-live" not in repr(described)


@pytest.mark.parametrize("error,stage,cause,detail", [
    (OSError(errno.ENOSPC, "x"), "send", "disk_full", {"errno": "ENOSPC"}),
    (OSError(errno.ENOMEM, "x"), "extract", "low_memory", {"errno": "ENOMEM", "psi_avg10": 0.0, "mem_available_gib": 64.0}),
    (OSError(errno.EBADF, "x"), "send", "file_unreadable", {"errno": "EBADF"}),
    (OSError(errno.EIO, "x"), "send", "file_unreadable", {"errno": "EIO"}),
    (OSError(errno.EIO, "x"), "read", "internal_error", {"exception": "OSError", "errno": "EIO"}),
    (MultipartParseError("x"), "receive", "upload_rejected", {}),
    (_Transport("timeout"), "send", "engine_timeout", {}),
    (_Transport("aborted"), "send", "engine_connection_lost", {}),
    (_Transport("unreachable"), "send", "engine_unavailable", {}),
    (OSError(errno.EBADF, "x"), "plan", "internal_error", {"exception": "OSError", "errno": "EBADF"}),
    (MemoryError(), "plan", "low_memory", {"exception": "MemoryError", "psi_avg10": 0.0, "mem_available_gib": 64.0}),
    (httpx.ReadError("x"), "read", "engine_connection_lost", {}),
    (httpx.ReadTimeout("x"), "read", "engine_timeout", {}),
    (httpx.ConnectError("x"), "send", "engine_unavailable", {}),
    (stt_chunking.SttDeadlineExceeded("x"), "send", "deadline", {}),
    (stt_chunking.SttBackendConnectionLost("x"), "send", "engine_connection_lost", {}),
    (stt_chunking.SttBackendUnavailable("x"), "send", "engine_unavailable", {}),
    (stt_chunking.SttBackendTimeout("x"), "send", "engine_timeout", {}),
    (stt_chunking.SttCancelled("x"), "send", "cancelled", {}),
    (stt_chunking.SttResponseLimitExceeded("x"), "read", "response_too_large", {}),
    (stt_chunking.SttChunkResponseError("x"), "read", "invalid_backend_payload", {}),
    (stt_chunking.SttInvalidAudio("x"), "decode", "invalid_audio", {}),
    (stt_chunking.SttCleanupFailure("x"), "cleanup", "cleanup_failed", {}),
    (stt_chunking.SttConfigurationError("x"), "receive", "configuration_refused", {}),
    (stt_chunking.SttConcurrencyUnavailable("x"), "receive", "capacity_busy", {}),
    (stt_chunking.SttStorageUnavailable("x"), "receive", "disk_full", {}),
    (stt_chunking.SttResourceLimitExceeded("x"), "decode", "too_long", {}),
    (stt_chunking.SttSetupFailure("x"), "probe", "media_tool_failed", {}),
])
def test_each_kind_of_error_names_its_own_cause(error, stage, cause, detail):
    failure = stt_failure.classify(error, stt_failure.RunSite(), stage=stage)
    assert (failure.cause, dict(failure.detail)) == (cause, detail)
    assert failure.stage == stage


def _failure(error, stage):
    return stt_failure.classify(error, stt_failure.RunSite(), stage=stage)


def test_only_a_file_error_that_reopening_cures_can_be_sent_again():
    assert _failure(OSError(errno.EBADF, "x"), "send").retryable is True
    for code in (errno.EIO, errno.ENOENT, errno.EACCES):
        assert _failure(OSError(code, "x"), "send").retryable is False, code


def test_running_short_of_memory_is_never_sent_again_whichever_way_it_shows():
    """Sending again under memory pressure makes it worse: a failed spawn, a failed file read and a killed child agree."""
    for error in (OSError(errno.ENOMEM, "x"), MemoryError()):
        for stage in ("send", "extract", "plan"):
            failure = _failure(error, stage)
            assert (failure.cause, failure.retryable) == ("low_memory", False), (error, stage)
    assert stt_failure.default_retryable("low_memory") is False
    with patch.object(stt_failure, "memory_pressure_avg10", return_value=90.0):
        killed = stt_chunking._exit_facts(-9)  # a child the kernel killed while memory was short
    assert killed["cause"] == "low_memory" and not killed.get("retryable")


def test_after_the_whole_body_is_sent_no_failure_is_safe_to_send_again():
    """The engine may have done the work (a priced engine would charge twice), so the retry slice must not resend."""
    for error in (stt_chunking.SttBackendTimeout("x"), stt_chunking.SttBackendConnectionLost("x")):
        assert _failure(error, "send").retryable is True, error      # the body was still going out
        assert _failure(error, "read").retryable is False, error     # the body was out
    assert _failure(stt_chunking.SttBackendUnavailable("x"), "send").retryable is True  # refused before any body
    for status in (429, 503):  # "not now": the caller may send again later, unless the caller of make() says no
        for explicit, told in ((None, True), (True, True), (False, False)):
            later = stt_failure.make("engine_refused", stt_failure.RunSite(), stage="read", retryable=explicit,
                                     detail={"status": status})
            assert later.retryable is told
            assert stt_failure.may_retry(later, engine_is_priced=False) is told
            assert not stt_failure.may_retry(later, engine_is_priced=True)
    for explicit in (True, None):
        refused = stt_failure.make("engine_refused", stt_failure.RunSite(), stage="read", retryable=explicit)
        assert refused.retryable is False  # not even where a raise site says so: the stage decides


def test_a_storage_refusal_can_be_retried_and_a_full_disk_cannot():
    site = stt_failure.RunSite()
    assert stt_failure.classify(stt_chunking.SttStorageUnavailable("x"), site).retryable is True
    assert stt_failure.classify(OSError(errno.ENOSPC, "x"), site).retryable is False


def test_a_plan_records_the_recording_length_when_it_is_known():
    site = stt_failure.RunSite()
    site.planned(18, 60.0, total_s=1051.4)
    assert site.receipt_facts()["plan"] == {"pieces": 18, "target_s": 60.0, "total_s": 1051.4}
    site.planned(18, 60.0)
    assert "total_s" not in site.receipt_facts()["plan"]


def test_the_piece_is_named_only_for_the_stages_that_work_on_one():
    site = stt_failure.RunSite()
    site.planned(18, 60.0)
    site.at("extract", 3)
    for stage, piece in (("extract", 3), ("send", 3), ("read", 3), ("merge", None), ("plan", None), ("cleanup", None)):
        failure = stt_failure.make("internal_error", site, stage=stage)
        assert (failure.piece, failure.pieces) == (piece, 18), stage
    site.unplanned()
    assert stt_failure.make("internal_error", site, stage="send").piece is None


def test_a_signal_kills_for_memory_only_while_pressure_is_over_the_stop_line(monkeypatch):
    kill, term = 9, 15
    monkeypatch.setattr(stt_failure, "memory_pressure_avg10", lambda: stt_failure.MEMORY_STOP_AVG10 + 1)
    assert stt_failure.killed_for_memory(kill) and not stt_failure.killed_for_memory(term)
    monkeypatch.setattr(stt_failure, "memory_pressure_avg10", lambda: stt_failure.MEMORY_STOP_AVG10 - 1)
    assert not stt_failure.killed_for_memory(kill)
    monkeypatch.setattr(stt_failure, "memory_pressure_avg10", lambda: None)
    assert not stt_failure.killed_for_memory(kill)


# -- no silent catch-all -------------------------------------------------------------------------------------------

def _causeless_wrappers() -> set[str]:
    """The typed errors that have no cause of their own (no ``default_cause``): they wrap another failure, so every
    raise of one must say which (``cause=`` or ``**stt_failure.adopt(...)``), or its answer says nothing."""
    return {name for name, kind in vars(stt_chunking).items()
            if isinstance(kind, type) and issubclass(kind, stt_chunking.SttExecutionError) and kind.default_cause is None}


def silent_catch_alls(source: str) -> list[int]:
    """Lines that raise an STT error without a cause where that loses the cause of the failure being handled.

    That is a raise of any ``Stt...`` error inside an ``except Exception`` (or bare ``except``) handler, and a raise of a
    wrapper that has no cause of its own (``SttChunkAttemptError``) inside any handler, narrow ones too. (Fault
    injection through the route is the real proof; this guards the pattern.)"""
    wrappers = _causeless_wrappers()

    def broad(handler: ast.ExceptHandler) -> bool:
        names = [handler.type] if not isinstance(handler.type, ast.Tuple) else list(handler.type.elts)
        return handler.type is None or any(isinstance(n, ast.Name) and n.id in {"Exception", "BaseException"} for n in names)

    def error_class(call: ast.expr) -> str:
        if not isinstance(call, ast.Call):
            return ""
        name = call.func.id if isinstance(call.func, ast.Name) else call.func.attr if isinstance(call.func, ast.Attribute) else ""
        return name if name.startswith("Stt") else ""

    def names_a_cause(call: ast.Call) -> bool:
        for keyword in call.keywords:
            if keyword.arg == "cause":
                return True
            if keyword.arg is None and isinstance(keyword.value, ast.Call):
                func = keyword.value.func
                if (func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")) in {"adopt", "os_facts"}:
                    return True
        return False

    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ExceptHandler):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Raise):
                    name = error_class(inner.exc)
                    if name and not names_a_cause(inner.exc) and (broad(node) or name in wrappers):
                        found.append(inner.lineno)
    return sorted(found)


@pytest.mark.parametrize("module", STT_MODULES)
def test_no_stt_module_wraps_an_unknown_failure_into_a_typed_error_without_a_cause(module):
    assert silent_catch_alls((ROOT / module).read_text(encoding="utf-8")) == []


def test_the_lint_sees_the_old_catch_alls_and_accepts_the_typed_ones():
    old = (
        "try:\n    run()\nexcept Exception as error:\n    raise SttChunkAttemptError('STT chunk request failed') from error\n"
        "try:\n    run()\nexcept:\n    raise stt_chunking.SttSetupFailure('x')\n"
    )
    typed = (
        "try:\n    run()\nexcept Exception as error:\n    raise SttChunkAttemptError('x', **stt_failure.adopt(error)) from error\n"
        "try:\n    run()\nexcept Exception as error:\n    raise SttChunkAttemptError('x', cause='internal_error') from error\n"
        "try:\n    run()\nexcept ValueError as error:\n    raise SttSetupFailure('x') from error\n"
        "try:\n    run()\nexcept Exception:\n    raise\n"
    )
    narrow = ("try:\n    run()\nexcept SttSetupFailure as error:\n"
              "    raise SttChunkAttemptError('STT segment extraction failed after chunk progress') from error\n")
    narrow_typed = ("try:\n    run()\nexcept SttSetupFailure as error:\n"
                    "    raise SttChunkAttemptError('x', **stt_failure.adopt(error)) from error\n"
                    "try:\n    run()\nexcept OSError as error:\n    raise SttSetupFailure('x', **stt_failure.os_facts(error)) from error\n")
    assert silent_catch_alls(old) == [4, 8]
    assert silent_catch_alls(narrow) == [4]  # the extraction catch that the broad-handler rule alone misses
    assert silent_catch_alls(typed) == [] and silent_catch_alls(narrow_typed) == []
    assert "SttChunkAttemptError" in _causeless_wrappers() and "SttInvalidAudio" not in _causeless_wrappers()


# -- an engine's event stream ----------------------------------------------------------------------------------------

def _feed(*chunks):
    events = stt_failure.StreamEvents()
    return [item for chunk in chunks for item in events.feed(chunk)]


def test_events_are_held_until_whole_and_an_error_one_is_found_wherever_the_chunks_break():
    error = b'data: {"error":{"message":"secret"}}\n\n'
    delta = b'data: {"delta":"hi"}\n\n'
    for cut in range(1, len(error)):
        assert _feed(delta + error[:cut], error[cut:]) == [(delta, False), (error, True)], cut
    assert _feed(b"data: {}\r\n\r\n", b"data: [DONE]\n\n") == [(b"data: {}\r\n\r\n", False), (b"data: [DONE]\n\n", False)]
    assert _feed(b"event: error\ndata: anything\n\n") == [(b"event: error\ndata: anything\n\n", True)]
    assert _feed(b'data: {"type":"transcription.error"}\n\n')[0][1] is True
    assert _feed(b'data: {"error":null,"delta":"x"}\n\n')[0][1] is False      # no error is not an error
    assert _feed(b"half an event") == []                                         # an event is not whole until it ends


def test_an_event_the_engine_did_not_finish_is_known_when_the_stream_ends():
    events = stt_failure.StreamEvents()
    assert list(events.feed(b"data: {}\n\ndata: hal")) == [(b"data: {}\n\n", False)] and events.unfinished()
    done = stt_failure.StreamEvents()
    assert list(done.feed(b"data: {}\n\n\n")) == [(b"data: {}\n\n", False)] and not done.unfinished()  # blank lines are not an event


def test_an_error_event_is_found_after_a_byte_order_mark_wherever_the_chunks_break():
    bom, error = b"\xef\xbb\xbf", b"event: error\ndata: secret\n\n"
    assert _feed(bom + error) == [(error, True)]
    for cut in (1, 2, 3, 4):
        assert _feed((bom + error)[:cut], (bom + error)[cut:]) == [(error, True)], cut
    assert _feed(error + bom + error) == [(error, True), (bom + error, False)]   # only the start of the stream may carry one


def test_an_event_that_never_ends_is_refused_rather_than_held_without_bound():
    with pytest.raises(stt_failure.StreamEventTooLarge):
        _feed(b"data: " + b"x" * (stt_failure.EVENT_LIMIT_BYTES + 1))
    assert stt_failure.describe(stt_failure.StreamEventTooLarge()).cause == "response_too_large"


def test_an_event_over_the_limit_is_refused_whether_or_not_it_came_whole_in_one_chunk():
    delta, big = b'data: {"delta":"hi"}\n\n', b"data: " + b"x" * (stt_failure.EVENT_LIMIT_BYTES + 1) + b"\n\n"
    for chunks in ([delta + big], [delta, big], [delta + big[:100], big[100:]]):
        got, events = [], stt_failure.StreamEvents()
        with pytest.raises(stt_failure.StreamEventTooLarge):
            for chunk in chunks:
                got.extend(events.feed(chunk))
        assert got == [(delta, False)], chunks  # the events before it are still delivered


def test_the_event_that_ends_a_failed_stream_has_our_words_and_the_facts_only():
    site = stt_failure.RunSite()
    event = stt_failure.make("engine_connection_lost", site, stage="read", detail={"status": 503}).sse_event()
    payload = json.loads(event.removeprefix(b"data: "))
    assert event.endswith(b"\n\n") and payload["type"] == "error"
    assert payload["error"]["message"] == stt_failure.person_sentence("engine_connection_lost")
    assert (payload["error"]["cause"], payload["error"]["stage"], payload["error"]["retryable"]) == ("engine_connection_lost", "read", False)
