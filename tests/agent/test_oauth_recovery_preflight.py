"""Forced preflight compression when fallback recovery restores an OAuth primary."""

from types import SimpleNamespace

import pytest

from agent import agent_runtime_helpers as arh
from agent import turn_context as tc
from agent import turn_context_compaction as tcc
from agent import turn_preflight as tp
from agent.turn_context_compaction import CompactionOutcome
from agent.turn_preflight import PreflightGateVerdict, run_preflight_compression


class _Stop(Exception):
    pass


def _compressor(**overrides):
    base = dict(
        protect_first_n=1, protect_last_n=1, threshold_tokens=10_000, context_length=100_000,
        summary_target_ratio=0.2, should_compress=lambda _tokens: False,
        should_defer_preflight_to_real_usage=lambda _tokens: False,
        get_active_compression_failure_cooldown=lambda: None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _messages():
    return [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "middle"},
        {"role": "user", "content": "hi"},
    ]


def test_route_uses_oauth_detects_anthropic_oauth_and_api_key_routes():
    assert arh.route_uses_oauth(
        SimpleNamespace(_is_anthropic_oauth=True, provider="anthropic", _credential_pool=None)
    ) is True
    assert arh.route_uses_oauth(
        SimpleNamespace(_is_anthropic_oauth=False, provider="nvidia", _credential_pool=None)
    ) is False


def test_route_uses_oauth_detects_profile_and_pool_auth_type():
    assert arh.route_uses_oauth(
        SimpleNamespace(_is_anthropic_oauth=False, provider="openai-codex", _credential_pool=None)
    ) is True
    entry = SimpleNamespace(id="e1", auth_type="oauth")
    pool = SimpleNamespace(entries=lambda: [entry], entry_id_for_api_key=lambda _key: "e1")
    assert arh.route_uses_oauth(
        SimpleNamespace(
            _is_anthropic_oauth=False, provider="custom:oauth-plugin", api_key="tok",
            _credential_pool_entry_id=None, _credential_pool=pool,
        )
    ) is True
    api_entry = SimpleNamespace(id="e1", auth_type="api_key")
    api_pool = SimpleNamespace(entries=lambda: [api_entry], entry_id_for_api_key=lambda _key: "e1")
    assert arh.route_uses_oauth(
        SimpleNamespace(
            _is_anthropic_oauth=False, provider="nvidia", api_key="nvapi-key",
            _credential_pool_entry_id=None, _credential_pool=api_pool,
        )
    ) is False


def test_restore_marks_oauth_recovery_only_for_real_fallback(monkeypatch):
    import agent.route_binding as rb
    import agent.fallback_cooldown as fc

    monkeypatch.setattr(fc, "_is_entitlement_rejected", lambda *a, **k: False)
    monkeypatch.setattr(arh, "_primary_quota_reopened_early", lambda *a, **k: False)
    monkeypatch.setattr(arh, "_primary_reset_gate_blocks", lambda *a, **k: (False, None, None))
    monkeypatch.setattr(rb, "reinstall_primary_runtime", lambda *a, **k: None)
    monkeypatch.setattr(arh, "route_uses_oauth", lambda _agent: True)

    def _agent(fallback_active):
        return SimpleNamespace(
            _fallback_activated=True, _keep_on_fallback_this_turn=False,
            _primary_runtime={"model": "m", "provider": "anthropic",
                              "base_url": "https://api.anthropic.com"},
            _rate_limited_until=0, _provider_fallback_active=fallback_active,
            _provider_fallback_route=("nvidia/nemotron", "nvidia"),
            _emit_diagnostic_status=lambda _msg: None,
            model="nvidia/nemotron", provider="nvidia", log_prefix="",
        )

    agent = _agent(True)
    assert arh.restore_primary_runtime(agent) is True
    assert agent._oauth_recovery_preflight_pending is True

    temporary = _agent(False)
    assert arh.restore_primary_runtime(temporary) is True
    assert temporary._oauth_recovery_preflight_pending is False


def test_turn_start_oauth_recovery_forces_compression_below_threshold(monkeypatch):
    calls = []

    def fake_compress(messages, system, **kwargs):
        calls.append(kwargs)
        raise _Stop()

    compressor = _compressor()
    agent = SimpleNamespace(
        compression_enabled=True, context_compressor=compressor, model="claude-opus-5-5",
        session_id="s1", max_compression_attempts=3,
        _oauth_recovery_preflight_pending=True, _emit_status=lambda _msg: None,
        _clear_context_overflow_warn=lambda: None, _compress_context=fake_compress,
        api_mode="anthropic_messages", tools=None,
    )
    monkeypatch.setattr(tc, "_preflight_request_tokens", lambda *a, **k: 500)
    out = CompactionOutcome(
        messages=_messages(), active_system_prompt="sys", conversation_history=None,
        current_turn_user_idx=2,
    )
    with pytest.raises(_Stop):
        tcc._preflight_compression(agent, out, "sys", "hi", "task")
    assert len(calls) == 1
    assert calls[0]["task_id"] == "task"
    assert calls[0]["trigger"] == "turn_start_threshold"
    assert calls[0]["force"] is True
    assert agent._oauth_recovery_preflight_pending is False


def test_turn_start_without_oauth_recovery_keeps_normal_threshold(monkeypatch):
    calls = []

    def fake_compress(messages, system, **kwargs):
        calls.append(kwargs)
        return messages, system

    agent = SimpleNamespace(
        compression_enabled=True, context_compressor=_compressor(), model="claude-opus-5-5",
        session_id="s1", max_compression_attempts=3,
        _oauth_recovery_preflight_pending=False, _emit_status=lambda _msg: None,
        _clear_context_overflow_warn=lambda: None, _compress_context=fake_compress,
        api_mode="anthropic_messages", tools=None,
    )
    monkeypatch.setattr(tc, "_preflight_request_tokens", lambda *a, **k: 500)
    out = CompactionOutcome(
        messages=_messages(), active_system_prompt="sys", conversation_history=None,
        current_turn_user_idx=2,
    )
    tcc._preflight_compression(agent, out, "sys", "hi", "task")
    assert calls == []


def test_pre_api_oauth_recovery_forces_compression_below_threshold(monkeypatch):
    calls = []

    def fake_compress(messages, system, **kwargs):
        calls.append(kwargs)
        raise _Stop()

    compressor = _compressor(
        get_active_compression_failure_cooldown=lambda: {"remaining_seconds": 100.0},
    )
    agent = SimpleNamespace(
        compression_enabled=True, context_compressor=compressor, model="claude-opus-5-5",
        session_id="s1", max_compression_attempts=3,
        _oauth_recovery_preflight_pending=True, _emit_status=lambda _msg: None,
        _compress_context=fake_compress, _request_pressure_anchored=False,
    )
    monkeypatch.setattr(tp, "ensure_compression_feasibility_checked", lambda *a, **k: None)
    verdict = PreflightGateVerdict(
        action="fallthrough", pending_moa_prepared_request=None, messages=_messages(),
        active_system_prompt="sys", conversation_history=None, api_call_count=1,
        compression_attempts=0, final_response=None, failed=False, _turn_exit_reason=None,
        _compression_timeout_exhausted=False, _preflight_compression_blocked=False,
        _provider_overflow_recovery_pending=False, _last_preflight_pressure=None,
    )
    with pytest.raises(_Stop):
        run_preflight_compression(
            agent, verdict, compressor=compressor, request_pressure_tokens=500,
            provider_overflow_preflight=False, defer_preflight=lambda _tokens: True,
            moa_prepared_request=None, system_message="sys", user_message="hi",
            max_compression_attempts=3, effective_task_id="task",
        )
    assert len(calls) == 1
    assert calls[0]["task_id"] == "task"
    assert calls[0]["trigger"] == "pre_api"
    assert calls[0]["force"] is True
    assert agent._oauth_recovery_preflight_pending is False
