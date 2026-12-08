"""A full disk must not stop a running agent (warn, keep going, catch the transcript up later).

Persistence normally fails closed: a turn whose transcript row cannot be written stops before
any tool runs. When the cause is a full disk, the work the agent is doing matters more than
the log, so the turn continues with a visible warning. Unwritten messages keep no persisted
marker, so the next successful flush (after space is freed) writes them.
"""

import sqlite3
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import disk_full_continue as dfc
from tests.agent.test_tool_call_incremental_persistence import (
    _make_agent,
    _mock_response,
    _mock_tool_call,
)

_Usage = namedtuple("_Usage", "total used free")


@pytest.fixture(autouse=True)
def _disable_background_titles(monkeypatch):
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *args, **kwargs: None)


@pytest.fixture
def plenty_of_disk(monkeypatch):
    monkeypatch.setattr(dfc.shutil, "disk_usage", lambda _p: _Usage(100 << 30, 50 << 30, 50 << 30))


@pytest.fixture
def no_disk(monkeypatch):
    monkeypatch.setattr(dfc.shutil, "disk_usage", lambda _p: _Usage(100 << 30, 100 << 30, 1 << 20))


def _agent_with_two_calls():
    agent = _make_agent()
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content="", finish_reason="tool_calls", tool_calls=[_mock_tool_call(call_id="c1")]),
        _mock_response(content="All done.", finish_reason="stop"),
    ]
    return agent


# --- unit: which failures may continue ---------------------------------------------------

def test_disk_cause_continues(plenty_of_disk):
    agent = MagicMock(_last_persistence_error_cause="disk")
    assert dfc.should_continue_without_persistence(agent) is True


def test_unknown_cause_continues_only_when_disk_is_nearly_full(no_disk):
    # SQLite reports ENOSPC on journal creation as "unable to open database file".
    agent = MagicMock(_last_persistence_error_cause="unknown")
    assert dfc.should_continue_without_persistence(agent) is True


def test_unknown_cause_with_free_disk_still_fails_closed(plenty_of_disk):
    agent = MagicMock(_last_persistence_error_cause="unknown")
    assert dfc.should_continue_without_persistence(agent) is False


@pytest.mark.parametrize("cause", ["locked", "corrupt", "replaced", "turn_lease", "compression"])
def test_non_disk_causes_still_fail_closed_even_on_full_disk(no_disk, cause):
    agent = MagicMock(_last_persistence_error_cause=cause)
    assert dfc.should_continue_without_persistence(agent) is False


def test_disk_usage_error_is_treated_as_not_low(monkeypatch):
    def boom(_p):
        raise OSError("statvfs failed")
    monkeypatch.setattr(dfc.shutil, "disk_usage", boom)
    agent = MagicMock(_last_persistence_error_cause="unknown")
    assert dfc.should_continue_without_persistence(agent) is False


def test_warning_is_rate_limited(monkeypatch):
    agent = MagicMock()
    clock = iter([1000.0, 1001.0, 1000.0 + dfc.WARNING_INTERVAL_S + 1])
    monkeypatch.setattr(dfc, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    agent._disk_full_warned_at = None
    dfc.note_disk_full_continue(agent, stage="test")
    dfc.note_disk_full_continue(agent, stage="test")
    dfc.note_disk_full_continue(agent, stage="test")
    assert agent._emit_warning.call_count == 2
    assert "disk" in agent._emit_warning.call_args[0][0].lower()


# --- integration: run_conversation keeps going ------------------------------------------

def test_disk_full_before_tools_still_runs_tools_and_finishes_turn(plenty_of_disk):
    agent = _agent_with_two_calls()
    agent._flush_messages_to_session_db = MagicMock(
        side_effect=sqlite3.OperationalError("database or disk is full"))
    agent._emit_warning = MagicMock()
    agent._execute_tool_calls = MagicMock()

    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("inspect the repository")

    agent._execute_tool_calls.assert_called_once()
    assert result.get("failed") is not True
    assert result.get("turn_exit_reason") != "session_persistence_failed"
    assert result["final_response"] == "All done."
    agent._emit_warning.assert_called()


def test_locked_before_tools_still_fails_closed(plenty_of_disk):
    agent = _agent_with_two_calls()
    agent._flush_messages_to_session_db = MagicMock(
        side_effect=sqlite3.OperationalError("database is locked"))
    agent._execute_tool_calls = MagicMock()

    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("inspect the repository")

    agent._execute_tool_calls.assert_not_called()
    assert result["turn_exit_reason"] == "session_persistence_failed"


def test_tool_progress_flush_on_full_disk_does_not_mark_turn_failed(plenty_of_disk):
    from agent.tool_executor import _flush_session_db_after_tool_progress

    agent = _make_agent()
    agent._incremental_persistence_failed = False
    agent._emit_warning = MagicMock()
    agent._flush_messages_to_session_db = MagicMock(side_effect=OSError(28, "No space left on device"))

    assert _flush_session_db_after_tool_progress(agent, [], stage="tool result") is True
    assert agent._incremental_persistence_failed is False
    agent._emit_warning.assert_called_once()


def test_tool_progress_flush_locked_still_marks_turn_failed(plenty_of_disk):
    from agent.tool_executor import _flush_session_db_after_tool_progress

    agent = _make_agent()
    agent._incremental_persistence_failed = False
    agent._flush_messages_to_session_db = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))

    assert _flush_session_db_after_tool_progress(agent, [], stage="tool result") is False
    assert agent._incremental_persistence_failed is True


# --- held rows and the recovery notice ---------------------------------------------------

def test_session_row_missing_on_a_nearly_full_disk_continues(no_disk):
    # A brand-new session whose row could not be created: every insert fails its foreign key.
    agent = MagicMock(_last_persistence_error_cause="session_row_missing")
    assert dfc.should_continue_without_persistence(agent) is True


def test_session_row_missing_with_free_disk_still_fails_closed(plenty_of_disk):
    agent = MagicMock(_last_persistence_error_cause="session_row_missing")
    assert dfc.should_continue_without_persistence(agent) is False


def test_is_disk_full_failure_classifies_raw_errors(plenty_of_disk):
    assert dfc.is_disk_full_failure(sqlite3.OperationalError("database or disk is full")) is True
    assert dfc.is_disk_full_failure(OSError(28, "No space left on device")) is True
    assert dfc.is_disk_full_failure(sqlite3.OperationalError("database is locked")) is False
    assert dfc.is_disk_full_failure(sqlite3.DatabaseError("database disk image is malformed")) is False


def test_first_successful_flush_after_an_outage_announces_recovery_once(plenty_of_disk):
    agent = _make_agent()
    agent._emit_warning = MagicMock()
    dfc.note_disk_full_continue(agent, stage="tool call")
    assert agent._disk_full_pending is True
    agent._emit_warning.reset_mock()

    with patch.object(type(agent), "_flush_messages_to_session_db_unlocked", return_value=True):
        assert agent._flush_messages_to_session_db([]) is True
        assert agent._flush_messages_to_session_db([]) is True

    agent._emit_warning.assert_called_once()
    assert "available again" in agent._emit_warning.call_args[0][0]
    assert agent._disk_full_pending is False


def test_failed_flush_does_not_announce_recovery(no_disk):
    agent = _make_agent()
    agent._emit_warning = MagicMock()
    agent._disk_full_pending = True
    with patch.object(type(agent), "_flush_messages_to_session_db_unlocked", return_value=False):
        assert agent._flush_messages_to_session_db([]) is False
    agent._emit_warning.assert_not_called()
    assert agent._disk_full_pending is True


# --- held rows survive into the next turn's history (real SessionDB) ---------------------

def test_rows_held_through_a_full_disk_are_written_when_they_return_as_history(tmp_path, plenty_of_disk):
    """The next turn receives the held messages as ``conversation_history``; the flush treats history
    as already durable, so untagged held rows were silently dropped (and the recovery notice lied)."""
    from tests.agent.test_tool_call_incremental_persistence import _attach_real_session_db, _durable_messages

    agent = _make_agent()
    db_path = tmp_path / "state.db"
    db = _attach_real_session_db(agent, db_path, "s-held")
    agent._emit_warning = MagicMock()
    real_append = db.append_messages_batch
    disk = {"full": True}

    def append(*args, **kwargs):
        if disk["full"]:
            raise sqlite3.OperationalError("database or disk is full")
        return real_append(*args, **kwargs)

    db.append_messages_batch = append
    turn1 = [
        {"role": "user", "content": "inspect the repository"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
        {"role": "assistant", "content": "All done."},
    ]
    assert agent._flush_messages_to_session_db(turn1, []) is False
    assert agent._last_persistence_error_cause == "disk"

    disk["full"] = False
    turn2 = [*turn1, {"role": "user", "content": "next question"}]
    assert agent._flush_messages_to_session_db(turn2, turn1) is True

    durable = _durable_messages(db_path, "s-held")
    assert [m["role"] for m in durable] == ["user", "assistant", "tool", "assistant", "user"]
    assert [m.get("content") for m in durable][-2:] == ["All done.", "next question"]
