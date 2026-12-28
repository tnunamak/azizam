"""What the service records say about graphics cards, as the plan of ``card_rules``.

Everything here is data on a record, or on the protocol description it speaks. A service that does not say enough is
listed in ``Plan.uncovered`` with the reason, so that the owner sees what the rule cannot vouch for.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping
from typing import Any

from gateway import idle_release
from gateway.card_rules import Engine, Plan
from gateway.engine_contract_view import connection_config, residency_config
from gateway.engine_egress import destination_prefixes
from gateway.engine_protocol import reviewed
from gateway.remote_engine import remote_enabled

_MIB = 1 << 20

NO_CARD = "states no graphics card"
NO_AMOUNT = "states no memory amount"
SEVERAL_CARDS = "states one amount for several cards"
DIRECT = "the model router calls it without the gateway"


def _declared(record: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    config = record.get("config")
    for scope in (record, config if isinstance(config, Mapping) else {}):
        if isinstance(scope.get(name), Mapping):
            return scope[name]
    return {}


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def cards_of(record: Mapping[str, Any]) -> frozenset[int]:
    """The cards the record names: for the engine itself, or for the pool its jobs run in."""
    listed = _declared(record, "resource_capacity").get("devices")
    pool = {card for card in listed if type(card) is int and card >= 0} if isinstance(listed, list) else set()
    return idle_release.declared_devices(record) | pool


def need_of(record: Mapping[str, Any]) -> int | None:
    """MiB the engine holds at its most, as the record states it. ``None`` when it states nothing: it is never guessed."""
    gigabytes = _positive(_declared(record, "resources").get("vram_gb_estimate"))
    if gigabytes is not None:
        return math.ceil(gigabytes * 1024)
    claim = _positive(_declared(record, "resource_capacity").get("max_claim_bytes"))
    return math.ceil(claim / _MIB) if claim is not None else None


def job_needs_of(record: Mapping[str, Any]) -> dict[str, int]:
    """MiB one kind of job takes, by its workflow, where the record states it. A value that is no amount states nothing."""
    stated = _declared(record, "resources").get("job_vram_gb")
    amounts = {kind: _positive(value) for kind, value in stated.items()} if isinstance(stated, Mapping) else {}
    return {kind: math.ceil(gigabytes * 1024) for kind, gigabytes in amounts.items() if isinstance(kind, str) and gigabytes is not None}


def _freeing_paths(record: Mapping[str, Any], prefixes: Collection[str]) -> frozenset[str]:
    """The paths of the operations that only give memory back: they are never work."""
    residency, operations = residency_config(record), _declared(record, "protocol_operations")
    found = set()
    for step in ("unload", "sleep"):
        named = residency.get(step)
        operation = operations.get(named.get("op")) if isinstance(named, Mapping) else None
        path = operation.get("path") if isinstance(operation, Mapping) else None
        if isinstance(path, str) and path.startswith("/"):
            found.update(prefix + path for prefix in (*prefixes, ""))
    return frozenset(found)


def build(services: Mapping[str, Any], *, releasable: Collection[str] = (),
          direct: Callable[[str, Mapping[str, Any]], bool] = lambda _id, _record: False) -> Plan:
    """The plan of these services. ``releasable`` names services the gateway can empty without a declared operation;
    ``direct`` says whether the model router calls a service on its own, past the gateway."""
    parts: dict[str, dict[str, Any]] = {}
    uncovered: dict[str, str] = {}
    for service_id, record in services.items():
        if not isinstance(record, Mapping) or record.get("enabled") is False or remote_enabled(connection_config(record)):
            continue
        reached = destination_prefixes(record)
        if not reached:
            continue
        cards = cards_of(record)
        if not cards:
            uncovered[service_id] = NO_CARD
            continue
        use = reviewed.card_use(record)
        prefixes = set().union(*reached.values())
        unload = residency_config(record).get("unload")
        parts[service_id] = {
            "cards": cards, "need": need_of(record), "jobs": job_needs_of(record), "addresses": set(reached),
            "work": frozenset(prefix + path for prefix in (*prefixes, "") for path in use["work_paths"]) if use else None,
            "own_queue": bool(use and use.get("queue")), "freeing": _freeing_paths(record, prefixes),
            "unload": service_id in releasable or (isinstance(unload, Mapping) and bool(unload.get("op"))),
        }
        if direct(service_id, record):
            uncovered[service_id] = DIRECT

    engines: dict[str, Engine] = {}
    by_address: dict[str, str] = {}
    by_service: dict[str, str] = {}
    for group in _sharing_an_address(parts):
        rows = [parts[service_id] for service_id in group]
        engine_id = group[0]
        needs = [row["need"] for row in rows if row["need"] is not None]
        jobs: dict[str, int] = {}
        for kind, amount in ((kind, amount) for row in rows for kind, amount in row["jobs"].items()):
            jobs[kind] = max(amount, jobs.get(kind, 0))
        if needs:
            needs.extend(jobs.values())  # the whole amount is never less than one kind of job
        cards = frozenset().union(*(row["cards"] for row in rows))
        works = [row["work"] for row in rows]
        engine = Engine(
            id=engine_id, cards=cards, need_mb=max(needs) if needs else None,
            addresses=frozenset().union(*(row["addresses"] for row in rows)),
            work_paths=None if None in works else frozenset().union(*works),
            freeing_paths=frozenset().union(*(row["freeing"] for row in rows)),
            own_queue=any(row["own_queue"] for row in rows), can_unload=any(row["unload"] for row in rows),
            services=tuple(group), job_mb=jobs,
        )
        engines[engine_id] = engine
        by_address.update(dict.fromkeys(engine.addresses, engine_id))
        by_service.update(dict.fromkeys(group, engine_id))
        if engine_id not in uncovered and (engine.need_mb is None or len(cards) > 1):
            uncovered[engine_id] = NO_AMOUNT if engine.need_mb is None else SEVERAL_CARDS
    return Plan(engines=engines, by_address=by_address, by_service=by_service, uncovered=uncovered)


def _sharing_an_address(parts: Mapping[str, Mapping[str, Any]]) -> list[list[str]]:
    """The services in groups that are one engine, because they share an address. Each group is sorted."""
    groups: list[tuple[set[str], set[str]]] = []
    for service_id, row in parts.items():
        members, addresses = {service_id}, set(row["addresses"])
        apart = []
        for group in groups:
            if group[1] & addresses:
                members |= group[0]
                addresses |= group[1]
            else:
                apart.append(group)
        groups = [*apart, (members, addresses)]
    return sorted(sorted(members) for members, _addresses in groups)
