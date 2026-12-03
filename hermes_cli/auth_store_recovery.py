"""Recovery policy for an unparseable auth store.

Sibling of the ``hermes_cli/auth.py`` facade, which read-modify-writes the store
in ~15 places. A parse failure used to degrade to ``_empty_auth_store()``, and
the next write then overwrote auth.json with that empty store — erasing every
credential for every provider. That is how a single hand-edited credential block
took out all pools at once.

The policy here:
- the original is always preserved at ``<store>.json.corrupt`` (never claiming a
  copy that was not written);
- a store made unparseable only by ``//`` comment lines is RECOVERED, because
  commenting out one credential block loses no data;
- anything else RAISES ``AuthStoreCorruptError``: an operator restores the
  preserved copy, instead of the process silently running credential-free and
  persisting that state.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_COMMENT_LINE_RE = re.compile(r"^\s*//")


class AuthStoreCorruptError(RuntimeError):
    """The auth store could not be parsed and could not be recovered."""


def _drop_dangling_commas(lines: list[str]) -> list[str]:
    """Trailing commas left behind where a commented-out entry used to follow.

    Line-scoped on purpose: only a line that itself ends in a comma and whose
    next non-empty line closes a container is edited, so a comma inside a
    string value is never touched.
    """
    out: list[str] = []
    for i, line in enumerate(lines):
        stripped = line.rstrip()
        if stripped.endswith(","):
            following = next(
                (later.strip() for later in lines[i + 1:] if later.strip()), ""
            )
            if following.startswith("}") or following.startswith("]"):
                stripped = stripped[:-1]
        out.append(stripped)
    return out


def recover_commented_store(raw: str) -> Optional[dict[str, Any]]:
    """The store with whole-line ``//`` comments stripped, or None.

    Only a line whose first non-space characters are ``//`` is dropped, so
    ``"base_url": "https://..."`` and strict JSON are preserved byte-for-byte;
    the dangling comma a removed entry leaves behind (a commented-out LAST
    entry) is dropped second. A file whose comments hide real syntax errors
    yields None.
    """
    lines = [line for line in raw.splitlines() if not _COMMENT_LINE_RE.match(line)]
    for candidate in (lines, _drop_dangling_commas(lines)):
        try:
            return json.loads("\n".join(candidate))  # type: ignore[no-any-return]
        except (ValueError, TypeError):
            continue
    return None


def _looks_like_auth_store(store: Any) -> bool:
    return isinstance(store, dict) and (
        isinstance(store.get("providers"), dict)
        or isinstance(store.get("credential_pool"), dict)
    )


def recover_corrupt_store(auth_file: Path, exc: BaseException) -> dict[str, Any]:
    """Handle a parse failure on *auth_file*: recover what exists, else refuse.

    Returns a store to continue with when ``//`` comments are the only defect.
    Raises ``AuthStoreCorruptError`` otherwise, with *auth_file* left untouched.
    """
    corrupt_path = auth_file.with_suffix(".json.corrupt")
    try:
        shutil.copy2(auth_file, corrupt_path)
        preserved = True
    except OSError:
        preserved = False
        logger.debug(
            "auth: could not preserve a copy of the corrupt store at %s",
            corrupt_path,
            exc_info=True,
        )
    note = ("Original preserved at" if preserved else "A copy could NOT be preserved at")

    try:
        raw = auth_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        raw = ""
    recovered = recover_commented_store(raw) if raw else None
    if recovered is not None and _looks_like_auth_store(recovered):
        recovered.setdefault("providers", {})
        logger.warning(
            "auth: %s had // comment lines; recovered the store by ignoring them. %s %s",
            auth_file,
            note,
            corrupt_path,
        )
        return recovered  # type: ignore[no-any-return]

    logger.warning(
        "auth: failed to parse %s (%s). %s %s — refusing to continue with an empty store, "
        "which the next write would persist over every credential.",
        auth_file,
        exc,
        note,
        corrupt_path,
    )
    raise AuthStoreCorruptError(
        f"auth store {auth_file} could not be parsed ({exc}); the original is preserved at "
        f"{corrupt_path}. Restore it (or hand-fix it), then re-run the command."
    ) from exc