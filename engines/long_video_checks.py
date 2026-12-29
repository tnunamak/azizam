"""Measures of one finished video clip, taken with ffmpeg on the processor. No graphics card, no model, no extra package.

Each measure is one number with a plain meaning; which measures count and where the limits are is data in the recipe file
(``long_video_recipes.json``), because the limits belong to the model that made the clip. Distances are mean absolute colour
levels (0 to 255) between small pictures of about 96 pixels, so they see a changed framing, a cut or a flash, and not grain.
Only what is kept of a clip is measured: the first ``skip`` frames, which the join drops, do not count.
"""
from __future__ import annotations

import re
import subprocess
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from statistics import median

THUMB = 96
TILE = 12  # pixels of a thumbnail: about an eighth of its long side
EDGE = 6   # pixels of a thumbnail: how deep a border is
SHARP_WIDTH = 480


class Unreadable(Exception):
    """ffmpeg could not read the file."""


def _run(ffmpeg: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-nostats", *args], check=True, capture_output=True, timeout=900)
    except subprocess.SubprocessError as error:
        raise Unreadable(str(getattr(error, "stderr", b"") or b"")[-300:]) from None


def even(value: float) -> int:
    return max(2, round(value / 2) * 2)


def small_frames(ffmpeg: str, source: Path, width: int, height: int, *, kind: str = "rgb24", before: str = "",
                 after: str = "") -> list[bytes]:
    """Every frame as small raw pictures, in colour or ``gray``. ``before`` and ``after`` are filters around the scaling."""
    chain = ",".join(part for part in (before, f"scale={width}:{height}:flags=area", f"format={kind}", after) if part)
    raw = _run(ffmpeg, "-i", str(source), "-map", "0:v:0", "-vf", chain, "-fps_mode", "passthrough",
               "-f", "rawvideo", "-pix_fmt", kind, "pipe:1").stdout
    size = width * height * (3 if kind == "rgb24" else 1)
    return [raw[at:at + size] for at in range(0, len(raw) - size + 1, size)]


def distance(one: bytes, other: bytes) -> float:
    return sum(abs(a - b) for a, b in zip(one, other)) / len(one)


@dataclass(frozen=True)
class Clip:
    """One clip and the still it was made from, both at the canvas ``width`` x ``height``."""

    path: Path
    still: Path
    width: int
    height: int
    ffmpeg: str = "ffmpeg"
    skip: int = 0

    @property
    def _thumb(self) -> tuple[int, int]:
        scale = THUMB / max(self.width, self.height)
        return even(self.width * scale), even(self.height * scale)

    @cached_property
    def all_frames(self) -> list[bytes]:
        return small_frames(self.ffmpeg, self.path, *self._thumb)

    @cached_property
    def frames(self) -> list[bytes]:
        frames = self.all_frames[self.skip:]
        if len(frames) < 3:
            raise Unreadable("the clip has fewer than three frames")
        return frames

    @cached_property
    def picture(self) -> bytes:
        return small_frames(self.ffmpeg, self.still, *self._thumb)[0]

    @cached_property
    def light(self) -> list[float]:
        return [sum(frame) / len(frame) for frame in self.frames]

    @cached_property
    def steps(self) -> list[float]:
        return [distance(a, b) for a, b in zip(self.frames, self.frames[1:])]

    def _edges(self, source: Path, before: str = "") -> list[float]:
        height = even(self.height * SHARP_WIDTH / self.width)
        return [sum(frame) / len(frame)
                for frame in small_frames(self.ffmpeg, source, SHARP_WIDTH, height, kind="gray", before=before, after="sobel")]

    @cached_property
    def loudness(self) -> dict[str, float]:
        said = _run(self.ffmpeg, "-i", str(self.path), "-map", "0:a:0?", "-af", "volumedetect", "-f", "null", "-").stderr
        return {name.decode(): float(value) for name, value in re.findall(rb"(max|mean)_volume: (-?[\d.]+) dB", said)}


def start_distance(clip: Clip) -> float:
    """How far the first frame is from the picture."""
    return distance(clip.frames[0], clip.picture)


def end_distance(clip: Clip) -> float:
    """How far the last frame is from the picture."""
    return distance(clip.frames[-1], clip.picture)


def end_from_start(clip: Clip) -> float:
    """How far the last frame is from the clip's own first one. A model may show every picture a little darker, the same in
    each clip: nobody sees that. The next clip begins as this one did, so this is the visible join."""
    return distance(clip.frames[-1], clip.frames[0])


def end_worst_place(clip: Clip) -> float:
    """The same at the join, but only in the one place of the picture (about an eighth of it each way) where it is worst: a
    hand or a cup that did not come back changes the whole picture too little to see it in ``end_distance``."""
    width, height = clip._thumb
    last, picture, row = clip.frames[-1], clip.picture, width * 3
    worst = 0.0
    tile_h, tile_w = min(TILE, height), min(TILE, width)
    tops = sorted(set(range(0, height - tile_h + 1, tile_h)) | {height - tile_h})
    lefts = sorted(set(range(0, width - tile_w + 1, tile_w)) | {width - tile_w})
    for top in tops:
        for x in lefts:
            left = x * 3
            places = [slice(y * row + left, y * row + left + tile_w * 3) for y in range(top, top + tile_h)]
            worst = max(worst, sum(distance(last[place], picture[place]) for place in places) / tile_h)
    return worst


def farthest(clip: Clip) -> float:
    """The largest distance of any frame from the picture: near 0 is a frozen clip, a high value left the framing."""
    return max(distance(frame, clip.picture) for frame in clip.frames)


def largest_step(clip: Clip) -> float:
    """The largest change between two frames in a row, over the usual change of this clip: a hidden cut or a jump."""
    return max(clip.steps) / max(median(clip.steps), 0.25)


def flash(clip: Clip) -> float:
    """The largest change of brightness that a flash of one or two frames has against the frames on either side of it.

    One frame is held against the mean of its two neighbours. Two frames in a row are held against the frame before and the
    frame after both, because in a flash of two frames each one is the other's neighbour, which halves the first score. Two
    frames count only when both are lighter, or both darker, than both frames around them: a fade, or a change that stays at
    a new level, reads as before."""
    light = clip.light
    one = max(abs(light[i] - (light[i - 1] + light[i + 1]) / 2) for i in range(1, len(light) - 1))
    return max(one, max((_two_frame_flash(light, i) for i in range(1, len(light) - 2)), default=0.0))


def _two_frame_flash(light: list[float], i: int) -> float:
    """Frames ``i`` and ``i + 1`` against the mean of frames ``i - 1`` and ``i + 2``; 0 unless both lie beyond both."""
    pair, around = (light[i], light[i + 1]), (light[i - 1], light[i + 2])
    if min(pair) > max(around) or max(pair) < min(around):
        return abs(sum(pair) - sum(around)) / 2
    return 0.0


def from_outside(clip: Clip) -> float:
    """The largest change along the top, left or right border since the clip's first frame: something came into the picture.
    The bottom does not count, because a person or a table often goes on there and may move."""
    width, height = clip._thumb
    row, deep = width * 3, EDGE * 3
    worst = 0.0
    for frame in clip.frames:
        changed = [abs(a - b) for a, b in zip(frame, clip.frames[0])]
        lines = [changed[y * row:(y + 1) * row] for y in range(height)]
        for border in (lines[:EDGE], [line[:deep] for line in lines], [line[-deep:] for line in lines]):
            worst = max(worst, sum(map(sum, border)) / sum(map(len, border)))
    return worst


def movement(clip: Clip) -> float:
    """The largest distance of any frame from the clip's own first one: near 0 is a frozen clip, also when all of it is a
    little off the picture."""
    return max(distance(frame, clip.frames[0]) for frame in clip.frames)


def colour_drift(clip: Clip) -> float:
    """The largest change of the mean red, green or blue since the clip's first frame. A picture that turns redder and
    less blue is just as light, so ``light_drift`` does not see it."""
    means = [[sum(frame[channel::3]) / (len(frame) // 3) for channel in range(3)] for frame in clip.frames]
    return max(abs(value - base) for mean in means for value, base in zip(mean, means[0]))


def light_drift(clip: Clip) -> float:
    """The largest change of brightness since the clip's first frame."""
    return max(abs(value - clip.light[0]) for value in clip.light)


def sharpness(clip: Clip) -> float:
    """The softest moment of the clip (two looks a second) against the picture: 1 is as sharp, 0.5 has lost half its edges."""
    base = clip._edges(clip.still)[0]
    return min(clip._edges(clip.path, before="fps=2")) / base if base else 1.0


def sound_peak_db(clip: Clip) -> float | None:
    """The loudest sample; None when the clip has no sound."""
    return clip.loudness.get("max")


def sound_mean_db(clip: Clip) -> float | None:
    return clip.loudness.get("mean")


MEASURES: dict[str, Callable[[Clip], float | None]] = {
    measure.__name__: measure for measure in (
        start_distance, end_distance, end_from_start, end_worst_place, from_outside, movement, colour_drift, farthest, largest_step, flash, light_drift, sharpness,
        sound_peak_db, sound_mean_db)}


def word_error(expected: str, heard: str) -> float:
    """Wrong, missing and added words over the expected ones. With nothing expected, every word heard counts as 1."""
    want, got = (re.findall(r"[^\W_]+", text.casefold().replace("'", "").replace("\u2019", "")) for text in (expected, heard))
    if not want:
        return float(len(got))
    row = list(range(len(got) + 1))
    for i, word in enumerate(want, 1):
        previous, row[0] = row[0], i
        for j, other in enumerate(got, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (word != other))
    return row[-1] / len(want)


def quiet_curve(ffmpeg: str, sound: Path, *, rate: int = 8000, window_s: float = 0.02) -> list[float]:
    """The energy of a sound in windows of ``window_s``, to find where a cut disturbs least."""
    samples = array("h", _run(ffmpeg, "-i", str(sound), "-map", "0:a:0", "-ac", "2", "-ar", str(rate), "-f", "s16le", "pipe:1").stdout)
    size = int(rate * window_s) * 2  # both channels count, so that opposite ones do not read as silence
    return [sum(value * value for value in samples[at:at + size]) / size for at in range(0, len(samples), size)]


def cut_points(curve: list[float], lengths: list[int], *, fps: float, overlap: int, window_s: float = 0.02,
               around_s: float = 0.1) -> list[int]:
    """Clip lengths, each one of ``lengths`` (frames), that cover the whole sound and join where it is quietest.

    A clip and the next share ``overlap`` frames. Among the lengths the model can make, each clip takes the one whose join
    falls in the quietest place; on a tie the longer clip wins, because fewer joins are fewer chances to see one."""
    lengths = sorted(lengths)
    total = len(curve) * window_s
    reach = max(1, round(around_s / window_s))
    chosen: list[int] = []
    start = 0.0
    while True:
        enough = [length for length in lengths if start + length / fps >= total - window_s / 2]
        if enough:
            return [*chosen, enough[0]]

        def noise(length: int) -> float:
            at = round((start + (length - overlap / 2) / fps) / window_s)
            near = curve[max(0, at - reach):at + reach + 1]
            return sum(near) / len(near) if near else 0.0

        best = min(lengths, key=lambda length: (noise(length), -length))
        chosen.append(best)
        start += (best - overlap) / fps
