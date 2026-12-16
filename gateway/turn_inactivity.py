"""Idle reading for the gateway turn-inactivity watchdogs (the thread watchdog and the asyncio poll).

A tool that is executing is work, not idleness. The agent stamps activity while a tool runs only on
a fixed cadence (``agent/tool_executor.py`` heartbeats every 30 s), and calls a tool makes from
another thread (``execute_code``'s nested ``terminal()`` RPC) may not stamp at all, so with a short
``agent.gateway_timeout`` the watchdog read an actively running ``execute_code`` as an idle turn
and killed it. While the agent reports an in-flight tool younger than the tool layer's own
deadline, the turn counts as active; past that ceiling the ordinary idle clock applies again, so
a wedged tool is still abandoned (#111922).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Mapping, Optional

from gateway.turn_context import AwakeIdleMeter

logger = logging.getLogger("gateway.run")


def in_flight_tool_ceiling() -> Optional[float]:
    """Longest a tool may count as activity: the executor's own per-call deadline (sequential or
    concurrent, whichever is longer). ``None`` when both are disabled: no exemption then.
    Resolve on the turn's thread: the deadlines are profile config."""
    from agent.tool_executor import _resolve_concurrent_tool_timeout, _resolve_sequential_tool_timeout

    limits = [v for v in (_resolve_sequential_tool_timeout(), _resolve_concurrent_tool_timeout()) if v]
    return max(limits) if limits else None


def tool_in_flight(summary: Mapping[str, Any], ceiling: Optional[float]) -> bool:
    """True while the snapshot names an executing tool that started less than *ceiling* ago."""
    started = summary.get("tool_started_at")  # time.monotonic() at tool start
    if not summary.get("current_tool") or ceiling is None or started is None:
        return False
    return time.monotonic() - float(started) < ceiling


def turn_idle_seconds(summary: Mapping[str, Any], awake_idle: AwakeIdleMeter, ceiling: Optional[float]) -> float:
    """The asyncio poll's idle reading: awake seconds since activity, 0 while a tool runs."""
    idle = awake_idle.measure(float(summary.get("seconds_since_activity") or 0.0))
    return 0.0 if tool_in_flight(summary, ceiling) else idle


class TurnIdleProbe:
    """The thread watchdog's idle reading for one turn.

    Until the agent publishes a usable activity snapshot, elapsed worker time is the liveness
    clock, so a provider hang before activity initialization cannot hold the session turn lease
    forever. A snapshot that later raises or returns no clock keeps the last usable one.
    """

    def __init__(self, agent_holder, *, in_flight_tool_ceiling: Optional[float] = None) -> None:
        self._holder = agent_holder
        self._ceiling = in_flight_tool_ceiling
        self._origin = time.monotonic()
        self._awake = AwakeIdleMeter()  # host sleep is not idleness
        self._snapshot_failure_logged = False

    def idle_seconds(self) -> float:
        now = time.monotonic()
        agent = self._holder[0] if self._holder else None
        if agent is None or not hasattr(agent, "get_activity_summary"):
            return now - self._origin
        try:
            summary = agent.get_activity_summary()
            reported = summary.get("seconds_since_activity")
            if reported is not None:
                self._origin = now - self._awake.measure(max(0.0, float(reported)))
            in_flight = tool_in_flight(summary, self._ceiling)
        except Exception:
            if not self._snapshot_failure_logged:
                self._snapshot_failure_logged = True
                logger.warning("Turn watchdog: activity snapshot failed; timing from the last usable "
                               "reading", exc_info=True)
            return now - self._origin
        return 0.0 if in_flight else now - self._origin
