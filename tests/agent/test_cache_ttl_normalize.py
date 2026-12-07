"""Module 3 contract: ``prompt_caching.cache_ttl`` normalisation.

``normalize_cache_ttl`` passes "5m"/"1h"/"auto" through, maps disable values to (None, None),
snaps durations to the nearest supported tier (<= 300 s -> "5m", else "1h") with a warning, and
falls back to ("5m", warning) for unparseable values. ``agent_init`` and
``agent_runtime_helpers.configured_cache_ttl`` must resolve the same tier for a duration value.
"""

import logging

import pytest


@pytest.mark.parametrize("value", ["5m", "1h", "auto"])
def test_supported_tiers_pass_through_unchanged(value):
    from agent.prompt_caching import normalize_cache_ttl

    assert normalize_cache_ttl(value) == (value, None)


@pytest.mark.parametrize("value", [False, None, "off", "false", "disabled", "no", "none", "OFF", "None"])
def test_disabled_values_mean_caching_off(value):
    from agent.prompt_caching import normalize_cache_ttl

    assert normalize_cache_ttl(value) == (None, None)


@pytest.mark.parametrize("value,expected_tier", [
    ("30m", "1h"),
    ("10 min", "1h"),
    ("45min", "1h"),
    ("2h", "1h"),
    ("90s", "5m"),
    ("1800", "1h"),
    (1800, "1h"),
    ("300", "5m"),
    ("301", "1h"),
    (300, "5m"),
    (301, "1h"),
    ("1.5h", "1h"),
])
def test_durations_snap_to_nearest_supported_tier(value, expected_tier):
    from agent.prompt_caching import normalize_cache_ttl

    tier, warning = normalize_cache_ttl(value)
    assert tier == expected_tier, value
    assert warning is not None, value
    # The warning names the given value, the chosen tier and the supported tiers.
    assert repr(value) in warning, warning
    assert f"'{expected_tier}'" in warning, warning
    assert "'5m'" in warning and "'1h'" in warning, warning


@pytest.mark.parametrize("value", ["weird", "10x", "", "m30", True, {"m": 30}])
def test_unparseable_values_fall_back_to_5m_with_warning(value):
    from agent.prompt_caching import normalize_cache_ttl

    tier, warning = normalize_cache_ttl(value)
    assert tier == "5m", value
    assert warning is not None, value
    assert repr(value) in warning, warning


class TestConfiguredCacheTtl:
    """The stub/auxiliary reader must agree with agent_init's normalised tier."""

    def test_duration_value_resolves_same_tier_as_agent_init(self, monkeypatch):
        import agent.agent_runtime_helpers as arh

        monkeypatch.setattr(
            "hermes_cli.config.load_config_readonly",
            lambda: {"prompt_caching": {"cache_ttl": "30m"}},
        )
        assert arh.configured_cache_ttl() == "1h"

    @pytest.mark.parametrize("value", ["auto", "off", False, None])
    def test_auto_and_disabled_stay_none(self, monkeypatch, value):
        import agent.agent_runtime_helpers as arh

        monkeypatch.setattr(
            "hermes_cli.config.load_config_readonly",
            lambda value=value: {"prompt_caching": {"cache_ttl": value}},
        )
        assert arh.configured_cache_ttl() is None, value

    @pytest.mark.parametrize("value,expected", [("5m", "5m"), ("1h", "1h"), ("90s", "5m"), ("2h", "1h")])
    def test_tiers_and_durations(self, monkeypatch, value, expected):
        import agent.agent_runtime_helpers as arh

        monkeypatch.setattr(
            "hermes_cli.config.load_config_readonly",
            lambda value=value: {"prompt_caching": {"cache_ttl": value}},
        )
        assert arh.configured_cache_ttl() == expected, value


def _make_agent(tmp_path, monkeypatch, session_id, cache_ttl_yaml):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
    (tmp_path / "config.yaml").write_text(
        f"prompt_caching:\n  cache_ttl: {cache_ttl_yaml}\nmodel:\n  default: anthropic/claude-sonnet-4.6\n",
        encoding="utf-8",
    )
    from run_agent import AIAgent

    return AIAgent(
        session_id=session_id, platform="cli", api_key="k",
        base_url="https://openrouter.ai/api/v1", provider="openrouter",
        api_mode="chat_completions", model="anthropic/claude-sonnet-4.6", quiet_mode=True,
        skip_context_files=True, skip_memory=True, save_trajectories=False,
        enabled_toolsets=["file"],
    )


def test_agent_init_snaps_30m_to_1h_tier(tmp_path, monkeypatch, caplog):
    """A real AIAgent under ``cache_ttl: 30m`` lands on the 1h tier, with caching still enabled
    (a duration is a tier choice, never a disable), and logs the normalisation warning once."""
    from agent import prompt_caching

    prompt_caching._WARNED_CACHE_TTLS.clear()
    with caplog.at_level(logging.WARNING, logger="agent.prompt_caching"):
        agent = _make_agent(tmp_path, monkeypatch, "p-ttl-30m", "30m")
        try:
            assert agent._cache_ttl == "1h"
            assert agent._use_prompt_caching
            assert not agent._cache_disabled
        finally:
            close = getattr(agent, "close", None)
            if callable(close):
                close()
        # A second agent with the same value must not warn again (once per process).
        agent2 = _make_agent(tmp_path, monkeypatch, "p-ttl-30m-b", "30m")
        try:
            assert agent2._cache_ttl == "1h"
        finally:
            close = getattr(agent2, "close", None)
            if callable(close):
                close()

    warnings = [
        r for r in caplog.records
        if r.name == "agent.prompt_caching" and r.levelno >= logging.WARNING and "cache_ttl" in r.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    message = warnings[0].getMessage()
    assert "'30m'" in message and "'1h'" in message and "'5m'" in message, message


def test_agent_init_disabled_value_behaves_as_before(tmp_path, monkeypatch):
    """The disabled branch is untouched: cache off, tier None, no normalisation warning."""
    agent = _make_agent(tmp_path, monkeypatch, "p-ttl-off", "off")
    try:
        assert agent._cache_ttl is None
        assert agent._cache_disabled
        assert not agent._use_prompt_caching
    finally:
        close = getattr(agent, "close", None)
        if callable(close):
            close()
