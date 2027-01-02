#!/usr/bin/env python3
"""A film with cuts from one picture and a sentence: a shot list, one picture per shot edited from the master picture,
one clip per shot starting on that picture, hard cuts, and one quiet sound bed under the whole.

This is the ``shots`` kind of recipe for ``long_video_server.py``; the loop recipes stay there. Nothing here names an
engine, a model or a workflow: the edit and video workflows, their input names, the words that are asked and every
number are data in the recipe. Every picture and clip is an ordinary gateway job ordered through the server's
``Gateway.run``, so it leaves the person's Library as soon as it is kept here, other people's jobs get their turn
between two of ours, and a restart goes on where the work stopped: the plan and every finished picture and clip stay
in the job folder, and a repeated order carries the same idempotency key.

The first shot is the master picture itself. Every later picture is edited from the master, never from another edit,
so an error in one shot cannot be handed to the next. Two shots more than the ordered length needs are planned: a
shot whose picture or clip stays bad after its tries is left out, and the film still reaches the ordered length.
"""
from __future__ import annotations

import json
import math
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import long_video_checks as checks  # noqa: E402 - a sibling file; this service is started by its path

END_MEASURES = ("end_distance", "end_from_start", "end_worst_place")  # they compare the end with the picture: a shot moves on
SHOT_LIST_GONE = ("The shot list for this film could not be written well enough. The picture is kept: "
                  "send the same request again to try again.")
PICTURES_READY = ("The pictures for this film are ready to look at, and the recipe stops there. "
                  "They are listed in the report of this job.")


def _finite(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def filled(words: str, **values: str) -> str:
    """``words`` with each ``{name}`` of ``values`` put in. Other braces stay: the ask shows the JSON it wants."""
    return re.sub(r"\{(\w+)\}", lambda mark: values.get(mark[1], mark[0]), words)


def planned_shots(recipe: dict[str, Any], seconds: float) -> int:
    """How many shots are planned for ``seconds``: the ones the length needs, and the spare ones besides."""
    shots = recipe["shots"]
    return math.ceil(seconds / shots["target_seconds"]) + shots["extra_shots"]


def check_recipe(recipe: dict[str, Any], where: str) -> None:
    """Refuse a ``shots`` recipe that could not run, at load time rather than in the middle of the work."""
    def refuse(says: str) -> None:
        raise ValueError(f"{where}: {says}")

    if recipe["sound"] != "none":
        refuse("a film with cuts makes its own sound and takes no sound file, so sound is none")
    if recipe["join"]["shared_frames"] != 0:
        refuse("join.shared_frames is 0 for a film with cuts: the cuts are hard, neighbours share no frame")
    fade = recipe["join"].get("fade_frames", 0)
    if not _whole(fade) or fade < 0:
        refuse("join.fade_frames must be a whole number, zero or more")
    if recipe["bad_clip"]["then"] != "best":
        refuse("bad_clip.then is best for a film with cuts: a shot with soft faults only is kept, a worse one is left out")
    if not _whole(recipe["bad_clip"].get("tries")) or recipe["bad_clip"]["tries"] < 1:
        refuse("bad_clip.tries must be a whole number, one or more")
    for rule in recipe["checks"]:
        if rule["measure"] in END_MEASURES:
            refuse(f"the check {rule['measure']!r} compares the end of a clip with its picture, which a shot must not do")
    clip = recipe["clip"]
    if not isinstance(clip.get("frames_field"), str) or not clip["frames_field"].strip():
        refuse("clip.frames_field names the workflow input that takes the frame count")
    if len(clip.get("picture_inputs") or []) != 1:
        refuse("clip.picture_inputs names the one picture a shot starts on, and no end picture")
    shots = recipe.get("shots")
    if not isinstance(shots, dict):
        refuse("needs a shots section: the shot list, the picture edit and the words for both")
    for name in ("model", "ask", "ask_again", "edit_prompt", "clip_prompt"):
        if not isinstance(shots.get(name), str) or not shots[name].strip():
            refuse(f"shots.{name} must be words that are not blank")
    for name, marks in (("ask", ("{count}", "{seconds}", "{total}", "{wish}", "{low}", "{high}")),
                        ("ask_again", ("{problem}",)), ("edit_prompt", ("{framing}", "{picture}")),
                        ("clip_prompt", ("{framing}", "{move}"))):
        for mark in marks:
            if mark not in shots[name]:
                refuse(f"shots.{name} says where {mark} goes")
    if not _finite(shots.get("target_seconds")) or shots["target_seconds"] <= 0:
        refuse("shots.target_seconds must be a positive finite number")
    if not _whole(shots.get("extra_shots")) or shots["extra_shots"] < 0:
        refuse("shots.extra_shots must be a whole number, zero or more")
    if not _whole(shots.get("min_shots")) or not _whole(shots.get("max_shots")) \
            or not 1 <= shots["min_shots"] <= shots["max_shots"]:
        refuse("shots.min_shots and shots.max_shots are whole numbers, the first no greater than the second")
    seconds = recipe["seconds"]
    if not _finite(seconds.get("max")):
        refuse("seconds.max must be a finite number: the plan must hold for the longest film too")
    for asked in (seconds.get("min", 1), seconds["max"]):
        if not shots["min_shots"] <= planned_shots(recipe, asked) <= shots["max_shots"]:
            refuse(f"at {asked:g} seconds the plan is {planned_shots(recipe, asked)} shots, outside "
                   f"shots.min_shots to shots.max_shots")
    lengths = shots.get("shot_seconds")
    if not isinstance(lengths, list) or len(lengths) != 2 or not all(_finite(one) and one > 0 for one in lengths) \
            or lengths[0] > lengths[1]:
        refuse("shots.shot_seconds is the shortest and longest shot, in seconds")
    skip, fps = recipe["join"].get("skip_frames", 0), clip["fps"]
    kept = [(frames - skip) / fps for frames in clip["frames"]]
    if lengths[0] < min(kept) - 0.5 or lengths[1] > max(kept) + 0.5:
        refuse("shots.shot_seconds must be lengths the clip workflow can make, after the dropped first frames")
    picture = shots.get("picture")
    if not isinstance(picture, dict) or not isinstance(picture.get("workflow"), str) or not picture["workflow"].strip() \
            or not isinstance(picture.get("picture_input"), str) or not picture["picture_input"].strip() \
            or not isinstance(picture.get("inputs"), dict):
        refuse("shots.picture names the edit workflow, its picture input and its other inputs")
    if not _finite(shots.get("picture_min_spread")) or shots["picture_min_spread"] < 0:
        refuse("shots.picture_min_spread must be a finite number, zero or more")
    if not isinstance(shots.get("stop_after_pictures"), bool):
        refuse("shots.stop_after_pictures is true or false")
    if not isinstance(shots.get("spares_last", False), bool):
        refuse("shots.spares_last is true or false")


def read_shot_list(answer: str, recipe: dict[str, Any], planned: int, ordered_frames: int) -> list[dict[str, Any]]:
    """The shots a model proposed, checked: the count, one action each, lengths the workflow can make, and enough
    film that leaving out the spare shots still reaches the ordered length. Raises ``ValueError`` with the problem
    in plain words, for the one more ask."""
    shots, clip = recipe["shots"], recipe["clip"]
    skip, fps = recipe["join"].get("skip_frames", 0), float(clip["fps"])
    try:
        found = json.loads(answer[answer.index("{"):answer.rindex("}") + 1])
        proposed = found["shots"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("the answer was not JSON with a shots list") from None
    if not isinstance(proposed, list) or len(proposed) != planned:
        raise ValueError(f"the list must hold exactly {planned} shots")
    low, high = shots["shot_seconds"]
    made = []
    for number, shot in enumerate(proposed, 1):
        if not isinstance(shot, dict):
            raise ValueError(f"shot {number} is not an object")
        seconds = shot.get("seconds")
        if not _finite(seconds):
            raise ValueError(f"shot {number} must last {low:g} to {high:g} seconds")
        seconds = min(high, max(low, seconds))
        words = {}
        for name in ("framing", "picture", "move"):
            value = shot.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > 600:
                raise ValueError(f"shot {number} needs a {name} of a sentence or two")
            words[name] = " ".join(value.split())
        frames = min(clip["frames"], key=lambda count: abs(count - skip - seconds * fps))
        made.append({**words, "seconds": seconds, "frames": frames, "kept": frames - skip})
    # A model chooses what happens; the sum is done here. While the film would be too short without its longest (spare)
    # shots, the shortest shot takes the next length the workflow can make.
    while sum(sorted(shot["kept"] for shot in made)[:planned - shots["extra_shots"]]) < ordered_frames:
        longer = [(shot["frames"], index, step) for index, shot in enumerate(made)
                  for step in sorted(clip["frames"]) if step > shot["frames"] and step - skip <= high * fps]
        if not longer:
            raise ValueError("the shots together are too short: leaving out the spare ones must still reach the length")
        _, index, step = min(longer)
        made[index].update(frames=step, kept=step - skip, seconds=round((step - skip) / fps, 2))
    return made


def picture_spread(ffmpeg: str, path: Path, width: int, height: int) -> float:
    """How much a picture varies, in grey levels: near 0 is a blank picture, whatever its colour."""
    frame = checks.small_frames(ffmpeg, path, 96, max(2, round(96 * height / width / 2) * 2), kind="gray")[0]
    mean = sum(frame) / len(frame)
    return math.sqrt(sum((value - mean) ** 2 for value in frame) / len(frame))


def maker_class(host: Any) -> type:
    """The shot maker, built on the server's ``Maker`` so ordering, checking, gains and encoding stay the server's.
    Built by a factory because the server imports this file lazily: neither file imports the other at load time."""
    if getattr(host, "_shot_maker_class", None) is not None:
        return host._shot_maker_class

    class ShotMaker(host.Maker):
        """Makes one film with cuts. Every step first looks for its own result in the job folder, so a restart,
        or the same request sent again after a failure, goes on and makes nothing twice."""

        # -- the whole

        def make(self) -> Path:
            plan = host.read_json(self.folder / "plan.json") or self._plan_shots()
            self._reconcile(plan)
            for index in range(len(plan["clips"])):
                self.stop()
                if not self._picture(plan, index):
                    self._still_possible(plan)
            self._report_file(plan)
            if self.recipe["shots"]["stop_after_pictures"]:
                raise host.Refusal(409, "pictures_ready", PICTURES_READY)
            self._set_spares(plan)
            while (index := self._next_clip(plan)) is not None:
                self.stop()
                self._clip_shot(plan, index)
                self._still_possible(plan)
            self._still_possible(plan)
            film = self._join_shots(plan)
            self._report_file(plan)
            return film

        def _set_spares(self, plan: dict[str, Any]) -> None:
            """With ``spares_last``, the shots the ordered length does not need are made only when another one fails: those
            whose picture is most like the shot before or after it, because two such shots in a row look like a mistake."""
            shots = plan["clips"]
            if not self.recipe["shots"].get("spares_last") or any("spare" in shot for shot in shots):
                return
            left = [index for index, shot in enumerate(shots) if not shot.get("dropped")]
            stills = {index: self.pictures.small(self.config.ffmpeg, self.folder / shots[index]["picture_file"], 96, 72) for index in left}
            number = 0
            while len(left) > 2:
                def likeness(at: int) -> float:
                    return min(checks.distance(stills[left[at]], stills[left[beside]]) for beside in (at - 1, at + 1) if beside < len(left))

                at = min(range(1, len(left)), key=likeness)  # the first shot is the person's own picture and stays
                if sum(shots[index]["kept"] for index in left if index != left[at]) < plan["ordered_frames"]:
                    break
                number += 1
                shots[left.pop(at)]["spare"] = number
            for shot in shots:
                shot.setdefault("spare", 0)
            host.write_json(self.folder / "plan.json", plan)

        def _next_clip(self, plan: dict[str, Any]) -> int | None:
            """The next shot without a clip, in the order of the film; a spare one, the least alike first, only while the
            film is too short without it."""
            waiting = [index for index, shot in enumerate(plan["clips"]) if shot["use"] is None and not shot.get("dropped")]
            needed = [index for index in waiting if not plan["clips"][index].get("spare")]
            if needed:
                return needed[0]
            made = sum(shot["kept"] for shot in plan["clips"] if shot["use"] is not None)
            return max(waiting, key=lambda index: plan["clips"][index]["spare"]) if waiting and made < plan["ordered_frames"] else None

        def _reconcile(self, plan: dict[str, Any]) -> None:
            """After a failure the same request comes back with new seeds for the shots that failed (the server's
            ``_renew``). A shot whose picture never came right starts its picture again; a good picture is kept."""
            changed = False
            for index, shot in enumerate(plan["clips"]):
                if shot["use"] is not None:
                    continue
                if shot.get("picture_file") and (self.folder / shot["picture_file"]).is_file():
                    if shot.get("picture_seed") != shot["seed"]:
                        shot["picture_seed"], changed = shot["seed"], True
                    if shot.get("dropped") and not shot["tries"]:  # its clip tries were given back
                        shot["dropped"], changed = False, True
                elif shot.get("picture_tries"):
                    shot.update(picture_tries=[], picture_file=None, dropped=False, picture_waits=0, waits=0)
                    for path in self.folder.glob(f"shot-{index:03}-pic-*.png"):
                        path.unlink(missing_ok=True)
                    (self.folder / f"shot-{index:03}-picture.png").unlink(missing_ok=True)
                    changed = True
            if changed:
                host.write_json(self.folder / "plan.json", plan)

        def _still_possible(self, plan: dict[str, Any]) -> None:
            kept = sum(shot["kept"] for shot in plan["clips"] if not shot.get("dropped"))
            if kept < plan["ordered_frames"]:
                ready = sum(shot["use"] is not None for shot in plan["clips"])
                raise host.Refusal(502, "too_few_shots",
                                   f"Only {ready} of {len(plan['clips'])} shots could be made well enough, and the rest "
                                   "would leave the film too short. The good shots are kept: send the same request again to go on.")

        # -- plan

        def _plan_shots(self) -> dict[str, Any]:
            width, height = self._canvas()
            self._fit(self.folder / "picture", self.folder / "start.png", width, height)
            shots = self.recipe["shots"]
            ordered = round(self.request["seconds"] * self.fps)
            planned = planned_shots(self.recipe, self.request["seconds"])
            total = (ordered + shots["extra_shots"] * math.ceil(ordered / max(1, planned - shots["extra_shots"]))) / self.fps
            ask = filled(shots["ask"], count=str(planned), seconds=f"{self.request['seconds']:g}", total=f"{total:.0f}",
                         wish=self.request["prompt"] or "none, choose what fits the picture",
                         low=f"{shots['shot_seconds'][0]:g}", high=f"{shots['shot_seconds'][1]:g}")
            proposed, problem = None, "the answer was empty"
            for _ in range(2):  # a broken list is asked for once more, then the job ends in plain words
                answer = self.gateway.words(shots["model"], ask, self.folder / "start.png")
                if answer.strip():
                    try:
                        proposed = read_shot_list(answer, self.recipe, planned, ordered)
                        break
                    except ValueError as error:
                        problem = str(error)
                ask = ask + "\n" + filled(shots["ask_again"], problem=problem)
            if proposed is None:
                raise host.Refusal(502, "shot_list_failed", SHOT_LIST_GONE)
            chance = random.Random(self.request["seed"])
            clips = []
            for index, shot in enumerate(proposed):
                seed = chance.randrange(2**32)
                clips.append({**shot, "seed": seed, "picture_seed": seed, "tries": [], "picture_tries": [],
                              "picture_file": "start.png" if index == 0 else None, "use": None, "dropped": False})
            plan = {"kind": "shots", "width": width, "height": height, "ordered_frames": ordered, "clips": clips}
            host.write_json(self.folder / "plan.json", plan)
            self._report_file(plan)
            return plan

        def _fit(self, source: Path, target: Path, width: int, height: int) -> None:
            """A picture at the canvas size, cropped in the middle, as the master is fitted before any model sees it."""
            self.ffmpeg("-i", str(source), "-frames:v", "1", "-vf",
                        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{height},setsar=1",
                        str(target))

        # -- one picture, always edited from the master

        def _picture(self, plan: dict[str, Any], index: int) -> bool:
            shot = plan["clips"][index]
            if shot.get("dropped") or shot["use"] is not None:
                return not shot.get("dropped")
            if shot.get("picture_file") and (self.folder / shot["picture_file"]).is_file():
                return True
            spec = self.recipe["shots"]["picture"]
            prompt = filled(self.recipe["shots"]["edit_prompt"], framing=shot["framing"], picture=shot["picture"])
            while len(shot["picture_tries"]) < self.recipe["bad_clip"]["tries"]:
                number = len(shot["picture_tries"])
                seed = (shot["seed"] + 7919 + number) % 2**32
                raw = self.folder / f"shot-{index:03}-pic-{number}.png"
                fitted = self.folder / f"shot-{index:03}-picture.png"
                faults = []
                try:
                    if not raw.is_file():
                        self._patiently(plan, shot, "picture_waits", lambda once: self.gateway.run(
                            spec["workflow"], {**spec["inputs"], "prompt": prompt, "seed": seed},
                            {spec["picture_input"]: self.folder / "start.png"}, raw, once=once),
                            f"{self.request['token']}-pic-{index}-{number}")
                    self._fit(raw, fitted, plan["width"], plan["height"])
                    if picture_spread(self.config.ffmpeg, fitted, plan["width"], plan["height"]) \
                            < self.recipe["shots"]["picture_min_spread"]:
                        faults = [{"measure": "picture", "hard": True, "value": None, "says": "the picture is blank"}]
                except (host.ClipFailed, host.Failed, checks.Unreadable):
                    raw.unlink(missing_ok=True)
                    faults = [{"measure": "picture", "hard": True, "value": None, "says": "the picture was not made"}]
                shot["picture_tries"].append({"seed": seed, "faults": faults})
                if not faults:
                    shot["picture_file"] = fitted.name
                host.write_json(self.folder / "plan.json", plan)
                if not faults:
                    self._report_file(plan)
                    return True
            shot.update(dropped=True, drop_reason="its picture could not be made well enough")
            host.write_json(self.folder / "plan.json", plan)
            self._report_file(plan)
            return False

        # -- one clip, starting on its shot's picture

        def _clip_shot(self, plan: dict[str, Any], index: int) -> None:
            shot, spec = plan["clips"][index], self.recipe["clip"]
            prompt = filled(self.recipe["shots"]["clip_prompt"], framing=shot["framing"], move=shot["move"])
            while shot["use"] is None and len(shot["tries"]) < self.recipe["bad_clip"]["tries"]:
                number = len(shot["tries"])
                seed = (shot["seed"] + number) % 2**32
                target = self.folder / f"clip-{index:03}-{number}.mp4"
                try:
                    if not target.is_file():
                        fields = {**spec["inputs"], "prompt": prompt, "seed": seed,
                                  spec["frames_field"]: shot["frames"], "width": plan["width"], "height": plan["height"]}
                        files = {name: self.folder / shot["picture_file"] for name in spec["picture_inputs"]}
                        self._patiently(plan, shot, "waits", lambda once: self.gateway.run(
                            spec["workflow"], fields, files, target, once=once),
                            f"{self.request['token']}-{index}-{number}")
                    faults = self._shot_faults(plan, shot, target)
                except (host.ClipFailed, checks.Unreadable) as error:
                    target.unlink(missing_ok=True)
                    faults = [{"measure": "made", "hard": True, "value": None,
                               "says": f"the clip was not made ({type(error).__name__})"}]
                shot["tries"].append({"seed": seed, "faults": faults})
                if not faults:
                    shot["use"] = target.name
                host.write_json(self.folder / "plan.json", plan)
            if shot["use"] is None:
                usable = self._usable(shot)  # tries without a hard fault: the best of them is kept, faults named
                if usable:
                    chosen = min(usable)[1]
                    shot.update(use=f"clip-{index:03}-{chosen}.mp4",
                                with_faults=[fault["says"] for fault in shot["tries"][chosen]["faults"]])
                else:
                    shot.update(dropped=True, drop_reason="its clip could not be made well enough")
                host.write_json(self.folder / "plan.json", plan)
            self._report_file(plan)

        def _shot_faults(self, plan: dict[str, Any], shot: dict[str, Any], path: Path) -> list[dict[str, Any]]:
            """The recipe's checks against the shot's own picture. No check compares the end with the picture:
            the recipe may not name one, and ``check_recipe`` refuses it if it does."""
            seen = checks.Clip(path, self.folder / shot["picture_file"], plan["width"], plan["height"],
                               self.config.ffmpeg, self.skip,
                               sound_span=(self.skip / self.fps, shot["kept"] / self.fps), pictures=self.pictures)
            if len(seen.all_frames) != shot["frames"]:
                return [{"measure": "frames", "hard": True, "value": len(seen.all_frames),
                         "says": "the clip has the wrong length"}]
            found = []
            for rule in self.recipe["checks"]:
                value = checks.MEASURES[rule["measure"]](seen)
                shot.setdefault("measured", {})[rule["measure"]] = value
                if value is not None and not rule.get("min", float("-inf")) <= value <= rule.get("max", float("inf")):
                    found.append({"measure": rule["measure"], "hard": bool(rule.get("hard")),
                                  "value": round(value, 3), "says": rule["says"]})
            return found

        def _patiently(self, plan: dict[str, Any], shot: dict[str, Any], waits: str, order: Any, once: str) -> None:
            """Order one job. An engine that is away, full or stopped says nothing about the shot: wait, as the
            loop does, and use no try. The next order after a dead one needs an idempotency key of its own."""
            give_up, wait = time.monotonic() + self.config.limits["patience_s"], self.config.poll_s
            while True:
                try:
                    order(once + (f"-{shot[waits]}" if shot.get(waits) else ""))
                    return
                except host.EngineGone as gone:
                    shot[waits] = shot.get(waits, 0) + 1
                    host.write_json(self.folder / "plan.json", plan)
                    print(f"a shot waits for the engine: {gone}", file=sys.stderr)
                    if time.monotonic() + wait > give_up:
                        raise host.Refusal(503, "engine_gone", host.ENGINE_GONE) from None
                    self.gateway._pause(wait)
                    wait = min(wait * 2, 60.0)

        # -- hard cuts, one sound bed

        def _join_shots(self, plan: dict[str, Any]) -> Path:
            try:
                used = [shot for shot in plan["clips"] if shot["use"] is not None]
                gains = self._gains({**plan, "clips": used})  # each clip's own sound towards the middle loudness, as in a loop
                parts = [host.Part(self.folder / shot["use"], self.skip, shot["kept"], gain)
                         for shot, gain in zip(used, gains)]
                level = 0
                while len(parts) > host.JOIN_AT_ONCE:  # lossless in between, so memory does not grow with the length
                    groups = [parts[at:at + host.JOIN_AT_ONCE] for at in range(0, len(parts), host.JOIN_AT_ONCE)]
                    parts = [self._cut(plan, group, self.folder / f"joined-{level}-{number}.mkv",
                                       ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-c:a", "pcm_s16le"], fade=True)
                             for number, group in enumerate(groups)]
                    level += 1
                partial = self.folder / "video.part.mp4"
                dropped = ", ".join(str(index + 1) for index, shot in enumerate(plan["clips"]) if shot.get("dropped"))
                remark = host.MACHINE_MADE + (f" These shots were left out: {dropped}." if dropped else "")
                frames = self._cut(plan, parts, partial,
                                   [*self.recipe["join"]["encode"], "-metadata", f"comment={remark}"],
                                   fade=level == 0).frames
                self._level_joined(partial)
                made = checks.small_frames(self.config.ffmpeg, partial, 16, 16, kind="gray")
                sound = len(checks.quiet_curve(self.config.ffmpeg, partial)) * 0.02
                if len(made) != frames or abs(sound - frames / self.fps) > 0.1:
                    raise host.Failed(f"the joined film has {len(made)} frames and {sound:.2f} s of sound, not {frames} frames")
                partial.replace(self.folder / "video.mp4")
                return self.folder / "video.mp4"
            finally:
                for path in self.folder.glob("joined-*"):
                    path.unlink(missing_ok=True)

        def _cut(self, plan: dict[str, Any], parts: list[Any], target: Path, encode: list[str], *, fade: bool) -> Any:
            """Join ``parts`` with hard cuts. Frames are counted, not timed. Each clip's own sound is faded over a
            few frames at its ends, so the bed under the film does not click at a cut."""
            args, graph, labels = [], [], []
            fade_frames = int(self.recipe["join"].get("fade_frames", 0)) if fade else 0
            for number, part in enumerate(parts):
                length, skipped = part.frames / self.fps, part.skip / self.fps
                args += ["-threads", "2", "-i", str(part.path)]
                graph.append(f"[{number}:v]trim=start_frame={part.skip}:end_frame={part.skip + part.frames},"
                             f"setpts=N/({self.fps:g}*TB),fps={self.fps:g},scale={plan['width']}:{plan['height']},"
                             f"setsar=1,format=yuv420p,settb=AVTB[v{number}]")
                if part.gain is None:  # a clip without sound gets silence, and the film goes on
                    graph.append(f"anullsrc=r=48000:cl=stereo,atrim=end={length:.6f}[a{number}]")
                else:
                    fades = ""
                    if fade_frames:
                        span = min(fade_frames, part.frames // 2) / self.fps
                        fades = f",afade=t=in:st=0:d={span:.6f},afade=t=out:st={length - span:.6f}:d={span:.6f}"
                    graph.append(f"[{number}:a]aresample=48000,aformat=channel_layouts=stereo,volume={part.gain:.2f}dB,"
                                 f"atrim=start={skipped:.6f},asetpts=PTS-STARTPTS,apad=whole_dur={length:.6f},"
                                 f"atrim=end={length:.6f}{fades}[a{number}]")
                labels.append(f"[v{number}][a{number}]")
            graph.append(f"{''.join(labels)}concat=n={len(parts)}:v=1:a=1[v][a]")
            frames = sum(part.frames for part in parts)
            self.ffmpeg(*args, "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]",
                        "-frames:v", str(frames), "-t", f"{frames / self.fps:.6f}", *encode, str(target))
            return host.Part(target, 0, frames, 0.0)

        # -- report

        def report(self) -> dict[str, Any]:
            plan = host.read_json(self.folder / "plan.json")
            return self._report(plan) if plan and plan.get("kind") == "shots" else {}

        def _report(self, plan: dict[str, Any]) -> dict[str, Any]:
            clips = plan["clips"]
            used = [shot for shot in clips if shot["use"] is not None]
            return {"parts": len(clips), "ready": len(used),
                    "tries": sum(len(shot["tries"]) for shot in clips),
                    "picture_tries": sum(len(shot["picture_tries"]) for shot in clips),
                    "repeated_parts": [],
                    "parts_with_faults": [{"part": index + 1, "faults": shot["with_faults"]}
                                          for index, shot in enumerate(clips) if shot.get("with_faults")],
                    "dropped_parts": [{"part": index + 1, "reason": shot.get("drop_reason", "it could not be made")}
                                      for index, shot in enumerate(clips) if shot.get("dropped")],
                    "pictures": [shot["picture_file"] for shot in clips if shot.get("picture_file")],
                    "shots": [{"part": index + 1, "seconds": round(shot["kept"] / self.fps, 2),
                               "framing": shot["framing"], "picture": shot.get("picture_file"),
                               "clip": shot["use"], "dropped": bool(shot.get("dropped")),
                               "not_needed": bool(shot.get("spare")) and shot["use"] is None}
                              for index, shot in enumerate(clips)],
                    "ordered_seconds": round(plan["ordered_frames"] / self.fps, 2),
                    "length_seconds": round(sum(shot["kept"] for shot in used) / self.fps, 2)}

        def _report_file(self, plan: dict[str, Any]) -> None:
            """The report beside the pictures, so a person can look at them before the long part runs."""
            try:
                host.write_json(self.folder / "report.json", self._report(plan))
            except OSError as error:
                print(f"the report of a film was not written: {error}", file=sys.stderr)

    host._shot_maker_class = ShotMaker
    return ShotMaker
