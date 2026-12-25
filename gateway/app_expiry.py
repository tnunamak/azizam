"""Conservative expiry decisions over authorized, already-read asset facts.

No storage is opened, changed, or removed here.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

_DAY = 86_400
_LAST_TIME = 253402300800


def is_time(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < _LAST_TIME


@dataclass(frozen=True)
class Rule:
    days: int
    since: float
    unmarked: Literal["keep", "expire"] = "keep"  # files their app has said nothing about

    def __post_init__(self) -> None:
        if type(self.days) is not int or not 1 <= self.days <= 365 or not is_time(self.since)\
                or self.unmarked not in ("keep", "expire"):
            raise ValueError("invalid expiry rule")


def rules_from(settings: Mapping[str, Any]) -> dict[str, Rule]:
    """Read explicit per-app rules. Missing, malformed and conflicting settings give no rule."""
    if not isinstance(settings, Mapping):
        return {}
    library = settings.get("library")
    if "library.app_expiry" in settings:
        if isinstance(library, Mapping) and "app_expiry" in library:
            return {}
        raw = settings["library.app_expiry"]
    else:
        raw = library.get("app_expiry") if isinstance(library, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    rules = {}
    for app, entry in raw.items():
        if not isinstance(app, str) or not app or not isinstance(entry, Mapping):
            continue
        try:
            rules[app] = Rule(days=entry.get("days"), since=entry.get("since"), unmarked=entry.get("unmarked", "keep"))
        except ValueError:
            continue
    return rules


@dataclass(frozen=True)
class Facts:
    asset_id: str
    is_audio: bool | None = None
    is_creation: bool | None = None
    owners: frozenset[str] | None = None
    service_owners: frozenset[str] | None = None
    makers: frozenset[str] | None = None
    provenance_known: bool = False
    kept: bool | None = None
    thrown_away: frozenset[str] = frozenset()  # the owners that said "do not keep"
    shared: bool | None = None
    held: bool | None = None
    newest_store_time: float | None = None
    size: int | None = None


StayReason = Literal[
    "not_audio", "not_a_creation", "no_owner", "owner_without_rule",
    "person_made", "maker_unknown", "kept", "unmarked", "shared", "held",
    "age_unknown", "too_young", "grace",
]


@dataclass(frozen=True)
class Verdict:
    state: Literal["expires", "stays"]
    reason: StayReason | None = None
    expires_at: float | None = None


def _stay(reason: StayReason) -> Verdict:
    return Verdict("stays", reason=reason)


def decide(facts: Facts, rules: Mapping[str, Rule], now: float) -> Verdict:
    """Only affirmative, complete evidence can make an asset eligible. Times are epoch seconds."""
    if facts.is_audio is not True:
        return _stay("not_audio")
    if facts.is_creation is not True:
        return _stay("not_a_creation")
    if not isinstance(facts.owners, frozenset) or not facts.owners:
        return _stay("no_owner")
    if not isinstance(facts.service_owners, frozenset) or any(
        not isinstance(owner, str) or not owner.startswith("app:") or not owner[4:]
        or owner not in facts.service_owners or not isinstance(rules.get(owner[4:]), Rule)
        for owner in facts.owners
    ):
        return _stay("owner_without_rule")
    if facts.makers:
        return _stay("person_made")
    if facts.provenance_known is not True or not isinstance(facts.makers, frozenset):
        return _stay("maker_unknown")
    if facts.kept is not False:
        return _stay("kept")
    if any(rules[owner[4:]].unmarked != "expire" and owner not in (facts.thrown_away or ()) for owner in facts.owners):
        return _stay("unmarked")
    if facts.shared is not False:
        return _stay("shared")
    if facts.held is not False:
        return _stay("held")
    if not is_time(now) or not is_time(facts.newest_store_time) or facts.newest_store_time > now:
        return _stay("age_unknown")

    applicable = [rules[owner[4:]] for owner in facts.owners]
    by_age = facts.newest_store_time + max(rule.days for rule in applicable) * _DAY
    by_grace = max(rule.since for rule in applicable) + _DAY
    if not is_time(by_age) or not is_time(by_grace):
        return _stay("age_unknown")
    if now < by_age:
        return _stay("too_young")
    if now < by_grace:
        return _stay("grace")
    return Verdict("expires", expires_at=max(by_age, by_grace))


def dry_run(facts: Iterable[Facts], rules: Mapping[str, Rule], now: float) -> dict[str, Any]:
    """Summarize the given authorized facts without opening a store.

    A jointly owned item is counted once per owning app, once in the global list.
    Unknown sizes give null byte totals, not misleading zeroes.
    """
    apps: dict[str, dict[str, Any]] = {}
    expires = []
    reasons: dict[str, int] = {}
    seen = set()
    for fact in facts:
        if not fact.asset_id or fact.asset_id in seen:
            raise ValueError("each asset must have one unique facts row")
        seen.add(fact.asset_id)
        verdict = decide(fact, rules, now)
        if verdict.state == "expires":
            expires.append(fact.asset_id)
        else:
            reasons[verdict.reason] = reasons.get(verdict.reason, 0) + 1
        if fact.is_audio is not True:
            continue
        size = fact.size if type(fact.size) is int and fact.size >= 0 else None
        app_ids = {owner[4:] for owner in fact.owners or () if isinstance(owner, str)
                   and owner.startswith("app:") and owner[4:]}
        for app in app_ids:
            row = apps.setdefault(app, {"songs": 0, "bytes": 0, "would_go": 0,
                                        "would_go_bytes": 0, "stays": {}})
            row["songs"] += 1
            row["bytes"] = None if row["bytes"] is None or size is None else row["bytes"] + size
            if verdict.state == "expires":
                row["would_go"] += 1
                row["would_go_bytes"] = (None if row["would_go_bytes"] is None or size is None
                                          else row["would_go_bytes"] + size)
            else:
                row["stays"][verdict.reason] = row["stays"].get(verdict.reason, 0) + 1
    return {"apps": apps, "would_go": sorted(expires), "stays": reasons}
