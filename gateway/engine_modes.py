"""Modes: named sets of engines the owner keeps out of use for a while, for one stated reason.

A mode is owner data in the config section ``engine_modes``. While one runs, ``overlay`` lays it over the owner's
per-engine availability marks as ``maintenance``, so every check that already refuses a marked engine refuses these too,
with the mode's sentence. The marks themselves are never rewritten: an engine that is already out of use keeps its own
mark, and going back to normal only removes the running mode. A mode has an end time if the owner gave it one; with
``switch_back`` it ends itself then, without it the time is a reminder.

``ModeKeeper`` does the other half. It waits until an engine has finished what it was doing and stops it, once per run
of a mode. It never starts an engine and never stops one twice, so it cannot fight another program that manages the
same engine: when a stopped engine runs again, the keeper only says so, and requests stay refused. It also ends a mode
whose time has come; an engine it stopped starts again with the next request that needs it.
"""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from gateway import admin_store, availability_reasons, config_fold, engine_absence, pause_words
from gateway import config_layers as layers

#: Marks that already take an engine out of use. A mode leaves such an engine as it is.
HELD_STATES = frozenset(availability_reasons.OVERRIDE_REASONS)
PROGRESS_KEY = "engine_modes_progress"


@dataclass(frozen=True)
class Running:
    """The mode that runs now, as one value."""

    mode_id: str
    name: str
    reason: str
    engines: tuple[str, ...]
    run_id: str
    started_at: int
    ends_at: int | None = None
    switch_back: bool = False  # the mode ends itself at ``ends_at``
    kinds: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # the kinds of work each engine does

    @property
    def automatic_end(self) -> int | None:
        """When the mode ends itself. A reminder gives callers no return time."""
        return self.ends_at if self.switch_back else None

    def sentence_for(self, *engines: str) -> str:
        """What a person or an app is told about these engines: what is paused, why, and until when or since when."""
        kinds = {kind for engine in engines for kind in self.kinds.get(engine, ())}
        return pause_words.paused(kinds, reason=self.reason.strip() or self.name, since=self.started_at, ends_at=self.automatic_end)

    @property
    def sentence(self) -> str:
        """The same for everything this mode keeps out of use."""
        return self.sentence_for(*self.engines)

    @property
    def due(self) -> bool:
        """The time at which this mode ends itself has come."""
        return self.switch_back and self.ends_at is not None and self.ends_at <= time.time()

    @property
    def paused_kinds(self) -> frozenset[str]:
        return frozenset(kind for engine in self.engines for kind in self.kinds.get(engine, ()))

    def mark(self, engine: str) -> dict[str, Any]:
        """The availability mark of an engine this mode keeps out of use. ``public`` says the sentence may be shown to
        everyone; an ordinary mark's reason is a private note of the owner."""
        resumes_at = pause_words.resumes_at(self.automatic_end)
        return {"state": "maintenance", "reason": self.sentence_for(engine),
                "retry_after_seconds": engine_absence.wait_s(self.started_at, self.automatic_end),
                "public": True, "mode": self.mode_id, "since": self.started_at,
                **({"resumes_at": resumes_at} if resumes_at else {})}


def running_in(document: Mapping[str, Any]) -> Running | None:
    active = document.get("active")
    if not isinstance(active, Mapping):
        return None
    mode = (document.get("modes") or {}).get(active["mode"])
    if mode is None:  # refused on save; a hand-edited store can still hold it
        return None
    return Running(active["mode"], mode["name"], mode["reason"], tuple(mode["engines"]), active["run_id"],
                   active["started_at"], active.get("ends_at"), document.get("switch_back") == active["run_id"])


def mode_problems(section: Mapping[str, Any], _context: Mapping[str, Any]) -> list[layers.Problem]:
    """The section's rule: the running mode exists, so it cannot be deleted while it runs."""
    active, modes = section.get("active"), section.get("modes")
    if isinstance(active, Mapping) and isinstance(modes, Mapping) and active.get("mode") not in modes:
        return [layers.Problem("/active", "unknown_mode", layers.INVALID, "The running mode does not exist.")]
    return []


def tell(body: dict[str, Any], mark: Mapping[str, Any] | None, also: str = "") -> None:
    """Put the sentence of a mark that is meant for everyone into a refusal body (an Ollama-shaped one holds it as text),
    with the planned end when it is known. ``also`` is said after it: what still works for this caller."""
    sentence = availability_reasons.public_sentence(mark)
    if not sentence:
        return
    sentence = f"{sentence} {also}".strip()
    error = body.get("error")
    if isinstance(error, dict):
        error["message"] = sentence
        if resumes_at := availability_reasons.public_end(mark):
            error["resumes_at"] = resumes_at
    elif isinstance(error, str):
        body["error"] = sentence


def overlay(marks: Mapping[str, Any], running: Running | None) -> dict[str, Any]:
    """The owner's availability marks with the running mode laid over them. ``marks`` is not changed."""
    laid = dict(marks)
    for engine in running.engines if running else ():
        if not already_held(marks.get(engine)):
            laid[engine] = running.mark(engine)
    return laid


def already_held(mark: Any) -> bool:
    return isinstance(mark, Mapping) and str(mark.get("state") or "").strip().lower() in HELD_STATES


class CurrentMode:
    """The running mode, read from the store on every ask. When the store cannot be read it answers what it read last,
    so an engine is not handed out because the database was busy for a moment."""

    def __init__(self, path: Callable[[], Path], kinds: Callable[[str], tuple[str, ...]] = lambda _engine: ()) -> None:
        self._path, self._kinds = path, kinds
        self._last: Running | None = None
        self._lock = threading.Lock()

    def read(self) -> Running | None:
        """Raises when the store cannot be read."""
        running = self.named(running_in(config_fold.engine_modes(self._path()).effective))
        with self._lock:
            self._last = running
        return running

    def named(self, running: Running | None) -> Running | None:
        """The same mode, which can also say what kinds of work its engines do."""
        return running and replace(running, kinds={engine: self._kinds(engine) for engine in running.engines})

    def get(self) -> Running | None:
        try:
            return self.read()
        except Exception as error:  # noqa: BLE001 - keep what is known; the read is tried again on the next ask
            print(f"[engine_modes] WARNING: the running mode could not be read ({type(error).__name__})", flush=True)
            return self.known()

    def known(self) -> Running | None:
        """What was read last, without a read: for a caller on the event loop."""
        with self._lock:
            return self._last


# ---------------------------------------------------------------------------------------------------------------------
# Stopping the engines
# ---------------------------------------------------------------------------------------------------------------------

FINISHING, STOPPING, OFF = "finishing", "stopping", "off"
NOT_MANAGED, STILL_RUNNING, RUNNING_AGAIN = "not_managed", "still_running", "running_again"
RELEASING_MEMORY = "releasing_memory"
ALREADY_OFF, MISSING = "already_off", "missing"
#: States with nothing left to do. The keeper only looks at such an engine from time to time.
SETTLED = frozenset({OFF, NOT_MANAGED, STILL_RUNNING, RUNNING_AGAIN})

STOP_TRIES = 3
QUIET_LOOKS = 2   # looks in a row without work before a stop, so the gap between two steps of one job is not "finished"
BUSY_S, WATCH_S, IDLE_S = 2.0, 20.0, 30.0


@dataclass(frozen=True)
class _EndTime:
    """Who the change log names when a mode ends itself."""

    subject: str = "system"
    actor_kind: str = "system"
    audit_actor_id: str = "engine_modes"
    actor_label: str = "End time of the mode"


class _Moved(Exception):
    """The owner ended, changed or replaced the mode before it could end itself."""


def _set(row: dict[str, Any], state: str, **facts: Any) -> None:
    if row.get("state") != state:
        row["state"], row["at"] = state, int(time.time())
    for name in ("work", "why"):
        row.pop(name, None)
    row.update({name: value for name, value in facts.items() if value is not None})


class ModeKeeper:
    """Stops the engines of the running mode, each once, when each has finished its work.

    ``stop`` and ``observe`` are the lifecycle layer's; ``stop`` is given a last check, so an engine is not
    stopped after the owner went back to normal. ``release`` asks an engine that cannot be stopped for its memory. ``work``
    counts what an engine is still doing. ``base_marks`` are the owner's own marks, without the mode."""

    def __init__(self, *, current: CurrentMode, path: Callable[[], Path], base_marks: Callable[[], Mapping[str, Any]],
                 engines: Callable[[], Mapping[str, Any]], work: Callable[[str], int],
                 stop: Callable[[str, Callable[[], bool]], Awaitable[Any]], observe: Callable[[str], Awaitable[str]],
                 release: Callable[[str], Awaitable[bool]], changed: Callable[[], None] = lambda: None) -> None:
        self._current, self._path, self._base_marks, self._engines = current, path, base_marks, engines
        self._work, self._stop, self._observe, self._release = work, stop, observe, release
        self._changed, self._untold = changed, False
        self._run_id: str | None = None
        self._rows: dict[str, dict[str, Any]] = {}
        self._quiet: dict[str, int] = {}
        self._tries: dict[str, int] = {}
        self._wake = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._saved: Any = None

    def named(self, running: Running | None) -> Running | None:
        return self._current.named(running)

    # -- the loop ---------------------------------------------------------------------------

    def wake(self) -> None:
        """Look now: the owner started, changed or ended a mode. Safe from any thread."""
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wake.set)

    async def run(self) -> None:
        self._loop, self._wake = asyncio.get_running_loop(), asyncio.Event()
        while True:
            self._wake.clear()
            try:
                wait = await self.look()
            except Exception as error:  # noqa: BLE001 - one bad look must not end the follow-up of every later mode
                print(f"[engine_modes] WARNING: the follow-up failed once ({type(error).__name__}); trying again", flush=True)
                wait = BUSY_S * 5
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def look(self) -> float:
        """One pass over the engines of the running mode; answers how long to wait before the next one."""
        running = await asyncio.to_thread(self._current.read)
        if self._untold or (running is not None and running.due):
            running = await asyncio.to_thread(self._end, running)
        if running is None:
            self._run_id, self._rows, self._quiet, self._tries = None, {}, {}, {}
            return IDLE_S
        if running.run_id != self._run_id:
            await self._begin(running)
        marks, engines = await asyncio.to_thread(lambda: (self._base_marks(), self._engines()))
        followed = [engine for engine in running.engines if engines.get(engine) and not already_held(marks.get(engine))]
        for engine in set(self._rows) - set(followed):
            for table in (self._rows, self._quiet, self._tries):
                table.pop(engine, None)
        await asyncio.gather(*(self._advance(engine) for engine in followed))
        await self._save(running.run_id)
        waiting = any(row.get("state") not in SETTLED for row in self._rows.values())
        wait = BUSY_S if waiting else WATCH_S
        return min(wait, max(0.0, running.ends_at - time.time())) if running.switch_back and running.ends_at else wait

    def _end(self, running: Running | None) -> Running | None:
        """End a mode whose time has come, unless the owner changed it meanwhile; answers the mode that runs now."""
        def back(document: dict[str, Any]) -> dict[str, Any]:
            now = running_in(document)
            if now is None or now.run_id != running.run_id or not now.due:
                raise _Moved
            return {**document, "active": None, "switch_back": None}

        if running is not None and running.due:
            try:
                config_fold.change_engine_modes(self._path(), back, _EndTime(), action="engine_mode.normal", target_id="normal")
            except _Moved:
                pass
            else:
                self._untold = True
        if self._untold:  # asked again on the next look if it fails: the change is saved, but the gateway has not read it
            self._changed()
            self._untold = False
        return self._current.read()

    async def _begin(self, running: Running) -> None:
        """A run this process has not followed yet: a new one, or one from before a restart, which goes on where it was."""
        record = await asyncio.to_thread(admin_store.get_operator_setting, PROGRESS_KEY, path=self._path())
        stored = record["value"] if record else None
        same = isinstance(stored, Mapping) and stored.get("run_id") == running.run_id
        self._rows = {name: dict(row) for name, row in stored["engines"].items()} if same else {}
        self._run_id, self._quiet, self._tries = running.run_id, {}, {}

    async def _save(self, run_id: str) -> None:
        value = {"run_id": run_id, "engines": {
            name: {key: row[key] for key in ("state", "at", "why", "memory", "release_tries") if key in row}
            for name, row in self._rows.items()}}
        if value != self._saved:
            await asyncio.to_thread(admin_store.put_operator_setting, PROGRESS_KEY, value, updated_by="system", path=self._path())
            self._saved = value

    async def _advance(self, engine: str) -> None:
        row = self._rows.setdefault(engine, {})
        if row.get("state") in SETTLED:
            await self._watch(engine, row)
            return
        work = await asyncio.to_thread(self._work, engine)
        if work > 0:
            self._quiet[engine] = 0
            _set(row, FINISHING, work=work)
            return
        self._quiet[engine] = self._quiet.get(engine, 0) + 1
        if self._quiet[engine] < QUIET_LOOKS:
            if row.get("state") not in (STOPPING, RELEASING_MEMORY):
                _set(row, FINISHING, work=0)
            return
        if "release_tries" in row:
            await self._release_memory(engine, row)
            return
        _set(row, STOPPING)
        try:
            answer = await self._stop(engine, lambda: self._still_kept_off(engine))
            result, why = answer.result, answer.why
        except Exception as error:  # noqa: BLE001 - a driver that raises is an engine that did not stop
            print(f"[engine_modes] WARNING: stopping engine {engine!r} failed ({type(error).__name__})", flush=True)
            result, why = "unverified", "The stop command failed."
        if result == "done":
            _set(row, OFF)
        elif result == "not_managed":
            row["release_tries"] = 0
            await self._release_memory(engine, row)
        elif result == "busy":
            self._quiet[engine] = 0
            _set(row, FINISHING, why=why)
        else:
            self._tries[engine] = self._tries.get(engine, 0) + 1
            if self._tries[engine] >= STOP_TRIES:
                _set(row, STILL_RUNNING, why=why)

    async def _release_memory(self, engine: str, row: dict[str, Any]) -> None:
        """Ask an engine that cannot be stopped for its memory, until it gives it back or has been asked often enough."""
        work = await asyncio.to_thread(self._work, engine)
        if work > 0:
            self._quiet[engine] = 0
            _set(row, FINISHING, work=work)
            return
        if not self._still_kept_off(engine):
            return
        _set(row, RELEASING_MEMORY)
        row["release_tries"] = row.get("release_tries", 0) + 1
        try:
            returned = await self._release(engine) is True
        except Exception as error:  # noqa: BLE001 - a failed release is retried on a later look
            print(f"[engine_modes] WARNING: releasing memory for engine {engine!r} failed ({type(error).__name__})", flush=True)
            returned = False
        if returned:
            _set(row, NOT_MANAGED, memory="given_back")
        elif row["release_tries"] >= STOP_TRIES:
            _set(row, NOT_MANAGED, memory="kept")

    def _still_kept_off(self, engine: str) -> bool:
        """Read anew: a refusal may rest on what was read last, a stop may not. Unreadable is no; the next look asks again."""
        try:
            running = self._current.read()
        except Exception:  # noqa: BLE001 - not known to be wanted
            return False
        return running is not None and running.run_id == self._run_id and engine in running.engines and not running.due

    async def _watch(self, engine: str, row: dict[str, Any]) -> None:
        if row["state"] == NOT_MANAGED:
            return
        seen = await self._observe(engine)
        if seen == "stopped":
            _set(row, OFF)
        elif seen == "running" and row["state"] == OFF:
            _set(row, RUNNING_AGAIN)

    # -- the view ---------------------------------------------------------------------------

    def engines_view(self, running: Running) -> list[dict[str, Any]]:
        """What each engine of the running mode is doing now, in the mode's own order."""
        marks, engines = self._base_marks(), self._engines()
        rows = self._rows if self._run_id == running.run_id else {}
        view = []
        for engine in running.engines:
            row = rows.get(engine) or {"state": FINISHING}
            if engine not in engines:
                row = {"state": MISSING}
            elif already_held(marks.get(engine)) or not engines[engine]:
                row = {"state": ALREADY_OFF}
            view.append({"id": engine, **{key: row[key] for key in ("state", "at", "work", "why", "memory") if key in row}})
        return view
