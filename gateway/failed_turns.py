"""Ending the repeats of a tool call that cannot work, inside one answer of a chat.

An assistant whose tool call fails tries again, with other words, another size or another workflow, and the person waits
for the same failure many times over. Advice in the result does not stop it. So the gateway keeps, for a short time, what
failed inside one answer, and answers the next try itself.

What one answer is, only the client knows: a chat program can send a header that names the answer it is writing, and a
data row says which header that is (``turn_header`` in the ``client_programs`` config section). A new message, or a
request to write the answer again, has another id, so it always runs. Without such a header nothing is stopped.

What counts, for one engine in one answer:

* The engine could not be reached: nothing else can run on it now, so the next try is answered at once.
* The work broke on the engine: one more real try, then the next one of the same kind (the workflow intent) is answered.
* Anything else does not count (a refusal, a wrong input, no room, a cancel, or an engine that says it ran out of memory:
  a smaller one may fit). A success clears the engine.

An answered try starts the quiet time again. When the engine has had ``QUIET_S`` seconds without a try, one runs: the
person may have answered a question the assistant asked in the middle of its answer.

In memory only, on the event loop; a restart forgets it. No engine is named here: its id is an opaque text.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

QUIET_S = 90.0
TRIES_WHEN_WORK_BREAKS = 2
MAX_TURNS = 512
MAX_JOBS_PER_TURN = 64


@dataclass(frozen=True)
class Work:
    """What a try asks for: the one engine that can do it, and the kind of result."""

    engine: str
    intent: str


@dataclass(frozen=True)
class Failure:
    """What the caller was told, to say again, and whether the engine itself could not be reached."""

    error: str
    facts: Mapping[str, Any]
    unreachable: bool


@dataclass
class _Engine:
    at: float
    unreachable: Failure | None = None
    broke: dict[str, list[Failure]] = field(default_factory=dict)


@dataclass
class _Turn:
    engines: dict[str, _Engine] = field(default_factory=dict)
    jobs: OrderedDict[str, Work] = field(default_factory=OrderedDict)


class FailedTurns:
    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._turns: OrderedDict[str, _Turn] = OrderedDict()

    def _turn(self, turn: str) -> _Turn:
        found = self._turns.setdefault(turn, _Turn())
        self._turns.move_to_end(turn)
        while len(self._turns) > MAX_TURNS:
            self._turns.popitem(last=False)
        return found

    def started(self, turn: str, job_id: str, work: Work) -> None:
        """A try became a job: its end may be read by another call of the same answer."""
        jobs = self._turn(turn).jobs
        jobs[job_id] = work
        while len(jobs) > MAX_JOBS_PER_TURN:
            jobs.popitem(last=False)

    def ended(self, turn: str, job_id: str) -> Work | None:
        """The work of a job that ended, once: reading the same end again counts nothing."""
        found = self._turns.get(turn)
        return found.jobs.pop(job_id, None) if found is not None else None

    def failed(self, turn: str, work: Work, failure: Failure) -> None:
        engine = self._turn(turn).engines.setdefault(work.engine, _Engine(self._now()))
        engine.at = self._now()
        if failure.unreachable:
            engine.unreachable = failure
        else:
            engine.unreachable = None   # it took the work, so it is there again
            engine.broke.setdefault(work.intent, []).append(failure)
            del engine.broke[work.intent][:-TRIES_WHEN_WORK_BREAKS]

    def succeeded(self, turn: str, work: Work) -> None:
        found = self._turns.get(turn)
        if found is not None:
            found.engines.pop(work.engine, None)

    def repeated(self, turn: str, work: Work) -> Failure | None:
        """The failure that answers a try of ``work`` now, or None when it may run."""
        found = self._turns.get(turn)
        engine = found.engines.get(work.engine) if found is not None else None
        if engine is None or self._now() - engine.at >= QUIET_S:
            return None
        if engine.unreachable is not None:
            return engine.unreachable
        broke = engine.broke.get(work.intent, ())
        return broke[-1] if len(broke) >= TRIES_WHEN_WORK_BREAKS else None

    def answered(self, turn: str, work: Work) -> None:
        """A try was answered without running: the quiet time starts again."""
        self._turn(turn).engines[work.engine].at = self._now()
