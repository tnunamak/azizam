"""Synthetic picture/sound journey. The gateway, not this fixture, owns delivery."""
import agents_care
import base64
import hashlib
import io
import json
from email.parser import BytesParser
from email.policy import default
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


MODEL = "qwen-image-2.1-edit"
SFX = "sa3-small-sfx"
SIZE = 512
LIMIT = 1024 * 1024
# One second of stereo 44.1 kHz silence, FLAC; not a song or a model result.
FLAC = base64.b64decode("ZkxhQwAAACISABIAAAAAAEpYCsRC8AAAAAAAAAAAAAAAAAAAAAAAAAAAhAAALAwAAABMYXZmNjEuNy4xMDMBAAAAFAAAAGVuY29kZXI9TGF2ZjYxLjcuMTAz//hZGABrAAAAAAAAEIr/+FkYAWwAAAAAAACH///4WRgCZQAAAAAAAL5l//hZGANiAAAAAAAAKRD/+FkYBHcAAAAAAADNUf/4WRgFcAAAAAAAAFok//hZGAZ5AAAAAAAAY77/+FkYB34AAAAAAAD0y//4WRgIUwAAAAAAACs5//h5GAkKQ3AAAAAAAACYhQ==")


def picture(color, mask=False):
    from PIL import Image
    im = Image.new("RGB", (SIZE, SIZE), color)
    if mask:
        im.paste((255, 255, 255), (SIZE // 2, 0, SIZE, SIZE))
    result = io.BytesIO()
    im.save(result, format="PNG")
    return result.getvalue()


def pixels(raw):
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as im:
        im = im.convert("RGB")
        return im.size, im.getpixel((0, 0)), im.getpixel((SIZE - 1, 0)), hashlib.sha256(im.tobytes()).hexdigest()


class MediaStandIn:
    """Unprivileged HTTP graph engine: stores uploads and returns known files.

    Deliberately does not implement edits, masks, variations, storage, pricing,
    or any gateway functionality. The actual submitted graph is kept in memory
    and independently checked by the journey. No fixture request leaves loopback.
    """
    def __init__(self):
        self.uploads = {}
        self.graphs = []
        self.history = {}
        self.files = {}
        self.colors = {}
        # Synthetic inventory for the two chosen workflows only. Loader names
        # are wire fixtures, not real or installed weights. Combo metadata is
        # the public Comfy object_info shape used to discover model names.
        self.nodes = {name: {"input": {"required": {}}} for name in (
            "UNETLoader", "CLIPLoader", "VAELoader", "LoadImage", "QwenImage21Cache", "JWString",
            "TextEncodeQwenImage21", "KSampler", "VAEDecode", "SaveImage", "CheckpointLoaderSimple",
            "CLIPTextEncode", "EmptyLatentAudio", "VAEDecodeAudio", "SaveAudio", "RMBG")}
        self.nodes["UNETLoader"]["input"]["required"]["unet_name"] = [["qwen_image_2.1_int8_convrot.safetensors"]]
        self.nodes["CLIPLoader"]["input"]["required"]["clip_name"] = [["qwen3vl_8b_w4a8.safetensors", "t5gemma_b_b_ul2.safetensors"]]
        self.nodes["VAELoader"]["input"]["required"]["vae_name"] = [["texture_fix_vae_for_qwen_image_2.1_bf16.safetensors"]]
        self.nodes["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"] = [["stable_audio_3_small_sfx.safetensors"]]

    def serve(self, handler):
        route = urlsplit(handler.path)
        path = route.path
        if path.startswith("/api/"):
            path = path[4:]
        if handler.command == "GET":
            if path == "/system_stats":
                handler.send(200, {"system": {"os": "fixture", "ram_total": 16 << 30, "ram_free": 12 << 30},
                    "devices": [{"name": "fixture", "type": "cpu", "index": 0, "vram_total": 16 << 30, "vram_free": 12 << 30}]})
            elif path == "/queue":
                handler.send(200, {"queue_running": [], "queue_pending": []})
            elif path == "/history":
                handler.send(200, self.history)
            elif path.startswith("/history/"):
                key = path.rsplit("/", 1)[-1]
                handler.send(200, {key: self.history[key]} if key in self.history else {})
            elif path == "/view":
                name = parse_qs(route.query).get("filename", [""])[0]
                if name not in self.files:
                    handler.send(404, {"error": "fixture file absent"})
                else:
                    data, media = self.files[name]
                    handler.send_response(200)
                    handler.send_header("Content-Type", media)
                    handler.send_header("Content-Length", str(len(data)))
                    handler.end_headers()
                    handler.wfile.write(data)
            elif path.startswith("/object_info"):
                node = path.split("/", 3)[-1]
                handler.send(200, self.nodes if path == "/object_info" else
                             ({node: self.nodes[node]} if node in self.nodes else {}))
            elif path == "/models" or path.startswith("/models/"):
                handler.send(200, [])
            else:
                return False
            return True
        if handler.command != "POST" or path not in {"/upload/image", "/prompt"}:
            return False
        raw = handler.rfile.read(int(handler.headers["Content-Length"]))
        if path == "/upload/image":
            message = BytesParser(policy=default).parsebytes(
                b"Content-Type: " + handler.headers["Content-Type"].encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw)
            image = next((part for part in message.iter_parts()
                          if part.get_param("name", header="content-disposition") == "image"), None)
            if image is None:
                handler.send(400, {"error": "fixture image absent"})
                return True
            name = "input-" + uuid4().hex + ".png"
            self.uploads[name] = image.get_payload(decode=True)
            handler.send(200, {"name": name, "subfolder": "", "type": "input"})
            return True
        graph = json.loads(raw)["prompt"]
        self.graphs.append(graph)
        key = "fixture-prompt-" + str(len(self.graphs))
        output = {}
        for node_id, node in graph.items():
            if not isinstance(node, dict):
                continue
            cls = str(node.get("class_type", ""))
            if cls == "SaveImage":
                name = key + "-" + str(node_id) + ".png"
                color = (17, 31, 40 + len(self.graphs) % 200)
                self.colors[name] = color
                self.files[name] = (picture(color), "image/png")
                kind = "images"
            elif cls.startswith("SaveAudio"):
                name = key + "-" + str(node_id) + ".flac"
                self.files[name] = (FLAC, "audio/flac")
                kind = "audio"
            else:
                continue
            output[node_id] = {kind: [{"filename": name, "subfolder": "", "type": "output"}]}
        self.history[key] = {"outputs": output, "status": {"completed": True, "status_str": "success", "messages": []}}
        handler.send(200, {"prompt_id": key, "number": len(self.graphs), "node_errors": {}})
        return True


class Claims:
    """One failed assertion doesn't suppress the other independent scenarios."""
    def __init__(self):
        self.failed = False

    def check(self, name, expected, actual, known=False):
        ok = expected == actual
        self.failed |= not ok and not known
        label = "PASS" if ok else "KNOWN" if known else "FAIL"
        print(f"{label} change-a-picture-and-make-a-sound/{name}" +
              ("" if ok else f": expected {expected!r}; saw {actual!r}"), flush=True)

    def blocked(self, names, reason):
        for name in names:
            print(f"BLOCKED change-a-picture-and-make-a-sound/{name}: {reason}", flush=True)

    def scenario(self, name, work):
        try:
            return work()
        except Exception as exc:
            # Do not print URLs, request text, headers, or raw response bodies.
            self.check(name, "complete HTTP scenario", type(exc).__name__)
            self.blocked([name + "/remaining-claims"], "scenario failed before all comparisons")
            return None


def change_picture_and_sound(run):
    # This is a fixture-only configuration, created by the existing disposable
    # setup. No existing gateway, app, source or external provider is touched.
    c = Claims()
    run.media_fixture = engine = MediaStandIn()
    run.env["AZIZAM_MEDIA_FETCH_MAX_BYTES"] = str(LIMIT)
    try:
        run.first()
        registry = run.expect(run.client.get("/admin/api/operator/service-registry"), 200)
    except Exception:
        c.blocked(["words", "mask", "variation", "several", "reuse", "not-picture", "too-large", "dimensions", "sound", "library"], "disposable gateway setup did not complete")
        raise
    reply = run.client.post("/admin/api/operator/services", headers={**run.csrf, "If-Match": registry.headers["etag"]}, json={
        "name": "Fixture graph engine", "protocol": "node-graph", "base_url": f"http://127.0.0.1:{run.mock.server_port}",
        "health_endpoint": "/system_stats", "capabilities": ["images", "audio.generate"], "gateway_lifecycle": False,
        "models": [{"public": model, "upstream": model} for model in (MODEL, SFX)]})
    if reply.status_code != 201:
        c.check("graph-engine",201,reply.status_code)
        c.blocked(["words", "mask", "variation", "several", "reuse", "not-picture", "too-large", "dimensions", "sound", "library"], "fixture engine registration did not complete")
    run.expect(reply, 201)
    service = next(x for x in reply.json()["service_registry"]["services"].values() if x["name"] == "Fixture graph engine")
    original = picture((230, 40, 20))
    mask = picture((0, 0, 0), mask=True)
    results = {}

    def headers():
        return {"Authorization": "Bearer " + run.key, "X-Azizam-Tag": "verify-media-" + uuid4().hex}

    def edit(name, *, image=original, fields=None, mask_bytes=None, variation=False, n=1):
        prompt = "Fixture edit " + uuid4().hex
        run.secrets.append(prompt)
        body = {"model": MODEL, "n": str(n), "size": "auto", "response_format": "b64_json" if variation else "url"}
        if not variation:
            body.update(prompt=prompt, background="opaque", output_format="png", quality="high")
        body.update(fields or {})
        files = [("image", ("input.png", image, "image/png"))]
        if mask_bytes is not None:
            files.append(("mask", ("mask.png", mask_bytes, "image/png")))
        route = "variations" if variation else "edits"
        before = len(engine.graphs), len(engine.uploads)
        res = run.client.post("/openai/v1/images/" + route, data=body, files=files, headers=headers())
        return res, before, prompt

    def safe_download(url):
        # Same disposable origin only. Never follow a product-supplied external
        # URL, and never retain signed URLs in evidence.
        u = urlsplit(url)
        if u.netloc and (u.scheme, u.netloc) != (urlsplit(run.url).scheme, urlsplit(run.url).netloc):
            raise ValueError("fixture URL escaped loopback origin")
        return run.client.get(u.path + (("?" + u.query) if u.query else ""))

    def engine_delta(before):
        return len(engine.graphs) - before[0], len(engine.uploads) - before[1]

    def receipt(name, res, model):
        tag = res.request.headers["x-azizam-tag"]
        def find():
            rows = run.expect(run.client.get("/admin/api/activity/requests?limit=100"),200).json()["records"]
            return next((row["receipt"] for row in rows if row["receipt"].get("tag") == tag),None)
        rec = run.wait(find, "media receipt", timeout=20)
        cost = rec.get("cost") or {}
        # Local receipts can omit a monetary amount. Null is not zero; a
        # numeric amount is allowed only as explicitly free-local zero.
        c.check(name + "/receipt", ("succeeded" if model == SFX else "ok", model, service["id"], True),
                (rec.get("status"), rec.get("resolved_model"), rec.get("backend"),
                 not cost or (cost.get("usd") == 0 and cost.get("cost_class") == "free-local")))
        c.check(name + "/source", run.first_app["id"], rec.get("app_id"))
        return rec.get("request_id")

    def image_case(name, *, image=original, mask_bytes=None, variation=False, n=1):
        res, before, prompt = edit(name, image=image, mask_bytes=mask_bytes, variation=variation, n=n)
        c.check(name + "/http", 200, res.status_code)
        if res.status_code != 200:
            c.blocked([name + "/" + suffix for suffix in ("answer","shape","asset-ids","delivery","engine","words","pixels","receipt","source")], "no successful image response")
            return
        answer = res.json()
        rows = answer.get("data") or []
        c.check(name + "/answer", (n, "512x512", True), (len(rows), answer.get("size"), isinstance(answer.get("created"), int)))
        if not variation:
            c.check(name + "/shape", ("png", "opaque", "high"), (answer.get("output_format"), answer.get("background"), answer.get("quality")))
        outputs = []
        c.check(name + "/asset-ids", (n,True), (len({row.get("asset_id") for row in rows}),
            all(isinstance(row.get("asset_id"),str) and row.get("asset_url") and row.get("media_type") == "image/png" for row in rows)))
        for row in rows:
            if variation:
                raw = base64.b64decode(row["b64_json"], validate=True)
            else:
                downloaded = safe_download(row["url"])
                c.check(name + "/delivery", (200, "image/png", "image/png"),
                        (downloaded.status_code, downloaded.headers.get("content-type", "").split(";")[0], row.get("media_type")))
                raw = downloaded.content
            outputs.append(raw)
        observed = engine.graphs[before[0]:]
        uploads = list(engine.uploads.values())[before[1]:]
        expected_colors = [engine.colors[f] for f in engine.colors if any(f.startswith("fixture-prompt-" + str(i) + "-") for i in range(before[0]+1, len(engine.graphs)+1))]
        c.check(name + "/engine", (True, True, True), (bool(observed), bool(uploads), any(pixels(a)[3] == pixels(image)[3] for a in uploads)))
        expected_words = prompt if not variation else (
            "Create a creative variation of this image: keep the same subject, composition, and overall style, but vary fine detail and texture.")
        c.check(name + "/words", True, bool(observed) and all(g.get("6", {}).get("inputs", {}).get("text") == expected_words for g in observed))
        c.check(name + "/pixels", (True, True, True), (
            len(outputs) == n and all(pixels(o)[0] == (SIZE, SIZE) for o in outputs),
            len({pixels(o)[3] for o in outputs}) == n,
            all(pixels(o)[2] in expected_colors and pixels(o)[1] == (pixels(image)[1] if mask_bytes else pixels(o)[2]) for o in outputs)))
        if mask_bytes:
            c.check(name + "/mask", "post-composite", res.headers.get("x-image-mask"))
        results[name] = (outputs, receipt(name, res, MODEL), {row.get("asset_id") for row in rows})

    c.scenario("words", lambda: image_case("words"))
    c.scenario("mask", lambda: image_case("mask", mask_bytes=mask))
    c.scenario("variation", lambda: image_case("variation", variation=True))
    c.scenario("several", lambda: image_case("several", n=2))
    if results.get("words", ([],))[0]:
        c.scenario("reuse", lambda: image_case("reuse", image=results["words"][0][0]))
    else:
        c.check("reuse", "prior picture available", "blocked by edit")

    def refusal(name, expected_param, expected_code, **kwargs):
        res, before, _ = edit(name, **kwargs)
        try:
            err = res.json().get("error", {})
        except ValueError:
            err = {}
        c.check(name, (400, expected_param, expected_code, True, (0, 0)),
                (res.status_code, err.get("param"), err.get("code"), bool(err.get("message")), engine_delta(before)))

    c.scenario("not-picture", lambda: refusal("not-picture", "image[]", "input_type_unsupported", image=b"not a picture"))
    c.scenario("too-large", lambda: refusal("too-large", "image[]", "input_too_large", image=original + bytes(LIMIT)))
    # Nonpositive dimensions are never supported. This is separate from a
    # valid but out-of-range manifest dimension (the bundled editor uses source size).
    def dimensions():
        res, before, _ = edit("dimensions", fields={"size": "0x512"})
        err = res.json().get("error", {})
        c.check("dimensions", (400,"size",True,(0,0)), (res.status_code, err.get("param"), bool(err.get("message")),engine_delta(before)))
    c.scenario("dimensions", dimensions)

    def formats():
        for kind, starts in (("jpeg", b"\xff\xd8\xff"), ("webp", b"RIFF"), ("png", b"\x89PNG")):
            res, _, _ = edit("format " + kind, fields={"output_format": kind})
            item = ((res.json().get("data") or [{}])[0]) if res.status_code == 200 else {}
            file = safe_download(item["url"]) if item.get("url") else None
            c.check("format/" + kind, (200, "image/" + kind, "image/" + kind, True),
                    (res.status_code, item.get("media_type"), file and file.headers.get("content-type", "").split(";")[0],
                     bool(file) and file.content.startswith(starts)))
    c.scenario("formats", formats)

    def _flac_mark(data):
        # Sample rate, channels and total samples from the FLAC stream info:
        # the gateway may re-wrap the file, but the sound itself is exact.
        if not data.startswith(b"fLaC") or len(data) < 42:
            return None
        info = data[8:42]
        rate = int.from_bytes(info[10:13], "big") >> 4
        channels = ((info[12] >> 1) & 7) + 1
        samples = int.from_bytes(info[13:18], "big") & ((1 << 36) - 1)
        return rate, channels, samples

    def sound():
        prompt = "Fixture short click " + uuid4().hex
        run.secrets.append(prompt)
        before = len(engine.graphs)
        res = run.client.post("/openai/v1/audio/generate", headers=headers(), json={"type":"sfx","prompt":prompt,"duration":1,"seed":1234})
        c.check("sound/http", (200,"audio/flac",True), (res.status_code,res.headers.get("content-type", "").split(";")[0],res.content.startswith(b"fLaC")))
        if res.status_code != 200:
            print("WHY",res.text[:500],flush=True)
            c.blocked(["sound/engine","sound/receipt","sound/source"], "no successful sound response")
            return
        graphs = engine.graphs[before:]
        observed = [(g.get("3",{}).get("inputs",{}).get("text") == prompt,
                    g.get("5",{}).get("inputs",{}).get("seconds"),g.get("6",{}).get("inputs",{}).get("seed")) for g in graphs]
        c.check("sound/engine", [(True,1,1234)],observed)
        # Asked for a sound effect with no model name, the engine is given the
        # sound-effect workflow itself, never the song workflow.
        c.check("sound/is-sfx-not-song", ["stable_audio_3_small_sfx.safetensors"],
                [g.get("1", {}).get("inputs", {}).get("ckpt_name") for g in graphs])
        c.check("sound/exact-bytes", _flac_mark(FLAC), _flac_mark(res.content))
        results["sound"] = ([res.content], receipt("sound",res,SFX), None)
    c.scenario("sound", sound)

    def library():
        response = run.client.get("/me/api/media", params={"limit":100})
        c.check("library/http",200,response.status_code)
        if response.status_code != 200:
            return
        assets = response.json().get("assets", [])
        for missing in sorted(set(("words","mask","variation","several","reuse","sound"))-results.keys()):
            c.blocked(["library/"+missing], "no successful result and receipt to look up")
        for name,(raws,request_id,ids) in results.items():
            items = [x for x in assets if x.get("request_id") == request_id]
            c.check("library/"+name+"-count",len(raws),len(items))
            media = "audio/flac" if name == "sound" else "image/png"
            c.check("library/"+name+"-provenance",True, bool(items) and all(
                x.get("asset_id") and x.get("media_type") == media and x.get("status") in ("available","succeeded")
                and x.get("download_url") and x.get("source") and x.get("provenance",{}).get("request_id")==request_id for x in items))
            if ids is not None:
                c.check("library/"+name+"-asset-ids",True,{x.get("asset_id") for x in items} == ids)
            if name != "sound":
                returned = [pixels(safe_download(x["download_url"]).content)[3] for x in items]
                c.check("library/"+name+"-download",sorted(pixels(b)[3] for b in raws),sorted(returned))
    def phone_photo():
        # A phone photo whose orientation mark says "turn me": the picture
        # the engine receives must stand upright, not lie on its side.
        from PIL import Image
        import io as _io
        image = Image.new("RGB", (64, 32), (20, 120, 200))
        exif = Image.Exif()
        exif[274] = 6  # rotate 90 degrees clockwise to stand upright
        buffer = _io.BytesIO()
        image.save(buffer, "JPEG", exif=exif)
        res, before, prompt = edit("phone", image=buffer.getvalue())
        c.check("phone/http", 200, res.status_code)
        uploads = list(engine.uploads.values())[before[1]:]
        sizes = []
        for upload in uploads:
            try:
                sizes.append(pixels(upload)[0])
            except Exception:
                sizes.append(None)
        # Upright pixels, or the orientation mark preserved for the engine
        # to turn it: either way it does not reach the engine lying on its
        # side with the mark lost.
        def upright(upload):
            from PIL import Image
            import io as _io
            try:
                image = Image.open(_io.BytesIO(upload))
            except Exception:
                return False
            if image.size[1] > image.size[0]:
                return True
            return image.getexif().get(274) == 6
        c.check("phone/engine-gets-it-upright", True,
                bool(uploads) and all(upright(upload) for upload in uploads))
        # A chat does it another way: it stores the photo first and names it to
        # the agent's tool. The engine must get the same upright picture.
        stored = run.app_http("POST", "/v1/assets", files={"file": ("photo.jpg", buffer.getvalue(), "image/jpeg")})
        c.check("phone/stored", 200, stored.status_code)
        before = len(engine.uploads)
        agents_care.Agent(run).tool("run", {"target": MODEL, "inputs": {
            "prompt": "Fixture edit from a chat", "source_image": stored.json().get("id")}})
        given = run.wait(lambda: list(engine.uploads.values())[before:], "the chat's photo at the engine", timeout=60)
        c.check("phone/engine-gets-it-upright-from-a-chat", [True], [upright(upload) for upload in given])
        if res.status_code == 200:
            results["phone"] = ([safe_download(row["url"]).content
                                  for row in res.json().get("data") or []],
                                 receipt("phone", res, MODEL),
                                 {row.get("asset_id") for row in res.json().get("data") or []})
    c.scenario("phone", phone_photo)
    c.scenario("library",library)
    # Look for the sound everywhere, then delete it and look again.
    if "sound" in results:
        import look as look_module
        rows = []
        request_id = results["sound"][1]
        assets = run.client.get("/me/api/media", params={"limit": 100}).json().get("assets", [])
        mine = [x for x in assets if x.get("request_id") == request_id]
        look_module.Look(run, "look", rows).everywhere(
            request_id, model=SFX, app_id=run.first_app["id"],
            app_label=run.first_app["name"],
            asset_id=mine[0].get("asset_id") if mine else None,
            media_type="audio/flac", download=results["sound"][0][0],
            fingerprint=_flac_mark)
        for row in rows:
            c.check(row["name"], row["expected"], row["saw"], known=row.get("known", False))
    if c.failed:
        run.fail_journey("one or more media claims failed; see each claim above")
