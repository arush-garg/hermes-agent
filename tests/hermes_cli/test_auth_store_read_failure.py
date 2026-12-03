"""auth.json read failures must never degrade to an empty store that gets written back.

``_load_auth_store`` treated every exception as corruption and returned
``{"version": ..., "providers": {}}``. This module does read-modify-write in
roughly fifteen places, so an ``OSError`` (EMFILE under fd exhaustion, EACCES,
EIO, a stalled mount) followed by any ``_save_auth_store`` rewrote auth.json
with an empty provider set and destroyed every stored credential.

That was fixed for unreadable files, but a PARSE failure still degraded: a hand
edit that left ``//`` comments in the JSON (a user disabling one credential
block) made the whole store "corrupt", Hermes served an empty pool in memory,
and the next write overwrote every credential — the observed failure was every
pool vanishing at once, recoverable only from ``auth.json.corrupt``.

The contract now:
- a store whose ``//`` comment lines can be stripped to valid JSON is RECOVERED
  (the recovered store keeps every credential; the original is preserved);
- a store that cannot be recovered RAISES, and the file on disk is untouched;
- a read failure (not corruption) still raises without writing a sidecar.
"""

import errno
import json
import os
from pathlib import Path

import pytest
from hermes_cli import auth
from hermes_cli.auth_store_recovery import AuthStoreCorruptError


@pytest.fixture
def store_file(tmp_path):
    f = tmp_path / "auth.json"
    f.write_text(
        json.dumps({"version": 1, "providers": {"nous": {"api_key": "secret"}}}),
        encoding="utf-8",
    )
    return f


def _fail_read(exc):
    def _read(self, *args, **kwargs):
        raise exc
    return _read


@pytest.mark.parametrize(
    "exc",
    [
        OSError(errno.EMFILE, "Too many open files"),
        PermissionError(errno.EACCES, "Permission denied"),
        OSError(errno.EIO, "Input/output error"),
    ],
    ids=["emfile", "eacces", "eio"],
)
def test_read_failure_raises_and_leaves_the_store_alone(store_file, monkeypatch, exc):
    from pathlib import Path

    before = store_file.read_bytes()
    monkeypatch.setattr(Path, "read_text", _fail_read(exc))

    with pytest.raises(OSError):
        auth._load_auth_store(store_file)

    assert store_file.read_bytes() == before, "the store on disk was modified"
    assert not store_file.with_suffix(".json.corrupt").exists(), (
        "a read failure is not corruption and must not write a .corrupt sidecar"
    )


def test_commented_store_is_recovered_and_preserved(store_file):
    """A hand-edited store: the Gemini block was disabled with ``//`` lines.

    The JSON is unparseable as written, but stripping the comment lines recovers
    the whole store. Returning an empty store here is what wiped every pool.
    """
    commented = (
        '{\n  "version": 1,\n  "providers": {"nous": {"api_key": "secret"}},\n'
        '  // "gemini": [\n  //   {"id": "53c172"}\n  // ]\n}\n'
    )
    store_file.write_text(commented, encoding="utf-8")

    result = auth._load_auth_store(store_file)

    assert result["providers"]["nous"]["api_key"] == "secret", (
        "a commented-out block must not cost the rest of the store"
    )
    corrupt = store_file.with_suffix(".json.corrupt")
    assert corrupt.exists(), "the original must be preserved before any recovery"
    assert corrupt.read_text(encoding="utf-8") == commented


def test_commented_out_last_entry_leaves_a_recoverable_store(store_file):
    """Disabling the final credential block leaves a dangling comma behind it."""
    commented = (
        '{\n  "version": 1,\n  "providers": {"nous": {"api_key": "secret"}},\n'
        '  // "gemini": [\n  //   {"id": "53c172"}\n  // ]\n}\n'
    )
    store_file.write_text(commented, encoding="utf-8")

    result = auth._load_auth_store(store_file)

    assert result["providers"]["nous"]["api_key"] == "secret"


def test_unrecoverable_corruption_raises_and_leaves_the_store_alone(store_file):
    """Unparseable with no recoverable content: fail loudly instead of emptying.

    A degraded read is one save away from erasing every credential, so the load
    refuses; the operator restores auth.json.corrupt by hand.
    """
    store_file.write_text("{ not json", encoding="utf-8")
    before = store_file.read_bytes()

    with pytest.raises(AuthStoreCorruptError):
        auth._load_auth_store(store_file)

    assert store_file.read_bytes() == before, "a failed load must not modify the store"
    corrupt = store_file.with_suffix(".json.corrupt")
    assert corrupt.exists(), "genuine corruption must still be preserved"
    assert corrupt.read_text(encoding="utf-8") == "{ not json"


def test_healthy_store_is_returned_unchanged(store_file):
    result = auth._load_auth_store(store_file)
    assert result["providers"]["nous"]["api_key"] == "secret"


def test_auth_command_reports_a_corrupt_store_and_exits_nonzero(capsys):
    """The CLI surfaces the data-integrity failure instead of a traceback."""
    from types import SimpleNamespace

    from hermes_cli.auth_commands import auth_command

    # tests/conftest.py isolates HERMES_HOME to a temp dir; write the store there.
    auth_file = Path(os.environ["HERMES_HOME"]) / "auth.json"
    auth_file.write_text("{ not json", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        auth_command(SimpleNamespace(auth_action="list", provider="anthropic"))

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "could not be parsed" in err and "auth.json.corrupt" in err