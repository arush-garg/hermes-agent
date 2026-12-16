"""sessions_peers list/send over gateway route-key aliases.

A gateway turn leases the active-session registry under its ROUTE key
(``agent:main:local:dm:<chat_id>``, surface ``gateway:local``) while the CLI client leases the same
conversation under its session id: the list showed the caller to itself under the route key and
every gateway-served peer twice. The caller must be excluded under all of its ids, a conversation's
aliases collapse into one row, and a send addressed by an alias still reaches the session id.
"""
import json
import os
import time

import pytest

ME = "local-me0000aaaaaa"
TARGET = "local-pe0000bbbbbb"


def _lease(i, sid, surface, metadata=None):
    return {"lease_id": f"lease-{i}", "session_id": sid, "pid": os.getpid(), "surface": surface,
            "metadata": metadata or {"live_session_id": sid}, "started_at": time.time(), "updated_at": time.time()}


def _route_lease(i, chat_id):
    key = f"agent:main:local:dm:{chat_id}"
    return _lease(i, key, "gateway:local", {"platform": "local", "chat_id": chat_id, "user_id": "u",
                                             "live_session_id": key})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from tools import peer_inbox, session_peers_tool as tool
    peer_inbox._presence_cache.clear()
    monkeypatch.setattr(tool, "SEND_WAIT_SECONDS", 0.0)

    from hermes_state import SessionDB
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session(ME, "cli", cwd="/me")
    db.create_session(TARGET, "cli", cwd="/repo/target")
    db.set_session_title(TARGET, "Target work")
    db.close()
    entries = [_lease(0, ME, "cli"), _route_lease(1, ME), _lease(2, TARGET, "cli"), _route_lease(3, TARGET)]
    reg = tmp_path / "runtime" / "active_sessions.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"entries": entries}))
    for sid in (ME, TARGET):  # both served by the gateway receiver
        peer_inbox.write_presence(sid, pid=os.getpid(), surface="gateway:local", busy=False, title="")
    yield tool, peer_inbox
    peer_inbox._presence_cache.clear()


def _call(tool, session_id=ME, **args):
    return json.loads(tool.handle_sessions_peers(args, session_id=session_id))


def test_list_omits_self_aliases_and_collapses_a_conversation(env):
    tool, _ = env
    sessions = _call(tool, action="list")["sessions"]
    assert [s["id"] for s in sessions] == [TARGET], sessions
    row = sessions[0]
    assert row["can_receive"] is True and row["inbound"] == "accept"
    assert row["title"] == "Target work" and row["cwd"] == "/repo/target"


@pytest.mark.parametrize("to", [f"agent:main:local:dm:{TARGET}", TARGET[-6:], TARGET])
def test_send_by_alias_or_short_id_reaches_the_session_id(env, to):
    tool, inbox = env
    out = _call(tool, action="send", to=to, message="hi")
    assert out["status"] == "queued" and out["to"] == TARGET, out
    envelope = inbox.claim_next(TARGET)
    assert envelope["from_session_id"] == ME and envelope["body"] == "hi"


def test_send_to_own_route_key_is_refused(env):
    tool, inbox = env
    out = _call(tool, action="send", to=f"agent:main:local:dm:{ME}", message="hi")
    assert out["status"] == "refused"
    assert not inbox.has_pending(ME)


def test_gateway_turn_excludes_its_own_route_key(env, tmp_path):
    """A messaging-platform turn knows its route key only from the session context."""
    tool, _ = env
    from gateway.session_context import clear_session_vars, set_session_vars
    reg = tmp_path / "runtime" / "active_sessions.json"
    data = json.loads(reg.read_text())
    data["entries"].append(_lease(9, "agent:main:telegram:dm:42", "gateway:telegram",
                                  {"platform": "telegram", "chat_id": "42", "live_session_id": "x"}))
    reg.write_text(json.dumps(data))
    tokens = set_session_vars(platform="telegram", chat_id="42", chat_type="dm", user_id="42",
                              session_key="agent:main:telegram:dm:42", session_id="20261215_tg_cccccc")
    try:
        ids = [s["id"] for s in _call(tool, session_id="20261215_tg_cccccc", action="list")["sessions"]]
    finally:
        clear_session_vars(tokens)
    assert "agent:main:telegram:dm:42" not in ids
    assert sorted(ids) == sorted([ME, TARGET])
