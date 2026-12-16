"""Pure-data factory for the ``agent`` section's reasoning knobs (see DEFAULT_CONFIG["agent"]).

Pure-data leaf module — must not import from hermes_cli.config. Comments are the user-facing
docs of config.yaml.
"""


def _reasoning_defaults():
    """``agent.reasoning_overrides`` / ``reasoning_echo`` / ``self_reasoning_effort``, in config.yaml
    order. A fresh dict per call, so DEFAULT_CONFIG never shares a nested default."""
    return {
        # Model name (any reasonable spelling) -> effort level; overrides agent.reasoning_effort
        # when the current model matches. Edit in config.yaml (no CLI support: dots in keys).
        "reasoning_overrides": {},
        # Stored reasoning is replayed to every provider that can read it by default. This flag
        # only adds the must-echo " " pad on reasoning-less tool-call turns, which DeepSeek,
        # Kimi/Moonshot and Xiaomi MiMo require (auto-detected by provider name/host). Set
        # `reasoning_echo: true` on a `model:` or `fallback_providers:` entry for a custom gateway
        # proxying one of them. Strict providers (Mistral, Groq, Cerebras) never get the field.
        "reasoning_echo": False,
        # Opt-in: give the model a set_reasoning_effort tool to raise or lower its own effort for
        # the rest of the current turn (agent/model_reasoning_effort.py). The session's level comes
        # back when the user next writes. At most one change per turn, kept within
        # [min_effort, max_effort]; never changes a level the user chose for the session
        # (/reasoning, --reasoning, a Desktop pick) and stays inert without an explicit
        # agent.reasoning_effort baseline or with reasoning off. Cost: on Anthropic and OpenAI
        # Responses a top-level effort change re-writes the cached conversation prefix once, so a
        # turn that uses it pays that twice (change + restore). Applies from the next session.
        "self_reasoning_effort": {"enabled": False, "max_effort": "high", "min_effort": "low"},
    }
