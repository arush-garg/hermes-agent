"""Tell a running turn that background results are waiting for it, so it ends the turn instead of blocking.

A background process's exit and an async delegation's final result reach the model only between turns (the
CLI/TUI drain, a gateway admission, the finite-turn stop gate). While a turn runs, nothing tells the model that one is
waiting, so it can sit in ``process_manage wait``, a ``sleep`` or a polling loop while the result it needs is parked
behind its own turn.

Producers record each finished result here (:func:`record`, called where the event is queued). Two readers act on it:

- the tool executor hands the agent every result of its own that finished during the running turn, once, on its next
  tool result (:func:`forward_to_agent`, through ``agent.plugin_live_notes``: a new row, so no cached byte moves);
- ``ProcessRegistry.wait`` returns early when another of the waiter's results finished after the wait began
  (:func:`released_by`), so a wait on one process does not hold a finished subagent's result back.

Only results are recorded: a process exit or a delegation's final result (``completion_resumes_parent``). A user's
steer, a watch match, a heartbeat and a subagent's own process are never on the board.
"""

from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal, Optional

from agent import plugin_live_notes
from agent.completion_notices.rendering import (
    async_delegation_display_text, completion_resumes_parent, is_child_process_notification,
    process_completion_display_text,
)
from terminal_backends.hosted_scope import sandbox_visible
from terminal_backends.process_registry_results import output_tail

NOTICE_KEY = "background-results"
_MAX_RESULTS = 256  # a board nobody reads (no agent running) must not grow forever
_MAX_LABELS = 5
_ANNOUNCED = "_background_results_announced"
_LOCK = threading.Lock()


@dataclass(frozen=True)
class FinishedResult:
    key: str
    label: str
    kind: Literal["process", "delegation"]
    owner: str  # a process's spawning task id, a delegation's parent session id
    sandbox_key: str
    finished_at: float  # wall clock, comparable with ``agent._current_turn_timestamp``

    def owned_by(self, task_id: str, session_id: str) -> bool:
        mine = task_id if self.kind == "process" else session_id
        return bool(self.owner) and self.owner == mine and sandbox_visible(self.sandbox_key)


_BOARD: collections.OrderedDict[str, FinishedResult] = collections.OrderedDict()


def _from_event(evt: dict) -> Optional[FinishedResult]:
    if not completion_resumes_parent(evt) or is_child_process_notification(evt):
        return None
    common = {"sandbox_key": str(evt.get("sandbox_key") or ""), "finished_at": time.time()}
    if evt.get("type") == "completion":
        return FinishedResult(
            key=f"process:{evt.get('session_id')}", label=process_completion_display_text([evt]), kind="process",
            owner=str(evt.get("owner_task_id") or evt.get("task_id") or ""), **common)
    return FinishedResult(
        key=f"delegation:{evt.get('delegation_id')}", label=async_delegation_display_text(evt), kind="delegation",
        owner=str(evt.get("parent_session_id") or ""), **common)


def record(evt: dict) -> None:
    """Note a result just queued for its owner. A requeue of the same event keeps its first finish time."""
    result = _from_event(evt)
    if result is None:
        return
    with _LOCK:
        if result.key in _BOARD:
            return
        _BOARD[result.key] = result
        while len(_BOARD) > _MAX_RESULTS:
            _BOARD.popitem(last=False)


def _finished_since(since: float, task_id: str, session_id: str, registry) -> list[FinishedResult]:
    """Owned results that finished at or after ``since`` and the agent has not already read (a process output it
    took with wait/log/poll this turn is not waiting for it)."""
    with _LOCK:
        results = list(_BOARD.values())
    return [r for r in results if r.finished_at >= since and r.owned_by(task_id, session_id)
            and not (r.kind == "process" and registry._drain_should_skip(r.key.removeprefix("process:")))]


def _deliverable() -> bool:
    # A result this caller can never receive (a cron run, a delegated child, notifications off) must not ask the
    # model to end its turn for it.
    from tools.process_registry_wait_policy import can_deliver_completion  # health: allow PLC0415 -- lazy: its gateway imports stay off this hot path
    return can_deliver_completion()


def notice_text(results: list[FinishedResult]) -> str:
    shown = "; ".join(r.label for r in results[:_MAX_LABELS])
    more = f"; and {len(results) - _MAX_LABELS} more" if len(results) > _MAX_LABELS else ""
    count = "1 background result" if len(results) == 1 else f"{len(results)} background results"
    return (
        f"[System note: {count} finished while you were working ({shown}{more}). Each one reaches you as a new "
        "message only after you end this turn; it cannot arrive sooner. Do not wait, sleep or poll for it. Finish "
        "or pause the step you are on at a safe point, give a one-line status, and end your turn. Once you have "
        "handled the results, carry on with the work you paused.]")


def forward_to_agent(agent: Any, task_id: str) -> None:
    """Queue, for the tool result about to be appended, a notice of every result of ``agent``'s that finished during
    this turn and has not been announced. Each result is announced once; a delegated child gets none (its own results
    go to its parent)."""
    if getattr(agent, "_delegate_depth", 0):
        return
    from terminal_backends.process_registry import process_registry  # health: allow PLC0415 -- cycle: the registry records into this module
    since = getattr(agent, "_current_turn_timestamp", None) or time.time()
    announced = getattr(agent, _ANNOUNCED, None) or frozenset()
    fresh = [r for r in _finished_since(since, task_id, str(getattr(agent, "session_id", "") or ""), process_registry)
             if r.key not in announced]
    if not fresh or not _deliverable():
        return
    with _LOCK:
        on_board = set(_BOARD)
    setattr(agent, _ANNOUNCED, frozenset(k for k in announced if k in on_board) | {r.key for r in fresh})
    plugin_live_notes.queue_plugin_notice(agent, NOTICE_KEY, notice_text(fresh))


def released_by(registry, session, since: float) -> Optional[str]:
    """For a ``wait`` on ``session`` that began at ``since``: the label of another result of the same owner that
    finished since, which ends the wait early; ``None`` keeps waiting. A result releases each wait at most once, as
    a wait begun after it finished does not see it."""
    results = [r for r in _finished_since(since, session.owner_task_id or session.task_id, session.parent_session_id, registry)
               if r.key != f"process:{session.id}"]
    if not results or not _deliverable():
        return None
    return results[0].label


def wait_release_result(registry, session, since: float) -> Optional[dict]:
    """The ``wait`` result for a wait :func:`released_by` ends, else ``None``."""
    label = released_by(registry, session, since)
    if label is None:
        return None
    return {
        "status": "released", "command": session.command, "output": output_tail(session, 1000),
        "process_running": True,
        "note": (f"Wait released: another background result finished ({label}). This process is still running "
                 "and you will be notified when it exits. End your turn now so the finished result is delivered, "
                 "then carry on; do not wait on this process again first.")}
