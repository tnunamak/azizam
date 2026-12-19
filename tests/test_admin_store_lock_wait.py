"""A busy household database makes a request wait a moment; it does not fail it.

A person asking for a video got "the job could not be created" (HTTP 500) when the gateway was busy, and a request
could go missing from History. The retention checks opened the household database with a 0.25 s lock wait. These
tests hold the database's write lock for about a second from another connection and release it: the work waits
and then succeeds.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager

import pytest

from gateway import prompt_memory, request_history, request_history_capture, retention
from gateway.request_history_capture import IDENTITY_STATE_KEY, RequestHistoryMiddleware
from tests.test_review_retention_s5a_probes import _identity, _kept, member_db  # noqa: F401 - fixture

HOLD_SECONDS = 1.0


@contextmanager
def _admin_write_lock_held(db, seconds: float = HOLD_SECONDS):
    """Hold the household database's write lock from another connection, release it after ``seconds``."""
    locked = threading.Event()

    def hold() -> None:
        conn = sqlite3.connect(str(db), isolation_level=None, timeout=5)
        try:
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(seconds)
            conn.execute("COMMIT")
        finally:
            conn.close()

    thread = threading.Thread(target=hold)
    thread.start()
    assert locked.wait(5)
    try:
        yield
    finally:
        thread.join(10)


def test_a_media_job_payload_check_waits_for_a_busy_household_database(member_db):
    """``_spool_media_job_payload`` opens ``retention_guard`` for the person. It must wait for the lock and succeed."""
    db, _media, person = member_db
    with _admin_write_lock_held(db):
        with prompt_memory.retention_guard(db, person) as policy:
            assert "never_keep" in policy


def test_a_history_row_is_kept_when_the_household_database_is_busy_for_a_moment(member_db):
    db, media, person = member_db
    owner = RequestHistoryMiddleware(None, admin_path=lambda: db, media_path=lambda: media)
    identity = _identity(person)
    capture = request_history_capture._Capture(owner, state={IDENTITY_STATE_KEY: identity}, headers={},
                                               header_forget=False, limit=1 << 20, route="/v1/responses",
                                               media_path=media)
    now = int(time.time())
    decision = owner.decide(identity.identity, forget=False, now=now)
    assert decision.keep, decision
    record = {"record_id": request_history.new_record_id(), "request_id": None, "person_id": person,
              "app_id": "app_probe", "origin_kind": "app_key", "origin_id": "cred_probe", "created_at": now,
              "parts": {"accepted": {"headers": {}, "body": {"model": "m"}}}, "omissions": [], "policy_version": 1,
              "summary": {"route": "/v1/responses", "model": "m", "status": 200, "latency_ms": 1}}
    with _admin_write_lock_held(db):
        capture._write_media_capture(decision, record, capture.started, [], None,
                                     retention.WriteOutcome(False, "write_failed"))
    assert len(_kept(media)) == 1


def test_the_lock_wait_is_a_realistic_busy_timeout():
    """Every other store in the gateway waits 5 s; the retention checks follow them."""
    assert retention.RETENTION_LOCK_TIMEOUT_SECONDS >= 5.0
