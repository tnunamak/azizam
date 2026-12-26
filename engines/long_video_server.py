#!/usr/bin/env python3
"""Make one long video from one picture: many short clips, each kept, checked and made again when it is bad, then joined.

The wire is the one ``registry/protocols/long-video.yml`` describes:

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
      "limits": {"max_upload_mb": 64, "max_queued": 4, "keep_s": 172800, "clip_timeout_s": 7200, "patience_s": 21600}
    }

Only ``port``, ``gateway_url``, ``key_file`` and ``work_dir`` are required.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import http.client
import json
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

LIMITS = {"max_upload_mb": 64, "max_queued": 4, "keep_s": 172800, "clip_timeout_s": 7200, "patience_s": 21600}
RECIPES = Path(__file__).with_name("long_video_recipes.json")
FILES = {"image": "picture", "sound": "sound"}
FIELDS = ("model", "prompt", "seconds", "seed")
RESULT = "video"

GATEWAY_REFUSED = "Azizam refused to make a clip for this video. The recipe or the key of this service needs a look."
GATEWAY_GONE = "Azizam did not answer for too long. The finished clips are kept: send the same request again to go on."
STOPPED = "The video could not be made."


class Refusal(Exception):
    """A plain sentence for the caller. It never holds a path or anything another program said."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Canceled(Exception):
    pass


class ClipFailed(Exception):
    """The gateway took the clip and could not make it. Another try may work."""


# ---------------------------------------------------------------------------------------------------------- recipes


def load_recipes(path: Path) -> dict[str, dict[str, Any]]:
    """The recipes by id. A recipe that could not run is refused here, not in the middle of an hour of work."""
    recipes = {}
    for recipe in json.loads(path.read_text(encoding="utf-8"))["recipes"]:
        where, clip, join = f"recipe {recipe.get('id')!r}", recipe["clip"], recipe["join"]
        if recipe["sound"] not in ("none", "required", "optional"):
            raise ValueError(f"{where}: sound is none, optional or required")
        if recipe["sound"] != "none" and not clip.get("sound_input"):
            raise ValueError(f"{where}: a recipe that takes a sound names the clip's sound_input")
        if not recipe["sizes"] or not clip["frames"] or min(clip["frames"]) - join.get("skip_frames", 0) <= 2 * join["shared_frames"]:
            raise ValueError(f"{where}: needs sizes, and clips longer than their joins")
        if join["shared_frames"] < 1:
            raise ValueError(f"{where}: two clips share at least one frame, the picture itself")
        if recipe["words"].get("hears") and "{words}" not in recipe["words"].get("said", ""):
            raise ValueError(f"{where}: a recipe that hears the words says where they go")
        if not recipe["words"]["moves"]:
            raise ValueError(f"{where}: needs at least one move")
        for rule in recipe["checks"]:
            if rule["measure"] not in checks.MEASURES and rule["measure"] != "words_heard":
                raise ValueError(f"{where}: unknown measure {rule['measure']!r}")
            if "min" not in rule and "max" not in rule:
                raise ValueError(f"{where}: the check {rule['measure']!r} has no limit")
        if recipe["bad_clip"]["then"] == "reuse" and recipe["sound"] != "none":
            raise ValueError(f"{where}: a clip made to one part of a sound cannot stand in for another part")
        if recipe["bad_clip"]["then"] not in ("reuse", "best", "fail"):
            raise ValueError(f"{where}: bad_clip.then is reuse, best or fail")
        recipes[recipe["id"]] = recipe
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
    offered = raw.get("offer") or [name for name, recipe in recipes.items() if recipe.get("ready", True)]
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
                if time.monotonic() > end:
                    raise ClipFailed("timeout")
                self._pause(self.config.poll_s)
                job = self.json("GET", address)
        except (Canceled, ClipFailed):
            try:
                urllib.request.urlopen(urllib.request.Request(  # noqa: S310 - the configured gateway
                    self.config.gateway_url + address + "/cancel", data=b"{}", method="POST",
                    headers={"Authorization": f"Bearer {self.config.key}", "Content-Type": "application/json"}), timeout=30).close()
            except (OSError, http.client.HTTPException):
                pass
            raise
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

    def heard(self, model: str, sound: Path) -> str:
        body, kind = multipart({"model": model, "response_format": "json"}, {"file": sound})
        return str(json.loads(self.call("POST", "/v1/audio/transcriptions", body, {"Content-Type": kind})[1]).get("text") or "")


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

    def save(self) -> None:
        write_json(self.folder / "job.json", {"id": self.id, "recipe": self.recipe_id, "state": self.state, "error": self.error,
                                              "finished_at": self.finished_at})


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

    def ffmpeg(self, *args: str) -> None:
        self.stop()
        subprocess.run([self.config.ffmpeg, "-nostdin", "-v", "error", "-y", *args], check=True, timeout=3600,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def make(self) -> Path:
        plan = read_json(self.folder / "plan.json") or self._plan()
        for index, clip in enumerate(plan["clips"]):
            if clip.get("use") is None:
                self._clip(plan, index)
        return self._join(plan)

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
            count = max(1, -(-(wanted - self.shared) // (longest - self.shared)))
            frames = [longest] * count
        chance = random.Random(self.request["seed"])
        scene, moves = self._words(len(frames))
        clips, start = [], 0
        for index, length in enumerate(frames):
            clips.append({"start": start, "kept": length, "frames": length + self.skip, "prompt": self.recipe["words"]["prompt"].format(
                scene=scene, move=moves[index % len(moves)], said="{said}"), "seed": chance.randrange(2**32), "tries": [], "use": None})
            start += length - self.shared
        plan = {"width": width, "height": height, "clips": clips}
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
        """The scene and one small move per clip: from a model that sees the picture, else the recipe's own words."""
        words = self.recipe["words"]
        scene, moves = words["scene"], list(words["moves"])
        if words.get("model"):
            said = self.gateway.words(words["model"], words["ask"].replace("{count}", str(count)).replace(
                "{wish}", self.request["prompt"] or words["no_wish"]), self.folder / "start.png")
            try:
                found = json.loads(said[said.index("{"):said.rindex("}") + 1])
                asked = [" ".join(str(move).split()) for move in found["moves"] if str(move).strip()]
                if str(found["scene"]).strip() and asked:
                    return " ".join(str(found["scene"]).split()), asked
            except (ValueError, KeyError, TypeError):
                pass
        return " ".join(part for part in (self.request["prompt"], scene) if part), moves

    # -- one clip

    def _clip(self, plan: dict[str, Any], index: int) -> None:
        """Make clip ``index`` until one passes; then the recipe says what to do with the best of the bad ones."""
        clip, rule = plan["clips"][index], self.recipe["bad_clip"]
        while clip["use"] is None:
            number = len(clip["tries"])
            if number >= rule["tries"]:
                self._settle(plan, index)
                break
            seed = (clip["seed"] + number) % 2**32
            target = self.folder / f"clip-{index:03}-{number}.mp4"
            try:
                if not target.is_file():
                    self._order(plan, clip, seed, target, f"{self.request['token']}-{index}-{number}")
                faults = self._faults(plan, clip, target)
            except (ClipFailed, checks.Unreadable) as error:
                target.unlink(missing_ok=True)
                faults = [{"measure": "made", "hard": True, "value": None, "says": f"the clip was not made ({type(error).__name__})"}]
            clip["tries"].append({"seed": seed, "faults": faults})
            if not faults:
                clip["use"] = target.name
            write_json(self.folder / "plan.json", plan)

    def _said(self, plan: dict[str, Any], clip: dict[str, Any], part: Path) -> str:
        """The sentence with the words of this clip's part of the sound; kept, because a repeated order must be the same one."""
        words = self.recipe["words"]
        if "said" not in clip:
            try:
                heard = " ".join(self.gateway.heard(words["hears"], part).split())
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
        seen, found = checks.Clip(path, self.folder / "start.png", plan["width"], plan["height"], self.config.ffmpeg), []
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

    def _settle(self, plan: dict[str, Any], index: int) -> None:
        """No try passed. A clip that starts and ends on the picture can stand in for another; a clip made to a sound cannot."""
        clip, then = plan["clips"][index], self.recipe["bad_clip"]["then"]
        usable = [(len(one["faults"]), number) for number, one in enumerate(clip["tries"]) if not any(f["hard"] for f in one["faults"])]
        if then == "reuse":
            good = [other for at, other in enumerate(plan["clips"]) if at != index and other["use"] and not other.get("stand_in")]
            if good:
                far = max(good, key=lambda other: abs(other["start"] - clip["start"]))
                clip.update(use=far["use"], frames=far["frames"], kept=far["kept"], stand_in=True)
        if clip["use"] is None and then != "fail" and usable:
            clip.update(use=f"clip-{index:03}-{min(usable)[1]}.mp4", with_faults=True)
        if clip["use"] is None:
            raise Refusal(502, "clip_failed", f"Part {index + 1} of {len(plan['clips'])} could not be made well enough after "
                          f"{len(clip['tries'])} tries. The good parts are kept: send the same request again to go on.")
        write_json(self.folder / "plan.json", plan)

    # -- the whole

    def _gains(self, plan: dict[str, Any]) -> list[float]:
        """Each clip's own sound moved towards the middle loudness of all, by no more than ``even_sound_db``; silence stays."""
        most = float(self.recipe["join"].get("even_sound_db", 0))
        loud = [checks.sound_mean_db(checks.Clip(self.folder / clip["use"], self.folder / "start.png", plan["width"], plan["height"],
                                                 self.config.ffmpeg)) for clip in plan["clips"]]
        heard = [value for value in loud if value is not None and value > -70]
        return [max(-most, min(most, median(heard) - value)) if value in heard else 0.0 for value in loud]

    def _join(self, plan: dict[str, Any]) -> Path:
        """One MP4. Neighbours share ``shared_frames`` frames, which are blended; so is the sound a model made with its clip."""
        clips, join, done = plan["clips"], self.recipe["join"], self.folder / "video.mp4"
        given = (self.folder / "sound.wav").is_file()
        share, args, graph = self.shared / self.fps, [], []
        gains = [0.0] * len(clips) if given else self._gains(plan)
        for number, clip in enumerate(clips):
            length, skipped = clip["kept"] / self.fps, self.skip / self.fps
            args += ["-i", str(self.folder / clip["use"])]
            graph.append(f"[{number}:v]trim=start_frame={self.skip}:end_frame={clip['frames']},setpts=PTS-STARTPTS,fps={self.fps:g},format=yuv420p,settb=AVTB[v{number}]")
            if not given:
                graph.append(f"[{number}:a]aresample=48000,aformat=channel_layouts=stereo,volume={gains[number]:.2f}dB,atrim=start={skipped:.6f},"
                             f"asetpts=PTS-STARTPTS,apad=whole_dur={length:.6f},atrim=end={length:.6f}[a{number}]")
        video, sound, offset = "v0", "a0", 0.0
        for number in range(1, len(clips)):
            offset += clips[number - 1]["kept"] / self.fps - share
            graph.append(f"[{video}][v{number}]xfade=transition=fade:duration={share:.6f}:offset={offset:.6f}[x{number}]")
            video = f"x{number}"
            if not given:
                graph.append(f"[{sound}][a{number}]acrossfade=d={share:.6f}:c1=qsin:c2=qsin[y{number}]")
                sound = f"y{number}"
        total = offset + clips[-1]["kept"] / self.fps
        if given:
            args += ["-i", str(self.folder / "sound.wav")]
            graph.append(f"[{len(clips)}:a]apad=whole_dur={total:.6f}[{(sound := 'given')}]")
        partial = self.folder / "video.part.mp4"
        self.ffmpeg(*args, "-filter_complex", ";".join(graph), "-map", f"[{video}]", "-map", f"[{sound}]", "-t", f"{total:.6f}",
                    *join["encode"], str(partial))
        partial.replace(done)
        return done

    def report(self) -> dict[str, Any]:
        plan = read_json(self.folder / "plan.json")
        if not plan:
            return {}
        clips = plan["clips"]
        return {"parts": len(clips), "ready": sum(clip["use"] is not None for clip in clips),
                "tries": sum(len(clip["tries"]) for clip in clips),
                "repeated_parts": [i + 1 for i, clip in enumerate(clips) if clip.get("stand_in")],
                "parts_with_faults": [{"part": i + 1, "faults": [f["says"] for f in min(
                    (one["faults"] for one in clip["tries"] if one["faults"]), key=len)]}
                    for i, clip in enumerate(clips) if clip.get("with_faults")]}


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
            if saved is None or saved["recipe"] not in config.recipes:
                shutil.rmtree(folder, ignore_errors=True)  # an upload that never became a job, or a recipe that is gone
                continue
            job = Job(saved["id"], folder, saved["recipe"], saved["state"], saved["error"], saved["finished_at"])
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
                del self.jobs[old.id]
                old.folder.rename(folder)
                shutil.rmtree(upload, ignore_errors=True)
                plan = read_json(folder / "plan.json")
                for index, clip in enumerate((plan or {}).get("clips") or []):
                    if clip["use"] is None:  # new chances for the part that failed, with seeds it has not had
                        clip.update(tries=[], seed=random.Random(f"{job_id}{index}").randrange(2**32))
                        for path in folder.glob(f"clip-{index:03}-*"):
                            path.unlink()
                if plan:
                    write_json(folder / "plan.json", plan)
                    write_json(folder / "request.json", {**read_json(folder / "request.json"), "token": job_id})
            else:
                upload.rename(folder)
            job = Job(job_id, folder, recipe_id)
            job.save()
            self.jobs[job.id] = job
            self.waiting.append(job)
            self.lock.notify_all()
            return job

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.pop(job_id, None)
            if job is None:
                return False
            job.canceled.set()
            if job.state == "working":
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
                job.save()
            error = None

            def stop(job: Job = job) -> None:
                if job.canceled.is_set() or self.stopping.is_set():
                    raise Canceled

            try:
                Maker(self.config, job, self.config.recipes[job.recipe_id], stop).make()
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
                    job.save()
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
    if not 1 <= seconds <= limits["max"]:
        raise Refusal(413, "too_long", f"The video can be 1 to {limits['max']:g} seconds long.")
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
        if job is None or len(pieces) not in (1, 3):
            self._refuse(Refusal(404, "not_found", "Not found."))
        elif len(pieces) == 1:
            report = Maker(jobs.config, job, jobs.config.recipes[job.recipe_id], lambda: None).report()
            self._json(200, {"state": job.state, "files": [RESULT] if job.state == "ready" else [], "report": report,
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
