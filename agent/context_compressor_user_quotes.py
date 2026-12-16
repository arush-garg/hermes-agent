"""Bounded user quotes for lean compaction, excluding model-facing scaffolding.

Which user-role rows carry something a person wrote (gateway and runtime notifications land in the
user role too, often with no ``display_kind`` after a reload), and how the lean summary keeps
quoting them across passes: the session's first request is pinned under its own heading, and the
previous summary's verbatim quotes are carried forward deterministically instead of being left to
the summariser, which paraphrases them away within a few passes.
"""

import re
from typing import Any, Iterable, Optional, Sequence

from agent.compression_marker import ELISION_MARKER_MAX_LEN, elide, elide_middle

ORIGINAL_REQUEST_HEADING = "## Original Request (verbatim, first user message)"
_ORIGINAL_REQUEST_MAX_CHARS = 4_000
_STEER_QUOTE_LABEL = "(mid-turn steer) "
_USER_MESSAGES_NOTE = (
    "(Real user messages from this and earlier compacted regions, quoted verbatim. These are the "
    "user's actual words and override any paraphrase of them above.)"
)
_ORIGINAL_REQUEST_NOTE = (
    "(The request that started this session, quoted verbatim. Later user messages refine or "
    "redirect it; nothing else does.)"
)
# Process notices in every shape the registry and gateway emit: a single completion or watch match,
# a batch (``[IMPORTANT: 3 background processes completed`` / ``... process results arrived``) and
# the running-process heartbeat (``[Background process proc_x heartbeat #3``).
_BACKGROUND_NOTICE_RE = re.compile(r"\[(?:IMPORTANT:\s+(?:\d+\s+)?)?background\s+process", re.IGNORECASE)


def _steer_inner_text(text: str) -> Optional[str]:
    """The words inside a /steer frame (by content alone), or None when *text* is not one."""
    from agent.prompt_builder import STEER_MARKER_CLOSE, STEER_MARKER_OPEN
    if not text.startswith(STEER_MARKER_OPEN):
        return None
    return text[len(STEER_MARKER_OPEN):].strip().removesuffix(STEER_MARKER_CLOSE).strip()


def _is_machine_notification(text: str) -> bool:
    """Gateway/runtime traffic in the user role: async-delegation results, process notices, monitor
    ticks, and anything carrying the gateway's internal-notification footer."""
    from gateway.run_notifications import INTERNAL_NOTIFICATION_FOOTER
    from tools.monitor_tool import MONITOR_MESSAGE_OPENER
    from agent.completion_notices.rendering import ASYNC_DELEGATION_NOTICE_OPENER
    return (
        text.startswith((ASYNC_DELEGATION_NOTICE_OPENER, MONITOR_MESSAGE_OPENER))
        or text.endswith(INTERNAL_NOTIFICATION_FOOTER)
        or bool(_BACKGROUND_NOTICE_RE.match(text))
    )


def is_machine_user_text(content: Any) -> bool:
    """True when a user-role row is runtime traffic, looking through compaction's in-flight
    restatement and a /steer frame (a monitor tick is delivered as a steer)."""
    from agent.context_compressor import _restated_request_text
    text = _restated_request_text(content)
    inner = _steer_inner_text(text)
    return _is_machine_notification(text if inner is None else inner)


def _user_quote_text(msg: dict[str, Any], content: str) -> str:
    """Recover typed skill invocations and steers before filtering synthetic rows."""
    from agent.context_compressor import _restated_request_text, _synthetic_user_row, _typed_user_text
    from agent.prompt_builder import STEER_DISPLAY_KIND, STEER_MARKER_CLOSE, STEER_MARKER_OPEN
    from agent.skill_commands import skills_loaded_by_scaffold

    # A request restated after an earlier compaction boundary is quoted as the request itself.
    content = _restated_request_text(content)
    if skills_loaded_by_scaffold(content):
        typed = _typed_user_text(content).strip()
        return "" if _synthetic_user_row(typed) else typed
    text = content.strip()
    if (msg.get("display_kind") == STEER_DISPLAY_KIND
            and text.startswith(STEER_MARKER_OPEN) and text.endswith(STEER_MARKER_CLOSE)):
        inner = text[len(STEER_MARKER_OPEN):-len(STEER_MARKER_CLOSE)].strip()
        # A nested frame would re-emit the trusted marker inside the quote; keep today's skip.
        # A monitor tick rides the steer channel but is automated, not the user's words.
        if not inner or STEER_MARKER_OPEN in inner or STEER_MARKER_CLOSE in inner or _is_machine_notification(inner):
            return ""
        return _STEER_QUOTE_LABEL + inner
    if msg.get("display_kind") not in (None, "", STEER_DISPLAY_KIND):
        return ""  # model-only rows (notifications, heartbeats): mirrors _is_actionable_user_turn
    return "" if _synthetic_user_row(content) or _is_machine_notification(text) else text


def _carried_quote_text(quote: str) -> str:
    """A quote read back from an earlier summary, filtered like a row: summaries written before the
    notification filter quoted runtime notices, even restated as the active request."""
    from agent.context_compressor import _restated_request_text, _synthetic_user_row
    text = _restated_request_text(quote)
    if text.startswith(_STEER_QUOTE_LABEL):
        return text
    return "" if _synthetic_user_row(text) or _is_machine_notification(text) else text


def _region_quotes(turns: Iterable[dict[str, Any]]) -> list[str]:
    """Human words in *turns*, in transcript order."""
    from agent.context_compressor import _content_text_for_contains
    from session_rules.turns import is_compression_continuation_marker
    # The compactor's own continuation marker is written for the model, typed by nobody.
    quotes = (
        _user_quote_text(m, _content_text_for_contains(m.get("content")))
        for m in turns if m.get("role") == "user" and not is_compression_continuation_marker(m)
    )
    return [q for q in quotes if q]


def _section_bodies(summary: str, heading: str) -> list[str]:
    """Every block under *heading* up to the next ``## `` heading (quoted lines never start one)."""
    bodies = []
    for match in re.finditer(re.escape(heading) + r"[^\n]*\n", summary or ""):
        end = summary.find("\n## ", match.end())
        bodies.append(summary[match.end():end if end >= 0 else len(summary)])
    return bodies


def _parse_quotes(body: str) -> list[str]:
    """``> ``-prefixed blocks in a section body, in order; any other line ends a block."""
    quotes, current = [], []
    for line in [*body.splitlines(), ""]:
        if line.startswith(">"):
            current.append(line[2:] if line.startswith("> ") else line[1:])
        elif current:
            quotes.append("\n".join(current).strip())
            current = []
    return [q for q in quotes if q]


def _carried_quotes(previous_summary: str) -> list[str]:
    """The previous summary's verbatim user quotes, newest first."""
    from agent.context_compressor import _LEAN_USER_MESSAGES_HEADING
    bodies = _section_bodies(previous_summary, _LEAN_USER_MESSAGES_HEADING)
    return [q for q in (_carried_quote_text(q) for body in bodies for q in _parse_quotes(body)) if q]


def compacted_first_ask(messages: Sequence[dict[str, Any]], compress_start: int) -> Optional[dict[str, Any]]:
    """The session's first human message when this pass compacts it, else None.

    Only rows before the first handoff can be the first ask. While it sits in the protected head it
    is still live and pinning it would duplicate it; once the head decays it is the region row just
    ahead of the first pass's handoff, and this pass pins it.
    """
    from agent.context_compressor import ContextCompressor
    for idx, msg in enumerate(messages):
        if ContextCompressor._is_context_summary_message(msg):
            return None
        quote = _region_quotes([msg])
        if quote and not quote[0].startswith(_STEER_QUOTE_LABEL):
            return msg if idx >= compress_start else None
    return None


def original_request(previous_summary: str = "", first_ask: Optional[dict[str, Any]] = None) -> Optional[str]:
    """The session's first human request: the previous summary's pin, else *first_ask* (see
    ``compacted_first_ask``); None when neither is known — an older summary that never pinned it
    leaves no way to tell which surviving message came first."""
    for body in _section_bodies(previous_summary, ORIGINAL_REQUEST_HEADING):
        if quotes := _parse_quotes(body):
            return quotes[0]
    return next(iter(_region_quotes([first_ask])), None) if first_ask else None


def _quote(text: str) -> str:
    return "> " + text.replace("\n", "\n> ")


def _bounded_user_quote(text: str, cap: int, message_cap: int) -> str:
    """Keep both ends of a long message; a budget straddler retains only its head."""
    if cap == message_cap and len(text) > cap:
        available = cap - ELISION_MARKER_MAX_LEN
        head = available * 5 // 8
        return elide_middle(text, head, available - head)
    return elide(text, cap)


def build_original_request_section(previous_summary: str = "", first_ask: Optional[dict[str, Any]] = None) -> str:
    """The pinned first request (elided past the cap, never dropped); "" when unknown."""
    text = original_request(previous_summary, first_ask)
    if not text:
        return ""
    quote = _bounded_user_quote(text, _ORIGINAL_REQUEST_MAX_CHARS, _ORIGINAL_REQUEST_MAX_CHARS)
    return "\n\n" + ORIGINAL_REQUEST_HEADING + "\n" + _quote(quote) + "\n" + _ORIGINAL_REQUEST_NOTE


def _key(text: str) -> str:
    return " ".join(text.split())


def _build_verbatim_user_section(
    turns: list[dict[str, Any]], previous_summary: str = "", exclude: Optional[str] = None,
) -> str:
    """Quote distinct real user messages newest-first under the lean char budget: this region's,
    then the previous summary's (so the oldest go first); *exclude* is the separately pinned request."""
    # The compressor owns these shared budgets and content adapters. Late imports
    # preserve its existing import seam without a module-level cycle.
    from agent.context_compressor import (
        _LEAN_USER_MESSAGE_MAX_CHARS,
        _LEAN_USER_MESSAGES_BUDGET_CHARS,
        _LEAN_USER_MESSAGES_HEADING,
    )

    collected: list[str] = []
    seen = {_key(exclude)} if exclude else set()
    used = 0
    for text in [*reversed(_region_quotes(turns)), *_carried_quotes(previous_summary)]:
        if _key(text) in seen:
            continue
        remaining = _LEAN_USER_MESSAGES_BUDGET_CHARS - used
        if remaining <= 0:
            break
        if len(text) > remaining and remaining <= ELISION_MARKER_MAX_LEN:
            break  # no room for a marker plus content
        seen.add(_key(text))
        text = _bounded_user_quote(text, min(_LEAN_USER_MESSAGE_MAX_CHARS, remaining), _LEAN_USER_MESSAGE_MAX_CHARS)
        seen.add(_key(text))  # an earlier summary's copy of this quote is already elided
        collected.append(_quote(text))
        used += len(text)
    if not collected:
        return ""
    return "\n\n" + _LEAN_USER_MESSAGES_HEADING + "\n" + "\n\n".join(collected) + "\n" + _USER_MESSAGES_NOTE


def without_user_quote_sections(summary: str) -> str:
    """*summary* minus any user-quote sections (a summariser's paraphrased copy), so the
    deterministic ones are the only ones."""
    from agent.context_compressor import _LEAN_USER_MESSAGES_HEADING
    for heading in (ORIGINAL_REQUEST_HEADING, _LEAN_USER_MESSAGES_HEADING):
        while (start := summary.find(heading)) >= 0:
            end = summary.find("\n## ", start + len(heading))
            summary = summary[:start].rstrip("\n") + (summary[end:] if end >= 0 else "")
    return summary
