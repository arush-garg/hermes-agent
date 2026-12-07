"""A monitor tick's cost depends on who runs it: free on a free endpoint, a full re-read of the
conversation on a metered or subscription route once the prompt cache has expired."""
from types import SimpleNamespace

import pytest

from tools.monitor_cost import (
    FREE, PAID, QUOTA, UNKNOWN, assess_monitor, build_profile, profile_for_agent, watcher_profile,
    watcher_route,
)

OPUS = "claude-opus-5-5"
NEMOTRON = "nvidia/nemotron-3.5-super-vl-120b-a12b"


def _anthropic(cache_ttl="5m", context=180_000, oauth=True):
    return build_profile(provider="anthropic", model=OPUS, cache_ttl=cache_ttl, prompt_caching=True,
                         anthropic_oauth=oauth, context_tokens=context)


def _nvidia(context=180_000):
    return build_profile(provider="nvidia", model=NEMOTRON, context_tokens=context, free_providers=["nvidia"])


@pytest.mark.parametrize("interval", [30, 300, 1800, 7200])
def test_a_free_provider_is_never_warned(interval):
    report = assess_monitor(_nvidia(), interval, "local")
    assert report["cost_class"] == FREE
    assert report["warning"] is None and report["cheaper_alternatives"] == []


def test_a_tick_past_the_cache_lifetime_rebills_the_whole_context():
    report = assess_monitor(_anthropic("5m"), 1800, "local")
    assert report["cache_state_per_tick"] == "cold" and report["cache_ttl_seconds"] == 300
    assert report["est_input_tokens_per_tick"] == 225_000  # 180k at the 1.25x cold-call rate
    assert report["est_input_tokens_per_hour"] == 450_000
    assert "180k" in report["warning"] and "1800s" in report["warning"] and "300s" in report["warning"]
    zero_token, disposable, spacing = report["cheaper_alternatives"]
    assert "Zero tokens" in zero_token and "disposable" in disposable and "270s" in spacing


def test_the_same_tick_inside_a_one_hour_cache_is_a_cheap_read():
    report = assess_monitor(_anthropic("1h"), 1800, "local")
    assert report["cache_state_per_tick"] == "warm" and report["cache_ttl_seconds"] == 3600
    assert report["est_input_tokens_per_tick"] < 20_000
    assert report["warning"] is None


def test_frequent_warm_ticks_are_still_warned_when_they_outspend_a_full_reread_per_hour():
    report = assess_monitor(_anthropic("1h"), 60, "local")
    assert report["cache_state_per_tick"] == "warm"
    assert report["est_input_tokens_per_hour"] > report["context_tokens"]
    assert "warm cache" in report["warning"]


def test_a_subscription_route_is_quota_and_says_so():
    codex = build_profile(provider="openai-codex", model="gpt-6.2-sol", context_tokens=120_000)
    assert codex.cost_class == QUOTA and codex.cache_ttl_seconds == 1800
    assert assess_monitor(codex, 900, "local")["warning"] is None  # inside the 30-minute cache
    assert "subscription" in assess_monitor(codex, 3600, "local")["warning"]
    assert _anthropic(oauth=True).cost_class == QUOTA
    assert _anthropic(oauth=False).cost_class == PAID


def test_a_route_with_no_known_price_or_cache_is_treated_as_costly(monkeypatch):
    import agent.usage_pricing as pricing
    monkeypatch.setattr(pricing, "get_pricing_entry", lambda *a, **k: None)
    profile = build_profile(provider="omniroute", model="smart", context_tokens=50_000)
    assert profile.cost_class == UNKNOWN and profile.cache_ttl_seconds is None
    report = assess_monitor(profile, 120, "local")
    assert report["cache_state_per_tick"] == "cold" and report["est_input_tokens_per_tick"] == 50_000
    assert "no prompt cache" in report["warning"] and "make ticks rare" in report["cheaper_alternatives"][2]


def test_a_failing_price_lookup_never_breaks_the_estimate(monkeypatch):
    import agent.usage_pricing as pricing

    def boom(*args, **kwargs):
        raise RuntimeError("metadata endpoint down")
    monkeypatch.setattr(pricing, "get_pricing_entry", boom)
    assert build_profile(provider="omniroute", model="smart").cost_class == UNKNOWN


def test_unknown_context_size_is_assumed_and_disclosed():
    report = assess_monitor(_anthropic("5m", context=0), 1800, "local")
    assert report["context_tokens"] == 100_000
    assert "assuming 100k" in report["warning"]


def test_a_free_disposable_watcher_costs_nothing_and_a_paid_one_is_warned():
    main = _anthropic("5m")
    free = assess_monitor(main, 600, "disposable", watcher=_nvidia(context=0))
    assert free["runs_on"] == {"provider": "nvidia", "model": NEMOTRON}
    assert free["cost_class"] == FREE and free["warning"] is None and free["est_input_tokens_per_tick"] == 0
    inherited = assess_monitor(main, 600, "disposable")
    assert inherited["runs_on"]["provider"] == "anthropic"
    assert "monitor.watcher_provider" in inherited["warning"] and "watcher_model" in inherited["warning"]
    assert inherited["est_input_tokens_per_hour"] == 150_000


def test_a_discord_monitor_bills_no_model_call():
    report = assess_monitor(_anthropic("5m"), 60, "discord")
    assert report["cache_state_per_tick"] == "n/a" and report["est_input_tokens_per_tick"] == 0
    assert report["warning"] is None


def test_the_profile_is_read_from_the_live_agent_and_config():
    agent = SimpleNamespace(
        provider="anthropic", model=OPUS, base_url="https://api.anthropic.com", _cache_ttl="1h",
        _use_prompt_caching=True, _is_anthropic_oauth=True,
        context_compressor=SimpleNamespace(last_prompt_tokens=-1, last_real_prompt_tokens=142_000),
    )
    profile = profile_for_agent(agent, {})
    assert (profile.cost_class, profile.cache_ttl_seconds, profile.context_tokens) == (QUOTA, 3600, 142_000)
    assert profile.cache_write_multiplier == 2.0
    free = profile_for_agent(SimpleNamespace(provider="NVIDIA", model=NEMOTRON),
                             {"monitor": {"free_providers": ["nvidia"]}})
    assert free.cost_class == FREE and free.context_tokens == 0


def test_the_watcher_route_prefers_the_monitors_own_arguments_over_config():
    config = {"monitor": {"watcher_provider": "nvidia", "watcher_model": NEMOTRON, "free_providers": ["nvidia"]}}
    assert watcher_route(config) == ("nvidia", NEMOTRON)
    assert watcher_route(config, model="mistralai/mistral-large") == ("nvidia", "mistralai/mistral-large")
    assert watcher_route(config, provider="groq", model="gpt-oss") == ("groq", "gpt-oss")
    assert watcher_route({}) == (None, None)
    assert watcher_route({"monitor": {"watcher_provider": "", "watcher_model": ""}}) == (None, None)
    assert watcher_profile(config, "nvidia", NEMOTRON).cost_class == FREE
    assert watcher_profile(config, None, None) is None
