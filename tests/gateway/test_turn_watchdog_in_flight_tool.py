"""The gateway turn-inactivity watchdog must not abandon a turn whose agent is executing a tool.

``execute_code`` running a long nested ``terminal()`` stamps no activity of its own, so with a short
``agent.gateway_timeout`` the activity clock alone read a working turn as idle and the watchdog hard-
interrupted it ("execution interrupted — gateway inactivity watchdog"). A tool past the tool layer's
own deadline is still wedged work and must still be abandoned.
"""

import threading
import time

import gateway.run as gateway_run
from gateway.run import _watch_gateway_turn_inactivity

TIMEOUT_S = 180.0


class _Agent:
    """Reports idle past the gateway timeout; optionally a tool running since ``tool_age`` seconds."""

    def __init__(self, *, done: threading.Event, tool=None, tool_age=0.0, polls=4, raises=False):
        self.tool, self.started = tool, time.monotonic() - tool_age
        self.polls, self.done, self.reads, self.raises = polls, done, 0, raises

    def get_activity_summary(self):
        self.reads += 1
        if self.reads >= self.polls:
            self.done.set()
        if self.raises:
            raise RuntimeError("snapshot unavailable")
        return {"seconds_since_activity": TIMEOUT_S + 30, "current_tool": self.tool,
                "tool_started_at": self.started if self.tool else None}


def _run(agent, monkeypatch, **kw):
    fired = []
    monkeypatch.setattr(gateway_run, "_abandon_timed_out_gateway_turn", lambda **_kw: fired.append(agent.reads))
    _watch_gateway_turn_inactivity(
        agent_holder=[agent], task_id="t", process_baseline=None, timeout=TIMEOUT_S,
        worker_done=agent.done, timeout_fired=threading.Event(), cleanup_lock=threading.Lock(),
        poll_interval=0.01, **kw)
    return fired


def test_running_tool_is_not_an_idle_turn(monkeypatch):
    agent = _Agent(tool="execute_code", tool_age=20.0, done=threading.Event())
    assert _run(agent, monkeypatch, in_flight_tool_ceiling=1800.0) == []
    assert agent.reads >= 4


def test_tool_past_its_own_deadline_is_still_abandoned(monkeypatch):
    agent = _Agent(tool="execute_code", tool_age=2000.0, done=threading.Event())
    assert _run(agent, monkeypatch, in_flight_tool_ceiling=1800.0) == [1]


def test_idle_turn_without_a_tool_is_abandoned(monkeypatch):
    agent = _Agent(done=threading.Event())
    assert _run(agent, monkeypatch, in_flight_tool_ceiling=1800.0) == [1]


def test_failing_snapshot_is_logged_once(monkeypatch, caplog):
    agent = _Agent(raises=True, polls=3, done=threading.Event())
    with caplog.at_level("WARNING", logger="gateway.run"):
        _run(agent, monkeypatch, in_flight_tool_ceiling=1800.0)
    assert sum("activity snapshot failed" in r.getMessage() for r in caplog.records) == 1


def test_agent_snapshot_names_when_the_running_tool_started():
    """The real agent mixin stamps a start time on every tool start and clears it after."""
    from agent.activity_tracking import ActivityTrackingMixin

    agent = ActivityTrackingMixin()
    before = time.monotonic()
    agent._current_tool = "execute_code"
    started = agent._current_tool_started_at
    assert started is not None and started >= before
    agent._current_tool = None
    assert agent._current_tool_started_at is None and agent._current_tool is None
