"""The cause set, its words and the guards around it (``gateway/stt_failure.py``)."""

from __future__ import annotations

import ast
import errno
import re
from pathlib import Path

import httpx
import pytest
import yaml

from gateway import stt_chunking, stt_failure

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
])
def test_a_causes_file_that_does_not_match_the_closed_set_is_refused_at_load(tmp_path, mutate, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        stt_failure._load(_write(tmp_path, mutate))


# -- a failure carries safe facts only ------------------------------------------------------------------------------

def test_detail_keeps_only_the_named_safe_facts():
    detail = stt_failure.safe_detail({
        "errno": "EBADF", "exit_code": 1, "signal": "SIGKILL", "status": 503, "exception": "ValueError",
        "site": "chunked_stt.py:212", "reason": "split_failed",
        "path": "/home/me/secret.wav", "note": "free text",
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
    (OSError(errno.ENOMEM, "x"), "extract", "low_memory", {"errno": "ENOMEM"}),
    (OSError(errno.EBADF, "x"), "send", "file_unreadable", {"errno": "EBADF"}),
    (OSError(errno.EBADF, "x"), "plan", "internal_error", {"exception": "OSError", "errno": "EBADF"}),
    (MemoryError(), "plan", "low_memory", {"exception": "MemoryError"}),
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


def test_a_storage_refusal_can_be_retried_and_a_full_disk_cannot():
    site = stt_failure.RunSite()
    assert stt_failure.classify(stt_chunking.SttStorageUnavailable("x"), site).retryable is True
    assert stt_failure.classify(OSError(errno.ENOSPC, "x"), site).retryable is False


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

def silent_catch_alls(source: str) -> list[int]:
    """Lines of ``except Exception`` (or a bare ``except``) handlers that raise an STT error without a cause.

    A raise of ``Stt...(...)`` inside such a handler must pass ``cause=...`` or ``**stt_failure.adopt(...)``, so the
    failure it wraps still says what it was. (Fault injection through the route is the real proof; this guards the
    pattern.)"""
    def broad(handler: ast.ExceptHandler) -> bool:
        names = [handler.type] if not isinstance(handler.type, ast.Tuple) else list(handler.type.elts)
        return handler.type is None or any(isinstance(n, ast.Name) and n.id in {"Exception", "BaseException"} for n in names)

    def typed_error(call: ast.expr) -> bool:
        if not isinstance(call, ast.Call):
            return False
        name = call.func.id if isinstance(call.func, ast.Name) else call.func.attr if isinstance(call.func, ast.Attribute) else ""
        return name.startswith("Stt")

    def names_a_cause(call: ast.Call) -> bool:
        for keyword in call.keywords:
            if keyword.arg == "cause":
                return True
            if keyword.arg is None and isinstance(keyword.value, ast.Call):
                func = keyword.value.func
                if (func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")) == "adopt":
                    return True
        return False

    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ExceptHandler) and broad(node):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Raise) and typed_error(inner.exc) and not names_a_cause(inner.exc):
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
    assert silent_catch_alls(old) == [4, 8]
    assert silent_catch_alls(typed) == []
