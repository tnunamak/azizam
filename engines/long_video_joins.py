"""Where two neighbouring clips meet: how long each rests on the picture at its ends, and what may be cut there.

Every clip starts and ends on the same picture, so a finished video rests on that picture at every join. This module
measures that rest and chooses a cut that removes resting frames only: the frames that then meet, and the frames the
join blends, must be as alike as two neighbouring frames inside a clip usually are. When that cannot be shown, nothing
is cut.

Frames are the small pictures ``long_video_checks`` measures with (mean absolute colour levels, 0 to 255), and the
picture is the same size. What counts as resting is read from the clip itself, not from a fixed number: a model may
show the whole clip a little darker than the picture, and slow noise (wind, water, breathing in the background) may
move every frame a little without the subject moving. So the noise of the clip -- its smallest steps and the spread
of its frames nearest the picture -- sets the limits, multiplied by the recipe's ``join_limit``, and those limits are
also capped against the size of the clip's own movement. A clip with no clear movement beyond its noise is never cut:
its rest cannot be told from the whole clip, and cutting it would only shorten the video.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median


def distance(one: bytes, other: bytes) -> float:
    """Mean absolute colour levels between two small pictures, as in ``long_video_checks``."""
    return sum(abs(a - b) for a, b in zip(one, other)) / len(one)


@dataclass(frozen=True)
class Rest:
    """How many frames a clip rests on the picture at its start and at its end, and what the measure rested on.

    ``moved`` is False when the clip has no movement clearly beyond its own noise: then ``start`` and ``end`` may
    cover the whole clip, and no cut may be taken from it. ``usual_step`` is the usual change between two frames in
    a row, which is what a join is held against.
    """

    start: int
    end: int
    moved: bool
    usual_step: float
    noise_step: float


@dataclass(frozen=True)
class Cut:
    """The frames to drop from the end of the left clip and the start of the right one at one join.

    ``rest_before`` and ``rest_after`` are the resting frames a viewer sees at the join, before and after the cut:
    the two rests together, less the frames the join blends, which are seen once. ``meeting`` is how far apart the
    last kept frame of the left clip and the first kept frame of the right one are.
    """

    left: int
    right: int
    rest_before: int
    rest_after: int
    meeting: float


def _noise(values: list[float], part: int = 4) -> float:
    """The far edge of the smallest ``part``-th of ``values``: a noise scale of a clip, whose resting frames may
    be few. The quarter serves the resting limits; the eighth, whether there is movement beyond the noise at all."""
    ordered = sorted(values)
    return ordered[max(1, len(ordered) // part) - 1]


def _movement(values: list[float]) -> float:
    """The middle of the largest quarter of ``values``: the size of a clip's movement steps."""
    ordered = sorted(values)
    return median(ordered[-max(1, len(ordered) // 4):])


def measure_rest(frames: list[bytes], picture: bytes, limit: float) -> Rest:
    """The resting frames at both ends of one clip: frames that have hardly moved from the picture and hardly move
    from frame to frame, where "hardly" is ``limit`` times the clip's own noise, capped against its movement.

    One frame alone is the picture itself, not a rest, so a run of one counts as none: a clip that moves from its
    first frame, or moves until its last, rests for no frames at that end.
    """
    if len(frames) < 3:
        return Rest(0, 0, False, 0.0, 0.0)
    steps = [distance(a, b) for a, b in zip(frames, frames[1:])]
    away = [distance(frame, picture) for frame in frames]
    # The clip's own resting distance from the picture: a model may show every frame a little darker, the same in
    # each clip, and that offset is not movement. Only how much farther than its nearest frames a frame is counts.
    base = median(sorted(away)[:max(1, len(away) // 8)])
    excess = [value - base for value in away]
    movement = max(excess)
    noise_step = _noise(steps)
    move_step = _movement(steps)
    noise_away = max(0.0, _noise(away) - base)
    low_step, low_away = _noise(steps, 8), max(0.0, _noise(away, 8) - base)
    step_limit = min(limit * noise_step, move_step / 3) if move_step > 0 else 0.0
    away_limit = min(limit * max(noise_away, noise_step), movement / 4) if movement > 0 else 0.0
    near = [value <= away_limit for value in excess]

    start = 0
    while start < len(frames) and near[start] and (start == 0 or steps[start - 1] <= step_limit):
        start += 1
    end = 0
    while end < len(frames) and near[-1 - end] and (end == 0 or steps[-end] <= step_limit):
        end += 1
    # Clear movement beyond the noise, in how far the clip gets from the picture and in how fast it moves there.
    # Slow noise alone reaches neither, so a clip of wind over a resting picture is not cut, and neither is a frozen
    # one; the same doubt keeps a clip whose movement is only a little stronger than its noise whole.
    moved = movement > limit * low_away and move_step > limit * low_step
    return Rest(start if start > 1 else 0, end if end > 1 else 0, moved, median(steps), noise_step)


def choose_cut(left: list[bytes], left_rest: Rest, right: list[bytes], right_rest: Rest, *,
               most_cut: int, limit: float, shared: int) -> Cut:
    """The cut at one join that removes the most resting frames, at most ``most_cut`` from each side.

    Only resting frames may go, so the movement is never cut into. The frames that meet, and every pair of frames
    the join blends, must be no farther apart than ``limit`` times the usual step inside a clip (with the floor
    ``largest_step`` uses, so a very still clip does not demand an exact match). If even the uncut join is farther
    apart than that, nothing is cut: the join stays as it was, and the report says so.
    """
    rest_before = max(0, left_rest.end + right_rest.start - shared)
    meeting = distance(left[-1], right[0])
    most_left = min(most_cut, left_rest.end, len(left) - shared) if left_rest.moved else 0
    most_right = min(most_cut, right_rest.start, len(right) - shared) if right_rest.moved else 0
    if most_left <= 0 and most_right <= 0:
        return Cut(0, 0, rest_before, rest_before, meeting)
    allowed = limit * max(left_rest.usual_step, right_rest.usual_step, 0.25)
    # Every pair the blend could show, measured once: the last frames of the left clip against the first of the right.
    apart = {(i, j): distance(left[i], right[j])
             for i in range(len(left) - shared - most_left, len(left))
             for j in range(most_right + shared)}
    best: tuple[int, int, float] | None = None
    for cut_left in range(most_left + 1):
        for cut_right in range(most_right + 1):
            worst = max([apart[(len(left) - 1 - cut_left, cut_right)]]
                        + [apart[(len(left) - shared - cut_left + at, cut_right + at)] for at in range(shared)])
            if worst > allowed:
                continue
            if best is None or (cut_left + cut_right, -worst, min(cut_left, cut_right)) > \
                    (best[0] + best[1], -best[2], min(best[0], best[1])):
                best = (cut_left, cut_right, worst)
    if best is None:
        return Cut(0, 0, rest_before, rest_before, meeting)
    cut_left, cut_right, _worst = best
    rest_after = max(0, left_rest.end - cut_left + right_rest.start - cut_right - shared)
    return Cut(cut_left, cut_right, rest_before, rest_after,
               distance(left[-1 - cut_left], right[cut_right]))


def clips_needed(wanted: int, longest: int, shared: int, most_cut: int) -> int:
    """How many clips of ``longest`` kept frames reach ``wanted`` frames, counting what the joins may cut.

    Each join blends ``shared`` frames and may cut ``most_cut`` resting frames from each side, so a clip after the
    first adds ``longest - shared - 2 * most_cut`` frames in the worst case. Planning on that worst case is what
    keeps the ordered length when every join rests as long as the recipe allows cutting; with ``most_cut`` zero
    this is the count as it was before rests were cut.
    """
    adds = longest - shared - 2 * most_cut
    if adds <= 0:
        raise ValueError("a clip adds no frames once its joins are cut")
    return max(1, -(-(wanted - shared - 2 * most_cut) // adds))


def clip_to_leave_out(clips: list[dict]) -> int | None:
    """Which clip a video that is too long misses least: a repeat, then one with faults, then the last one.

    Never one whose neighbours are the same clip, which would then play twice in a row. ``None`` for a single clip.
    """
    if len(clips) < 2:
        return None
    for poor in ("stand_in", "with_faults"):
        for at, clip in enumerate(clips):
            if clip.get(poor) and not (0 < at < len(clips) - 1 and clips[at - 1]["use"] == clips[at + 1]["use"]):
                return at
    return len(clips) - 1
