"""One picture in, one long video out, through the generic declared media job: ``video.compose``.

The operation comes from the shipped description ``registry/protocols/video-compose.yml``; the engine is a synthetic one. No
product code names the operation, the service or a recipe. The shipped recipes are held against the shipped workflows here,
because a recipe that orders something a workflow refuses would fail an hour's work at its first clip.
"""
from __future__ import annotations

import email.parser
import email.policy
import json
import time
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

from engines import long_video_checks as checks
from engines import long_video_server as service
from gateway.engine_protocol import description
from tests.media_test_bytes import mp4_bytes
from tests.support.declared_file_engine import PNG, headers, submit
from tests.support.fake_upstream import fake_upstreams  # noqa: F401
from tests.support.stems_engine import app_and_key, wait
from tests.test_owner_engine_chain_smell import EmptyModelCatalog, SmellEngine, _add_engine, _write_headers, owner, smell_engine  # noqa: F401
from tests.test_signin_who_can_enter import gateway  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = ROOT / "registry" / "protocols" / "video-compose.yml"
ENGINE_ADDRESS = "127.0.0.1:18345"


class LongVideoEngine(SmellEngine):
    def __init__(self) -> None:
        super().__init__()
        self.state, self.submits, self.cancels, self.failure = "ready", [], [], "The shot list could not be written. Send it again."

    async def _reply(self, send, status, content, media_type="application/json"):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", media_type.encode()), (b"content-length", str(len(content)).encode())]})
        await send({"type": "http.response.body", "body": content})

    async def __call__(self, scope, receive, send):
        method, path = scope["method"], scope["path"]
        if (method, path) == ("POST", "/v1/videos"):
            body, more = b"", True
            while more:
                message = await receive()
                body, more = body + message.get("body", b""), message.get("more_body")
            parsed = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                b"Content-Type: " + dict(scope["headers"])[b"content-type"] + b"\r\n\r\n" + body)
            self.submits.append({part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                                 for part in parsed.iter_parts()})
            await self._reply(send, 200, b'{"job": {"id": "long-1"}}')
        elif (method, path) == ("GET", "/v1/models"):
            await self._reply(send, 200, b'{"object": "list", "data": [{"id": "still-minute", "object": "model"}]}')
        elif (method, path) == ("GET", "/v1/jobs/long-1"):
            await self._reply(send, 200, json.dumps({
                "state": self.state, "files": ["video"] if self.state == "ready" else [], "report": {"parts": 14},
                **({"remark": "3 of 14 parts are repeated."} if self.state == "ready" else {}),
                **({"remark": self.failure, "error": {"message": "secret /home/somebody"}} if self.state == "failed" else {})}).encode())
        elif (method, path) == ("GET", "/v1/jobs/long-1/files/video"):
            await self._reply(send, 200, mp4_bytes(), "video/mp4")
        elif (method, path) == ("DELETE", "/v1/jobs/long-1"):
            self.cancels.append(path)
            await self._reply(send, 200, b"{}")
        else:
            await self._reply(send, 404, b"{}")


@pytest.fixture
def rig(owner, gateway, fake_upstreams, monkeypatch, tmp_path):  # noqa: F811 - fixtures
    import proxy
    # Every test here stores the same picture. In the checkout's own folder another worker could overwrite its owners.
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", tmp_path / "images")
    client, _, owner_id, plan_id = owner
    app_id, key = app_and_key(client, owner_id, plan_id, name="video-app")
    engine = LongVideoEngine()
    fake_upstreams.router.add(ENGINE_ADDRESS, engine)
    fake_upstreams.router.add("127.0.0.1:4011", EmptyModelCatalog())
    created = _add_engine(client, capabilities=["video.compose"], models=[{"id": "still-minute", "public_name": "still-minute"}],
                          values={"address": f"http://{ENGINE_ADDRESS}", "dispatch": "protocol", "protocol_description": "video-compose"})
    assert created.status_code == 201, created.text
    enabled = client.patch("/admin/api/operator/services/smell-box", headers=_write_headers(client), json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    return gateway, engine, app_id, key


def picture_in_library(app_id: str) -> str:
    import proxy
    from gateway.ownership import principal_key
    return proxy.store_asset_bytes(PNG, kind="img", suffix=".png", owner_key_hash=principal_key("app", app_id))


def compose(asset_id: str, **values) -> dict:
    return {"intent": "video.compose", "model": "still-minute", "input": values, "files": {"image": {"asset_id": asset_id}}}


def test_a_picture_from_the_library_becomes_one_video_in_the_library(rig):
    gateway, engine, app_id, key = rig  # noqa: F811
    with gateway.client() as public:
        rows = {row["id"]: row for row in public.get("/v1/models", headers=headers(key)).json()["data"]}
        assert rows["still-minute"]["azizam_operations"] == ["video.compose"]
        answer = submit(public, key, compose(picture_in_library(app_id), prompt="a calm evening", seconds=62))
        assert answer.status_code == 202, answer.text
        job = wait(public, key, answer.json())
    assert job["status"] == "succeeded", job
    assert job["remark"] == "3 of 14 parts are repeated."
    (asset,) = job["assets"]
    assert asset["media_type"] == "video/mp4"
    (sent,) = engine.submits
    assert sent["image"] == PNG and sent["model"] == b"still-minute" and sent["prompt"] == b"a calm evening"
    assert sent["seconds"] == b"62" and "sound" not in sent


@pytest.mark.parametrize("says,shown", [("The shot list could not be written. Send it again.",) * 2, ("see /home/somebody", "The engine job failed")])
def test_a_failed_video_says_why_in_the_words_of_the_service(rig, says, shown):
    gateway, engine, app_id, key = rig  # noqa: F811
    engine.state, engine.failure = "failed", says
    with gateway.client() as public:
        job = wait(public, key, submit(public, key, compose(picture_in_library(app_id))).json())
    assert job["status"] == "failed" and shown in json.dumps(job["error"]) and "somebody" not in json.dumps(job), job


def test_a_cancel_reaches_the_service(rig):
    gateway, engine, app_id, key = rig  # noqa: F811
    engine.state = "working"
    with gateway.client() as public:
        answer = submit(public, key, compose(picture_in_library(app_id)))
        assert answer.status_code == 202, answer.text
        canceled = public.post(f"/gateway/v1/media/jobs/{answer.json()['id']}/cancel", headers=headers(key))
        assert canceled.status_code == 202, canceled.text
        assert wait(public, key, answer.json())["status"] == "canceled"


def test_a_restart_of_the_gateway_goes_on_with_the_same_job(rig):
    import proxy
    from gateway import media_jobs
    gateway, engine, app_id, key = rig  # noqa: F811
    engine.state = "working"
    with gateway.client() as public:
        answer = submit(public, key, compose(picture_in_library(app_id)))
        assert answer.status_code == 202, answer.text
        job_id = answer.json()["id"]
        for _ in range(300):
            row = media_jobs.get(job_id, audience="internal", path=media_jobs.DB_PATH)
            if (row["metadata"] or {}).get("protocol_job"):
                break
            time.sleep(0.02)
        assert row["metadata"]["protocol_job"] == "long-1"
        # A restart need not wait for it: the service goes on by itself, and the next gateway follows the job again.
        assert proxy.DRAIN_STATE.snapshot()["active"]["async_media_jobs"]["declared_operation"] == 0
    assert engine.cancels == [] and media_jobs.get(job_id, path=media_jobs.DB_PATH)["status"] == "running"
    engine.state = "ready"
    with gateway.client() as public:  # the next gateway
        job = wait(public, key, answer.json())
    assert job["status"] == "succeeded" and len(job["assets"]) == 1, job
    assert len(engine.submits) == 1 and engine.cancels == []


def test_a_person_can_still_cancel_after_a_restart(rig):
    from gateway import media_jobs
    gateway, engine, app_id, key = rig  # noqa: F811
    engine.state = "working"
    with gateway.client() as public:
        answer = submit(public, key, compose(picture_in_library(app_id)))
        job_id = answer.json()["id"]
        for _ in range(300):
            if (media_jobs.get(job_id, audience="internal", path=media_jobs.DB_PATH)["metadata"] or {}).get("protocol_job"):
                break
            time.sleep(0.02)
    with gateway.client() as public:
        assert public.post(f"/gateway/v1/media/jobs/{job_id}/cancel", headers=headers(key)).status_code == 202
        assert wait(public, key, answer.json())["status"] == "canceled"
    assert engine.cancels == ["/v1/jobs/long-1"]


def test_the_shipped_description_waits_for_hours_and_names_its_files():
    operation = description.parse_description_text(SHIPPED.read_text(encoding="utf-8"), source=str(SHIPPED)).operations["video.compose"]
    assert set(operation.files) == {"image", "sound"}
    assert yaml.safe_load(SHIPPED.read_text())["operations"]["video.compose"]["job"]["poll"]["max_wait_s"] == 86400


@lru_cache
def manifests() -> dict[str, dict]:
    return {data["id"]: data for data in map(yaml.safe_load, (
        path.read_text(encoding="utf-8") for path in (ROOT / "manifests" / "workflows").glob("*.yml")))}


RECIPES = service.load_recipes(service.RECIPES)
LOOPS = [name for name, recipe in RECIPES.items() if recipe.get("kind", "loop") == "loop"]


@pytest.mark.parametrize("name", RECIPES)
def test_a_shipped_recipe_orders_only_what_its_workflow_accepts(name):
    recipe = RECIPES[name]
    clip, manifest = recipe["clip"], manifests()[recipe["clip"]["workflow"]]
    inputs, video = manifest["inputs"], manifest["video"]
    assert set(clip["picture_inputs"]) <= set(inputs) and all(inputs[key]["type"] == "asset" for key in clip["picture_inputs"])
    if clip.get("sound_input"):
        assert inputs[clip["sound_input"]]["accepts"] == ["audio/*"]
    assert not {key for key, spec in inputs.items() if spec.get("required")} - {"prompt", *clip["picture_inputs"], clip.get("sound_input")}
    orders = [{**clip["inputs"], "width": width, "height": height, clip.get("frames_field", "frames"): frames, "seed": 2**32 - 1}
              for width, height in recipe["sizes"] for frames in clip["frames"]]
    for order in orders:
        for key, value in order.items():
            spec = inputs[key]
            assert spec.get("minimum", value) <= value <= spec.get("maximum", value), (key, value)
            if spec.get("step"):
                assert (value - spec.get("offset", 0)) % spec["step"] == 0, (key, value)
        largest = sorted(map(int, video["size"]["max"].split("x")))
        side = sorted((order["width"], order["height"]))
        assert side[0] <= largest[0] and side[1] <= largest[1], order
        assert video["size"].get("may_turn") or order["width"] >= order["height"], order
        assert order["width"] % video["size"]["multiple"] == order["height"] % video["size"]["multiple"] == 0, order
    assert clip["fps"] == video["grid"]["fps"]


@pytest.mark.parametrize("name", LOOPS)
def test_a_shipped_recipe_checks_both_ends_of_every_clip(name):
    recipe = RECIPES[name]
    rules = {rule["measure"]: rule for rule in recipe["checks"] if rule.get("hard")}
    assert {"start_distance", "end_distance"} <= set(rules) <= set(checks.MEASURES)
    assert recipe["seconds"]["default"] > 60
    assert recipe["words"]["prompt"].format(scene="S", move="M", said="") and "{count}" in recipe["words"]["ask"] and "{wish}" in recipe["words"]["ask"]


def test_the_film_with_cuts_orders_pictures_that_its_edit_workflow_accepts():
    picture = RECIPES["film-with-cuts"]["shots"]["picture"]
    inputs = manifests()[picture["workflow"]]["inputs"]
    assert inputs[picture["picture_input"]]["type"] == "asset"
    assert not {key for key, spec in inputs.items() if spec.get("required")} - {"prompt", picture["picture_input"]}
    for key, value in {**picture["inputs"], "seed": 2**32 - 1}.items():
        assert inputs[key].get("minimum", value) <= value <= inputs[key].get("maximum", value), key


@pytest.mark.parametrize("name", LOOPS)
def test_a_shipped_recipe_asks_for_no_movement_of_hands_or_loose_things(name):
    """In the first film "her fingers tighten around the cup" became a thumbs-up, and a breeze blew a curtain through the picture."""
    words = RECIPES[name]["words"]
    assert "hands stay where they are" in words["ask"] and "loose hair, curtains and cloth stay still" in words["ask"]
    assert not [move for move in words["moves"] if any(word in move.lower() for word in ("hand", "finger", "loose", "breeze", "wind"))]


def test_only_recipes_that_everybody_may_use_are_offered_without_being_named():
    """The others need a licence that covers you, or a first good run; the owner names them in the config of the service."""
    assert [name for name, recipe in RECIPES.items() if recipe.get("offered", True)] == ["still-minute", "film-with-cuts"]
