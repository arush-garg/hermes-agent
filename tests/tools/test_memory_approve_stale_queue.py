"""/memory approve over a queue of background-review proposals whose pinned entries changed.

The unattended review stages every patch/remove it proposes, pinned to the full entry it saw.
Once that entry is edited, the record can never apply. Approving such a queue used to run
through the model's per-turn retry cap: after three refusals every line read "Memory
consolidation failed N times this turn. Stop retrying memory calls ..." instead of the reason.
"""

import os
import shutil
import tempfile

import pytest


@pytest.fixture
def hermes_home(monkeypatch):
    d = tempfile.mkdtemp(prefix="hermes_wa_stale_")
    home = os.path.join(d, ".hermes")
    os.makedirs(home)
    monkeypatch.setenv("HERMES_HOME", home)
    yield home
    shutil.rmtree(d, ignore_errors=True)


_OLD = "Routing: codex gpt-6.1-sol rejected (HTTP 400); luna for quick tasks; grok capped at 70 calls."
_NOW = "Routing: codex gpt-6.2-sol works; luna for quick tasks; grok capped at 70 calls."


def _stage_stale_patches(n):
    from approval import write_approval as wa
    return [wa.stage_write(wa.MEMORY, {"action": "batch", "target": "memory", "operations": [
        {"action": "patch", "old_text": "luna for quick tasks", "content": f"luna quick ({i})",
         "matched_entry": _OLD}]}, summary=f"stale {i}", origin="background_review")["id"]
        for i in range(n)]


def test_approve_all_reports_stale_writes_by_id_not_as_retry_cap(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from approval import write_approval as wa
    from tools.memory_tool import MemoryStore
    store = MemoryStore(); store.load_from_disk()
    assert store.add("memory", _NOW)["success"]
    stale_ids = _stage_stale_patches(6)
    wa.stage_write(wa.MEMORY, {"action": "add", "target": "memory", "content": "Deploys via make ship"},
                   summary="add", origin="foreground")

    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)

    assert "consolidation failed" not in out
    assert "Approved 1 memory write(s)." in out
    assert "Can never apply (6)" in out and all(i in out for i in stale_ids)
    assert _OLD not in out  # bulk output lists ids, not six copies of the old entry
    assert store.memory_entries == [_NOW, "Deploys via make ship"]
    assert sorted(r["id"] for r in wa.list_pending(wa.MEMORY)) == sorted(stale_ids)


def test_approving_a_queue_leaves_the_models_retry_cap_untouched(hermes_home):
    """The CLI passes the live agent's store; a human's bulk approve must not spend the
    model's per-turn budget of failed consolidation attempts."""
    import json
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from approval import write_approval as wa
    from tools.memory_tool import MemoryStore, memory_tool
    store = MemoryStore(); store.load_from_disk()
    assert store.add("memory", _NOW)["success"]
    _stage_stale_patches(5)
    handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)

    miss = json.loads(memory_tool(target="memory", store=store, operations=[
        {"action": "patch", "old_text": "no such text", "content": "x"}]))
    assert miss["success"] is False and "No entry matched" in miss["error"]


def test_single_stale_approve_keeps_the_full_reason(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from approval import write_approval as wa
    from tools.memory_tool import MemoryStore
    store = MemoryStore(); store.load_from_disk()
    assert store.add("memory", _NOW)["success"]
    [pending_id] = _stage_stale_patches(1)
    out = handle_pending_subcommand(wa.MEMORY, ["approve", pending_id], memory_store=store)
    assert "Entry changed since it was staged" in out and _OLD in out
    assert wa.get_pending(wa.MEMORY, pending_id) is not None
