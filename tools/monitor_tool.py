"""
Periodic monitor tools for Hermes Agent.

Exposes ``add_monitor`` and ``delete_monitors`` — tools that let the agent
inject periodic messages into its own conversation.  In a gateway session a tick
goes through ``gateway/monitor_wake.py``: mid-turn it steers the running agent
(the message lands on the next tool result without interrupting the current
tool call); idle, it wakes the session with a new turn.  Outside the gateway a
tick steers the registered in-process agent.

Monitor state is in-memory, keyed by unique UUID, and persisted to
``monitors.json`` in the Hermes home so a session reopened after a restart
gets its monitors back.  Multiple concurrent monitors per session are supported.

What a tick costs depends on who runs it (``tools/monitor_cost.py``): a
``local`` tick is a full model call on the conversation, a ``disposable`` tick
runs a separate watcher on the configured watcher model.
"""

from __future__ import annotations

import collections
import contextvars
import json
import logging
import os
import sys
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from tools.registry import registry

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

_DELIVER_MODES = ("local", "discord", "disposable")
# Opens every message a monitor delivers (ticks, watcher reports, failure notices); compaction
# uses it to tell an automated tick from a human steer on the same channel.
MONITOR_MESSAGE_OPENER = "[Monitor "
# Sentinel disposable subagents emit when their check is uneventful so the
# parent is never disturbed by a monitor that has nothing to report.
_NO_ACTION_TOKEN = "[NO_ACTION]"
# Longest a timer thread waits for the gateway loop to take one tick.
_GATEWAY_DELIVERY_TIMEOUT = 60.0
# A watcher that keeps failing means nobody is checking the job: tell the parent once per streak.
_WATCHER_FAILURE_LIMIT = 3
# A saved monitor older than this is not revived (reopening a week-old session must not start
# billing ticks again), and another process's entries older than this are dropped from the file.
_PERSISTED_MAX_AGE_SECONDS = 24 * 3600
_STOPPED_HISTORY = 10
# Session-context vars naming the conversation a monitor was created in (gateway sessions only).
_ROUTE_VARS = (
    ("session_key", "HERMES_SESSION_KEY"), ("platform", "HERMES_SESSION_PLATFORM"),
    ("chat_id", "HERMES_SESSION_CHAT_ID"), ("chat_type", "HERMES_SESSION_CHAT_TYPE"),
    ("thread_id", "HERMES_SESSION_THREAD_ID"), ("user_id", "HERMES_SESSION_USER_ID"),
    ("user_name", "HERMES_SESSION_USER_NAME"), ("scope_id", "HERMES_SESSION_SCOPE_ID"),
)

_lock = threading.Lock()
_monitors: dict[str, MonitorState] = {}  # uuid -> MonitorState
_agent_registry: dict[str, weakref.ref] = {}  # session_id -> weak agent ref
# session_id -> the last few monitors that stopped, and why (a monitor must not just vanish).
_stopped: dict[str, collections.deque] = {}
# Monitor ids this process has held; entries in monitors.json outside it belong to another process.
_seen_ids: set[str] = set()


@dataclass
class MonitorState:
    """State for a single periodic monitor."""

    monitor_id: str
    session_id: str
    message: str
    interval_seconds: float
    ticks_remaining: int  # -1 = infinite
    tick_count: int = 0
    timer: Optional[threading.Timer] = field(default=None, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    enabled: bool = True
    deliver: str = "local"  # "local" | "discord" | "disposable"
    subagent_context: Optional[str] = None  # system prompt for disposable subagent
    # Route the disposable watcher runs on; None inherits the session's delegation default.
    watcher_provider: Optional[str] = None
    watcher_model: Optional[str] = None
    # Gateway routing captured at creation (None outside a gateway session).
    route: Optional[dict] = None
    last_tick_at: Optional[float] = None
    last_outcome: Optional[str] = None
    next_tick_at: Optional[float] = None
    # Runtime-only — never persisted to monitors.json.
    _live_subagent_id: Optional[str] = field(default=None, repr=False)
    _queued_spawn: bool = field(default=False, repr=False)
    _watcher_failures: int = field(default=0, repr=False)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

_PERSISTED_FIELDS = (
    "monitor_id", "session_id", "message", "interval_seconds", "ticks_remaining", "tick_count",
    "enabled", "deliver", "subagent_context", "watcher_provider", "watcher_model", "route",
)


def _monitors_file() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "monitors.json"


def _load_persisted_monitors() -> list[dict]:
    """Load persisted monitor definitions from disk."""
    path = _monitors_file()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data.get("monitors", [])
    except Exception:
        logger.exception("Failed to load persisted monitors from %s", path)
        return []


def _save_persisted_monitors() -> None:
    """Write this process's live monitors, keeping other processes' recent entries."""
    now = time.time()
    with _lock:
        mine = [
            {**{name: getattr(m, name) for name in _PERSISTED_FIELDS}, "saved_at": now}
            for m in _monitors.values() if m.enabled
        ]
        seen = set(_seen_ids)
    others = [
        entry for entry in _load_persisted_monitors()
        if entry.get("monitor_id") not in seen
        and now - float(entry.get("saved_at") or 0) < _PERSISTED_MAX_AGE_SECONDS
    ]
    path = _monitors_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"monitors": others + mine}, indent=2), encoding="utf-8")
    except Exception:
        logger.exception("Failed to save persisted monitors")


def restore_monitors(session_id: str) -> int:
    """Restore persisted monitors for *session_id* and restart their timers.

    Returns the number of monitors restored.
    """
    persisted = _load_persisted_monitors()
    restored = 0
    for entry in persisted:
        # Exact match: a prefix match handed one session's monitors to every
        # session created the same day (or sharing a ``local-xx`` prefix).
        if entry.get("session_id", "") != session_id:
            continue
        if not entry.get("enabled", True):
            continue
        if time.time() - float(entry.get("saved_at") or 0) >= _PERSISTED_MAX_AGE_SECONDS:
            continue
        monitor_id = entry["monitor_id"]
        state = MonitorState(
            monitor_id=monitor_id,
            session_id=session_id,
            message=entry["message"],
            interval_seconds=float(entry["interval_seconds"]),
            ticks_remaining=int(entry.get("ticks_remaining", -1)),
            tick_count=int(entry.get("tick_count", 0)),
            deliver=entry.get("deliver") or "local",
            subagent_context=entry.get("subagent_context"),
            watcher_provider=entry.get("watcher_provider"),
            watcher_model=entry.get("watcher_model"),
            route=entry.get("route"),
        )
        with _lock:
            # Skip if already active (re-start from register_agent).
            if monitor_id in _monitors:
                continue
            _monitors[monitor_id] = state
            _seen_ids.add(monitor_id)
        _start_timer(state)
        restored += 1
        logger.info("Restored monitor %s for session %s", monitor_id[:8], session_id[:8])
    return restored


# ---------------------------------------------------------------------------
# Agent registry  (called from agent/agent_init.py and run_agent.py)
# ---------------------------------------------------------------------------


def register_agent(session_id: str, agent) -> None:
    """Register a live agent so monitor ticks can reach it.

    Called during agent initialisation; the agent reference is held as a
    weakref so monitor state never prevents garbage collection.
    Also restores any persisted monitors for this session.
    """
    if not session_id:
        return
    with _lock:
        _agent_registry[session_id] = weakref.ref(agent)
    count = restore_monitors(session_id)
    if count:
        logger.info("Restored %d monitor(s) for session %s", count, session_id[:8])


def unregister_agent(session_id: str) -> None:
    """Unregister an agent and cancel all its active monitors.

    Called from ``AIAgent.close()``.
    """
    if not session_id:
        return
    with _lock:
        _agent_registry.pop(session_id, None)
    _cleanup_session(session_id)
    _save_persisted_monitors()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _record_stop(state: MonitorState, reason: str) -> None:
    """Remember why a monitor stopped so ``list_monitors`` can say so."""
    with _lock:
        history = _stopped.setdefault(state.session_id, collections.deque(maxlen=_STOPPED_HISTORY))
        history.append({
            "monitor_id": state.monitor_id, "reason": reason, "stopped_at": time.time(),
            "tick_count": state.tick_count,
        })


def _cleanup_session(session_id: str) -> None:
    """Cancel and remove every monitor belonging to *session_id*."""
    with _lock:
        removed = [m for m in _monitors.values() if m.session_id == session_id]
        for state in removed:
            _monitors.pop(state.monitor_id, None)
    for state in removed:
        with state.lock:
            state.enabled = False
            if state.timer is not None:
                state.timer.cancel()
                state.timer = None
        _record_stop(state, "deleted")
    if removed:
        logger.info("Cleared %d monitor(s) for session %s", len(removed), session_id[:8])


def _capture_route() -> Optional[dict]:
    """Routing for the gateway conversation this tool call runs in, or None outside one."""
    try:
        from gateway.session_context import async_delivery_supported, get_session_env
    except ImportError:
        return None
    if not async_delivery_supported():
        return None
    route = {key: get_session_env(var, "") or "" for key, var in _ROUTE_VARS}
    if not route["platform"] or not (route["session_key"] or route["chat_id"]):
        return None
    return route


def _gateway_runner():
    """The serving GatewayRunner and its loop, or (None, None) when this process is not a gateway."""
    ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    runner = ref() if callable(ref) else None
    loop = getattr(runner, "_gateway_loop", None)
    if runner is None or not getattr(runner, "_running", False) or loop is None or not loop.is_running():
        return None, None
    return runner, loop


def _registered_agent(session_id: str):
    with _lock:
        ref = _agent_registry.get(session_id)
    return ref() if ref is not None else None


def _session_agent(session_id: str, route: Optional[dict]):
    """The live agent of the monitor's conversation: the in-process one, else the gateway
    session's cached agent (it carries the model and credentials a watcher inherits)."""
    agent = _registered_agent(session_id)
    if agent is not None or route is None:
        return agent
    runner, _loop = _gateway_runner()
    if runner is None:
        return None
    from gateway.run import _AGENT_PENDING_SENTINEL, _cached_agent_for_hygiene
    cached = _cached_agent_for_hygiene(runner, route.get("session_key") or "")
    return None if cached is None or cached is _AGENT_PENDING_SENTINEL else cached


def _cost_report(agent, interval: float, deliver: str, watcher: tuple[Optional[str], Optional[str]]) -> Optional[dict]:
    """Cost estimate for the tool result, or None when it cannot be worked out. The monitor is
    created either way: an estimate must never be the reason a job goes unwatched."""
    if agent is None:
        return None
    try:
        from hermes_cli.config import load_config_readonly
        from tools import monitor_cost
        config = load_config_readonly()
        profile = monitor_cost.profile_for_agent(agent, config)
        watcher_profile = monitor_cost.watcher_profile(config, *watcher)
        runner = watcher_profile or profile if deliver == "disposable" else profile
        return monitor_cost.assess_monitor(
            profile, interval, deliver, watcher=watcher_profile,
            usage=monitor_cost.read_quota_usage(runner),
            self_wake_min_left=monitor_cost.self_wake_min_left(config),
        )
    except Exception:
        logger.exception("Monitor cost estimate failed")
        return None


def _deliver(state: MonitorState, text: str) -> str:
    """Hand *text* to the monitor's conversation: ``delivered``, ``skipped`` (try again next
    tick) or ``gone`` (the conversation can no longer receive it; the monitor stops)."""
    if state.route is not None:
        runner, loop = _gateway_runner()
        if runner is not None:
            from agent.async_utils import safe_schedule_threadsafe
            from gateway.monitor_wake import DELIVERED, GONE, deliver_monitor_tick
            # Empty context: the wake's turn must not inherit this timer thread's context.
            future = contextvars.Context().run(
                safe_schedule_threadsafe,
                deliver_monitor_tick(runner, state.route, state.session_id, text), loop,
                logger=logger, log_message="Monitor tick scheduling failed",
            )
            if future is None:
                return "skipped"
            try:
                outcome = future.result(timeout=_GATEWAY_DELIVERY_TIMEOUT)
            except Exception:
                logger.exception("Monitor [%s] gateway delivery failed", state.monitor_id[:8])
                return "skipped"
            if outcome in DELIVERED:
                return "delivered"
            return "gone" if outcome == GONE else "skipped"
    agent = _registered_agent(state.session_id)
    if agent is None:
        return "gone"
    agent.steer(text)
    return "delivered"


def _start_timer(state: MonitorState) -> None:
    """Start (or restart) the timer for a monitor state."""
    with state.lock:
        if not state.enabled:  # deleted while its tick was in flight
            return
        if state.timer is not None:
            state.timer.cancel()
        state.timer = threading.Timer(
            state.interval_seconds, _tick_cb, args=[state.monitor_id]
        )
        state.timer.daemon = True
        state.next_tick_at = time.time() + state.interval_seconds
        state.timer.start()


def _note_outcome(state: MonitorState, outcome: str) -> None:
    with state.lock:
        state.last_tick_at = time.time()
        state.last_outcome = outcome


def _watcher_failed(state: MonitorState, error: str) -> None:
    """Count a failed watcher run; on a streak, tell the parent that nobody is checking."""
    _note_outcome(state, "watcher_failed")
    with state.lock:
        state._watcher_failures += 1
        streak = state._watcher_failures
    logger.warning("Disposable subagent failed [%s] (%d in a row): %s", state.monitor_id[:8], streak, error)
    if streak != _WATCHER_FAILURE_LIMIT:
        return
    try:
        _deliver(state, (
            f"{MONITOR_MESSAGE_OPENER}{state.monitor_id[:8]}] watcher failed {streak} times in a row "
            f"({error[:200]}); checks are NOT happening. Fix the watcher model or delete this monitor."
        ))
    except Exception:
        logger.exception("Failed to report watcher failures [%s]", state.monitor_id[:8])


def _run_watcher(state: MonitorState, parent_agent, tick: int) -> None:
    """One watcher run: launch, wait, and hand an actionable report to the parent."""
    from agent.subagent_lifecycle import (
        SubagentLifecycleService,
        SubagentLaunchRequest,
        SubagentState,
    )

    monitor_id = state.monitor_id
    goal = (
        f"{state.message}\n\n"
        "REPORTING RULE: If your check finds something actionable (threshold "
        "breached, alert condition met, action required), output your findings "
        "as plain text.  If everything is normal and no action is required, "
        f"output exactly the token: {_NO_ACTION_TOKEN}"
    )
    service = SubagentLifecycleService(lambda: parent_agent)
    handle = service.launch(
        SubagentLaunchRequest(
            goal=goal,
            context=state.subagent_context or None,
            role="leaf",
            model=state.watcher_model,
            provider=state.watcher_provider,
            allowed_toolsets=None,
            # Correlation ids are retained for an hour after a child ends,
            # and duplicates are rejected — so make each tick unique.
            correlation_id=f"monitor-{monitor_id[:8]}-{tick}-{uuid.uuid4().hex[:6]}",
            timeout_seconds=None,
        )
    )
    logger.info(
        "Disposable subagent launched [%s] tick #%d for session %s",
        monitor_id[:8], tick, state.session_id[:8],
    )
    from hermes_cli.config import load_config_readonly
    from tools.monitor_cost import watcher_timeout
    limit = watcher_timeout(load_config_readonly())
    if service.wait(handle, timeout_seconds=limit).timed_out:
        # A watcher stuck on its model would otherwise hold this monitor's only slot forever.
        service.cancel(handle, reason="monitor watcher exceeded its time limit")
        _watcher_failed(state, f"watcher did not finish within {int(limit)}s")
        return
    result = service.result(handle)
    if getattr(result, "terminal_state", None) is not SubagentState.SUCCEEDED:
        state_name = getattr(getattr(result, "terminal_state", None), "value", "unknown")
        _watcher_failed(state, getattr(result, "error_message", None) or f"watcher ended {state_name}")
        return
    with state.lock:
        state._watcher_failures = 0
    report = (getattr(result, "summary", None) or "").strip()
    if not report or report == _NO_ACTION_TOKEN:
        _note_outcome(state, "watcher_no_action")
        logger.debug("Disposable subagent [%s]: no action", monitor_id[:8])
        return
    _note_outcome(state, "watcher_reported")
    outcome = _deliver(state, f"{MONITOR_MESSAGE_OPENER}{monitor_id[:8]}] {report}")
    logger.info("Disposable subagent reported back [%s]: %s", monitor_id[:8], outcome)


def _spawn_disposable_subagent(state: MonitorState, parent_agent, tick: int) -> None:
    """Run one disposable subagent for a monitor tick; steer parent if actionable.

    Executes on a daemon thread.  The subagent is asked to emit ``[NO_ACTION]``
    when nothing needs attention, so quiet ticks never reach the parent.  On
    completion the live-subagent slot is cleared and any queued spawn drained.
    """
    try:
        _run_watcher(state, parent_agent, tick)
    except Exception as exc:
        logger.exception("Disposable subagent failed [%s]", state.monitor_id[:8])
        _watcher_failed(state, f"{type(exc).__name__}: {exc}")
    finally:
        with state.lock:
            state._live_subagent_id = None
            queued = state._queued_spawn
            state._queued_spawn = False

        if queued and state.enabled:
            logger.info("Draining queued spawn for monitor [%s]", state.monitor_id[:8])
            _launch_disposable_for_monitor(state)


def _launch_disposable_for_monitor(state: MonitorState) -> None:
    """Resolve the parent agent and start a disposable subagent thread.

    If a subagent for this monitor is still running the tick is queued instead
    (depth-1: the most recent tick wins, older queued ticks collapse into it).
    """
    parent_agent = _session_agent(state.session_id, state.route)
    if parent_agent is None:
        logger.warning(
            "Parent agent GC'd for session %s, disabling monitor [%s]",
            state.session_id[:8], state.monitor_id[:8],
        )
        with _lock:
            state.enabled = False
        return

    with state.lock:
        if state._live_subagent_id is not None:
            state._queued_spawn = True
            logger.info(
                "Monitor [%s]: previous subagent still live, queued spawn",
                state.monitor_id[:8],
            )
            return
        state._live_subagent_id = f"pending-{state.monitor_id[:8]}"
        tick = state.tick_count

    threading.Thread(
        target=_spawn_disposable_subagent,
        args=(state, parent_agent, tick),
        daemon=True,
        name=f"hermes-disposable-{state.monitor_id[:8]}",
    ).start()


def _tick_cb(monitor_id: str) -> None:
    """Timer callback — deliver one tick to the monitor's conversation, then re-arm."""
    with _lock:
        state = _monitors.get(monitor_id)
    if state is None or not state.enabled:
        return

    with state.lock:
        msg = state.message
        count = state.tick_count + 1
        ticks_left = state.ticks_remaining
        state.tick_count = count
        if ticks_left > 0:
            state.ticks_remaining = ticks_left - 1
            ticks_left = state.ticks_remaining
        alive = ticks_left > 0 or ticks_left == -1

    stop_reason = "ticks_exhausted"
    if state.deliver == "disposable":
        _launch_disposable_for_monitor(state)
        if not state.enabled:
            alive, stop_reason = False, "parent_agent_gone"
    else:
        total = "" if ticks_left == -1 else f"/{count + ticks_left}"
        text = (f"{MONITOR_MESSAGE_OPENER}{monitor_id[:8]} tick #{count}{total}] {msg}\n"
                f"(Periodic monitor you set with add_monitor; call delete_monitors when it is no longer needed.)")
        try:
            outcome = _deliver(state, text)
        except Exception:
            logger.exception("Monitor tick #%d failed [%s]", count, monitor_id[:8])
            outcome = "skipped"
        _note_outcome(state, outcome)
        logger.info("Monitor tick #%d [%s] for session %s: %s", count, monitor_id[:8], state.session_id[:8], outcome)
        if outcome == "gone":
            alive, stop_reason = False, "conversation_gone"

    if alive and state.enabled:
        _start_timer(state)
    else:
        with _lock:
            removed = _monitors.pop(monitor_id, None)
        if removed is not None:  # delete_monitors may have taken it during the tick
            _record_stop(state, stop_reason)
            _save_persisted_monitors()
        logger.info("Monitor [%s] stopped after %d tick(s): %s", monitor_id[:8], count, stop_reason)


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


def handle_add_monitor(args: dict, **kw) -> str:
    """Create a new periodic monitor for the current session."""
    session_id = kw.get("session_id") or os.environ.get("HERMES_SESSION_ID", "")
    if not session_id:
        return json.dumps({"error": "No session_id available"})

    message = (args.get("message") or "").strip()
    if not message:
        return json.dumps({"error": "message is required"})

    interval = args.get("interval_seconds", 0)
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        return json.dumps({"error": "interval_seconds must be a number"})
    if interval < 1:
        return json.dumps({"error": "interval_seconds must be >= 1"})

    ticks = args.get("ticks", -1)
    if ticks is None:
        ticks = -1
    try:
        ticks = int(ticks)
    except (TypeError, ValueError):
        return json.dumps({"error": "ticks must be an integer"})
    if ticks == 0 or ticks < -1:
        return json.dumps({"error": "ticks must be -1 (infinite) or >= 1"})

    deliver = args.get("deliver") or "local"
    if deliver not in _DELIVER_MODES:
        return json.dumps({
            "error": f"deliver must be one of {sorted(_DELIVER_MODES)}"
        })

    subagent_context = args.get("subagent_context")
    if subagent_context is not None:
        subagent_context = str(subagent_context).strip() or None

    route = _capture_route()
    agent = _session_agent(session_id, route)
    if route is None and agent is None:
        return json.dumps({"error": "This session cannot receive monitor ticks "
                                    "(no gateway route and no live in-process agent)"})

    watcher: tuple[Optional[str], Optional[str]] = (None, None)
    if deliver == "disposable":
        from hermes_cli.config import load_config_readonly
        from tools.monitor_cost import watcher_route
        watcher = watcher_route(load_config_readonly(), provider=args.get("watcher_provider"),
                                model=args.get("watcher_model"))

    monitor_id = str(uuid.uuid4())

    state = MonitorState(
        monitor_id=monitor_id,
        session_id=session_id,
        message=message,
        interval_seconds=interval,
        ticks_remaining=ticks,
        deliver=deliver,
        subagent_context=subagent_context,
        watcher_provider=watcher[0],
        watcher_model=watcher[1],
        route=route,
    )

    with _lock:
        _monitors[monitor_id] = state
        _seen_ids.add(monitor_id)

    _start_timer(state)
    _save_persisted_monitors()

    ticks_display = "infinite" if ticks == -1 else str(ticks)
    logger.info(
        "Monitor started [%s] for session %s: every %ss, %s tick(s), deliver=%s: %r",
        monitor_id[:8], session_id[:8], interval, ticks_display, deliver, message[:60],
    )

    result = {
        "success": True,
        "monitor_id": monitor_id,
        "monitor_message": message,
        "interval_seconds": interval,
        "ticks": ticks,
        "deliver": deliver,
        "subagent_context": subagent_context,
        "delivery_path": "gateway" if route is not None else "in_process",
    }
    if deliver == "disposable":
        result["watcher"] = {"provider": watcher[0], "model": watcher[1]}
    cost = _cost_report(agent, interval, deliver, watcher)
    if cost is not None:
        result["cost"] = cost
    return json.dumps(result)


def handle_delete_monitors(args: dict, **kw) -> str:
    """Cancel all active monitors for the current session."""
    session_id = kw.get("session_id") or os.environ.get("HERMES_SESSION_ID", "")
    if not session_id:
        return json.dumps({"error": "No session_id available"})

    with _lock:
        count = sum(1 for m in _monitors.values() if m.session_id == session_id)
    _cleanup_session(session_id)
    _save_persisted_monitors()

    return json.dumps({"success": True, "cleared": True, "count": count})


def _describe(m: MonitorState, now: float) -> dict:
    watcher = {"provider": m.watcher_provider, "model": m.watcher_model} if m.deliver == "disposable" else None
    return {
        "monitor_id": m.monitor_id,
        "message": m.message,
        "interval_seconds": m.interval_seconds,
        "ticks_remaining": m.ticks_remaining,
        "tick_count": m.tick_count,
        "enabled": m.enabled,
        "deliver": m.deliver,
        "watcher": watcher,
        "last_tick_at": m.last_tick_at,
        "last_outcome": m.last_outcome,
        "next_tick_in_seconds": None if m.next_tick_at is None else max(0, round(m.next_tick_at - now)),
    }


def handle_list_monitors(args: dict, **kw) -> str:
    """List all active monitors for the current session, and the ones that recently stopped."""
    session_id = kw.get("session_id") or os.environ.get("HERMES_SESSION_ID", "")
    if not session_id:
        return json.dumps({"error": "No session_id available"})

    now = time.time()
    with _lock:
        active = [_describe(m, now) for m in _monitors.values() if m.session_id == session_id and m.enabled]
        stopped = list(_stopped.get(session_id, ()))
    return json.dumps({"success": True, "monitors": active, "count": len(active), "recently_stopped": stopped})


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

ADD_MONITOR_SCHEMA = {
    "name": "add_monitor",
    "description": (
        "Run a check every N seconds while something long is in progress.  "
        "Ticks are not free by default: with deliver='local' every tick is a "
        "full model call on this conversation, and once the provider's prompt "
        "cache has expired that call re-bills the whole context.  "
        "deliver='disposable' runs a separate small watcher each tick and "
        "wakes this conversation only when the watcher reports something "
        "actionable.  The result includes a cost estimate for the choice "
        "made and, on a subscription, how much of its limits is left: a "
        "'note' means the setup is fine, a 'warning' comes with cheaper "
        "alternatives."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": (
                    "Check instruction for each tick.  With deliver='local' "
                    "it arrives in this conversation as if it were user input; "
                    "with deliver='disposable' it is the watcher's task."
                ),
            },
            "interval_seconds": {
                "type": "number",
                "description": "Seconds between monitor ticks.  Minimum 1.",
                "minimum": 1,
            },
            "ticks": {
                "type": "integer",
                "description": (
                    "Number of ticks before auto-removal.  -1 = infinite "
                    "(until delete_monitors is called or the session ends)."
                ),
                "default": -1,
            },
            "deliver": {
                "type": "string",
                "enum": ["local", "discord", "disposable"],
                "description": (
                    "Delivery mode. 'local': each tick is a model call on "
                    "this conversation (full context). 'discord': post to "
                    "Discord. 'disposable': a fresh watcher subagent runs "
                    "each tick on the watcher model and reports back only "
                    "if actionable, then exits."
                ),
                "default": "local",
            },
            "subagent_context": {
                "type": "string",
                "description": (
                    "Used when deliver=disposable. Setup context injected "
                    "as the subagent's system prompt — what it's monitoring, "
                    "thresholds, domain facts. Kept stable between ticks. "
                    "Separate from 'message' (the per-tick check instruction)."
                ),
            },
            "watcher_provider": {
                "type": "string",
                "description": (
                    "Used when deliver=disposable. Provider the watcher runs "
                    "on.  Omit to use the configured watcher "
                    "(monitor.watcher_provider), else the session default."
                ),
            },
            "watcher_model": {
                "type": "string",
                "description": (
                    "Used when deliver=disposable. Model the watcher runs "
                    "on.  Omit to use the configured watcher "
                    "(monitor.watcher_model), else the session default."
                ),
            },
        },
        "required": ["message", "interval_seconds"],
    },
}

DELETE_MONITORS_SCHEMA = {
    "name": "delete_monitors",
    "description": (
        "Cancel all active monitors on the current conversation.  Use "
        "when monitors are no longer needed."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

LIST_MONITORS_SCHEMA = {
    "name": "list_monitors",
    "description": (
        "List this session's active monitors: message, interval, delivery "
        "mode, ticks remaining, last tick outcome and time to the next tick, "
        "plus monitors that recently stopped and why."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

registry.register(
    name="add_monitor",
    toolset="monitor",
    schema=ADD_MONITOR_SCHEMA,
    handler=handle_add_monitor,
    emoji="⏱️",
)

registry.register(
    name="delete_monitors",
    toolset="monitor",
    schema=DELETE_MONITORS_SCHEMA,
    handler=handle_delete_monitors,
    emoji="🛑",
)

registry.register(
    name="list_monitors",
    toolset="monitor",
    schema=LIST_MONITORS_SCHEMA,
    handler=handle_list_monitors,
    emoji="📋",
)
