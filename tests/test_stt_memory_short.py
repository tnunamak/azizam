"""A server short of memory refuses a transcription before the upload is read, or holds it between parts until memory
recovers; the streaming engine's part limit is data that the gateway enforces."""

from __future__ import annotations

import asyncio
import json
import signal
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import yaml
from starlette.requests import Request

import proxy
from gateway import host_memory_admission, stt_chunking, stt_chunking_upgrade, stt_failure
from tests.support.access import access_context
from tests.support.stt_pcm import planning_pcm
from tests.test_stt_chunking import _config
from tests.test_stt_failure_causes import FIELDS, Engine, _wav_bytes, body_error, call, journal, rig, use_wire  # noqa: F401
from tests.test_stt_part_retry import _drive, _record, _scripted

GIB = 1 << 30
Reading = stt_failure.MemoryReading
TOTAL = 100.0  # GiB: the floor (7 %) is then 7 GiB
HEALTHY, SHORT_BY_FLOOR, SHORT_BY_PRESSURE = Reading(3.0, 40.0, TOTAL), Reading(17.0, 4.9, TOTAL), Reading(55.0, 40.0, TOTAL)


def _memory(monkeypatch, avg10, available_gib, total_gib=TOTAL):
    monkeypatch.setattr(stt_failure, "memory_pressure_avg10", lambda: avg10)
    monkeypatch.setattr(host_memory_admission, "read_mem_available", lambda: None if available_gib is None else int(available_gib * GIB))
    monkeypatch.setattr(host_memory_admission, "read_mem_total", lambda: None if total_gib is None else int(total_gib * GIB))


# -- the rule: pressure over stop OR available memory under the floor --------------------------------------------------

def test_the_numbers_are_data_beside_the_stop_line():
    document = yaml.safe_load((Path(stt_failure.__file__).parent.parent / "registry" / "stt_failure_causes.yml").read_text())
    assert (document["memory_stop_avg10"], document["memory_resume_avg10"], document["memory_floor_percent"]) == (40, 15, 7)
    assert (stt_failure.MEMORY_STOP_AVG10, stt_failure.MEMORY_RESUME_AVG10, stt_failure.MEMORY_FLOOR_PERCENT) == (40.0, 15.0, 7.0)


@pytest.mark.parametrize("reading,short", [
    (Reading(17.0, 4.9, TOTAL), True),        # earlyoom fired here: pressure alone (17) would not have said short
    (Reading(17.0, 4.9, 115.3), True),        # the host it fired on: 7 % of 115.3 GiB is 8.1 GiB
    (Reading(55.0, 40.0, TOTAL), True),
    (Reading(40.0, 40.0, TOTAL), False),      # the stop line is "over", not "at"
    (Reading(3.0, 7.0, TOTAL), False),        # the floor is "under", not "at"
    (Reading(3.0, 6.9, TOTAL), True),
    (Reading(3.0, 2.0, 16.0), False),         # a small home server is not refused for being small: its floor is 1.1 GiB
    (Reading(3.0, 1.0, 16.0), True),
    (Reading(None, None, None), False),       # nothing readable never refuses
    (Reading(None, 40.0, TOTAL), False),
    (Reading(3.0, None, TOTAL), False),
    (Reading(3.0, 4.9, None), False),         # without the total there is no floor
    (Reading(None, 4.9, TOTAL), True),
])
def test_short_of_memory_is_pressure_over_stop_or_available_under_the_floor(reading, short):
    assert stt_failure.short_of_memory(reading) is short


@pytest.mark.parametrize("reading,recovered", [
    (Reading(14.9, 7.0, TOTAL), True), (Reading(15.0, 20.0, TOTAL), False), (Reading(14.0, 6.9, TOTAL), False),
    (Reading(30.0, 20.0, TOTAL), False),  # between resume and stop: not short, but not recovered either
    (Reading(None, None, None), True), (Reading(None, 9.0, TOTAL), True), (Reading(5.0, None, TOTAL), True),
])
def test_recovered_is_pressure_under_resume_and_available_at_the_floor(reading, recovered):
    assert stt_failure.memory_recovered(reading) is recovered


def test_the_reader_reads_both_signals_with_the_one_meminfo_reader(monkeypatch):
    _memory(monkeypatch, 17.0, 4.9)
    reading = stt_failure.read_memory()
    assert reading.avg10 == 17.0 and reading.available_gib == pytest.approx(4.9, abs=0.001)
    assert reading.total_gib == pytest.approx(TOTAL, abs=0.001)
    _memory(monkeypatch, None, None, None)
    assert stt_failure.read_memory() == Reading(None, None, None)


def test_a_kill_is_read_as_memory_when_either_signal_says_short_and_the_two_rules_agree(monkeypatch):
    kill, term = signal.SIGKILL, signal.SIGTERM
    _memory(monkeypatch, 17.0, 4.9)  # earlyoom's moment
    assert stt_failure.killed_for_memory(kill) and not stt_failure.killed_for_memory(term)
    _memory(monkeypatch, 55.0, 40.0)
    assert stt_failure.killed_for_memory(kill)
    _memory(monkeypatch, 17.0, 40.0)
    assert not stt_failure.killed_for_memory(kill)
    _memory(monkeypatch, None, None)
    assert not stt_failure.killed_for_memory(kill)


# -- what a failure records ---------------------------------------------------------------------------------------------

def test_a_low_memory_failure_records_the_pressure_and_the_gibibytes_at_that_moment(monkeypatch):
    _memory(monkeypatch, 17.04, 4.87)
    failure = stt_failure.make("low_memory", stt_failure.RunSite())
    assert failure.detail == {"psi_avg10": 17.0, "mem_available_gib": 4.9}
    assert "psi_avg10=17.0" in failure.log_line("req_x") and "mem_available_gib=4.9" in failure.log_line("req_x")
    other = stt_failure.make("engine_timeout", stt_failure.RunSite())
    assert other.detail == {}


def test_errno_and_signal_stay_separate_from_the_memory_facts(monkeypatch):
    _memory(monkeypatch, 17.0, 4.9)
    described = stt_failure.describe(OSError(12, "x"))
    assert described.cause == "low_memory" and described.detail == {"errno": "ENOMEM"}
    failure = stt_failure.classify(OSError(12, "x"), stt_failure.RunSite())
    assert failure.detail == {"errno": "ENOMEM", "psi_avg10": 17.0, "mem_available_gib": 4.9}
    assert stt_failure.describe(MemoryError()).detail == {"exception": "MemoryError"}


@pytest.mark.parametrize("key,good,bad", [
    ("psi_avg10", [0, 17.0, 100], ["17", True, -1, 100.1, float("nan"), None, [1]]),
    ("mem_available_gib", [0, 4.9, 16384], ["4.9", False, -0.1, 16385, float("inf")]),
])
def test_the_memory_facts_have_tight_shapes(key, good, bad):
    for value in good:
        assert stt_failure.safe_detail({key: value}) == {key: value}
    for value in bad:
        assert stt_failure.safe_detail({key: value}) == {}


# -- at admission: before the upload is read ----------------------------------------------------------------------------

def _refuse_when_read():
    async def receive():
        raise AssertionError("the upload body was read")
    return receive


def _dispatch_without_a_body(rig, content_type):
    async def scenario():
        request = Request({"type": "http", "method": "POST", "path": "/v1/audio/transcriptions",
                           "headers": [(b"content-type", content_type.encode())]}, _refuse_when_read())
        return await proxy._dispatch_selected_stt_route(request, access_context(), operation="transcriptions")
    return asyncio.run(scenario())


def test_a_short_server_refuses_before_the_body_is_read_with_when_to_come_back(rig, capsys, monkeypatch):
    _memory(monkeypatch, 17.0, 4.9)
    engine = Engine()
    use_wire(rig, engine)
    response = _dispatch_without_a_body(rig, "multipart/form-data; boundary=xyz")
    assert response.status_code == 503 and response.headers["Retry-After"] == "30"
    error = json.loads(response.body)["error"]
    assert (error["cause"], error["stage"], error["retryable"]) == ("low_memory", "receive", True)
    assert engine.n == 0
    [receipt] = rig.finalized  # a request id in the journal always has a saved receipt
    assert receipt.status == "rejected"
    failure = receipt.metadata["stt"]["failure"]
    assert (failure["cause"], failure["stage"], failure["retryable"]) == ("low_memory", "receive", True)
    assert failure["detail"] == {"psi_avg10": 17.0, "mem_available_gib": 4.9}
    [line] = journal(capsys)
    assert f"request_id={receipt.request_id} cause=low_memory stage=receive" in line


def test_the_refusal_tells_the_person_to_try_again_in_a_few_minutes(rig, monkeypatch):
    _memory(monkeypatch, 17.0, 4.9)
    use_wire(rig, Engine())
    _dispatch_without_a_body(rig, "multipart/form-data; boundary=xyz")
    [receipt] = rig.finalized
    facts = stt_failure.reader_facts(receipt.metadata["stt"], owner=False)["failure"]
    assert facts == {"cause": "low_memory", "person": "The server ran short of memory while working on this recording.",
                     "advice": "Try again in a few minutes."}


def test_a_server_with_memory_reads_the_body_and_transcribes(rig, monkeypatch):
    _memory(monkeypatch, 3.0, 40.0)
    response, _receipt = call(rig, Engine(), seconds=0.2)
    assert response.status_code == 200


def test_a_server_that_cannot_say_how_much_memory_it_has_still_transcribes(rig, monkeypatch):
    _memory(monkeypatch, None, None)
    response, _receipt = call(rig, Engine(), seconds=0.2)
    assert response.status_code == 200


# -- between parts ---------------------------------------------------------------------------------------------------

@pytest.fixture
def quick_looks(monkeypatch):
    monkeypatch.setattr(stt_chunking, "MEMORY_LOOK_EVERY_S", 0.06)


def _readings(monkeypatch, sequence):
    """read_memory gives ``sequence`` in turn, then its last reading for ever; the list shows how often it was read."""
    seen = list(sequence)
    reads = []

    def read():
        reads.append(1)
        return seen.pop(0) if len(seen) > 1 else seen[0]

    monkeypatch.setattr(stt_failure, "read_memory", read)
    return reads


def test_a_part_waits_while_memory_is_short_then_goes_on_and_the_wait_is_recorded(tmp_path, monkeypatch, quick_looks, capsys):
    reads = _readings(monkeypatch, [HEALTHY, SHORT_BY_FLOOR, SHORT_BY_FLOOR, Reading(12.0, 9.0)])
    post = _scripted({})
    outcome, site, extractions = asyncio.run(_drive(tmp_path, post))
    assert outcome.mode == "chunked" and len(extractions) == 4
    assert site.memory_waits_s > 0 and reads  # the wait happened and ended on its own
    facts = site.receipt_facts()
    assert 0 < facts["progress"]["memory_waits_s"] <= 5
    assert "for=memory piece=2/4" in capsys.readouterr().out


def test_a_part_does_not_start_while_memory_is_short(tmp_path, monkeypatch, quick_looks):
    """The server stays short, so the request waits at part 1 until its deadline, and nothing is cut or sent."""
    _readings(monkeypatch, [SHORT_BY_FLOOR])
    post = _scripted({})
    outcome, site, extractions = asyncio.run(asyncio.wait_for(_drive(tmp_path, post, deadline_s=0.2), timeout=10))
    assert isinstance(outcome, stt_chunking.SttChunkAttemptError) and extractions == [] and post.calls == []


def test_the_deadline_ends_the_wait_as_a_low_memory_failure_at_the_extract_stage(tmp_path, monkeypatch, quick_looks):
    _readings(monkeypatch, [HEALTHY, HEALTHY, SHORT_BY_PRESSURE])  # parts 1 and 2 start; part 3 meets a short server
    post = _scripted({})
    outcome, site, extractions = asyncio.run(asyncio.wait_for(_drive(tmp_path, post, deadline_s=0.6), timeout=10))
    assert isinstance(outcome, stt_chunking.SttChunkAttemptError)
    failure = stt_failure.classify(outcome, site)
    assert (failure.cause, failure.stage, failure.piece, failure.pieces, failure.retryable) == ("low_memory", "extract", 3, 4, False)
    assert failure.detail == {"psi_avg10": 55.0, "mem_available_gib": 40.0}
    assert len(extractions) == 2 and site.pieces_done == 2 and site.memory_waits_s > 0


def test_a_client_that_goes_away_ends_the_wait_as_cancelled(tmp_path, monkeypatch, quick_looks):
    _readings(monkeypatch, [SHORT_BY_FLOOR])
    gone = asyncio.Event()

    async def waiter():
        await gone.wait()

    async def scenario():
        asyncio.get_running_loop().call_later(0.1, gone.set)
        return await _drive(tmp_path, _scripted({}), waiters=(waiter,), deadline_s=30)

    outcome, site, _ = asyncio.run(asyncio.wait_for(scenario(), timeout=10))
    assert isinstance(outcome, stt_chunking.SttCancelled) and site.memory_waits_s > 0


def test_a_server_with_memory_does_not_wait_and_reads_memory_once_per_part(tmp_path, monkeypatch):
    reads = _readings(monkeypatch, [HEALTHY])
    outcome, site, _ = asyncio.run(_drive(tmp_path, _scripted({})))
    assert outcome.mode == "chunked" and site.memory_waits_s == 0 and len(reads) == 4
    assert "memory_waits_s" not in site.receipt_facts()["progress"]


def test_low_memory_is_never_sent_again_by_the_part_retry(monkeypatch):
    failure = stt_failure.make("low_memory", stt_failure.RunSite(), stage="send")
    assert not stt_failure.may_retry(failure, engine_is_priced=False)


# -- what the receipt and the sheet say --------------------------------------------------------------------------------

def _stt_facts(waits):
    return {"plan": {"pieces": 4, "target_s": 20.0, "total_s": 75.0},
            "progress": {"pieces_done": 2, "seconds_done": 40.0, **({"memory_waits_s": waits} if waits is not None else {})},
            "failure": {"cause": "low_memory", "stage": "extract", "piece": 3, "pieces": 4, "retryable": False,
                        "detail": {"psi_avg10": 55.0, "mem_available_gib": 4.9}}}


def test_only_the_owner_is_told_how_long_it_waited_for_memory():
    owner = stt_failure.reader_facts(_stt_facts(12.4), owner=True)
    member = stt_failure.reader_facts(_stt_facts(12.4), owner=False)
    assert owner["failure"]["waited"] == "It waited 12 s for memory."
    assert owner["progress"]["memory_waits_s"] == 12.4
    assert "waited" not in member["failure"] and "progress" not in member and "12" not in json.dumps(member)


def test_no_wait_says_nothing_and_a_wrong_value_is_dropped():
    assert "waited" not in stt_failure.reader_facts(_stt_facts(None), owner=True)["failure"]
    for bad in (0, -1, "12", True, float("nan"), 10 ** 9):
        assert "waited" not in stt_failure.reader_facts(_stt_facts(bad), owner=True)["failure"]


# -- the streaming engine's part limit is data -------------------------------------------------------------------------

STEP = "nemotron-segment-limit-v1"  # the step the data file names for the part limit
LIVE_NEMOTRON = {"backend_timeout_seconds": 180, "deadline_seconds": 360, "enabled": True, "max_duration_seconds": 3600,
                 "max_segments": 64, "native_long_audio_offline": False, "native_long_audio_streaming": True,
                 "response_formats": ["json", "text"], "spool_dir": "data/stt-spool", "target_seconds": 60,
                 "threshold_seconds": 110}


def test_the_stored_nemotron_record_gets_the_declared_limit_and_nothing_else():
    rules = stt_chunking_upgrade.load_upgrades()
    upgraded = stt_chunking_upgrade.upgraded_chunking("stt-nemotron", LIVE_NEMOTRON, rules)
    assert upgraded == {**LIVE_NEMOTRON, "max_segment_seconds": 360}
    step = stt_chunking_upgrade.upgraded_chunking("stt-nemotron", LIVE_NEMOTRON, rules, step=STEP)
    assert step == upgraded


@pytest.mark.parametrize("change", [
    {"target_seconds": 61}, {"threshold_seconds": 100}, {"max_segments": 32}, {"max_duration_seconds": 7200},
    {"backend_timeout_seconds": 200}, {"deadline_seconds": 400}, {"enabled": False}, {"spool_dir": "elsewhere"},
    {"max_segment_seconds": 300}, {"max_segment_seconds": 360},
])
def test_a_record_that_the_owner_changed_keeps_its_own_values(change):
    rules = stt_chunking_upgrade.load_upgrades()
    changed = {**LIVE_NEMOTRON, **change}
    step = stt_chunking_upgrade.upgraded_chunking("stt-nemotron", changed, rules, step=STEP)
    assert step is None


def test_another_service_never_gets_the_limit():
    rules = stt_chunking_upgrade.load_upgrades()
    assert stt_chunking_upgrade.upgraded_chunking("stt-other", LIVE_NEMOTRON, rules, step=STEP) is None


def test_the_start_up_step_upgrades_the_stored_record_once_and_not_a_changed_one():
    import sqlite3

    from gateway import admin_store  # noqa: F401

    def database(chunking):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE operator_settings (key TEXT PRIMARY KEY, value_json TEXT)")
        conn.execute("CREATE TABLE operator_settings_generations (setting_key TEXT PRIMARY KEY, operator_settings_generation INTEGER)")
        registry = {"services": {"stt-nemotron": {"config": {"host": "x", "chunking": chunking}}}}
        conn.execute("INSERT INTO operator_settings VALUES ('service_registry', ?)", (json.dumps(registry),))
        conn.execute("INSERT INTO operator_settings_generations VALUES ('service_registry', 1)")
        return conn

    def stored(conn):
        return json.loads(conn.execute("SELECT value_json FROM operator_settings").fetchone()[0])["services"]["stt-nemotron"]["config"]["chunking"]

    with patch("gateway.admin_store._record_audit_in_transaction"):
        live = database(LIVE_NEMOTRON)
        assert stt_chunking_upgrade.migrate_registry(live, step=STEP) == ["stt-nemotron"]
        assert stored(live)["max_segment_seconds"] == 360
        changed = database({**LIVE_NEMOTRON, "target_seconds": 61})
        assert stt_chunking_upgrade.migrate_registry(changed, step=STEP) == []
        assert "max_segment_seconds" not in stored(changed)


def test_each_step_the_data_names_runs_once_and_none_is_named_in_code():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE schema_migration_steps (name TEXT PRIMARY KEY)")
    rules = [{"service_id": "a", "step": "one"}, {"service_id": "b", "step": "two"}, {"service_id": "c", "step": "one"},
             {"service_id": "d"}]
    assert stt_chunking_upgrade.pending_steps(conn, rules) == ["one", "two"]
    conn.execute("INSERT INTO schema_migration_steps VALUES ('one')")
    assert stt_chunking_upgrade.pending_steps(conn, rules) == ["two"]
    assert STEP in stt_chunking_upgrade.pending_steps(_fresh_steps())  # the shipped data file names the part-limit step


def _fresh_steps():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE schema_migration_steps (name TEXT PRIMARY KEY)")
    return conn


# -- the declared maximum holds in each mode ---------------------------------------------------------------------------

def _nemotron(root, **overrides):
    root.mkdir(parents=True, exist_ok=True)
    chunking = {**LIVE_NEMOTRON, "max_segment_seconds": 360, "spool_dir": str(root.parent), "min_free_bytes": 1,
                "max_decoded_bytes": 64 * 1024 * 1024, "max_input_bytes": 64 * 1024 * 1024, "global_concurrency": 2,
                "max_sample_rate": 16_000, "max_channels": 2, **overrides}
    return stt_chunking.SttExecutionConfig.from_service(
        service_id="stt-test", config_directory=root,
        service_config={"host": "127.0.0.1", "port": 9876, "default_model": "m", "chunking": chunking})


def test_chunked_mode_cuts_a_long_recording_into_parts_of_at_most_the_declared_maximum():
    async def scenario():
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "w"
            root.mkdir()
            config = _nemotron(root, max_segments=64, max_duration_seconds=7200)
            source = root / "source.wav"
            source.write_bytes(b"source")
            cuts = []

            async def extract(_source, destination, *, start_seconds, end_seconds, **_kwargs):
                cuts.append(end_seconds - start_seconds)
                Path(destination).write_bytes(b"part")

            async def post(path, filename):
                return stt_chunking.UpstreamResponse(200, b'{"text":"x"}', {})

            with patch.object(stt_chunking, "probe_audio", new=AsyncMock(return_value=stt_chunking.ProbedAudio(1500, 16000, 1))), \
                    planning_pcm(1500), patch.object(stt_chunking, "extract_segment", new=AsyncMock(side_effect=extract)):
                outcome = await stt_chunking.execute_chunking(
                    source_path=source, source_stem="s", fields=[("response_format", "json")], config=config, post_file=post,
                    cancellation_waiters=(), deadline_at=asyncio.get_running_loop().time() + 60, on_cancel=None)
            return outcome, cuts

    outcome, cuts = asyncio.run(scenario())
    assert outcome.mode == "chunked" and len(cuts) >= 25 and max(cuts) <= 360


def _guard(config, seconds, *, streaming, fields):
    root = config.spool_dir / "w"  # the request's own directory inside the spool (``_nemotron`` made it)

    async def scenario():
        with patch.object(stt_chunking, "probe_audio", new=AsyncMock(return_value=stt_chunking.ProbedAudio(seconds, 16000, 1))), \
                planning_pcm(seconds):
            await stt_chunking.guard_uncut_uploads(
                [root / "upload.wav"], config=config, cancellation_waiters=(), streaming=streaming, fields=fields,
                deadline_at=asyncio.get_running_loop().time() + 60, on_cancel=None)

    return asyncio.run(scenario())


def test_whole_file_mode_refuses_a_recording_over_the_declared_maximum_and_lets_one_at_it_through(tmp_path):
    config = _nemotron(tmp_path / "w", native_long_audio_offline=False)
    with pytest.raises(stt_chunking.SttAudioNotSplittable) as caught:
        _guard(config, 400, streaming=False, fields=[("response_format", "text")])
    assert caught.value.limit_seconds == 360 and caught.value.duration_seconds == 400
    _guard(config, 360, streaming=False, fields=[("response_format", "text")])


def test_streaming_mode_refuses_a_recording_over_the_declared_maximum_when_the_record_has_no_native_streaming(tmp_path):
    config = _nemotron(tmp_path / "w", native_long_audio_streaming=False)
    with pytest.raises(stt_chunking.SttAudioNotSplittable) as caught:
        _guard(config, 400, streaming=True, fields=[("stream", "true")])
    assert caught.value.blocked_by == ("stream",) and caught.value.limit_seconds == 360
    _guard(config, 360, streaming=True, fields=[("stream", "true")])
