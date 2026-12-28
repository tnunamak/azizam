"""What the service records say about graphics cards (gateway/card_plan.py), and who holds memory there (gateway/card_memory.py)."""

from __future__ import annotations

import pytest

from gateway import card_plan
from gateway.card_memory import CardMemory
from gateway.engine_protocol import description, reviewed


def record(port: int, *, cards=(0,), **more):
    return {"enabled": True, "base_url": f"http://127.0.0.1:{port}", "resources": {"gpu": {"devices": list(cards)}, **more.pop("resources", {})}, **more}


def test_an_engine_is_what_its_record_states() -> None:
    plan = card_plan.build({"voice": record(
        9301, resources={"vram_gb_estimate": 2.5}, residency={"unload": {"op": "free"}},
        protocol_operations={"free": {"path": "/unload"}})})
    engine = plan.engines["voice"]
    assert (engine.cards, engine.need_mb, engine.can_unload, engine.work_paths) == (frozenset({0}), 2560, True, None)
    assert "/unload" in engine.freeing_paths
    assert plan.by_address == {"127.0.0.1:9301": "voice"}
    assert plan.uncovered == {}


def test_a_pool_states_its_cards_and_its_claim() -> None:
    plan = card_plan.build({"mesh": {"base_url": "http://127.0.0.1:9302", "resource_capacity": {"devices": [0], "max_claim_bytes": 10 * 1024**3}}})
    assert (plan.engines["mesh"].cards, plan.engines["mesh"].need_mb) == (frozenset({0}), 10240)


def test_a_record_states_what_one_kind_of_job_takes() -> None:
    plan = card_plan.build({
        "studio": record(9301, resources={"vram_gb_estimate": 14, "job_vram_gb": {"song": 7, "film": 15, "odd": "8", "none": 0}}),
        "unsaid": record(9302, resources={"job_vram_gb": {"song": 7}}), "wrong": record(9303, resources={"vram_gb_estimate": 1, "job_vram_gb": [7]})})
    studio = plan.engines["studio"]
    assert studio.job_mb == {"song": 7168, "film": 15360}
    assert studio.need_mb == 15360  # never less than one of its jobs
    assert plan.engines["unsaid"].need_mb is None
    assert plan.engines["wrong"].job_mb == {}


@pytest.mark.parametrize("amount", [None, 0, -1, True, "8", float("nan")])
def test_an_amount_that_is_not_stated_is_unknown_and_never_guessed(amount) -> None:
    plan = card_plan.build({"voice": record(9301, resources={"vram_gb_estimate": amount})})
    assert plan.engines["voice"].need_mb is None
    assert plan.uncovered == {"voice": card_plan.NO_AMOUNT}


def test_what_cannot_be_covered_is_named_with_the_reason() -> None:
    plan = card_plan.build({
        "nowhere": {"base_url": "http://127.0.0.1:9303"},
        "wide": record(9304, cards=(0, 1), resources={"vram_gb_estimate": 8}),
        "past": record(9305, resources={"vram_gb_estimate": 8}),
        "off": {**record(9306), "enabled": False},
    }, direct=lambda service_id, _record: service_id == "past")
    assert plan.uncovered == {"nowhere": card_plan.NO_CARD, "wide": card_plan.SEVERAL_CARDS, "past": card_plan.DIRECT}
    assert "off" not in plan.engines


def test_records_that_share_an_address_are_one_engine() -> None:
    plan = card_plan.build({"b": record(9301, resources={"vram_gb_estimate": 2}), "a": record(9301, resources={"vram_gb_estimate": 4}),
                            "c": record(9302)})
    assert set(plan.engines) == {"a", "c"}
    assert plan.engines["a"].need_mb == 4096
    assert plan.by_service == {"a": "a", "b": "a", "c": "c"}


def test_an_engine_with_its_own_queue_says_so_in_its_protocol_file() -> None:
    plan = card_plan.build({"pictures": record(9301, capabilities=["images"])}, releasable={"pictures"})
    engine = plan.engines["pictures"]
    assert engine.work_paths == {"/prompt", "/api/prompt"}
    assert engine.own_queue and engine.can_unload
    assert reviewed.card_use({"protocol": "node-graph"})["queue"]["lists"] == ["queue_running", "queue_pending"]
    assert reviewed.card_use({"capabilities": ["tts"]}) == {}


def test_a_change_of_card_use_strands_no_queued_job() -> None:
    text = (description.REGISTRY_DIR / "node-graph.yml").read_text(encoding="utf-8")
    before = description.parse_description_text(text, source="a.yml")
    after = description.parse_description_text(text.replace("[/prompt, /api/prompt]", "[/prompt]"), source="b.yml")
    assert before.card_use != after.card_use
    assert before.revision == after.revision


class Driver:
    def __init__(self, *readings) -> None:
        self.readings = list(readings)

    def read(self):
        return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]


def test_memory_is_added_up_by_engine_and_a_stranger_is_nobodys() -> None:
    memory = CardMemory(lambda: {"voice": {11, 12}}, driver=Driver(({0: {11: 300, 12: 40, 99: 264}}, {0: (20000, 24576)})))
    reading = memory.read()
    assert (reading.held_mb, reading.free_mb, reading.unreadable) == ({"voice": {0: 340}}, {0: 20000}, frozenset())


def test_a_new_process_asks_for_the_owners_again_and_then_reads_again() -> None:
    owners = iter([{"voice": {11}}, {"voice": {11}, "mesh": {21}}])
    asked = []
    memory = CardMemory(lambda: asked.append(1) or next(owners), driver=Driver(
        ({0: {11: 300}}, {0: (20000, 24576)}), ({0: {11: 300}}, {0: (20000, 24576)}),
        ({0: {11: 300, 21: 100}}, {0: (19900, 24576)}), ({0: {11: 300, 21: 9000}}, {0: (11000, 24576)})))
    memory.read()
    reading = memory.read()
    assert (reading.held_mb["mesh"], reading.free_mb[0], len(asked)) == ({0: 9000}, 11000, 2)


def test_a_card_whose_driver_does_not_say_what_a_process_holds_is_unreadable() -> None:
    memory = CardMemory(dict, driver=Driver(({0: {11: None}}, {0: (20000, 24576)})))
    assert memory.read().unreadable == {0}
