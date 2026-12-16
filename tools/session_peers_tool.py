"""sessions_peers: list live Hermes sessions on this machine and send one a short message.

Transport is tools/peer_inbox.py; the receiving session injects the message like a /steer,
framed with a PEER marker (no user authority).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from tools import peer_inbox
from tools.registry import registry

log = logging.getLogger(__name__)

# Patchable so tests don't wait: how long ``send`` polls for a delivery receipt.
SEND_WAIT_SECONDS = 3.0
SEND_POLL_INTERVAL = 0.1
SHORT_ID_LEN = 6
MAX_MESSAGE_CHARS = 8000


def _home() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def _own_session_id(kw: dict) -> str:
    return str(kw.get("session_id") or os.environ.get("HERMES_SESSION_ID", "") or "")


def _session_rows(session_ids: list[str]) -> dict[str, dict[str, Any]]:
    """state.db rows for ``session_ids`` (read-only; missing db → {})."""
    db_path = _home() / "state.db"
    if not session_ids or not db_path.is_file():
        return {}
    from hermes_state import SessionDB
    rows: dict[str, dict[str, Any]] = {}
    try:
        db = SessionDB(db_path=db_path, read_only=True)
    except Exception as exc:
        log.debug("sessions_peers: state.db unavailable: %s", exc)
        return {}
    try:
        for sid in session_ids:
            try:
                row = db.get_session(sid)
            except Exception:
                row = None
            if row:
                rows[sid] = dict(row)
    finally:
        db.close()
    return rows


def _title_of(row: dict[str, Any] | None, presence: dict[str, Any] | None) -> str:
    row = row or {}
    return str(row.get("title") or row.get("display_name") or (presence or {}).get("title") or "")


def _canonical_id(entry: dict[str, Any]) -> str:
    """The session id a registry lease stands for. A gateway turn leases its ROUTE key
    (``agent:main:local:dm:<chat_id>``); a local route's chat id IS the session id, so that lease is
    an alias of the conversation, not a second peer."""
    sid = str(entry.get("session_id") or "")
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    chat_id = str(meta.get("chat_id") or "")
    if sid.startswith("agent:") and meta.get("platform") == "local" and chat_id:
        return chat_id
    return sid


def _self_ids(self_id: str) -> set[str]:
    """Every id the caller is known by: its session id, the gateway route key its turn runs under,
    a local route's chat id, and the root of its compression lineage (what its receiver keys on)."""
    ids = {self_id} if self_id else set()
    try:
        from gateway.session_context import get_session_env
        key = get_session_env("HERMES_SESSION_KEY", "") or ""
        if key:
            ids.add(key)
        if (get_session_env("HERMES_SESSION_PLATFORM", "") or "") == "local":
            chat_id = get_session_env("HERMES_SESSION_CHAT_ID", "") or ""
            if chat_id:
                ids.add(chat_id)
    except ImportError:
        pass
    root = _lineage_root(self_id)
    if root:
        ids.add(root)
    return ids


def _lineage_root(session_id: str) -> str:
    db_path = _home() / "state.db"
    if not session_id or not db_path.is_file():
        return ""
    from persistence_assembly import open_persistence_reader
    try:
        with open_persistence_reader(db_path) as store:
            store.ready()
            lineage = store.lineage.lineage(session_id)
    except (sqlite3.Error, OSError):
        log.debug("sessions_peers: compression lineage unreadable for %s", session_id, exc_info=True)
        lineage = ()
    except Exception:  # storage-layer refusal (quarantine, replaced file): no lineage root
        log.debug("sessions_peers: state.db unavailable", exc_info=True)
        lineage = ()
    return str(lineage[0]) if lineage else ""


def _sender_id(self_id: str, self_ids: set[str]) -> str:
    """The id replies should target: the caller's own id, unless only another of its ids (a gateway
    conversation's lineage root) has a live receiver."""
    if peer_inbox.read_presence(self_id) is not None:
        return self_id
    return next((sid for sid in sorted(self_ids) if peer_inbox.read_presence(sid) is not None), self_id)


def _peer_table(self_id: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """(peers, alias -> session id). The caller is excluded under every id it is known by, and the
    aliases of one conversation collapse into the row of its session id."""
    from hermes_cli.active_sessions import active_session_registry_snapshot
    try:
        entries = active_session_registry_snapshot()
    except Exception:  # health: allow BLE001 -- best-effort listing; logged with traceback
        log.debug("sessions_peers: registry unavailable", exc_info=True)
        entries = []
    self_ids = _self_ids(self_id)
    aliases: dict[str, str] = {}
    seen: dict[str, dict[str, Any]] = {}
    for entry in entries:
        raw = str(entry.get("session_id") or "")
        sid = _canonical_id(entry)
        if not sid or raw in self_ids or sid in self_ids:
            continue
        if raw != sid:
            aliases[raw] = sid
        # The conversation's own lease (its client surface) wins over a gateway route alias.
        if sid not in seen or (raw == sid and seen[sid].get("_alias")):
            seen[sid] = {**entry, "_alias": raw != sid}
    # A live receiver can publish presence before it holds a registry lease (TUI sessions lease lazily on
    # the first prompt), so presence-only sessions are peers too.
    for sid in peer_inbox.live_presence_ids():
        if sid not in self_ids and sid not in seen:
            seen[sid] = {"session_id": sid}
    rows = _session_rows(list(seen))
    peers = []
    for sid, entry in seen.items():
        row = rows.get(sid) or {}
        presence = peer_inbox.read_presence(sid)
        peers.append({
            "id": sid,
            "short": sid[-SHORT_ID_LEN:],
            "surface": str(entry.get("surface") or (presence or {}).get("surface") or ""),
            "title": _title_of(row, presence),
            "cwd": str(row.get("cwd") or (presence or {}).get("cwd") or ""),
            "busy": bool(presence.get("busy")) if presence else None,
            "can_receive": bool(presence) and presence.get("inbound") != "refuse",
            "inbound": (presence or {}).get("inbound") or "unavailable",
            "last_activity": str(row.get("last_activity_description") or ""),
        })
    return peers, aliases


def _live_peers(self_id: str) -> list[dict[str, Any]]:
    return _peer_table(self_id)[0]


def _resolve(to: str, peers: list[dict[str, Any]],
             aliases: dict[str, str] | None = None) -> tuple[str | None, list[dict[str, Any]]]:
    """(session_id, []) on a unique match, else (None, candidates)."""
    to = (aliases or {}).get(to, to)
    for peer in peers:
        if peer["id"] == to:
            return to, []
    if peer_inbox.read_presence(to) is not None:  # live receiver not (yet) in the lease registry
        return to, []
    by_suffix = [p for p in peers if p["id"].endswith(to)]
    if len(by_suffix) == 1:
        return by_suffix[0]["id"], []
    if len(by_suffix) > 1:
        return None, by_suffix
    by_title = [p for p in peers if p["title"] and p["title"] == to]
    if not by_title:
        by_title = [p for p in peers if p["title"] and p["title"].casefold() == to.casefold()]
    if len(by_title) == 1:
        return by_title[0]["id"], []
    return None, by_title


def _brief(peer: dict[str, Any]) -> dict[str, str]:
    return {"id": peer["id"], "short": peer["short"], "title": peer["title"], "cwd": peer["cwd"]}


def _send(args: dict, self_id: str) -> dict[str, Any]:
    to = str(args.get("to") or "").strip()
    message = args.get("message")
    message = message.strip() if isinstance(message, str) else ""
    if not to:
        return {"status": "refused", "message_id": None, "to": "", "detail": "'to' is required"}
    if not message:
        return {"status": "refused", "message_id": None, "to": to, "detail": "'message' is required"}
    if len(message) > MAX_MESSAGE_CHARS:
        return {"status": "refused", "message_id": None, "to": to,
                "detail": f"message too long ({len(message)} > {MAX_MESSAGE_CHARS} chars); pass file paths instead"}
    peers, aliases = _peer_table(self_id)
    target, candidates = _resolve(to, peers, aliases)
    if target is None:
        detail = (f"'{to}' is ambiguous; use a full session id" if candidates
                  else f"no live session matches '{to}'; call sessions_peers(action=\"list\")")
        out: dict[str, Any] = {"status": "refused", "message_id": None, "to": to, "detail": detail}
        if candidates:
            out["candidates"] = [_brief(p) for p in candidates]
        return out
    self_ids = _self_ids(self_id)
    if target in self_ids:
        return {"status": "refused", "message_id": None, "to": target,
                "detail": "cannot send a peer message to this same session"}
    own_row = _session_rows([self_id]).get(self_id)
    posted = peer_inbox.post(
        target, from_session_id=_sender_id(self_id, self_ids), from_title=_title_of(own_row, None),
        from_cwd=str((own_row or {}).get("cwd") or os.getcwd()), body=message)
    if posted.get("status") != "queued":
        return {"status": "refused", "message_id": None, "to": target, "detail": posted.get("reason", "refused")}
    message_id = posted["message_id"]
    deadline = time.monotonic() + max(0.0, float(SEND_WAIT_SECONDS))
    while True:
        receipt = peer_inbox.get_receipt(target, message_id)
        if receipt is not None:
            outcome = receipt.get("outcome")
            if outcome == "failed":
                return {"status": "refused", "message_id": message_id, "to": target,
                        "detail": f"receiver failed to deliver: {receipt.get('detail') or 'unknown error'}"}
            how = "mid-turn (like /steer)" if outcome == "delivered_steer" else "as its next turn"
            return {"status": "delivered", "message_id": message_id, "to": target,
                    "detail": f"delivered {how}"}
        if time.monotonic() >= deadline:
            break
        time.sleep(SEND_POLL_INTERVAL)
    return {"status": "queued", "message_id": message_id, "to": target,
            "detail": "queued; the receiving session will pick it up on its next poll"}


def handle_sessions_peers(args: dict, **kw) -> str:
    self_id = _own_session_id(kw)
    action = str((args or {}).get("action") or "").strip().lower()
    if action == "list":
        return json.dumps({"self": self_id, "sessions": _live_peers(self_id)}, ensure_ascii=False)
    if action == "send":
        if not self_id:
            return json.dumps({"status": "refused", "message_id": None, "to": str(args.get("to") or ""),
                               "detail": "no session id available for this session"})
        return json.dumps(_send(args, self_id), ensure_ascii=False)
    return json.dumps({"error": "action must be 'list' or 'send'"})


SESSIONS_PEERS_SCHEMA = {
    "name": "sessions_peers",
    "description": (
        "List other live Hermes sessions on this machine, or message one by id. "
        "Messages are short text only. "
        "The message arrives in that session like a /steer (mid-turn if it is busy, otherwise as its next "
        "turn), clearly marked as coming from this session — not from the user. Use it to hand over findings "
        "or ask a peer a question. Don't spam: one concise message beats many. No file transfer — pass file "
        "paths instead."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "send"],
                       "description": "'list' live peer sessions, or 'send' a message to one."},
            "to": {"type": "string",
                   "description": "send: target session id, its short id (last 6 chars), or its exact unique title."},
            "message": {"type": "string", "description": "send: the text to deliver (concise)."},
        },
        "required": ["action"],
    },
}


registry.register(
    name="sessions_peers",
    toolset="sessions_peers",
    schema=SESSIONS_PEERS_SCHEMA,
    handler=handle_sessions_peers,
    emoji="📡",
)
