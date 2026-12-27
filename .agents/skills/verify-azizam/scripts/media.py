"""Media journey: request to file through the real gateway.

The stand-in engine is data in ANSWERS below: each row says what one engine
route answers for one behaviour word found in the synthetic request.  The
gateway, its job store, Library and Jobs views are the product under test;
nothing here imports product code.
"""
import base64
import functools
import hashlib
import http.server
import io
import json
import math
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import wave
import zlib
from urllib.parse import parse_qs, urlsplit

import httpx

PREFIX = "media-jobs-from-request-to-file"
TERMINAL = {"succeeded", "failed", "canceled"}
# Behaviour words are part of the synthetic prompt/text, never printed.
HOLD = "fixture-hold"
FAIL_FOREVER = "fixture-fail-forever"
TRANSCRIPT = "The fixture recording says hello."


def _png(red, green, blue):
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + bytes((red, green, blue)) * 8 for _ in range(8))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _wav(seed):
    pitch = 180 + (seed % 400)
    rate = 16000
    frames = b"".join(
        struct.pack("<h", int(2000 * math.sin(2 * math.pi * pitch * n / rate)
                              * min(1, n / 800, (rate - n) / 800)))
        for n in range(rate))
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(frames)
    return out.getvalue()


def _flac(seed):
    # A minimal valid FLAC stream: fLaC marker, one STREAMINFO block, then a
    # verbatim frame.  Enough for a caller to receive native bytes unchanged.
    streaminfo = bytearray(34)
    streaminfo[0:2] = struct.pack(">H", 4096)
    streaminfo[2:4] = struct.pack(">H", 4096)
    # 16 kHz, 1 channel, 16 bits, 16000 samples packed into 20/3/5/36 bits.
    packed = (16000 << 44) | (0 << 41) | (15 << 36) | 16000
    streaminfo[10:18] = packed.to_bytes(8, "big")
    streaminfo[18:34] = hashlib.md5(_wav(seed)).digest()
    return b"fLaC" + bytes((0x80, 0, 0, 34)) + bytes(streaminfo) + _wav(seed)[44:]


@functools.lru_cache
def _mp4(seed):
    """A short film that a player can open: the gateway looks into the file before it calls the job finished."""
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder, "clip.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=960x512:rate=24:duration=2",
                        "-f", "lavfi", "-i", f"sine=frequency={200 + seed % 300}:duration=2", "-shortest",
                        "-pix_fmt", "yuv420p", str(out)], check=True, timeout=60)
        return out.read_bytes()


def _seed(text):
    return int(hashlib.sha256(text.encode()).hexdigest()[:8], 16)


# One table the stand-in engine asks.  Keys are (method, path pattern);
# values describe the answer for each behaviour.  File rows name the bytes
# served by /view for that output kind.
FILES = {
    "picture.png": ("image/png", lambda seed: _png(seed % 200 + 20, 90, 140)),
    "music.flac": ("audio/flac", _flac),
    "clip.mp4": ("video/mp4", _mp4),
}
OUTPUTS = {
    "9": ("images", "picture.png"),
    "7": ("audio", "music.flac"),
    "60": ("images", "clip.mp4"),
}
ANSWERS = {
    ("GET", "/health"): {"status": "ok"},
    ("GET", "/system_stats"): {"system": {"os": "fixture"}, "devices": []},
    ("GET", "/object_info"): {},
    ("GET", "/v1/models"): {"object": "list", "data": [
        {"id": name, "object": "model", "created": 0, "owned_by": "fixture"}
        for name in ("fixture-voice", "fixture-ears", "krea2-turbo", "ltx-2.5")]},
    ("POST", "/v1/audio/transcriptions"): {"text": TRANSCRIPT},
}


class Claims:
    def __init__(self, secrets):
        self.rows = []
        self.secrets = secrets

    def check(self, name, passed, expected, seen):
        seen = self._clean(seen)
        print(f"{'PASS' if passed else 'FAIL'} {PREFIX}/{name}"
              + ("" if passed else f": expected {expected}; saw {seen}"), flush=True)
        self.rows.append((name, bool(passed)))

    def _clean(self, value):
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "[fixture]")
        text = re.sub(r"(?:opk_|oak_|sk-)[A-Za-z0-9_-]+", "[fixture]", text)
        return text[:600]

    @property
    def failures(self):
        return [name for name, passed in self.rows if not passed]


class Engine:
    """Loopback stand-in for the graph engine and the voice engine."""

    def __init__(self):
        self.prompts = {}
        self.calls = []
        self.held = True
        self.lock = threading.Lock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, code, payload, media="application/json"):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def do_GET(self):
                outer.handle(self, "GET")

            def do_POST(self):
                outer.handle(self, "POST")

        self.handler, self.port = Handler, 0
        self.open()

    def open(self):
        """Start to answer; after ``close`` again at the same address, as an engine that was restarted."""
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), self.handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    @staticmethod
    def behaviour(text):
        for word in (HOLD, FAIL_FOREVER):
            if word in text:
                return word
        return "ok"

    def handle(self, handler, method):
        parts = urlsplit(handler.path)
        path = parts.path
        raw = handler.body() if method == "POST" else b""
        text = raw.decode("utf-8", "replace")
        with self.lock:
            self.calls.append((method, path))
        row = ANSWERS.get((method, path))
        if row is not None:
            handler.reply(200, row)
            return
        if method == "POST" and path == "/v1/audio/speech":
            handler.reply(200, _wav(_seed(text)), "audio/wav")
            return
        if method == "POST" and path == "/upload/image":
            handler.reply(200, {"name": "fixture.png", "subfolder": "", "type": "input"})
            return
        if method == "POST" and path in ("/prompt", "/api/prompt"):
            try:
                graph = json.loads(raw or b"{}").get("prompt") or {}
            except ValueError:
                graph = {}
            nodes = [str(node) for node, value in graph.items()
                     if isinstance(value, dict)
                     and str(value.get("class_type", "")).startswith("Save")]
            prompt_id = "fixture-" + uuid.uuid4().hex
            with self.lock:
                self.prompts[prompt_id] = {
                    "behaviour": self.behaviour(text), "text": text,
                    "nodes": nodes or list(OUTPUTS), "seen": 0, "canceled": False, "id": prompt_id}
            handler.reply(200, {"prompt_id": prompt_id, "number": len(self.prompts),
                                "node_errors": {}})
            return
        if method == "GET" and path == "/queue":
            with self.lock:
                running = [[0, pid] for pid, row in self.prompts.items()
                           if row["behaviour"] == HOLD and self.held]
            handler.reply(200, {"queue_running": running, "queue_pending": []})
            return
        if method == "GET" and path.startswith("/history/"):
            prompt_id = path.rsplit("/", 1)[-1]
            with self.lock:
                row = self.prompts.get(prompt_id)
                if row is None:
                    handler.reply(200, {})
                    return
                if row["behaviour"] == HOLD and self.held:
                    # A real engine has no history of a job that still runs.
                    handler.reply(200, {})
                    return
                row["seen"] += 1
                seen = row["seen"]
            handler.reply(200, {prompt_id: self.history(row, seen)})
            return
        if method == "GET" and path == "/history":
            with self.lock:
                rows = {pid: self.history(row, row["seen"] + 1)
                        for pid, row in self.prompts.items()}
            handler.reply(200, rows)
            return
        if method == "POST" and path == "/history":
            handler.reply(200, {})
            return
        if method == "POST" and (path.startswith("/api/jobs/") or path == "/interrupt"):
            prompt_id = path.split("/")[3] if path.startswith("/api/jobs/") else ""
            with self.lock:
                if prompt_id in self.prompts:
                    self.prompts[prompt_id]["canceled"] = True
            handler.reply(200, {"canceled": True})
            return
        if method == "POST" and path == "/free":
            handler.reply(200, {})
            return
        if method == "GET" and path == "/view":
            name = (parse_qs(parts.query).get("filename") or [""])[0]
            # Each job has its own file, as with a real engine: the Library keeps equal files once.
            kind = FILES.get(name.partition("_")[2])
            if kind is None:
                handler.reply(404, {"error": "not found"})
                return
            media, make = kind
            handler.reply(200, make(_seed(name)), media)
            return
        handler.reply(404, {"error": {"message": "fixture route missing"}})

    def history(self, row, seen):
        behaviour = row["behaviour"]
        if row["canceled"]:
            return {"status": {"completed": True, "status_str": "error",
                               "messages": [["execution_interrupted", {}]]},
                    "outputs": {}}
        if behaviour == FAIL_FOREVER:
            return {"status": {"completed": True, "status_str": "error",
                               "messages": [["execution_error",
                                             {"exception_message": "fixture engine failed"}]]},
                    "outputs": {}}
        outputs = {}
        for node in row["nodes"]:
            key, name = OUTPUTS.get(node, ("images", "picture.png"))
            outputs[node] = {key: [{"filename": row["id"] + "_" + name, "subfolder": "", "type": "output"}]}
        # Answer every selector node too: a workflow may read a node whose
        # class does not start with Save.
        for node, (key, name) in OUTPUTS.items():
            outputs.setdefault(node, {key: [{"filename": row["id"] + "_" + name, "subfolder": "",
                                             "type": "output"}]})
        return {"status": {"completed": True, "status_str": "success", "messages": []},
                "outputs": outputs}


def _shape(value):
    """Whole-answer shape with generated values replaced by their kind."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    if isinstance(value, str):
        if re.fullmatch(r"mj_[0-9a-f]{32}", value):
            return "<job-id>"
        if value.startswith(("http://", "https://", "/")):
            return "<url>"
        if re.fullmatch(r"\d{4}-\d\d-\d\d.*", value):
            return "<time>"
        return value
    return value


def media_jobs(run):
    started = time.monotonic()
    run.first()
    engine = Engine()
    claims = Claims(run.secrets)
    auth = {"Authorization": "Bearer " + run.key}
    prompts = {}

    def prompt(kind, behaviour="ok"):
        text = f"fixture {kind} {behaviour} " + uuid.uuid4().hex
        prompts[kind + behaviour] = text
        run.secrets.append(text)
        return text

    def register(name, protocol, capabilities, models, base_path=None):
        registry = run.expect(run.client.get("/admin/api/operator/service-registry"), 200)
        body = {"name": name, "protocol": protocol,
                "base_url": f"http://127.0.0.1:{engine.port}",
                "health_endpoint": "/health", "capabilities": capabilities,
                "models": models, "model_policy_schema_version": 1, "enabled": True}
        if base_path is not None:
            body["base_path"] = base_path
        response = run.client.post("/admin/api/operator/services",
                                   headers={**run.csrf, "If-Match": registry.headers["etag"]},
                                   json=body)
        return response

    try:
        # The graph record's address is the engine root: ComfyUI routes live
        # there, not under /v1.  base_path "/" keeps the join at the root.
        graph = register("Fixture graph engine", "node-graph",
                         ["images", "videos", "audio.generate", "image", "video", "music"],
                         [{"public": "krea2-turbo", "upstream": "krea2-turbo",
                           "capabilities": ["image"], "capability": "image"},
                          {"public": "ltx-2.5", "upstream": "ltx-2.5",
                           "capabilities": ["video"], "capability": "video"}],
                         base_path="/")
        voice = register("Fixture voice engine", "openai-compatible",
                         ["audio.speech", "audio.transcriptions"],
                         [{"public": "fixture-voice", "upstream": "fixture-voice",
                           "capabilities": ["audio.speech"], "capability": "speech"},
                          {"public": "fixture-ears", "upstream": "fixture-ears",
                           "capabilities": ["audio.transcriptions"],
                           "capability": "transcribe"}])
        claims.check("engines-registered",
                     graph.status_code == 201 and voice.status_code == 201,
                     "both fixture engines accepted (HTTP 201)",
                     f"graph HTTP {graph.status_code}, voice HTTP {voice.status_code}")
        run.client.post("/admin/api/config/reload", headers=run.csrf, json={})

        def call(method, path, **kwargs):
            kwargs.setdefault("headers", auth)
            return run.client.request(method, path, **kwargs)

        def job_card(job_id):
            response = call("GET", f"/gateway/v1/media/jobs/{job_id}")
            return response, (response.json() if response.status_code == 200 else {})

        def wait_job(job_id, timeout=30):
            deadline = time.monotonic() + timeout
            card = {}
            while time.monotonic() < deadline:
                _, card = job_card(job_id)
                if card.get("status") in TERMINAL:
                    return card
                time.sleep(0.25)
            return card

        # --- Direct answers -------------------------------------------------
        picture = call("POST", "/openai/v1/images/generations",
                       json={"model": "krea2-turbo", "prompt": prompt("picture-direct"),
                             "response_format": "b64_json"})
        body = picture.json() if picture.headers.get("content-type", "").startswith("application/json") else {}
        data = (body.get("data") or [{}])[0]
        decoded = b""
        if data.get("b64_json"):
            try:
                decoded = base64.b64decode(data["b64_json"], validate=True)
            except ValueError:
                decoded = b""
        claims.check("picture-direct-answer",
                     picture.status_code == 200 and decoded.startswith(b"\x89PNG")
                     and isinstance(body.get("created"), int),
                     "HTTP 200, created time and one decodable PNG in data[0].b64_json",
                     {"status": picture.status_code, "keys": sorted(body),
                      "data_keys": sorted(data), "png_bytes": len(decoded)})

        speech_text = prompt("speech")
        speech = call("POST", "/openai/v1/audio/speech",
                      json={"model": "fixture-voice", "voice": "alloy", "input": speech_text,
                            "response_format": "wav"})
        claims.check("speech-direct-answer",
                     speech.status_code == 200 and speech.content[:4] == b"RIFF"
                     and "audio" in speech.headers.get("content-type", ""),
                     "HTTP 200 with WAV audio bytes",
                     {"status": speech.status_code,
                      "content_type": speech.headers.get("content-type"),
                      "refusal": None if speech.status_code == 200 else speech.text[:200]})

        transcript = call("POST", "/openai/v1/audio/transcriptions",
                          files={"file": ("fixture.wav", _wav(7), "audio/wav")},
                          data={"model": "fixture-ears"})
        tbody = transcript.json() if transcript.status_code == 200 else {}
        claims.check("transcript-direct-answer",
                     transcript.status_code == 200 and tbody.get("text") == TRANSCRIPT,
                     "HTTP 200 with the engine's exact transcript text",
                     {"status": transcript.status_code,
                      "body": transcript.text[:200]})

        music = call("POST", "/openai/v1/audio/generate",
                     json={"type": "music", "prompt": prompt("music"),
                           "duration": 5, "seed": 11})
        claims.check("music-direct-answer",
                     music.status_code == 200 and len(music.content) > 100
                     and "audio" in music.headers.get("content-type", ""),
                     "HTTP 200 with native audio bytes and an audio content type",
                     {"status": music.status_code,
                      "content_type": music.headers.get("content-type"),
                      "bytes": len(music.content)})

        # --- Accepted picture job, card at each step, download --------------
        accepted = call("POST", "/gateway/v1/media/jobs/image-generations",
                        json={"model": "krea2-turbo", "prompt": prompt("picture-job")})
        card = accepted.json() if accepted.status_code in (200, 202) else {}
        job_id = card.get("job_id") or card.get("id") or ""
        claims.check("picture-job-accepted",
                     accepted.status_code in (200, 202)
                     and accepted.headers.get("location") == f"/gateway/v1/media/jobs/{job_id}"
                     and card.get("intent") == "image.generate"
                     and card.get("status") in ("queued", "running", "succeeded")
                     and bool(card.get("request_id")),
                     "202/200, Location of the job, image.generate card with request_id",
                     {"status": accepted.status_code,
                      "location": accepted.headers.get("location"),
                      "card": _shape(card)})
        final = wait_job(job_id) if job_id else {}
        assets = final.get("assets") or []
        claims.check("picture-job-finished-card",
                     final.get("status") == "succeeded"
                     and final.get("progress") == 100
                     and final.get("error") is None
                     and len(assets) == 1
                     and assets[0].get("media_type") == "image/png"
                     and bool(assets[0].get("asset_id"))
                     and bool(final.get("finished_at")),
                     "succeeded card, progress 100, no error, one image/png asset",
                     _shape(final))
        content = call("GET", f"/gateway/v1/media/jobs/{job_id}/content") if job_id else None
        cbody = content.json() if content is not None and content.status_code == 200 else {}
        cdata = (cbody.get("data") or [{}])[0]
        signed = cdata.get("asset_url") or cdata.get("url") or ""
        download = None
        if signed:
            if signed.startswith("http") and not signed.startswith(run.url + "/"):
                raise ValueError("the address of the picture leaves this gateway")
            download = httpx.get(signed if signed.startswith("http") else run.url + signed, trust_env=False, timeout=15)
        claims.check("picture-job-download",
                     content is not None and content.status_code == 200
                     and cbody.get("job_id") == job_id
                     and download is not None and download.status_code == 200
                     and download.content.startswith(b"\x89PNG"),
                     "content document naming the job and a signed URL serving the PNG "
                     "without an API key",
                     {"content_status": None if content is None else content.status_code,
                      "data_keys": sorted(cdata),
                      "download_status": None if download is None else download.status_code,
                      "bytes": 0 if download is None else len(download.content)})
        events = call("GET", f"/gateway/v1/media/jobs/{job_id}/events") if job_id else None
        ebody = events.json() if events is not None and events.status_code == 200 else {}
        claims.check("picture-job-events",
                     events is not None and events.status_code == 200
                     and ebody.get("job_id") == job_id
                     and isinstance(ebody.get("events"), list) and bool(ebody["events"]),
                     "events document for the job with at least one event",
                     {"status": None if events is None else events.status_code,
                      "keys": sorted(ebody),
                      "events": len(ebody.get("events") or [])})

        # --- Video job: queued card, progress fields, result, download -----
        video = call("POST", "/openai/v1/videos",
                     json={"model": "ltx-2.5", "prompt": prompt("video"),
                           "size": "960x512", "seconds": 2})
        vbody = video.json() if video.status_code in (200, 201, 202) else {}
        video_id = vbody.get("id") or ""
        claims.check("video-job-accepted",
                     video.status_code in (200, 201, 202)
                     and video_id.startswith("video_")
                     and vbody.get("object") == "video"
                     and vbody.get("status") in ("queued", "in_progress", "completed")
                     and vbody.get("error") is None,
                     "video object with video_ id, queued/in-progress status, no error",
                     {"status": video.status_code, "body": _shape(vbody)})
        vfinal = {}
        deadline = time.monotonic() + 40
        while video_id and time.monotonic() < deadline:
            response = call("GET", f"/openai/v1/videos/{video_id}")
            vfinal = response.json() if response.status_code == 200 else {}
            if vfinal.get("status") in ("completed", "failed"):
                break
            time.sleep(0.25)
        claims.check("video-job-finished-card",
                     vfinal.get("status") == "completed"
                     and vfinal.get("progress") == 100
                     and vfinal.get("error") is None
                     and vfinal.get("completed_at") is not None,
                     "completed video card, progress 100, completed_at set, no error",
                     _shape(vfinal))
        vcontent = call("GET", f"/openai/v1/videos/{video_id}/content") if video_id else None
        claims.check("video-job-download",
                     vcontent is not None and vcontent.status_code == 200
                     and len(vcontent.content) > 100
                     and "video" in vcontent.headers.get("content-type", ""),
                     "HTTP 200 video bytes with a video content type",
                     {"status": None if vcontent is None else vcontent.status_code,
                      "content_type": None if vcontent is None
                      else vcontent.headers.get("content-type"),
                      "bytes": 0 if vcontent is None else len(vcontent.content)})

        # --- Held job: queue wait, then cancel ------------------------------
        held = call("POST", "/gateway/v1/media/jobs/image-generations",
                    json={"model": "krea2-turbo", "prompt": prompt("held", HOLD)})
        hcard = held.json() if held.status_code in (200, 202) else {}
        held_id = hcard.get("job_id") or hcard.get("id") or ""
        waiting = {}
        for _ in range(100):  # the gateway asks the engine's queue every few seconds
            _, waiting = job_card(held_id) if held_id else (None, {})
            if waiting.get("phase") == "making" or not held_id:
                break
            time.sleep(0.25)
        claims.check("held-job-waits",
                     waiting.get("status") == "running" and waiting.get("phase") == "making"
                     and waiting.get("progress") in (None, *range(1, 100)),
                     "a running card while the engine holds the work, "
                     "no invented progress",
                     _shape(waiting))
        early = call("GET", f"/gateway/v1/media/jobs/{held_id}/content") if held_id else None
        claims.check("held-job-content-not-ready",
                     early is not None and early.status_code == 409,
                     "HTTP 409 while the job has not finished",
                     {"status": None if early is None else early.status_code})
        # A job behind the held one ends at once. The held one keeps the engine until the engine is done, then ends too.
        def cancel(jid):
            return call("POST", f"/gateway/v1/media/jobs/{jid}/cancel", json={"reason": "fixture"})

        behind = call("POST", "/gateway/v1/media/jobs/image-generations",
                      json={"model": "krea2-turbo", "prompt": prompt("behind")})
        behind_id = behind.json().get("job_id", "") if behind.status_code == 202 else ""
        answer = cancel(behind_id)
        _, bcard = job_card(behind_id)
        claims.check("cancelled-while-it-waits",
                     answer.status_code == 200 and bcard.get("status") == "canceled" and not bcard.get("assets"),
                     "HTTP 200 and at once a canceled card with no file",
                     {"cancel_status": answer.status_code, "card": _shape(bcard)})
        answer = cancel(held_id)
        _, asked = job_card(held_id)
        claims.check("cancelled-while-it-runs",
                     answer.status_code == 202 and asked.get("cancel_requested") is True
                     and asked.get("status") == "running" and not asked.get("assets"),
                     "HTTP 202 and a running card that says the cancellation was asked for",
                     {"cancel_status": answer.status_code, "card": _shape(asked)})
        engine.held = False
        cfinal = wait_job(held_id, timeout=20)
        claims.check("cancelled-job",
                     cfinal.get("status") == "canceled" and not cfinal.get("assets"),
                     "the card ends as canceled with no file once the engine is done",
                     _shape(cfinal))

        # --- Failures: for good, and for the moment -------------------------
        def failed_job(kind, behaviour="ok", then=lambda jid: None):
            response = call("POST", "/gateway/v1/media/jobs/image-generations",
                            json={"model": "krea2-turbo",
                                  "prompt": prompt(kind, behaviour)})
            card0 = response.json() if response.status_code in (200, 202) else {}
            jid = card0.get("job_id") or card0.get("id") or ""
            then(jid)
            return jid, wait_job(jid, timeout=45) if jid else {}

        fail_id, failed = failed_job("fail-forever", FAIL_FOREVER)
        claims.check("failed-job-for-good",
                     failed.get("status") == "failed"
                     and isinstance(failed.get("error"), str) and bool(failed["error"])
                     and FAIL_FOREVER not in json.dumps(failed)
                     and "error_code" in failed and "error_category" in failed
                     and "retryable" in failed
                     and not (failed.get("assets") or []),
                     "failed card with a caller-safe error sentence and typed "
                     "error_code/error_category/retryable, no assets, no prompt echo",
                     _shape(failed))
        fcontent = call("GET", f"/gateway/v1/media/jobs/{fail_id}/content") if fail_id else None
        claims.check("failed-job-content",
                     fcontent is not None and fcontent.status_code == 409,
                     "HTTP 409 for the content of a failed job",
                     {"status": None if fcontent is None else fcontent.status_code})

        def comes_back(jid):
            for _ in range(40):
                seen = call("GET", f"/gateway/v1/media/jobs/{jid}/events").text
                if '"retry"' in seen:
                    break
                time.sleep(0.25)
            engine.open()

        engine.close()
        _, once = failed_job("engine-restarts", then=comes_back)
        claims.check("failed-job-for-the-moment",
                     once.get("status") == "succeeded" and once.get("attempt_number") == 2
                     and len(once.get("previous_attempts") or []) == 1 and len(once.get("assets") or []) == 1,
                     "the second try succeeds: one picture, attempt 2, and the first attempt on the card",
                     _shape(once))

        # --- The person's Library and Jobs ----------------------------------
        library = run.client.get("/me/api/media", params={"limit": 100})
        lbody = library.json() if library.status_code == 200 else {}
        items = lbody.get("assets") or []
        kinds = {str(item.get("kind") or "") for item in items}
        media_types = {str(item.get("media_type") or "") for item in items}
        claims.check("library-list",
                     library.status_code == 200
                     and lbody.get("scope") == "me"
                     and any("image" in kind or "image" in media
                             for kind, media in zip(kinds, media_types))
                     and all(item.get("asset_id") for item in items),
                     "own Library list (scope me) holding the made picture",
                     {"status": library.status_code, "keys": sorted(lbody),
                      "items": len(items), "kinds": sorted(kinds),
                      "media_types": sorted(media_types)})
        picture_item = next((item for item in items
                             if item.get("job_id") == job_id), None)
        detail = (run.client.get(f"/me/api/media/{picture_item['asset_id']}")
                  if picture_item else None)
        dbody = detail.json() if detail is not None and detail.status_code == 200 else {}
        asset = dbody.get("asset") or {}
        claims.check("library-item-details",
                     detail is not None and detail.status_code == 200
                     and asset.get("asset_id") == (picture_item or {}).get("asset_id")
                     and asset.get("job_id") == job_id
                     and "prompt" in asset and "metadata_note" in asset
                     and "remarks" not in asset and "remark" not in asset
                     and "comments" not in asset,
                     "item detail tied to its job, with kept prompt and metadata "
                     "note; the product has no remarks field",
                     {"status": None if detail is None else detail.status_code,
                      "keys": sorted(asset)})
        download_info = (run.client.get(
            f"/me/api/media/{picture_item['asset_id']}/download")
            if picture_item else None)
        dl = download_info.json() if download_info is not None \
            and download_info.status_code == 200 else {}
        claims.check("library-item-download",
                     download_info is not None and download_info.status_code == 200
                     and bool(dl.get("download_url")),
                     "a download URL for the Library item",
                     {"status": None if download_info is None
                      else download_info.status_code, "keys": sorted(dl)})

        jobs = run.client.get("/me/api/jobs")
        jbody = jobs.json() if jobs.status_code == 200 else {}
        rows = jbody.get("jobs") or []
        by_id = {row.get("job_id"): row for row in rows}
        claims.check("jobs-list",
                     jobs.status_code == 200
                     and by_id.get(job_id, {}).get("status") == "succeeded"
                     and by_id.get(held_id, {}).get("status") == "canceled"
                     and by_id.get(fail_id, {}).get("status") == "failed"
                     and all("workflow" not in row and "backend" not in row
                             for row in rows),
                     "own Jobs list with the succeeded, canceled and failed cards "
                     "and no internal workflow/backend fields",
                     {"status": jobs.status_code, "rows": len(rows),
                      "statuses": sorted({str(row.get("status")) for row in rows})})
        one = run.client.get(f"/me/api/jobs/{job_id}") if job_id else None
        obody = one.json() if one is not None and one.status_code == 200 else {}
        claims.check("jobs-item-details",
                     one is not None and one.status_code == 200
                     and (obody.get("job") or {}).get("job_id") == job_id
                     and (obody.get("job") or {}).get("status") == "succeeded",
                     "one job's card by id in the person's Jobs",
                     {"status": None if one is None else one.status_code,
                      "keys": sorted(obody.get("job") or {})})
        missing = run.client.get("/me/api/jobs/mj_" + "0" * 32)
        claims.check("jobs-foreign-is-missing",
                     missing.status_code == 404,
                     "HTTP 404 for a job that is not the person's own",
                     {"status": missing.status_code})

        elapsed = time.monotonic() - started
        claims.check("journey-time", elapsed <= 90,
                     "journey within about 90 seconds",
                     f"{elapsed:.1f}s")
    finally:
        engine.close()
    return claims.failures
