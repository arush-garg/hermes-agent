"""A running turn learns once that a background result is waiting for it, and a process wait stops blocking it.

Behaviour contract of ``agent.completion_notices.waiting``: results recorded by their producers are announced to the
owning top-level agent on its next tool result, exactly once each, and never for a steer, a watch match, a heartbeat,
another owner's result (a user's steer is never recorded at all), a subagent's own process or a result that cannot reach this agent; ``ProcessRegistry.wait``
returns early when another of its owner's results finishes, once per wait.
"""

from __future__ import annotations

import collections
import threading
import time
from types import SimpleNamespace

import pytest

from agent import plugin_live_notes
from agent.completion_notices import waiting
from terminal_backends import process_registry as registry_module
from terminal_backends.process_registry import ProcessRegistry
from tests.waiting import wait_until
from tools import process_registry_wait_policy

TASK, SESSION = "task-main", "session-main"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    reg = ProcessRegistry()
    monkeypatch.setattr(registry_module, "process_registry", reg)
    monkeypatch.setattr(waiting, "_BOARD", collections.OrderedDict())
    monkeypatch.setattr(process_registry_wait_policy, "can_deliver_completion", lambda: True)
    return reg


def _agent(turn_started: float | None = None, depth: int = 0) -> SimpleNamespace:
    return SimpleNamespace(session_id=SESSION, _delegate_depth=depth,
                           _current_turn_timestamp=turn_started if turn_started is not None else time.time() - 1)


def _process_exit(session_id="proc_a", owner=TASK, **extra) -> dict:
    return {"type": "completion", "session_id": session_id, "owner_task_id": owner, "task_id": owner,
            "command": "pytest -q", "exit_code": 0, **extra}


def _delegation_result(delegation_id="deleg_a", parent=SESSION, **extra) -> dict:
    return {"type": "async_delegation", "delegation_id": delegation_id, "parent_session_id": parent,
            "goal": "Review the parser", "status": "completed", **extra}


def _tool_result_text(agent) -> str:
    message = {"role": "tool", "tool_call_id": "call_1", "content": "tool output"}
    waiting.forward_to_agent(agent, TASK)
    plugin_live_notes.attach_to_tool_message(agent, message)
    return message["content"]


def test_owned_results_are_announced_once_on_the_next_tool_result(registry):
    agent = _agent()
    waiting.record(_process_exit())
    waiting.record(_delegation_result())

    first = _tool_result_text(agent)
    assert first.startswith("tool output")
    assert "[System note: 2 background results finished" in first
    assert "pytest -q" in first and "Review the parser" in first
    assert "end your turn" in first

    assert _tool_result_text(agent) == "tool output", "an announced result is not announced again"

    waiting.record(_delegation_result("deleg_b"))
    third = _tool_result_text(agent)
    assert "[System note: 1 background result finished" in third, "only the new result is announced"


@pytest.mark.parametrize("event", [
    {"type": "watch_match", "session_id": "proc_a", "owner_task_id": TASK, "pattern": "ready"},
    {"type": "heartbeat", "session_id": "proc_a", "owner_task_id": TASK, "output": "still going"},
    _delegation_result(task_failure_notice=True),
    _process_exit(owner="sa-child-1"),
    _process_exit(owner="task-other"),
    _delegation_result(parent="session-other"),
], ids=["watch-match", "heartbeat", "early-failure-notice", "subagent-process", "other-task", "other-session"])
def test_events_that_are_not_this_agents_results_are_never_announced(registry, event):
    waiting.record(event)
    assert _tool_result_text(_agent()) == "tool output"


def test_results_finished_before_the_turn_began_are_not_announced(registry):
    waiting.record(_process_exit())
    assert _tool_result_text(_agent(turn_started=time.time() + 60)) == "tool output"


def test_a_subagent_is_never_told_to_end_its_turn_for_results(registry):
    waiting.record(_delegation_result())
    assert _tool_result_text(_agent(depth=1)) == "tool output"


def test_results_this_agent_cannot_receive_are_not_announced(registry, monkeypatch):
    monkeypatch.setattr(process_registry_wait_policy, "can_deliver_completion", lambda: False)
    waiting.record(_delegation_result())
    assert _tool_result_text(_agent()) == "tool output"


def test_a_process_whose_output_the_agent_already_read_is_not_announced(registry):
    registry._completion_consumed.add("proc_a")
    waiting.record(_process_exit())
    assert _tool_result_text(_agent()) == "tool output"


def test_a_requeued_result_keeps_its_first_finish_time(registry):
    waiting.record(_delegation_result())
    first = waiting._BOARD["delegation:deleg_a"].finished_at
    waiting.record(_delegation_result())
    assert waiting._BOARD["delegation:deleg_a"].finished_at == first
    assert len(waiting._BOARD) == 1


def test_a_finished_notify_process_is_recorded_by_the_registry(registry):
    session = registry.spawn_local("true", cwd="/tmp", task_id=TASK, owner_task_id=TASK)
    session.notify_on_complete = True
    wait_until(lambda: f"process:{session.id}" in waiting._BOARD, what="the exit recorded on the board")
    assert "background result finished" in _tool_result_text(_agent())


def _wait_in_thread(registry, session_id, timeout):
    result = {}
    thread = threading.Thread(target=lambda: result.update(registry.wait(session_id, timeout=timeout)))
    thread.start()
    return thread, result


def test_wait_is_released_once_when_another_owned_result_finishes(registry):
    sleeper = registry.spawn_local("sleep 30", cwd="/tmp", task_id=TASK, owner_task_id=TASK)
    try:
        thread, result = _wait_in_thread(registry, sleeper.id, timeout=30)
        wait_until(lambda: thread.is_alive(), what="the wait started")
        waiting.record(_process_exit("proc_other"))
        wait_until(lambda: not thread.is_alive(), what="the wait released")
        assert result["status"] == "released"
        assert result["process_running"] is True
        assert "pytest -q" in result["note"]
        assert registry.poll(sleeper.id)["status"] == "running"

        again = registry.wait(sleeper.id, timeout=1)
        assert again["status"] == "timeout", "a result releases a wait begun before it finished, not later ones"
    finally:
        registry.kill_process(sleeper.id)


def test_wait_is_not_released_by_another_owners_result(registry):
    sleeper = registry.spawn_local("sleep 30", cwd="/tmp", task_id=TASK, owner_task_id=TASK)
    try:
        thread, result = _wait_in_thread(registry, sleeper.id, timeout=2)
        wait_until(lambda: thread.is_alive(), what="the wait started")
        waiting.record(_process_exit("proc_other", owner="task-other"))
        thread.join(10)
        assert result["status"] == "timeout"
    finally:
        registry.kill_process(sleeper.id)
