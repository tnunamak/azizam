"""A film with cuts (``engines/long_video_shots.py``) for real, over a stand-in gateway that edits tiny real pictures
and makes tiny real clips from them. The recipe here is the shipped one's shape at a test size: five planned shots
for a film of 3.75 seconds, two of them spare."""
from __future__ import annotations

import copy
import email.parser
import email.policy
import json
import shutil
import subprocess
import threading
import time
from array import array
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from engines import long_video_checks as checks
from engines import long_video_server as service
from engines import long_video_shots as shots
from tests.support.fake_upstream.clip_gateway import ClipGateway, make_clip

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="the service joins and measures with ffmpeg")

FPS, FRAMES = 24, 33  # one shot: 1.375 seconds kept
FILM = {
    "id": "film", "name": "A film with cuts", "kind": "shots", "offered": False, "sound": "none",
    "seconds": {"min": 2.5, "default": 3.75, "max": 5}, "sizes": [[128, 96]],
    "shots": {"model": "vision",
              "ask": "{count} shots for {seconds} seconds, about {total} in all, {low} to {high} each. Wish: {wish} Answer: {\"shots\": []}",
              "ask_again": "That could not be used: {problem}. Answer again.",
              "edit_prompt": "Edit: {framing}. {picture}", "clip_prompt": "{framing}. {move} Audio: a quiet bed.",
              "target_seconds": 1.25, "extra_shots": 2, "min_shots": 3, "max_shots": 6, "shot_seconds": [1, 1.5],
              "picture": {"workflow": "image.edit.test", "picture_input": "source_image", "inputs": {"steps": 2}},
              "picture_min_spread": 4, "stop_after_pictures": False},
    "clip": {"workflow": "video.generate.test", "fps": FPS, "frames": [25, FRAMES], "frames_field": "length",
             "picture_inputs": ["image"], "inputs": {"steps": 2}},
    "checks": [{"measure": "start_distance", "max": 9, "hard": True, "says": "it does not start on the picture"},
               {"measure": "movement", "min": 1.2, "hard": True, "says": "nothing moves"},
               {"measure": "largest_step", "max": 20, "says": "it jumps"}],
    "bad_clip": {"tries": 2, "then": "best"},
    "join": {"skip_frames": 0, "shared_frames": 0, "fade_frames": 2, "even_sound_db": 6,
             "encode": ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-pix_fmt", "yuv420p",
                        "-c:a", "aac"]}}
SHOTS = {"shots": [{"seconds": 1.25, "framing": f"framing {number}", "picture": f"the subject in place {number}",
                    "move": f"the subject moves in shot {number}."} for number in range(1, 6)]}


class ShotGateway(ClipGateway):
    """The clip gateway, and picture edits besides: an edit is the master picture with its colours turned, so each
    shot's picture is its own and a clip made from it starts on it. ``script`` kinds for an edit: blank, and the
    clip gateway's failed, down, late, slow and refused."""

    def __init__(self) -> None:
        super().__init__()
        self.answers: list[str] = []  # shot lists to answer with, in order; then the usual words
        self.words = json.dumps(SHOTS)

    def route(self, http, method, path, body) -> None:
        if path == "/v1/chat/completions" and self.answers:
            self.asked.append(json.loads(body))
            http.answer(200, {"choices": [{"message": {"content": self.answers.pop(0)}}]})
            return
        super().route(http, method, path, body)

    def run(self, http, workflow: str, body: bytes) -> None:
        parsed = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + http.headers["content-type"].encode() + b"\r\n\r\n" + body)
        order = {"workflow": workflow}
        for part in parsed.iter_parts():
            data = part.get_payload(decode=True)
            order[part.get_param("name", header="content-disposition")] = data if part.get_filename() else data.decode()
        once = http.headers["idempotency-key"]
        said = repr(sorted(order.items()))
        if once in self.keys:
            job_id, before = self.keys[once]
            http.answer(202 if before == said else 409, self.document(self.jobs[job_id]))
            return
        number = len(self.orders)
        kind = self.script.get(number, self.default)
        self.orders.append(order)
        if kind == "refused":
            http.answer(422, {"error": {"message": "private detail"}})
            return
        job = {"id": f"job-{number}", "status": "queued", "kind": kind, "bytes": b""}
        folder = Path(self.folder.name)
        if workflow.startswith("image.edit"):
            picture = folder / f"{number}.png"
            if kind == "blank":
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=white:s=128x96",
                                "-frames:v", "1", str(picture)], check=True)
            elif kind in ("good", "slow"):
                source = folder / f"{number}-source.png"
                source.write_bytes(order["source_image"])
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-vf", f"hue=h={50 * (number + 1)}",
                                "-frames:v", "1", str(picture)], check=True)
            if picture.is_file():
                job["bytes"] = picture.read_bytes()
        elif kind in ("good", "frozen", "elsewhere", "cut", "mute", "short"):
            picture, clip = folder / f"{number}.png", folder / f"{number}.mp4"
            picture.write_bytes(order["image"])
            make_clip(picture, clip, int(order["length"]) - (4 if kind == "short" else 0),
                      int(order["width"]), int(order["height"]), "good" if kind == "short" else kind)
            job["bytes"] = clip.read_bytes()
        self.jobs[job["id"]] = job
        self.keys[once] = (job["id"], said)
        http.answer(202, self.document(job))


@pytest.fixture(scope="module")
def picture(tmp_path_factory):
    path = tmp_path_factory.mktemp("picture") / "picture.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=400x320", "-frames:v", "1", str(path)],
                   check=True)
    return path.read_bytes()


@contextmanager
def running(tmp_path, gateway, recipe=FILM):
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "key").write_text("test-key\n")
    (tmp_path / "recipes.json").write_text(json.dumps({"recipes": [recipe]}))
    (tmp_path / "config.json").write_text(json.dumps({
        "port": 0, "gateway_url": gateway.url, "key_file": str(tmp_path / "key"), "work_dir": str(tmp_path / "work"),
        "recipes": str(tmp_path / "recipes.json"), "offer": [recipe["id"]], "poll_s": 0.02}))
    server = service.make_server(service.load_config(tmp_path / "config.json"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}", timeout=30) as client:
            yield client
    finally:
        server.close()


def submit(client, picture, **fields):
    return client.post("/v1/videos", files={"image": ("p.png", picture, "image/png")},
                       data={"model": "film", **{key: str(value) for key, value in fields.items()}})


def until(what, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := what():
            return found
        time.sleep(0.02)
    raise AssertionError("it never happened")


def wait(client, job_id):
    return until(lambda: (body := client.get(f"/v1/jobs/{job_id}").json())["state"] in ("ready", "failed") and body)


def job_of(response) -> str:
    assert response.status_code == 200, response.text
    return response.json()["job"]["id"]


def edits(gateway):
    return [order for order in gateway.orders if order["workflow"].startswith("image.edit")]


def clips(gateway):
    return [order for order in gateway.orders if order["workflow"].startswith("video.generate")]


def test_one_picture_and_a_sentence_become_a_film_of_shots_with_hard_cuts(tmp_path, picture):
    with ShotGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.answers = ["not a shot list", json.dumps(SHOTS)]  # a broken list is asked for once more
        gateway.script = {8: "mute"}  # the last clip comes without a sound: silence there, and the film goes on
        job_id = job_of(submit(client, picture, prompt="she walks through the house", seed=7))
        body = wait(client, job_id)
        assert body["state"] == "ready" and body["files"] == ["video"], body
        assert len(gateway.asked) == 2 and "could not be used" in json.dumps(gateway.asked[1])
        assert "she walks through the house" in json.dumps(gateway.asked[0])
        report = body["report"]
        assert (report["parts"], report["ready"], report["dropped_parts"]) == (5, 5, [])
        assert report["pictures"] == ["start.png"] + [f"shot-{number:03}-picture.png" for number in range(1, 5)]
        assert report["ordered_seconds"] == 3.75 and report["length_seconds"] == round(5 * FRAMES / FPS, 2)
        folder = tmp_path / "work" / "jobs" / job_id
        assert json.loads((folder / "report.json").read_text())["pictures"] == report["pictures"]
        # The first shot is the master itself; every later picture is edited from the master, never from an edit.
        assert len(edits(gateway)) == 4
        master = edits(gateway)[0]["source_image"]
        assert all(order["source_image"] == master for order in edits(gateway))
        assert [order["prompt"] for order in edits(gateway)] == [
            f"Edit: framing {number}. the subject in place {number}" for number in range(2, 6)]
        assert clips(gateway)[0]["image"] == master
        assert all(order["image"] != master for order in clips(gateway)[1:])
        assert len({order["image"] for order in clips(gateway)}) == 5
        assert all(order["length"] == str(FRAMES) and "frames" not in order for order in clips(gateway))
        assert [order["prompt"] for order in clips(gateway)] == [
            f"framing {number}. the subject moves in shot {number}. Audio: a quiet bed." for number in range(1, 6)]
        # Nothing filled the person's Library: every picture and clip asset was deleted as it was kept here.
        assert gateway.deleted == [f"vid_job-{number}" for number in range(9)]
        answer = client.get(f"/v1/jobs/{job_id}/files/video")
        assert answer.status_code == 200
        film = tmp_path / "film.mp4"
        film.write_bytes(answer.content)
        frames = checks.small_frames("ffmpeg", film, 96, 72)
        assert len(frames) == 5 * FRAMES  # hard cuts: no frame shared, none lost, none doubled
        sound = subprocess.run(["ffmpeg", "-v", "error", "-i", str(film), "-map", "0:a:0", "-ac", "1", "-ar", "8000",
                                "-f", "s16le", "pipe:1"], capture_output=True, check=True).stdout
        assert abs(len(array("h", sound)) / 8000 - 5 * FRAMES / FPS) < 0.06
        # The frame after the first cut is the second shot's picture, not a blend towards it.
        still = checks.small_frames("ffmpeg", folder / "shot-001-picture.png", 96, 72)[0]
        assert checks.distance(frames[FRAMES], still) < 9
        assert checks.distance(frames[FRAMES - 1], still) > 9


def test_a_shot_list_that_stays_broken_ends_the_job_in_plain_words(tmp_path, picture):
    with ShotGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.answers = [json.dumps({"shots": SHOTS["shots"][:2]}), "still not a list"]
        body = wait(client, job_of(submit(client, picture)))
        assert body["state"] == "failed" and "shot list" in body["error"]["message"], body
        assert len(gateway.asked) == 2 and not gateway.orders


def test_a_bad_picture_and_a_bad_clip_are_made_again_and_a_shot_that_stays_bad_is_left_out(tmp_path, picture):
    with ShotGateway() as gateway, running(tmp_path, gateway) as client:
        # Order 0: the second shot's first picture is blank. Orders 7 and 8: the third shot's clip never moves.
        gateway.script = {0: "blank", 7: "frozen", 8: "frozen"}
        body = wait(client, job_of(submit(client, picture, seed=3)))
        assert body["state"] == "ready", body
        report = body["report"]
        assert (report["parts"], report["ready"]) == (5, 4)
        assert report["dropped_parts"] == [{"part": 3, "reason": "its clip could not be made well enough"}]
        assert report["picture_tries"] == 5 and report["tries"] == 6
        assert report["length_seconds"] == 4 * FRAMES / FPS  # still past the 3.75 seconds ordered
        assert edits(gateway)[0]["seed"] != edits(gateway)[1]["seed"]  # the blank picture was made again, another seed
        assert all(order["source_image"] == edits(gateway)[0]["source_image"] for order in edits(gateway))


def test_the_recipe_can_stop_after_the_pictures_for_a_person_to_look_at(tmp_path, picture):
    recipe = copy.deepcopy(FILM)
    recipe["shots"]["stop_after_pictures"] = True
    with ShotGateway() as gateway, running(tmp_path, gateway, recipe) as client:
        job_id = job_of(submit(client, picture))
        body = wait(client, job_id)
        assert body["state"] == "failed" and "pictures" in body["error"]["message"], body
        assert len(edits(gateway)) == 4 and not clips(gateway)  # the long part never ran
        assert len(body["report"]["pictures"]) == 5
        folder = tmp_path / "work" / "jobs" / job_id
        assert all((folder / name).is_file() for name in body["report"]["pictures"])
        assert json.loads((folder / "report.json").read_text())["pictures"] == body["report"]["pictures"]


def test_a_shot_the_length_does_not_need_is_made_only_when_another_one_fails(tmp_path, picture, subtests):
    """1 January 2027: the first film came out at 76 seconds for 60 ordered, with two shots of the same view in a row."""
    recipe = copy.deepcopy(FILM)
    recipe["shots"]["spares_last"] = True
    for says, script, not_needed, orders in [("all good", {}, 2, 3), ("one fails", {4: "frozen", 5: "frozen"}, 1, 5)]:
        with subtests.test(says), ShotGateway() as gateway, running(tmp_path / says, gateway, recipe) as client:
            gateway.script = script
            body = wait(client, job_of(submit(client, picture)))
            assert body["state"] == "ready", body
            report = body["report"]
            assert (report["ready"], len(clips(gateway)), report["length_seconds"]) == (3, orders, round(3 * FRAMES / FPS, 2))
            assert sum(shot["not_needed"] for shot in report["shots"]) == not_needed
            assert not report["shots"][0]["not_needed"]


def test_too_few_good_shots_fail_in_plain_words_and_the_same_request_goes_on(tmp_path, picture):
    with ShotGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.script = dict.fromkeys(range(4, 10), "frozen")  # the first three shots never move, either try
        first = job_of(submit(client, picture, prompt="again"))
        body = wait(client, first)
        assert body["state"] == "failed" and "too short" in body["error"]["message"], body
        assert len(gateway.orders) == 10  # four pictures and six clips; the last two shots were never ordered
        gateway.script = {}
        body = wait(client, job_of(submit(client, picture, prompt="again")))
        assert body["state"] == "ready" and body["report"]["ready"] == 5, body
        assert len(edits(gateway)) == 4  # the good pictures were kept, not edited again
        assert len(clips(gateway)) == 11  # six bad clips, then the five shots once each


def test_a_restart_goes_on_where_the_work_stopped_and_makes_nothing_twice(tmp_path, picture):
    with ShotGateway() as gateway:
        gateway.script = {4: "slow"}  # the first clip is still being made when the service stops
        with running(tmp_path, gateway) as client:
            job_id = job_of(submit(client, picture))
            until(lambda: len(gateway.orders) == 5)
        gateway.canceled.clear()
        gateway.script = {}
        with running(tmp_path, gateway) as client:
            body = wait(client, job_id)
            assert body["state"] == "ready", body
        assert len(edits(gateway)) == 4  # no picture was edited twice
        assert len({order["prompt"] for order in clips(gateway)}) == 5


def test_a_cancel_stops_the_picture_at_the_gateway_and_drops_the_work(tmp_path, picture):
    with ShotGateway() as gateway, running(tmp_path, gateway) as client:
        gateway.default = "slow"
        job_id = job_of(submit(client, picture))
        until(lambda: gateway.orders)
        assert client.delete(f"/v1/jobs/{job_id}").status_code == 200
        until(lambda: gateway.canceled == ["job-0"])
        until(lambda: not list((tmp_path / "work" / "jobs").iterdir()))
        assert client.get(f"/v1/jobs/{job_id}").status_code == 404


def test_the_shipped_film_recipe_loads_and_a_bad_one_is_refused(tmp_path, subtests):
    recipes = service.load_recipes(service.RECIPES)
    film = recipes["film-with-cuts"]
    assert film["kind"] == "shots" and film.get("offered", True)
    assert film["shots"]["stop_after_pictures"] is False
    assert not any(rule["measure"].startswith("end_") for rule in film["checks"])

    def load(recipe):
        (tmp_path / "recipes.json").write_text(json.dumps({"recipes": [recipe]}))
        return service.load_recipes(tmp_path / "recipes.json")

    refused = []
    recipe = copy.deepcopy(FILM)
    recipe["checks"].append({"measure": "end_distance", "max": 9, "says": "it does not come back"})
    refused.append((recipe, "compares the end"))
    recipe = copy.deepcopy(FILM)
    recipe["join"]["shared_frames"] = 1
    refused.append((recipe, "hard"))
    recipe = copy.deepcopy(FILM)
    recipe["shots"]["stop_after_pictures"] = "yes"
    refused.append((recipe, "stop_after_pictures"))
    recipe = copy.deepcopy(FILM)
    recipe["shots"]["picture"]["workflow"] = ""
    refused.append((recipe, "shots.picture"))
    recipe = copy.deepcopy(FILM)
    recipe["shots"]["shot_seconds"] = [1, 9]
    refused.append((recipe, "shot_seconds"))
    recipe = copy.deepcopy(FILM)
    recipe["kind"] = "montage"
    refused.append((recipe, "kind is loop or shots"))
    for recipe, says in refused:
        with subtests.test(says=says), pytest.raises(ValueError, match=says):
            load(recipe)


@pytest.mark.parametrize("ordered,lengths", [(40, [6, 7, 6, 7, 7, 7, 7, 6]), (62, [7] * 6 + [6] + [7] * 4), (62, [5] * 11), (40, [2, 30] * 4)])
def test_shots_that_are_together_too_short_are_made_longer_and_not_refused(ordered, lengths):
    """1 January 2027: a film was given up because the model's lengths did not add up; the first two lists are its own."""
    recipe = service.load_recipes(service.RECIPES)["film-with-cuts"]
    planned = shots.planned_shots(recipe, ordered)
    assert planned == len(lengths)
    answer = json.dumps({"shots": [{"seconds": seconds, "framing": "a", "picture": "b", "move": "c"} for seconds in lengths]})
    made = shots.read_shot_list(answer, recipe, planned, ordered * FPS)
    needed = sum(sorted(shot["kept"] for shot in made)[:planned - recipe["shots"]["extra_shots"]])
    assert ordered * FPS <= needed < ordered * FPS + 25  # enough, and at most one step more than that
    assert {shot["frames"] for shot in made} <= set(recipe["clip"]["frames"])
