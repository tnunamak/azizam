"""Where two neighbouring clips meet: how long each rests on the picture at its ends, and what may be cut there.

Every clip starts and ends on the same picture, so a finished video rests on that picture at every join. This module
measures that rest and chooses a cut that removes resting frames only: the frames that then meet, and the frames the
join blends, must be as alike as two neighbouring frames inside a clip usually are. When that cannot be shown, nothing
is cut.

Frames are the small pictures ``long_video_checks`` measures with (mean absolute colour levels, 0 to 255), and the
picture is the same size. What counts as resting is read from the clip itself, not from a fixed number: how far its
frames get from the picture, less the distance that even its nearest frames keep (a model may show the whole clip a
little darker, or with other grain). A clip with no clear movement is never cut: its rest cannot be told from the
whole clip, and cutting it would only shorten the video.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median

REST = 0.1    # a frame rests when it is no farther from the picture than this part of the clip's largest movement
WORSE = 1.25  # a cut join may be this much farther apart than the uncut one; the blend hides that
LEAST = 0.5   # colour levels: a clip that moves less than this all in all has no movement to tell a rest from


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


def measure_rest(frames: list[bytes], picture: bytes, limit: float) -> Rest:
    """The resting frames at both ends of one clip: those no farther from the picture than a tenth of its movement.

    Only the distance from the picture tells a rest. The change from one frame to the next does not: grain changes
    every frame of a real clip about half as much as a person's slow movement does.

    One or two frames are the picture itself, not a rest, so such a run counts as none: a clip that moves from its
    first frame, or moves until its last, rests for no frames at that end.
    """
    if len(frames) < 5:
        return Rest(0, 0, False, 0.0)
    usual_step = median(distance(a, b) for a, b in zip(frames, frames[1:]))
    away = [distance(frame, picture) for frame in frames]
    # The clip's own resting distance from the picture: a model may show every frame a little darker, or with other
    # grain, and that offset is not movement. Only how much farther than its nearest frames a frame is counts.
    base = median(sorted(away)[:max(1, len(away) // 8)])
    movement = max(median(away[at - 2:at + 3]) for at in range(2, len(away) - 2)) - base
    # How unsteady the distance itself is, from one frame to the next, with any steady movement taken out.
    unsteady = median(abs(a - 2 * b + c) for a, b, c in zip(away, away[1:], away[2:]))
    near = [value - base <= max(REST * movement, min(unsteady, movement / 4)) for value in away]
    start = next((at for at, rests in enumerate(near) if not rests), len(near))
    end = next((at for at, rests in enumerate(reversed(near)) if not rests), len(near))
    return Rest(start if start > 2 else 0, end if end > 2 else 0, movement > max(LEAST, limit * unsteady), usual_step)


def choose_cut(left: list[bytes], left_rest: Rest, right: list[bytes], right_rest: Rest, *,
               most_cut: int, limit: float, shared: int) -> Cut:
    """The cut at one join that removes the most resting frames, at most twice ``most_cut``.

    The rest is often all on one side: a model lets a movement run out slowly and starts the next one at once. So the
    limit counts for the join, not for each side.

    Only resting frames may go, so the movement is never cut into. The frames that meet, and every pair of frames
    the join blends, must be no farther apart than ``limit`` times the usual step inside a clip (with the floor
    ``largest_step`` uses, so a very still clip does not demand an exact match). Two clips differ in grain and light
    even where both rest, so a join may also be up to a quarter farther apart than it is uncut. If the uncut join is
    more than twice over the limit, nothing is cut: the join stays as it was, and the report says so.
    """
    rest_before = max(0, left_rest.end + right_rest.start - shared)
    meeting = distance(left[-1], right[0])
    most_left = min(2 * most_cut, left_rest.end, len(left) - shared) if left_rest.moved else 0
    most_right = min(2 * most_cut, right_rest.start, len(right) - shared) if right_rest.moved else 0
    if most_left <= 0 and most_right <= 0:
        return Cut(0, 0, rest_before, rest_before, meeting)
    allowed = limit * max(left_rest.usual_step, right_rest.usual_step, 0.25)
    # Every pair the blend could show, measured once: the last frames of the left clip against the first of the right.
    apart = {(i, j): distance(left[i], right[j])
             for i in range(len(left) - shared - most_left, len(left))
             for j in range(most_right + shared)}
    uncut = max(apart[(len(left) - shared + at, at)] for at in range(shared))
    if uncut <= 2 * allowed:
        allowed = max(allowed, WORSE * uncut)
    best: tuple[int, int, float] | None = None
    for cut_left in range(most_left + 1):
        for cut_right in range(min(most_right, 2 * most_cut - cut_left) + 1):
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

    Each join blends ``shared`` frames and may cut twice ``most_cut`` resting frames, so a clip after the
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
