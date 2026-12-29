"""The long video service (``engines/long_video_server.py``) for real, over a stand-in gateway that makes tiny real clips."""
from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import threading
import time
import wave
from array import array
from contextlib import contextmanager
from itertools import product
from pathlib import Path

import httpx
import pytest

from engines import long_video_checks as checks
from engines import long_video_server as service
from tests.support.fake_upstream.clip_gateway import WORDS, ClipGateway, make_clip

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="the service joins and measures with ffmpeg")

FRAMES, SHARED, FPS = 25, 3, 24
PULSE = 960  # samples at 48 kHz: 20 ms
STILL = {
    "id": "loop", "name": "A loop", "sound": "none", "seconds": {"default": 2.5, "max": 8}, "sizes": [[128, 96], [96, 128]],
    "words": {"model": "vision", "ask": "{count} moves. {wish} {\"scene\"}", "no_wish": "no wish", "scene": "A fixed camera.",
              "moves": ["It breathes.", "It rests."], "prompt": "{scene} | {move}"},
    "clip": {"workflow": "video.generate.test", "fps": FPS, "frames": [FRAMES], "picture_inputs": ["image", "last_frame"],
             "inputs": {"steps": 2}},
    "checks": [{"measure": "end_distance", "max": 6, "hard": True, "says": "it does not come back"},
               {"measure": "farthest", "min": 5.0, "says": "nothing moves"},
               {"measure": "largest_step", "max": 20, "says": "it jumps"}],
    "bad_clip": {"tries": 2, "then": "reuse"},
    "join": {"shared_frames": SHARED, "even_sound_db": 6,
             "encode": ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-pix_fmt", "yuv420p", "-c:a", "aac"]}}
SUNG = {**STILL, "id": "sung", "name": "To a sound", "sound": "required", "seconds": {"default": 2, "max": 8},
        "clip": {**STILL["clip"], "frames": [17, 25, 33], "sound_input": "audio"},
        "words": {**STILL["words"], "prompt": "{scene}{said} | {move}", "hears": "ears", "said": " Words: {words}"},
        "checks": STILL["checks"][:1], "bad_clip": {"tries": 2, "then": "best"}}


@pytest.fixture(scope="module")
def picture(tmp_path_factory):
    path = tmp_path_factory.mktemp("picture") / "picture.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=400x320", "-frames:v", "1", str(path)], check=True)
    return path.read_bytes()


@contextmanager
def running(tmp_path, gateway, *recipes, limits=None):
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "key").write_text("test-key\n")
    (tmp_path / "recipes.json").write_text(json.dumps({"recipes": recipes or [STILL, SUNG]}))
    (tmp_path / "config.json").write_text(json.dumps({
        "port": 0, "gateway_url": gateway.url, "key_file": str(tmp_path / "key"), "work_dir": str(tmp_path / "work"),
        "recipes": str(tmp_path / "recipes.json"), "limits": limits or {}, "poll_s": 0.02}))
    server = service.make_server(service.load_config(tmp_path / "config.json"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}", timeout=30) as client:
            yield client
    finally:
        server.close()


def submit(client, picture, model="loop", sound=None, **fields):
    files = {"image": ("p.png", picture, "image/png"), **({"sound": ("s.wav", sound, "audio/wav")} if sound else {})}
    return client.post("/v1/videos", files=files, data={"model": model, **{key: str(value) for key, value in fields.items()}})


def job_of(response) -> str:
    assert response.status_code == 200, response.text
    return response.json()["job"]["id"]


def until(what, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := what():
            return found
        time.sleep(0.02)
    raise AssertionError("it never happened")


def wait(client, job_id):
    return until(lambda: (body := client.get(f"/v1/jobs/{job_id}").json())["state"] in ("ready", "failed") and body)


def film(client, job_id, tmp_path) -> Path:
    answer = client.get(f"/v1/jobs/{job_id}/files/video")
    assert answer.status_code == 200 and answer.headers["content-type"] == "video/mp4", answer.text
    path = tmp_path / "film.mp4"
    path.write_bytes(answer.content)
    return path


def samples(path, rate=8000) -> array:
    done = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(rate), "-f", "s16le", "pipe:1"],
                          capture_output=True, check=True)
    return array("h", done.stdout)


def beeps(tones, *, beep=0.8, gap=0.3, rate=8000) -> bytes:
    """A WAV of one beep per tone with silence between them."""
    data = b"".join(b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * tone * i / rate))) for i in range(int(beep * rate)))
                    + b"\0\0" * int(gap * rate) for tone in tones)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


def test_one_picture_becomes_one_video_of_the_asked_length_and_leaves_no_clips(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        assert [row["id"] for row in client.get("/v1/models").json()["data"]] == ["loop", "sung"]
        job_id = job_of(submit(client, picture, seconds=2.5, prompt="a calm evening", seed=7))
        body = wait(client, job_id)
        assert body["state"] == "ready" and body["files"] == ["video"], body
        assert body["report"] == {"parts": 3, "ready": 3, "tries": 3, "repeated_parts": [], "parts_with_faults": []}
        path = film(client, job_id, tmp_path)
        tags = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(path)],
                                         capture_output=True, check=True).stdout)["format"]["tags"]
        assert tags["comment"] == service.MACHINE_MADE
        joined = 3 * FRAMES - 2 * SHARED
        assert joined / FPS >= 2.5
        frames = checks.small_frames("ffmpeg", path, 96, 72)
        assert len(frames) == joined  # not one frame lost or doubled at a join
        assert abs(len(samples(path)) / 8000 - joined / FPS) < 0.06
        for order in gateway.orders:
            assert order["workflow"] == "video.generate.test" and order["image"] == order["last_frame"]
            assert (order["frames"], order["width"], order["height"], order["steps"]) == (str(FRAMES), "128", "96", "2")
        assert [order["prompt"] for order in gateway.orders] == [
            f"{WORDS['scene']} | {move}" for move in (WORDS["moves"] * 2)[:3]]
        assert len({order["seed"] for order in gateway.orders}) == 3
        # The model that writes the words saw the picture and the wish, and the clips did not fill the person's Library.
        asked = json.dumps(gateway.asked[0])
        assert "a calm evening" in asked and "3 moves" in asked and "data:image/png;base64," in asked
        assert gateway.deleted == ["vid_job-0", "vid_job-1", "vid_job-2"]
        assert not list((tmp_path / "work").rglob("clip-*"))
        # Every join rests on the picture: the frames in the middle of a join are the picture itself.
        (tmp_path / "start.png").write_bytes(gateway.orders[0]["image"])
        still = checks.small_frames("ffmpeg", tmp_path / "start.png", 96, 72)[0]
        for join in (1, 2):
            assert checks.distance(frames[join * (FRAMES - SHARED) + 1], still) < 25  # in the middle of a clip it is about 40


def test_a_bad_clip_is_made_again_with_another_seed_and_only_that_clip(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.script = {1: "elsewhere", 3: "failed"}  # clip 2 leaves the picture; clip 3 fails at the gateway once
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready", body
        assert body["report"] == {"parts": 3, "ready": 3, "tries": 5, "repeated_parts": [], "parts_with_faults": []}
        prompts, seeds = ([order[name] for order in gateway.orders] for name in ("prompt", "seed"))
        assert prompts[1] != prompts[2] == prompts[0]  # the movement did not work: the new try asks for one that did
        assert prompts[3] != prompts[1] and len(set(seeds)) == 5


def test_a_clip_that_never_passes_is_replaced_by_a_good_one_of_the_same_loop(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.script = {1: "elsewhere", 2: "elsewhere"}
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready" and body["report"]["repeated_parts"] == [2], body
        assert body["remark"] == "1 of 3 parts is repeated."
    # The place of the bad clip makes no difference: the first one waits for a good one that comes later.
    with ClipGateway() as gateway, running(tmp_path / "1", gateway) as client:
        gateway.script = {0: "elsewhere", 1: "elsewhere"}
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready" and body["report"]["repeated_parts"] == [1], body
    # No clip is good, and leaving the picture is a hard fault: the job ends after three places, not after all of them.
    with ClipGateway() as gateway, running(tmp_path / "2", gateway) as client:
        gateway.default = "elsewhere"
        body = wait(client, job_of(submit(client, picture, seconds=5)))
        assert body["state"] == "failed" and "Part 1 of 6" in body["error"]["message"], body
        assert len(gateway.orders) == service.HOPELESS * STILL["bad_clip"]["tries"]


def test_an_engine_that_is_down_is_waited_for_and_costs_no_try(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.script = dict.fromkeys(range(1, 8), "down")  # one good clip, then an outage longer than all tries of the rest
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready", body
        assert body["report"]["repeated_parts"] == [] and body["report"]["tries"] == 3, body
        assert len(gateway.orders) == 10


def test_an_engine_that_stays_down_fails_the_job_in_plain_words_and_the_same_request_goes_on(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway, limits={"patience_s": 0.5}) as client:
        gateway.default, gateway.script = "down", {0: "good"}
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "failed" and body["error"]["message"] == service.ENGINE_GONE, body
        gateway.default, before = "good", len(gateway.orders)
        assert wait(client, job_of(submit(client, picture)))["state"] == "ready"
        assert len(gateway.orders) == before + 2


def test_a_clip_the_engine_does_not_finish_in_time_costs_a_try(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.script = {1: "late"}
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready" and body["report"]["tries"] == 4, body
    with ClipGateway() as gateway, running(tmp_path / "always", gateway) as client:
        gateway.default, gateway.script = "late", {0: "good"}  # always too slow: every place has its two tries, and then it ends
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "failed" and "Only 1 of 3 parts" in body["error"]["message"], body
        assert len(gateway.orders) == 5


def test_a_video_of_mostly_the_same_clip_is_not_called_ready(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.default, gateway.script = "elsewhere", {0: "good"}
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "failed" and "Only 1 of 3 parts" in body["error"]["message"], body
        gateway.default = "good"
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready" and body["report"]["repeated_parts"] == [], body


def test_clips_with_only_soft_faults_still_give_a_video_and_the_report_tells_them(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.default = "frozen"
        gateway.script = {0: "elsewhere", 1: "elsewhere"}
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready" and body["report"]["repeated_parts"] == [1], body
        assert [row["part"] for row in body["report"]["parts_with_faults"]] == [2, 3], body


def test_a_part_keeps_its_own_faulty_try_once_enough_parts_are_repeats(tmp_path, picture):
    """One good clip of six used to fail the whole video, although every other part had a try that only stood still."""
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.default, gateway.script = "frozen", {0: "good"}
        job_id = job_of(submit(client, picture, seconds=5))
        body = wait(client, job_id)
        assert body["state"] == "ready" and body["report"]["repeated_parts"] == [5, 6], body  # a third of six
        assert [row["part"] for row in body["report"]["parts_with_faults"]] == [2, 3, 4], body
        said = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=comment", "-of", "csv=p=0",
                               str(film(client, job_id, tmp_path))], capture_output=True, text=True, check=True).stdout
        assert "These parts repeat another part: 5, 6." in said


def test_a_clip_of_the_wrong_length_is_made_again_and_a_silent_one_does_not_stop_the_join(tmp_path, picture, monkeypatch):
    monkeypatch.setattr(service, "JOIN_AT_ONCE", 2)  # and a long row of clips is joined in groups, to the same frame count
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.script = {0: "short", 2: "mute"}
        job_id = job_of(submit(client, picture))
        body = wait(client, job_id)
        assert body["state"] == "ready" and body["report"]["tries"] == 4, body
        path = film(client, job_id, tmp_path)
        joined = 3 * FRAMES - 2 * SHARED
        assert len(checks.small_frames("ffmpeg", path, 96, 72)) == joined
        heard = samples(path)
        assert abs(len(heard) / 8000 - joined / FPS) < 0.06
        middle, end = heard[len(heard) // 2 - 400:len(heard) // 2 + 400], heard[-2400:-800]
        assert max(map(abs, middle)) < 100 < max(map(abs, end))


def test_a_soft_fault_is_kept_as_the_best_try_and_told(tmp_path, picture):
    recipe = {**STILL, "bad_clip": {"tries": 2, "then": "best"}}
    with ClipGateway() as gateway, running(tmp_path, gateway, recipe) as client:
        gateway.script = {0: "frozen", 1: "frozen"}
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "ready", body
        assert body["report"]["parts_with_faults"] == [{"part": 1, "faults": ["nothing moves"]}]


def test_the_same_request_after_a_failure_goes_on_with_the_finished_clips(tmp_path, picture):
    recipe = {**STILL, "bad_clip": {"tries": 1, "then": "fail"}}
    with ClipGateway() as gateway, running(tmp_path, gateway, recipe) as client:
        gateway.script = {1: "elsewhere"}
        first = job_of(submit(client, picture, prompt="again"))
        assert wait(client, first)["state"] == "failed"
        second = job_of(submit(client, picture, prompt="again"))
        assert second != first
        body = wait(client, second)
        assert body["state"] == "ready", body
        assert len(gateway.orders) == 4  # 1 good, 1 bad, then only the bad one again and the one that was never ordered
        assert client.get(f"/v1/jobs/{first}").status_code == 404


def test_a_failed_job_stays_until_the_one_that_goes_on_is_written(tmp_path, picture, monkeypatch):
    recipe = {**STILL, "bad_clip": {"tries": 1, "then": "fail"}}
    with ClipGateway() as gateway, running(tmp_path, gateway, recipe) as client:
        gateway.script = {1: "elsewhere"}
        first = job_of(submit(client, picture))
        assert wait(client, first)["state"] == "failed"
        with monkeypatch.context() as full:
            full.setattr(service.Job, "save", lambda job: (_ for _ in ()).throw(OSError(28, "No space left on device")))
            refused = submit(client, picture)
            assert refused.status_code == 503 and "Try again later" in refused.json()["error"]["message"]
        assert client.get(f"/v1/jobs/{first}").json()["state"] == "failed"
        assert wait(client, job_of(submit(client, picture)))["state"] == "ready"
        assert len(gateway.orders) == 4  # the good clip was still there


def test_a_restart_goes_on_where_the_work_stopped_and_orders_nothing_twice(tmp_path, picture):
    with ClipGateway() as gateway:
        gateway.script = {1: "slow"}
        with running(tmp_path, gateway) as client:
            job_id = job_of(submit(client, picture))
            until(lambda: len(gateway.orders) == 2)
        gateway.canceled.clear()
        gateway.script = {}
        with running(tmp_path, gateway) as client:
            body = wait(client, job_id)
            assert body["state"] == "ready", body
            assert gateway.orders[0]["seed"] not in [order["seed"] for order in gateway.orders[1:]]


def test_a_ready_job_missing_its_video_fails_on_restart(tmp_path, picture):
    with ClipGateway() as gateway:
        with running(tmp_path, gateway) as client:
            job_id = job_of(submit(client, picture))
            assert wait(client, job_id)["state"] == "ready"
        folder = tmp_path / "work" / "jobs" / job_id
        (folder / "video.mp4").unlink()
        with running(tmp_path, gateway) as client:
            body = client.get(f"/v1/jobs/{job_id}").json()
            assert body["state"] == "failed"
            assert "finished video is missing" in body["error"]["message"]
            assert body["files"] == []
            assert json.loads((folder / "job.json").read_text())["state"] == "failed"


def test_a_cancel_stops_the_clip_at_the_gateway_and_drops_the_work(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.default = "slow"
        job_id = job_of(submit(client, picture))
        until(lambda: gateway.orders)
        assert client.delete(f"/v1/jobs/{job_id}").status_code == 200
        until(lambda: gateway.canceled == ["job-0"])
        until(lambda: not list((tmp_path / "work" / "jobs").iterdir()))
        assert client.get(f"/v1/jobs/{job_id}").status_code == 404


def test_a_canceled_job_does_not_start_again_when_the_service_stops_before_its_folder_is_gone(tmp_path, picture, monkeypatch):
    with ClipGateway() as gateway:
        gateway.default = "slow"
        # The service deletes the folder on its own thread, so the deletion stays off until the service has ended.
        with monkeypatch.context() as stopped, running(tmp_path, gateway) as client:
            job_id = job_of(submit(client, picture))
            until(lambda: gateway.orders)
            stopped.setattr(service.shutil, "rmtree", lambda *_, **__: None)
            assert client.delete(f"/v1/jobs/{job_id}").status_code == 200
            until(lambda: gateway.canceled)
        assert (tmp_path / "work" / "jobs" / job_id / "job.json").is_file()
        with running(tmp_path, gateway) as client:
            assert client.get(f"/v1/jobs/{job_id}").status_code == 404
        assert len(gateway.orders) == 1 and not list((tmp_path / "work" / "jobs").iterdir())


def test_a_job_nobody_asks_for_stops_its_clip_and_can_go_on_later(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway, limits={"unwatched_s": 0.5}) as client:
        gateway.default = "slow"
        job_id = job_of(submit(client, picture))
        until(lambda: gateway.canceled == ["job-0"])
        body = until(lambda: (found := client.get(f"/v1/jobs/{job_id}").json())["state"] == "failed" and found)
        assert body["error"]["message"] == service.UNWATCHED
        gateway.default = "good"
        assert wait(client, job_of(submit(client, picture)))["state"] == "ready"


def test_a_sound_nobody_can_listen_to_now_still_becomes_a_video(tmp_path, picture):
    asked = []
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        route = gateway.route
        gateway.route = lambda handler, method, path, body: (
            (asked.append(path), handler.answer(503, {}, Retry_After="1")) if path.endswith("/transcriptions") else route(handler, method, path, body))
        assert wait(client, job_of(submit(client, picture, "sung", beeps([300, 500]))))["state"] == "ready"
        assert gateway.orders and all("Words:" not in order["prompt"] for order in gateway.orders)
        assert len(asked) == len(gateway.orders)  # asked once for each clip, not again and again


def test_a_given_sound_is_cut_in_its_pauses_sent_piece_by_piece_and_kept_whole(tmp_path, picture):
    sound = beeps([300, 500, 700, 900])  # 4.4 s
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.heard = "la  la"
        job_id = job_of(submit(client, picture, "sung", sound))
        body = wait(client, job_id)
        assert body["state"] == "ready", body
        path = film(client, job_id, tmp_path)
        assert all(order["prompt"].startswith(f"{WORDS['scene']} Words: la la | ") for order in gateway.orders)
        lengths = [int(order["frames"]) for order in gateway.orders]
        assert set(lengths) <= {17, 25, 33} and sum(lengths) - SHARED * (len(lengths) - 1) >= 4.4 * FPS - 1
        start = 0
        whole = tmp_path / "whole.wav"
        whole.write_bytes(sound)
        given = samples(whole, 48000)  # 2000 samples to a frame, so that a cut never falls between two samples
        for order, length in zip(gateway.orders, lengths):
            piece = tmp_path / "piece.wav"
            piece.write_bytes(order["audio"])
            heard = samples(piece, 48000)
            assert abs(len(heard) / 48000 - length / FPS) < 0.01  # exactly as long as its clip
            at = start * 2000
            part = given[at:at + len(heard)]
            wrong = sum(abs(a - b) for a, b in zip(heard, part)) / max(1, len(part))
            assert wrong < 200, (start, wrong)  # and it is that very part of the sound
            start += length - SHARED
        # The finished video carries the sound that was given, not the one the clips came with.
        # It ends half a second after that sound, whether the clips came out longer or shorter.
        final, given = samples(path), samples(whole)
        assert len(checks.small_frames("ffmpeg", path, 96, 72)) == math.ceil(4.9 * FPS)
        loud = [sum(map(abs, final[i:i + 800])) / 800 > 500 for i in range(0, len(given) - 800, 800)]
        want = [sum(map(abs, given[i:i + 800])) / 800 > 500 for i in range(0, len(given) - 800, 800)]
        assert sum(a != b for a, b in zip(loud, want)) <= 4


# Samples of the given sound, and the frames of the finished video. Each is joined in one step (12 at once) and in groups (2).
HELD = [
    (138240, 82),  # 2.88 s ends just after frame 69: the clips are too short
    (138000, 81),  # 2.875 s ends exactly with frame 69: the clips are too short
    (96240, 61),   # 2.005 s ends just after frame 48: the clips are too long
    (96000, 60)]   # 2 s ends exactly with frame 48: the clips are too long


def joined_to(tmp_path, picture, monkeypatch, count, at_once):
    """The real join of three clips (69 frames) and an invented sound of ``count`` samples that is silent but for its last 20 ms."""
    monkeypatch.setattr(service, "JOIN_AT_ONCE", at_once)
    (tmp_path / "picture.png").write_bytes(picture)
    kinds = ("good", "good", "elsewhere")  # the last clip ends away from the picture, so that only its own last frame can be held
    for number, kind in enumerate(kinds):
        make_clip(tmp_path / "picture.png", tmp_path / f"clip-{number}.mp4", FRAMES, 128, 96, kind)
    (tmp_path / "request.json").write_text("{}")
    config = service.Config(port=0, gateway_url="http://unused", key="unused", work_dir=tmp_path, recipes={}, limits={})
    maker = service.Maker(config, service.Job("job", tmp_path, "sung"), SUNG, lambda: None)
    pulse = [int(16000 * math.sin(2 * math.pi * 1000 * i / 48000)) for i in range(PULSE)]
    with wave.open(str(tmp_path / "sound"), "wb") as sound:
        sound.setparams((1, 2, 48000, 0, "NONE", ""))
        sound.writeframes(struct.pack(f"<{count}h", *[0] * (count - PULSE), *pulse))
    maker._stereo(tmp_path / "sound", tmp_path / "sound.wav")
    return maker._join({"width": 128, "height": 96, "clips": [{"use": f"clip-{number}.mp4", "kept": FRAMES} for number in range(len(kinds))]})


def the_last_picture_holds_until_half_a_second_after_the_last_sample_case(tmp_path, picture, monkeypatch, count, expected, at_once):
    path = joined_to(tmp_path, picture, monkeypatch, count, at_once)
    frames, clips = checks.small_frames("ffmpeg", path, 96, 72), 3 * FRAMES - 2 * SHARED
    assert len(frames) == expected
    assert 0 <= expected / FPS - (count / 48000 + 0.5) < 1 / FPS
    if expected > clips:
        last = checks.small_frames("ffmpeg", tmp_path / "clip-2.mp4", 96, 72)[-1]
        away = checks.small_frames("ffmpeg", tmp_path / "picture.png", 96, 72)[0]
        assert checks.distance(last, away) > 10  # the fixture can tell the last frame from the picture
        assert max(checks.distance(frame, last) for frame in frames[clips - 1:]) < 3
    heard = samples(path, 48000)
    assert abs(len(heard) - expected * 48000 // FPS) <= 1024  # one AAC frame

    def level(start, end):
        return math.sqrt(sum(value * value for value in heard[start:end]) / (end - start))

    pulse = 16000 / math.sqrt(2)
    assert level(count - PULSE, count) > 0.7 * pulse  # all of the pulse is there
    assert level(count - PULSE // 4, count) > 0.5 * pulse  # up to its last 5 ms
    assert level(count + 2048, len(heard)) < 0.01 * pulse  # then silence; AAC smears a sound over at most two of its frames
    assert level(0, count - PULSE - 2048) < 0.01 * pulse


def test_the_last_picture_holds_until_half_a_second_after_the_last_sample(subtests, tmp_path, picture, monkeypatch):
    for at_once, (count, expected) in product((12, 2), HELD):
        with subtests.test(count=count, at_once=at_once):
            folder = tmp_path / f"{count}-{at_once}"
            folder.mkdir()
            with monkeypatch.context() as patch:
                the_last_picture_holds_until_half_a_second_after_the_last_sample_case(folder, picture, patch, count, expected, at_once)


def test_a_clip_whose_first_frames_are_never_right_can_lose_them(tmp_path, picture):
    recipe = {**STILL, "join": {**STILL["join"], "skip_frames": 4}}
    with ClipGateway() as gateway, running(tmp_path, gateway, recipe) as client:
        job_id = job_of(submit(client, picture, seconds=2))
        body = wait(client, job_id)
        assert body["state"] == "ready", body
        count = len(gateway.orders)
        assert len(checks.small_frames("ffmpeg", film(client, job_id, tmp_path), 96, 72)) == count * (FRAMES - 4) - (count - 1) * SHARED


def test_the_recipes_own_words_serve_when_no_model_can_see_the_picture(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.words = None
        gateway.as_list = True  # and the other form of a job's content is read as well
        assert wait(client, job_of(submit(client, picture, prompt="snow falls")))["state"] == "ready"
        assert [order["prompt"] for order in gateway.orders] == [
            "snow falls A fixed camera. | It breathes.", "snow falls A fixed camera. | It rests.", "snow falls A fixed camera. | It breathes."]


def test_a_restarting_gateway_is_waited_for_and_a_refusal_ends_the_job_in_plain_words(tmp_path, picture):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.busy = 4
        assert wait(client, job_of(submit(client, picture)))["state"] == "ready"
        gateway.default = "refused"
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "failed" and body["error"]["message"] == service.GATEWAY_REFUSED
        assert "private" not in json.dumps(body)


@pytest.mark.parametrize(("case", "status", "words"), [
    ("unknown", 400, "Unknown recipe"), ("no_picture", 400, "picture is missing"), ("sound_unused", 400, "takes no sound"),
    ("sound_missing", 400, "needs a sound"), ("too_long", 413, "1 to 8 seconds"), ("not_a_number", 400, "must be numbers"),
    ("bad_sound", 400, "sound could not be read"), ("too_large", 413, "too large")])
def test_a_request_that_cannot_work_is_refused_at_once_and_keeps_nothing(tmp_path, picture, case, status, words):
    limits = {"max_upload_mb": 0.0001} if case == "too_large" else None
    with ClipGateway() as gateway, running(tmp_path, gateway, limits=limits) as client:
        if case == "no_picture":
            answer = client.post("/v1/videos", files={"other": ("x", b"x")}, data={"model": "loop"})
        else:
            answer = submit(client, picture, **{
                "unknown": {"model": "nope"}, "sound_unused": {"sound": beeps([300])}, "sound_missing": {"model": "sung"},
                "too_long": {"seconds": 9}, "not_a_number": {"seconds": "long"}, "too_large": {},
                "bad_sound": {"model": "sung", "sound": b"not a sound"}}[case])
        assert answer.status_code == status and words in answer.json()["error"]["message"], answer.text
        until(lambda: not list((tmp_path / "work" / "jobs").iterdir()))
        assert not gateway.orders


def test_a_picture_that_cannot_be_read_fails_the_job_before_any_clip(tmp_path):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        body = wait(client, job_of(submit(client, b"not a picture")))
        assert body["state"] == "failed" and "could not be read" in body["error"]["message"] and not gateway.orders


def test_the_measures_tell_good_clips_from_bad_ones(tmp_path, picture):
    still = tmp_path / "still.png"
    (tmp_path / "raw.png").write_bytes(picture)
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "raw.png"), "-vf", "scale=128:96", str(still)], check=True)
    seen = {}
    for kind in ("good", "frozen", "elsewhere", "cut"):
        make_clip(still, tmp_path / f"{kind}.mp4", 25, 128, 96, kind)
        seen[kind] = checks.Clip(tmp_path / f"{kind}.mp4", still, 128, 96)
    assert {kind: len(clip.all_frames) for kind, clip in seen.items()} == dict.fromkeys(seen, 25)
    assert max(starts := {kind: checks.start_distance(clip) for kind, clip in seen.items()}.values()) < 5, starts
    assert checks.end_distance(seen["good"]) < 5 < 10 < checks.end_distance(seen["elsewhere"])
    assert checks.end_from_start(seen["good"]) < 4 < 10 < checks.end_from_start(seen["elsewhere"])
    assert checks.end_worst_place(seen["good"]) < 20 < 60 < checks.end_worst_place(seen["elsewhere"])
    assert len(checks.Clip(tmp_path / "good.mp4", still, 128, 96, skip=4).frames) == 21  # what the join drops does not count
    assert checks.farthest(seen["frozen"]) < 5 < checks.farthest(seen["good"])
    assert checks.largest_step(seen["good"]) < 10 < checks.largest_step(seen["cut"])
    assert checks.sharpness(seen["frozen"]) == pytest.approx(1, abs=0.15)
    assert -40 < checks.sound_mean_db(seen["good"]) < -10
    with pytest.raises(checks.Unreadable):
        checks.start_distance(checks.Clip(tmp_path / "raw.txt", still, 128, 96))


def counted_reads(monkeypatch, module) -> list[Path]:
    """Every file that the measures of ``module`` decode, in order: one entry is one run of ffmpeg."""
    read, real = [], module.small_frames

    def small_frames(ffmpeg, source, *args, **options):
        read.append(Path(source))
        return real(ffmpeg, source, *args, **options)

    monkeypatch.setattr(module, "small_frames", small_frames)
    return read


def still_of(picture, folder, look="") -> Path:
    """The picture as a job keeps it, at the canvas of the recipe; ``look`` is a filter that makes it another picture."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "raw.png").write_bytes(picture)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(folder / "raw.png"), "-vf", ",".join(filter(None, (look, "scale=128:96"))),
                    str(folder / "start.png")], check=True)
    return folder / "start.png"


def maker_in(folder) -> service.Maker:
    config = service.Config(port=0, gateway_url="http://127.0.0.1:9", key="unused", work_dir=folder, recipes={"loop": STILL},
                            limits=dict(service.LIMITS))
    return service.Maker(config, service.Job("job", folder, "loop"), STILL, lambda: None)


def test_one_job_reads_its_picture_once_for_all_its_clips_and_tries(tmp_path, picture, monkeypatch):
    """The still of a job was decoded again for every clip and every new try of one, although it never changes."""
    still, plan = still_of(picture, tmp_path / "job"), {"width": 128, "height": 96}
    for name, kind, frames in (("short", "good", FRAMES - 4), ("good", "good", FRAMES), ("elsewhere", "elsewhere", FRAMES),
                               ("again", "good", FRAMES)):
        make_clip(still, tmp_path / f"{name}.mp4", frames, 128, 96, kind)
    maker = maker_in(tmp_path / "job")
    read = counted_reads(monkeypatch, service.checks)  # the module the service measures with: it imports its sibling by path
    assert maker._faults(plan, {"frames": FRAMES}, tmp_path / "short.mp4")[0]["measure"] == "frames"
    assert read == [tmp_path / "short.mp4"]  # a take of the wrong length is still never held against the picture
    measured = {}
    for name in ("good", "elsewhere", "again"):
        clip = {"frames": FRAMES}
        measured[name] = ([fault["measure"] for fault in maker._faults(plan, clip, tmp_path / f"{name}.mp4")], clip["measured"])
    # Three takes of the right length: each one's own frames once, and the picture once for all of them (it was three times).
    assert read == [tmp_path / "short.mp4", tmp_path / "good.mp4", still, tmp_path / "elsewhere.mp4", tmp_path / "again.mp4"]
    assert measured["good"][0] == measured["again"][0] == [] and "end_distance" in measured["elsewhere"][0], measured
    # The same scores as a clip that reads the picture itself, for a good take and a visibly different one.
    for name in ("good", "elsewhere"):
        alone = service.checks.Clip(tmp_path / f"{name}.mp4", still, 128, 96)
        assert measured[name][1] == {rule["measure"]: service.checks.MEASURES[rule["measure"]](alone) for rule in STILL["checks"]}
        assert alone.picture == maker.pictures.small("ffmpeg", still, 96, 72)
    # The next make reads the picture again, also in the same folder: here it is another picture, and none of the first crosses.
    before = len(read)
    assert still_of(picture, tmp_path / "job", "hflip") == still
    again, clip = maker_in(tmp_path / "job"), {"frames": FRAMES}
    again._faults(plan, clip, tmp_path / "good.mp4")
    assert read[before:] == [tmp_path / "good.mp4", still]
    flipped = service.checks.end_distance(service.checks.Clip(tmp_path / "good.mp4", still, 128, 96))
    assert clip["measured"]["end_distance"] == flipped > 10 > measured["good"][1]["end_distance"]


def test_shared_pictures_are_read_once_for_each_size_and_a_picture_that_cannot_be_read_is_never_kept(tmp_path, picture,
                                                                                                    monkeypatch):
    still = still_of(picture, tmp_path)
    flipped = still_of(picture, tmp_path / "flipped", "hflip")
    make_clip(still, tmp_path / "wide.mp4", FRAMES, 128, 96)
    make_clip(still, tmp_path / "tall.mp4", FRAMES, 96, 128)
    read = counted_reads(monkeypatch, checks)
    shared = checks.Pictures()
    wide = [checks.Clip(tmp_path / "wide.mp4", still, 128, 96, pictures=shared) for _ in range(2)]
    tall = checks.Clip(tmp_path / "tall.mp4", still, 96, 128, pictures=shared)
    other = checks.Clip(tmp_path / "wide.mp4", flipped, 128, 96, pictures=shared)
    scores = [checks.end_distance(clip) for clip in (*wide, tall, other)]
    assert (read.count(still), read.count(flipped)) == (2, 1)  # 96 x 72 and 72 x 96 of the one picture, and the other picture
    assert wide[0].picture is wide[1].picture and tall.picture != wide[0].picture != other.picture
    # Clips without shared pictures read the picture themselves, every one of them, to the same scores.
    alone = [checks.Clip(tmp_path / "wide.mp4", still, 128, 96), checks.Clip(tmp_path / "wide.mp4", still, 128, 96),
             checks.Clip(tmp_path / "tall.mp4", still, 96, 128), checks.Clip(tmp_path / "wide.mp4", flipped, 128, 96)]
    assert [checks.end_distance(clip) for clip in alone] == scores
    assert (read.count(still), read.count(flipped)) == (5, 2)
    # A picture that ffmpeg refuses is refused again for the next clip: it never becomes a measure against nothing.
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not a picture")
    shared = checks.Pictures()
    for _ in range(2):
        with pytest.raises(checks.Unreadable):
            checks.end_distance(checks.Clip(tmp_path / "wide.mp4", broken, 128, 96, pictures=shared))
    assert read.count(broken) == 2


class Frames(checks.Clip):
    """A clip whose small frames are given, not read."""

    @property
    def all_frames(self):
        return [bytes(value for _ in range(96 * 72) for value in colour) for colour in self.path]


def test_a_frozen_clip_and_a_drift_of_colour_are_seen(subtests):
    limits = {rule["measure"]: rule for recipe in service.load_recipes(service.RECIPES).values() for rule in recipe["checks"]}
    for name, colours, moves, drifts in [
            ("frozen, and a little off the picture all the time", [(102, 102, 102)] * 9, False, False),
            ("redder and less blue, just as light", [(100 + 5 * i, 100, 100 - 5 * i) for i in range(5)], True, True),
            ("a small movement", [(100 + i % 4, 100, 100) for i in range(9)], True, False)]:
        with subtests.test(name):
            clip = Frames(colours, Path("unused"), 128, 96)
            assert (checks.movement(clip) >= min(1.0, limits["movement"]["min"])) == moves
            assert (checks.colour_drift(clip) > limits["colour_drift"]["max"]) == drifts


def test_something_that_comes_into_the_picture_is_seen_and_a_movement_in_the_middle_is_not():
    """The first film of a minute: a lock of hair that nobody asked for flew along the top of the picture and passed every check."""
    class Painted(checks.Clip):
        @property
        def all_frames(self):
            width, height = self._thumb
            def frame(place):
                return bytes(200 if place and place[0] <= x < place[1] and place[2] <= y < place[3] else 100
                             for y in range(height) for x in range(width) for _ in range(3))
            return [frame(None), frame(self.path), frame(None)]

    limit = next(rule["max"] for rule in service.load_recipes(service.RECIPES)["still-minute"]["checks"] if rule["measure"] == "from_outside")
    seen = {name: checks.from_outside(Painted(place, Path("unused"), 960, 512)) for name, place in {
        "top": (60, 80, 0, 20), "right": (80, 96, 20, 40), "middle": (30, 60, 10, 50), "bottom": (20, 60, 30, 52)}.items()}
    assert min(seen["top"], seen["right"]) > limit > max(seen["middle"], seen["bottom"]), seen


def test_a_model_that_shows_every_picture_darker_passes_and_one_that_gets_darker_does_not():
    """The first real film: all of every clip was 4 levels darker than its picture, and the limits took that for a fault."""
    class Darker(Frames):
        picture = bytes([107]) * 96 * 72 * 3

    rules = [rule for rule in service.load_recipes(service.RECIPES)["still-minute"]["checks"]
             if rule["measure"] in ("start_distance", "end_distance", "end_from_start", "light_drift", "farthest")]

    def faults(*light):
        clip = Darker([(value,) * 3 for value in light], Path("unused"), 128, 96)
        return {rule["measure"] for rule in rules if checks.MEASURES[rule["measure"]](clip) > rule["max"]}

    assert faults(100, 102, 101) == set()
    assert faults(107, 104, 101) == {"end_from_start", "light_drift"}  # near the picture all the time, but the join would show


def test_a_disk_that_is_full_ends_the_job_and_not_the_service(tmp_path, picture, monkeypatch):
    with ClipGateway() as gateway, running(tmp_path, gateway) as client:
        real = service.write_json
        full = threading.Event()

        def write(path, value):
            if full.is_set():
                raise OSError(28, "No space left on device")
            real(path, value)

        monkeypatch.setattr(service, "write_json", write)
        gateway.script = {0: "slow"}
        first = job_of(submit(client, picture))
        until(lambda: gateway.orders)
        full.set()
        gateway.jobs["job-0"]["status"] = "succeeded"
        gateway.jobs["job-0"]["bytes"] = b"no video"
        assert wait(client, first)["state"] == "failed"
        full.clear()
        assert wait(client, job_of(submit(client, picture, prompt="another")))["state"] == "ready"


def test_a_sound_is_cut_where_it_is_quietest_and_covered_to_its_end():
    curve = [100.0] * 50 + [0.0] * 10 + [100.0] * 50 + [0.0] * 10 + [100.0] * 30  # 3 s: quiet at 1.0-1.2 s and 2.2-2.4 s
    lengths = checks.cut_points(curve, [17, 27, 33, 41], fps=24, overlap=2)
    assert lengths[0] == 27  # its join lies at 1.08 s
    assert sum(lengths) - 2 * (len(lengths) - 1) >= 72
    assert checks.cut_points([1.0] * 10, [17, 25], fps=24, overlap=2) == [17]


def test_words_are_compared_by_what_was_said(subtests):
    for expected, heard, error in [
            ("Hello there, friend", "hello there friend", 0), ("one two three four", "one three four", 0.25), ("", "", 0),
            ("", "thank you", 2), ("It\u2019s late", "it's late", 0)]:
        with subtests.test(expected=expected, heard=heard):
            assert checks.word_error(expected, heard) == error


def test_a_recipe_that_could_not_run_is_refused_when_the_service_starts(tmp_path, subtests):
    for change, words in [
            ({"sound": "required"}, "sound_input"), ({"join": {"shared_frames": 0, "encode": []}}, "share at least one"),
            ({"checks": [{"measure": "beauty", "max": 1, "says": "ugly"}]}, "unknown measure"),
            ({"checks": [{"measure": "flash", "says": "it flashes"}]}, "no limit"),
            ({"bad_clip": {"tries": 1, "then": "pray"}}, "reuse, best or fail"),
            ({"sound": "required", "clip": SUNG["clip"]}, "cannot stand in")]:
        with subtests.test(words):
            (tmp_path / "recipes.json").write_text(json.dumps({"recipes": [{**STILL, **change}]}))
            with pytest.raises(ValueError, match=words):
                service.load_recipes(tmp_path / "recipes.json")
