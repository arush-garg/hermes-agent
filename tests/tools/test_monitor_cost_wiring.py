"""``add_monitor`` tells the agent what its ticks cost, runs disposable watchers on the configured
route, never lets a watcher die silently, and keeps monitors across a restart.

Driven through the tool registry with an in-process stand-in agent (what a tick reaches outside the
gateway); the watcher subagent service is a stand-in, the monitor timers and persistence are real.
"""
import json
import time
from types import SimpleNamespace

import pytest

from tests.waiting import wait_until

NEMOTRON = "nvidia/nemotron-3.5-super-vl-120b-a12b"
WATCHER_CONFIG = {"monitor": {"watcher_provider": "nvidia", "watcher_model": NEMOTRON, "free_providers": ["nvidia"]}}


class _Agent:
    """A conversation's agent as the monitor sees it: route facts plus ``steer``."""

    def __init__(self, provider="anthropic", model="claude-opus-5-5", cache_ttl="5m", context=180_000):
        self.provider, self.model, self.base_url = provider, model, ""
        self._cache_ttl, self._use_prompt_caching = cache_ttl, provider == "anthropic"
        self._is_anthropic_oauth = provider == "anthropic"
        self.context_compressor = SimpleNamespace(last_prompt_tokens=context)
        self.steered = []

    def steer(self, text):
        self.steered.append(text)
        return True


def _dispatch(tool, session_id, **args):
    from tools.registry import registry
    import tools.monitor_tool  # registers the tools
    return json.loads(registry.dispatch(tool, args, session_id=session_id))


@pytest.fixture
def session(monkeypatch):
    """Register a stand-in agent under a fresh session id; yields (session_id, agent, config).
    ``config["_usage"]`` is the account snapshot the provider's usage endpoint answers with."""
    import hermes_cli.config as config_module
    from agent import account_usage
    from agent import account_usage_cache as usage_cache
    from tools.monitor_tool import register_agent, unregister_agent

    config = {}
    monkeypatch.setattr(config_module, "load_config_readonly", lambda: config)
    # The usage endpoint is the network: answer from the test, never from a real account.
    monkeypatch.setattr(usage_cache, "cached_account_usage", lambda provider, **_: None)
    monkeypatch.setattr(account_usage, "fetch_account_usage", lambda provider, **_: config.get("_usage"))
    session_id = f"monitor-cost-{time.time_ns()}"
    made = []

    def start(agent=None):
        agent = agent or _Agent()
        register_agent(session_id, agent)
        made.append(agent)
        return session_id, agent, config

    yield start
    unregister_agent(session_id)


@pytest.fixture
def watchers(monkeypatch):
    """Stand-in watcher service: records each launch request and serves queued results."""
    import agent.subagent_lifecycle as lifecycle

    class Service:
        launches = []
        results = []
        consumed = 0
        hangs = False  # every run outlives its time limit
        waited = []
        cancelled = []

        def __init__(self, parent_resolver):
            assert parent_resolver() is not None

        def launch(self, request):
            Service.launches.append(request)
            return object()

        def wait(self, handle, *, timeout_seconds=None):
            Service.waited.append(timeout_seconds)
            return SimpleNamespace(timed_out=Service.hangs)

        def cancel(self, handle, *, reason):
            Service.cancelled.append(reason)

        def result(self, handle):
            Service.consumed += 1
            return Service.results.pop(0) if Service.results else ok()

    def ok(summary="[NO_ACTION]"):
        return SimpleNamespace(terminal_state=lifecycle.SubagentState.SUCCEEDED, summary=summary, error_message=None)

    def failed(error="HTTP 429 usage limit"):
        return SimpleNamespace(terminal_state=lifecycle.SubagentState.FAILED, summary=None, error_message=error)

    monkeypatch.setattr(lifecycle, "SubagentLifecycleService", Service)
    return SimpleNamespace(service=Service, ok=ok, failed=failed)


def test_a_costly_local_monitor_is_created_with_a_warning_and_cheaper_alternatives(session):
    session_id, _agent, _config = session()
    result = _dispatch("add_monitor", session_id, message="check the run", interval_seconds=1800)
    assert result["success"] and result["deliver"] == "local"
    cost = result["cost"]
    assert cost["cost_class"] == "quota" and cost["cache_state_per_tick"] == "cold"
    assert "full model call" in cost["warning"] and "180k" in cost["warning"]
    assert len(cost["cheaper_alternatives"]) == 3 and "Zero tokens" in cost["cheaper_alternatives"][0]


def test_a_monitor_on_a_free_provider_carries_no_warning(session):
    session_id, _agent, config = session(_Agent(provider="nvidia", model=NEMOTRON))
    config.update(WATCHER_CONFIG)
    cost = _dispatch("add_monitor", session_id, message="check the run", interval_seconds=1800)["cost"]
    assert cost["cost_class"] == "free" and cost["warning"] is None


def test_a_disposable_watcher_runs_on_the_configured_free_route(session, watchers):
    session_id, agent, config = session()
    config.update(WATCHER_CONFIG)
    result = _dispatch("add_monitor", session_id, message="is the loss finite?", interval_seconds=1,
                       ticks=1, deliver="disposable")
    assert result["watcher"] == {"provider": "nvidia", "model": NEMOTRON}
    assert result["cost"]["cost_class"] == "free" and result["cost"]["warning"] is None
    request = wait_until(lambda: watchers.service.launches and watchers.service.launches[0],
                         what="the watcher to launch")
    assert (request.provider, request.model) == ("nvidia", NEMOTRON)
    assert "is the loss finite?" in request.goal
    wait_until(lambda: watchers.service.consumed, what="the watcher result to be read")
    assert agent.steered == []  # [NO_ACTION] never reaches the conversation


def test_a_monitors_own_watcher_arguments_override_the_configured_route(session, watchers):
    session_id, _agent, config = session()
    config.update(WATCHER_CONFIG)
    result = _dispatch("add_monitor", session_id, message="check", interval_seconds=1, ticks=1,
                       deliver="disposable", watcher_provider="groq", watcher_model="gpt-oss-120b")
    assert result["watcher"] == {"provider": "groq", "model": "gpt-oss-120b"}
    request = wait_until(lambda: watchers.service.launches and watchers.service.launches[0])
    assert (request.provider, request.model) == ("groq", "gpt-oss-120b")


def test_an_actionable_watcher_report_wakes_the_conversation(session, watchers):
    session_id, agent, _config = session()
    watchers.service.results.append(watchers.ok("loss is NaN since step 4100"))
    _dispatch("add_monitor", session_id, message="check", interval_seconds=1, ticks=1, deliver="disposable")
    wait_until(lambda: agent.steered, what="the report to reach the conversation")
    assert "loss is NaN since step 4100" in agent.steered[0]


def test_a_watcher_that_keeps_failing_is_reported_once(session, watchers):
    session_id, agent, _config = session()
    watchers.service.results.extend(watchers.failed() for _ in range(4))
    _dispatch("add_monitor", session_id, message="check", interval_seconds=1, ticks=4, deliver="disposable")
    wait_until(lambda: watchers.service.consumed == 4, timeout=20, what="four watcher runs")
    wait_until(lambda: agent.steered, what="the failure report")
    assert len(agent.steered) == 1
    assert "watcher failed 3 times in a row" in agent.steered[0] and "HTTP 429" in agent.steered[0]
    assert "NOT happening" in agent.steered[0]


def test_a_watcher_stuck_on_its_model_is_cancelled_and_reported(session, watchers):
    session_id, agent, config = session()
    config["monitor"] = {"watcher_timeout_seconds": 45}
    watchers.service.hangs = True
    _dispatch("add_monitor", session_id, message="check", interval_seconds=1, ticks=3, deliver="disposable")
    wait_until(lambda: len(watchers.service.cancelled) == 3, timeout=20, what="three stuck runs to be cancelled")
    wait_until(lambda: agent.steered, what="the failure report")
    assert set(watchers.service.waited) == {45.0}
    assert watchers.service.consumed == 0  # a cancelled run's result is never read as a report
    assert len(agent.steered) == 1 and "watcher did not finish within 45s" in agent.steered[0]
    assert "NOT happening" in agent.steered[0]


def _account(session_used, week_used):
    from datetime import UTC, datetime

    from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
    return AccountUsageSnapshot(
        provider="anthropic", source="test", fetched_at=datetime.now(UTC),
        windows=(AccountUsageWindow("Current session", session_used), AccountUsageWindow("Current week", week_used)),
    )


def test_a_subscription_conversation_wakes_itself_unwarned_while_the_users_threshold_is_met(session):
    session_id, _agent, config = session()
    config.update({"monitor": {"self_wake_min_quota_left": 25}, "_usage": _account(6.0, 67.0)})
    cost = _dispatch("add_monitor", session_id, message="check the run", interval_seconds=1800)["cost"]
    assert cost["warning"] is None and cost["cheaper_alternatives"] == []
    assert "33% of the current week limit is left" in cost["note"]
    assert [window["left_percent"] for window in cost["usage"]["windows"]] == [94.0, 33.0]
    config["_usage"] = _account(6.0, 90.0)
    tight = _dispatch("add_monitor", session_id, message="check the run", interval_seconds=1800)["cost"]
    assert "Only 10% of the current week limit is left" in tight["warning"] and tight["cheaper_alternatives"]


def test_usage_is_read_for_the_watchers_plan_when_a_watcher_runs_the_tick(session, watchers):
    session_id, _agent, config = session()
    config["_usage"] = _account(6.0, 95.0)
    cost = _dispatch("add_monitor", session_id, message="check", interval_seconds=3600, deliver="disposable",
                     watcher_provider="claude-cli", watcher_model="claude-sonnet-5-5")["cost"]
    assert cost["runs_on"] == {"provider": "claude-cli", "model": "claude-sonnet-5-5"}
    assert "Only 5% of the current week limit is left" in cost["warning"]
    config.update(WATCHER_CONFIG)
    free = _dispatch("add_monitor", session_id, message="check", interval_seconds=3600, deliver="disposable")["cost"]
    assert free["cost_class"] == "free" and free["usage"] is None and free["warning"] is None


def test_a_live_monitor_is_saved_and_comes_back_after_a_restart(session, watchers):
    from hermes_constants import get_hermes_home
    from tools import monitor_tool

    session_id, agent, config = session()
    config.update(WATCHER_CONFIG)
    created = _dispatch("add_monitor", session_id, message="watch the job", interval_seconds=3600,
                        deliver="disposable")
    saved = json.loads((get_hermes_home() / "monitors.json").read_text())["monitors"]
    entry = next(item for item in saved if item["monitor_id"] == created["monitor_id"])
    assert entry["deliver"] == "disposable" and entry["watcher_model"] == NEMOTRON

    # A new process knows none of this: drop the in-memory state, keep the file.
    with monitor_tool._lock:
        state = monitor_tool._monitors.pop(created["monitor_id"])
        monitor_tool._seen_ids.discard(created["monitor_id"])
    state.timer.cancel()
    monitor_tool.register_agent(session_id, agent)

    listed = _dispatch("list_monitors", session_id)["monitors"]
    assert [item["monitor_id"] for item in listed] == [created["monitor_id"]]
    assert listed[0]["watcher"] == {"provider": "nvidia", "model": NEMOTRON}
    assert listed[0]["next_tick_in_seconds"] > 3000


def test_delete_monitors_cancels_the_timer_and_forgets_the_saved_copy(session):
    import threading

    from hermes_constants import get_hermes_home

    session_id, agent, _config = session()
    created = _dispatch("add_monitor", session_id, message="poll", interval_seconds=3600)

    def timer_alive():
        return any(isinstance(thread, threading.Timer) and thread.args == [created["monitor_id"]]
                   for thread in threading.enumerate())
    assert timer_alive()
    assert _dispatch("delete_monitors", session_id)["count"] == 1
    # A cancelled timer thread exits at once; one left armed would sit here for the full hour.
    wait_until(lambda: not timer_alive(), what="the monitor's timer thread to exit")
    assert agent.steered == []
    saved = json.loads((get_hermes_home() / "monitors.json").read_text())["monitors"]
    assert created["monitor_id"] not in [item["monitor_id"] for item in saved]
    listing = _dispatch("list_monitors", session_id)
    assert listing["monitors"] == [] and listing["recently_stopped"][-1]["reason"] == "deleted"


def test_list_monitors_shows_how_a_monitor_ran_and_why_it_stopped(session):
    session_id, agent, _config = session()
    created = _dispatch("add_monitor", session_id, message="poll", interval_seconds=1, ticks=2)
    before = _dispatch("list_monitors", session_id)["monitors"][0]
    assert before["deliver"] == "local" and before["last_outcome"] is None
    assert before["next_tick_in_seconds"] <= 1
    wait_until(lambda: len(agent.steered) == 1, what="the first tick")
    during = wait_until(lambda: _dispatch("list_monitors", session_id)["monitors"], what="the monitor to re-arm")[0]
    assert during["last_outcome"] == "delivered" and during["tick_count"] == 1
    wait_until(lambda: len(agent.steered) == 2, what="the second tick")
    wait_until(lambda: not _dispatch("list_monitors", session_id)["monitors"], what="the monitor to stop")
    listing = _dispatch("list_monitors", session_id)
    stopped = listing["recently_stopped"][-1]
    assert stopped["monitor_id"] == created["monitor_id"]
    assert stopped["reason"] == "ticks_exhausted" and stopped["tick_count"] == 2
