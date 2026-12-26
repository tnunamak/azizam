"""A stand-in for the gateway's public API that makes tiny real clips, for the tests of ``engines/long_video_server.py``.

It speaks the few calls the service makes: run a workflow, read its job, its content and its asset, cancel, chat and
transcribe. Every clip is a real MP4 made by ffmpeg from the picture that was sent: a white box crosses it and is gone again
at both ends, so the first and the last frame are the picture. ``script`` says what the n-th order becomes instead.
"""
from __future__ import annotations

import email.parser
import email.policy
import json
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

FPS = 24
WORDS = {"scene": "A lamp on a table.", "moves": ["The light flickers softly.", "The lamp sways and rests."]}


def make_clip(picture: Path, target: Path, frames: int, width: int, height: int, kind: str = "good") -> None:
    """One clip of ``frames`` frames. ``kind``: good, frozen, elsewhere (does not come back), cut (one hard jump) or mute."""
    mute, kind = kind == "mute", "good" if kind == "mute" else kind
    last = frames - 1
    box = width // 4
    n = f"round(t*{FPS})"  # overlay's own n starts at 0 in some versions of ffmpeg and at 1 in others
    path = {"good": f"-{box}+{width // 2}*sin(PI*{n}/{last})", "frozen": f"-{box}", "elsewhere": f"-{box}+{width}*{n}/{last}*0.8",
            "cut": f"if(between({n},{frames // 2},{frames // 2 + 3}),0,-{width})"}[kind]
    size = f"{width if kind == 'cut' else box}x{height}"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-loop", "1", "-framerate", str(FPS), "-i", str(picture),
                    "-f", "lavfi", "-i", f"color=white:s={size}:r={FPS}", "-f", "lavfi", "-i", "sine=440:r=48000",
                    "-filter_complex", f"[0:v]scale={width}:{height}[p];[p][1:v]overlay=x='{path}':y=0:eval=frame[v]",
                    "-map", "[v]", *(() if mute else ("-map", "2:a")), "-frames:v", str(frames), "-t", f"{frames / FPS:.6f}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8", "-pix_fmt", "yuv420p", "-c:a", "aac", str(target)],
                   check=True)


class ClipGateway:
    def __init__(self) -> None:
        self.script: dict[int, str] = {}  # order number -> good | frozen | elsewhere | cut | mute | short | failed | down | late | slow | refused
        self.default = "good"
        self.orders: list[dict[str, Any]] = []
        self.jobs: dict[str, dict[str, Any]] = {}
        self.keys: dict[str, tuple[str, str]] = {}
        self.canceled: list[str] = []
        self.deleted: list[str] = []
        self.asked: list[dict[str, Any]] = []
        self.busy = 0  # answer 503 to this many calls first
        self.words: str | None = json.dumps(WORDS)
        self.heard = ""
        self.as_list = False  # answer the content as the list form with a signed address
        self.lock = threading.Lock()
        self.folder = tempfile.TemporaryDirectory()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                pass

            def answer(self, status: int, body: Any, kind: str = "application/json", **extra: str) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in {"Content-Type": kind, "Content-Length": str(len(data)), **extra}.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                self.wfile.write(data)

            def handle_one(self, method: str) -> None:
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                with outer.lock:
                    if outer.busy:
                        outer.busy -= 1
                        self.answer(503, {"error": "restarting"}, Retry_After="0")
                        return
                    if self.headers.get("authorization") != "Bearer test-key":
                        self.answer(401, {})
                        return
                    outer.route(self, method, self.path.split("?")[0], body)

            def do_GET(self) -> None:  # noqa: N802
                self.handle_one("GET")

            def do_POST(self) -> None:  # noqa: N802
                self.handle_one("POST")

            def do_DELETE(self) -> None:  # noqa: N802
                self.handle_one("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self) -> "ClipGateway":
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.folder.cleanup()

    def route(self, http: Any, method: str, path: str, body: bytes) -> None:
        pieces = path.strip("/").split("/")
        if method == "POST" and path.startswith("/gateway/v1/workflows/") and path.endswith("/run"):
            self.run(http, pieces[3], body)
        elif path.startswith("/gateway/v1/media/jobs/") and pieces[4] in self.jobs:
            job = self.jobs[pieces[4]]
            if pieces[5:] == ["cancel"]:
                self.canceled.append(job["id"])
                job["status"] = "canceled"
                http.answer(202, self.document(job))
            elif pieces[5:] == ["content"] and job["status"] == "succeeded":
                if self.as_list:
                    http.answer(200, {"object": "list", "data": [{
                        "asset_id": "vid_" + job["id"], "url": f"https://elsewhere.example/signed/{job['id']}?sig=1"}]})
                else:
                    http.answer(200, job["bytes"], "video/mp4", x_asset_id="vid_" + job["id"])
            else:
                if job["status"] == "queued":
                    job["status"] = "running"
                elif job["status"] == "running" and job["kind"] != "slow":
                    job["status"] = "failed" if job["kind"] in ("failed", "down", "late") else "succeeded"
                http.answer(200, self.document(job))
        elif method == "GET" and pieces[0] == "signed":
            http.answer(200, self.jobs[pieces[1]]["bytes"], "video/mp4")
        elif method == "DELETE" and path.startswith("/v1/assets/"):
            self.deleted.append(pieces[2])
            http.answer(200, {})
        elif path == "/v1/chat/completions":
            self.asked.append(json.loads(body))
            if self.words is None:
                http.answer(500, {})
            else:
                http.answer(200, {"choices": [{"message": {"content": f"Here it is:\n{self.words}"}}]})
        elif path == "/v1/audio/transcriptions":
            http.answer(200, {"text": self.heard})
        else:
            http.answer(404, {})

    @staticmethod
    def document(job: dict[str, Any]) -> dict[str, Any]:
        why = {"down": ("engine_unavailable", "upstream", True), "late": ("timeout", "timeout", True),
               "failed": ("upstream_error", "upstream", False)}.get(job["kind"])
        facts = dict(zip(("error_code", "error_category", "retryable"), why)) if why and job["status"] == "failed" else {}
        return {"id": job["id"], "job_id": job["id"], "status": job["status"], **facts}

    def run(self, http: Any, workflow: str, body: bytes) -> None:
        parsed = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + http.headers["content-type"].encode() + b"\r\n\r\n" + body)
        order: dict[str, Any] = {"workflow": workflow}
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
            http.answer(422, {"error": {"message": "private detail /srv/engine"}})
            return
        job = {"id": f"job-{number}", "status": "queued", "kind": kind, "bytes": b""}
        if kind in ("good", "frozen", "elsewhere", "cut", "mute", "short"):
            folder = Path(self.folder.name)
            picture, clip = folder / f"{number}.png", folder / f"{number}.mp4"
            picture.write_bytes(order["image"])
            make_clip(picture, clip, int(order["frames"]) - (4 if kind == "short" else 0), int(order["width"]), int(order["height"]),
                      "good" if kind == "short" else kind)
            job["bytes"] = clip.read_bytes()
        self.jobs[job["id"]] = job
        self.keys[once] = (job["id"], said)
        http.answer(202, self.document(job))
