"""Keep a session running when state.db cannot be written because the disk is full.

Persistence fails closed by default: a transcript row that cannot be written stops the turn
before any tool runs, so a restart never resumes into side effects the log does not show.
A full disk is the exception: the agent's work matters more than a complete log, so the turn
continues with a rate-limited warning. Unwritten messages stay in the agent's in-memory
transcript without a persisted marker, so the next successful flush (after space is freed)
writes them in order.

The same rule covers the session turn lease: a lease that cannot be taken or renewed because
the disk is full no longer stops (or refuses) the turn.

Only the ``disk`` cause continues, plus ``unknown`` while the state volume is nearly full
(SQLite reports ENOSPC on journal creation as "unable to open database file", and a full disk
can surface as "disk I/O error"). Lock contention, corruption, replaced files and lease fencing
still fail closed.
"""

from __future__ import annotations

import logging
import shutil
import time
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

# Below this many free bytes on the Hermes home volume, an unclassified write failure is
# treated as disk-full. Free space on a nearly full volume swings by hundreds of MB within
# seconds (swap files, caches), so the bar sits well above the point where writes fail.
LOW_FREE_BYTES = 1024 * 1024 * 1024
# Minimum seconds between two user-visible disk-full warnings for one agent.
WARNING_INTERVAL_S = 60.0

_CONTINUABLE_CAUSES = frozenset({"disk"})
# "session_row_missing": a brand-new session whose row could not be created on the full disk
# makes every message insert fail its foreign key before SQLite ever reaches the full journal.
_CONTINUABLE_WHEN_DISK_LOW = frozenset({"unknown", "session_row_missing"})

_WARNING_TEXT = (
    "⚠️ Disk is full: this session's transcript could not be saved ({stage}). "
    "The session keeps running and holds the unsaved messages in memory; free some disk "
    "space and they are written on the next save."
)
_RECOVERED_TEXT = "✅ Disk space is available again: the held transcript messages were saved."


def _disk_is_nearly_full() -> bool:
    try:
        return shutil.disk_usage(get_hermes_home()).free < LOW_FREE_BYTES
    except OSError:
        return False


def cause_allows_continue(cause: str | None) -> bool:
    """True when a persistence failure of *cause* should not stop the session."""
    cause = cause or "unknown"
    if cause in _CONTINUABLE_CAUSES:
        return True
    return cause in _CONTINUABLE_WHEN_DISK_LOW and _disk_is_nearly_full()


def is_disk_full_failure(exc: BaseException) -> bool:
    """True when *exc*, a failed state.db write, means the disk is full."""
    from storage_errors import classify_persistence_error

    return cause_allows_continue(classify_persistence_error(exc))


def should_continue_without_persistence(agent: Any) -> bool:
    """True when the last persistence failure was a full disk and the turn may continue."""
    return cause_allows_continue(getattr(agent, "_last_persistence_error_cause", None))


def continue_after_failed_flush(agent: Any, *, stage: str) -> bool:
    """Decide a failed transcript flush: True (after warning) when it was the disk and the turn
    goes on with the rows held in memory; False when the turn must fail closed. Records the
    'unknown' cause when the flush left none."""
    if getattr(agent, "_last_persistence_error_cause", None) is None:
        agent._last_persistence_error_cause = "unknown"
    if not should_continue_without_persistence(agent):
        return False
    note_disk_full_continue(agent, stage=stage)
    return True


def _warn(agent: Any, text: str) -> None:
    try:
        agent._emit_warning(text)
    except Exception:  # a warning must never be what stops the turn
        logger.warning("Disk-full notice could not be shown", exc_info=True)


def note_disk_full_continue(agent: Any, *, stage: str) -> None:
    """Log every skipped write; warn the user at most once per WARNING_INTERVAL_S."""
    logger.warning("Disk full: continuing without persisting %s (session=%s)",
                   stage, getattr(agent, "session_id", None) or "none")
    agent._disk_full_pending = True
    now = time.monotonic()
    last = getattr(agent, "_disk_full_warned_at", None)
    if last is not None and now - last < WARNING_INTERVAL_S:
        return
    agent._disk_full_warned_at = now
    _warn(agent, _WARNING_TEXT.format(stage=stage))


def note_persistence_recovered(agent: Any) -> None:
    """Call after a successful flush: once per outage, tell the user the held rows were saved."""
    if getattr(agent, "_disk_full_pending", False) is not True:
        return
    agent._disk_full_pending = False
    agent._disk_full_warned_at = None
    logger.warning("Disk space recovered: held transcript rows were written (session=%s)",
                   getattr(agent, "session_id", None) or "none")
    _warn(agent, _RECOVERED_TEXT)
