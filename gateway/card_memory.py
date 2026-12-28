"""How much memory each graphics card has free, and how much each engine holds on it.

Read from the driver's own library (about 2 ms), because ``nvidia-smi`` takes 40 to 65 ms for each question and the card
rule (gateway/card_rules.py) asks before work starts. Reading does no work on a card.

A reading takes the memory of the processes first and the free memory last. In that order an engine that grows between the
two is counted twice, which is safe; in the other order its growth would be counted nowhere
(docs/design/card-rules-tla, ``CardRules-broken-reading-order``).
"""

from __future__ import annotations

import ctypes
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping

_MIB = 1 << 20
_NOT_AVAILABLE = (1 << 64) - 1
_MAX_PROCESSES = 256
# A process keeps its owner for this long. A new process on a card asks again at once.
_OWNERS_TTL_S = 60.0


@dataclass
class CardReading:
    """One reading. ``held_mb`` is by engine and card, ``free_mb`` and ``total_mb`` by card. ``unreadable`` lists the cards
    where the driver does not say what a process holds: nothing may be concluded there."""

    held_mb: dict[str, dict[int, int]]
    free_mb: dict[int, int]
    total_mb: dict[int, int]
    unreadable: frozenset[int] = frozenset()
    at: float = 0.0
    # Kept by the card rule: the engines that worked with the largest amount each stated (``None``: whole), and those the gateway unloaded, at some moment since the reading began.
    worked: dict[str, int | None] = field(default_factory=dict)
    emptied: set[str] = field(default_factory=set)


class _Process(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("used", ctypes.c_ulonglong), ("gpu_instance", ctypes.c_uint), ("compute_instance", ctypes.c_uint)]


class _Memory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class CardMemoryUnavailable(RuntimeError):
    """The driver's library is missing or refused the read."""


class _Driver:
    """The few read calls of the driver library. One lock: the calls are short, and a card may be asked from several threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._library: ctypes.CDLL | None = None

    def _call(self, name: str, *arguments: object) -> None:
        code = getattr(self._library, name)(*arguments)
        if code != 0:
            raise CardMemoryUnavailable(f"{name} answered {code}")

    def _open(self) -> None:
        if self._library is not None:
            return
        try:
            self._library = ctypes.CDLL("libnvidia-ml.so.1")
            self._call("nvmlInit_v2")
        except (OSError, AttributeError, CardMemoryUnavailable) as exc:
            self._library = None
            raise CardMemoryUnavailable("the driver library cannot be opened") from exc

    def read(self) -> tuple[dict[int, dict[int, int | None]], dict[int, tuple[int, int]]]:
        """``{card: {pid: MiB, or None when not said}}`` and then ``{card: (free MiB, total MiB)}``, in that order."""
        with self._lock:
            self._open()
            try:
                count = ctypes.c_uint()
                self._call("nvmlDeviceGetCount_v2", ctypes.byref(count))
                handles = []
                processes: dict[int, dict[int, int | None]] = {}
                for card in range(count.value):
                    handle = ctypes.c_void_p()
                    self._call("nvmlDeviceGetHandleByIndex_v2", card, ctypes.byref(handle))
                    handles.append(handle)
                    size = ctypes.c_uint(_MAX_PROCESSES)
                    rows = (_Process * _MAX_PROCESSES)()
                    self._call("nvmlDeviceGetComputeRunningProcesses_v3", handle, ctypes.byref(size), rows)
                    processes[card] = {row.pid: None if row.used == _NOT_AVAILABLE else row.used // _MIB for row in rows[:size.value]}
                memory = {}
                for card, handle in enumerate(handles):
                    seen = _Memory()
                    self._call("nvmlDeviceGetMemoryInfo", handle, ctypes.byref(seen))
                    memory[card] = (seen.free // _MIB, seen.total // _MIB)
                return processes, memory
            except (AttributeError, CardMemoryUnavailable) as exc:
                self._library = None  # a driver that was replaced is opened again on the next read
                raise CardMemoryUnavailable(str(exc)) from exc


class CardMemory:
    """Readings by engine. ``owners`` answers which processes belong to which service; it is slow, so its answer is kept
    until another process shows up on a card."""

    def __init__(self, owners: Callable[[], Mapping[str, set[int]]], *, driver: _Driver | None = None) -> None:
        self._owners = owners
        self._driver = driver or _Driver()
        self._known: tuple[frozenset[int], float, dict[int, str]] = (frozenset(), 0.0, {})

    def _owner_of(self, pids: frozenset[int]) -> dict[int, str]:
        seen, at, owner = self._known
        if not pids <= seen or time.monotonic() - at > _OWNERS_TTL_S:
            owner = {pid: service for service, owned in self._owners().items() for pid in owned}
            self._known = (pids, time.monotonic(), owner)
        return owner

    def read(self) -> CardReading:
        """Blocking (about 2 ms; about 150 ms when a new process is on a card). Raises ``CardMemoryUnavailable``."""
        at = time.monotonic()
        processes, memory = self._driver.read()
        pids = frozenset(pid for rows in processes.values() for pid in rows)
        if not pids <= self._known[0]:
            # Finding an owner takes long enough for memory to change: read again once the owners are known.
            self._owner_of(pids)
            processes, memory = self._driver.read()
        owner = self._owner_of(frozenset(pid for rows in processes.values() for pid in rows))
        held: dict[str, dict[int, int]] = {}
        for card, rows in processes.items():
            for pid, used in rows.items():
                if pid in owner and used is not None:
                    cards = held.setdefault(owner[pid], {})
                    cards[card] = cards.get(card, 0) + used
        return CardReading(
            held_mb=held, free_mb={card: row[0] for card, row in memory.items()},
            total_mb={card: row[1] for card, row in memory.items()},
            unreadable=frozenset(card for card, rows in processes.items() if None in rows.values()), at=at)
