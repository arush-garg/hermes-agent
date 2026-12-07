"""On a subscription, what a monitor tick is worth depends on how much of the plan is left: a
watcher the user pointed at a subscription model is fine until the limit is nearly gone, and the
conversation may wake itself while the user's own threshold is met."""
from datetime import UTC, datetime

from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
from tools.monitor_cost import PAID, QUOTA, QuotaUsage, assess_monitor, build_profile, quota_usage

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
RESET = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)


def _conversation(oauth=True):
    return build_profile(provider="anthropic", model=OPUS, cache_ttl="5m", prompt_caching=True,
                         anthropic_oauth=oauth, context_tokens=180_000)


def _usage(session_left=94.0, week_left=33.0):
    return QuotaUsage("anthropic", (("Current session", session_left, None), ("Current week", week_left, RESET.isoformat())))


def _snapshot(*windows, **fields):
    return AccountUsageSnapshot(provider="anthropic", source="test", fetched_at=datetime.now(UTC),
                                windows=tuple(windows), **fields)


def test_a_conversation_may_wake_itself_while_the_users_threshold_is_met():
    report = assess_monitor(_conversation(), 1800, "local", usage=_usage(), self_wake_min_left=25)
    assert report["cost_class"] == QUOTA and report["warning"] is None and report["cheaper_alternatives"] == []
    assert "33% of the current week limit is left" in report["note"] and "25%" in report["note"]
    assert "re-bills the whole context" in report["note"]  # approved, but the cost is still stated
    assert report["usage"]["windows"][1] == {"label": "Current week", "left_percent": 33.0, "resets_at": RESET.isoformat()}


def test_below_the_users_threshold_the_self_wake_is_warned_with_alternatives():
    report = assess_monitor(_conversation(), 1800, "local", usage=_usage(), self_wake_min_left=40)
    assert report["note"] is None
    assert "Only 33% of the current week limit is left" in report["warning"] and "40%" in report["warning"]
    assert len(report["cheaper_alternatives"]) == 3


def test_plenty_of_usage_is_not_consent_when_the_user_set_no_threshold():
    report = assess_monitor(_conversation(), 1800, "local", usage=_usage(week_left=90.0))
    assert report["note"] is None and report["cheaper_alternatives"]
    assert "90% of the current week limit is left" in report["warning"]
    assert "not pre-approved" in report["warning"] and "monitor.self_wake_min_quota_left" in report["warning"]


def test_unreadable_usage_is_never_counted_as_plentiful():
    report = assess_monitor(_conversation(), 1800, "local", usage=None, self_wake_min_left=0)
    assert "could not be read" in report["warning"] and report["cheaper_alternatives"]


def test_per_token_billing_is_never_approved_by_usage():
    profile = _conversation(oauth=False)
    report = assess_monitor(profile, 1800, "local", usage=_usage(week_left=99.0), self_wake_min_left=0)
    assert profile.cost_class == PAID and "billed per token" in report["warning"] and report["note"] is None


def test_a_cheap_warm_tick_needs_no_approval_at_all():
    profile = build_profile(provider="anthropic", model=OPUS, cache_ttl="1h", prompt_caching=True,
                            anthropic_oauth=True, context_tokens=180_000)
    report = assess_monitor(profile, 1800, "local", usage=_usage(week_left=2.0))
    assert report["warning"] is None and report["note"] is None


def test_a_watcher_the_user_put_on_a_subscription_model_is_fine_until_the_limit_is_nearly_gone():
    sonnet = build_profile(provider="claude-cli", model=SONNET)
    assert sonnet.cost_class == QUOTA
    fine = assess_monitor(_conversation(), 600, "disposable", watcher=sonnet, usage=_usage())
    assert fine["warning"] is None and fine["cheaper_alternatives"] == []
    assert "claude-cli/claude-sonnet-5-5" in fine["note"] and "33% of the current week limit is left" in fine["note"]
    assert fine["est_input_tokens_per_hour"] == 150_000
    tight = assess_monitor(_conversation(), 600, "disposable", watcher=sonnet, usage=_usage(week_left=6.0))
    assert "Only 6% of the current week limit is left" in tight["warning"] and tight["cheaper_alternatives"]
    unread = assess_monitor(_conversation(), 600, "disposable", watcher=sonnet, usage=None)
    assert unread["warning"] is None and "claude-cli/claude-sonnet-5-5" in unread["note"]


def test_a_watcher_nobody_chose_is_still_warned_however_much_usage_is_left():
    report = assess_monitor(_conversation(), 600, "disposable", usage=_usage(week_left=99.0))
    assert report["runs_on"]["model"] == OPUS and "No watcher route is set" in report["warning"]


def test_a_model_family_limit_binds_only_that_family():
    snapshot = _snapshot(
        AccountUsageWindow("Current session", 6.0), AccountUsageWindow("Current week", 67.0, RESET),
        AccountUsageWindow("Opus week", 95.0, scope="model"), AccountUsageWindow("Sonnet week", 10.0, scope="model"),
    )
    assert quota_usage(snapshot, OPUS).tightest == ("Opus week", 5.0)
    assert quota_usage(snapshot, SONNET).tightest == ("Current week", 33.0)
    assert [label for label, _left, _reset in quota_usage(snapshot, SONNET).windows] == [
        "Current session", "Current week", "Sonnet week"]


def test_a_snapshot_without_percentages_reports_no_usage():
    assert quota_usage(None) is None
    assert quota_usage(_snapshot(AccountUsageWindow("Current week", None))) is None
    assert quota_usage(_snapshot(AccountUsageWindow("Current week", 50.0), unavailable_reason="API key")) is None
