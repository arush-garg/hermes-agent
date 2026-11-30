"""Subagent startup leases follow the same model-scoped, OAuth-first ladder as select()."""
import json
import time

import pytest

from agent.credential_pool import load_pool
from hermes_cli.config import atomic_config_write

MODEL = "claude-sonnet-5-5"


@pytest.fixture
def auth_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    atomic_config_write(tmp_path / "config.yaml", {
        "model": {"provider": "anthropic", "default": MODEL},
        "auth": {"anthropic_oauth_first": True, "adopt_external_logins": False},
    })
    rows = [
        {"id": "paid", "source": "manual", "auth_type": "api_key", "priority": 0,
         "access_token": "test-paid-key", "label": "paid"},
        # A cooldown on an unrelated model must not hide the subscription from a sonnet child.
        {"id": "subscription", "source": "manual:hermes_pkce", "auth_type": "oauth", "priority": 1,
         "access_token": "cc-test-subscription", "label": "subscription",
         "model_cooldowns": {"claude-other": time.time() + 3600}},
    ]
    (tmp_path / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {"anthropic": rows}}))
    return tmp_path


def test_model_scoped_lease_prefers_oauth(auth_home):
    pool = load_pool("anthropic")
    for _ in range(4):
        leased = pool.acquire_lease(model=MODEL)
        assert leased == "subscription"


def test_lease_falls_back_to_key_when_oauth_cooled_for_that_model(auth_home):
    pool = load_pool("anthropic")
    assert pool.acquire_lease(model="claude-other") == "paid"
