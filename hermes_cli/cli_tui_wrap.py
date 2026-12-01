"""Row-wrapping helpers for the classic CLI's prompt_toolkit panels (moved from ``cli_tui_mixin``)."""


def _wrap_rows(wrap, items, width, indent) -> list[tuple[int, str]]:
    """``(index, wrapped_line)`` pairs so selected styling can be re-applied per row."""
    return [(i, w) for i, label in enumerate(items) for w in wrap(label, width, subsequent_indent=indent)]


def _prefix_wrapped_rows(wrap, label, width, first_prefix, indent) -> list[str]:
    """Wrap ``label``, then prefix the rows with ``first_prefix`` / ``indent``.

    The prefix is applied *after* wrapping on purpose. Folding it into the
    string handed to the wrapper charges those columns against the label's own
    width budget — so a selected row wraps one line early and strands the ``❯``
    cursor on a row of its own — and whitespace-trimming wrappers drop the
    leading indent entirely, leaving long unselected labels flush against the
    panel border, out of alignment with every other row.
    """
    rows = wrap(label, width)
    return [(first_prefix if i == 0 else indent) + row for i, row in enumerate(rows)]


def _clarify_viewport(rows, focus, budget, more_style):
    """The slice of the batch clarify panel's body rows that fits ``budget`` rows.

    ``focus`` holds the active question's row span (``start``/``end``) and its selected choice's
    (``selected``). The selected choice always stays visible; within that, the window keeps the
    start of the active question, because a question that opens mid-sentence hides the context
    the choices depend on. Ending at the last choice only wins when the whole active block fits.
    Rows cut off below get a ``↓`` row so the user knows more of the panel is there.
    """
    if len(rows) <= budget or "end" not in focus:
        return rows
    start, end = focus.get("start", 0), focus["end"]
    sel_start, sel_end = focus.get("selected", (end - 1, end))

    def _first(size):
        first = min(start, end - size) if end - start <= size else start
        return max(0, min(max(first, sel_end - size), sel_start, len(rows) - size))

    first = _first(budget)
    if first + budget >= len(rows) or budget < 2:
        return rows[first:first + budget]
    first = _first(budget - 1)
    return rows[first:first + budget - 1] + [(more_style, "  ↓ …")]
