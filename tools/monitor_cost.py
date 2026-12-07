"""What a monitor tick costs, by who runs it.

A ``deliver="local"`` tick is a full model call on the conversation that set the monitor. Once the
provider's prompt cache has expired, that call re-bills the whole context, which is free on a free
endpoint and expensive on a metered or subscription one. This module classifies the route and
turns (context size, cache lifetime, interval) into the estimate ``add_monitor`` returns.

On a subscription the same tick matters more or less depending on how much of the plan's limits is
left, so the estimate also reads the account's usage: a watcher the user pointed at a subscription
model is fine until the limit is nearly gone, and waking the conversation itself is fine while the
user's own threshold (``monitor.self_wake_min_quota_left``) is met.

Pure policy: no tool registration, agent modules imported inside functions.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

FREE, QUOTA, PAID, UNKNOWN = "free", "quota", "paid", "unknown"

# Cache lifetimes and billing multiples, relative to the base input price. One block so a provider
# change is a one-line edit.
# Anthropic explicit caching (platform.claude.com/docs/en/build-with-claude/prompt-caching):
# tier -> (lifetime seconds, cold-call multiple). A hit bills 0.1x and renews the lifetime.
_ANTHROPIC_TIERS = {"5m": (300, 1.25), "1h": (3600, 2.0)}
_ANTHROPIC_READ = 0.1
# Automatic prefix caching, no opt-in: provider -> (lifetime seconds, hit multiple, cold-call multiple).
# OpenAI GPT-5.6 and later (developers.openai.com/api/docs/guides/prompt-caching): 30-minute minimum
# lifetime, writes 1.25x, reads 0.1x; older models evict after 5-10 idle minutes, so 1800 is
# optimistic for them. xAI (docs.x.ai prompt caching): no published lifetime and entries may be
# evicted at any time, so 300 is an assumption; cached input is 0.25x on grok-4.6/4.7, no write premium.
_OPENAI_CACHE = (1800, 0.1, 1.25)
_XAI_CACHE = (300, 0.25, 1.0)
_AUTO_CACHE = {
    "openai": _OPENAI_CACHE, "openai-codex": _OPENAI_CACHE, "codex": _OPENAI_CACHE, "azure": _OPENAI_CACHE,
    "xai": _XAI_CACHE, "xai-oauth": _XAI_CACHE,
}
# A tick only counts as warm with margin for the model call that precedes the next one.
_WARM_MARGIN = 0.9
# Estimates, used only when the real number is unavailable.
_FRESH_SUBAGENT_TOKENS = 25_000
_DEFAULT_CONTEXT_TOKENS = 100_000
# Routes billed against a plan limit rather than per token.
_QUOTA_PROVIDERS = frozenset({
    "openai-codex", "claude-cli", "xai-oauth", "copilot", "copilot-acp", "qwen-oauth", "minimax-oauth",
})
# Route -> the provider whose usage endpoint reports its plan (default: the route itself).
_USAGE_PROVIDER = {"claude-cli": "anthropic", "codex": "openai-codex"}
# A watcher the user chose to run on a subscription model stops being fine below this much left.
_WATCHER_MIN_LEFT_PERCENT = 10.0
_DEFAULT_WATCHER_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class WakeCostProfile:
    provider: str
    model: str
    cost_class: str
    cache_ttl_seconds: Optional[int]  # None: no prompt cache on this route
    cache_read_multiplier: float
    cache_write_multiplier: float
    context_tokens: int  # 0 when unknown


@dataclass(frozen=True)
class QuotaUsage:
    """What is left of the plan limits that bind one route."""
    provider: str
    windows: tuple[tuple[str, float, Optional[str]], ...]  # (label, percent left, reset time ISO)

    @property
    def tightest(self) -> tuple[str, float]:
        label, left, _reset = min(self.windows, key=lambda window: window[1])
        return label, left

    def to_dict(self) -> dict:
        return {"provider": self.provider, "windows": [
            {"label": label, "left_percent": round(left, 1), "resets_at": reset}
            for label, left, reset in self.windows
        ]}


def quota_usage(snapshot: Any, model: str = "") -> Optional[QuotaUsage]:
    """Usage from an account snapshot, or None when it reports no percentages. Account-wide
    windows always count; a model-family window ("Opus week") counts only for that family."""
    windows = []
    for window in getattr(snapshot, "windows", None) or ():
        used, label = getattr(window, "used_percent", None), str(getattr(window, "label", "") or "")
        if not isinstance(used, (int, float)) or isinstance(used, bool) or not label:
            continue
        if getattr(window, "scope", "account") == "model" and label.split()[0].lower() not in (model or "").lower():
            continue
        reset = getattr(window, "reset_at", None)
        windows.append((label, max(0.0, 100.0 - float(used)), reset.isoformat() if reset is not None else None))
    if not windows or getattr(snapshot, "unavailable_reason", None):
        return None
    return QuotaUsage(str(getattr(snapshot, "provider", "") or ""), tuple(windows))


def read_quota_usage(profile: WakeCostProfile) -> Optional[QuotaUsage]:
    """Usage left on the subscription *profile* bills against (a recent cached reading, else one
    request to the provider), or None for a route with no plan or no usage endpoint."""
    if profile.cost_class != QUOTA:
        return None
    from agent.account_usage import fetch_account_usage
    from agent.account_usage_cache import cached_account_usage, snapshot_is_stale
    provider = _USAGE_PROVIDER.get(profile.provider, profile.provider)
    snapshot = cached_account_usage(provider)
    if snapshot_is_stale(snapshot):
        snapshot = fetch_account_usage(provider, read_only=True)
    return quota_usage(snapshot, profile.model)


def _pricing(model: str, provider: str, base_url: str) -> tuple[Any, str]:
    """(pricing entry or None, billing mode). A failed lookup (metadata fetch, unknown route) must
    not fail the monitor that asked, so it degrades to "no entry"."""
    from agent.usage_pricing import get_pricing_entry, resolve_billing_route
    try:
        mode = resolve_billing_route(model, provider=provider, base_url=base_url).billing_mode
        return get_pricing_entry(model, provider=provider, base_url=base_url), mode
    except Exception:
        logger.debug("Pricing lookup failed for %s/%s", provider, model, exc_info=True)
        return None, "unknown"


def _input_cost(entry: Any) -> Optional[float]:
    cost = getattr(entry, "input_cost_per_million", None)
    return None if cost is None else float(cost)


def _cost_class(provider: str, entry: Any, mode: str, anthropic_oauth: bool) -> str:
    cost = _input_cost(entry)
    if cost == 0 and mode != "subscription_included":
        return FREE
    if mode == "subscription_included" or provider in _QUOTA_PROVIDERS or anthropic_oauth:
        return QUOTA
    return PAID if cost else UNKNOWN


def _ratio(entry: Any, field: str) -> Optional[float]:
    cost, value = _input_cost(entry), getattr(entry, field, None)
    return float(value) / cost if cost and value is not None else None


def _cache_terms(
    provider: str, model: str, cache_ttl: Optional[str], prompt_caching: bool, entry: Any,
) -> tuple[Optional[int], float, float]:
    """(lifetime seconds, hit multiple, cold-call multiple) for the route."""
    read = _ratio(entry, "cache_read_cost_per_million")
    if prompt_caching:
        from agent.prompt_caching import effective_cache_ttl
        tier = effective_cache_ttl(cache_ttl, provider=provider, model=model)
        seconds, write = _ANTHROPIC_TIERS["1h" if tier == "1h" else "5m"]
        return seconds, _ANTHROPIC_READ if read is None else read, write
    if provider in _AUTO_CACHE:
        seconds, default_read, default_write = _AUTO_CACHE[provider]
        write = _ratio(entry, "cache_write_cost_per_million")
        return seconds, default_read if read is None else read, write or default_write
    return None, 1.0, 1.0


def build_profile(
    *, provider: str, model: str, base_url: str = "", cache_ttl: Optional[str] = None,
    prompt_caching: bool = False, anthropic_oauth: bool = False, context_tokens: int = 0,
    free_providers: Iterable[str] = (),
) -> WakeCostProfile:
    name = (provider or "").strip().lower()
    free = {str(item).strip().lower() for item in free_providers}
    if name in free:
        # Declared free by the user: skip the pricing lookup, nothing is billed either way.
        entry, cost_class = None, FREE
    else:
        entry, mode = _pricing(model, name, base_url)
        cost_class = _cost_class(name, entry, mode, anthropic_oauth)
    ttl, read, write = _cache_terms(name, model, cache_ttl, prompt_caching, entry)
    return WakeCostProfile(name, model or "", cost_class, ttl, read, write, max(int(context_tokens or 0), 0))


def _monitor_config(config: Optional[Mapping]) -> Mapping:
    if config is None:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly()
    section = config.get("monitor") if isinstance(config, Mapping) else None
    return section if isinstance(section, Mapping) else {}


def _context_tokens(agent: Any) -> int:
    compressor = getattr(agent, "context_compressor", None)
    for field in ("last_prompt_tokens", "last_real_prompt_tokens"):
        value = getattr(compressor, field, 0)
        if isinstance(value, int) and value > 0:
            return value
    return 0


def profile_for_agent(agent: Any, config: Optional[Mapping] = None) -> WakeCostProfile:
    """Profile of the conversation ``agent`` runs: what one more call on it would cost."""
    return build_profile(
        provider=getattr(agent, "provider", "") or "", model=getattr(agent, "model", "") or "",
        base_url=getattr(agent, "base_url", "") or "", cache_ttl=getattr(agent, "_cache_ttl", None),
        prompt_caching=bool(getattr(agent, "_use_prompt_caching", False)),
        anthropic_oauth=bool(getattr(agent, "_is_anthropic_oauth", False)),
        context_tokens=_context_tokens(agent),
        free_providers=_monitor_config(config).get("free_providers") or (),
    )


def watcher_route(
    config: Optional[Mapping], *, model: Optional[str] = None, provider: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """(provider, model) a disposable watcher runs on: per-monitor arguments, then
    ``monitor.watcher_provider`` / ``monitor.watcher_model``; None means "inherit"."""
    section = _monitor_config(config)

    def pick(argument: Optional[str], key: str) -> Optional[str]:
        return str(argument or "").strip() or str(section.get(key) or "").strip() or None

    return pick(provider, "watcher_provider"), pick(model, "watcher_model")


def watcher_profile(
    config: Optional[Mapping], provider: Optional[str], model: Optional[str],
) -> Optional[WakeCostProfile]:
    """Profile of the watcher route, or None when it inherits the session's delegation default."""
    if not provider:
        return None
    return build_profile(provider=provider, model=model or "",
                         free_providers=_monitor_config(config).get("free_providers") or ())


def _number(section: Mapping, key: str) -> Optional[float]:
    value = section.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def self_wake_min_left(config: Optional[Mapping]) -> Optional[float]:
    """Percent of every plan limit that must be left for a subscription conversation to wake
    itself (``monitor.self_wake_min_quota_left``); None when the user has not set one."""
    return _number(_monitor_config(config), "self_wake_min_quota_left")


def watcher_timeout(config: Optional[Mapping]) -> float:
    """Seconds one watcher run may take (``monitor.watcher_timeout_seconds``)."""
    seconds = _number(_monitor_config(config), "watcher_timeout_seconds")
    return seconds if seconds and seconds > 0 else _DEFAULT_WATCHER_TIMEOUT_SECONDS


def _fmt(tokens: float) -> str:
    return f"{tokens / 1e6:.1f}M" if tokens >= 1e6 else f"{round(tokens / 1e3)}k"


def _billing_phrase(cost_class: str) -> str:
    return {
        QUOTA: "This draws down the subscription's usage limit.",
        PAID: "This is billed per token.",
    }.get(cost_class, "Billing for this route is unknown; assume it is not free.")


def _watcher_label(watcher: Optional[WakeCostProfile]) -> str:
    if watcher is not None:
        return f"a watcher on {watcher.provider}/{watcher.model or 'its default model'}"
    return ("a watcher on a free or small model (set monitor.watcher_provider / monitor.watcher_model, "
            "or pass watcher_provider / watcher_model)")


def _left(usage: QuotaUsage) -> str:
    label, left = usage.tightest
    return f"{left:.0f}% of the {label.lower()} limit is left"


def _self_wake(profile: WakeCostProfile, usage: Optional[QuotaUsage], min_left: Optional[float]) -> tuple[bool, str]:
    """(approved, sentence about usage) for a costly tick on the conversation itself. Only a
    subscription can be approved by usage: per-token billing has no limit to have plenty of."""
    if profile.cost_class != QUOTA:
        return False, ""
    if usage is None:
        return False, "Usage left on the subscription could not be read, so it is not counted as plentiful."
    if min_left is None:
        return False, (f"{_left(usage).capitalize()}. The user has not pre-approved self-wakes on a subscription "
                       "(monitor.self_wake_min_quota_left is unset): get their go-ahead for this job first, "
                       "or use an alternative below.")
    if usage.tightest[1] >= min_left:
        return True, f"{_left(usage).capitalize()}, at or above the {min_left:.0f}% the user set for self-wakes."
    return False, f"Only {_left(usage)}; the user allows self-wakes at {min_left:.0f}% or more."


def _alternatives(profile: WakeCostProfile, watcher: Optional[WakeCostProfile]) -> list[str]:
    ttl = profile.cache_ttl_seconds
    interval_advice = (
        f"If this conversation must be ticked, keep ticks <= {int(_WARM_MARGIN * ttl)}s apart to stay on "
        "the warm cache, or make them rare (>= 1 hour)."
        if ttl else "If this conversation must be ticked, make ticks rare."
    )
    return [
        "Zero tokens: run a background shell watcher that exits when the job finishes, fails or stalls, "
        "with completion notification on; you are woken once, with the result.",
        f'deliver="disposable": {_watcher_label(watcher)} checks each tick and wakes this conversation '
        "only when something is actionable.",
        interval_advice,
    ]


def _result(profile: WakeCostProfile, **fields: Any) -> dict:
    return {
        "cost_class": profile.cost_class,
        "runs_on": {"provider": profile.provider, "model": profile.model},
        "context_tokens": 0, "cache_ttl_seconds": profile.cache_ttl_seconds,
        "cache_state_per_tick": "n/a", "est_input_tokens_per_tick": 0, "est_input_tokens_per_hour": 0,
        "usage": None, "note": None, "warning": None, "cheaper_alternatives": [], **fields,
    }


def _assess_disposable(runner: WakeCostProfile, interval_seconds: float, chosen: bool,
                       usage: Optional[QuotaUsage]) -> dict:
    """*chosen*: the watcher route was set by the user or the caller, not inherited."""
    if runner.cost_class == FREE:
        return _result(runner, cache_ttl_seconds=None)
    per_hour = int(_FRESH_SUBAGENT_TOKENS * 3600 / interval_seconds)
    cost = (f"Every tick starts a fresh watcher subagent on {runner.provider}/{runner.model} "
            f"(about {_fmt(_FRESH_SUBAGENT_TOKENS)} input tokens each, {_fmt(per_hour)} per hour). "
            f"{_billing_phrase(runner.cost_class)}")
    fields: dict[str, Any] = {
        "cache_ttl_seconds": None, "est_input_tokens_per_tick": _FRESH_SUBAGENT_TOKENS,
        "est_input_tokens_per_hour": per_hour, "usage": usage.to_dict() if usage else None,
    }
    tight = usage is not None and usage.tightest[1] < _WATCHER_MIN_LEFT_PERCENT
    if chosen and not tight:
        fields["note"] = cost + (f" {_left(usage).capitalize()}." if usage else "")
        return _result(runner, **fields)
    reason = (f"Only {_left(usage)}." if tight
              else "No watcher route is set, so the watcher runs on the session's default delegation model.")
    fields["warning"] = (
        f"{cost} {reason} Point the watcher at a free model with monitor.watcher_provider / "
        "monitor.watcher_model in config, or the watcher_provider / watcher_model arguments."
    )
    fields["cheaper_alternatives"] = [
        "Zero tokens: run a background shell watcher that exits when the job finishes, fails or "
        "stalls, with completion notification on; you are woken once, with the result.",
    ]
    return _result(runner, **fields)


def _local_warning(profile: WakeCostProfile, interval: float, warm: bool, context: int,
                   assumed: bool, per_tick: int, per_hour: int) -> str:
    size = f"~{_fmt(context)} tokens of context" + (" (context size unknown; assuming 100k)" if assumed else "")
    head = f"Each tick is a full model call on this conversation ({profile.provider}/{profile.model}, {size})."
    ttl = profile.cache_ttl_seconds
    if warm:
        body = (f"Ticks every {int(interval)}s stay on the warm cache (lifetime {ttl}s) but still bill about "
                f"{_fmt(per_tick)} input-token equivalents each, {_fmt(per_hour)} per hour: more than one "
                "full re-read of the context every hour.")
    elif ttl:
        body = (f"At {int(interval)}s between ticks the prompt cache (lifetime {ttl}s, {ttl // 60} min) has "
                f"expired, so every tick re-bills the whole context: about {_fmt(per_tick)} input-token "
                f"equivalents per tick, {_fmt(per_hour)} per hour.")
    else:
        body = (f"This route has no prompt cache, so every tick bills the whole context: about "
                f"{_fmt(per_tick)} input tokens per tick, {_fmt(per_hour)} per hour.")
    return f"{head} {body} {_billing_phrase(profile.cost_class)}"


def _assess_local(profile: WakeCostProfile, interval: float, watcher: Optional[WakeCostProfile],
                  usage: Optional[QuotaUsage], min_left: Optional[float]) -> dict:
    ttl = profile.cache_ttl_seconds
    warm = ttl is not None and interval <= _WARM_MARGIN * ttl
    assumed = profile.context_tokens <= 0
    context = _DEFAULT_CONTEXT_TOKENS if assumed else profile.context_tokens
    per_tick = int(context * (profile.cache_read_multiplier if warm else profile.cache_write_multiplier))
    per_hour = int(per_tick * 3600 / interval)
    fields: dict[str, Any] = {
        "context_tokens": context, "cache_state_per_tick": "warm" if warm else "cold",
        "est_input_tokens_per_tick": per_tick, "est_input_tokens_per_hour": per_hour,
        "usage": usage.to_dict() if usage else None,
    }
    if profile.cost_class != FREE and (not warm or per_hour > context):
        approved, usage_text = _self_wake(profile, usage, min_left)
        text = _local_warning(profile, interval, warm, context, assumed, per_tick, per_hour)
        if approved:
            fields["note"] = f"{text} {usage_text}"
        else:
            fields["warning"] = f"{text} {usage_text}".rstrip()
            fields["cheaper_alternatives"] = _alternatives(profile, watcher)
    return _result(profile, **fields)


def assess_monitor(
    profile: WakeCostProfile, interval_seconds: float, deliver: str, *,
    watcher: Optional[WakeCostProfile] = None, usage: Optional[QuotaUsage] = None,
    self_wake_min_left: Optional[float] = None,
) -> dict:
    """Cost estimate for a monitor: what runs each tick, whether the cache will be warm, tokens per
    tick and per hour, and either a ``note`` (fine as set up) or a ``warning`` with cheaper
    alternatives. *usage* is what is left on the plan of the route that runs the tick (the watcher
    for ``disposable``, the conversation for ``local``); *self_wake_min_left* is the user's
    threshold for letting a subscription conversation wake itself."""
    interval = max(float(interval_seconds), 1.0)
    if deliver == "disposable":
        return _assess_disposable(watcher or profile, interval, watcher is not None, usage)
    if deliver == "local":
        return _assess_local(profile, interval, watcher, usage, self_wake_min_left)
    return _result(profile)
