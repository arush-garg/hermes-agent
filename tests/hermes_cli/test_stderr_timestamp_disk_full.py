"""A full disk must not kill the launchd stderr/stdout wrapper (hermes_cli.stderr_timestamp).

launchd runs ``osascript -> stderr_timestamp -> gateway`` in one process group. When the wrapper
died because writing ``gateway.error.log`` raised ENOSPC, launchd saw its job exit and SIGTERMed
the group: the gateway shut down and every live session and subagent was told to stop
(seen 2026-11-24, 2026-12-04 and 2026-12-07). The wrapper must keep draining the child's pipes,
hold unwritable lines in memory, and write them once the log accepts writes again.
"""

import errno
import re
import sys
import threading


from hermes_cli import stderr_timestamp
from tests.waiting import wait_until

_TS = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}"


class _FlakyLog:
    """Text file stand-in whose writes raise ENOSPC while ``full`` is set."""

    def __init__(self, store: list, state: dict):
        self._store = store
        self._state = state

    def write(self, text: str) -> int:
        if self._state["full"]:
            self._state["failed_writes"] += 1
            raise OSError(errno.ENOSPC, "No space left on device")
        self._store.append(text)
        return len(text)

    def flush(self) -> None:
        if self._state["full"]:
            raise OSError(errno.ENOSPC, "No space left on device")

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _sink_with(state: dict, store: list):
    def opener():
        if state.get("open_fails"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return _FlakyLog(store, state)

    return stderr_timestamp._ResilientLineSink(opener)


def test_sink_holds_lines_while_full_and_writes_them_in_order_after_recovery():
    state = {"full": False, "failed_writes": 0}
    store: list[str] = []
    sink = _sink_with(state, store)

    sink.write_line("before\n")
    state["full"] = True
    sink.write_line("during 1\n")
    sink.write_line("during 2\n")
    assert state["failed_writes"] >= 2
    state["full"] = False
    sink.write_line("after\n")
    sink.close()

    text = "".join(store)
    bodies = [re.sub(f"^{_TS} ", "", line) for line in text.splitlines()]
    assert bodies[0] == "before"
    assert bodies[1].startswith("[stderr_timestamp] log writes failed") and "3 held line(s)" in bodies[1]
    assert bodies[2:] == ["during 1", "during 2", "after"]


def test_sink_survives_an_open_that_fails_and_opens_later():
    state = {"full": False, "failed_writes": 0, "open_fails": True}
    store: list[str] = []
    sink = _sink_with(state, store)

    sink.write_line("held\n")
    assert store == []
    state["open_fails"] = False
    sink.write_line("next\n")

    assert [re.sub(f"^{_TS} ", "", line) for line in "".join(store).splitlines()][-2:] == ["held", "next"]


def test_sink_memory_is_bounded_and_reports_dropped_lines(monkeypatch):
    monkeypatch.setattr(stderr_timestamp, "_HELD_BYTES_CAP", 200)
    state = {"full": True, "failed_writes": 0}
    store: list[str] = []
    sink = _sink_with(state, store)

    for i in range(50):
        sink.write_line(f"line {i:02d}\n")
    assert sink._held_bytes <= 200
    state["full"] = False
    sink.write_line("line 50\n")

    bodies = [re.sub(f"^{_TS} ", "", line) for line in "".join(store).splitlines()]
    assert "older line(s) dropped" in bodies[0]
    assert bodies[-1] == "line 50" and "line 00" not in bodies


def test_wrapper_outlives_a_full_error_log_and_returns_the_childs_exit_code(tmp_path, monkeypatch):
    """The incident: ENOSPC on gateway.error.log used to raise out of main() and end the wrapper
    while the gateway was still running. Now the child runs to completion and its exit code is
    reported; the lines written after space came back reach the log."""
    log_path = tmp_path / "gateway.error.log"
    state = {"full": True, "failed_writes": 0}
    store: list[str] = []

    def flaky_open_log(_path):
        return _FlakyLog(store, state)

    monkeypatch.setattr(stderr_timestamp, "_open_log", flaky_open_log)
    go = tmp_path / "space-freed"
    child = (
        "import os, select, sys, time\n"
        "for i in range(200):\n"
        "    sys.stderr.write(f'while full {i}\\n')\n"
        "sys.stderr.flush()\n"
        "deadline = time.monotonic() + 20\n"  # wait for the test to free the space
        f"while not os.path.exists({str(go)!r}) and time.monotonic() < deadline:\n"
        "    select.select([], [], [], 0.02)\n"
        "sys.stderr.write('after space freed\\n')\n"
        "sys.exit(7)\n"
    )
    result = {}

    def run():
        result["rc"] = stderr_timestamp.main(
            ["--error-log", str(log_path), "--", sys.executable, "-c", child])

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    wait_until(lambda: state["failed_writes"] >= 1, timeout=20, what="a failed log write")
    state["full"] = False
    go.write_text("1")
    worker.join(30)

    assert not worker.is_alive(), "wrapper hung"
    assert result.get("rc") == 7
    text = "".join(store)
    assert "after space freed" in text
    assert "while full 199" in text


def test_stdout_pump_keeps_draining_when_its_destination_fails(tmp_path, monkeypatch):
    """A stdout pump that died on a write error stopped reading the pipe, so a chatty child
    blocked forever on its next print once the 64 KiB pipe buffer filled."""
    state = {"full": True, "failed_writes": 0}
    store: list[str] = []
    monkeypatch.setattr(stderr_timestamp, "_open_stdout", lambda: _FlakyLog(store, state))
    child = (
        "import sys\n"
        "line = 'x' * 1000 + '\\n'\n"
        "for _ in range(2000):\n"  # ~2 MB, far past any pipe buffer
        "    sys.stdout.write(line)\n"
        "sys.stdout.flush()\n"
        "sys.exit(0)\n"
    )
    result = {}

    def run():
        result["rc"] = stderr_timestamp.main(
            ["--error-log", str(tmp_path / "gateway.error.log"), "--", sys.executable, "-c", child])

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(60)

    assert not worker.is_alive(), "child blocked on a stdout pipe nobody drained"
    assert result.get("rc") == 0
    assert state["failed_writes"] > 0

