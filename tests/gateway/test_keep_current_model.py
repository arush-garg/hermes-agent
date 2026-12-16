"""``/keep <prompt>`` over the shared gateway: the classic CLI and Ink send ``keep_current_model`` with
``prompt.submit``; the owner commits it with the admission (``cli_turn_v1``) and runs that turn on the
model the session last ran instead of restoring the primary.

The field used to be unknown to the canonical owner, and the classic CLI only set a flag on its local
proxy agent, so a ``/keep`` turn ran on the restored primary (or a fresh agent built on it).
"""
import json
import threading
from types import SimpleNamespace

import pytest

from tests.gateway.test_surface_admission import _authority


@pytest.mark.asyncio
async def test_keep_current_model_is_admitted_with_its_own_turn(tmp_path, monkeypatch):
    from gateway.session_cli_turn import cli_turn
    from gateway.session_controls import AuthorityConnection
    from gateway.session_authority import admission_row
    from gateway.session_persistence import authority_persistence

    seen = []

    async def answer(event):
        seen.append((event.text, cli_turn(event.message_id)))
        return 'ok'
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        for rid, extra in (('kept', {'keep_current_model': True}), ('plain', {})):
            reply = await connection.dispatch({'id': 2, 'method': 'prompt.submit', 'params': {
                'session_id': 's', 'submission_id': rid, 'text': rid, **extra}})
            assert reply.get('result', {}).get('status') == 'queued', reply
            await authority.sessions['s'].task
        refused = await connection.dispatch({'id': 3, 'method': 'prompt.submit', 'params': {
            'session_id': 's', 'submission_id': 'bad', 'text': 'x', 'keep_current_model': 'yes'}})
        assert refused['error']['message'] == 'invalid_params', refused
    finally:
        await connection.close()
    rows = {row['request_id']: row for row in (admission_row(r) for r in authority_persistence(authority).admissions.list(session_id='s', pending_only=False))}
    assert rows['kept']['payload']['cli_turn_v1'] == {'keep_current_model': True}
    assert 'cli_turn_v1' not in rows['plain']['payload']
    assert 'bad' not in rows
    assert seen == [('kept', {'keep_current_model': True}), ('plain', {})]


@pytest.mark.asyncio
async def test_owner_advertises_keep_current_model(tmp_path, monkeypatch):
    """Clients can tell an owner that takes ``keep_current_model`` from one whose closed submit params
    would refuse it."""
    from gateway.session_controls import AuthorityConnection
    from tests.gateway.test_local_source_labels import _authority as _labels_authority
    from tui_gateway.contracts.registry import CANONICAL_METHODS
    authority, _store = await _labels_authority(tmp_path, monkeypatch)
    monkeypatch.setenv('HERMES_HOME', authority.profile_id)
    conn = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: None), {'user_id': 'owner'})
    try:
        described = await conn.dispatch({'id': 0, 'method': 'runtime.describe', 'params': {}})
        assert 'keep-current-model-v1' in described['result']['capabilities']
        assert 'keep_current_model' in CANONICAL_METHODS['prompt.submit'].params.model_fields
    finally:
        await conn.close()
        authority.persistence.close()


class _Db:
    def __init__(self, row):
        self.row = row

    def get_session(self, session_id):
        return dict(self.row) if session_id == 'local-s' else None


def _turn(row, *, cached=None):
    runner = SimpleNamespace(_session_db=SimpleNamespace(_db=_Db(row)), _agent_cache_lock=threading.Lock(),
                             _agent_cache={} if cached is None else {'agent:main:local:dm:local-s': (cached, 'sig', 3, 'local-s')})
    ctx = SimpleNamespace(inbound_message_id='adm-1', session_id='local-s', session_key='agent:main:local:dm:local-s',
                          user_config={})
    return SimpleNamespace(_runner=runner, _ctx=ctx)


_NVIDIA_ROW = {'model': 'nvidia/nemotron-3.5-super-vl-120b-a12b', 'model_config': json.dumps({'gateway_runtime': {
    'provider': 'nvidia', 'base_url': 'https://integrate.api.nvidia.com/v1', 'api_mode': 'chat_completions',
    'fallback_active': False}})}
_PRIMARY = ('claude-opus-5-5', {'provider': 'anthropic', 'base_url': 'https://api.anthropic.com'})


@pytest.fixture
def swaps(monkeypatch):
    calls = []

    def one_turn_runtime(override, model, runtime_kwargs, config):
        calls.append(override)
        return override['model'], {**runtime_kwargs, 'provider': override.get('provider')}
    monkeypatch.setattr('gateway.session_cli_turn.one_turn_runtime', one_turn_runtime)
    return calls


def test_keep_runs_the_route_the_session_last_ran_when_its_agent_is_gone(swaps):
    """The reported session: the turn before fell back to nvidia, the cached agent was evicted
    (idle TTL), and the /keep turn was rebuilt on the primary."""
    from gateway.session_cli_turn import cli_turn_scope, keep_turn_route
    with cli_turn_scope('adm-1', {'keep_current_model': True}):
        model, runtime = keep_turn_route(_turn(_NVIDIA_ROW), None, *_PRIMARY)
    assert swaps == [{'model': 'nvidia/nemotron-3.5-super-vl-120b-a12b', 'provider': 'nvidia'}]
    assert (model, runtime['provider']) == ('nvidia/nemotron-3.5-super-vl-120b-a12b', 'nvidia')


def test_keep_reuses_a_cached_agent_still_on_its_fallback(swaps):
    """A cached agent that fell back carries the primary's cache signature: the route stays the
    primary's (the agent is reused, its prompt cache kept) and the pin keeps it on the fallback."""
    from gateway.session_cli_turn import cli_turn_scope, keep_turn_route
    agent = SimpleNamespace(model='nvidia/nemotron-3.5-super-vl-120b-a12b', provider='nvidia', requested_provider='nvidia',
                            base_url='https://integrate.api.nvidia.com/v1', _fallback_activated=True)
    with cli_turn_scope('adm-1', {'keep_current_model': True}):
        assert keep_turn_route(_turn(_NVIDIA_ROW, cached=agent), None, *_PRIMARY) == _PRIMARY
    assert swaps == []


@pytest.mark.parametrize('committed,row', [
    ({}, _NVIDIA_ROW),  # no /keep
    ({'keep_current_model': True, 'model_override': {'model': 'x'}}, _NVIDIA_ROW),  # /model --once wins
    ({'keep_current_model': True}, {'model': 'claude-opus-5-5',
                                    'model_config': json.dumps({'gateway_runtime': {'provider': 'anthropic'}})}),
    ({'keep_current_model': True}, {'model': None, 'model_config': None}),  # nothing recorded yet
])
def test_keep_leaves_the_route_alone_otherwise(swaps, committed, row):
    from gateway.session_cli_turn import cli_turn_scope, keep_turn_route
    with cli_turn_scope('adm-1', committed):
        assert keep_turn_route(_turn(row), None, *_PRIMARY) == _PRIMARY
    assert swaps == []


def test_keep_pin_stops_the_primary_restore_for_that_run_only():
    """The real ``restore_primary_runtime`` sees the pin during the /keep run and stays on the
    fallback; the pin is gone afterwards, also when the run raised before consuming it."""
    from agent.agent_runtime_helpers import restore_primary_runtime
    from gateway.session_cli_turn import cli_turn_scope, keep_pin
    agent = SimpleNamespace(_fallback_activated=True, _fallback_index=2, model='nvidia/x', provider='nvidia')
    turn = _turn(_NVIDIA_ROW)
    with cli_turn_scope('adm-1', {'keep_current_model': True}):
        with keep_pin(turn, agent):
            assert restore_primary_runtime(agent) is False
        assert agent._keep_on_fallback_this_turn is False and agent.model == 'nvidia/x'
        with pytest.raises(RuntimeError), keep_pin(turn, agent):
            raise RuntimeError('preflight failed')
        assert agent._keep_on_fallback_this_turn is False
    with cli_turn_scope('adm-2', {'keep_current_model': True}), keep_pin(turn, agent):  # another admission's fields
        assert not getattr(agent, '_keep_on_fallback_this_turn', False)
