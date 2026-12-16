"""The model's own reasoning-effort change for the rest of a turn (``set_reasoning_effort``).

Opt-in via ``agent.self_reasoning_effort`` (``tools/reasoning_effort_tool.py`` owns the schema and the
gate). The change lives only in ``agent.reasoning_config``, which reaches the wire as a request field
and never touches the system prompt, the tool schemas or a past message. Providers still price it:
a top-level effort/thinking change re-writes the cached conversation prefix once on Anthropic and
OpenAI Responses (see PLAN_self_reasoning_effort.md), so a change is allowed once per user turn and
the session's level comes back when the turn ends (:func:`end_turn_overrides`, called from every
turn exit), never silently later.

It never applies when the session runs a level the user chose (``/reasoning``, ``--reasoning``, a
Desktop pick, a one-turn ``/model --reasoning``, an API request's level): those differ from what the
profile's config resolves to for the model. Nor without a baseline to move from (unset effort on a
route with no profile default, or reasoning off): moving there would switch thinking on or off
mid-conversation, a mode switch rather than a level change.
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Optional

from tools.registry import tool_error

logger = logging.getLogger(__name__)

#: Agent attribute holding the turn's baseline while a model change is in force (None otherwise).
STATE_ATTR = "_model_effort_state"


def _level_of(cfg: Optional[dict]) -> Optional[str]:
    """The ladder level a reasoning config asks for: ``none`` when off, None when unset."""
    if not isinstance(cfg, dict):
        return None
    if cfg.get("enabled") is False:
        return "none"
    return str(cfg.get("effort") or "medium").strip().lower()


def _user_chose_level(agent: Any, baseline: Optional[dict]) -> bool:
    """True when the session's effort is not the profile's configured one for this model."""
    from hermes_cli.config import load_config
    from hermes_constants import resolve_reasoning_config

    configured = resolve_reasoning_config(load_config() or {}, getattr(agent, "model", "") or "")
    return _level_of(baseline) != _level_of(configured)


def _model_lacks_reasoning(agent: Any) -> bool:
    try:
        from agent.models_dev import get_model_capabilities

        caps = get_model_capabilities(agent.provider, agent.model, allow_network=False)
    except Exception:  # health: allow BLE001 -- an unreadable catalog means "unknown", the wire clamps decide
        return False
    return caps is not None and caps.supports_reasoning is False


def _refusal(agent: Any, settings: dict) -> Optional[str]:
    """Why the session cannot take a model change right now, else None."""
    if not settings["enabled"]:
        return "Changing reasoning effort is turned off (agent.self_reasoning_effort.enabled)."
    if getattr(agent, STATE_ATTR, None):
        return "Reasoning effort was already changed once this turn; the session's level returns when the user next writes."
    if getattr(agent, "_voice_route_state", None):
        return "This turn runs on the voice route's reasoning setting, which the model cannot change."
    if getattr(agent, "_reasoning_effort_rejected", False):
        return "This model route rejected an explicit reasoning effort earlier in the session."
    if _model_lacks_reasoning(agent):
        return f"{agent.model} has no reasoning-effort control."
    return None


def _baseline_refusal(agent: Any, baseline: Optional[dict]) -> Optional[str]:
    if _user_chose_level(agent, getattr(agent, "reasoning_config", None)):
        return "The user chose this session's reasoning level; it stays as set."
    if baseline is None:
        return ("No reasoning level is configured for this session (agent.reasoning_effort is unset), "
                "so a change would switch thinking on mid-conversation.")
    if _level_of(baseline) == "none":
        return "Reasoning is turned off for this session."
    return None


def _target_level(current: str, requested: str, settings: dict) -> tuple[Optional[str], str]:
    """``(level, note)``: the level to switch to inside the configured window, or ``(None, why)``."""
    from agent.reasoning_effort import EFFORT_LADDER

    idx = EFFORT_LADDER.index
    cur = idx(current) if current in EFFORT_LADDER else idx("medium")
    req = idx(requested)
    target = min(max(req, idx(settings["min_effort"])), idx(settings["max_effort"]))
    if target == cur or (req > cur) != (target > cur):
        bound = settings["max_effort"] if req > cur else settings["min_effort"]
        why = (f"already at {current}" if req == cur
               else f"{current} is already at or past the user's limit of {bound}")
        return None, why
    note = "" if target == req else f"{requested} is beyond the user's limit; using {EFFORT_LADDER[target]}"
    return EFFORT_LADDER[target], note


def _route_sends_same(agent: Any, current: str, target: str) -> Optional[str]:
    """The level the route's entry clamp sends for both, when they collapse to one."""
    from agent.reasoning_effort import clamp_effort, route_supported_efforts

    supported = route_supported_efforts(agent.provider, agent.model, getattr(agent, "api_mode", None))
    sent = clamp_effort(target, supported)
    return sent if sent == clamp_effort(current, supported) else None


def set_reasoning_effort(agent: Any, args: dict) -> str:
    """Inline executor: apply the model's requested level for the rest of this turn."""
    from agent.reasoning_params import unset_reasoning_default
    from tools.reasoning_effort_tool import MODEL_EFFORT_LEVELS, self_reasoning_settings

    requested = str(args.get("effort") or "").strip().lower()
    if requested not in MODEL_EFFORT_LEVELS:
        return tool_error(f"effort must be one of: {', '.join(MODEL_EFFORT_LEVELS)}")
    settings = self_reasoning_settings()
    if (why := _refusal(agent, settings)) is not None:
        return tool_error(why, changed=False)
    session_cfg = getattr(agent, "reasoning_config", None)
    baseline = session_cfg if session_cfg is not None else unset_reasoning_default(agent)
    if (why := _baseline_refusal(agent, baseline)) is not None or baseline is None:
        return tool_error(why or "No reasoning level to change from.", changed=False)
    current = _level_of(baseline) or "medium"
    target, note = _target_level(current, requested, settings)
    if target is None:
        return json.dumps({"changed": False, "effort": current, "note": note})
    if (sent := _route_sends_same(agent, current, target)) is not None:
        return json.dumps({"changed": False, "effort": current,
                           "note": f"this model route sends {sent} for both {current} and {target}"})
    setattr(agent, STATE_ATTR, {
        "reasoning_config": copy.deepcopy(session_cfg),
        "effort_rejected": bool(getattr(agent, "_reasoning_effort_rejected", False)),
    })
    agent.reasoning_config = {**baseline, "enabled": True, "effort": target}
    reason = " ".join(str(args.get("reason") or "").split())[:120]
    _notify(agent, current, target, reason)
    return json.dumps({
        "changed": True, "effort": target, "previous": current,
        "applies": "from your next model call until the user's next message",
        **({"note": note} if note else {}),
    })


def _notify(agent: Any, current: str, target: str, reason: str) -> None:
    from agent.reasoning_effort import effort_display_label

    label = effort_display_label(target, agent.provider, agent.model, getattr(agent, "api_mode", None))
    line = f"🧠 Reasoning effort {current} → {label} for the rest of this turn"
    logger.info("%s%s (model request%s)", getattr(agent, "log_prefix", ""), line, f": {reason}" if reason else "")
    emit = getattr(agent, "_emit_status", None)
    if callable(emit):
        emit(f"{line} ({reason})" if reason else line)


def restore_model_effort(agent: Any) -> None:
    """Put the session's level back after a model change (idempotent)."""
    state = getattr(agent, STATE_ATTR, None)
    if not state:
        return
    setattr(agent, STATE_ATTR, None)
    agent.reasoning_config = state["reasoning_config"]
    if not state["effort_rejected"]:
        # A route that 400'd on the raised level said nothing about the session's own level.
        agent._reasoning_effort_rejected = False


def end_turn_overrides(agent: Any) -> None:
    """Undo every turn-scoped runtime override: the model's effort change, then the voice route."""
    from agent.voice_turn_route import end_voice_turn_route

    restore_model_effort(agent)
    end_voice_turn_route(agent)
