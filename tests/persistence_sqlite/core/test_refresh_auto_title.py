"""Focused contracts for source-restricted automatic title refreshes."""

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema import TITLE_SOURCE_DERIVED, TITLE_SOURCE_LLM
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.titles import (
    get_session_title,
    get_session_title_source,
    refresh_auto_title,
    set_auto_title,
    set_session_title,
)


@pytest.fixture
def db(tmp_path):
    holder = StoreHolder(db_path=tmp_path / "state.db")
    yield holder
    holder.close()


def _sql(db, sql):
    db._execute_write(lambda conn: conn.execute(sql))


def _auto_title(db, session_id, title, source=TITLE_SOURCE_LLM):
    create_session(db, session_id=session_id, source="cli")
    assert set_auto_title(db, session_id, title, source=source)


def test_refreshes_only_when_the_existing_automatic_source_matches(db):
    _auto_title(db, "llm", "Initial LLM Title")
    _auto_title(db, "derived", "Initial Derived Title", TITLE_SOURCE_DERIVED)

    assert refresh_auto_title(db, "llm", "  Refreshed\nLLM\tTitle  ", source="llm")
    assert get_session_title(db, "llm") == "Refreshed LLM Title"
    assert get_session_title_source(db, "llm") == "llm"

    assert not refresh_auto_title(db, "derived", "Must Not Promote", source="llm")
    assert get_session_title(db, "derived") == "Initial Derived Title"
    assert get_session_title_source(db, "derived") == "derived"


def test_refresh_never_overwrites_user_or_legacy_provenance(db):
    _auto_title(db, "user", "Automatic Before Rename")
    assert set_session_title(db, "user", "User Rename")

    _auto_title(db, "legacy", "Legacy Title")
    _sql(db, "UPDATE sessions SET title_source = NULL WHERE id = 'legacy'")

    for session_id, expected in (("user", "User Rename"), ("legacy", "Legacy Title")):
        assert not refresh_auto_title(db, session_id, "Late Automatic Title", source="llm")
        assert get_session_title(db, session_id) == expected


def test_refresh_rejects_non_automatic_sources_and_missing_sessions(db):
    _auto_title(db, "known", "Known Title")

    with pytest.raises(ValueError, match="invalid automatic title source"):
        refresh_auto_title(db, "known", "Nope", source="user")
    assert not refresh_auto_title(db, "missing", "No Session", source="llm")


def test_refresh_rejects_non_lineage_collisions_without_losing_current_title(db):
    _auto_title(db, "target", "Current Title")
    _auto_title(db, "other", "Taken Title")

    with pytest.raises(ValueError, match="already in use by session other"):
        refresh_auto_title(db, "target", "Taken Title", source="llm")
    assert get_session_title(db, "target") == "Current Title"
    assert get_session_title(db, "other") == "Taken Title"


def test_refresh_transfers_a_collision_from_a_compression_ancestor(db):
    _auto_title(db, "parent", "Conversation Title")
    _auto_title(db, "child", "Child Provisional Title")
    _sql(db, "UPDATE sessions SET ended_at = 10, end_reason = 'compression' WHERE id = 'parent'")
    _sql(db, "UPDATE sessions SET parent_session_id = 'parent', started_at = 11 WHERE id = 'child'")

    assert refresh_auto_title(db, "child", "Conversation Title", source="llm")
    assert get_session_title(db, "parent") is None
    assert get_session_title(db, "child") == "Conversation Title"
    assert get_session_title_source(db, "child") == "llm"


def test_refresh_cas_does_not_clobber_a_user_rename(db):
    """A late LLM result must lose once a user rename has changed provenance."""
    _auto_title(db, "session", "Initial Automatic Title")
    assert set_session_title(db, "session", "Concurrent User Rename")

    assert not refresh_auto_title(db, "session", "Late LLM Result", source="llm")
    assert get_session_title(db, "session") == "Concurrent User Rename"
    assert get_session_title_source(db, "session") == "user"
