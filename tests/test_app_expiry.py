"""Expiry decisions use invented facts and never open a Library."""
from dataclasses import replace

import pytest

from gateway import app_expiry as expiry, asset_claims

DAY = 86400
NOW = DAY * 30
RULES = {"a": expiry.Rule(7, DAY), "b": expiry.Rule(14, DAY)}
BOTH = frozenset({"app:a", "app:b"})
READY = expiry.Facts(
    asset_id="fictional-a", is_audio=True, is_creation=True,
    owners=frozenset({"app:a"}), service_owners=frozenset({"app:a"}),
    makers=frozenset(), provenance_known=True, kept=False, thrown_away=BOTH, shared=False, held=False,
    newest_store_time=DAY, size=100,
)


@pytest.mark.parametrize(("change", "reason"), [
    ({"is_audio": False}, "not_audio"),
    ({"is_creation": False}, "not_a_creation"),
    ({"owners": frozenset()}, "no_owner"),
    ({"service_owners": frozenset()}, "owner_without_rule"),
    ({"makers": frozenset({"fictional-person"})}, "person_made"),
    ({"provenance_known": False}, "maker_unknown"),
    ({"kept": True}, "kept"),
    ({"thrown_away": frozenset()}, "unmarked"),
    ({"shared": True}, "shared"),
    ({"held": True}, "held"),
    ({"newest_store_time": None}, "age_unknown"),
    ({"newest_store_time": NOW - DAY}, "too_young"),
])
def test_each_protection(change, reason):
    assert expiry.decide(replace(READY, **change), RULES, NOW) == expiry.Verdict("stays", reason)
    assert expiry.decide(READY, RULES, NOW).state == "expires"


@pytest.mark.parametrize(("change", "reason"), [
    ({"is_audio": None}, "not_audio"),
    ({"is_creation": None}, "not_a_creation"),
    ({"owners": None}, "no_owner"),
    ({"service_owners": None}, "owner_without_rule"),
    ({"makers": None}, "maker_unknown"),
    ({"kept": None}, "kept"),
    ({"thrown_away": None}, "unmarked"),
    ({"shared": None}, "shared"),
    ({"held": None}, "held"),
    ({"newest_store_time": float("nan")}, "age_unknown"),
    ({"newest_store_time": NOW + 1}, "age_unknown"),
])
def test_unknown_stays(change, reason):
    assert expiry.decide(replace(READY, **change), RULES, NOW).reason == reason


def test_grace_and_exact_boundary():
    late = {"a": expiry.Rule(7, NOW - DAY + 1)}
    assert expiry.decide(READY, late, NOW).reason == "grace"
    assert expiry.decide(READY, late, NOW + 1) == expiry.Verdict("expires", expires_at=NOW + 1)


def test_longest_period_and_all_owners_must_have_rule():
    both = replace(READY, owners=frozenset({"app:a", "app:b"}),
                   service_owners=frozenset({"app:a", "app:b"}))
    assert expiry.decide(both, RULES, DAY * 10).reason == "too_young"
    assert expiry.decide(both, RULES, DAY * 15).expires_at == DAY * 15
    assert expiry.decide(both, {"a": RULES["a"]}, NOW).reason == "owner_without_rule"
    assert expiry.decide(replace(both, owners=frozenset({"app:a", "user:x"})), RULES, NOW).reason == "owner_without_rule"


@pytest.mark.parametrize("bad", [
    {"days": 0, "since": DAY}, {"days": 366, "since": DAY},
    {"days": True, "since": DAY}, {"days": 7.0, "since": DAY},
    {"days": 7, "since": "today"}, {"days": 7, "since": float("inf")},
    {"days": 7}, None,
    {"days": 7, "since": DAY, "unmarked": "go"}, {"days": 7, "since": DAY, "unmarked": None},
])
def test_bad_rule_is_off(bad):
    assert expiry.rules_from({"library.app_expiry": {"a": bad, "b": {"days": 14, "since": DAY}}}) == {"b": RULES["b"]}
    assert expiry.decide(READY, expiry.rules_from({}), NOW).reason == "owner_without_rule"


def test_an_unmarked_file_goes_only_if_each_silent_app_was_set_so():
    silent = replace(READY, thrown_away=frozenset())
    both = replace(silent, owners=BOTH, service_owners=BOTH)
    a, b = (expiry.Rule(7, DAY, "expire"), expiry.Rule(7, DAY))
    assert expiry.decide(silent, {"a": b}, NOW).reason == "unmarked"
    assert expiry.decide(silent, {"a": a}, NOW).state == "expires"
    assert expiry.decide(replace(silent, kept=True), {"a": a}, NOW).reason == "kept"
    assert expiry.decide(both, {"a": a, "b": b}, NOW).reason == "unmarked"
    assert expiry.decide(replace(both, thrown_away=frozenset({"app:a"})), {"a": a, "b": b}, NOW).reason == "unmarked"
    assert expiry.decide(replace(both, thrown_away=frozenset({"app:b"})), {"a": a, "b": b}, NOW).state == "expires"
    assert expiry.rules_from({"library.app_expiry": {"a": {"days": 7, "since": DAY, "unmarked": "expire"}}}) == {"a": a}


def test_settings_shapes_are_explicit_and_ambiguity_is_off():
    assert expiry.rules_from({"library": {"app_expiry": {"a": {"days": 7, "since": DAY}}}}) == {"a": RULES["a"]}
    assert expiry.rules_from({"library.app_expiry": {}, "library": {"app_expiry": {}}}) == {}


def test_dry_run_only_reports_the_given_fictional_rows():
    report = expiry.dry_run([READY, replace(READY, asset_id="fictional-b", kept=True, size=50),
                             replace(READY, asset_id="fictional-c", held=None, size=25)], RULES, NOW)
    assert report == {"apps": {"a": {"songs": 3, "bytes": 175, "would_go": 1,
                                     "would_go_bytes": 100, "stays": {"kept": 1, "held": 1}}},
                      "would_go": ["fictional-a"], "stays": {"kept": 1, "held": 1}}
    assert expiry.dry_run([replace(READY, size=None)], RULES, NOW)["apps"]["a"]["bytes"] is None
    with pytest.raises(ValueError):
        expiry.dry_run([READY, READY], RULES, NOW)


def test_keep_survives_restore_and_requires_explicit_clear():
    metadata = {"owner_key_hashes": ["app:a", "app:b"]}
    assert asset_claims.set_keep(metadata, "app:a", True)
    assert asset_claims.latest(metadata, lambda _: True) == (None, None)
    asset_claims.record(metadata, "app:a", at=DAY, name="Fictional")
    asset_claims.record(metadata, "app:a", at=DAY * 2)
    assert asset_claims.latest(metadata, lambda _: True) == (DAY * 2, "Fictional")
    assert asset_claims.kept(metadata)
    assert not asset_claims.set_keep(metadata, "app:other", False)
    assert asset_claims.set_keep(metadata, "app:b", True)
    assert asset_claims.set_keep(metadata, "app:a", False)
    assert asset_claims.kept(metadata)
    assert asset_claims.set_keep(metadata, "app:b", False)
    assert not asset_claims.kept(metadata)
    assert asset_claims.thrown_away(metadata) == BOTH
    assert asset_claims.thrown_away({"claims": {"app:a": {"at": 1}, "app:b": {"at": 1, "keep": 0}}}) == frozenset()


@pytest.mark.parametrize("mark", [True, None, 0, "false", [], {}])
def test_damaged_time_does_not_erase_keep(mark):
    metadata = {"claims": {"app:a": {"at": "unreadable", "keep": mark}}}
    assert asset_claims.kept(metadata)
    assert asset_claims.latest(metadata, lambda _: True) == (None, None)
    asset_claims.record(metadata, "app:b", at=1)
    assert asset_claims.kept(metadata)
    asset_claims.record(metadata, "app:a", at=2)
    assert asset_claims.kept(metadata)
    asset_claims.keep_only(metadata, ["app:a"])
    assert asset_claims.kept(metadata)
    with pytest.raises(ValueError):
        asset_claims.set_keep(metadata, "app:a", 0)
    assert asset_claims.kept(metadata)
