"""From a photo attached in a chat to the engine: the edit tool sends the right photo, whole and the right way up.

The chat stores the photo with ``POST /v1/assets`` and passes the id to the ``run`` tool, as the Open WebUI add-on does.
The gateway is real; only the engine is a stand-in, and the test reads the file that engine is given.
"""

from __future__ import annotations

import asyncio
import io

import httpx
from PIL import Image, ImageOps

import proxy
from gateway import engine_unavailable, mcp_server
from tests import test_adapter_differential as base
from tests.support.adapter_differential_rig import GatewayRig, comfy_exchanges, history_done

SENSOR = (4032, 3024)   # a phone held upright stores the picture lying down
UPRIGHT = (3024, 4032)
PLACE = b"taken at the lake"


def _photo(colour: tuple[int, int, int]) -> bytes:
    """A full-size upright phone photo: white at the top, ``colour`` below, stored lying down with its rotation and a place."""
    seen = Image.new("RGB", UPRIGHT, colour)
    seen.paste((255, 255, 255), (0, 0, UPRIGHT[0], 1000))
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x010E] = PLACE.decode()
    out = io.BytesIO()
    seen.transpose(Image.Transpose.ROTATE_90).save(out, format="JPEG", quality=95, exif=exif)
    return out.getvalue()


def _seen_by_the_engine(content: bytes) -> Image.Image:
    """What the engine works on: its loader applies the picture's rotation."""
    return ImageOps.exif_transpose(Image.open(io.BytesIO(content))).convert("RGB")


def _near(pixel, colour) -> bool:
    return all(abs(a - b) <= 6 for a, b in zip(pixel, colour))


class Chat:
    def __init__(self, rig: GatewayRig) -> None:
        self.rig = rig
        self.engine_got: list[bytes] = []
        inner = httpx.AsyncHTTPTransport.handle_async_request

        async def tap(transport, request):
            if request.method == "POST" and request.url.path == "/upload/image":
                body = await request.aread()
                # The stand-in reads the file out of the form as the engine does: from the part's blank line to the boundary.
                boundary = b"\r\n--" + request.headers["content-type"].split("boundary=")[1].encode()
                part = body[body.index(b'name="image"'):]
                self.engine_got.append(part[part.index(b"\r\n\r\n") + 4:].split(boundary)[0])
            return await inner(transport, request)

        rig.monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", tap)

    async def attach(self, photo: bytes) -> str:
        response = await self.rig.call("POST", "/v1/assets", files={"file": ("photo.jpg", photo, "image/jpeg")})
        assert response.status_code == 200, response.text
        return response.json()["id"]

    async def edit(self, asset_id: str, prompt: str = "make it evening", **headers) -> dict:
        response = await self.rig.call("POST", "/mcp", headers={"mcp-protocol-version": "2025-11-25", **headers}, json_body={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "run", "arguments": {
                "target": "qwen-image-2.1-edit", "inputs": {"prompt": prompt, "source_image": asset_id}}}})
        assert response.status_code == 200, response.text
        return response.json()["result"]["structuredContent"]


def _run(tmp_path, drive, *, engine_up: bool = True) -> Chat:
    with GatewayRig("chat-photo-edit", tmp_path) as rig:
        # Without an estimate no other engine is asked to make room.
        rig.monkeypatch.setattr(proxy, "get_vram_estimate", lambda *_args: None)
        rig.monkeypatch.setattr(proxy, "record_vram_estimate", lambda *_args, **_kwargs: None)
        if engine_up:
            base._comfy(rig, comfy_exchanges(views=[(base._png(), "image/png")], history=history_done(node="10"), strict=False))
        else:
            base._comfy_down(rig)
        # "Cut the subject out?" is a question to a chat model, which is not part of this test.
        async def keep(_prompt, **_kwargs):
            return proxy.ImageBackgroundRemovalDecision(remove_background=False)

        rig.monkeypatch.setattr(proxy, "decide_image_background_removal", keep)
        chat = Chat(rig)
        asyncio.run(drive(chat))
    return chat


def test_each_edit_gets_the_photo_it_names_whole_and_upright_without_where_it_was_taken(tmp_path):
    blue, green = (30, 60, 200), (30, 160, 60)
    first_result = {}

    async def drive(chat):
        earlier, newest = await chat.attach(_photo(blue)), await chat.attach(_photo(green))
        first_result.update(await chat.edit(newest))
        await chat.edit(earlier)                                    # the photo of an earlier message
        await chat.edit(first_result["assets"][0]["asset_id"])      # "now do this with the last result"

    chat = _run(tmp_path, drive)
    assert len(chat.engine_got) == 3, first_result
    for got, colour in zip(chat.engine_got, (green, blue)):
        picture = _seen_by_the_engine(got)
        assert picture.size == UPRIGHT
        assert _near(picture.getpixel((1500, 100)), (255, 255, 255)) and _near(picture.getpixel((1500, 3900)), colour)
        assert PLACE not in got
    made = Image.open(io.BytesIO(base._png())).convert("RGB")
    again = _seen_by_the_engine(chat.engine_got[2])
    assert (again.size, again.tobytes()) == (made.size, made.tobytes())


def test_an_edit_on_a_dead_engine_is_tried_once_per_answer_when_the_chat_names_its_answers(tmp_path):
    header = next(row["turn_header"] for row in proxy.request_source.client_programs()["programs"].values() if row.get("turn_header"))
    outs = []

    async def drive(chat):
        photo = await chat.attach(_photo((30, 60, 200)))
        for turn, prompt in (("m-1", "evening"), ("m-1", "a calm evening"), ("m-2", "evening")):
            outs.append(await chat.edit(photo, prompt, **{header: turn}))

    _run(tmp_path, drive, engine_up=False)
    assert [out["code"] for out in outs] == [engine_unavailable.CODE] * 3
    assert [out.get("started") for out in outs] == [None, False, None]
    assert outs[1]["next"] == mcp_server.STOP_TRYING


def test_the_size_a_job_and_its_mask_use_is_the_one_a_person_sees():
    photo = _photo((30, 60, 200))
    assert proxy._picture_size(photo) == UPRIGHT
    mask = Image.new("L", UPRIGHT, 0)
    mask.paste(255, (0, 0, UPRIGHT[0], 1000))
    out = io.BytesIO()
    mask.save(out, format="PNG")
    context, error = proxy._prepare_image_edit_mask_context(source_image_content=photo, mask_content=out.getvalue())
    assert error is None
    painted = io.BytesIO()
    Image.new("RGB", UPRIGHT, (250, 0, 0)).save(painted, format="PNG")
    result = Image.open(io.BytesIO(proxy._apply_image_edit_mask_composite(context, painted.getvalue()))).convert("RGB")
    assert result.size == UPRIGHT
    assert _near(result.getpixel((1500, 100)), (250, 0, 0)) and _near(result.getpixel((1500, 3900)), (30, 60, 200))
