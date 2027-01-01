"""A stand-in for two graphics cards of 24000 MiB, the engines on them, and the card rule over both (gateway/card_rules.py)."""

from __future__ import annotations

import asyncio
import contextlib

from gateway import engine_egress
from gateway.card_memory import CardReading
from gateway.card_rules import CardRules, Engine, Plan

PICTURES = Engine("pictures", frozenset({0}), 20000, frozenset({"127.0.0.1:9201"}), frozenset({"/prompt"}), own_queue=True, can_unload=True,
                  services=("pictures",))
DECISIONS = Engine("decisions", frozenset({0}), 6000, frozenset({"127.0.0.1:9202"}), freeing_paths=frozenset({"/unload"}), can_unload=True,
                   services=("decisions",))
SPEECH = Engine("speech", frozenset({0}), 700, frozenset({"127.0.0.1:9203"}), can_unload=True, services=("speech",))
MESH = Engine("mesh", frozenset({0}), 10000, frozenset({"127.0.0.1:9204"}), services=("mesh",))
UNSAID = Engine("unsaid", frozenset({0}), None, frozenset({"127.0.0.1:9205"}), services=("unsaid",))
CHAT = Engine("chat", frozenset({1}), 20000, frozenset({"127.0.0.1:9206"}), services=("chat",))


def plan_of(*engines: Engine) -> Plan:
    return Plan({engine.id: engine for engine in engines},
                {address: engine.id for engine in engines for address in engine.addresses},
                {service: engine.id for engine in engines for service in engine.services})


class Cards:
    """Two cards of 24000 MiB, and the rule over them."""

    def __init__(self, *engines: Engine, enabled: bool = True, wait_s: float = 5.0) -> None:
        self.held: dict[str, dict[int, int]] = {}
        self.outside = 0
        self.queue: list[str] = []
        self.asked: list[str] = []
        self.keeps: set[str] = set()
        self.readable = True
        self.enabled = enabled
        self.only: list[str] | None = None
        self.kept: list[dict] = []
        self.rules = CardRules(read=self.read, release=self.release, queue_is_empty=self.queue_is_empty, record=self.kept.append,
                               enabled=lambda: self.enabled, only=lambda: self.only, wait_s=lambda: wait_s)
        self.rules.install(plan_of(*engines))

    def read(self) -> CardReading:
        if not self.readable:
            raise RuntimeError("no driver")
        used = {card: sum(cards.get(card, 0) for cards in self.held.values()) for card in (0, 1)}
        used[0] += self.outside
        return CardReading({engine: dict(cards) for engine, cards in self.held.items()},
                           {card: 24000 - amount for card, amount in used.items()}, {0: 24000, 1: 24000})

    async def release(self, engine_id: str) -> bool:
        self.asked.append(engine_id)
        await asyncio.sleep(0)
        if engine_id in self.keeps:
            return False
        self.held.pop(engine_id, None)
        return True

    async def queue_is_empty(self, _engine_id: str) -> bool:
        return not self.queue

    def outcomes(self) -> list[tuple[str, str]]:
        return [(row["engine"], row["outcome"]) for row in self.rules.take_record()["decisions"]]


def run(coroutine):
    return asyncio.run(asyncio.wait_for(coroutine, 20))


async def settled(rules: CardRules, waiting: int) -> None:
    """Until that many requests wait."""
    while len(rules.state()["waiting"]) != waiting:
        await asyncio.sleep(0.001)


@contextlib.contextmanager
def through_egress(cards: Cards):
    """Every request of the gateway's client passes these cards, as it does in the gateway."""
    services = {name: {"enabled": True, "base_url": f"http://{address}"}
                for name, engine in cards.rules.plan.engines.items() for address in engine.addresses}
    engine_egress.install(engine_egress.project(services))
    before = engine_egress._cards
    engine_egress.use_card_rules(cards.rules)
    try:
        yield
    finally:
        engine_egress.use_card_rules(before)
