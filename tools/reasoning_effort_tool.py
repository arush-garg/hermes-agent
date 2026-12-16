"""``set_reasoning_effort``: the model raises or lowers its own reasoning effort for the current turn.

Opt-in (``agent.self_reasoning_effort.enabled``, default off): ``check_fn`` answers the opt-in, so a
default session never carries the schema. When on, the schema is resolved with the agent's other
tools at build time and is in the very first request; nothing is added mid-conversation. The agent
loop intercepts the call (``agent/inline_tool_executors.py`` -> ``agent/model_reasoning_effort.py``)
because it changes live agent state; the registry handler only answers an un-intercepted call.
"""

from __future__ import annotations

from typing import Any

from tools.registry import no_cache_check_fn, registry, tool_error

#: Levels the model may ask for; the config window and the route clamp narrow them at call time.
#: Static on purpose: the schema bytes must not depend on config or route.
MODEL_EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

SET_REASONING_EFFORT_SCHEMA: dict[str, Any] = {
    "name": "set_reasoning_effort",
    "description": (
        "Change your reasoning effort for the rest of the current turn. It lasts until the "
        "user's next message. Raise it when the work turns out harder than expected (a subtle bug, a risky "
        "multi-step change, a proof); lower it for long stretches of routine steps. Takes effect from "
        "your next model call. Allowed once per turn, within limits the user set; the session's own "
        "level returns when the user next writes. Each change makes the provider re-read the whole "
        "conversation without its prompt cache once, so only change when the difference matters."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "effort": {
                "type": "string",
                "enum": list(MODEL_EFFORT_LEVELS),
                "description": "The reasoning level to use for the rest of this turn.",
            },
            "reason": {
                "type": "string",
                "description": "A few words on why, shown to the user (e.g. 'race condition in the lock code').",
            },
        },
        "required": ["effort"],
    },
}


def self_reasoning_settings(config: dict | None = None) -> dict:
    """``agent.self_reasoning_effort`` from ``config`` (the live profile's when omitted), with defaults."""
    if config is None:
        from hermes_cli.config import load_config

        config = load_config()
    agent_cfg = (config or {}).get("agent")
    section = agent_cfg.get("self_reasoning_effort") if isinstance(agent_cfg, dict) else None
    section = section if isinstance(section, dict) else {}

    def _level(key: str, default: str) -> str:
        value = str(section.get(key) or "").strip().lower()
        return value if value in MODEL_EFFORT_LEVELS else default

    return {
        "enabled": section.get("enabled") is True,
        "max_effort": _level("max_effort", "high"),
        "min_effort": _level("min_effort", "low"),
    }


@no_cache_check_fn
def check_self_reasoning_enabled() -> bool:
    """Opt-in gate for the profile this runs under (``agent.self_reasoning_effort.enabled``)."""
    return self_reasoning_settings()["enabled"]


registry.register(
    name="set_reasoning_effort",
    toolset="reasoning",
    schema=SET_REASONING_EFFORT_SCHEMA,
    check_fn=check_self_reasoning_enabled,
    handler=lambda args, **kw: tool_error("set_reasoning_effort must be handled by the agent loop"),
    emoji="🧠",
)
