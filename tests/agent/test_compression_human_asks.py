"""Compaction keeps the human's real requests through a long autonomous session.

Regression for a session where, after ~12 compactions, the handoff summary no longer held the
founding request: an async-delegation notification (a user-role row with no ``display_kind``
after reload) was quoted as the active request and restated as "[STILL IN PROGRESS ...]", it was
the deterministic "User asked" anchor, human mid-turn steers were dropped from the verbatim
section, and each pass only quoted its own region so the summariser paraphrased the first request
away. The agent then worked on the wrong thing.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

from agent.context_compressor import (
    _INFLIGHT_TASK_REPLAY_HEADER,
    _SUMMARY_END_MARKER,
    _LEAN_USER_MESSAGES_HEADING,
    ContextCompressor,
    _build_verbatim_user_section,
)
from agent.conversation_compression import _is_real_user_message
from agent.prompt_builder import steer_user_row
from gateway.run_notifications import INTERNAL_NOTIFICATION_FOOTER

FOUNDING = "FOUNDING-ASK: bring the NEW long-form explainer format to the second channel, not the shorts one"
DELEGATION_NOTE = (
    "[ASYNC DELEGATION BATCH COMPLETE — deleg_041ad90a]\n"
    "A background fan-out unit you dispatched earlier — 1 subagent(s) — has finished; its consolidated "
    "results are below.\n--- TASK 1/1: render act 5 of the old film (status=failed) ---"
)
# Words a summariser is allowed to write: none of the user's.
_STUB_SUMMARY = "## Goal\nKeep working on the video pipeline.\n## Active State\nRendering clips."


def _compressor() -> ContextCompressor:
    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        compressor = ContextCompressor(model="test", quiet_mode=True, protect_first_n=2, protect_last_n=2)
    compressor.tail_token_budget = 500
    return compressor


def _tool_pairs(count: int, start: int) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for i in range(start, start + count):
        turns.append({"role": "assistant", "content": f"step {i}",
                      "tool_calls": [{"id": f"c{i}", "function": {"name": "terminal", "arguments": "{}"}}]})
        turns.append({"role": "tool", "tool_call_id": f"c{i}", "content": ("tool output " * 200) + f" {i}"})
    return turns


def _compress(compressor: ContextCompressor, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = _STUB_SUMMARY
    with patch("agent.context_compressor.call_llm", return_value=response):
        return compressor.compress(messages, current_tokens=200_000, force=True)


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else str(content)


def _summary_text(compressed: list[dict[str, Any]]) -> str:
    summaries = [_text(m) for m in compressed if ContextCompressor._is_context_summary_message(m)]
    assert summaries, "expected a compaction handoff"
    return summaries[-1].split(_SUMMARY_END_MARKER)[0]  # a merged carrier holds the live ask after it


def _section(summary: str, heading: str) -> str:
    start = summary.find(heading)
    if start < 0:
        return ""
    end = summary.find("\n## ", start + len(heading))
    return summary[start:end if end >= 0 else len(summary)]


def test_async_delegation_notification_is_not_the_humans_request():
    """A delegation notification without display_kind never anchors, and is never restated as the active task."""
    note = {"role": "user", "content": DELEGATION_NOTE}
    footer_note = {"role": "user", "content": "Background job ab12 finished.\n\n" + INTERNAL_NOTIFICATION_FOOTER}
    for row in (note, footer_note):
        assert not ContextCompressor._is_real_user_turn(row)
        assert not _is_real_user_message(row)

    snapshot = ContextCompressor._latest_user_task_snapshot(
        [{"role": "user", "content": FOUNDING}, {"role": "assistant", "content": "on it"}, note],
    )
    assert snapshot and FOUNDING in snapshot and "ASYNC DELEGATION" not in snapshot

    # Notification compacted mid-run; the run is still going (trailing tool result).
    messages = [
        {"role": "system", "content": "You are Hermes."},
        {"role": "user", "content": FOUNDING},
        *_tool_pairs(6, 0),
        note,
        *_tool_pairs(30, 6),
    ]
    compressed = _compress(_compressor(), messages)
    restated = [_text(m) for m in compressed if _INFLIGHT_TASK_REPLAY_HEADER in _text(m)]
    assert restated, "the unfinished human request must be restated after the handoff"
    for text in restated:
        tail = text.rsplit(_INFLIGHT_TASK_REPLAY_HEADER, 1)[1]
        assert "ASYNC DELEGATION" not in tail
        assert FOUNDING in tail
    summary = _summary_text(compressed)
    assert "User asked (deterministic, from compacted turns): 'ASYNC" not in summary


def test_human_steer_is_quoted_and_monitor_tick_is_not():
    """A mid-turn human steer is the user's words; an automated monitor tick riding the same channel is not."""
    turns = [
        {"role": "user", "content": FOUNDING},
        {"role": "assistant", "content": "working"},
        steer_user_row("STEER-WORDS: use the vertical 9:16 crop for this format"),
        {"role": "assistant", "content": "ok"},
        steer_user_row("[Monitor abc12345 tick #3] check whether the render finished\n(Periodic monitor you set)"),
    ]
    section = _build_verbatim_user_section(turns)
    assert "STEER-WORDS: use the vertical 9:16 crop for this format" in section
    assert "Monitor abc12345" not in section
    assert FOUNDING in section
    assert ContextCompressor._is_real_user_turn(turns[2])
    assert not ContextCompressor._is_real_user_turn(turns[4])


def test_first_request_and_earlier_quotes_survive_three_compactions():
    """The summariser never repeats the user's words; the founding request and earlier asks still survive."""
    compressor = _compressor()
    second = "SECOND-ASK: keep the narrator voice from the pilot episode"
    third = "THIRD-ASK: publish drafts privately first"
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You are Hermes."},
        {"role": "user", "content": FOUNDING},
        {"role": "assistant", "content": "Starting."},
        *_tool_pairs(6, 0),
        {"role": "user", "content": second},
        *_tool_pairs(20, 6),
    ]
    messages = _compress(compressor, messages)
    messages += [{"role": "user", "content": third}, *_tool_pairs(20, 100)]
    messages = _compress(compressor, messages)
    messages += [{"role": "user", "content": "FOURTH-ASK: also add captions"}, *_tool_pairs(20, 200)]
    summary = _summary_text(_compress(compressor, messages))

    original = _section(summary, "## Original Request (verbatim, first user message)")
    assert FOUNDING in original
    quotes = _section(summary, _LEAN_USER_MESSAGES_HEADING)
    assert second in quotes and third in quotes
    assert "STILL IN PROGRESS" not in quotes
    # Newest first, carried quotes after this pass's own.
    assert quotes.index(third) < quotes.index(second)


def test_carried_quotes_stay_within_the_budget_and_drop_oldest_first():
    """Carry-forward is bounded: the oldest carried quotes go first, the pinned original never does."""
    old = [f"OLD-{i:02d} " + "x" * 3_900 for i in range(10)]  # oldest first; far over the 24k budget
    previous = _build_verbatim_user_section([{"role": "user", "content": q} for q in old])
    section = _build_verbatim_user_section(
        [{"role": "user", "content": "NEW-ASK: ship it"}], previous_summary=previous,
    )
    assert "NEW-ASK: ship it" in section
    assert "OLD-09" in section and "OLD-00" not in section
    assert section.index("NEW-ASK") < section.index("OLD-09") < section.index("OLD-06")
    quoted = sum(len(line) for line in section.splitlines() if line.startswith(">"))
    assert quoted <= 24_000 + 4 * 20  # budget plus the "> " prefixes


def test_runtime_notice_quoted_by_an_older_summary_is_not_carried_forward():
    """Summaries written before the filter quoted a notification as the restated active request."""
    from agent.context_compressor import _INFLIGHT_TASK_REPLAY_HEADER as header
    polluted = _build_verbatim_user_section([{"role": "user", "content": "REAL-ASK: cut the trailer"}]).replace(
        "> REAL-ASK", "> " + header + "\n> " + DELEGATION_NOTE.replace("\n", "\n> ") + "\n\n> REAL-ASK",
    )
    assert "ASYNC DELEGATION" in polluted
    section = _build_verbatim_user_section([{"role": "user", "content": "NEW-ASK"}], previous_summary=polluted)
    assert "REAL-ASK: cut the trailer" in section and "NEW-ASK" in section
    assert "ASYNC DELEGATION" not in section and "STILL IN PROGRESS" not in section
