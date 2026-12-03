"""
Periodic monitor tools for Hermes Agent.

Exposes ``add_monitor`` and ``delete_monitors`` — tools that let the agent
inject periodic messages into its own conversation.  In a gateway session a tick
goes through ``gateway/monitor_wake.py``: mid-turn it steers the running agent
(the message lands on the next tool result without interrupting the current
tool call); idle, it wakes the session with a new turn.  Outside the gateway a
tick steers the registered in-process agent.

Monitor state is in-memory, keyed by unique UUID, and persisted to
``~/.hermes/monitors.json`` so monitors survive agent restarts.  Multiple
concurrent monitors per session are supported.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
import threading
import uuid
import weakref
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional

from tools.registry import registry

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

HERMES_HOME = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
_MONITORS_FILE = HERMES_HOME / "monitors.json"

# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

_DELIVER_MODES = ("local", "discord", "disposable")
# Sentinel disposable subagents emit when their check is uneventful so the
# parent is never disturbed by a monitor that has nothing to report.
_NO_ACTION_TOKEN = "[NO_ACTION]"
# Longest a timer thread waits for the gateway loop to take one tick.
_GATEWAY_DELIVERY_TIMEOUT = 60.0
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
    # Gateway routing captured at creation (None outside a gateway session).
    route: Optional[dict] = None
    # Runtime-only — never persisted to monitors.json.
    _live_subagent_id: Optional[str] = field(default=None, repr=False)
    _queued_spawn: bool = field(default=False, repr=False)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _load_persisted_monitors() -> list[dict]:
    """Load persisted monitor definitions from disk."""
    if not _MONITORS_FILE.exists():
        return []
    try:
        data = json.loads(_MONITORS_FILE.read_text(encoding="utf-8-sig"))
        return data.get("monitors", [])
    except Exception:
        logger.exception("Failed to load persisted monitors from %s", _MONITORS_FILE)
        return []


def _save_persisted_monitors() -> None:
    """Save active monitor definitions to disk (exclude running timers)."""
    with _lock:
        active = [
            {
                "monitor_id": m.monitor_id,
                "session_id": m.session_id,
                "message": m.message,
                "interval_seconds": m.interval_seconds,
                "ticks_remaining": m.ticks_remaining,
                "tick_count": m.tick_count,
                "enabled": m.enabled,
                "deliver": m.deliver,
                "subagent_context": m.subagent_context,
            }
            for m in _monitors.values()
            if m.enabled and m.timer is None
        ]
    try:
        _MONITORS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _MONITORS_FILE.write_text(json.dumps({"monitors": active}, indent=2), encoding="utf-8")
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
        monitor_id = entry["monitor_id"]
        # Skip if already active (re-start from register_agent).
        with _lock:
            if monitor_id in _monitors:
                continue
        state = MonitorState(
            monitor_id=monitor_id,
            session_id=session_id,
            message=entry["message"],
            interval_seconds=float(entry["interval_seconds"]),
            ticks_remaining=int(entry.get("ticks_remaining", -1)),
            tick_count=int(entry.get("tick_count", 0)),
            deliver=entry.get("deliver") or "local",
            subagent_context=entry.get("subagent_context"),
        )
        with _lock:
            _monitors[monitor_id] = state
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


def _cleanup_session(session_id: str) -> None:
    """Cancel all active timers for monitors belonging to *session_id*."""
    with _lock:
        to_remove = [
            mid for mid, m in _monitors.items() if m.session_id == session_id
        ]
        for mid in to_remove:
            _monitors.pop(mid, None)
    for mid in to_remove:
        state = _monitors.get(mid)  # already popped; use local ref
        # Re-fetch from the dict before pop to cancel timer
    # Cancel timers (we popped above, so re-acquire to get state)
    with _lock:
        for mid, state in list(_monitors.items()):
            if state.session_id == session_id:
                with state.lock:
                    if state.timer is not None:
                        state.timer.cancel()
                        state.timer = None
                _monitors.pop(mid, None)
    if to_remove:
        logger.info("Cleared %d monitor(s) for session %s", len(to_remove), session_id[:8])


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
        if state.timer is not None:
            state.timer.cancel()
        state.timer = threading.Timer(
            state.interval_seconds, _tick_cb, args=[state.monitor_id]
        )
        state.timer.daemon = True
        state.timer.start()


def _spawn_disposable_subagent(state: MonitorState, parent_agent, tick: int) -> None:
    """Run one disposable subagent for a monitor tick; steer parent if actionable.

    Executes on a daemon thread.  The subagent is asked to emit ``[NO_ACTION]``
    when nothing needs attention, so quiet ticks never reach the parent.  On
    completion the live-subagent slot is cleared and any queued spawn drained.
    """
    from agent.subagent_lifecycle import (
        SubagentLifecycleService,
        SubagentLaunchRequest,
    )

    monitor_id = state.monitor_id
    session_id = state.session_id

    goal = (
        f"{state.message}\n\n"
        "REPORTING RULE: If your check finds something actionable (threshold "
        "breached, alert condition met, action required), output your findings "
        "as plain text.  If everything is normal and no action is required, "
        f"output exactly the token: {_NO_ACTION_TOKEN}"
    )

    try:
        service = SubagentLifecycleService(lambda: parent_agent)
        handle = service.launch(
            SubagentLaunchRequest(
                goal=goal,
                context=state.subagent_context or None,
                role="leaf",
                model=None,
                allowed_toolsets=None,
                # Correlation ids are retained for an hour after a child ends,
                # and duplicates are rejected — so make each tick unique.
                correlation_id=f"monitor-{monitor_id[:8]}-{tick}-{uuid.uuid4().hex[:6]}",
                timeout_seconds=None,
            )
        )

        logger.info(
            "Disposable subagent launched [%s] tick #%d for session %s",
            monitor_id[:8], tick, session_id[:8],
        )

        service.wait(handle)
        result = service.result(handle)
        report = (getattr(result, "summary", None) or "").strip()

        if report and report != _NO_ACTION_TOKEN:
            try:
                outcome = _deliver(state, f"[Monitor {monitor_id[:8]}] {report}")
                logger.info("Disposable subagent reported back [%s]: %s", monitor_id[:8], outcome)
            except Exception:
                logger.exception(
                    "Failed to steer parent from disposable subagent [%s]", monitor_id[:8]
                )
        else:
            logger.debug("Disposable subagent [%s]: no action", monitor_id[:8])

    except Exception:
        logger.exception("Disposable subagent failed [%s]", monitor_id[:8])
    finally:
        with state.lock:
            state._live_subagent_id = None
            queued = state._queued_spawn
            state._queued_spawn = False

        if queued and state.enabled:
            logger.info("Draining queued spawn for monitor [%s]", monitor_id[:8])
            _launch_disposable_for_monitor(state)


def _launch_disposable_for_monitor(state: MonitorState) -> None:
    """Resolve the parent agent and start a disposable subagent thread.

    If a subagent for this monitor is still running the tick is queued instead
    (depth-1: the most recent tick wins, older queued ticks collapse into it).
    """
    parent_agent = _registered_agent(state.session_id)
    if parent_agent is None and state.route is not None:
        # Gateway sessions: the session's cached agent carries the model/credentials to inherit.
        runner, _loop = _gateway_runner()
        if runner is not None:
            from gateway.run import _AGENT_PENDING_SENTINEL, _cached_agent_for_hygiene
            cached = _cached_agent_for_hygiene(runner, state.route.get("session_key") or "")
            if cached is not None and cached is not _AGENT_PENDING_SENTINEL:
                parent_agent = cached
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

    if state.deliver == "disposable":
        _launch_disposable_for_monitor(state)
        alive = alive and state.enabled
    else:
        total = "" if ticks_left == -1 else f"/{count + ticks_left}"
        text = (f"[Monitor {monitor_id[:8]} tick #{count}{total}] {msg}\n"
                f"(Periodic monitor you set with add_monitor; call delete_monitors when it is no longer needed.)")
        try:
            outcome = _deliver(state, text)
        except Exception:
            logger.exception("Monitor tick #%d failed [%s]", count, monitor_id[:8])
            outcome = "skipped"
        logger.info("Monitor tick #%d [%s] for session %s: %s", count, monitor_id[:8], state.session_id[:8], outcome)
        if outcome == "gone":
            alive = False

    if alive and state.enabled:
        _start_timer(state)
    else:
        with _lock:
            _monitors.pop(monitor_id, None)
        logger.info("Monitor [%s] stopped after %d tick(s)", monitor_id[:8], count)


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
    if route is None and _registered_agent(session_id) is None:
        return json.dumps({"error": "This session cannot receive monitor ticks "
                                    "(no gateway route and no live in-process agent)"})

    monitor_id = str(uuid.uuid4())

    state = MonitorState(
        monitor_id=monitor_id,
        session_id=session_id,
        message=message,
        interval_seconds=interval,
        ticks_remaining=ticks,
        deliver=deliver,
        subagent_context=subagent_context,
        route=route,
    )

    with _lock:
        _monitors[monitor_id] = state

    _start_timer(state)

    ticks_display = "infinite" if ticks == -1 else str(ticks)
    logger.info(
        "Monitor started [%s] for session %s: every %ss, %s tick(s): %r",
        monitor_id[:8], session_id[:8], interval, ticks_display, message[:60],
    )

    return json.dumps({
        "success": True,
        "monitor_id": monitor_id,
        "monitor_message": message,
        "interval_seconds": interval,
        "ticks": ticks,
        "deliver": deliver,
        "subagent_context": subagent_context,
        "delivery_path": "gateway" if route is not None else "in_process",
    })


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


def handle_list_monitors(args: dict, **kw) -> str:
    """List all active monitors for the current session."""
    session_id = kw.get("session_id") or os.environ.get("HERMES_SESSION_ID", "")
    if not session_id:
        return json.dumps({"error": "No session_id available"})

    with _lock:
        active = [
            {
                "monitor_id": m.monitor_id,
                "message": m.message,
                "interval_seconds": m.interval_seconds,
                "ticks_remaining": m.ticks_remaining,
                "tick_count": m.tick_count,
                "enabled": m.enabled,
            }
            for m in _monitors.values()
            if m.session_id == session_id and m.enabled
        ]
    return json.dumps({"success": True, "monitors": active, "count": len(active)})


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

ADD_MONITOR_SCHEMA = {
    "name": "add_monitor",
    "description": (
        "Inject a message into the conversation every N seconds.  "
        "This periodic monitor's message wakes the agent up to "
        "take action.  Use for periodic checks, reminders, or keeping the "
        "agent aware of changing state during long operations."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": (
                    "Message text to inject into the conversation each "
                    "tick.  The agent receives this as if it were user "
                    "input delivered mid-turn."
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
                    "Delivery mode. 'local': steer parent every tick. "
                    "'discord': post to Discord. 'disposable': spawn a "
                    "background subagent each tick; subagent reports back "
                    "only if actionable, then exits."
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
        "List this session's active monitors.  Shows "
        "message, interval, ticks remaining, and tick count."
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
