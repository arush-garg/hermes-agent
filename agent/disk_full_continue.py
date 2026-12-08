"""Keep a turn running when the session DB cannot be written because the disk is full.

Persistence fails closed by default: a transcript row that cannot be written stops the turn
before any tool runs, so a restart never resumes into side effects the log does not show.
A full disk is the exception: the agent's work matters more than a complete log, so the turn
continues with a rate-limited warning. Unwritten messages keep no persisted marker, so the
next successful flush (after space is freed) writes them.

Only the ``disk`` cause continues, plus ``unknown`` while the state volume is nearly full
(SQLite reports ENOSPC on journal creation as "unable to open database file"). Lock
contention, corruption, replaced files and lease fencing still fail closed.
"""

from __future__ import annotations

import logging
import shutil
import time
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

# Below this many free bytes on the Hermes home volume, an unclassified write failure is
# treated as disk-full.
LOW_FREE_BYTES = 512 * 1024 * 1024
# Minimum seconds between two user-visible disk-full warnings for one agent.
WARNING_INTERVAL_S = 60.0

_CONTINUABLE_CAUSES = frozenset({"disk"})
_CONTINUABLE_WHEN_DISK_LOW = frozenset({"unknown"})

_WARNING_TEXT = (
    "⚠️ Disk is full: this session's transcript could not be saved ({stage}). "
    "The agent keeps working; free some disk space and the missing messages are written "
    "on the next save."
)


def _disk_is_nearly_full() -> bool:
    try:
        return shutil.disk_usage(get_hermes_home()).free < LOW_FREE_BYTES
    except OSError:
        return False


def should_continue_without_persistence(agent: Any) -> bool:
    """True when the last persistence failure was a full disk and the turn may continue."""
    cause = getattr(agent, "_last_persistence_error_cause", None) or "unknown"
    if cause in _CONTINUABLE_CAUSES:
        return True
    return cause in _CONTINUABLE_WHEN_DISK_LOW and _disk_is_nearly_full()


def note_disk_full_continue(agent: Any, *, stage: str) -> None:
    """Log every skipped write; warn the user at most once per WARNING_INTERVAL_S."""
    logger.warning("Disk full: continuing turn without persisting %s (session=%s)",
                   stage, getattr(agent, "session_id", None) or "none")
    now = time.monotonic()
    last = getattr(agent, "_disk_full_warned_at", None)
    if last is not None and now - last < WARNING_INTERVAL_S:
        return
    agent._disk_full_warned_at = now
    try:
        agent._emit_warning(_WARNING_TEXT.format(stage=stage))
    except Exception:  # a warning must never be what stops the turn
        logger.warning("Disk-full warning could not be shown", exc_info=True)
