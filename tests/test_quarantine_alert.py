"""A start that replaces a damaged database with an empty one tells the operator (gateway/quarantine_alert.py)."""
from __future__ import annotations

import asyncio

import pytest

from gateway import media_jobs, quarantine_alert
from tests.test_problem_reports import WEBHOOK, FakePoster, make


def damage(tmp_path):
    path = tmp_path / "media_jobs.db"
    path.write_bytes(b"not a sqlite database")
    media_jobs.init_db(path)  # the real start-up check moves the file aside
    folder, = tmp_path.glob("media_jobs.db.broken-*")
    return folder


def alert(tmp_path, reports, **kwargs):
    return asyncio.run(quarantine_alert.report([tmp_path, tmp_path], reports, **kwargs))


def test_a_replaced_database_reaches_the_operator_once(tmp_path):
    folder = damage(tmp_path)
    reports, poster = make(tmp_path)
    assert alert(tmp_path, reports) == 1
    sent, = poster.sent
    assert "media_jobs.db was damaged" in sent["body"]["summary"]
    assert folder.name in sent["body"]["summary"]  # says where the records are; the id is not scrubbed away
    assert alert(tmp_path, reports) == 0 and len(poster.sent) == 1


def test_each_damaged_file_is_its_own_message(tmp_path):
    damage(tmp_path)
    reports, poster = make(tmp_path)
    alert(tmp_path, reports)
    (tmp_path / "media_jobs.db.broken-1700000000-0123456789abcdef0123456789abcdef").mkdir()
    assert alert(tmp_path, reports) == 1
    assert len(poster.sent) == 2 and len(reports.list()) == 2


def test_an_undelivered_alert_is_tried_again_now_and_at_the_next_start(tmp_path):
    folder = damage(tmp_path)
    poster = FakePoster(fail=True)
    reports, _ = make(tmp_path, poster=poster)
    assert alert(tmp_path, reports, retry_after_s=(0, 0)) == 0
    assert len(poster.sent) == 3 and not (folder / quarantine_alert.MARKER).exists()
    poster.fail = False
    assert alert(tmp_path, reports, retry_after_s=(0,)) == 1
    assert len(poster.sent) == 4 and reports.list()[0]["count"] == 1  # one event, however often it was sent


def test_a_stop_during_the_first_send_leaves_the_alert_for_the_next_start(tmp_path):
    folder = damage(tmp_path)

    async def stopped(*_args, **_kwargs):
        raise asyncio.CancelledError
    reports, _ = make(tmp_path, poster=stopped)
    with pytest.raises(asyncio.CancelledError):
        alert(tmp_path, reports)
    assert not (folder / quarantine_alert.MARKER).exists()
    reports, poster = make(tmp_path)
    assert alert(tmp_path, reports) == 1 and len(poster.sent) == 1


def test_without_a_destination_nobody_was_told(tmp_path, capsys):
    folder = damage(tmp_path)
    reports, _ = make(tmp_path, destinations=())
    assert alert(tmp_path, reports, retry_after_s=()) == 0
    assert folder.name in capsys.readouterr().out and not (folder / quarantine_alert.MARKER).exists()
    assert len(reports.list()) == 1
    reports, poster = make(tmp_path)  # the owner added one, or restored the settings that name it
    assert alert(tmp_path, reports) == 1 and len(poster.sent) == 1


def test_a_dead_destination_does_not_repeat_the_message_to_the_working_one(tmp_path):
    damage(tmp_path)
    sent = []

    async def post(url, **_kwargs):
        sent.append(url)
        if "dead" in url:
            raise RuntimeError("down")
    reports, _ = make(tmp_path, poster=post, destinations=(
        {**WEBHOOK, "id": "dead", "url": "https://dead.example.com/t"}, WEBHOOK))
    assert alert(tmp_path, reports, retry_after_s=(0, 0)) == 1
    assert alert(tmp_path, reports, retry_after_s=(0, 0)) == 0
    assert len(sent) == 2


def test_one_folder_that_cannot_be_marked_does_not_stop_the_others(tmp_path, capsys):
    folder = damage(tmp_path)
    other = tmp_path / "a.db.broken-1700000000-0123456789abcdef0123456789abcdef"
    other.mkdir()
    (other / quarantine_alert.MARKER).symlink_to(tmp_path / "missing" / "file")  # looks unmarked; cannot be written
    reports, poster = make(tmp_path)
    assert alert(tmp_path, reports, retry_after_s=(0, 0)) == 2
    assert len(poster.sent) == 2  # each told once, not once per retry
    assert (folder / quarantine_alert.MARKER).exists() and other.name in capsys.readouterr().out
