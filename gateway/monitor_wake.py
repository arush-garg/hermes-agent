"""Deliver ``add_monitor`` ticks into the gateway session that created the monitor.

A tick that lands mid-turn steers the running agent: the text rides the next tool result, and a
turn that ends first hands the undelivered steer back as the next user turn. A tick that finds the
session idle is admitted as a producer wake into the same FIFO ``/loop`` ticks use
(``admit_route_wake``), so it starts a turn instead of waiting in an idle agent for the next
human message. Called from the monitor's timer thread via ``run_coroutine_threadsafe``.
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

STEERED = "steered"
ADMITTED = "admitted"
INJECTED = "injected"
# Nothing could take the tick right now (no adapter, local client closed, refusal); keep ticking.
SKIPPED = "skipped"
# The monitor's conversation is gone (unroutable, or the route now names another session).
GONE = "gone"

DELIVERED = frozenset({STEERED, ADMITTED, INJECTED})


async def deliver_monitor_tick(runner, route: dict, session_id: str, text: str) -> str:
    """Deliver *text* to the session *route* names, inside that session's profile scope."""
    async with runner._completion_event_scope(route):
        return await _deliver(runner, route, session_id, text)


def _running_agent(runner, key: str, session_id: str):
    from gateway.run import _AGENT_PENDING_SENTINEL
    from gateway.session_detached import running_key
    running = getattr(runner, "_running_agents", None) or {}
    agent = running.get(running_key(runner, key, session_id))
    if agent is None or agent is _AGENT_PENDING_SENTINEL or not callable(getattr(agent, "steer", None)):
        return None
    return agent


async def _deliver(runner, route: dict, session_id: str, text: str) -> str:
    from agent.estop import check_paused
    from gateway.config import Platform
    from gateway.session_automation import admit_route_wake
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError

    source = await asyncio.to_thread(runner._build_process_event_source, route)
    if source is None:
        return GONE
    key = runner._session_key_for_source(source)
    current = runner.session_store.peek_session_id(key)
    if current and session_id and current != session_id:
        return GONE  # /new or /reset: the route now belongs to a different conversation
    agent = _running_agent(runner, key, session_id)
    if agent is not None and agent.steer(text):
        return STEERED
    # Wakes are internal events that bypass the inbound estop gate (same rule as /loop ticks).
    if check_paused("monitor", logger):
        return SKIPPED
    platform_name = source.platform.value if hasattr(source.platform, "value") else str(source.platform)
    adapter = runner._resolve_injection_adapter(platform_name, source)
    if adapter is None:
        return SKIPPED
    try:
        if await admit_route_wake(runner, adapter, source, text, "monitor-tick"):
            return ADMITTED
    except RuntimeStoreError as exc:
        logger.warning("Monitor tick refused for %s chat=%s: %s", platform_name, source.chat_id, exc)
        return SKIPPED
    if source.platform == Platform.LOCAL:
        return SKIPPED  # no live local session (client closed): nobody to wake
    await adapter.handle_message(runner._synthetic_prompt_event(source, text, internal=True))
    return INJECTED
