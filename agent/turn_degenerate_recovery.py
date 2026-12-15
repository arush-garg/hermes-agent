"""Bounded same-turn recovery for repetition stops, through the normal compression facade."""

from __future__ import annotations

import logging
from typing import NamedTuple

from agent.agent_runtime_helpers_placeholders import hidden_interrupt_placeholder_row
from agent.conversation_compression import conversation_history_after_compression
from agent.conversation_compression_checkpoint import CompressionCheckpointUnavailable
from agent.conversation_compression_scaffolding import RECOVERY_HEARTBEAT_PREFIX
from agent.message_metadata import append_message
from agent.turn_context_compaction import _reanchor

logger = logging.getLogger(__name__)

DEFAULT_ATTEMPTS = 2
RECOVERABLE_GUARDRAIL_CODES = frozenset({
    "identical_call_streak_halt", "identical_cycle_halt", "repeated_exact_failure_block",
    "idempotent_no_progress_block", "same_tool_failure_halt",
})


class DegenerateRecovery(NamedTuple):
    messages: list
    active_system_prompt: str | None
    conversation_history: list | None
    current_turn_user_idx: int


def resolve_attempt_limit(config) -> int:
    if not isinstance(config, dict):
        return DEFAULT_ATTEMPTS
    if config.get("enabled", True) is False:
        return 0
    limit = config.get("max_attempts", DEFAULT_ATTEMPTS)
    return max(0, limit) if type(limit) is int else DEFAULT_ATTEMPTS


def _compact(agent, messages, system_message, task_id):
    if not agent.compression_enabled:
        return messages, None, False
    try:
        compacted, prompt = agent._compress_context(
            messages, system_message, task_id=task_id, force=True, trigger="degenerate_recovery",
        )
    except CompressionCheckpointUnavailable as exc:
        logger.warning("Degenerate-loop compaction blocked: %s", exc)
        return messages, None, False
    changed = compacted != messages or getattr(agent, "_last_compression_attempt_in_place", None) is not None
    return compacted, prompt, changed


def recover_degenerate_loop(
    agent, *, code: str, reason: str, messages: list, system_message: str | None,
    active_system_prompt: str | None, conversation_history: list | None, task_id: str,
    user_message, current_turn_user_idx: int,
) -> DegenerateRecovery | None:
    used = getattr(agent, "_degenerate_recovery_attempts", 0)
    limit = getattr(agent, "_degenerate_recovery_limit", DEFAULT_ATTEMPTS)
    if used >= limit or agent._interrupt_requested or agent.iteration_budget.remaining <= 0:
        return None
    used += 1
    agent._degenerate_recovery_attempts = used
    status = f"Degenerate loop detected ({code}): compacting context and continuing ({used}/{limit})"
    logger.warning("%s", status)
    agent._emit_diagnostic_status(status)

    compacted, prompt, changed = _compact(agent, messages, system_message, task_id)
    if changed:
        messages, active_system_prompt = compacted, prompt
        conversation_history = conversation_history_after_compression(agent, messages, conversation_history)
        current_turn_user_idx = _reanchor(agent, messages, user_message)
    else:
        logger.info("Degenerate-loop compaction made no context change (%s); continuing with heartbeat", code)

    if not agent._interrupt_requested:
        if messages and messages[-1].get("role") == "user":
            append_message(messages, hidden_interrupt_placeholder_row())
        context_note = "Context was compacted to break the loop. " if changed else ""
        append_message(messages, {
            "role": "user", "display_kind": "degenerate_recovery",
            "content": (
                f"{RECOVERY_HEARTBEAT_PREFIX} {reason} {context_note}"
                "Keep going on the original task. Do not repeat the stalled action or output: "
                "try a different approach, or explain the blocker if you cannot proceed."
            ),
        })
        agent._stream_needs_break = True
    agent._persist_session(messages, conversation_history)
    return DegenerateRecovery(messages, active_system_prompt, conversation_history, current_turn_user_idx)
