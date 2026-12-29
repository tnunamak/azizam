#!/usr/bin/env python3
"""Split one audio file into named parts, over an audio.cpp server that does ``task: "sep"``.

The wire is the one ``registry/protocols/audio-separate.yml`` describes:

    GET    /v1/models                       the models in the config file
    POST   /v1/separate                     multipart ``audio`` and ``model``; answers ``{"job": {"id"}}``
    GET    /v1/jobs/{id}                    ``{"state": queued|working|ready|failed, "stems": [part names], "error"?}``
    GET    /v1/jobs/{id}/stems/{part}       the part as FLAC; it is deleted once sent
    DELETE /v1/jobs/{id}                    cancel, or drop what is left

It exists because audio.cpp answers with every part as base64 inside one JSON body, which is far larger than a protocol
description may buffer. One separation runs at a time. The engine reads the converted WAV by path, so it must run on
this machine and be able to read ``work_dir``.

Config file (JSON)::

    {
      "port": 8040,
      "engine_url": "http://127.0.0.1:8041",
      "work_dir": "~/.cache/audio-separate",
      "free_memory": {"command": ["..."], "min_mb": 3000},
      "limits": {"max_upload_mb": 64, "max_seconds": 900, "max_queued": 4, "max_part_mb": 200,
                 "max_kept": 4, "keep_s": 3600, "engine_timeout_s": 1500},
      "models": [{"id": "two-parts", "upstream_id": "<id in the engine's config>", "sample_rate": 44100,
                  "parts": {"vocals": ["vocals"], "instruments": ["drums", "bass", "other"]}, "adds_up_db": 20}]
    }

``parts`` maps each part the caller gets to the engine outputs that add up to it. ``adds_up_db`` is optional, for a
model whose parts together are the whole song: what is left when the parts are taken from the song must be at least this
many dB quieter than the song, or the run fails. ``free_memory`` is optional: its
command prints the free memory in MiB, and a submit below ``min_mb`` is refused. Only ``port``, ``engine_url`` and
``models`` are required.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import http.client
import json
import mmap
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from python_multipart.multipart import MultipartParser, parse_options_header

LIMITS = {"max_upload_mb": 64, "max_seconds": 900, "max_queued": 4, "max_part_mb": 200, "max_kept": 4,
          "keep_s": 3600, "engine_timeout_s": 1500}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# Containers that hold audio. Playlist formats are left out: they can name other files on this machine.
INPUT_FORMATS = "wav,w64,mp3,flac,ogg,mov,matroska,aac,aiff,asf,caf,amr"
DECODE_STEP = 4 * 1024 * 1024  # a multiple of 4, so each slice of base64 decodes on its own

ENGINE_DOWN = "The separation engine is not running. Start it and try again."
SHORT_OF_MEMORY = "The separation engine is short of memory. Try again when other work has finished."
ENGINE_FAILED = "The separation engine could not separate this file."
ANSWER_TOO_BIG = "A separated part is larger than the size limit."
PARTS_INCOMPLETE = "The parts do not add up to the song, so some of the sound was lost. Nothing was saved."
SILENCE_DB = -60.0  # a song below this level has nothing to lose, and its rounding noise would look like a loss


class Refusal(Exception):
    """A plain sentence for the caller. It never holds a path or anything the engine said."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class Config:
    port: int
    engine_url: str
    models: dict[str, dict[str, Any]]
    limits: dict[str, float]
    work_dir: str | None = None
    ffmpeg: str = "ffmpeg"
    free_memory: dict[str, Any] | None = None


def load_config(path: str | os.PathLike[str]) -> Config:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    unknown = set(raw.get("limits") or {}) - set(LIMITS)
    if unknown:
        raise ValueError(f"unknown limits: {', '.join(sorted(unknown))}")
    models = {}
    for row in raw["models"]:
        parts = row["parts"]
        if not parts or not all(NAME.fullmatch(name) and sources for name, sources in parts.items()):
            raise ValueError(f"model {row['id']!r}: every part needs a name of letters, digits, - or _ and a source")
        models[str(row["id"])] = {"upstream_id": str(row.get("upstream_id") or row["id"]),
                                  "sample_rate": int(row["sample_rate"]), "parts": {k: list(v) for k, v in parts.items()},
                                  "adds_up_db": None if row.get("adds_up_db") is None else float(row["adds_up_db"])}
    if not models:
        raise ValueError("models must not be empty")
    work_dir = raw.get("work_dir")
    return Config(port=int(raw["port"]), engine_url=str(raw["engine_url"]).rstrip("/"), models=models,
                  limits={**LIMITS, **(raw.get("limits") or {})}, work_dir=os.path.expanduser(work_dir) if work_dir else None,
                  ffmpeg=str(raw.get("ffmpeg") or "ffmpeg"), free_memory=raw.get("free_memory"))


def ffmpeg(config: Config, *args: str) -> None:
    subprocess.run([config.ffmpeg, "-nostdin", "-v", "error", "-y", *args], check=True, timeout=600,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def to_wav(config: Config, source: Path, target: Path, rate: int) -> None:
    """Any input to a stereo 16-bit WAV at the model's rate, the only shape the engine reads."""
    seconds = config.limits["max_seconds"]
    try:
        # One second past the limit is enough to know the input is too long, however long it is.
        ffmpeg(config, "-protocol_whitelist", "file", "-format_whitelist", INPUT_FORMATS, "-i", str(source),
               "-map", "0:a:0", "-t", str(seconds + 1), "-ac", "2", "-ar", str(rate), "-c:a", "pcm_s16le", str(target))
        with wave.open(str(target), "rb") as handle:
            frames = handle.getnframes()
    except OSError:
        raise Refusal(503, "audio_processing_unavailable", "The audio could not be prepared on the server. Try again later.") from None
    except (subprocess.SubprocessError, wave.Error, EOFError):
        raise Refusal(400, "unreadable_audio", "The file could not be read as audio.") from None
    if not frames:
        raise Refusal(400, "unreadable_audio", "The file could not be read as audio.")
    if frames > seconds * rate:
        raise Refusal(413, "audio_too_long", f"The audio is too long. The limit is {seconds:g} seconds.")


@contextmanager
def engine_response(config: Config, path: str, body: bytes | None = None):
    """Bound the whole exchange, including a slow header or a single trickling read."""
    timeout = config.limits["engine_timeout_s"]
    if body is None:
        timeout = min(timeout, 5)
    deadline = time.monotonic() + timeout
    url = urlsplit(config.engine_url + path)
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = connection(url.hostname, url.port, timeout=timeout)
    try:
        conn.connect()
        # The response can own the socket after getresponse(), so retain it here.
        sock = conn.sock

        def interrupt() -> None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        timer = threading.Timer(remaining, interrupt)
        timer.daemon = True
        timer.start()
        try:
            conn.request("GET" if body is None else "POST", url.path, body,
                         {"Content-Type": "application/json"} if body is not None else {})
            with conn.getresponse() as response:
                yield response
            # A shutdown can look like an ordinary end of a close-delimited response.
            if time.monotonic() >= deadline:
                raise TimeoutError
        finally:
            timer.cancel()
    finally:
        conn.close()


def check_engine(config: Config) -> None:
    try:
        with engine_response(config, "/health") as answer:
            if not 200 <= answer.status < 300:
                raise Refusal(503, "engine_down", ENGINE_DOWN)
            answer.read(4096)
    except (OSError, http.client.HTTPException):
        raise Refusal(503, "engine_down", ENGINE_DOWN) from None
    check = config.free_memory
    if not check:
        return
    try:
        out = subprocess.run(check["command"], check=True, capture_output=True, text=True, timeout=10).stdout
        free = float(out.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        raise Refusal(503, "memory_unknown", "The free memory could not be checked, so nothing was started.") from None
    if free < float(check["min_mb"]):
        raise Refusal(503, "short_of_memory", SHORT_OF_MEMORY)


def run_engine(config: Config, upstream_id: str, wav: Path, answer: Path) -> None:
    """Ask the engine to separate ``wav`` and stream its (large) JSON answer to ``answer``."""
    body = json.dumps({"model": upstream_id, "request": {"audio": str(wav)}}).encode()
    # Room for eight full parts in base64.
    room = int(config.limits["max_part_mb"] * 1024 * 1024 * 8 * 4 / 3) + 65536
    try:
        with engine_response(config, "/v1/tasks/run", body) as response:
            if 200 <= response.status < 300:
                with answer.open("wb") as out:
                    while chunk := response.read(1024 * 1024):
                        room -= len(chunk)
                        if room < 0:
                            raise Refusal(502, "part_too_large", ANSWER_TOO_BIG)
                        out.write(chunk)
                return
            error = response.read(65536)
    except (OSError, http.client.HTTPException):
        raise Refusal(503, "engine_down", "The separation engine stopped answering.") from None
    else:
        try:
            kind = json.loads(error)["error"]["type"]
        except (ValueError, KeyError, TypeError):
            kind = None
        print(f"engine answered {response.status}", file=sys.stderr)
        if kind == "insufficient_memory":
            raise Refusal(503, "short_of_memory", SHORT_OF_MEMORY) from None
        raise Refusal(502, "engine_failed", ENGINE_FAILED) from None


def decode_outputs(answer: Path, folder: Path, max_bytes: float) -> dict[str, Path]:
    """Write each ``named_audio_outputs`` entry of the engine's answer to its own WAV.

    The answer can be hundreds of MB, so it is not parsed as it stands: the base64 strings are decoded straight from the
    mapped file in slices, and only what is left around them is read as JSON."""
    with answer.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        skeleton, spans, at = [], [], 0
        for match in re.finditer(rb'"audio"\s*:\s*"', data):
            end = data.find(b'"', match.end())
            if end < 0:
                raise ValueError("unterminated string")
            skeleton += [data[at:match.end()], str(len(spans)).encode()]
            spans.append((match.end(), end))
            at = end
        skeleton.append(data[at:])
        rows = json.loads(b"".join(skeleton))["named_audio_outputs"]
        ids = [str(item["id"]) for item in rows]
        if len(set(ids)) != len(ids):
            raise Refusal(502, "duplicate_part", "The separation engine returned the same audio part more than once.")
        outputs = {}
        for index, item in enumerate(rows):
            start, end = spans[int(item["audio"])]
            if (end - start) * 3 / 4 > max_bytes:
                raise Refusal(502, "part_too_large", ANSWER_TOO_BIG)
            path = folder / f"source-{index}.wav"
            with path.open("wb") as out:
                for position in range(start, end, DECODE_STEP):
                    out.write(base64.b64decode(data[position:min(position + DECODE_STEP, end)], validate=True))
            outputs[str(item["id"])] = path
    return outputs


def make_parts(config: Config, parts: dict[str, list[str]], outputs: dict[str, Path], folder: Path) -> dict[str, Path]:
    made = {}
    for index, (name, sources) in enumerate(parts.items()):
        if any(source not in outputs for source in sources):
            raise Refusal(502, "part_missing", f"The separation engine did not return everything the part '{name}' needs.")
        inputs = [arg for source in sources for arg in ("-i", str(outputs[source]))]
        mix = ["-filter_complex", f"amix=inputs={len(sources)}:normalize=0"] if len(sources) > 1 else []
        made[name] = folder / f"part-{index}.flac"
        ffmpeg(config, *inputs, *mix, "-c:a", "flac", "-sample_fmt", "s16", str(made[name]))
    return made


def check_parts_add_up(config: Config, song: Path, made: dict[str, Path], margin_db: float) -> None:
    """Refuse parts that lost some of the song. An engine can answer without an error and still drop most of a voice."""
    inputs = [arg for path in (song, *made.values()) for arg in ("-i", str(path))]
    parts = "".join(f"[{index}:a]" for index in range(1, len(made) + 1))
    graph = (f"[0:a]asplit[song][copy];[song]volumedetect@song[level];{parts}amix=inputs={len(made)}:normalize=0,"
             "aeval=-val(0)|-val(1)[taken];[copy][taken]amix=inputs=2:normalize=0,volumedetect@rest[left]")
    said = subprocess.run([config.ffmpeg, "-nostdin", "-hide_banner", "-nostats", *inputs, "-filter_complex", graph,
                           "-map", "[level]", "-f", "null", "-", "-map", "[left]", "-f", "null", "-"],
                          check=True, timeout=600, capture_output=True, text=True, errors="replace").stderr
    level = {name: float(value) for name, value in re.findall(r"volumedetect@(\w+) @ .*?mean_volume: (\S+) dB", said)}
    if level["song"] > SILENCE_DB and level["rest"] > level["song"] - margin_db:
        print(f"parts do not add up: song {level['song']} dB, left over {level['rest']} dB", file=sys.stderr)
        raise Refusal(502, "parts_incomplete", PARTS_INCOMPLETE)


@dataclass
class Job:
    id: str
    model: dict[str, Any]
    folder: Path
    state: str = "queued"
    parts: dict[str, Path] = field(default_factory=dict)
    error: str | None = None
    finished_at: float = 0.0
    canceled: bool = False


def hold(folder: Path) -> IO[str] | None:
    """Mark a folder as in use for as long as this process lives; None when another process uses it."""
    lock = open(folder / "in-use", "w")  # noqa: SIM115 - kept open: closing it gives the folder up
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None
    return lock


def remove_abandoned(work_dir: Path) -> None:
    """Delete the songs a killed server left behind. A folder without the mark is left alone: it may not be ours."""
    for folder in work_dir.glob("separate-*"):
        try:
            lock = hold(folder) if (folder / "in-use").is_file() else None
        except OSError:  # another account's folder, or one that is being removed
            continue
        if lock is not None:
            shutil.rmtree(folder, ignore_errors=True)
            lock.close()


class Jobs:
    """The queue, the one worker and the parts waiting to be fetched."""

    def __init__(self, config: Config) -> None:
        self.config = config
        if config.work_dir:
            Path(config.work_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
            remove_abandoned(Path(config.work_dir))
        # Marked before it gets the name another start looks for, so nobody sees it unmarked or not yet held.
        made = Path(tempfile.mkdtemp(prefix="new-", dir=config.work_dir)).resolve()
        self.held = hold(made)
        self.root = made.rename(made.with_name(f"separate-{made.name}"))
        self.lock = threading.Condition()
        self.jobs: dict[str, Job] = {}
        self.waiting: deque[Job] = deque()
        self.pending = 0  # accepted or uploading, and not finished
        self.stopping = threading.Event()
        threading.Thread(target=self._work, daemon=True).start()
        threading.Thread(target=self._sweep, daemon=True).start()

    def reserve(self) -> None:
        with self.lock:
            if self.pending >= 1 + self.config.limits["max_queued"]:
                raise Refusal(429, "queue_full", "The separation queue is full. Try again later.")
            self.pending += 1

    def release(self) -> None:
        with self.lock:
            self.pending -= 1

    def add(self, job: Job) -> None:
        with self.lock:
            self.jobs[job.id] = job
            self.waiting.append(job)
            self.lock.notify_all()

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.pop(job_id, None)
            if job is None:
                return False
            job.canceled = True
            queued, running = job in self.waiting, job.state == "working"
            if queued:
                self.waiting.remove(job)
                self.pending -= 1
        # A running separation cannot be stopped inside the engine; the worker drops its result when it returns.
        if not running:
            shutil.rmtree(job.folder, ignore_errors=True)
        return True

    def _work(self) -> None:
        while True:
            with self.lock:
                while not self.waiting and not self.stopping.is_set():
                    self.lock.wait()
                if self.stopping.is_set():
                    return
                job = self.waiting.popleft()
                job.state = "working"
            parts, error = {}, None
            try:
                parts = self._separate(job)
            except Refusal as refusal:
                error = refusal.message
            except Exception as exc:  # noqa: BLE001 - the job records that it failed; the service goes on
                print(f"separation failed: {type(exc).__name__}", file=sys.stderr)
                error = ENGINE_FAILED
            for leftover in job.folder.glob("*"):
                if leftover not in parts.values():
                    try:
                        leftover.unlink(missing_ok=True)
                    except OSError as exc:  # the job has its result all the same; its folder goes when the job does
                        print(f"a finished job's file could not be removed: {type(exc).__name__}", file=sys.stderr)
            with self.lock:
                job.parts, job.error = parts, error
                job.state, job.finished_at = ("failed" if error else "ready"), time.monotonic()
                self.pending -= 1
                finished = sorted((j for j in self.jobs.values() if j.finished_at), key=lambda j: j.finished_at)
                evicted = finished[:max(0, len(finished) - int(self.config.limits["max_kept"]))]
                for old in evicted:
                    del self.jobs[old.id]
                if job.canceled:
                    evicted.append(job)
            for old in evicted:
                shutil.rmtree(old.folder, ignore_errors=True)

    def _separate(self, job: Job) -> dict[str, Path]:
        answer = job.folder / "answer.json"
        run_engine(self.config, job.model["upstream_id"], job.folder / "input.wav", answer)
        if job.canceled:
            return {}
        outputs = decode_outputs(answer, job.folder, self.config.limits["max_part_mb"] * 1024 * 1024)
        answer.unlink()
        made = make_parts(self.config, job.model["parts"], outputs, job.folder)
        if job.model["adds_up_db"] is not None:
            check_parts_add_up(self.config, job.folder / "input.wav", made, job.model["adds_up_db"])
        return made

    def _sweep(self) -> None:
        keep = self.config.limits["keep_s"]
        while not self.stopping.wait(max(0.1, min(30.0, keep / 4))):
            with self.lock:
                old = [j for j in self.jobs.values() if j.finished_at and time.monotonic() - j.finished_at >= keep]
                for job in old:
                    del self.jobs[job.id]
            for job in old:
                shutil.rmtree(job.folder, ignore_errors=True)

    def close(self) -> None:
        with self.lock:
            self.stopping.set()
            self.lock.notify_all()
        shutil.rmtree(self.root, ignore_errors=True)


def read_upload(stream: Any, content_type: str, length: int, target: Path) -> str:
    """Stream the multipart body: the ``audio`` part to ``target``, the ``model`` field returned."""
    kind, options = parse_options_header(content_type)
    if kind != b"multipart/form-data" or b"boundary" not in options:
        raise Refusal(400, "invalid_request", "Send the audio and the model as multipart/form-data.")
    header = [bytearray(), bytearray()]
    part: dict[str, Any] = {"name": None}
    model, found = bytearray(), []
    with target.open("wb") as out:
        def on_header_end() -> None:
            if bytes(header[0]).lower() == b"content-disposition":
                part["name"] = parse_options_header(bytes(header[1]))[1].get(b"name")
            header[0].clear()
            header[1].clear()

        def on_part_data(data: bytes, start: int, end: int) -> None:
            if part["name"] == b"audio":
                found.append(True)
                out.write(data[start:end])
            elif part["name"] == b"model" and len(model) < 256:
                model.extend(data[start:end])

        parser = MultipartParser(options[b"boundary"], {
            "on_part_begin": lambda: part.update(name=None),
            "on_header_field": lambda data, start, end: header[0].extend(data[start:end]),
            "on_header_value": lambda data, start, end: header[1].extend(data[start:end]),
            "on_header_end": on_header_end,
            "on_part_data": on_part_data,
        })
        while length:
            chunk = stream.read(min(length, 65536))
            if not chunk:
                raise Refusal(400, "invalid_request", "The upload ended early.")
            length -= len(chunk)
            parser.write(chunk)
        parser.finalize()
    if not found:
        raise Refusal(400, "invalid_request", "The audio file is missing.")
    return model.decode("utf-8", "replace")


class Handler(BaseHTTPRequestHandler):
    server: "Server"
    timeout = 60

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", file=sys.stderr)

    def _json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse(self, refusal: Refusal) -> None:
        self._json(refusal.status, {"error": {"message": refusal.message, "code": refusal.code}})

    def _not_found(self) -> None:
        self._refuse(Refusal(404, "not_found", "Not found."))

    def _job_path(self) -> list[str]:
        pieces = self.path.strip("/").split("/")
        return pieces[2:] if pieces[:2] == ["v1", "jobs"] else []

    def do_GET(self) -> None:  # noqa: N802
        jobs = self.server.jobs
        if self.path == "/health":
            self._json(200, {"status": "ok"})
            return
        if self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": name, "object": "model"} for name in jobs.config.models]})
            return
        pieces = self._job_path()
        with jobs.lock:
            job = jobs.jobs.get(pieces[0]) if pieces else None
        if job is None:
            self._not_found()
        elif len(pieces) == 1:
            with jobs.lock:
                body = {"state": job.state, "stems": list(job.model["parts"]) if job.state == "ready" else []}
                if job.error:
                    body["error"] = {"message": job.error}
            self._json(200, body)
        elif len(pieces) == 3 and pieces[1] == "stems":
            self._send_part(job, pieces[2])
        else:
            self._not_found()

    def _send_part(self, job: Job, name: str) -> None:
        with self.server.jobs.lock:
            path = job.parts.pop(name, None)  # claimed, so it is sent once
        if path is None:
            self._not_found()
            return
        try:
            with path.open("rb") as handle:
                self.send_response(200)
                self.send_header("Content-Type", "audio/flac")
                self.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(handle, self.wfile)
        except OSError:
            with self.server.jobs.lock:
                job.parts[name] = path  # not delivered: still there until it expires
            raise
        path.unlink(missing_ok=True)

    def do_DELETE(self) -> None:  # noqa: N802
        pieces = self._job_path()
        if len(pieces) == 1 and self.server.jobs.cancel(pieces[0]):
            self._json(200, {"canceled": True})
        else:
            self._not_found()

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/separate":
            self._not_found()
            return
        jobs = self.server.jobs
        value = self.headers.get("content-length") or ""
        length = int(value) if value.isascii() and value.isdecimal() and len(value) < 16 else 0
        unread = length
        reserved, folder = False, None
        try:
            if not length:
                raise Refusal(400, "invalid_request", "Content-Length is required.")
            if length > jobs.config.limits["max_upload_mb"] * 1024 * 1024:
                raise Refusal(413, "file_too_large", "The audio file is too large.")
            jobs.reserve()
            reserved = True
            job_id = secrets.token_hex(16)
            folder = jobs.root / job_id
            folder.mkdir(mode=0o700)
            upload = folder / "upload"
            unread = 0
            model_id = read_upload(self.rfile, self.headers.get("content-type", ""), length, upload)
            model = jobs.config.models.get(model_id)
            if model is None:
                raise Refusal(400, "unknown_model", "Unknown model.")
            check_engine(jobs.config)
            to_wav(jobs.config, upload, folder / "input.wav", model["sample_rate"])
            upload.unlink()
            jobs.add(Job(job_id, model, folder))
            reserved, folder = False, None  # the queue owns both now
            self._json(200, {"job": {"id": job_id}})
        except Refusal as refusal:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)  # gone before the caller hears the answer
            # Take in what the caller is still sending, so it can read the answer instead of meeting a closed socket.
            remaining = min(unread, int(4 * jobs.config.limits["max_upload_mb"] * 1024 * 1024))
            while remaining > 0 and (chunk := self.rfile.read(min(remaining, 65536))):
                remaining -= len(chunk)
            self._refuse(refusal)
        except ValueError:
            self._refuse(Refusal(400, "invalid_request", "The upload is not valid multipart data."))
        finally:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
            if reserved:
                jobs.release()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config: Config) -> None:
        # Loopback only: there is no key on this wire.
        super().__init__(("127.0.0.1", config.port), Handler)
        self.jobs = Jobs(config)

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self.jobs.close()


def make_server(config: Config) -> Server:
    return Server(config)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, help="the JSON config file")
    server = make_server(load_config(parser.parse_args().config))
    stop = lambda *_: threading.Thread(target=server.close, daemon=False).start()  # noqa: E731
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(json.dumps({"event": "audio-separate-ready", "port": server.server_address[1]}), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
