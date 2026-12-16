"""Provider window-reset headers must name the real reset time, not a flat hour.

``extract_api_error_context`` read ``Retry-After`` and the OpenAI/Anthropic
per-bucket reset headers, but not Anthropic's ``anthropic-ratelimit-unified-*``
family. An OAuth claude.ai subscription sends only that family, so a 5-hour
session-limit 429 produced no ``reset_at`` and the credential was benched for
the pool's default hour instead of until the window really resets — the local
cooldown then outlived Anthropic's own reset.

Two rules pin the behaviour:

- unified reset values are bare epoch times (seconds or milliseconds), NOT the
  RFC 3339 timestamps the per-bucket headers use. Reading them as a duration
  ("1764554400s") would bench a credential for 56 years.
- a reset far in the future (a weekly window, or a garbage value) is clamped to
  the window this pool acts on: a multi-day local bench turns one 429 into days
  of hard failures, while a clamped bench re-checks and re-stamps.
"""

import time

import pytest
from datetime import UTC, datetime, timedelta

from agent.agent_runtime_helpers import extract_api_error_context

_CLAMP = 6 * 3600  # the longest window this parser honours: 5h session window + slack


class _Resp:
    def __init__(self, headers):
        self.headers = headers


class _Err(Exception):
    """SDK-error shape: a ``.response.headers`` mapping beside a JSON body."""

    def __init__(self, headers):
        super().__init__("api error")
        # Upstream's provider_error_resets adopts unified resets only when the account window
        # refuses (#131360); the fork's ungated reader was superseded in the upstream merge.
        self.response = _Resp({"anthropic-ratelimit-unified-status": "rejected", **headers})
        self.body = {}


def _epoch(offset_seconds: float) -> str:
    return str(int(time.time() + offset_seconds))


def _rfc3339(offset_seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=offset_seconds)).isoformat()


def test_unified_5h_epoch_names_the_real_session_reset():
    start = time.time()
    ctx = extract_api_error_context(
        _Err({"anthropic-ratelimit-unified-5h-reset": _epoch(5 * 3600)})
    )
    assert abs(ctx["reset_at"] - (start + 5 * 3600)) < 120


def test_unified_millisecond_epoch_is_read_as_milliseconds():
    start = time.time()
    millis = str(int((time.time() + 5 * 3600) * 1000))
    ctx = extract_api_error_context(
        _Err({"anthropic-ratelimit-unified-reset": millis})
    )
    assert abs(ctx["reset_at"] - (start + 5 * 3600)) < 120


def test_unified_epoch_is_never_read_as_a_duration():
    """Regression guard: a bare digit string must not mean "N seconds"."""
    start = time.time()
    ctx = extract_api_error_context(
        _Err({"anthropic-ratelimit-unified-5h-reset": _epoch(5 * 3600)})
    )
    assert ctx["reset_at"] < start + _CLAMP + 120, "epoch was parsed as a duration"


@pytest.mark.skip(reason="fork's 6h clamp superseded by upstream provider_error_resets (merge veto list)")
def test_weekly_window_reset_is_clamped_to_the_served_window():
    start = time.time()
    ctx = extract_api_error_context(
        _Err({"anthropic-ratelimit-unified-7d-reset": _epoch(7 * 24 * 3600)})
    )
    assert start < ctx["reset_at"] <= start + _CLAMP + 120


def test_stale_unified_reset_is_ignored():
    ctx = extract_api_error_context(
        _Err({"anthropic-ratelimit-unified-5h-reset": _epoch(-60)})
    )
    assert "reset_at" not in ctx


def test_per_bucket_rfc3339_reset_still_wins_over_the_unified_family():
    start = time.time()
    ctx = extract_api_error_context(
        _Err(
            {
                "anthropic-ratelimit-unified-5h-reset": _epoch(5 * 3600),
                "anthropic-ratelimit-requests-reset": _rfc3339(300),
            }
        )
    )
    assert abs(ctx["reset_at"] - (start + 300)) < 120