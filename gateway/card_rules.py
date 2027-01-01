"""One check before work starts on a graphics card, whichever way the work comes in.

Every request to an engine leaves through ``engine_egress``. This module decides there whether the engine may start work:

- An engine is *held* from the first request that starts work on it until its work ends. A request to an engine whose
  holding was granted joins it at once, unless its kind of job takes more than was granted: then it needs room as below.
- Any other request needs room. What its engine must still take (its stated need less what its processes hold now), beside
  what every other engine at work on that card may still take, must fit in the free memory.
- Without room, idle engines are asked to give their memory back, only when that covers the shortage, and as few as
  possible. Otherwise the request waits its turn for a bounded time, and then gets one clear answer (``CardBusy``).
- A caller with another way to do the work (``no_wait``) gets that answer at once.

What an engine needs is data on its service record: its cards (``resources.gpu.devices``), its memory
(``resources.vram_gb_estimate``, or the claim of its ``resource_capacity``), what a kind of job takes when that is less
(``resources.job_vram_gb``, by workflow) and how to unload it (``residency.unload``). An
engine that states no amount is *unknown*: it is let through as before and recorded, never guessed.

The rule is off by default, and the owner can switch it on for some engines only. Where it is off it records what it would
decide and changes nothing (``mode`` "shadow").

The order-dependent parts are model-checked in docs/design/card-rules-tla. State is in memory: one gateway process serves
one database. After a restart an engine with its own queue counts as at work until its queue reads empty.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from gateway import client_errors, media_jobs
from gateway.card_memory import CardReading
from gateway.transition_gate import TransitionUnavailable

LOG = logging.getLogger(__name__)

# A reading is used for this long. The gateway accounts for its own requests and unloads in between; only an engine that
# empties itself, or a program outside the gateway, can make it wrong.
READING_MAX_AGE_S = 5.0
READING_REFRESH_S = 4.0
READING_TIMEOUT_S = 5.0
# A caller that does not wait gets its answer soon, also when an engine is slow to say whether its queue is empty.
NO_WAIT_QUEUE_TIMEOUT_S = 0.5
RELEASE_TIMEOUT_S = 30.0
DEFAULT_WAIT_S = 120.0
DEFAULT_JOB_WAIT_S = 1800.0
RECHECK_S = 0.5
# An engine that was asked for its memory is not asked again by the same request for this long.
ASK_AGAIN_S = 10.0
RETRY_AFTER_S = 10
MAX_SHADOW_TASKS = 8
# The outcomes of a request that nothing held up: the record by the hour leaves them out.
_WENT_ON = frozenset({"passed", "joined", "would_pass"})
RECORD_FLUSH_S = 30.0

FITS, UNKNOWN, SHORT, IMPOSSIBLE = "fits", "unknown", "short", "impossible"


class CardBusy(TransitionUnavailable):
    """The card has no room for this work now. Nothing was sent. The attributes are what a failed job records."""

    code, category, before_send = "resource_unavailable", "capacity", True

    def __init__(self, engine: str, *, reason: str = "card_busy") -> None:
        super().__init__("graphics-card", reason=reason, service=engine, retry_after_s=RETRY_AFTER_S)
        self.retryable = reason != "card_too_small"
        self.client_message = client_errors.REASONS["graphics_card_busy" if self.retryable else "graphics_card_too_small"]


def busy_response(refused: CardBusy) -> Any:
    """The one answer of a request that found no room: 503, code ``resource_unavailable``, and when to ask again."""
    if not refused.retryable:
        return client_errors.client_error(503, "graphics_card_too_small", code=refused.code, error_type="service_unavailable")
    seconds = client_errors.retry_after(str(refused.retry_after_s))
    return client_errors.client_error(503, "graphics_card_busy", code=refused.code, error_type="service_unavailable",
                                      headers={"Retry-After": seconds} if seconds else None)


class CardWaitCancelled(CardBusy, media_jobs.CancellationPending):
    """The caller of a waiting request is gone, or its job was cancelled. Its place was given up."""

    def __init__(self, engine: str) -> None:
        super().__init__(engine, reason="cancelled")


async def _is_gone(cancelled: Callable[[], Any] | None) -> bool:
    if cancelled is None:
        return False
    gone = cancelled()
    return bool(await gone if inspect.isawaitable(gone) else gone)


@dataclass(frozen=True)
class Engine:
    """What one engine's record says about cards. Records that share an address are one engine."""

    id: str
    cards: frozenset[int]
    need_mb: int | None = None
    addresses: frozenset[str] = frozenset()
    # The paths that start work; ``None`` means every request that is not a plain read.
    work_paths: frozenset[str] | None = None
    # Its declared operations that only give memory back. They are never work.
    freeing_paths: frozenset[str] = frozenset()
    # It answers a request before the work ends, so only its own queue says when it is done.
    own_queue: bool = False
    can_unload: bool = False
    services: tuple[str, ...] = ()
    # What one kind of job takes, by its workflow. Every other request counts as ``need_mb``, the most any work takes.
    job_mb: Mapping[str, int] = field(default_factory=dict, hash=False)

    @property
    def card(self) -> int | None:
        """The one card its stated amount belongs to. An amount over several cards does not say how much goes where."""
        return next(iter(self.cards)) if len(self.cards) == 1 else None


@dataclass(frozen=True)
class Plan:
    engines: Mapping[str, Engine] = field(default_factory=dict)
    by_address: Mapping[str, str] = field(default_factory=dict)
    by_service: Mapping[str, str] = field(default_factory=dict)
    # Services that state no card, or cannot be covered, with the reason: they are reported, never guessed.
    uncovered: Mapping[str, str] = field(default_factory=dict)


@dataclass
class _Holding:
    count: int = 0
    granted: bool = False
    sent: int = 0
    # The largest amount its requests stated until it ends; ``None`` is the whole amount of the engine.
    need_mb: int | None = None


@dataclass(frozen=True)
class Verdict:
    kind: str
    short_mb: int = 0
    others: tuple[str, ...] = ()
    why: str = ""


def _larger(one: int | None, other: int | None) -> int | None:
    """The larger of two amounts; ``None`` is the whole amount of the engine."""
    return None if one is None or other is None else max(one, other)


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _hour() -> str:
    return time.strftime("%Y-%m-%dT%H", time.gmtime())


class _Ticket:
    __slots__ = ("engine", "loop", "wake", "asked")

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.asked: dict[str, float] = {}


class Hold:
    """One request's part in a holding. ``leave`` ends it, once, from any thread."""

    __slots__ = ("_rules", "_engine", "_open")

    def __init__(self, rules: "CardRules", engine: str) -> None:
        self._rules, self._engine, self._open = rules, engine, True

    def leave(self) -> None:
        if self._open:
            self._open = False
            self._rules._leave(self._engine)


_NO_WAIT: ContextVar[bool] = ContextVar("card_rules_no_wait", default=False)
# The check of ``cancelled_by`` and the task it belongs to: work that this task starts beside itself may outlive its caller.
_CANCELLED: ContextVar[tuple[asyncio.Task[Any] | None, Callable[[], Awaitable[bool]]] | None] = ContextVar(
    "card_rules_cancelled", default=None)


@dataclass(eq=False)
class _Job:
    """A job that holds an engine. It says itself when it has ended, as tasks it started may live longer."""

    engine: str
    open: bool = True


# The jobs this work belongs to: their own requests are part of their holding, whatever amount they state.
_IN_JOB: ContextVar[tuple[_Job, ...]] = ContextVar("card_rules_in_job", default=())


def _own_request(engine: Engine) -> bool:
    return any(job.open and job.engine == engine.id for job in _IN_JOB.get())


@contextlib.contextmanager
def no_wait() -> Generator[None]:
    """The caller has another way to do this work: answer at once instead of waiting or unloading anything."""
    token = _NO_WAIT.set(True)
    try:
        yield
    finally:
        _NO_WAIT.reset(token)


@contextlib.contextmanager
def cancelled_by(check: Callable[[], Awaitable[bool]]) -> Generator[None]:
    """While a request of this task waits for a card, ``check`` says whether its caller is gone."""
    token = _CANCELLED.set((asyncio.current_task(), check))
    try:
        yield
    finally:
        _CANCELLED.reset(token)


class CardRules:
    def __init__(
        self, *, read: Callable[[], CardReading], release: Callable[[str], Awaitable[bool]],
        queue_is_empty: Callable[[str], Awaitable[bool]], record: Callable[[dict[str, Any]], None] | None = None,
        enabled: Callable[[], bool] = lambda: False, only: Callable[[], Sequence[str] | None] = lambda: None,
        wait_s: Callable[[], float] = lambda: DEFAULT_WAIT_S,
        job_wait_s: Callable[[], float] = lambda: DEFAULT_JOB_WAIT_S, tidy: Callable[[], None] = lambda: None,
    ) -> None:
        self._read, self._release, self._queue_is_empty = read, release, queue_is_empty
        self._record, self._enabled, self._only, self._wait_s, self._job_wait_s = record, enabled, only, wait_s, job_wait_s
        # Ends the holdings of answers that were dropped without a close; asked before a wait concludes anything.
        self._tidy = tidy
        # Never held while calling out. ``engine_egress`` may call in while it holds its own lock, never the reverse.
        self._lock = threading.RLock()
        self.plan = Plan()
        self._held: dict[str, _Holding] = {}
        # Engines that are being emptied, each with the number of unloads that say so.
        self._unloading: dict[str, int] = {}
        # Which engine each unload claimed: the records may change before it ends.
        self._claimed: dict[str, list[str]] = {}
        self._line: list[_Ticket] = []
        self._reading: CardReading | None = None
        # Readings being made, each with the task that makes it: what happens meanwhile is written into them too.
        self._making: list[tuple[CardReading, asyncio.Task[CardReading | None]]] = []
        self._readable = True
        self._last_work: dict[str, float] = {}
        self._decided: set[str] = set()     # the engines that the rule decided for when it was last asked
        self._shadow: set[asyncio.Task[None]] = set()
        self._rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._waits: dict[tuple[str, str, str, str], dict[str, int]] = {}
        self._peaks: dict[tuple[str, str, int], int] = {}

    # ---- what the records say --------------------------------------------------------------------------------------------

    def install(self, plan: Plan) -> None:
        """Take a new plan. An engine with its own queue that is new here counts as at work until its queue reads empty."""
        with self._lock:
            for engine in plan.engines.values():
                if engine.own_queue and engine.id not in self.plan.engines:
                    self._held.setdefault(engine.id, _Holding())
            for gone in set(self._held) - set(plan.engines):
                if self._held[gone].count == 0:
                    del self._held[gone]
            self.plan = plan
            self._reading = None

    def engine_for(self, address: str, method: str, path: str | None) -> Engine | None:
        """The engine this request starts work on, or ``None``: a plain read, a control call, or an engine on no card."""
        engine = self.plan.engines.get(self.plan.by_address.get(address, ""))
        if engine is None or method in ("GET", "HEAD", "OPTIONS") or path in engine.freeing_paths:
            return None
        return engine if engine.work_paths is None or path is None or path in engine.work_paths else None

    # ---- the way in ------------------------------------------------------------------------------------------------------

    async def enter(self, engine: Engine, *, need_mb: int | None = None, wait_s: float | None = None, quiet: bool = False,
                    cancelled: Callable[[], Any] | None = None, on_wait: Callable[[float], None] | None = None) -> Hold:
        """Hold the engine for one request: at once, after a wait, or not at all (``CardBusy``). ``need_mb`` is what this work
        takes when that is known, else the engine's whole amount counts. ``quiet`` keeps a plain pass out
        of the record, for a holding around work whose requests are counted themselves. ``cancelled`` ends the wait, and
        ``on_wait`` is told once, with the longest time, when there is one."""
        started = time.monotonic()
        if not self._authority(engine):
            self._watch(engine, quiet, need_mb)
            return Hold(self, engine.id)
        with self._lock:
            if self._joins(engine, need_mb):
                return self._grant(engine, need_mb)
            verdict = (Verdict(SHORT, why="unloading") if engine.id in self._unloading
                       else self._judge(engine, self._reading, need_mb))
            # An engine that states no amount goes through as it did before the rule, without a wait.
            if (verdict.kind == UNKNOWN and verdict.why != "no_reading") or (verdict.kind == FITS and self._may_pass(engine, need_mb)):
                if not quiet:
                    self._note(engine, verdict, "passed", started)
                return self._grant(engine, need_mb)
        if cancelled is None and (caller := _CANCELLED.get()) is not None and caller[0] is asyncio.current_task():
            cancelled = caller[1]
        return await self._wait_turn(engine, started, self._wait_s() if wait_s is None else wait_s, cancelled, on_wait, need_mb)

    @contextlib.asynccontextmanager
    async def hold(self, service_id: str, *, wait_s: float | None = None, quiet: bool = True,
                   cancelled: Callable[[], Any] | None = None) -> AsyncIterator[None]:
        """Hold a service's engine around work that is more than one request: an engine start, a whole job, or (``quiet``
        False, as nothing else counts it) a session over a socket of its own."""
        engine = self.plan.engines.get(self.plan.by_service.get(service_id, ""))
        held = await self.enter(engine, wait_s=wait_s, quiet=quiet, cancelled=cancelled) if engine is not None else None
        try:
            yield
        finally:
            if held is not None:
                held.leave()

    @contextlib.asynccontextmanager
    async def hold_for_job(self, service_id: str, *, cancelled: Callable[[], Any], on_wait: Callable[[float], None],
                           kind: str | None = None, resumed: bool = False) -> AsyncIterator[None]:
        """Hold a service's engine for a whole job, which may wait longer than a request. ``kind`` is the job's workflow: the
        engine's record may state what it takes. The requests of the job belong to this holding. The engine of a ``resumed`` job works
        on it already, so that holding is stated and not asked for."""
        engine = self.plan.engines.get(self.plan.by_service.get(service_id, ""))
        if engine is None:
            yield
            return
        need_mb = engine.job_mb.get(kind) if isinstance(kind, str) else None
        if need_mb is not None and not resumed:
            with self._lock:
                last = self._held.get(engine.id)
                left_over = last is not None and last.count <= 0 and (last.need_mb is None or last.need_mb > need_mb)
            if left_over:  # the amount of the job before counts only while the engine's own queue still has it
                await self._settle(engine, NO_WAIT_QUEUE_TIMEOUT_S)
        around = tuple(job for job in _IN_JOB.get() if job.open)
        # A job inside another job of the same engine is no request of that job: it states its own amount.
        _IN_JOB.set(tuple(job for job in around if job.engine != engine.id))
        try:
            held = (self._grant(engine, need_mb) if resumed
                    else await self.enter(engine, need_mb=need_mb, wait_s=self._job_wait_s(), cancelled=cancelled, on_wait=on_wait))
        finally:
            _IN_JOB.set(around)
        job = _Job(engine.id)
        _IN_JOB.set((*around, job))
        try:
            yield
        finally:
            job.open = False
            held.leave()

    def wait_s(self) -> float:
        """The longest time that one request waits."""
        return float(self._wait_s())

    def _authority(self, engine: Engine) -> bool:
        """Whether the rule decides for this engine. It only watches the engines that the owner's list leaves out."""
        only = self._only()
        decides = bool(self._enabled()) and (only is None or not {engine.id, *engine.services}.isdisjoint(only))
        if decides != (engine.id in self._decided):
            with self._lock:
                if not decides:
                    self._decided.discard(engine.id)
                else:
                    self._decided.add(engine.id)
                    # What started while the rule only watched was never checked: it keeps others out, and nothing joins it.
                    if (holding := self._held.get(engine.id)) is not None:
                        holding.granted = False
        return decides

    def _joins(self, engine: Engine, need_mb: int | None) -> bool:
        """True when this work belongs to a holding whose room was checked for at least as much."""
        holding = self._held.get(engine.id)
        return (holding is not None and holding.granted and engine.id not in self._unloading
                and (_own_request(engine) or self._within(holding, need_mb)))

    @staticmethod
    def _within(holding: _Holding, need_mb: int | None) -> bool:
        return holding.need_mb is None or (need_mb is not None and need_mb <= holding.need_mb)

    def _grant(self, engine: Engine, need_mb: int | None = None) -> Hold:
        with self._lock:
            holding = self._held.get(engine.id)
            if holding is None:
                holding = self._held[engine.id] = _Holding(need_mb=need_mb)
            elif not _own_request(engine):
                holding.need_mb = _larger(holding.need_mb, need_mb)
            holding.granted = True
            holding.count += 1
            holding.sent += 1
            self._last_work[engine.id] = time.monotonic()
            for reading in self._readings():
                reading.worked[engine.id] = _larger(reading.worked.get(engine.id, 0), holding.need_mb)
        return Hold(self, engine.id)

    def _leave(self, engine_id: str) -> None:
        with self._lock:
            holding = self._held.get(engine_id)
            if holding is None:
                return
            holding.count -= 1
            self._last_work[engine_id] = time.monotonic()
            engine = self.plan.engines.get(engine_id)
            if holding.count <= 0 and (engine is None or not engine.own_queue):
                del self._held[engine_id]
            self._wake()

    # ---- the wait --------------------------------------------------------------------------------------------------------

    def _wake(self) -> None:
        for ticket in self._line:
            with contextlib.suppress(RuntimeError):  # its loop has ended
                ticket.loop.call_soon_threadsafe(ticket.wake.set)

    def _first(self, ticket: _Ticket) -> bool:
        """True when nobody who came earlier waits for one of the same cards."""
        for other in self._line:
            if other is ticket:
                return True
            if other.engine.cards & ticket.engine.cards:
                return False
        return True

    def _may_pass(self, engine: Engine, need_mb: int | None) -> bool:
        """A request whose engine must still take memory never overtakes one that waits for the same card."""
        reading = self._reading
        return (not any(ticket.engine.cards & engine.cards for ticket in self._line)
                or (reading is not None and self._growth(engine, reading, need_mb) == 0))

    async def _wait_turn(self, engine: Engine, started: float, wait_s: float, cancelled: Callable[[], Any] | None,
                         on_wait: Callable[[float], None] | None, need_mb: int | None) -> Hold:
        ticket = _Ticket(engine)
        patient = not _NO_WAIT.get()
        verdict = Verdict(SHORT)
        asked: set[str] = set()
        waited = False
        with self._lock:
            self._line.append(ticket)
        try:
            while True:
                ticket.wake.clear()
                if not self._authority(engine):  # the owner switched the rule off
                    return self._grant(engine, need_mb)
                with self._lock:
                    first = self._first(ticket)
                    if self._joins(engine, need_mb):
                        self._note(engine, verdict, "joined", started, asked)
                        return self._grant(engine, need_mb)
                if first or not patient:
                    await self._settle(engine, READING_TIMEOUT_S if patient else NO_WAIT_QUEUE_TIMEOUT_S)
                    reading = await self._fresh_reading()
                    with self._lock:
                        verdict = self._judge(engine, reading, need_mb)
                        if engine.id in self._unloading:
                            verdict = Verdict(SHORT, why="unloading")
                        elif verdict.kind == UNKNOWN or (verdict.kind == FITS and (first or self._growth(engine, reading, need_mb) == 0)):
                            self._note(engine, verdict, "waited" if waited else "made_room" if asked else "passed", started, asked)
                            return self._grant(engine, need_mb)
                        # No unload begins after the time is up, so at most one that has begun makes the wait longer.
                        in_time = patient and time.monotonic() < started + wait_s
                        chosen = self._choose(engine, verdict, reading, ticket.asked) if in_time else []
                        for engine_id in chosen:
                            self._mark(engine_id, 1)
                    if verdict.kind == IMPOSSIBLE:
                        self._note(engine, verdict, "refused", started, asked)
                        raise CardBusy(engine.id, reason="card_too_small")
                    if chosen:
                        ticket.asked.update(dict.fromkeys(chosen, time.monotonic()))
                        asked.update(chosen)
                        await self._ask(chosen)
                        if await _is_gone(cancelled):
                            self._note(engine, verdict, "cancelled", started, asked)
                            raise CardWaitCancelled(engine.id)
                        continue
                if not patient:
                    self._note(engine, verdict, "sent_elsewhere", started)
                    raise CardBusy(engine.id)
                left = started + wait_s - time.monotonic()
                if left <= 0:
                    self._note(engine, verdict, "refused", started, asked)
                    raise CardBusy(engine.id)
                if await _is_gone(cancelled):
                    self._note(engine, verdict, "cancelled", started, asked)
                    raise CardWaitCancelled(engine.id)
                if not waited and on_wait is not None:
                    on_wait(left)
                waited = True
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ticket.wake.wait(), timeout=min(RECHECK_S, left))
        finally:
            with self._lock:
                self._line.remove(ticket)
                self._wake()

    async def _settle(self, engine: Engine, timeout_s: float = READING_TIMEOUT_S) -> None:
        """End the holdings of engines on these cards whose own queue is empty now and that got no request meanwhile."""
        self._tidy()
        with self._lock:
            open_queues = [(other, holding, holding.sent) for other_id, holding in self._held.items()
                           if holding.count <= 0 and (other := self.plan.engines.get(other_id)) is not None
                           and other.own_queue and other.cards & engine.cards]
        for other, holding, sent in open_queues:
            try:
                async with asyncio.timeout(timeout_s):
                    empty = await self._queue_is_empty(other.id)
            except Exception as exc:  # noqa: BLE001 - a queue that cannot be read says nothing: the engine stays held
                LOG.info("the queue of %s cannot be read: %s", other.id, type(exc).__name__)
                continue
            with self._lock:
                if empty and self._held.get(other.id) is holding and holding.count <= 0 and holding.sent == sent:
                    del self._held[other.id]

    # ---- the decision ----------------------------------------------------------------------------------------------------

    def _growth(self, engine: Engine, reading: CardReading | None, need_mb: int | None = 0) -> int:
        """What the engine may still take on its card, for the work it holds and for ``need_mb`` more work beside it. The caller
        made sure that its amount is known. What it worked with since the reading began counts too, also when that work has
        ended: it may have left memory that the reading does not show."""
        amount = need_mb
        if (holding := self._held.get(engine.id)) is not None:
            amount = _larger(amount, holding.need_mb)
        if reading is not None:
            amount = _larger(amount, reading.worked.get(engine.id, 0))
        if amount is None:
            amount = engine.need_mb or 0
        held = reading.held_mb.get(engine.id, {}).get(engine.card or 0, 0) if reading is not None else 0
        return max(0, amount - held)

    def _judge(self, engine: Engine, reading: CardReading | None, need_mb: int | None) -> Verdict:
        card = engine.card
        others = tuple(sorted(
            other_id for other_id in set(self._held) | set(reading.worked if reading is not None else ())
            if other_id != engine.id and (other := self.plan.engines.get(other_id)) is not None and other.cards & engine.cards))
        if engine.need_mb is None or card is None:
            return Verdict(UNKNOWN, others=others, why="no_amount" if engine.need_mb is None else "several_cards")
        if reading is None or time.monotonic() - reading.at > READING_MAX_AGE_S or card in reading.unreadable or card not in reading.free_mb:
            return Verdict(UNKNOWN, others=others, why="no_reading")
        growth = self._growth(engine, reading, need_mb)
        if growth == 0:
            return Verdict(FITS, others=others, why="holds_its_memory")
        if growth > reading.total_mb[card]:
            return Verdict(IMPOSSIBLE, growth - reading.total_mb[card], others, "more_than_the_card")
        room = reading.free_mb[card]
        for other_id in others:
            other = self.plan.engines[other_id]
            if other.need_mb is None or other.card is None:
                # It works, and nobody says how much it may take: room cannot be proven until it is done.
                return Verdict(SHORT, growth, others, "other_states_no_amount")
            room -= self._growth(other, reading)
        return Verdict(FITS, 0, others, "room") if growth <= room else Verdict(SHORT, growth - room, others, "no_room")

    def _choose(self, engine: Engine, verdict: Verdict, reading: CardReading | None, asked: Mapping[str, float]) -> list[str]:
        """The idle engines to ask for their memory: the fewest that cover the shortage, and none when they cannot."""
        if verdict.kind != SHORT or verdict.why != "no_room" or reading is None or engine.card is None:
            return []
        card = engine.card
        idle = [(reading.held_mb.get(other.id, {}).get(card, 0), other.id) for other in self.plan.engines.values()
                if other.can_unload and card in other.cards and other.id != engine.id and other.id not in self._held
                and other.id not in self._unloading and time.monotonic() - asked.get(other.id, float("-inf")) > ASK_AGAIN_S]
        enough = [row for row in idle if row[0] >= verdict.short_mb]
        if enough:  # one is enough: the one that has been idle for the longest time
            return [min(enough, key=lambda row: (self._last_work.get(row[1], 0.0), row[0]))[1]]
        chosen, covered = [], 0
        for held, other_id in sorted(idle, reverse=True):
            if held <= 0:
                break
            chosen.append(other_id)
            covered += held
            if covered >= verdict.short_mb:
                return chosen
        return []

    async def _ask(self, engines: list[str]) -> None:
        marked = set(engines)

        async def one(engine_id: str) -> None:
            freed = False
            try:
                async with asyncio.timeout(RELEASE_TIMEOUT_S):
                    freed = await self._release(engine_id)
            except Exception as exc:  # noqa: BLE001 - an engine that keeps its memory leaves the request waiting
                LOG.warning("%s did not give its card memory back: %s", engine_id, type(exc).__name__)
            finally:
                with self._lock:
                    marked.discard(engine_id)
                    self._mark(engine_id, -1)
                    if freed:
                        self.unloaded(engine_id)
                    self._wake()

        try:
            await asyncio.gather(*(one(engine_id) for engine_id in engines))
        finally:
            with self._lock:  # a request cancelled before its first unload began: that task never ran, nor its ``finally``
                for engine_id in marked:
                    self._mark(engine_id, -1)
                self._wake()

    def begin_unload(self, service_id: str) -> bool:
        """Claim the engine for an unload. False while a request that passed the rule is on its way to it or works there.
        While the rule only watches it never refuses."""
        with self._lock:
            engine_id = self.plan.by_service.get(service_id)
            if engine_id is None:
                return True
            holding = self._held.get(engine_id)
            if self._enabled() and holding is not None and holding.count > 0:
                return False
            self._mark(engine_id, 1)
            self._claimed.setdefault(service_id, []).append(engine_id)
            return True

    def end_unload(self, service_id: str) -> None:
        with self._lock:
            claimed = self._claimed.get(service_id)
            if claimed:  # the engine that was claimed, also when the records changed meanwhile
                self._mark(claimed.pop(), -1)
                if not claimed:
                    del self._claimed[service_id]
            self.unloaded(service_id)
            self._wake()

    def _mark(self, engine_id: str, change: int) -> None:
        with self._lock:
            left = self._unloading.get(engine_id, 0) + change
            if left > 0:
                self._unloading[engine_id] = left
            else:
                self._unloading.pop(engine_id, None)

    def unloaded(self, service_id: str) -> None:
        """An unload of this service ended: no reading may still say that it has memory, also one that is being made."""
        with self._lock:
            engine_id = self.plan.by_service.get(service_id, service_id)
            for reading in self._readings():
                reading.held_mb.pop(engine_id, None)
                reading.emptied.add(engine_id)

    # ---- readings --------------------------------------------------------------------------------------------------------

    def _readings(self) -> list[CardReading]:
        return [*([self._reading] if self._reading is not None else []), *(reading for reading, _task in self._making)]

    async def _fresh_reading(self) -> CardReading | None:
        """A reading that ends after this call. Several callers share one. ``None`` when the cards cannot be read."""
        with self._lock:
            loop = asyncio.get_running_loop()
            task = next((task for _reading, task in self._making if task.get_loop() is loop), None)
            if task is None:
                begun = CardReading({}, {}, {}, worked={engine_id: held.need_mb for engine_id, held in self._held.items()})
                task = loop.create_task(self._take(begun))
                self._making.append((begun, task))
        try:
            return await asyncio.wait_for(asyncio.shield(task), READING_TIMEOUT_S)
        except TimeoutError:
            return None

    async def _take(self, begun: CardReading) -> CardReading | None:
        try:
            at = time.monotonic()
            try:
                seen = await asyncio.to_thread(self._read)
            except Exception as exc:  # noqa: BLE001 - without a reading nothing is concluded
                if self._readable:
                    LOG.warning("the cards cannot be read, so nothing is concluded about them: %s", exc)
                self._readable = False
                return None
            self._readable = True
            with self._lock:
                held: dict[str, dict[int, int]] = {}
                for service_id, cards in seen.held_mb.items():
                    engine_id = self.plan.by_service.get(service_id, service_id)
                    if engine_id in begun.emptied:
                        continue
                    into = held.setdefault(engine_id, {})
                    for card, amount in cards.items():
                        into[card] = into.get(card, 0) + amount
                begun.held_mb, begun.free_mb, begun.total_mb = held, seen.free_mb, seen.total_mb
                begun.unreadable, begun.at = seen.unreadable, at
                self._reading = begun
                day = _today()
                for engine_id in self.plan.engines.keys() & held.keys():
                    for card, amount in held[engine_id].items():
                        key = (day, engine_id, card)
                        self._peaks[key] = max(self._peaks.get(key, 0), amount)
                return begun
        finally:
            with self._lock:
                self._making = [row for row in self._making if row[0] is not begun]

    # ---- watching and recording ------------------------------------------------------------------------------------------

    def _watch(self, engine: Engine, quiet: bool, need_mb: int | None) -> None:
        """Shadow: let the request go, and work out beside it what the rule would have said."""
        with self._lock:
            holding = self._held.get(engine.id)
            first = (holding is None or holding.count <= 0
                     or not _own_request(engine) and not self._within(holding, need_mb))
            self._grant(engine, need_mb)
        if first and len(self._shadow) < MAX_SHADOW_TASKS:
            task = asyncio.get_running_loop().create_task(self._would(engine, _NO_WAIT.get(), quiet, need_mb))
            self._shadow.add(task)
            task.add_done_callback(self._shadow.discard)

    async def _would(self, engine: Engine, impatient: bool, quiet: bool, need_mb: int | None) -> None:
        started = time.monotonic()
        try:
            await self._settle(engine)
            reading = await self._fresh_reading()
            with self._lock:
                verdict = self._judge(engine, reading, need_mb)
                chosen = [] if impatient else self._choose(engine, verdict, reading, {})
                outcome = ("would_pass" if verdict.kind in (FITS, UNKNOWN) else "would_refuse" if verdict.kind == IMPOSSIBLE
                           else "would_send_elsewhere" if impatient else "would_ask" if chosen else "would_wait")
                if outcome != "would_pass" or not quiet:
                    self._note(engine, verdict, outcome, started, set(chosen))
        except Exception:  # noqa: BLE001 - watching never fails a request
            LOG.warning("the card rule could not work out a verdict", exc_info=True)

    def _note(self, engine: Engine, verdict: Verdict, outcome: str, started: float, asked: set[str] | None = None) -> None:
        """Count one decision. Rows hold engine names and amounts, nothing of the request or its caller."""
        key = (_today(), engine.id, outcome, verdict.why,
               ",".join(verdict.others), ",".join(sorted(asked or ())))
        took = (time.monotonic() - started) * 1000
        with self._lock:
            row = self._rows.setdefault(key, {"count": 0, "max_short_mb": 0, "max_ms": 0.0, "sum_ms": 0.0})
            row["count"] += 1
            row["max_short_mb"] = max(row["max_short_mb"], verdict.short_mb)
            row["max_ms"] = max(row["max_ms"], took)
            row["sum_ms"] += took
            if outcome not in _WENT_ON:
                wait = self._waits.setdefault((_hour(), engine.id, outcome, self._beside(verdict.others)), {"count": 0, "max_short_mb": 0})
                wait["count"] += 1
                wait["max_short_mb"] = max(wait["max_short_mb"], verdict.short_mb)

    def _beside(self, others: tuple[str, ...]) -> str:
        """The engines at work on the card, each with the amount its work stated: that amount tells one kind of job from another."""
        def amount(engine_id: str) -> str:
            holding = self._held.get(engine_id)
            return "ended" if holding is None else "all" if holding.need_mb is None else f"{holding.need_mb}"
        return ",".join(f"{engine_id}={amount(engine_id)}" for engine_id in others)

    def take_record(self) -> dict[str, Any]:
        """What was counted since the last call, and the plan it was counted under."""
        with self._lock:
            rows, self._rows = self._rows, {}
            peaks, self._peaks = self._peaks, {}
            waits, self._waits = self._waits, {}
            plan = self.plan
        names = ("day", "engine", "outcome", "why", "others", "asked")
        return {
            "decisions": [{**dict(zip(names, key, strict=True)), **row} for key, row in rows.items()],
            "waits": [{"hour": hour, "engine": engine, "outcome": outcome, "beside": beside, **row}
                      for (hour, engine, outcome, beside), row in waits.items()],
            "peaks": [{"day": day, "engine": engine, "card": card, "max_mb": amount} for (day, engine, card), amount in peaks.items()],
            "plan": {
                "decides": bool(self._enabled()), "only": None if (only := self._only()) is None else list(only),
                "engines": {engine.id: {"services": list(engine.services), "cards": sorted(engine.cards), "need_mb": engine.need_mb,
                                        "can_unload": engine.can_unload, "own_queue": engine.own_queue,
                                        **({"job_mb": dict(engine.job_mb)} if engine.job_mb else {})}
                            for engine in plan.engines.values()},
                "uncovered": dict(plan.uncovered),
            },
        }

    async def flush(self) -> None:
        if self._record is not None and self.plan.engines:
            try:
                await asyncio.to_thread(self._record, self.take_record())
            except Exception as exc:  # noqa: BLE001 - a record that cannot be kept never stops work
                LOG.warning("the card rule's record was not kept: %s", type(exc).__name__)

    async def run(self) -> None:
        """Keep a recent reading, so that a request to an engine that is ready passes at once, and write the record."""
        flushed = time.monotonic()
        while True:
            if self.plan.engines:
                await self._fresh_reading()
            if time.monotonic() - flushed >= RECORD_FLUSH_S:
                await self.flush()
                flushed = time.monotonic()
            await asyncio.sleep(READING_REFRESH_S)

    def state(self) -> dict[str, Any]:
        """What is held now, for the owner's report and tests."""
        with self._lock:
            return {"held": {engine: holding.count for engine, holding in self._held.items()},
                    "waiting": [ticket.engine.id for ticket in self._line], "unloading": sorted(self._unloading)}
