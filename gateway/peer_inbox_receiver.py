"""Gateway-side receiver for cross-session peer messages (tools/peer_inbox.py).

Sessions the gateway serves (the shared ``local`` platform the CLI, TUI and desktop attach to) run
inside this process, so neither the classic-CLI poller (hermes_cli/cli_peer_inbox.py) nor the TUI
poller (tui_gateway/session_notifications.py) serves them: without this module they never publish
presence and every ``sessions_peers`` send to them is refused.

One supervised task ticks every second. For each live local conversation (a viewer attached) it
heartbeats presence under the conversation's SESSION id (the logical owner peers see and state.db
uses, never the route key) with surface ``gateway:local``, and delivers at most one queued message:

* a turn is running → ``agent.steer(body, sender=...)``, PEER-framed by the agent (no user authority);
* idle → the framed message is admitted as a producer wake through ``admit_route_wake``, the same
  path ``add_monitor`` ticks use (gateway/monitor_wake.py), so it never reaches slash dispatch.

A message is claimed only once delivery will be attempted (at-most-once); a window where it cannot
be (agent still building, compression in flight, estop, drain) leaves it queued for the next tick.
Messaging-platform conversations (Telegram, Discord, ...) are left out on purpose: an idle wake there
would answer a peer's message into a human chat, and their peers cannot address them by session id.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

POLL_SECONDS = 1.0
PRODUCER = "peer-message"
SURFACE_PREFIX = "gateway:"
_META_REFRESH_SECONDS = 30.0
_SETTINGS_REFRESH_SECONDS = 10.0
_WARN_INTERVAL_S = 60.0

DELIVERED_STEER = "delivered_steer"
DELIVERED_TURN = "delivered_turn"
FAILED = "failed"


@dataclass(frozen=True)
class Conversation:
    """One live gateway conversation that can receive peer messages."""
    home: Path
    session_id: str
    route: dict
    authority: Any


@contextlib.contextmanager
def _home_scope(home: Path):
    """Bind *home* for path resolution in a worker thread (tools/peer_inbox.py reads
    ``get_hermes_home()``): a secondary profile's inbox lives under its own home."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(str(home))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def _authorities(runner) -> list:
    registry = getattr(runner, "session_authorities", None)
    if registry is not None:
        return registry.serving()
    authority = getattr(runner, "session_authority", None)
    return [authority] if authority is not None else []


def live_conversations(runner) -> list[Conversation]:
    """Local conversations with an attached viewer, across every served profile (loop thread)."""
    from gateway.config import Platform
    out = []
    for authority in _authorities(runner):
        home = Path(authority.persistence.scope.profile_dir)
        closing = getattr(authority, "pending_closes", {}) or {}
        for sid, live in list(authority.sessions.items()):
            source = live.source
            if (source is None or getattr(source, "platform", None) != Platform.LOCAL or live.detached
                    or not live.subscribers or sid in closing):
                continue
            route = {"session_key": live.route, "platform": Platform.LOCAL.value,
                     "chat_id": str(source.chat_id or ""), "chat_type": str(source.chat_type or ""),
                     "user_id": str(source.user_id or "")}
            out.append(Conversation(home, sid, route, authority))
    return out


def _running_entry(runner, conv: Conversation):
    """The ``_running_agents`` value of the conversation's running turn (agent or the build
    sentinel), or None when it is idle."""
    from gateway.session_detached import running_key
    running = getattr(runner, "_running_agents", None) or {}
    return running.get(running_key(runner, conv.route["session_key"], conv.session_id))


def _sender(env: dict) -> dict:
    return {"session_id": env.get("from_session_id") or "", "title": env.get("from_title") or ""}


async def _inbox(home: Path, fn, *args):
    def call():
        with _home_scope(home):
            return fn(*args)
    return await asyncio.to_thread(call)


async def _complete(home: Path, sid: str, env: dict, outcome: str, detail: str = "") -> str:
    from tools import peer_inbox
    await _inbox(home, peer_inbox.complete, sid, env["id"], outcome, detail)
    return outcome


class GatewayPeerInboxReceiver:
    """Presence + delivery for every live gateway conversation; one instance per runner."""

    def __init__(self, runner):
        self.runner = runner
        self._published: dict[tuple[str, str], Path] = {}
        self._meta: dict[tuple[str, str], tuple[str, str, float]] = {}
        self._settings: dict[str, tuple[tuple[bool, str], float]] = {}
        self._warned_at = -_WARN_INTERVAL_S
        self._suppressed = 0

    # -- lifecycle ------------------------------------------------------------------------------
    async def run(self, interval: float = POLL_SECONDS) -> None:
        try:
            while getattr(self.runner, "_running", False):
                await self._guarded_tick()
                await asyncio.sleep(interval)
        finally:
            self.clear_all()

    def clear_all(self) -> None:
        """Drop every presence this receiver published (gateway stop, task cancellation)."""
        for key in list(self._published):
            self._clear(key)

    def _clear(self, key: tuple[str, str]) -> None:
        from tools import peer_inbox
        home = self._published.pop(key, None)
        self._meta.pop(key, None)
        if home is None:
            return
        try:
            with _home_scope(home):
                peer_inbox.clear_presence(key[1])
        except Exception:
            logger.debug("peer presence clear failed for %s", key[1], exc_info=True)

    async def _guarded_tick(self) -> None:
        try:
            await self.tick()
            self._suppressed = 0
        except asyncio.CancelledError:
            raise
        except Exception:
            now = time.monotonic()
            if now - self._warned_at < _WARN_INTERVAL_S:
                self._suppressed += 1
                logger.debug("Gateway peer inbox tick failed (repeat)", exc_info=True)
                return
            logger.warning("Gateway peer inbox tick failed (%d repeat(s) suppressed)", self._suppressed,
                           exc_info=True)
            self._warned_at, self._suppressed = now, 0

    # -- one pass -------------------------------------------------------------------------------
    async def tick(self) -> dict[str, str]:
        """Heartbeat every live conversation and deliver at most one message to each.
        Returns ``{session_id: outcome}`` for the conversations a receipt was written for."""
        current = {(str(c.home), c.session_id): c for c in live_conversations(self.runner)}
        for key in [k for k in self._published if k not in current]:
            await asyncio.to_thread(self._clear, key)  # ended, reset (/new) or closed
        outcomes = {}
        for key, conv in current.items():
            try:
                outcome = await self._serve(key, conv)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Peer inbox delivery failed for %s", conv.session_id, exc_info=True)
                continue
            if outcome:
                outcomes[conv.session_id] = outcome
        return outcomes

    def _settings_for(self, home: Path) -> tuple[bool, str]:
        from gateway.run import _load_gateway_config
        from hermes_cli.cli_peer_inbox import peer_messaging_settings
        cached = self._settings.get(str(home))
        now = time.monotonic()
        if cached and now - cached[1] < _SETTINGS_REFRESH_SECONDS:
            return cached[0]
        settings = peer_messaging_settings(_load_gateway_config(home / "config.yaml"))
        self._settings[str(home)] = (settings, now)
        return settings

    def _meta_for(self, key: tuple[str, str], conv: Conversation) -> tuple[str, str]:
        """(title, cwd) from the profile's state.db, refreshed at most every 30 s."""
        cached = self._meta.get(key)
        now = time.monotonic()
        if cached and now - cached[2] < _META_REFRESH_SECONDS:
            return cached[0], cached[1]
        from persistence.core.identity import SessionId
        row = conv.authority.persistence.sessions.get(SessionId(conv.session_id))
        title = str((row.title or row.display_name or "") if row is not None else "")
        cwd = str((row.cwd or "") if row is not None else "")
        self._meta[key] = (title, cwd, now)
        return title, cwd

    async def _serve(self, key: tuple[str, str], conv: Conversation) -> str | None:
        from tools import peer_inbox
        enabled, inbound = await asyncio.to_thread(self._settings_for, conv.home)
        if not enabled:
            await asyncio.to_thread(self._clear, key)
            return None
        title, cwd = await asyncio.to_thread(self._meta_for, key, conv)
        busy = _running_entry(self.runner, conv) is not None
        platform = conv.route["platform"]

        def heartbeat() -> bool:
            peer_inbox.write_presence(conv.session_id, pid=os.getpid(), surface=SURFACE_PREFIX + platform,
                                      busy=busy, inbound=inbound, title=title, cwd=cwd)
            return peer_inbox.has_pending(conv.session_id)
        pending = await _inbox(conv.home, heartbeat)
        self._published[key] = conv.home
        if not pending:
            return None
        # The routed profile's scope (secrets, home) for the delivery, as monitor ticks bind it.
        async with self.runner._completion_event_scope(conv.route):
            return await deliver_one(self.runner, conv)


async def deliver_one(runner, conv: Conversation) -> str | None:
    """Deliver the oldest queued message to *conv*; None leaves it queued for a later tick."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    from hermes_cli.cli_peer_inbox import _accepts_sender
    from tools import peer_inbox

    key = conv.route["session_key"]
    source = await asyncio.to_thread(runner._build_process_event_source, conv.route)
    if source is None or runner._session_key_for_source(source) != key:
        return None
    current = runner.session_store.peek_session_id(key)
    if current and await asyncio.to_thread(conv.authority.logical_owner, current) != conv.session_id:
        return None  # /new or /resume moved the route: the next tick clears this presence
    agent = _running_entry(runner, conv)
    if agent is not None:
        # Turn-build window, an agent without peer framing, or compression in flight: wait.
        if agent is _AGENT_PENDING_SENTINEL or not _accepts_sender(agent) \
                or await runner._session_has_compression_in_flight(key):
            return None
        env = await _inbox(conv.home, peer_inbox.claim_next, conv.session_id)
        if env is None:
            return None
        try:
            accepted = agent.steer(env["body"], sender=_sender(env))
        except Exception as exc:  # health: allow BLE001 -- the claimed message must get a receipt; logged
            logger.warning("Peer steer into %s failed", conv.session_id, exc_info=True)
            return await _complete(conv.home, conv.session_id, env, FAILED, f"steer failed: {exc}")
        if accepted:
            return await _complete(conv.home, conv.session_id, env, DELIVERED_STEER)
        # The turn was ending and refused the steer: the claimed message becomes the next turn.
        adapter = _wake_adapter(runner, source)
        if adapter is None:
            return await _complete(conv.home, conv.session_id, env, FAILED, "receiver rejected the message")
        return await _wake(runner, conv, adapter, source, env)
    adapter = _wake_adapter(runner, source)
    if adapter is None:
        return None
    env = await _inbox(conv.home, peer_inbox.claim_next, conv.session_id)
    if env is None:
        return None
    return await _wake(runner, conv, adapter, source, env)


def _wake_adapter(runner, source):
    """The adapter an idle wake is admitted through, or None while no wake may start now
    (estop, gateway draining, no adapter): the message stays queued."""
    from agent.estop import check_paused
    if check_paused("peer message", logger) or getattr(runner, "_draining", False):
        return None
    return runner._resolve_injection_adapter(source.platform.value, source)


async def _wake(runner, conv: Conversation, adapter, source, env: dict) -> str:
    from agent.prompt_builder import format_peer_message
    from gateway.session_automation import admit_route_wake
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    framed = format_peer_message(from_session_id=env.get("from_session_id") or "",
                                 from_title=env.get("from_title") or "", body=env["body"])
    try:
        admitted = await admit_route_wake(runner, adapter, source, framed, PRODUCER)
    except RuntimeStoreError as exc:
        return await _complete(conv.home, conv.session_id, env, FAILED, f"wake refused: {exc}")
    if not admitted:
        return await _complete(conv.home, conv.session_id, env, FAILED, "the session cannot start a turn")
    return await _complete(conv.home, conv.session_id, env, DELIVERED_TURN)


async def peer_inbox_receiver_watcher(runner, interval: float = POLL_SECONDS) -> None:
    """Supervised gateway task (gateway/run_startup.py); cancellation at shutdown clears presence."""
    await GatewayPeerInboxReceiver(runner).run(interval)
