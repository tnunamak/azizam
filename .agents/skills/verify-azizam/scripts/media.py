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
TRANSCRIPT = "The fixture recording {u} says hello."  # {u} from the uploaded file, unique to it
TRANSCRIPT_FAIL = "The fixture ears could not hear track 7: silence where speech was promised."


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
def _mp4(seed, width=960, height=512):
    """A short film that a player can open, at the size the graph asked for:
    the gateway looks into the file before it calls the job finished."""
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder, "clip.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={width}x{height}:rate=24:duration=2",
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
}


class Claims:
    def __init__(self, secrets):
        self.rows = []
        self.secrets = secrets

    def check(self, name, passed, expected, seen, known=False):
        seen = self._clean(seen)
        label = "PASS" if passed else "KNOWN" if known else "FAIL"
        print(f"{label} {PREFIX}/{name}"
              + ("" if passed else f": expected {expected}; saw {seen}"), flush=True)
        self.rows.append((name, bool(passed) or known))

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
        self.graphs = []      # every graph the gateway sent, in order
        self.requests = []    # (method, path, body text) for voice routes
        self.made = {}        # filename -> exact bytes this engine made
        self.uploads = {}     # filename -> exact bytes the gateway uploaded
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
            with self.lock:
                self.requests.append((method, path, text))
            handler.reply(200, _wav(_seed(text)), "audio/wav")
            return
        if method == "POST" and path == "/v1/audio/transcriptions":
            with self.lock:
                self.requests.append((method, path, text))
            if "fixture-fail" in text:
                handler.reply(400, {"error": {"message": TRANSCRIPT_FAIL,
                                              "type": "invalid_request_error",
                                              "code": "fixture_cannot_hear"}})
                return
            part = raw.split(b"\r\n\r\n", 1)[-1]
            part = part.rsplit(b"\r\n--", 1)[0]
            unique = hashlib.sha256(part).hexdigest()[:10]
            with self.lock:
                self.made_transcript = TRANSCRIPT.replace("{u}", unique)
            handler.reply(200, {"text": self.made_transcript})
            return
        if method == "POST" and path == "/upload/image":
            name = "fixture-" + uuid.uuid4().hex + ".png"
            with self.lock:
                self.uploads[name] = raw
            handler.reply(200, {"name": name, "subfolder": "", "type": "input"})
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
                self.graphs.append(graph)
                self.prompts[prompt_id] = {
                    "behaviour": self.behaviour(text), "text": text, "graph": graph,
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
            if name.endswith("clip.mp4"):
                width, height = self._asked_size(name)
                data = make(_seed(name), width, height)
            else:
                data = make(_seed(name))
            with self.lock:
                self.made[name] = data
            handler.reply(200, data, media)
            return
        handler.reply(404, {"error": {"message": "fixture route missing"}})

    def _asked_size(self, filename):
        """The width and height the graph for this film asked the engine for."""
        prompt_id = filename.split("_")[0]
        row = self.prompts.get(prompt_id) or {}
        graph = row.get("graph") or {}
        found = {}
        for node in graph.values():
            inputs = node.get("inputs") or {}
            title = ((node.get("_meta") or {}).get("title") or "").lower()
            for key in ("width", "height"):
                if key in title and isinstance(inputs.get("value"), int):
                    found[key] = inputs["value"]
                value = inputs.get(key)
                if isinstance(value, int):
                    found[key] = value
        return found.get("width", 960), found.get("height", 512)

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

        def wait_job(job_id, timeout=90):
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
        made_picture = next((data_bytes for name, data_bytes in engine.made.items()
                             if name.endswith("picture.png")), b"")
        claims.check("picture-direct-answer",
                     picture.status_code == 200 and decoded == made_picture and bool(decoded)
                     and isinstance(body.get("created"), int),
                     "HTTP 200, created time and the exact PNG bytes the engine made",
                     {"status": picture.status_code, "keys": sorted(body),
                      "data_keys": sorted(data), "png_bytes": len(decoded),
                      "made_bytes": len(made_picture)})
        graph_text = json.dumps(engine.graphs[-1]) if engine.graphs else ""
        claims.check("picture-direct-engine",
                     prompts["picture-directok"] in graph_text,
                     "the engine received the exact prompt that was asked",
                     "prompt in graph" if prompts["picture-directok"] in graph_text else "prompt missing")

        speech_text = prompt("speech")
        speech = call("POST", "/openai/v1/audio/speech",
                      json={"model": "fixture-voice", "voice": "alloy", "input": speech_text,
                            "response_format": "wav"})
        speech_asked = json.loads(engine.requests[-1][2]) if engine.requests else {}
        claims.check("speech-direct-engine",
                     speech_asked.get("input") == speech_text
                     and speech_asked.get("model") == "fixture-voice",
                     "the engine received the exact words and model that were asked",
                     {k: speech_asked.get(k) for k in ("model", "voice", "response_format")})
        claims.check("speech-direct-answer",
                     speech.status_code == 200
                     and speech.content == _wav(_seed(engine.requests[-1][2]))
                     and "audio" in speech.headers.get("content-type", ""),
                     "HTTP 200 with the exact WAV bytes the engine made",
                     {"status": speech.status_code,
                      "content_type": speech.headers.get("content-type"),
                      "refusal": None if speech.status_code == 200 else speech.text[:200]})

        recording = _wav(7)
        transcript = call("POST", "/openai/v1/audio/transcriptions",
                          files={"file": ("fixture.wav", recording, "audio/wav")},
                          data={"model": "fixture-ears", "language": "en"},
                          headers={**auth, "X-Azizam-Tag": "verify-" + uuid.uuid4().hex})
        tbody = transcript.json() if transcript.status_code == 200 else {}
        # The transcript is made from the uploaded file itself, so it is
        # unique to this recording; the engine must have got that file.
        heard = engine.requests[-1][2] if engine.requests else ""
        claims.check("transcript-direct-answer",
                     transcript.status_code == 200
                     and tbody.get("text") == getattr(engine, "made_transcript", None)
                     and "fixture-ears" in heard,
                     "HTTP 200 with the exact transcript of this recording, model named to the engine",
                     {"status": transcript.status_code,
                      "body": transcript.text[:200]})
        # A transcription that fails explains itself: to the caller, and in
        # the record a person opens afterwards.
        failed_hearing = call("POST", "/openai/v1/audio/transcriptions",
                              files={"file": ("fixture-fail.wav", recording, "audio/wav")},
                              data={"model": "fixture-ears"},
                              headers={**auth, "X-Azizam-Tag": "verify-" + uuid.uuid4().hex})
        fbody = failed_hearing.json() if failed_hearing.headers.get(
            "content-type", "").startswith("application/json") else {}
        # The engine can echo private input. Only the gateway's own words
        # belong here, followed by the history notice if the file was kept.
        reason = "The speech engine could not detect speech in the audio."
        error = fbody.get("error") or {}
        message = error.get("message", "")
        claims.check("transcript-failure-says-why",
                     failed_hearing.status_code == 400 and error.get("cause") == "no_speech"
                     and (message == reason or message.startswith(reason + " The recording is kept "))
                     and "fixture ears" not in json.dumps(fbody),
                     reason, {"status": failed_hearing.status_code, "message": message})
        try:
            hearing_row = run.record(failed_hearing)
            hearing_receipt = hearing_row["receipt"]
        except Exception:
            hearing_receipt = {}
        failure = (hearing_receipt.get("stt") or {}).get("failure") or {}
        claims.check("transcript-failure-in-activity",
                     hearing_receipt.get("status") == "failed"
                     and failure.get("cause") == "no_speech" and failure.get("person") == reason
                     and "fixture ears" not in json.dumps(hearing_receipt),
                     reason, {"status": hearing_receipt.get("status"), "failure": failure})

        music = call("POST", "/openai/v1/audio/generate",
                     json={"type": "music", "prompt": prompt("music"),
                           "duration": 5, "seed": 11})
        made_music = next((data_bytes for name, data_bytes in engine.made.items()
                           if name.endswith("music.flac")), b"")
        claims.check("music-direct-answer",
                     music.status_code == 200 and music.content == made_music and bool(made_music)
                     and "audio" in music.headers.get("content-type", ""),
                     "HTTP 200 with the exact audio bytes the engine made",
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

        # A song asked for as a job: the card holds the song, and the events a caller reads say that it is done.
        sent = call("POST", "/gateway/v1/media/jobs", json={"intent": "audio.generate", "request": {
            "type": "music", "prompt": prompt("music-job"), "duration": 5, "seed": 12}})
        song = sent.json() if sent.status_code in (200, 202) else {}
        song_id = song.get("job_id") or song.get("id") or ""
        song = wait_job(song_id) if song_id else {}
        told = call("GET", f"/gateway/v1/media/jobs/{song_id}/events").json().get("events") or [] if song_id else []
        claims.check("song-job-finished",
                     song.get("status") == "succeeded"
                     and [asset.get("media_type") for asset in song.get("assets") or []] == ["audio/flac"]
                     and [event.get("event_type") for event in told].count("completed") == 1,
                     "a succeeded card with one song, and one event that says completed",
                     {"accepted": sent.status_code, "events": told[-2:], "card": _shape(song) if song else sent.text[:300]})

        # --- Video job: queued card, progress fields, result, download -----
        video = call("POST", "/openai/v1/videos",
                     json={"model": "ltx-2.5", "prompt": prompt("video"),
                           "size": "720x1280", "seconds": 2})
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
        deadline = time.monotonic() + 90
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
        # Asked for 720x1280, the engine is asked for that shape (on its
        # grid: 704x1280), the card says so, and the film itself is that size.
        film_name = next((name for name in engine.made if name.endswith("clip.mp4")), "")
        asked_w, asked_h = engine._asked_size(film_name)
        asked, asked_h = [asked_w], [asked_h]
        claims.check("video-size-asked-of-engine",
                     (asked[0] if asked else None, asked_h[0] if asked_h else None) == (704, 1280),
                     "graph width 704 and height 1280 for a 720x1280 ask",
                     (asked[0] if asked else None, asked_h[0] if asked_h else None))
        vcontent = call("GET", f"/openai/v1/videos/{video_id}/content") if video_id else None
        def film_size(data):
            # The film's sample entry (after "stsd"; "avc1" is also a word in the
            # file's first bytes) holds width and height 28 bytes after its type.
            at = data.find(b"avc1", max(data.find(b"stsd"), 0))
            if at < 0 or len(data) < at + 32:
                return None
            import struct as _struct
            return _struct.unpack(">HH", data[at + 28:at + 32])
        claims.check("video-job-download",
                     vcontent is not None and vcontent.status_code == 200
                     and film_size(vcontent.content) == (704, 1280)
                     and "video" in vcontent.headers.get("content-type", ""),
                     "HTTP 200 film at exactly 704x1280, the asked 720x1280 on the engine grid",
                     {"status": None if vcontent is None else vcontent.status_code,
                      "content_type": None if vcontent is None
                      else vcontent.headers.get("content-type"),
                      "size": None if vcontent is None else film_size(vcontent.content),
                      "bytes": 0 if vcontent is None else len(vcontent.content)})

        # Saved beside other videos, a file must keep a name of its own.
        named = "" if vcontent is None else vcontent.headers.get("content-disposition", "")
        claims.check("video-has-its-own-name", bool(video_id) and video_id in named,
                     "a file name with the video's own id", named)

        # --- Held job: queue wait, then cancel ------------------------------
        held = call("POST", "/gateway/v1/media/jobs/image-generations",
                    json={"model": "krea2-turbo", "prompt": prompt("held", HOLD)})
        hcard = held.json() if held.status_code in (200, 202) else {}
        held_id = hcard.get("job_id") or hcard.get("id") or ""
        waiting = {}
        for _ in range(320):  # the gateway asks the engine's queue every few seconds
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
        as_person = {**run.csrf, "X-Azizam-User-Action": "1"}
        # The person sees the work of their app in the console and cancels it there.
        other = call("POST", "/gateway/v1/media/jobs/image-generations",
                     json={"model": "krea2-turbo", "prompt": prompt("other-screen")})
        other_id = other.json().get("job_id", "") if other.status_code == 202 else ""
        answer = run.client.post(f"/me/api/jobs/{other_id}/cancel", headers=as_person, json={})
        _, ocard = job_card(other_id)
        claims.check("cancelled-on-another-screen",
                     answer.status_code == 200 and ocard.get("status") == "canceled" and not ocard.get("assets"),
                     "HTTP 200 for the person who owns the app, and at once a canceled card",
                     {"cancel_status": answer.status_code, "card": _shape(ocard)})
        answer = cancel(held_id)
        _, asked = job_card(held_id)
        claims.check("cancelled-while-it-runs",
                     answer.status_code == 202 and asked.get("cancel_requested") is True
                     and asked.get("status") == "running" and not asked.get("assets"),
                     "HTTP 202 and a running card that says the cancellation was asked for",
                     {"cancel_status": answer.status_code, "card": _shape(asked)})
        engine.held = False
        cfinal = wait_job(held_id, timeout=90)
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
            return jid, wait_job(jid, timeout=90) if jid else {}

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


        # --- Look everywhere, then delete -----------------------------------
        import look as look_module
        # A file that the person deletes is gone, and one that they add again is back.
        def in_library(asset):
            listed = run.client.get("/me/api/media", params={"limit": 100}).json().get("assets") or []
            return [item["asset_id"] for item in listed if item.get("asset_id") == asset]
        photo = _png(9, 99, 199)
        def add_photo():
            return call("POST", "/v1/assets", files={"file": ("holiday.png", photo, "image/png")}).json().get("id")
        added = add_photo()
        first = in_library(added)
        gone = run.client.delete(f"/me/api/media/{added}", headers={**run.csrf, "X-Azizam-User-Action": "1"}).status_code
        after = in_library(added)
        again = add_photo()
        claims.check("added-deleted-added-again", (first, gone, after, in_library(again)) == ([added], 200, [], [again]),
                     "in the Library, then gone, then in the Library again",
                     {"first": len(first), "delete": gone, "after": len(after), "again": len(in_library(again))})
        def _pixel_mark(data):
            from PIL import Image
            import io as _io
            image = Image.open(_io.BytesIO(data)).convert("RGB")
            return (image.size, hashlib.sha256(image.tobytes()).hexdigest())
        rows = []
        look = look_module.Look(run, "look", rows)
        picture_asset = assets[0].get("asset_id") if assets else None
        # The exact picture this job's graph made: the engine prompt whose
        # text carries this job's unique prompt, not any picture it made.
        job_prompt = prompts.get("picture-jobok") or ""
        made_picture = next(
            (engine.made[name] for name in engine.made
             if name.endswith("picture.png")
             and job_prompt in (engine.prompts.get(name.split("_")[0]) or {}).get("text", "")),
            None)
        look.everywhere(final.get("request_id") or "", model="krea2-turbo",
                        app_id=run.first_app["id"], app_label=run.first_app["name"],
                        asset_id=picture_asset, media_type="image/png",
                        prompt=prompts.get("picture-jobok"), download=made_picture,
                        job_id=job_id,
                        fingerprint=_pixel_mark)
        for row in rows:
            claims.check(row["name"], row["ok"], row["expected"], row["saw"],
                         known=row.get("known", False))
        # The Library holds exactly the things that were made, no extras, in
        # the order the API lists them; each belongs to its own request.
        items = look.library()
        # Every Library item belongs to a job this journey made, and the
        # picture and the film are each there exactly once.
        made_jobs = {row.get("job_id") for row in
                     (run.client.get("/me/api/jobs").json().get("jobs") or [])}
        orphans = [item.get("asset_id") for item in items
                   if item.get("job_id") and item.get("job_id") not in made_jobs]
        films = [item for item in items if item.get("media_type") == "video/mp4"]
        claims.check("library-exact-set",
                     not orphans and len(films) == 1
                     and sum(1 for item in items if item.get("job_id") == job_id) == 1,
                     "no orphan Library items; the picture and film each exactly once",
                     {"orphans": orphans, "films": len(films),
                      "items": [(item.get("job_id"), item.get("media_type")) for item in items]})
        # Delete the film with its key: it leaves the Library and its
        # addresses stop serving it.
        video_items = [item for item in items if item.get("media_type") == "video/mp4"]
        deleted = call("DELETE", f"/openai/v1/videos/{video_id}") if video_id else None
        claims.check("video-delete-accepted",
                     deleted is not None and deleted.status_code in (200, 202, 204),
                     "the delete is accepted",
                     {"status": None if deleted is None else deleted.status_code,
                      "body": "" if deleted is None else deleted.text[:200]})
        rows = []
        look = look_module.Look(run, "look", rows)
        for item in video_items:
            look.gone(asset_id=item.get("asset_id"), video_id=video_id)
        if not video_items:
            look.gone(video_id=video_id)
        for row in rows:
            claims.check(row["name"], row["ok"], row["expected"], row["saw"],
                         known=row.get("known", False))

        elapsed = time.monotonic() - started
        claims.check("journey-time", elapsed <= 150,
                     "journey within about 150 seconds",
                     f"{elapsed:.1f}s")
    finally:
        engine.close()
    return claims.failures
