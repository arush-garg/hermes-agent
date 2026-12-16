"""Peer messages reach sessions the gateway serves (the shared ``local`` platform).

Before the gateway-side receiver existed, a CLI/TUI/desktop conversation hosted by the gateway
never published peer presence, so every ``sessions_peers`` send to it was refused with "target is
not running a peer-messaging-capable Hermes build". Real GatewayRunner, SessionAuthority, local
session and FIFO drain over SQLite; the turn body is a stand-in.
"""
import asyncio
import json
import threading

import pytest

from tests.waiting import async_wait_until

PEER = "local-peer00000001"


def _bare_agent():
    """A real AIAgent whose ``steer`` frames peer messages (no model, no tools)."""
    from run_agent import AIAgent
    agent = object.__new__(AIAgent)
    agent._pending_steer = None
    agent._pending_peer_steer = None
    agent._pending_steer_lock = threading.Lock()
    agent._turn_user_intervened = False
    agent.interrupt = lambda *a, **k: None
    return agent


async def _local_gateway(tmp_path, monkeypatch, config_yaml=None):
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from hermes_state import SessionDB
    from tools import peer_inbox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    peer_inbox._presence_cache.clear()
    if config_yaml:
        (tmp_path / "config.yaml").write_text(config_yaml)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    db = SessionDB(tmp_path / "state.db")
    runner.session_store._db = runner._session_db = db
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner", db=db)
    monkeypatch.setattr(runner, "_running", True, raising=False)
    viewer = SessionActor("test-owner", "default", frozenset(
        {"session:create", "session:submit", "session:read", "session:approve"}), "viewer")
    ref = create_local_session(authority, viewer, dict(request_id="cli", source="cli", model="fixture", toolsets=[]))
    snapshot = await authority.attach(viewer, ref)
    return runner, authority, db, viewer, ref, snapshot


async def _typed(authority, viewer, ref, text):
    from gateway.session_contract import Submission
    await authority.submit(viewer, Submission(f"typed-{text}", ref, {"text": text}, "queue"))


def _post(to, body="hello from a peer"):
    from tools import peer_inbox
    posted = peer_inbox.post(to, from_session_id=PEER, from_title="Peer session", from_cwd="/peer", body=body)
    assert posted["status"] == "queued", posted
    return posted["message_id"]


@pytest.mark.asyncio
async def test_busy_gateway_session_publishes_presence_and_takes_a_peer_steer(tmp_path, monkeypatch):
    from agent.prompt_builder import PEER_MARKER_PREFIX
    from gateway.peer_inbox_receiver import GatewayPeerInboxReceiver
    from tools import peer_inbox

    runner, authority, db, viewer, ref, _ = await _local_gateway(tmp_path, monkeypatch)
    live = authority.sessions[ref.session_id]
    agent, running, finish, turns = _bare_agent(), asyncio.Event(), asyncio.Event(), []

    async def answer(event):
        turns.append(event.text)
        runner._session_state(live.route).turn.agent = agent
        running.set()
        await finish.wait()
        return "ok"
    monkeypatch.setattr(runner, "_handle_message", answer)
    try:
        await _typed(authority, viewer, ref, "long task")
        await asyncio.wait_for(running.wait(), 10)
        receiver = GatewayPeerInboxReceiver(runner)
        await receiver.tick()
        presence = peer_inbox.read_presence(ref.session_id)
        assert presence is not None, "a gateway-served session must publish presence under its session id"
        assert presence["surface"] == "gateway:local" and presence["busy"] is True
        assert peer_inbox.read_presence(live.route) is None, "never under the route key"

        message_id = _post(ref.session_id)
        assert await receiver.tick() == {ref.session_id: "delivered_steer"}
        assert agent._pending_peer_steer.startswith(PEER_MARKER_PREFIX)
        assert "hello from a peer" in agent._pending_peer_steer and PEER in agent._pending_peer_steer
        assert peer_inbox.get_receipt(ref.session_id, message_id)["outcome"] == "delivered_steer"
    finally:
        finish.set()
        db.close()
    assert turns == ["long task"], "a steered peer message must not also start a turn"


@pytest.mark.asyncio
async def test_idle_gateway_session_starts_a_turn_with_the_framed_message(tmp_path, monkeypatch):
    from agent.prompt_builder import PEER_MARKER_PREFIX
    from gateway.peer_inbox_receiver import GatewayPeerInboxReceiver
    from tools import peer_inbox

    runner, authority, db, viewer, ref, _ = await _local_gateway(tmp_path, monkeypatch)
    turns = []

    async def answer(event):
        turns.append(event.text)
        return "ok"
    monkeypatch.setattr(runner, "_handle_message", answer)
    try:
        await _typed(authority, viewer, ref, "first")
        await async_wait_until(lambda: turns, timeout=10, what="the typed turn")
        receiver = GatewayPeerInboxReceiver(runner)
        await async_wait_until(lambda: runner._running_agents.get(authority.sessions[ref.session_id].route) is None,
                               timeout=10, what="the turn to settle")
        await receiver.tick()
        assert peer_inbox.read_presence(ref.session_id)["busy"] is False

        message_id = _post(ref.session_id, body="/new please")
        assert await receiver.tick() == {ref.session_id: "delivered_turn"}
        assert peer_inbox.get_receipt(ref.session_id, message_id)["outcome"] == "delivered_turn"
        await async_wait_until(lambda: len(turns) >= 2, timeout=10, what="the peer wake turn")
    finally:
        db.close()
    woke = turns[1]
    assert woke.startswith(PEER_MARKER_PREFIX), "framed as a peer message, never a slash command"
    assert "/new please" in woke and "NOT by the user" in woke


@pytest.mark.asyncio
async def test_inbound_refuse_publishes_a_refusing_presence(tmp_path, monkeypatch):
    from gateway.peer_inbox_receiver import GatewayPeerInboxReceiver
    from tools import peer_inbox

    runner, _authority, db, _viewer, ref, _ = await _local_gateway(
        tmp_path, monkeypatch, config_yaml="peer_messaging:\n  inbound: refuse\n")
    try:
        await GatewayPeerInboxReceiver(runner).tick()
        assert peer_inbox.read_presence(ref.session_id)["inbound"] == "refuse"
        refused = peer_inbox.post(ref.session_id, from_session_id=PEER, from_title="", from_cwd="", body="hi")
    finally:
        db.close()
    assert refused == {"status": "refused", "reason": "target session is not accepting peer messages"}


@pytest.mark.asyncio
async def test_disabled_peer_messaging_publishes_nothing(tmp_path, monkeypatch):
    from gateway.peer_inbox_receiver import GatewayPeerInboxReceiver
    from tools import peer_inbox

    runner, _authority, db, _viewer, ref, _ = await _local_gateway(
        tmp_path, monkeypatch, config_yaml="peer_messaging:\n  enabled: false\n")
    try:
        await GatewayPeerInboxReceiver(runner).tick()
        assert peer_inbox.read_presence(ref.session_id) is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_presence_is_cleared_when_the_gateway_stops(tmp_path, monkeypatch):
    from gateway.peer_inbox_receiver import peer_inbox_receiver_watcher
    from tools import peer_inbox

    runner, _authority, db, _viewer, ref, _ = await _local_gateway(tmp_path, monkeypatch)
    try:
        task = asyncio.create_task(peer_inbox_receiver_watcher(runner, interval=0.05))
        await async_wait_until(lambda: peer_inbox.read_presence(ref.session_id) is not None, timeout=10,
                               what="the receiver to publish presence")
        task.cancel()  # what gateway shutdown does to every supervised background task
        with pytest.raises(asyncio.CancelledError):
            await task
        assert peer_inbox.read_presence(ref.session_id) is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_presence_is_cleared_when_the_conversation_closes(tmp_path, monkeypatch):
    from gateway.peer_inbox_receiver import GatewayPeerInboxReceiver
    from tools import peer_inbox

    runner, authority, db, viewer, ref, snapshot = await _local_gateway(tmp_path, monkeypatch)
    try:
        receiver = GatewayPeerInboxReceiver(runner)
        await receiver.tick()
        assert peer_inbox.read_presence(ref.session_id) is not None
        await authority.detach(viewer, snapshot.subscription_id)
        await receiver.tick()
        assert peer_inbox.read_presence(ref.session_id) is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_a_peer_send_from_the_tool_is_delivered_end_to_end(tmp_path, monkeypatch):
    """The sender's tool call waits for the receipt the gateway receiver writes."""
    from gateway.peer_inbox_receiver import peer_inbox_receiver_watcher
    from tools import session_peers_tool

    runner, authority, db, viewer, ref, _ = await _local_gateway(tmp_path, monkeypatch)
    turns = []

    async def answer(event):
        turns.append(event.text)
        return "ok"
    monkeypatch.setattr(runner, "_handle_message", answer)
    monkeypatch.setattr(session_peers_tool, "SEND_WAIT_SECONDS", 10.0)
    task = asyncio.create_task(peer_inbox_receiver_watcher(runner, interval=0.05))
    try:
        await _typed(authority, viewer, ref, "first")
        await async_wait_until(lambda: turns, timeout=10, what="the typed turn")
        sent = json.loads(await asyncio.to_thread(
            session_peers_tool.handle_sessions_peers,
            {"action": "send", "to": ref.session_id[-6:], "message": "status?"}, session_id=PEER))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        db.close()
    assert sent["status"] == "delivered" and sent["to"] == ref.session_id, sent
