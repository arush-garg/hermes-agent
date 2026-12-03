"""Provider rate-limit reset headers for ``extract_api_error_context``.

Sibling of ``agent/agent_runtime_helpers.py`` (which keeps the public
``extract_api_error_context``); the header families change far more often than
the error-context shape, so they live here. Every family resolves to
``context["reset_at"]``, which the credential pool turns into a cooldown.

Three value dialects, and a parser written for one silently drops the others:

- OpenAI per-bucket RELATIVE durations: ``x-ratelimit-reset-requests: "6m0s"``.
- Anthropic per-bucket RFC 3339 instants:
  ``anthropic-ratelimit-requests-reset: 2026-12-02T17:00:00Z``.
- Anthropic unified windows (claude.ai subscription logins — the OAuth path,
  which carries no per-bucket family): ``anthropic-ratelimit-unified-5h-reset``
  and ``anthropic-ratelimit-unified-reset`` are bare epoch times, in seconds or
  milliseconds. Reading one as a duration benches a credential for ~56 years
  (1.7e9 seconds), so a bare digit run is epoch-only and never falls through to
  the duration parser.

Note the coding-plan proxy (``sk-ant-oat*``) does not forward these headers at
all; there the OAuth usage endpoint remains the source of truth.
"""

from __future__ import annotations

import re
import time
from typing import Any, Optional

from agent.credential_pool import _parse_absolute_timestamp

# OpenAI-style relative windows: "6m0s", "1.5s", "20ms", "1h2m3s" (also a bare number of seconds).
_DURATION_COMPONENT_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_DURATION_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}

# Lowest-priority reset sources, after Retry-After and x-ratelimit-reset. Ordered
# by how often each names the limit that actually rejected the call: Anthropic's
# 5-hour session window (the unified OAuth limit) before the generic unified
# alias, and the weekly window last so a 5-hour bench is preferred when both are
# present.
_VENDOR_RESET_HEADERS = (
    "x-ratelimit-reset-requests",
    "x-ratelimit-reset-tokens",
    "anthropic-ratelimit-requests-reset",
    "anthropic-ratelimit-tokens-reset",
    "anthropic-ratelimit-unified-5h-reset",
    "anthropic-ratelimit-unified-reset",
    "anthropic-ratelimit-unified-7d-reset",
)

# A bench is a local inference, not a provider promise. A reset further out than
# the window this pool acts on (the 5-hour session window plus slack) turns one
# 429 into days of hard failures, so it is clamped: a clamped bench re-checks and
# re-stamps on the next attempt instead of parking the credential.
_VENDOR_RESET_MAX_SECONDS = 6 * 3600


def _duration_string_seconds(text: str) -> Optional[float]:
    raw = text.strip().lower()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    parts = _DURATION_COMPONENT_RE.findall(raw)
    if not parts or "".join(n + u for n, u in parts) != raw:
        return None
    return sum(float(n) * _DURATION_UNIT_SECONDS[u] for n, u in parts)


def _epoch_seconds_until(value: str, now: float) -> Optional[float]:
    """Seconds until a bare epoch timestamp, or None if it is not usable.

    Anthropic writes epoch seconds (10 digits) or milliseconds (13+); the
    microsecond form is scaled as well. A stamp at or before *now* is a stale
    header and is ignored.
    """
    stamp = float(value.strip())
    if stamp >= 1e15:
        stamp /= 1e6
    elif stamp >= 1e12:
        stamp /= 1e3
    return stamp - now if stamp > now else None


def _set_reset_from_vendor_headers(context: dict[str, Any], headers: Any) -> None:
    now = time.time()
    for name in _VENDOR_RESET_HEADERS:
        value = headers.get(name)
        if not isinstance(value, str) or not value.strip():
            continue
        if value.strip().isdigit():
            # Epoch header: a digit run is never a duration (see module docstring).
            seconds = _epoch_seconds_until(value, now)
        else:
            seconds = _duration_string_seconds(value)
            if seconds is None:
                absolute = _parse_absolute_timestamp(value)
                seconds = None if absolute is None else absolute - now
        if seconds is not None and seconds > 0:
            context["reset_at"] = now + min(seconds, _VENDOR_RESET_MAX_SECONDS)
            return