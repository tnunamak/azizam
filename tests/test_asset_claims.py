"""A stored file is shared by everyone who holds the same bytes; the name and time one owner gave it are not."""

from __future__ import annotations

import pytest

from gateway import asset_claims


@pytest.mark.parametrize(("given", "name"), [
    ("My song.mp3", "My song"), ("/music/x/My song.tar.gz", "My song.tar"), ("C:\\music\\a.wav", "a"),
    (" \x00\n ", None), ("", None), (None, None), ("..", None), (".hidden", ".hidden"), ("n" * 300 + ".mp3", "n" * 120),
])
def test_a_given_name_has_no_folder_no_type_and_no_control_characters(given, name):
    assert asset_claims.given_name(given) == name


def test_each_owner_reads_only_their_own_name_and_time():
    sidecar: dict = {}
    asset_claims.record(sidecar, "user:a", at=10.9, name="Private name")
    asset_claims.record(sidecar, "user:b", at=20)
    asset_claims.record(sidecar, None, at=30, name="nobody")
    assert asset_claims.latest(sidecar, lambda key: key == "user:a") == (10.9, "Private name")
    assert asset_claims.latest(sidecar, lambda key: key == "user:b") == (20, None)
    assert asset_claims.latest(sidecar, lambda key: False) == (None, None)
    # One person's two keys: the later time, and the name from whichever has one.
    assert asset_claims.latest(sidecar, lambda key: True) == (20, "Private name")
    # Stored again without a name: the time moves and the name stays.
    asset_claims.record(sidecar, "user:a", at=40)
    sidecar["claims"] |= {"user:c": {"at": float("inf")}, "user:d": {"at": float("nan")}, "user:e": {"at": 10**400}, "user:f": {"at": True}}
    assert asset_claims.latest(sidecar, lambda key: key > "user:b") == (None, None)
    assert asset_claims.latest(sidecar, lambda key: key == "user:a") == (40, "Private name")
    asset_claims.keep_only(sidecar, {"user:b"})
    assert sidecar["claims"] == {"user:b": {"at": 20}}


@pytest.mark.parametrize("claims", [None, [], "x", {"user:a": None}, {"user:a": {"at": "1"}}, {"user:a": {"at": 1, "name": 5}}])
def test_a_damaged_sidecar_names_nothing(claims):
    assert asset_claims.latest({"claims": claims}, lambda key: True) == (None, None)
