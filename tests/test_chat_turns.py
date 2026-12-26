"""The counted turn at one engine address: who runs, who waits, and that each place comes back exactly once."""
from __future__ import annotations

import asyncio
import itertools

import pytest

from gateway import service_registry
from gateway.chat_turns import ChatTurns, chats_at_once


async def _settle() -> None:
    for _ in range(4):
        await asyncio.sleep(0)


class _Line:
    """Chats at one engine. ``order`` is who got a turn; two that got it in one step can start in either order."""

    def __init__(self) -> None:
        self.turns, self.order, self.running, self.chats = ChatTurns(), [], [], []

    def arrive(self, service: str, limit: int, adapter: str | None = None) -> None:
        number, done = len(self.chats), asyncio.Event()

        async def chat() -> None:
            await self.turns.acquire(service, limit, adapter)
            self.order.append(number)
            self.running.append(number)
            try:
                await done.wait()
            finally:
                self.running.remove(number)
                self.turns.release(service)

        self.chats.append((asyncio.create_task(chat()), done, service, adapter))

    def waiting(self) -> list[int]:
        return [n for n, (task, *_) in enumerate(self.chats) if n not in self.order and not task.done() and not task.cancelling()]

    def finish_oldest(self) -> None:
        if self.running:
            self.chats[self.running[0]][1].set()

    def cancel_first_waiter(self) -> None:
        if self.waiting():
            self.chats[self.waiting()[0]][0].cancel()


STEPS = {
    "plain chat, one at a time": lambda line: line.arrive("one", 1),
    "plain chat, two at once": lambda line: line.arrive("two", 2),
    "the number was lowered": lambda line: line.arrive("two", 1),
    "adapter chat, two at once": lambda line: line.arrive("two", 2, "x:1"),
    "a chat ends": _Line.finish_oldest,
    "a waiting chat leaves": _Line.cancel_first_waiter,
}


def test_every_short_sequence_keeps_the_rules() -> None:
    """Each sequence of four steps, with and without the last two steps in one turn of the loop."""

    async def walk(steps: tuple[str, ...], together: bool) -> None:
        # ``limits`` holds the newest number, ``allowed`` the highest one since the loop last ran.
        line, limits, allowed = _Line(), {}, 1
        for at, step in enumerate(steps):
            before = list(line.running)
            STEPS[step](line)
            if not (together and at == len(steps) - 1):
                allowed = limits.get("two", 1)
            if step in ("plain chat, two at once", "adapter chat, two at once"):
                limits["two"] = 2
            elif step == "the number was lowered":
                limits["two"] = 1
            allowed = max(allowed, limits.get("two", 1))
            if together and at == len(steps) - 2:
                continue
            await _settle()
            services = {line.chats[n][2] for n in line.running}
            limit = 1 if "one" in services else limits.get("two", 1)
            if set(line.running) - set(before):
                assert len(line.running) <= (1 if "one" in services else allowed), steps
            assert len({line.chats[n][3] for n in line.running}) <= 1, steps
            if line.waiting():
                assert line.running, f"{steps}: a chat waits at an engine that does nothing"
                assert max(line.order) < line.waiting()[0], f"{steps}: a later chat went first"
                first = line.chats[line.waiting()[0]]
                assert (len(line.running) >= min(limit, limits.get(first[2], 1))
                        or first[3] != line.chats[line.running[0]][3]), f"{steps}: a chat waits beside a free place"
        while line.running:
            line.finish_oldest()
            await _settle()
        assert all(task.done() for task, *_ in line.chats), steps
        assert not (line.turns._running or line.turns._waiting or line.turns._limits), steps
        await asyncio.gather(*(task for task, *_ in line.chats), return_exceptions=True)

    async def walk_all() -> None:
        for steps in itertools.product(STEPS, repeat=4):
            for together in (False, True):
                await walk(steps, together)

    asyncio.run(walk_all())


def test_a_turn_that_comes_together_with_the_cancel_goes_to_the_next_chat() -> None:
    async def run() -> None:
        turns = ChatTurns()
        await turns.acquire()
        second, third = asyncio.create_task(turns.acquire()), asyncio.create_task(turns.acquire())
        await _settle()
        turns.release()  # the turn is the second chat's now
        second.cancel()
        await _settle()
        assert second.cancelled() and third.done() and turns.locked()
        turns.release()
        assert not turns.locked()

    asyncio.run(run())


def test_a_raised_number_counts_from_the_next_chat_on() -> None:
    async def run() -> None:
        line = _Line()
        line.arrive("two", 1)
        line.arrive("two", 1)
        await _settle()
        assert line.running == [0]
        line.arrive("two", 3)
        await _settle()
        assert sorted(line.running) == [0, 1, 2]
        for _ in range(3):
            line.finish_oldest()
            await _settle()

    asyncio.run(run())


@pytest.mark.parametrize("record, number", [
    (None, 1), ({}, 1), ({"config": {}}, 1), ({"config": {"concurrency_limit": None}}, 1),
    ({"config": {"concurrency_limit": 2}}, 2), ({"config": {"concurrency_limit": 64}}, 64),
    ({"config": {"concurrency_limit": 65}}, 1), ({"config": {"concurrency_limit": True}}, 1),
])
def test_the_number_on_a_record(record, number) -> None:
    assert chats_at_once(record) == number


@pytest.mark.parametrize("value", [0, -1, 65, 1.5, "2", "sk-pasted-in-the-wrong-slot", True, [2]])
def test_a_record_with_another_value_is_refused_without_repeating_it(value) -> None:
    raw = {"host": "h.test", "port": 80, "protocol": "openai-compatible", "capabilities": ["chat"], "concurrency_limit": value}
    with pytest.raises(ValueError, match="concurrency_limit that is not a whole number from 1 to 64") as refused:
        service_registry.service_from_backend_config("local", raw, source="ui")
    assert "sk-pasted" not in str(refused.value)


def test_a_paid_provider_keeps_its_own_reading_of_the_number() -> None:
    service_registry.validate_service_numbers("paid", {"provider_type": "paid-remote", "concurrency_limit": 200})


def test_a_left_out_record_does_not_show_the_wrong_value() -> None:
    from gateway import projection_types

    record = {"id": "local", "kind": "engine", "config": {"host": "h.test", "port": 80, "concurrency_limit": "sk-pasted-in-the-wrong-slot"}}
    view = projection_types.excluded_view("services", "local", "refused", record)
    assert view["failed_fields"] == ["concurrency_limit"] and "sk-pasted" not in str(view)
    assert view["record"]["config"]["port"] == 80
