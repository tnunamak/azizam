#!/usr/bin/env python3
"""Make one long video from one picture: many short clips, each kept, checked and made again when it is bad, then joined.

The wire is the one ``registry/protocols/video-compose.yml`` describes:

    GET    /v1/models                       the recipes this install offers
    POST   /v1/videos                       multipart ``image``, optional ``sound``, ``model`` (a recipe id), ``prompt``,
                                            ``seconds`` and ``seed``; answers ``{"job": {"id"}}``
    GET    /v1/jobs/{id}                    ``{"state": queued|working|ready|failed, "files": ["video"], "report", "error"?}``
    GET    /v1/jobs/{id}/files/video        the MP4, until it expires
    DELETE /v1/jobs/{id}                    cancel, and drop what was made

This service runs no model and holds no graphics card. Every clip is an ordinary job of the gateway, ordered over its public
API with an app key, so other people's jobs get their turn between two clips. What a recipe orders, how clips are checked and
what happens to a bad one is data in the recipe file; nothing here names an engine, a model or a workflow.

Every finished clip stays on disk until the video is done. A crash, a restart or a failed clip therefore costs one clip, and
the same request sent again after a failure goes on where it stopped.

Config file (JSON)::

    {
      "port": 8045,
      "gateway_url": "http://127.0.0.1:5000",
      "key_file": "<file with an app key of the gateway, mode 0600>",
      "work_dir": "~/.cache/long-video",
      "recipes": "<recipe file; the shipped one when absent>",
      "offer": ["<recipe id>", "..."],
      "limits": {"max_upload_mb": 64, "max_queued": 4, "keep_s": 172800, "clip_timeout_s": 7200, "patience_s": 21600,
                 "unwatched_s": 3600}
    }

Only ``port``, ``gateway_url``, ``key_file`` and ``work_dir`` are required. Without ``offer`` the service offers the recipes that
do not say ``"offered": false``: one with a licence that not everybody may use, or without a first good run, must be named.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import http.client
import json
import math
import os
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median
from typing import Any

from python_multipart.multipart import MultipartParser, parse_options_header

sys.path.insert(0, str(Path(__file__).resolve().parent))
import long_video_checks as checks  # noqa: E402 - a sibling file; this service is started by its path
import long_video_joins as joins  # noqa: E402
import long_video_words as word_rules  # noqa: E402

LIMITS = {"max_upload_mb": 64, "max_queued": 4, "keep_s": 172800, "clip_timeout_s": 7200, "patience_s": 21600,
          "unwatched_s": 3600}
RECIPES = Path(__file__).with_name("long_video_recipes.json")
FILES = {"image": "picture", "sound": "sound"}
FIELDS = ("model", "prompt", "seconds", "seed")
RESULT = "video"
MACHINE_MADE = "This video was made by a machine (generative AI)."
HOPELESS = 3  # so many places without one good clip: the picture does not suit the recipe, and more tries only cost hours
JOIN_AT_ONCE = 12  # clips in one ffmpeg graph; more are joined in groups first, so that memory does not grow with the length

GATEWAY_REFUSED = "Azizam refused to make a clip for this video. The recipe or the key of this service needs a look."
GATEWAY_GONE = "Azizam did not answer for too long. The finished clips are kept: send the same request again to go on."
ENGINE_GONE = "The engine that makes the clips was not there for too long. The finished clips are kept: send the same request again to go on."
STOPPED = "The video could not be made."
UNWATCHED = "Nobody asked for this video for too long, so the work stopped. The finished clips are kept: send the same request again to go on."


class Refusal(Exception):
    """A plain sentence for the caller. It never holds a path or anything another program said."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Canceled(Exception):
    pass


class Unwatched(Refusal):
    """Nobody asked for the job for ``unwatched_s``: its order was lost, or the gateway is gone."""


class Failed(Exception):
    """ffmpeg could not do a step."""


class ClipFailed(Exception):
    """The gateway took the clip and could not make it. Another try may work."""


class EngineGone(Exception):
    """The clip was never made, because the engine was away, full or stopped. That says nothing about the clip."""


# ---------------------------------------------------------------------------------------------------------- recipes


def _finite_number(value: Any) -> bool:
    """A JSON number that arithmetic can use: not a boolean, not NaN, not infinite."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _whole_number(value: Any) -> bool:
    """A frame count: a JSON integer, never a boolean or a fraction."""
    return isinstance(value, int) and not isinstance(value, bool)


def load_recipes(path: Path) -> dict[str, dict[str, Any]]:
    """The recipes by id. A recipe that could not run is refused here, not in the middle of an hour of work."""
    recipes = {}
    for number, recipe in enumerate(json.loads(path.read_text(encoding="utf-8"))["recipes"], 1):
        ident = recipe.get("id")
        if not isinstance(ident, str) or not ident.strip():
            raise ValueError(f"recipe number {number}: id must be a name that is not blank")
        if ident in recipes:
            raise ValueError(f"recipe {ident!r}: id is used by more than one recipe")
        where, clip, join = f"recipe {ident!r}", recipe["clip"], recipe["join"]
        kind = recipe.get("kind", "loop")
        if kind not in ("loop", "shots"):
            raise ValueError(f"{where}: kind is loop or shots")
        fps = clip.get("fps")
        if not _finite_number(fps) or fps <= 0:
            raise ValueError(f"{where}: clip.fps must be a positive finite number")
        frames = clip["frames"]
        if not isinstance(frames, list) or not all(_whole_number(count) for count in frames):
            raise ValueError(f"{where}: clip.frames must be a list of whole numbers")
        skip = join.get("skip_frames", 0)
        if not _whole_number(skip) or skip < 0:
            raise ValueError(f"{where}: join.skip_frames must be a whole number, zero or more")
        if not _whole_number(join.get("shared_frames")):
            raise ValueError(f"{where}: join.shared_frames must be a whole number")
        even = join.get("even_sound_db", 0)
        if not _finite_number(even) or even < 0:
            raise ValueError(f"{where}: join.even_sound_db must be a finite number, zero or more")
        lift = join.get("lift_sound")
        if lift is not None and (not isinstance(lift, dict) or set(lift) != {"from_db", "to_db", "most_db"}
                                 or not all(_finite_number(value) for value in lift.values())
                                 or not lift["from_db"] < lift["to_db"] <= 0 < lift["most_db"]):
            raise ValueError(f"{where}: join.lift_sound holds from_db, to_db and most_db: from_db below to_db, most_db above zero")
        level = join.get("level_sound")
        if level is not None and (not isinstance(level, dict) or set(level) != {"from_lufs", "to_lufs", "most_db", "peak_db"}
                                  or not all(_finite_number(value) for value in level.values())
                                  or not level["from_lufs"] < level["to_lufs"] <= 0 < level["most_db"]
                                  or not 20 * math.log10(0.0625) <= level["peak_db"] <= 0):
            raise ValueError(f"{where}: join.level_sound holds from_lufs, to_lufs, most_db and peak_db: "
                             "from_lufs below to_lufs, most_db above zero, peak_db from -24.08 to zero")
        if lift is not None and level is not None:
            raise ValueError(f"{where}: join.lift_sound and join.level_sound cannot be used together")
        # Cutting the rest at a join is opt-in data: both numbers, or neither, and without them joins are as they were.
        most_cut, join_limit = join.get("most_cut_frames"), join.get("join_limit")
        if (most_cut is None) != (join_limit is None):
            raise ValueError(f"{where}: join.most_cut_frames and join.join_limit go together")
        if most_cut is not None and (not _whole_number(most_cut) or most_cut < 0):
            raise ValueError(f"{where}: join.most_cut_frames must be a whole number, zero or more")
        if join_limit is not None and (not _finite_number(join_limit) or join_limit <= 0):
            raise ValueError(f"{where}: join.join_limit must be a positive finite number")
        seconds = recipe["seconds"]
        if "min" in seconds:
            low = seconds["min"]
            if (isinstance(low, bool) or not isinstance(low, (int, float)) or not math.isfinite(low)
                    or not 0 < low <= seconds["default"] <= seconds["max"]):
                raise ValueError(f"{where}: seconds.min must be positive and no greater than the default or maximum")
        if recipe["sound"] not in ("none", "required", "optional"):
            raise ValueError(f"{where}: sound is none, optional or required")
        if recipe["sound"] != "none" and not clip.get("sound_input"):
            raise ValueError(f"{where}: a recipe that takes a sound names the clip's sound_input")
        if (not recipe["sizes"] or not frames
                or min(frames) - skip <= max(2 * join["shared_frames"], join["shared_frames"] + 4 * (most_cut or 0))):
            raise ValueError(f"{where}: needs sizes, and clips longer than their joins")
        if kind == "loop" and join["shared_frames"] < 1:
            raise ValueError(f"{where}: two clips share at least one frame, the picture itself")
        if kind == "loop":
            wrong = word_rules.check_data(recipe["words"])
            if wrong:
                raise ValueError(f"{where}: {wrong}")
            if recipe["words"].get("hears") and "{words}" not in recipe["words"].get("said", ""):
                raise ValueError(f"{where}: a recipe that hears the words says where they go")
        for place, rule in enumerate(recipe["checks"]):
            if rule["measure"] not in checks.MEASURES and rule["measure"] != "words_heard":
                raise ValueError(f"{where}: unknown measure {rule['measure']!r}")
            if "min" not in rule and "max" not in rule:
                raise ValueError(f"{where}: the check {rule['measure']!r} has no limit")
            for bound in ("min", "max"):
                if bound in rule and not _finite_number(rule[bound]):
                    raise ValueError(f"{where}: checks[{place}].{bound} of the check {rule['measure']!r} must be a finite number")
            if "min" in rule and "max" in rule and rule["min"] > rule["max"]:
                raise ValueError(f"{where}: checks[{place}].min of the check {rule['measure']!r} is greater than its max")
        if recipe["bad_clip"]["then"] == "reuse" and recipe["sound"] != "none":
            raise ValueError(f"{where}: a clip made to one part of a sound cannot stand in for another part")
        if recipe["bad_clip"]["then"] not in ("reuse", "best", "fail"):
            raise ValueError(f"{where}: bad_clip.then is reuse, best or fail")
        if kind == "shots":
            import long_video_shots  # noqa: PLC0415 - the shots recipe is checked beside the maker that runs it
            long_video_shots.check_recipe(recipe, where)
        recipes[ident] = recipe
    return recipes


@dataclass(frozen=True)
class Config:
    port: int
    gateway_url: str
    key: str
    work_dir: Path
    recipes: dict[str, dict[str, Any]]
    limits: dict[str, float]
    ffmpeg: str = "ffmpeg"
    poll_s: float = 3.0


def load_config(path: str | os.PathLike[str]) -> Config:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    unknown = set(raw.get("limits") or {}) - set(LIMITS)
    if unknown:
        raise ValueError(f"unknown limits: {', '.join(sorted(unknown))}")
    recipes = load_recipes(Path(os.path.expanduser(raw["recipes"])) if raw.get("recipes") else RECIPES)
    offered = raw.get("offer") or [name for name, recipe in recipes.items() if recipe.get("offered", True)]
    if not offered or set(offered) - set(recipes):
        raise ValueError(f"offer names recipes that do not exist: {sorted(set(offered) - set(recipes))}")
    key = Path(os.path.expanduser(raw["key_file"])).read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError("key_file is empty")
    return Config(port=int(raw["port"]), gateway_url=str(raw["gateway_url"]).rstrip("/"), key=key,
                  work_dir=Path(os.path.expanduser(raw["work_dir"])), recipes={name: recipes[name] for name in offered},
                  limits={**LIMITS, **(raw.get("limits") or {})}, ffmpeg=str(raw.get("ffmpeg") or "ffmpeg"),
                  poll_s=float(raw.get("poll_s") or 3.0))


# ---------------------------------------------------------------------------------------------------------- gateway


def multipart(fields: dict[str, Any], files: dict[str, Path]) -> tuple[bytes, str]:
    boundary = secrets.token_hex(16)
    body = bytearray()
    for name, value in fields.items():
        text = value if isinstance(value, str) else json.dumps(value)
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{text}\r\n'.encode()
    kinds = {".png": "image/png", ".wav": "audio/wav", ".mp4": "video/mp4"}
    for name, path in files.items():
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}{path.suffix}"\r\n'
                 f"Content-Type: {kinds[path.suffix]}\r\n\r\n").encode() + path.read_bytes() + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"


class Gateway:
    """The few calls of the gateway's public API this service makes. A busy or restarting gateway is waited for."""

    def __init__(self, config: Config, stop) -> None:
        self.config, self.stop = config, stop

    def _pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.stop()
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))

    def call(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None,
             *, patient: bool = True, timeout: float = 600) -> tuple[Any, bytes]:
        """``(headers, body)`` of a 2xx answer. A signed URL from the gateway is followed at the configured address."""
        parts = urllib.parse.urlsplit(path)
        url = self.config.gateway_url + parts.path + (f"?{parts.query}" if parts.query else "")
        give_up, wait = time.monotonic() + self.config.limits["patience_s"], self.config.poll_s
        while True:
            self.stop()
            request = urllib.request.Request(url, data=body, method=method, headers={
                "Authorization": f"Bearer {self.config.key}", **(headers or {})})
            try:
                with urllib.request.urlopen(request, timeout=timeout) as answer:
                    return answer.headers, answer.read()
            except urllib.error.HTTPError as error:
                after = error.headers.get("Retry-After") or ""
                error.close()
                if error.code not in (408, 425, 429, 500, 502, 503, 504):
                    print(f"gateway answered {error.code} to {method} {parts.path}", file=sys.stderr)
                    raise Refusal(502, "gateway_refused", GATEWAY_REFUSED) from None
                wait = max(wait, float(after)) if after.isdecimal() else wait
            except (OSError, http.client.HTTPException):
                pass
            if not patient or time.monotonic() + wait > give_up:
                raise Refusal(503, "gateway_gone", GATEWAY_GONE)
            self._pause(wait)
            wait = min(wait * 2, 60.0)

    def json(self, method: str, path: str, value: Any = None, **options: Any) -> Any:
        body = None if value is None else json.dumps(value).encode()
        return json.loads(self.call(method, path, body, {"Content-Type": "application/json"}, **options)[1])

    def run(self, workflow: str, fields: dict[str, Any], files: dict[str, Path], target: Path, *, once: str) -> None:
        """Order one workflow run and keep its one file. ``once`` makes a repeated order the same job, never a second one."""
        body, kind = multipart(fields, files)
        path = f"/gateway/v1/workflows/{urllib.parse.quote(workflow, safe='')}/run"
        job = json.loads(self.call("POST", path, body, {"Content-Type": kind, "Idempotency-Key": once})[1])
        address = f"/gateway/v1/media/jobs/{urllib.parse.quote(str(job.get('job_id') or job['id']), safe='')}"
        end = time.monotonic() + self.config.limits["clip_timeout_s"]
        try:
            while job["status"] not in ("succeeded", "failed", "canceled"):
                if job["status"] == "queued":  # other people's work comes first; that is not the clip's time
                    end = time.monotonic() + self.config.limits["clip_timeout_s"]
                elif time.monotonic() > end:
                    raise ClipFailed("timeout")
                self._pause(self.config.poll_s)
                job = self.json("GET", address)
        except (Canceled, ClipFailed, Unwatched):
            try:
                urllib.request.urlopen(urllib.request.Request(  # noqa: S310 - the configured gateway
                    self.config.gateway_url + address + "/cancel", data=b"{}", method="POST",
                    headers={"Authorization": f"Bearer {self.config.key}", "Content-Type": "application/json"}), timeout=30).close()
            except (OSError, http.client.HTTPException):
                pass
            raise
        if job["status"] == "failed" and job.get("error_category") == "timeout":
            raise ClipFailed("timeout")  # the engine had the clip and was too slow: a try, or a clip that is always too slow never ends
        if job["status"] == "canceled" or (job["status"] == "failed" and (
                job.get("retryable") is True or job.get("error_category") == "capacity")):
            raise EngineGone(str(job.get("error_code") or job["status"]))
        if job["status"] != "succeeded":
            raise ClipFailed(job["status"])
        headers, content = self.call("GET", address + "/content")
        asset = headers.get("x-asset-id")
        if headers.get_content_type() == "application/json":
            row = json.loads(content)["data"][0]
            asset, content = row.get("asset_id"), self.call("GET", row["url"])[1]
        partial = target.with_suffix(".part")
        partial.write_bytes(content)
        partial.replace(target)
        if asset:  # the clip lives here now; the person's Library gets the finished video only
            try:
                self.call("DELETE", f"/v1/assets/{urllib.parse.quote(asset, safe='')}", patient=False, timeout=30)
            except Refusal:
                pass

    def words(self, model: str, ask: str, picture: Path) -> str:
        """What a model that sees pictures answers to ``ask``; empty when it cannot, because a recipe has words of its own."""
        image = "data:image/png;base64," + base64.b64encode(picture.read_bytes()).decode()
        try:
            answer = self.json("POST", "/v1/chat/completions", {"model": model, "messages": [{"role": "user", "content": [
                {"type": "text", "text": ask}, {"type": "image_url", "image_url": {"url": image}}]}]}, patient=False)
            return str(answer["choices"][0]["message"]["content"] or "")
        except (Refusal, ValueError, KeyError, IndexError, TypeError):
            return ""

    def heard(self, model: str, sound: Path, **options: Any) -> str:
        """What a model hears in ``sound``."""
        body, kind = multipart({"model": model, "response_format": "json"}, {"file": sound})
        return str(json.loads(self.call("POST", "/v1/audio/transcriptions", body, {"Content-Type": kind},
                                        **options)[1]).get("text") or "")


# -------------------------------------------------------------------------------------------------------------- work


@dataclass
class Job:
    id: str
    folder: Path
    recipe_id: str
    state: str = "queued"
    error: str | None = None
    finished_at: float = 0.0
    canceled: threading.Event = field(default_factory=threading.Event)
    asked_at: float = field(default_factory=time.monotonic)  # the last time somebody asked how it goes

    def save(self) -> None:
        write_json(self.folder / "job.json", {"id": self.id, "recipe": self.recipe_id, "state": self.state, "error": self.error,
                                              "finished_at": self.finished_at})

    def note(self) -> None:
        """``save`` for the worker: a full disk must not end the one thread that does all jobs."""
        try:
            self.save()
        except OSError as error:
            print(f"the state of a job was not written: {error}", file=sys.stderr)


@dataclass(frozen=True)
class Part:
    """``frames`` frames of a file, after its first ``skip``; ``gain`` in dB for its sound, None when it has none or when the
    given sound is heard instead."""

    path: Path
    skip: int
    frames: int
    gain: float | None


def write_json(path: Path, value: Any) -> None:
    partial = path.with_suffix(".part")
    partial.write_text(json.dumps(value, indent=1, ensure_ascii=False), encoding="utf-8")
    partial.replace(path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


class Maker:
    """Makes the video of one job folder. Every step first looks for its own result there, so a second run goes on."""

    def __init__(self, config: Config, job: Job, recipe: dict[str, Any], stop) -> None:
        self.config, self.folder, self.recipe = config, job.folder, recipe
        self.stop = stop
        self.gateway = Gateway(config, stop)
        self.request = read_json(self.folder / "request.json")
        self.fps = float(recipe["clip"]["fps"])
        self.shared = int(recipe["join"]["shared_frames"])
        self.skip = int(recipe["join"].get("skip_frames", 0))  # the first frames of a clip that a model never gets right
        self.pictures = checks.Pictures()  # the picture at the canvas size, read once for every clip and try of this job

    def ffmpeg(self, *args: str) -> None:
        """One step of ffmpeg. A cancel or a stop of the service ends it at once."""
        self.stop()
        step = subprocess.Popen([self.config.ffmpeg, "-nostdin", "-v", "error", "-y", *args], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            while True:
                try:
                    if step.wait(timeout=0.25):
                        raise Failed(f"ffmpeg ended with {step.returncode}")
                    return
                except subprocess.TimeoutExpired:
                    self.stop()
        finally:
            if step.poll() is None:
                step.kill()
                step.wait()

    def make(self) -> Path:
        plan = read_json(self.folder / "plan.json") or self._plan()
        clips, waiting = plan["clips"], []
        for index, clip in enumerate(clips):
            if clip["use"] is not None or self._clip(plan, index):
                continue
            if self.recipe["bad_clip"]["then"] != "reuse":
                self._settle(plan, index)
                continue
            waiting.append(index)  # the clip that can stand in for this one may still come
            if len(waiting) >= HOPELESS and not self._good(plan) and not any(self._usable(clips[one]) for one in waiting):
                break  # and the first of them ends the job below
        good = sum(clip["use"] is not None for clip in clips)
        # A repeat of a good clip is seen less than a fault, but only so many: after that a part keeps its own best try, faults named.
        repeated = [index for index in waiting if not self._usable(clips[index])]
        most = int(len(clips) * self.recipe["bad_clip"].get("most_repeated", 1 / 3))
        if len(repeated) > most and (good or len(repeated) < len(waiting)):
            raise Refusal(502, "too_few_clips", f"Only {good} of {len(clips)} parts could be made well enough, and the rest would repeat "
                          "them. The good parts are kept: send the same request again to go on.")
        own = sorted((index for index in waiting if index not in repeated), key=lambda index: min(self._usable(clips[index])))
        if self._good(plan):  # the worst of them are repeats too, as far as the limit allows
            own = own[:max(0, len(own) - (most - len(repeated)))]
        for index in own:
            self._settle(plan, index, own=True)
        for index in waiting:
            if clips[index]["use"] is None:
                self._settle(plan, index)
        return self._join(plan)

    @staticmethod
    def _good(plan: dict[str, Any]) -> list[dict[str, Any]]:
        return [clip for clip in plan["clips"] if clip["use"] and not clip.get("stand_in") and not clip.get("with_faults")]

    @staticmethod
    def _usable(clip: dict[str, Any]) -> list[tuple[int, int]]:
        """The tries without a hard fault, as (number of faults, number of the try)."""
        return [(len(one["faults"]), number) for number, one in enumerate(clip["tries"]) if not any(f["hard"] for f in one["faults"])]

    # -- plan

    def _plan(self) -> dict[str, Any]:
        width, height = self._canvas()
        self.ffmpeg("-i", str(self.folder / "picture"), "-frames:v", "1", "-vf",
                    f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{height},setsar=1",
                    str(self.folder / "start.png"))
        lengths = sorted(length - self.skip for length in self.recipe["clip"]["frames"])  # what a clip adds is what is kept
        if (self.folder / "sound").is_file():
            self._stereo(self.folder / "sound", self.folder / "sound.wav")
            frames = checks.cut_points(checks.quiet_curve(self.config.ffmpeg, self.folder / "sound.wav"), lengths,
                                       fps=self.fps, overlap=self.shared)
        else:
            wanted, longest = round(self.request["seconds"] * self.fps), lengths[-1]
            # Count what the joins may cut, so the ordered length is still reached when every join rests: that can
            # mean one clip more, or more than one when the recipe allows cutting a lot at each join.
            count = joins.clips_needed(wanted, longest, self.shared, int(self.recipe["join"].get("most_cut_frames") or 0))
            frames = [longest] * count
        chance = random.Random(self.request["seed"])
        scene, moves = self._words(len(frames))
        note = word_rules.wish_note(self.recipe["words"], self.request["prompt"] or "")
        clips, start = [], 0
        for index, length in enumerate(frames):
            clips.append({"start": start, "kept": length, "frames": length + self.skip, "prompt": self.recipe["words"]["prompt"].format(
                scene=scene, move=moves[index % len(moves)], said="{said}"), "seed": chance.randrange(2**32), "tries": [], "use": None})
            start += length - self.shared
        plan = {"width": width, "height": height, "clips": clips, **({"words_note": note} if note else {})}
        write_json(self.folder / "plan.json", plan)
        return plan

    def _stereo(self, source: Path, target: Path) -> None:
        """The sound as 48 kHz stereo, as loud as it was. ffmpeg's own step from one channel to two takes 3 dB away."""
        self.ffmpeg("-i", str(source), "-map", "0:a:0", "-ar", "48000", "-c:a", "pcm_s16le", str(target))
        with wave.open(str(target)) as sound:
            channels = sound.getnchannels()
        if channels != 2:
            mixed = target.with_suffix(".two.wav")
            self.ffmpeg("-i", str(target), *(("-af", "pan=stereo|c0=c0|c1=c0") if channels == 1 else ("-ac", "2")), str(mixed))
            mixed.replace(target)

    def _canvas(self) -> tuple[int, int]:
        """The recipe's size whose shape is nearest to the picture's."""
        try:
            said = checks._run(self.config.ffmpeg, "-i", str(self.folder / "picture"), "-frames:v", "1", "-vf", "showinfo",
                               "-f", "null", "-").stderr
            width, height = map(int, re.search(rb" s:(\d+)x(\d+) ", said).groups())
        except (checks.Unreadable, AttributeError):
            raise Refusal(400, "unreadable_picture", "The picture could not be read.") from None
        return tuple(min(self.recipe["sizes"], key=lambda size: abs(size[0] / size[1] - width / height)))

    def _words(self, count: int) -> tuple[str, list[str]]:
        """The scene and one small move per clip.

        From a model that sees the picture, checked by kind when the recipe holds kinds; else the recipe's own
        words, as before. A wish that would break the loop is not put in the words; the caller notes that.
        """
        words, wish = self.recipe["words"], self.request["prompt"] or ""
        scene, moves = words["scene"], list(dict.fromkeys(words["moves"]))
        note = word_rules.wish_note(words, wish)
        if words.get("model"):
            ask = words["ask"].replace("{count}", str(count)).replace("{wish}", wish or words["no_wish"])
            if "{kinds}" in ask:
                ask = ask.replace("{kinds}", word_rules.kinds_text(words))
            answer = word_rules.read_answer(self.gateway.words(words["model"], ask, self.folder / "start.png"))
            cleaned = word_rules.clean(words, answer, count, wish)
            if cleaned:
                return cleaned
            if answer and "kinds" not in words:  # a recipe without kinds keeps the old answer shape
                proposed_scene, proposed_moves = answer.get("scene"), answer.get("moves")
                if (isinstance(proposed_scene, str) and proposed_scene.strip()
                        and isinstance(proposed_moves, list) and proposed_moves
                        and all(isinstance(move, str) and move.strip() for move in proposed_moves)):
                    return (" ".join(proposed_scene.split()),
                            list(dict.fromkeys(" ".join(move.split()) for move in proposed_moves)))
        return " ".join(part for part in (None if note else wish, scene) if part), moves

    # -- one clip

    def _clip(self, plan: dict[str, Any], index: int) -> bool:
        """Make clip ``index`` until one passes. False: none of the tries did, and the recipe says what happens now."""
        clip, rule = plan["clips"][index], self.recipe["bad_clip"]
        give_up, wait = time.monotonic() + self.config.limits["patience_s"], self.config.poll_s
        while clip["use"] is None:
            number = len(clip["tries"])
            if number >= rule["tries"]:
                return False
            seed = (clip["seed"] + number) % 2**32
            target = self.folder / f"clip-{index:03}-{number}.mp4"
            try:
                if not target.is_file():
                    self._order(plan, clip, seed, target, f"{self.request['token']}-{index}-{number}" + (
                        f"-{clip['waits']}" if clip.get("waits") else ""))
                faults = self._faults(plan, clip, target)
            except EngineGone as gone:
                clip["waits"] = clip.get("waits", 0) + 1  # the next order needs a key of its own; the old one is that dead job
                write_json(self.folder / "plan.json", plan)
                print(f"clip {index + 1} waits for the engine: {gone}", file=sys.stderr)
                if time.monotonic() + wait > give_up:
                    raise Refusal(503, "engine_gone", ENGINE_GONE) from None
                self.gateway._pause(wait)
                wait = min(wait * 2, 60.0)
                continue
            except (ClipFailed, checks.Unreadable) as error:
                target.unlink(missing_ok=True)
                faults = [{"measure": "made", "hard": True, "value": None, "says": f"the clip was not made ({type(error).__name__})"}]
            clip["tries"].append({"seed": seed, "faults": faults})
            if not faults:
                clip["use"] = target.name
            elif self._good(plan):  # some movements a model overdoes with every seed: the next try asks for one that worked
                asked = [other["prompt"] for other in plan["clips"]]
                beside = {plan["clips"][at]["prompt"] for at in (index - 1, index + 1) if 0 <= at < len(plan["clips"])}
                good = [other["prompt"] for other in self._good(plan)]
                clip["prompt"] = min([one for one in good if one not in beside] or good, key=asked.count)
            write_json(self.folder / "plan.json", plan)
        return True

    def _said(self, plan: dict[str, Any], clip: dict[str, Any], part: Path) -> str:
        """The sentence with the words of this clip's part of the sound; kept, because a repeated order must be the same one."""
        words = self.recipe["words"]
        if "said" not in clip:
            try:
                # Asked once: a clip can be made without the words, so it does not wait for them.
                heard = " ".join(self.gateway.heard(words["hears"], part, patient=False, timeout=120).split())
            except (Refusal, ValueError, AttributeError):
                heard = ""  # nobody here can listen; the clip still gets the sound itself
            clip["said"] = words["said"].replace("{words}", heard) if heard else ""
            write_json(self.folder / "plan.json", plan)
        return clip["said"]

    def _order(self, plan: dict[str, Any], clip: dict[str, Any], seed: int, target: Path, once: str) -> None:
        spec, files, said = self.recipe["clip"], {}, ""
        for name in spec["picture_inputs"]:
            files[name] = self.folder / "start.png"
        if (self.folder / "sound.wav").is_file():
            part = target.with_suffix(".wav")
            length, begin = clip["frames"] / self.fps, (clip["start"] - self.skip) / self.fps
            quiet = f"adelay={-begin * 1000:.3f}:all=1," if begin < 0 else ""
            self.ffmpeg("-i", str(self.folder / "sound.wav"), "-af",
                        f"atrim=start={max(0.0, begin):.6f},asetpts=PTS-STARTPTS,{quiet}apad=whole_dur={length:.6f},atrim=end={length:.6f}",
                        str(part))
            files[spec["sound_input"]] = part
            said = self._said(plan, clip, part) if self.recipe["words"].get("hears") else ""
        fields = {**spec["inputs"], "prompt": clip["prompt"].replace("{said}", said), "seed": seed, "frames": clip["frames"],
                  "width": plan["width"], "height": plan["height"]}
        self.gateway.run(spec["workflow"], fields, files, target, once=once)
        for number, step in enumerate(self.recipe.get("after_each_clip") or []):
            done = target.with_name(f"{target.stem}-after{number}.mp4")
            self.gateway.run(step["workflow"], dict(step["inputs"]), {step["video_input"]: target}, done, once=f"{once}-{number}")
            done.replace(target)

    def _faults(self, plan: dict[str, Any], clip: dict[str, Any], path: Path) -> list[dict[str, Any]]:
        seen = checks.Clip(path, self.folder / "start.png", plan["width"], plan["height"], self.config.ffmpeg, self.skip,
                           sound_span=(self.skip / self.fps, (clip["frames"] - self.skip) / self.fps), pictures=self.pictures)
        found: list[dict[str, Any]] = []
        if len(seen.all_frames) != clip["frames"]:  # everything after this counts in frames, so no recipe can waive it
            return [{"measure": "frames", "hard": True, "value": len(seen.all_frames), "says": "the clip has the wrong length"}]
        for rule in self.recipe["checks"]:
            if rule["measure"] == "words_heard":
                sound = path.with_suffix(".heard.wav")
                self.ffmpeg("-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "16000", str(sound))
                value = checks.word_error("", self.gateway.heard(rule["model"], sound))
                sound.unlink()
            else:
                value = checks.MEASURES[rule["measure"]](seen)
            clip.setdefault("measured", {})[rule["measure"]] = value
            if value is not None and not rule.get("min", float("-inf")) <= value <= rule.get("max", float("inf")):
                found.append({"measure": rule["measure"], "hard": bool(rule.get("hard")), "value": round(value, 3), "says": rule["says"]})
        return found

    def _settle(self, plan: dict[str, Any], index: int, *, own: bool = False) -> None:
        """No try passed. A clip that starts and ends on the picture can stand in for another; a clip made to a sound cannot.
        ``own``: keep the part's own best try, whose faults the report names."""
        clip, then = plan["clips"][index], self.recipe["bad_clip"]["then"]
        usable, good = self._usable(clip), self._good(plan)
        if not good and not usable:
            good = [other for other in plan["clips"] if other.get("with_faults")]
        if then == "reuse" and good and not own:
            used = [other["use"] for other in plan["clips"]]  # the least repeated one, and of those the farthest away
            other = min(good, key=lambda other: (used.count(other["use"]), -abs(other["start"] - clip["start"])))
            clip.update(use=other["use"], frames=other["frames"], kept=other["kept"], stand_in=True)
        if clip["use"] is None and then != "fail" and usable:
            chosen = min(usable)[1]
            clip.update(use=f"clip-{index:03}-{chosen}.mp4", with_faults=[fault["says"] for fault in clip["tries"][chosen]["faults"]])
        if clip["use"] is None:
            raise Refusal(502, "clip_failed", f"Part {index + 1} of {len(plan['clips'])} could not be made well enough after "
                          f"{len(clip['tries'])} tries. The good parts are kept: send the same request again to go on.")
        write_json(self.folder / "plan.json", plan)

    # -- the whole

    def _gains(self, plan: dict[str, Any]) -> list[float | None]:
        """Each clip's own sound moved towards the middle loudness of all, by no more than ``even_sound_db``; silence stays.
        None is a clip without a sound. Only the sound that ``_merge`` keeps of a clip is measured, from the same frames: a
        click in the first ``skip_frames``, which nobody hears, must not make the rest of the clip quieter.
        With ``lift_sound`` the whole video is then made louder by one step, as far as no clip's peak passes -1 dB: a model can
        make a stream that nobody hears. A video quieter than ``from_db`` holds only room noise and is left alone."""
        most = float(self.recipe["join"].get("even_sound_db", 0))
        measured = [checks.Clip(self.folder / clip["use"], self.folder / "start.png", plan["width"], plan["height"],
                                self.config.ffmpeg, sound_span=(self.skip / self.fps, clip["kept"] / self.fps))
                    for clip in plan["clips"]]
        loud = [checks.sound_mean_db(clip) for clip in measured]
        heard = [value for value in loud if value is not None and value > -70]
        gains = []
        for clip, value in zip(measured, loud):
            if value is None or value <= -70:
                gains.append(None if value is None else 0.0)
                continue
            gain = max(-most, min(most, median(heard) - value))
            if gain > 0:
                peak = checks.sound_peak_db(clip)
                gain = min(gain, max(0.0, -peak)) if peak is not None else 0.0
            gains.append(gain)
        lift = self.recipe["join"].get("lift_sound")
        if lift and heard and lift["from_db"] <= median(heard) < lift["to_db"]:
            peaks = [(checks.sound_peak_db(clip) or 0.0) + gain for clip, gain in zip(measured, gains) if gain is not None]
            step = max(0.0, min(lift["most_db"], lift["to_db"] - median(heard), -1.0 - max(peaks)))
            gains = [None if gain is None else gain + step for gain in gains]
        return gains

    def _level_joined(self, partial: Path) -> None:
        """Measure the audio actually joined, then lift it in one audio-only pass.
        The limiter compensates its look-ahead latency; the caller still checks frames and audio length afterwards."""
        level = self.recipe["join"].get("level_sound")
        if level is None:
            return
        self.stop()
        measured = checks._run(self.config.ffmpeg, "-v", "info", "-i", str(partial), "-map", "0:a:0",
                               "-vn", "-af", "ebur128=framelog=verbose", "-f", "null", "-")
        self.stop()
        values = re.findall(r"(?m)^\s*I:\s*([-+]?(?:\d+(?:\.\d+)?|inf|nan))\s+LUFS", measured.stderr.decode(errors="replace"))
        if not values:
            raise Failed("ffmpeg did not report the joined sound's integrated loudness")
        loudness = float(values[-1])
        # EBU R128's absolute gate is -70 LUFS: silence has no useful measured level.
        if not math.isfinite(loudness) or loudness <= -70 or loudness < level["from_lufs"]:
            return
        gain = max(0.0, min(level["most_db"], level["to_lufs"] - loudness))
        limit = 10 ** (level["peak_db"] / 20)
        leveled = self.folder / "joined-level.mp4"  # the join's existing finally block removes it on failure
        self.ffmpeg("-i", str(partial), "-map", "0:v:0", "-map", "0:a:0", "-map_metadata", "0",
                    "-af", f"volume={gain:.6f}dB,alimiter=limit={limit:.9f}:level=false:latency=true",
                    *self.recipe["join"]["encode"], "-c:v", "copy", str(leveled))
        leveled.replace(partial)

    def _join(self, plan: dict[str, Any]) -> Path:
        """One MP4. Neighbours share ``shared_frames`` frames, which are blended; so is the sound a model made with its clip."""
        try:
            return self._joined(plan)
        finally:  # a few GB, also when a step failed
            for path in self.folder.glob("joined-*"):
                path.unlink(missing_ok=True)

    def _joined(self, plan: dict[str, Any]) -> Path:
        join, done = self.recipe["join"], self.folder / "video.mp4"
        given = self.folder / "sound.wav"
        # With a given sound the length must not change, so nothing is cut there, whatever the recipe says. Without
        # one, a recipe may cut the rest at each join; a clip's own sound is cut with its picture, because the part
        # below carries the same skip and frame count for both in ``_merge``.
        cuts = [] if given.is_file() else self._cuts_to_length(plan)
        clips = plan["clips"]
        # A given sound is all that is heard: the clips' own sound is not measured, and the groups below carry silence.
        gains = [None] * len(clips) if given.is_file() else self._gains(plan)
        parts = []
        for index, (clip, gain) in enumerate(zip(clips, gains)):
            before = cuts[index - 1].right if cuts and index else 0
            after = cuts[index].left if index < len(cuts) else 0
            parts.append(Part(self.folder / clip["use"], self.skip + before, clip["kept"] - before - after, gain))
        if cuts:
            plan["joins"] = [{"join": index + 1, "rest_before": cut.rest_before, "rest_after": cut.rest_after,
                              "cut": [cut.left, cut.right], "meeting": round(cut.meeting, 3)}
                             for index, cut in enumerate(cuts)]
            write_json(self.folder / "plan.json", plan)
        level = 0
        while len(parts) > JOIN_AT_ONCE:  # lossless in between
            groups = [parts[at:at + JOIN_AT_ONCE] for at in range(0, len(parts), JOIN_AT_ONCE)]
            parts = [self._merge(plan, group, self.folder / f"joined-{level}-{number}.mkv",
                                 ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-c:a", "pcm_s16le"])
                     for number, group in enumerate(groups)]
            level += 1
        partial = self.folder / "video.part.mp4"
        frames = self._merge(plan, parts, partial, [*join["encode"], "-metadata", f"comment={self._remark()}"],
                             given if given.is_file() else None).frames
        self._level_joined(partial)
        made = checks.small_frames(self.config.ffmpeg, partial, 16, 16, kind="gray")
        sound = len(checks.quiet_curve(self.config.ffmpeg, partial)) * 0.02
        if len(made) != frames or abs(sound - frames / self.fps) > 0.1:
            raise Failed(f"the joined video has {len(made)} frames and {sound:.2f} s of sound, not {frames} frames")
        partial.replace(done)
        return done

    def _cuts_to_length(self, plan: dict[str, Any]) -> list[joins.Cut]:
        """The cuts, after leaving out the clips the ordered length turned out not to need.

        The plan counts the most every join may cut. When the joins rest less than that, whole clips are over, and
        any may go, because each starts and ends on the picture: a repeat or one with faults first, else the last.
        """
        rests: dict[tuple[str, int], tuple[list[bytes], joins.Rest]] = {}
        cuts = self._cuts(plan, rests)
        if self.recipe["join"].get("most_cut_frames") is None:
            return cuts
        wanted = round(self.request["seconds"] * self.fps)
        while (gone := joins.clip_to_leave_out(plan["clips"])) is not None:
            fewer = {**plan, "clips": plan["clips"][:gone] + plan["clips"][gone + 1:]}
            fewer_cuts = self._cuts(fewer, rests)
            shown = sum(clip["kept"] for clip in fewer["clips"]) - self.shared * (len(fewer["clips"]) - 1)
            if shown - sum(cut.left + cut.right for cut in fewer_cuts) < wanted:
                break
            plan["clips"], cuts = fewer["clips"], fewer_cuts
        return cuts

    def _cuts(self, plan: dict[str, Any], measured: dict[tuple[str, int], tuple[list[bytes], joins.Rest]]) -> list[joins.Cut]:
        """The cut at each join, measured on the clips as kept; empty when the recipe does not cut rests.

        A clip that cannot be measured here is not a reason to lose a video that would have joined as before: then
        nothing is cut at any join, and the report carries no joins, as it did before rests were cut.
        """
        join, clips = self.recipe["join"], plan["clips"]
        if join.get("most_cut_frames") is None or len(clips) < 2:
            return []
        try:
            for clip in clips:
                if (clip["use"], clip["kept"]) in measured:
                    continue
                seen = checks.Clip(self.folder / clip["use"], self.folder / "start.png", plan["width"],
                                   plan["height"], self.config.ffmpeg, self.skip, pictures=self.pictures)
                frames = seen.frames[:clip["kept"]]
                # The picture the clips were made from; a join called without a plan has none on disk, and then the
                # clip's first kept frame, which rests on that picture, stands in for it.
                picture = seen.picture if (self.folder / "start.png").is_file() else frames[0]
                measured[(clip["use"], clip["kept"])] = (frames, joins.measure_rest(frames, picture, float(join["join_limit"])))
        except (checks.Unreadable, IndexError):
            return []
        cuts = []
        for left, right in zip(clips, clips[1:]):
            left_frames, left_rest = measured[(left["use"], left["kept"])]
            right_frames, right_rest = measured[(right["use"], right["kept"])]
            cuts.append(joins.choose_cut(left_frames, left_rest, right_frames,
                                         right_rest, most_cut=int(join["most_cut_frames"]),
                                         limit=float(join["join_limit"]), shared=self.shared))
        return cuts

    def _remark(self) -> str:
        """What the file says about itself: a machine made it, and which parts show the same clip as another."""
        again = ", ".join(map(str, self.report().get("repeated_parts") or ()))
        return MACHINE_MADE + (f" These parts repeat another part: {again}." if again else "")

    def _merge(self, plan: dict[str, Any], parts: list["Part"], target: Path, encode: list[str], given: Path | None = None) -> "Part":
        """Join ``parts`` into ``target``. Frames are counted, not timed, so the time stamps of a clip cannot shift anything."""
        share, args, graph = self.shared / self.fps, [], []
        for number, part in enumerate(parts):
            length, skipped = part.frames / self.fps, part.skip / self.fps
            args += ["-threads", "2", "-i", str(part.path)]
            graph.append(f"[{number}:v]trim=start_frame={part.skip}:end_frame={part.skip + part.frames},setpts=N/({self.fps:g}*TB),"
                         f"fps={self.fps:g},scale={plan['width']}:{plan['height']},setsar=1,format=yuv420p,settb=AVTB[v{number}]")
            if given is None:
                silent = part.gain is None  # a clip that came without sound gets silence, and the video goes on
                graph.append((f"anullsrc=r=48000:cl=stereo," if silent else f"[{number}:a]aresample=48000,aformat=channel_layouts=stereo,"
                              f"volume={part.gain:.2f}dB,atrim=start={skipped:.6f},asetpts=PTS-STARTPTS,apad=whole_dur={length:.6f},")
                             + f"atrim=end={length:.6f}[a{number}]")
        video, sound, frames = "v0", "a0", parts[0].frames
        for number, part in enumerate(parts[1:], 1):
            graph.append(f"[{video}][v{number}]xfade=transition=fade:duration={share:.6f}:offset={(frames - self.shared) / self.fps:.6f}[x{number}]")
            video, frames = f"x{number}", frames + part.frames - self.shared
            if given is None:
                graph.append(f"[{sound}][a{number}]acrossfade=d={share:.6f}:c1=qsin:c2=qsin[y{number}]")
                sound = f"y{number}"
        if given is not None:  # the picture ends half a second after the last sample, however long the clips came out
            args += ["-i", str(given)]
            with wave.open(str(given)) as heard:
                ends = math.ceil(heard.getnframes() * self.fps / heard.getframerate() + self.fps / 2)
            if ends > frames:  # the clips ended too early: their last frame stays on screen
                graph.append(f"[{video}]tpad=stop_mode=clone:stop={ends - frames}[held]")
                video = "held"
            frames = ends
            graph.append(f"[{len(parts)}:a]apad=whole_dur={frames / self.fps:.6f}[given]")
            sound = "given"
        self.ffmpeg(*args, "-filter_complex", ";".join(graph), "-map", f"[{video}]", "-map", f"[{sound}]", "-frames:v", str(frames),
                    "-t", f"{frames / self.fps:.6f}", *encode, str(target))
        return Part(target, 0, frames, 0.0)

    def report(self) -> dict[str, Any]:
        plan = read_json(self.folder / "plan.json")
        if not plan:
            return {}
        clips = plan["clips"]
        # The joins are named only when rests were measured and cut: a recipe without those settings, and a job with
        # a given sound, reports as it did before.
        return {**({"words_note": plan["words_note"]} if plan.get("words_note") else {}),
                "parts": len(clips), "ready": sum(clip["use"] is not None for clip in clips),
                "tries": sum(len(clip["tries"]) for clip in clips),
                "repeated_parts": [i + 1 for i, clip in enumerate(clips) if clip.get("stand_in")],
                "parts_with_faults": [{"part": i + 1, "faults": clip["with_faults"]} for i, clip in enumerate(clips)
                                      if clip.get("with_faults")],
                **({"joins": plan["joins"]} if plan.get("joins") else {})}


def _maker(config: Config, job: Job, recipe: dict[str, Any], stop) -> Maker:
    """The maker for a recipe's kind: a loop on one picture here, a film with cuts in ``long_video_shots``."""
    if recipe.get("kind") == "shots":
        import long_video_shots  # noqa: PLC0415 - loaded only for a shots recipe; it builds on Maker above
        return long_video_shots.maker_class(sys.modules[__name__])(config, job, recipe, stop)
    return Maker(config, job, recipe, stop)


class Jobs:
    """The queue and the one worker. Jobs live in folders, so a restart finds them again."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.root = config.work_dir / "jobs"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.held = open(config.work_dir / "in-use", "w")  # noqa: SIM115 - held for as long as this process lives
        try:
            fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("another long-video service uses this work folder") from None
        self.lock = threading.Condition()
        self.jobs: dict[str, Job] = {}
        self.waiting: deque[Job] = deque()
        self.stopping = threading.Event()
        for folder in sorted(self.root.iterdir(), key=lambda path: path.stat().st_mtime):
            saved = read_json(folder / "job.json")
            if saved is None or saved["state"] == "canceled" or saved["recipe"] not in config.recipes:
                shutil.rmtree(folder, ignore_errors=True)  # an upload that never became a job, a canceled one, or a recipe that is gone
                continue
            job = Job(saved["id"], folder, saved["recipe"], saved["state"], saved["error"], saved["finished_at"])
            if job.state == "ready" and not (folder / "video.mp4").is_file():
                job.state = "failed"
                job.error = "The finished video is missing. Try making it again."
                job.finished_at = time.time()
                job.note()
            self.jobs[job.id] = job
            if job.state in ("queued", "working"):
                job.state = "queued"
                self.waiting.append(job)
        self.threads = [threading.Thread(target=target, daemon=True) for target in (self._work, self._sweep)]
        for thread in self.threads:
            thread.start()

    def add(self, upload: Path, recipe_id: str, digest: str) -> Job:
        """Queue an upload. The same request as a failed one takes over its folder, with every clip that was finished."""
        with self.lock:
            old = next((job for job in self.jobs.values() if job.state == "failed"
                        and (read_json(job.folder / "request.json") or {}).get("digest") == digest), None)
            if sum(job.state in ("queued", "working") for job in self.jobs.values()) > self.config.limits["max_queued"]:
                raise Refusal(429, "queue_full", "Too many long videos are waiting. Try again later.")
            job_id = secrets.token_hex(16)
            folder = self.root / job_id
            if old is not None:
                old.folder.rename(folder)
                old.folder = folder
                self._renew(folder, job_id)
                shutil.rmtree(upload, ignore_errors=True)
            else:
                upload.rename(folder)
            job = Job(job_id, folder, recipe_id)
            job.save()
            if old is not None:  # only now: until the new job is written, the old one stays, with all its clips
                del self.jobs[old.id]
            self.jobs[job.id] = job
            self.waiting.append(job)
            self.lock.notify_all()
            return job

    @staticmethod
    def _renew(folder: Path, token: str) -> None:
        """New chances for the parts that failed, with seeds they have not had."""
        plan = read_json(folder / "plan.json")
        if not plan:
            return
        failed = [index for index, clip in enumerate(plan["clips"]) if clip["use"] is None]
        for index in failed:
            plan["clips"][index].update(tries=[], seed=random.Random(f"{token}{index}").randrange(2**32))
            for path in folder.glob(f"clip-{index:03}-*"):  # first the files: a new try must never find an old clip under its name
                path.unlink()
        write_json(folder / "request.json", {**read_json(folder / "request.json"), "token": token})
        write_json(folder / "plan.json", plan)

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.pop(job_id, None)
            if job is None:
                return False
            job.canceled.set()
            working, job.state = job.state == "working", "canceled"
            job.note()  # so that a restart before the folder is gone does not start the work again
            if working:
                return True  # the worker drops the folder when it lets go of it
            if job in self.waiting:
                self.waiting.remove(job)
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
                job.note()
            error = None

            def stop(job: Job = job) -> None:
                if job.canceled.is_set() or self.stopping.is_set():
                    raise Canceled
                if time.monotonic() - job.asked_at > self.config.limits["unwatched_s"]:
                    raise Unwatched(503, "unwatched", UNWATCHED)  # else hours of card time for nobody

            try:
                _maker(self.config, job, self.config.recipes[job.recipe_id], stop).make()
            except Canceled:
                if not job.canceled.is_set():
                    return  # the service stops: the folder says "working", so the next start goes on
            except Refusal as refusal:
                error = refusal.message
            except Exception as exc:  # noqa: BLE001 - the job records that it failed; the service goes on
                print(f"long video failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                error = STOPPED
            with self.lock:
                if not job.canceled.is_set():
                    job.error, job.state, job.finished_at = error, "failed" if error else "ready", time.time()
                    job.note()
                    continue
            shutil.rmtree(job.folder, ignore_errors=True)

    def _sweep(self) -> None:
        keep = self.config.limits["keep_s"]
        while not self.stopping.wait(max(0.1, min(60.0, keep / 4))):
            with self.lock:
                old = [job for job in self.jobs.values() if job.finished_at and time.time() - job.finished_at >= keep]
                for job in old:
                    del self.jobs[job.id]
            for job in old:
                shutil.rmtree(job.folder, ignore_errors=True)

    def close(self) -> None:
        with self.lock:
            self.stopping.set()
            self.lock.notify_all()
        self.threads[0].join(timeout=60)
        if not self.threads[0].is_alive():  # else the end of the process lets go of the folder, not a moment before
            self.held.close()


# -------------------------------------------------------------------------------------------------------------- wire


def read_upload(stream: Any, content_type: str, length: int, folder: Path) -> dict[str, str]:
    """Stream the multipart body: the files to ``folder``, the fields returned."""
    kind, options = parse_options_header(content_type)
    if kind != b"multipart/form-data" or b"boundary" not in options:
        raise Refusal(400, "invalid_request", "Send the picture and the recipe as multipart/form-data.")
    header, part, fields = [bytearray(), bytearray()], {"name": ""}, {}
    out: dict[str, Any] = {}

    def on_header_end() -> None:
        if bytes(header[0]).lower() == b"content-disposition":
            part["name"] = parse_options_header(bytes(header[1]))[1].get(b"name", b"").decode("utf-8", "replace")
        header[0].clear()
        header[1].clear()

    def on_part_data(data: bytes, start: int, end: int) -> None:
        name = part["name"]
        if name in FILES:
            if name not in out:
                out[name] = (folder / FILES[name]).open("wb")
            out[name].write(data[start:end])
        elif name in FIELDS and len(fields.setdefault(name, bytearray())) < 8192:
            fields[name].extend(data[start:end])

    parser = MultipartParser(options[b"boundary"], {
        "on_part_begin": lambda: part.update(name=""),
        "on_header_field": lambda data, start, end: header[0].extend(data[start:end]),
        "on_header_value": lambda data, start, end: header[1].extend(data[start:end]),
        "on_header_end": on_header_end, "on_part_data": on_part_data})
    try:
        while length:
            chunk = stream.read(min(length, 65536))
            if not chunk:
                raise Refusal(400, "invalid_request", "The upload ended early.")
            length -= len(chunk)
            parser.write(chunk)
        parser.finalize()
    finally:
        for handle in out.values():
            handle.close()
    return {name: value.decode("utf-8", "replace").strip() for name, value in fields.items()}


def accept(config: Config, fields: dict[str, str], folder: Path) -> tuple[str, str]:
    """Check a request before it is a job, and write what the work needs. Returns the recipe id and the request's digest."""
    recipe = config.recipes.get(fields.get("model", ""))
    if recipe is None:
        raise Refusal(400, "unknown_recipe", "Unknown recipe.")
    if not (folder / "picture").is_file():
        raise Refusal(400, "picture_missing", "The picture is missing.")
    sound = (folder / "sound").is_file()
    if sound and recipe["sound"] == "none":
        raise Refusal(400, "sound_not_used", "This recipe makes its own sound and takes no sound file.")
    if not sound and recipe["sound"] == "required":
        raise Refusal(400, "sound_missing", "This recipe needs a sound file: the speech or the song.")
    limits = recipe["seconds"]
    try:
        seconds = float(fields.get("seconds") or limits["default"])
        seed = int(fields["seed"]) if fields.get("seed") else None
    except ValueError:
        raise Refusal(400, "invalid_number", "seconds and seed must be numbers.") from None
    if sound:
        try:
            seconds = len(checks.quiet_curve(config.ffmpeg, folder / "sound")) * 0.02
        except checks.Unreadable:
            raise Refusal(400, "unreadable_sound", "The sound could not be read.") from None
    minimum = limits.get("min", 1)
    if not minimum <= seconds <= limits["max"]:
        raise Refusal(413, "too_long", f"The video can be {minimum:g} to {limits['max']:g} seconds long.")
    digest = hashlib.sha256(json.dumps([recipe, fields.get("prompt", ""), seconds, seed], sort_keys=True).encode())
    for name in FILES.values():
        digest.update(hashlib.sha256((folder / name).read_bytes() if (folder / name).is_file() else b"").digest())
    # The token names this job's orders at the gateway: a repeated order after a crash is the same clip, never a second one.
    write_json(folder / "request.json", {"prompt": fields.get("prompt", ""), "seconds": seconds, "digest": digest.hexdigest(),
                                         "token": secrets.token_hex(16),
                                         "seed": secrets.randbelow(2**32) if seed is None else seed})
    return recipe["id"], digest.hexdigest()


class Handler(BaseHTTPRequestHandler):
    server: "Server"
    timeout = 120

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

    def _job_path(self) -> list[str]:
        pieces = self.path.strip("/").split("/")
        return pieces[2:] if pieces[:2] == ["v1", "jobs"] else []

    def do_GET(self) -> None:  # noqa: N802
        jobs, pieces = self.server.jobs, self._job_path()
        if self.path == "/health":
            self._json(200, {"status": "ok"})
            return
        if self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": name, "object": "model", "name": recipe["name"]}
                                                        for name, recipe in jobs.config.recipes.items()]})
            return
        with jobs.lock:
            job = jobs.jobs.get(pieces[0]) if pieces else None
            if job is not None:
                job.asked_at = time.monotonic()
        if job is None or len(pieces) not in (1, 3):
            self._refuse(Refusal(404, "not_found", "Not found."))
        elif len(pieces) == 1:
            report = _maker(jobs.config, job, jobs.config.recipes[job.recipe_id], lambda: None).report()
            repeated = len(report.get("repeated_parts", []))
            remark = {}
            if job.state == "ready" and repeated:
                verb = "is" if repeated == 1 else "are"
                remark = {"remark": f"{repeated} of {report['parts']} parts {verb} repeated."}
            elif job.state == "failed" and job.error:
                remark = {"remark": job.error}
            self._json(200, {"state": job.state, "files": [RESULT] if job.state == "ready" else [], "report": report,
                             **remark,
                             **({"error": {"message": job.error}} if job.error else {})})
        elif pieces[1:] == ["files", RESULT] and job.state == "ready":
            self._send(job)
        else:
            self._refuse(Refusal(404, "not_found", "Not found."))

    def _send(self, job: Job) -> None:
        with (job.folder / "video.mp4").open("rb") as handle:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(handle, self.wfile)
        for clip in job.folder.glob("clip-*"):  # the video itself stays until it expires, in case the gateway asks again
            clip.unlink(missing_ok=True)

    def do_DELETE(self) -> None:  # noqa: N802
        pieces = self._job_path()
        if len(pieces) == 1 and self.server.jobs.cancel(pieces[0]):
            self._json(200, {"canceled": True})
        else:
            self._refuse(Refusal(404, "not_found", "Not found."))

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/videos":
            self._refuse(Refusal(404, "not_found", "Not found."))
            return
        jobs = self.server.jobs
        value = self.headers.get("content-length") or ""
        length = int(value) if value.isascii() and value.isdecimal() and len(value) < 16 else 0
        folder = jobs.root / f"new-{secrets.token_hex(8)}"
        try:
            if not length:
                raise Refusal(400, "invalid_request", "Content-Length is required.")
            if length > jobs.config.limits["max_upload_mb"] * 1024 * 1024:
                self.close_connection = True
                raise Refusal(413, "file_too_large", "The files are too large.")
            folder.mkdir(mode=0o700)
            fields = read_upload(self.rfile, self.headers.get("content-type", ""), length, folder)
            job = jobs.add(folder, *accept(jobs.config, fields, folder))
            self._json(200, {"job": {"id": job.id}})
        except Refusal as refusal:
            self._refuse(refusal)
        except ValueError:
            self._refuse(Refusal(400, "invalid_request", "The upload is not valid multipart data."))
        except OSError as error:  # a full disk
            print(f"a request was not kept: {error}", file=sys.stderr)
            self._refuse(Refusal(503, "not_kept", "The video could not be started. Try again later."))
        finally:
            shutil.rmtree(folder, ignore_errors=True)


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
    print(json.dumps({"event": "long-video-ready", "port": server.server_address[1]}), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
