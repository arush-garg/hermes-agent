"""``add_monitor`` ticks reach the conversation that created them.

In a gateway session the tick must wake an idle session with a new turn and steer a running one;
before this, ticks looked for an in-process agent registered nowhere, found none and disabled the
monitor silently, so no tick was ever injected. Real GatewayRunner, DiscordAdapter, SessionAuthority
and FIFO drain over SQLite; the turn and its agent are stand-ins. The tool is driven through the
registry with the session context a gateway turn binds.
"""
import asyncio
import json
import weakref

import pytest

from tests.waiting import async_wait_until, wait_until


async def _gateway(monkeypatch):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from plugins.platforms.discord.adapter import DiscordAdapter

    monkeypatch.setenv('DISCORD_ALLOWED_USERS', '42')
    runner = GatewayRunner(GatewayConfig())
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token='fixture-token', typing_indicator=False))

    async def send(chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=True, message_id='sent')
    monkeypatch.setattr(adapter, 'send', send)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: adapter}
    await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    # What start() publishes: the serving runner and its loop, read by tools on worker threads.
    import gateway.run as gateway_run
    monkeypatch.setattr(gateway_run, '_gateway_runner_ref', weakref.ref(runner))
    monkeypatch.setattr(runner, '_gateway_loop', asyncio.get_running_loop(), raising=False)
    monkeypatch.setattr(runner, '_running', True, raising=False)
    return runner, adapter


def _add_monitor(key, session_id, message, **extra):
    """Call add_monitor through the registry inside the session context a Discord DM turn binds."""
    from gateway.session_context import clear_session_vars, set_session_vars
    from tools.registry import registry
    import tools.monitor_tool  # registers the tool

    tokens = set_session_vars(platform='discord', chat_id='42', chat_type='dm', user_id='42',
                              session_key=key, session_id=session_id)
    try:
        result = registry.dispatch('add_monitor', {'message': message, 'interval_seconds': 1, **extra},
                                   session_id=session_id)
    finally:
        clear_session_vars(tokens)
    return json.loads(result) if isinstance(result, str) else result


def _clear_monitors(session_id):
    from tools.monitor_tool import handle_delete_monitors
    handle_delete_monitors({}, session_id=session_id)


@pytest.mark.asyncio
async def test_a_tick_wakes_an_idle_gateway_session(monkeypatch):
    from gateway.platforms.event import MessageEvent
    from gateway.session_results import execution_result

    runner, adapter = await _gateway(monkeypatch)
    source = adapter.build_source(chat_id='42', chat_type='dm', user_id='42')
    key = runner.session_store._generate_session_key(source)
    executed = []

    async def turn(event, source, quick_key, run_generation):
        executed.append((event.text, runner.session_store.peek_session_id(quick_key)))
        captured = execution_result.get()
        if captured is not None:
            captured['result'] = {'final_response': 'reply', 'messages': []}
        return 'reply'
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)
    await adapter.handle_message(MessageEvent(text='start the pilots', source=source, message_id='A'))
    await async_wait_until(lambda: executed, timeout=10, what='the human turn')
    sid = runner.session_store.peek_session_id(key)

    result = _add_monitor(key, sid, 'check the pilots', ticks=2)
    try:
        assert result.get('success'), result
        await async_wait_until(lambda: sum('check the pilots' in text for text, _ in executed) >= 2,
                               timeout=20, what='both monitor ticks to start turns')
    finally:
        _clear_monitors(sid)
    ticks = [(text, ran_in) for text, ran_in in executed if 'check the pilots' in text]
    assert all(ran_in == sid for _, ran_in in ticks), ticks
    assert '#1/2' in ticks[0][0] and '#2/2' in ticks[1][0], ticks


@pytest.mark.asyncio
async def test_a_tick_steers_a_running_turn_instead_of_queueing_one(monkeypatch):
    from gateway.platforms.event import MessageEvent
    from gateway.session_results import execution_result

    runner, adapter = await _gateway(monkeypatch)
    source = adapter.build_source(chat_id='42', chat_type='dm', user_id='42')
    key = runner.session_store._generate_session_key(source)
    running, finish = asyncio.Event(), asyncio.Event()
    executed = []

    class Agent:
        def __init__(self):
            self.steered = []

        def steer(self, text):
            self.steered.append(text)
            return True

        def interrupt(self, *args, **kwargs):
            pass
    agent = Agent()

    async def turn(event, source, quick_key, run_generation):
        executed.append(event.text)
        runner._session_state(quick_key).turn.agent = agent
        running.set()
        await finish.wait()
        captured = execution_result.get()
        if captured is not None:
            captured['result'] = {'final_response': 'reply', 'messages': []}
        return 'reply'
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)
    await adapter.handle_message(MessageEvent(text='long task', source=source, message_id='A'))
    await asyncio.wait_for(running.wait(), 10)
    sid = runner.session_store.peek_session_id(key)

    result = _add_monitor(key, sid, 'check the pilots', ticks=1)
    try:
        assert result.get('success'), result
        await async_wait_until(lambda: agent.steered, timeout=20, what='the tick to steer the running turn')
    finally:
        _clear_monitors(sid)
        finish.set()
    assert 'check the pilots' in agent.steered[0]
    assert executed == ['long task'], 'a steered tick must not also queue a turn'


@pytest.mark.asyncio
async def test_a_tick_wakes_an_idle_local_cli_session(tmp_path, monkeypatch):
    """The CLI/TUI surface: a local session hosted by the gateway's SessionAuthority."""
    import gateway.run as gateway_run
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_context import clear_session_vars, set_session_vars
    from gateway.session_contract import SessionActor, Submission
    from gateway.session_local import create_local_session
    from hermes_state import SessionDB
    from tools.registry import registry
    import tools.monitor_tool  # registers the tool

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    db = SessionDB(tmp_path / "state.db")
    runner.session_store._db = runner._session_db = db
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner", db=db)
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", weakref.ref(runner))
    monkeypatch.setattr(runner, "_gateway_loop", asyncio.get_running_loop(), raising=False)
    monkeypatch.setattr(runner, "_running", True, raising=False)
    turns = []

    async def answer(event):
        turns.append(event.text)
        return "ok"
    monkeypatch.setattr(runner, "_handle_message", answer)
    sid = None
    try:
        viewer = SessionActor("test-owner", "default", frozenset(
            {"session:create", "session:submit", "session:read", "session:approve"}), "viewer")
        ref = create_local_session(authority, viewer, dict(request_id="cli", source="cli", model="fixture",
                                                          toolsets=[]))
        live = authority.sessions[ref.session_id]
        await authority.attach(viewer, ref)
        await authority.submit(viewer, Submission("typed", ref, {"text": "start the pilots"}, "queue"))
        await async_wait_until(lambda: turns, timeout=10, what="the typed turn")
        # The id the turn's agent passes the tool: the local session's own id.
        sid = ref.session_id
        src = live.source
        tokens = set_session_vars(platform=src.platform.value, chat_id=src.chat_id,
                                  chat_type=str(src.chat_type or ""), user_id=str(src.user_id or ""),
                                  session_key=live.route, session_id=sid)
        try:
            result = json.loads(registry.dispatch(
                "add_monitor", {"message": "check the pilots", "interval_seconds": 1, "ticks": 1},
                session_id=sid))
        finally:
            clear_session_vars(tokens)
        assert result.get("success"), result
        await async_wait_until(lambda: any("check the pilots" in t for t in turns), timeout=20,
                               what="the monitor tick to start a local turn")
    finally:
        if sid:
            _clear_monitors(sid)
        db.close()


def test_outside_the_gateway_a_tick_steers_the_registered_agent():
    from tools.monitor_tool import register_agent, unregister_agent
    from tools.registry import registry

    class Agent:
        steered = []

        def steer(self, text):
            self.steered.append(text)
            return True
    agent = Agent()
    register_agent('in-process-session', agent)
    try:
        result = json.loads(registry.dispatch(
            'add_monitor', {'message': 'poll the build', 'interval_seconds': 1, 'ticks': 1},
            session_id='in-process-session'))
        assert result.get('success'), result
        wait_until(lambda: agent.steered, timeout=10, what='the tick to steer the agent')
    finally:
        unregister_agent('in-process-session')
    assert 'poll the build' in agent.steered[0]


def test_add_monitor_refuses_a_session_nothing_can_deliver_to():
    from tools.registry import registry
    import tools.monitor_tool  # registers the tool

    result = json.loads(registry.dispatch(
        'add_monitor', {'message': 'poll', 'interval_seconds': 1}, session_id='no-such-session'))
    assert 'error' in result
