"""The standalone separation service (``engines/audio_separate_server.py``) over a stand-in audio.cpp server."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from array import array
from contextlib import contextmanager

import httpx
import pytest

from engines import audio_separate_server as service
from tests.support.fake_upstream.separator import LEVELS, FakeSeparator, level_wav

FOUR = {name: [name] for name in ("vocals", "drums", "bass", "other")}
TWO = {"vocals": ["vocals"], "instruments": ["drums", "bass", "other"]}


@contextmanager
def running(tmp_path, engine_url, *, limits=None, **extra):
    path = tmp_path / "separate.json"
    path.write_text(json.dumps({
        "port": 0, "engine_url": engine_url, "work_dir": str(tmp_path / "work"), "limits": limits or {},
        "models": [{"id": "two-parts", "upstream_id": "sep", "sample_rate": 44100, "parts": TWO},
                   {"id": "four-parts", "upstream_id": "sep", "sample_rate": 44100, "parts": FOUR}], **extra}))
    server = service.make_server(service.load_config(path))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}", timeout=30) as client:
            yield client
    finally:
        server.close()


def submit(client, audio: bytes, model: str = "two-parts"):
    return client.post("/v1/separate", files={"audio": ("song", audio, "audio/mpeg")}, data={"model": model})


def wait(client, job_id, states=("ready", "failed")):
    for _ in range(300):
        body = client.get(f"/v1/jobs/{job_id}").json()
        if body["state"] in states:
            return body
        time.sleep(0.05)
    raise AssertionError(body)


def decoded(data: bytes) -> array:
    """The samples of any audio file, as 16-bit integers, through ffmpeg."""
    done = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "pipe:1"],
                          input=data, capture_output=True, check=True)
    return array("h", done.stdout)


def leftovers(tmp_path) -> list[str]:
    return sorted(str(path.relative_to(tmp_path / "work")) for path in (tmp_path / "work").rglob("*")
                  if path.is_file() and path.name != "in-use")


def mp3(frames: int = 22050) -> bytes:
    done = subprocess.run(["ffmpeg", "-v", "error", "-f", "wav", "-i", "pipe:0", "-ar", "22050", "-ac", "1",
                           "-f", "mp3", "pipe:1"], input=level_wav(500, frames * 2), capture_output=True, check=True)
    return done.stdout


def test_an_upload_is_converted_separated_summed_and_each_part_is_fetched_once(tmp_path):
    with FakeSeparator() as engine, running(tmp_path, engine.url) as client:
        assert [row["id"] for row in client.get("/v1/models").json()["data"]] == ["two-parts", "four-parts"]
        accepted = submit(client, mp3())
        assert accepted.status_code == 200, accepted.text
        job_id = accepted.json()["job"]["id"]
        assert wait(client, job_id) == {"state": "ready", "stems": ["vocals", "instruments"]}
        (run,) = engine.runs
        # A mono 22.05 kHz MP3 reaches the engine as a stereo WAV at the model's rate, and is gone afterwards.
        assert (run["model"], run["rate"], run["channels"]) == ("sep", 44100, 2) and not run["path"].exists()
        for name, level in (("vocals", LEVELS["vocals"]), ("instruments", 6000)):
            part = client.get(f"/v1/jobs/{job_id}/stems/{name}")
            assert part.status_code == 200 and part.headers["content-type"] == "audio/flac", part.text
            samples = decoded(part.content)
            assert len(samples) == run["frames"] * 2 and set(samples) == {level}
            assert client.get(f"/v1/jobs/{job_id}/stems/{name}").status_code == 404
        assert leftovers(tmp_path) == []


@pytest.mark.parametrize("case", ["engine_down", "short_memory", "too_long", "too_large", "not_audio", "unknown_model"])
def test_a_submit_that_cannot_run_is_refused_in_plain_words_and_keeps_nothing(tmp_path, case):
    audio, model, extra, limits = level_wav(500, 44100 * 2), "two-parts", {}, {}
    status, words = {"engine_down": (503, "is not running"), "short_memory": (503, "short of memory"),
                     "too_long": (413, "too long"), "too_large": (413, "too large"),
                     "not_audio": (400, "could not be read as audio"), "unknown_model": (400, "Unknown model")}[case]
    if case == "short_memory":
        extra = {"free_memory": {"command": [sys.executable, "-c", "print(100)"], "min_mb": 2000}}
    if case == "too_long":
        limits = {"max_seconds": 1}
    if case == "too_large":
        limits = {"max_upload_mb": 0.1}
    if case == "not_audio":
        audio = b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n/etc/hostname\n"
    if case == "unknown_model":
        model = "nope"
    with FakeSeparator() as engine, socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # bound and never listening: a connection to it is refused
        url = f"http://127.0.0.1:{closed.getsockname()[1]}" if case == "engine_down" else engine.url
        with running(tmp_path, url, limits=limits, **extra) as client:
            refused = submit(client, audio, model)
            assert refused.status_code == status and words in refused.json()["error"]["message"], refused.text
            assert engine.runs == [] and leftovers(tmp_path) == []


@pytest.mark.parametrize("phase", ["health", "answer", "error"])
def test_trickling_engine_cannot_hold_the_only_place_in_the_queue(tmp_path, phase):
    limits = {"max_queued": 0, "engine_timeout_s": 0.35}
    with FakeSeparator() as engine, running(tmp_path, engine.url, limits=limits) as client:
        engine.trickle_path = "/health" if phase == "health" else "/v1/tasks/run"
        if phase == "error":
            engine.refuse = (503, {"error": {"type": "insufficient_memory"}})
        audio = level_wav(500, 4410)
        started = time.monotonic()
        response = submit(client, audio)
        if phase == "health":
            assert response.status_code == 503
        else:
            result = wait(client, response.json()["job"]["id"])
            assert result["state"] == "failed" and "stopped answering" in result["error"]["message"]
        assert time.monotonic() - started < 1.3
        engine.trickle_path, engine.refuse = "", None
        assert wait(client, submit(client, audio).json()["job"]["id"])["state"] == "ready"


def test_one_separation_runs_at_a_time_the_queue_is_bounded_and_a_cancel_keeps_nothing(tmp_path):
    audio = level_wav(500, 4410)
    with FakeSeparator() as engine, running(tmp_path, engine.url, limits={"max_queued": 1}) as client:
        engine.hold.clear()
        first = submit(client, audio).json()["job"]["id"]
        wait(client, first, ("working",))
        second = submit(client, audio).json()["job"]["id"]
        assert client.get(f"/v1/jobs/{second}").json()["state"] == "queued"
        full = submit(client, audio)
        assert full.status_code == 429 and "queue is full" in full.json()["error"]["message"], full.text
        assert client.delete(f"/v1/jobs/{second}").status_code == 200
        assert client.delete(f"/v1/jobs/{first}").status_code == 200
        engine.hold.set()
        third = submit(client, audio).json()["job"]["id"]
        assert wait(client, third)["state"] == "ready"
        # The queued job never reached the engine; the running one finished there and its parts were dropped.
        assert len(engine.runs) == 2 and client.get(f"/v1/jobs/{first}").status_code == 404
        assert all(third in name for name in leftovers(tmp_path)), leftovers(tmp_path)


def test_files_that_cannot_be_removed_do_not_stop_the_next_separation(tmp_path):
    audio = level_wav(500, 4410)
    with FakeSeparator() as engine, running(tmp_path, engine.url) as client:
        engine.hold.clear()
        first = submit(client, audio).json()["job"]["id"]
        wait(client, first, ("working",))
        (next((tmp_path / "work").rglob("input.wav")).parent / "a folder").mkdir()  # removing it as a file fails
        engine.hold.set()
        assert wait(client, first)["state"] == "ready"
        assert wait(client, submit(client, audio).json()["job"]["id"])["state"] == "ready"


@pytest.mark.parametrize("case", ["memory", "answer_too_big"])
def test_a_run_the_engine_cannot_finish_fails_without_the_engines_words(tmp_path, case):
    limits = {"max_part_mb": 0.1} if case == "answer_too_big" else {}
    with FakeSeparator() as engine, running(tmp_path, engine.url, limits=limits) as client:
        if case == "memory":
            engine.refuse = (503, {"error": {"type": "insufficient_memory", "message": "private detail /srv/x"}})
        job_id = submit(client, level_wav(500, 44100 * 2)).json()["job"]["id"]
        body = wait(client, job_id)
        words = "short of memory" if case == "memory" else "larger than"
        assert body["state"] == "failed" and body["stems"] == [] and words in body["error"]["message"], body
        assert "private detail" not in json.dumps(body) and leftovers(tmp_path) == []


@pytest.mark.parametrize("model", ["two-parts", "four-parts"])
@pytest.mark.parametrize(("song", "state"), [(sum(LEVELS.values()), "ready"), (sum(LEVELS.values()) + 4000, "failed"), (0, "ready")],
                         ids=["whole", "a part is missing", "silent song"])
def test_parts_that_do_not_add_up_to_the_song_fail_the_run_when_the_model_says_they_must(tmp_path, model, song, state):
    rows = [{"id": name, "upstream_id": "sep", "sample_rate": 44100, "parts": parts, "adds_up_db": 20}
            for name, parts in (("two-parts", TWO), ("four-parts", FOUR))]
    levels = None if song else dict.fromkeys(LEVELS, 0)
    with FakeSeparator(levels) as engine, running(tmp_path, engine.url, models=rows) as client:
        body = wait(client, submit(client, level_wav(song, 44100), model).json()["job"]["id"])
        assert body["state"] == state, body
        if state == "failed":
            assert body["stems"] == [] and "do not add up" in body["error"]["message"] and leftovers(tmp_path) == []


def test_parts_nobody_fetches_are_deleted_when_they_expire(tmp_path):
    with FakeSeparator() as engine, running(tmp_path, engine.url, limits={"keep_s": 1}) as client:
        job_id = submit(client, level_wav(500, 4410)).json()["job"]["id"]
        wait(client, job_id)
        assert leftovers(tmp_path)
        for _ in range(100):
            if client.get(f"/v1/jobs/{job_id}").status_code == 404:
                break
            time.sleep(0.1)
        assert client.get(f"/v1/jobs/{job_id}").status_code == 404 and leftovers(tmp_path) == []


def test_a_start_removes_the_songs_a_killed_server_left_and_nothing_else(tmp_path):
    abandoned, foreign = tmp_path / "work" / "separate-dead", tmp_path / "work" / "separate-mine"
    for folder in (abandoned, foreign):
        folder.mkdir(parents=True)
        (folder / "input.wav").write_bytes(b"song")
    (abandoned / "in-use").touch()
    with FakeSeparator() as engine, running(tmp_path, engine.url) as first:
        assert not abandoned.exists() and foreign.exists()
        job_id = submit(first, level_wav(500, 4410)).json()["job"]["id"]
        wait(first, job_id)
        with running(tmp_path, engine.url):  # a second server beside the first
            assert first.get(f"/v1/jobs/{job_id}").status_code == 200
            assert any("flac" in name for name in leftovers(tmp_path))
