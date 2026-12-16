"""``set_reasoning_effort``: the model changes its own reasoning effort for the rest of a turn.

Real ``AIAgent`` against the loopback provider, so every assertion is on what the provider received:
the effort field moves for the rest of the turn only, inside the user's limits, never over a level
the user chose, and the system prompt and tool schemas stay byte-identical (the prompt cache's
prefix). Design and cache analysis: ``PLAN_self_reasoning_effort.md``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_constants import resolve_reasoning_config
from run_agent import AIAgent
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_hermes_home

TOOL = "set_reasoning_effort"


def _home(tmp_path: Path, monkeypatch, base_url: str, *, effort: str = "medium", enabled: bool = True,
          max_effort: str = "high") -> Path:
    home = write_hermes_home(tmp_path / ".hermes", base_url)
    config = home / "config.yaml"
    block = (
        "agent:\n  api_max_retries: 1\n"
        f"  reasoning_effort: {effort}\n"
        "  self_reasoning_effort:\n"
        f"    enabled: {'true' if enabled else 'false'}\n"
        f"    max_effort: {max_effort}\n"
    )
    config.write_text(config.read_text(encoding="utf-8").replace("agent:\n  api_max_retries: 1\n", block),
                      encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _agent(base_url: str, reasoning_config: dict | None) -> AIAgent:
    return AIAgent(
        model="fake-model", provider="custom", base_url=base_url, api_key="sk-fake-e2e",
        quiet_mode=True, skip_context_files=True, skip_memory=True,
        enabled_toolsets=["reasoning", "memory"], reasoning_config=reasoning_config,
    )


def _configured() -> dict | None:
    """What the profile's config resolves to for the model (the level a surface hands the agent)."""
    from hermes_cli.config import load_config

    return resolve_reasoning_config(load_config(), "fake-model")


def _efforts(server: FakeLLMServer) -> list:
    return [r.get("reasoning_effort") for r in server.main_requests()]


def _tool_results(messages: list[dict]) -> list[dict]:
    return [json.loads(m["content"]) for m in messages if m.get("role") == "tool"]


def _cache_prefix(request: dict) -> tuple[str, str]:
    """What the provider caches ahead of the conversation: the system message and the tool schemas."""
    system = [m for m in request["messages"] if m.get("role") == "system"]
    return json.dumps(system, sort_keys=True), json.dumps(request["tools"], sort_keys=True)


def test_raise_applies_for_the_rest_of_the_turn_then_the_session_level_returns(tmp_path, monkeypatch):
    with FakeLLMServer([ToolCall(TOOL, {"effort": "high", "reason": "subtle race"}), Text("fixed"),
                        Text("next turn")]) as server:
        _home(tmp_path, monkeypatch, server.base_url)
        agent = _agent(server.base_url, _configured())
        first = agent.run_conversation("debug the lock")
        agent.run_conversation("thanks", conversation_history=first["messages"])

        assert _efforts(server) == ["medium", "high", "medium"]
        assert _tool_results(first["messages"])[0]["changed"] is True
        assert agent.reasoning_config == {"enabled": True, "effort": "medium"}

        # The cached prefix (system prompt + tool schemas) is byte-identical across the change and the
        # restore, and the earlier conversation is resent unchanged: only the effort field moved.
        requests = server.main_requests()
        assert len({_cache_prefix(r) for r in requests}) == 1
        assert requests[1]["messages"][:len(requests[0]["messages"])] == requests[0]["messages"]
        assert requests[2]["messages"][:len(requests[1]["messages"])] == requests[1]["messages"]


def test_request_above_the_ceiling_is_clamped_to_it(tmp_path, monkeypatch):
    with FakeLLMServer([ToolCall(TOOL, {"effort": "max"}), Text("done")]) as server:
        _home(tmp_path, monkeypatch, server.base_url, max_effort="high")
        result = _agent(server.base_url, _configured()).run_conversation("prove it")

    assert _efforts(server) == ["medium", "high"]
    assert _tool_results(result["messages"])[0]["effort"] == "high"


def test_at_the_ceiling_a_raise_changes_nothing(tmp_path, monkeypatch):
    with FakeLLMServer([ToolCall(TOOL, {"effort": "xhigh"}), Text("done")]) as server:
        _home(tmp_path, monkeypatch, server.base_url, effort="high", max_effort="high")
        result = _agent(server.base_url, _configured()).run_conversation("prove it")

    assert _efforts(server) == ["high", "high"]
    assert _tool_results(result["messages"])[0]["changed"] is False


def test_a_level_the_user_chose_for_the_session_is_never_changed(tmp_path, monkeypatch):
    with FakeLLMServer([ToolCall(TOOL, {"effort": "high"}), Text("done")]) as server:
        _home(tmp_path, monkeypatch, server.base_url, effort="medium")
        # `/reasoning low` for this session: the agent runs a level the config does not resolve to.
        agent = _agent(server.base_url, {"enabled": True, "effort": "low"})
        result = agent.run_conversation("hard question")

    assert _efforts(server) == ["low", "low"]
    assert "error" in _tool_results(result["messages"])[0]
    assert agent.reasoning_config == {"enabled": True, "effort": "low"}


def test_only_one_change_per_turn(tmp_path, monkeypatch):
    with FakeLLMServer([ToolCall(TOOL, {"effort": "high"}), ToolCall(TOOL, {"effort": "low"}),
                        Text("done")]) as server:
        _home(tmp_path, monkeypatch, server.base_url)
        result = _agent(server.base_url, _configured()).run_conversation("work")

    assert _efforts(server) == ["medium", "high", "high"]
    second = _tool_results(result["messages"])[1]
    assert second["changed"] is False and "once" in second["error"]


def test_reasoning_off_is_not_switched_on(tmp_path, monkeypatch):
    with FakeLLMServer([ToolCall(TOOL, {"effort": "high"}), Text("done")]) as server:
        _home(tmp_path, monkeypatch, server.base_url, effort="none")
        result = _agent(server.base_url, _configured()).run_conversation("work")

    assert _efforts(server) == ["none", "none"]
    assert "error" in _tool_results(result["messages"])[0]


@pytest.mark.parametrize("enabled", [False, True])
def test_the_schema_is_sent_only_when_opted_in_and_from_the_first_request(tmp_path, monkeypatch, enabled):
    with FakeLLMServer([Text("hi")]) as server:
        _home(tmp_path, monkeypatch, server.base_url, enabled=enabled)
        _agent(server.base_url, _configured()).run_conversation("hello")

    names = {t["function"]["name"] for t in server.main_requests()[0]["tools"]}
    assert (TOOL in names) is enabled


def test_surfaces_see_the_session_level_mid_turn_and_a_rejected_raise_does_not_outlive_it(tmp_path, monkeypatch):
    from agent.model_reasoning_effort import end_turn_overrides, set_reasoning_effort
    from agent.voice_turn_route import session_runtime_view

    with FakeLLMServer([]) as server:
        _home(tmp_path, monkeypatch, server.base_url)
        agent = _agent(server.base_url, _configured())
        assert json.loads(set_reasoning_effort(agent, {"effort": "high"}))["changed"] is True
        assert agent.reasoning_config["effort"] == "high"
        assert session_runtime_view(agent).reasoning_config == {"enabled": True, "effort": "medium"}

        agent._reasoning_effort_rejected = True  # the route 400'd on the raised level
        end_turn_overrides(agent)

    assert agent.reasoning_config == {"enabled": True, "effort": "medium"}
    assert agent._reasoning_effort_rejected is False
    assert session_runtime_view(agent) is agent


def test_a_rejection_from_before_the_change_is_kept():
    from agent.model_reasoning_effort import restore_model_effort

    agent = SimpleNamespace(reasoning_config={"enabled": True, "effort": "high"}, _reasoning_effort_rejected=True,
                            _model_effort_state={"reasoning_config": None, "effort_rejected": True})
    restore_model_effort(agent)
    assert agent.reasoning_config is None and agent._reasoning_effort_rejected is True
