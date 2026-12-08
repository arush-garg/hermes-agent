"""A full disk must not stop or refuse a turn through the session turn lease.

The lease lives in state.db. On a full disk its renewal UPDATE and its acquisition INSERT fail with
"database or disk is full" (or "unable to open database file" when SQLite cannot even create its
journal). Before, a failed renewal hard-interrupted the running turn ("Session turn lease could not
be refreshed; stopping to protect the transcript.") and a failed acquisition raised out of
run_conversation, so the user's next message was refused. Lock contention and a lease taken over by
another holder still stop the turn.
"""
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agent import disk_full_continue as dfc
from agent.turn_facade_lease import DurableTurnLease, admit_durable_turn_lease


@pytest.fixture
def disk_nearly_full(monkeypatch):
    monkeypatch.setattr(dfc, "_disk_is_nearly_full", lambda: True)


@pytest.fixture
def disk_has_space(monkeypatch):
    monkeypatch.setattr(dfc, "_disk_is_nearly_full", lambda: False)


def _agent(db):
    agent = SimpleNamespace(
        _session_db=db, session_id="s1", _persist_disabled=False, _interrupt_requested=False,
        _interrupt_message=None, _execution_thread_id=None, _session_turn_lease_refresh_interval=60.0,
        warnings=[], interrupts=[],
    )
    agent._emit_status = agent.warnings.append
    agent._emit_warning = agent.warnings.append
    agent.interrupt = lambda msg, **kw: agent.interrupts.append(msg)
    agent._touch_activity = lambda *a, **k: None
    agent._liveness_activity_lock = lambda: threading.Lock()
    return agent


class _Db:
    """Lease store whose writes fail with *error* while ``full`` is set."""

    def __init__(self, error: Exception):
        self.error = error
        self.full = True
        self.refreshed = 0
        self.held_by_us = True

    def get_session(self, session_id):
        return {"id": session_id}

    def acquire_session_turn_lease(self, session_id, holder, **kwargs):
        if self.full:
            raise self.error
        return True

    def refresh_session_turn_lease(self, session_id, holder, **kwargs):
        if self.full:
            raise self.error
        self.refreshed += 1
        return self.held_by_us

    def release_session_turn_lease(self, session_id, holder):
        pass


def _active_lease(db, *, expired: bool):
    agent = _agent(db)
    lease = DurableTurnLease(agent, db, "s1", "h", expires_at=0.0 if expired else None)
    lease.turn_active = True
    return lease, agent


@pytest.mark.parametrize("error", [
    sqlite3.OperationalError("database or disk is full"),
    OSError(28, "No space left on device"),
])
def test_refresh_on_full_disk_keeps_the_turn_and_renews_after_recovery(disk_has_space, error):
    db = _Db(error)
    lease, agent = _active_lease(db, expired=False)

    assert lease.refresh_tick() is None  # None keeps the refresher scheduled
    assert agent.interrupts == [] and lease.interrupt_message is None

    db.full = False
    assert lease.refresh_tick() is None
    assert db.refreshed == 1 and agent.interrupts == []


def test_refresh_keeps_trying_past_the_lease_expiry_while_the_disk_is_full(disk_has_space):
    """An outage longer than the 300 s TTL used to end in the exhausted-authority stop."""
    db = _Db(sqlite3.OperationalError("database or disk is full"))
    lease, agent = _active_lease(db, expired=False)
    assert lease.refresh_tick() is None
    lease._authority_deadline = 0.0  # the outage outlived the row's expiry

    assert lease.refresh_tick() is None
    db.full = False
    assert lease.refresh_tick() is None
    assert db.refreshed == 1 and agent.interrupts == []


def test_unclassified_error_counts_as_disk_full_only_when_the_disk_is_nearly_full(disk_nearly_full):
    # SQLite reports ENOSPC while creating its journal as "unable to open database file".
    db = _Db(sqlite3.OperationalError("unable to open database file"))
    lease, agent = _active_lease(db, expired=False)
    assert lease.refresh_tick() is None
    assert agent.interrupts == []


def test_unclassified_error_with_free_disk_still_stops_the_turn(disk_has_space):
    db = _Db(sqlite3.OperationalError("unable to open database file"))
    lease, agent = _active_lease(db, expired=False)
    assert lease.refresh_tick() is False
    assert agent.interrupts and "could not be refreshed" in agent.interrupts[0]


def test_lease_taken_by_another_holder_after_the_outage_still_stops_the_turn(disk_has_space):
    db = _Db(sqlite3.OperationalError("database or disk is full"))
    lease, agent = _active_lease(db, expired=False)
    assert lease.refresh_tick() is None
    db.full, db.held_by_us = False, False  # a successor reclaimed the row once space came back

    assert lease.refresh_tick() is False
    assert agent.interrupts and "lease lost" in agent.interrupts[0]


def test_turn_starts_without_a_lease_when_the_disk_is_full(disk_has_space):
    db = _Db(sqlite3.OperationalError("database or disk is full"))
    agent = _agent(db)

    admission = admit_durable_turn_lease(
        agent, session_id="s1", relay_turn_id="s1:t:abcd",
        task_context={"session_id": "s1", "task_id": "t", "platform": "cli"},
        conversation_history=[{"role": "user", "content": "hi"}],
    )

    assert admission.lease is None and admission.early_result is None
    assert any("Disk is full" in w for w in agent.warnings)


def test_turn_start_still_raises_for_a_non_disk_failure(disk_has_space):
    db = _Db(sqlite3.DatabaseError("database disk image is malformed"))
    agent = _agent(db)
    with pytest.raises(sqlite3.DatabaseError):
        admit_durable_turn_lease(
            agent, session_id="s1", relay_turn_id="s1:t:abcd",
            task_context={"session_id": "s1", "task_id": "t", "platform": "cli"},
            conversation_history=None,
        )


def test_release_that_failed_on_a_full_disk_is_retried_before_the_next_turn(disk_has_space):
    """Otherwise the next turn waits out the 300 s TTL behind its own stale row, telling the user
    another Hermes process is using the session."""
    db = _Db(sqlite3.OperationalError("database or disk is full"))
    released = []

    def release(session_id, holder):
        if db.full:
            raise db.error
        released.append((session_id, holder))

    db.release_session_turn_lease = release
    lease, agent = _active_lease(db, expired=False)
    lease.release()
    assert agent._unreleased_session_turn_lease == ("s1", "h")

    db.full = False
    admission = admit_durable_turn_lease(
        agent, session_id="s1", relay_turn_id="s1:t:next",
        task_context={"session_id": "s1", "task_id": "t", "platform": "cli"},
        conversation_history=None,
    )
    assert released[0] == ("s1", "h")
    assert agent._unreleased_session_turn_lease is None
    assert admission.lease is not None
    admission.lease.release()
