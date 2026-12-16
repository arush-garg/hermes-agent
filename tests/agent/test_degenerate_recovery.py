"""Degenerate-turn recovery: real turns against a scripted fake model.

When a turn degenerates (the model loops on identical tool calls until the loop guardrail
halts it, or returns a runaway-repetition final), ``agent.degenerate_recovery`` gets the
SAME turn back on track instead of ending it: force the existing compression path
(``AIAgent._compress_context``), send one ``[Hermes recovery heartbeat]`` user row on the
compacted context, and ask the model again, at most ``max_attempts`` times. After that, or
with ``enabled: false``, the pre-existing terminal behaviour stands.

Everything but the model, the tool backend and the compaction LLM is real: ``AIAgent``,
``run_conversation``, the tool executor and ``ToolCallGuardrailController``, and the config
(read from a ``config.yaml`` in the isolated ``HERMES_HOME``, defaults merged).

Seams (the only things replaced): ``agent.client.chat.completions.create`` (scripted
model), ``tools.calls.handle_function_call`` (tool backend) and ``agent._compress_context``
(the compaction LLM). Every request the model receives is recorded and checked for role
legality, so a recovery that corrupts the transcript fails here and not at a provider.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Callable
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
import hermes_yaml as yaml

from hermes_constants import get_hermes_home
from run_agent import AIAgent

HEARTBEAT_PREFIX = "[Hermes recovery heartbeat]"
RECOVERED = "recovered: the tool output above answers the question."
ENABLED = {"enabled": True, "max_attempts": 2}
SAME_ARGS = json.dumps({"query": "same"})
# Long enough to cross the stop-path runaway threshold; the marker lets tests find replays.
LOOP_MARKER = "LOOPLINE-7f3a"
REPETITIVE_FINAL = "\n".join(
    [f"{LOOP_MARKER} I will now re-check the repository state one more time."] * 400
)


# ── scripted model ──────────────────────────────────────────────────────────


def _tool_call(call_id: str, name: str = "terminal", arguments: str = SAME_ARGS):
    return SimpleNamespace(
        id=call_id, type="function", function=SimpleNamespace(name=name, arguments=arguments)
    )


def _response(content, tool_calls=None, *, finish_reason=None, stream_cut=False):
    msg = SimpleNamespace(
        content=content, tool_calls=tool_calls, reasoning_content=None, reasoning=None
    )
    finish = finish_reason or ("tool_calls" if tool_calls else "stop")
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason=finish)], model="test/model", usage=None,
        _runaway_repetition=stream_cut,
    )


def _text(message: dict) -> str:
    """What the provider is shown for a row (``api_content`` wins over ``content``)."""
    for key in ("api_content", "content"):
        value = message.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return " ".join(p.get("text", "") for p in value if isinstance(p, dict))
    return ""


def _is_heartbeat(message: dict) -> bool:
    return message.get("role") == "user" and _text(message).startswith(HEARTBEAT_PREFIX)


@dataclass
class ScriptedModel:
    """Fake model whose next move is a function of the request it is given.

    ``policy(model, messages)`` returns a response; ``requests`` keeps a deep copy of every
    ``messages`` payload so tests can inspect exactly what the provider would have seen.
    """

    policy: Callable[[ScriptedModel, list], object]
    requests: list = field(default_factory=list)

    def __call__(self, **kwargs):
        messages = copy.deepcopy(kwargs["messages"])
        self.requests.append(messages)
        return self.policy(self, messages)

    @property
    def heartbeat_requests(self) -> list:
        """Requests whose final row is a recovery heartbeat."""
        return [r for r in self.requests if r and _is_heartbeat(r[-1])]

    def call_id(self) -> str:
        return f"call_{len(self.requests)}"


def loops_until_heartbeat(model: ScriptedModel, messages: list):
    """Replays the identical tool call until recovered by a heartbeat, then answers."""
    if any(_is_heartbeat(m) for m in messages):
        return _response(RECOVERED)
    return _response("", [_tool_call(model.call_id())])


def loops_forever(model: ScriptedModel, messages: list):
    """Ignores every warning, compaction and heartbeat."""
    return _response("", [_tool_call(model.call_id())])


def repetitive_final_until_heartbeat(model: ScriptedModel, messages: list):
    if any(_is_heartbeat(m) for m in messages):
        return _response(RECOVERED)
    return _response(REPETITIVE_FINAL)


def repetitive_final_forever(model: ScriptedModel, messages: list):
    return _response(REPETITIVE_FINAL)


# ── role legality ───────────────────────────────────────────────────────────


def assert_legal_request(messages: list, *, may_end_on_assistant: bool = False) -> None:
    """Provider-legal transcript: strict user/assistant alternation (tool results ride
    between), every tool call answered exactly once before the next non-tool row, no orphan
    tool rows, starts on a user row, ends on a row the model can answer."""
    body = [m for m in messages if m.get("role") != "system"]
    assert all(m.get("role") != "system" for m in messages[1:]), "system row mid-transcript"
    assert body and body[0]["role"] == "user", [m["role"] for m in body[:3]]
    allowed_last = {"user", "tool", "assistant"} if may_end_on_assistant else {"user", "tool"}
    assert body[-1]["role"] in allowed_last, f"ends on {body[-1]['role']}"

    pending: set[str] = set()
    prev = None
    for m in body:
        role = m["role"]
        assert role in {"user", "assistant", "tool"}, f"unexpected role {role}"
        assert not (role == prev and role != "tool"), f"two consecutive {role} rows"
        if role == "tool":
            assert m["tool_call_id"] in pending, f"orphan tool result {m['tool_call_id']}"
            pending.discard(m["tool_call_id"])
        else:
            assert not pending, f"{role} row before tool results {pending} were delivered"
            if role == "assistant":
                pending = {c["id"] if isinstance(c, dict) else c.id for c in m.get("tool_calls") or []}
        prev = role
    assert not pending, f"unanswered tool calls {pending}"


# ── harness ─────────────────────────────────────────────────────────────────


def _write_config(*, recovery: dict | None, hard_stop: bool = True) -> None:
    cfg: dict = {"tool_loop_guardrails": {"hard_stop_enabled": hard_stop}}
    if recovery is not None:
        cfg["agent"] = {"degenerate_recovery": recovery}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")


def _tool_defs() -> list[dict]:
    return [{
        "type": "function",
        "function": {
            "name": "terminal",
            "description": "Run a terminal command",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
    }]


@dataclass
class Run:
    agent: AIAgent
    model: ScriptedModel
    result: dict
    compress_calls: list  # [(messages_in, kwargs)]
    executed_args: list

    @property
    def requests(self) -> list:
        return self.model.requests

    @property
    def heartbeats(self) -> list:
        return self.model.heartbeat_requests


def run_turn(
    policy,
    *,
    recovery: dict | None = ENABLED,
    tool_result: str = json.dumps({"results": ["same"]}),
    compaction: str = "summarize",
    max_iterations: int = 40,
    dispatch: Callable | None = None,
    turns: int = 1,
) -> Run:
    """Run ``policy`` on one agent and return the last turn and all requests.

    ``compaction``: ``"summarize"`` replaces the history with first user row + an assistant
    summary (what the real compressor does); ``"passthrough"`` returns the rows unchanged,
    so a replayed row can only be absent if production kept it out of the transcript.
    """
    _write_config(recovery=recovery)
    with (
        patch("model_tools.get_tool_definitions", return_value=_tool_defs()),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            model="test/model",
            max_iterations=max_iterations,
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            platform="cli",
        )
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent._disable_streaming = True
    agent.tool_delay = 0
    agent.save_trajectories = False

    model = ScriptedModel(policy)
    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = model

    compress_calls: list = []

    def fake_compress(messages, system_message, **kwargs):
        compress_calls.append((copy.deepcopy(messages), kwargs))
        if compaction == "passthrough":
            return list(messages), system_message
        first_user = next(m for m in messages if m.get("role") == "user")
        summary = {"role": "assistant", "content": "[summary] earlier tool work was compacted."}
        return [first_user, summary], system_message

    dispatched: list = []

    def fake_dispatch(function_name, function_args, *args, **kwargs):
        dispatched.append(function_args)
        return dispatch(function_args) if dispatch else tool_result

    compression_stub = (
        nullcontext() if compaction == "real"
        else patch.object(agent, "_compress_context", side_effect=fake_compress)
    )
    with (
        patch("tools.calls.handle_function_call", side_effect=fake_dispatch),
        compression_stub,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        for _ in range(turns):
            result = agent.run_conversation("find the answer", conversation_history=[])
    return Run(agent, model, result, compress_calls, dispatched)


def _assert_recovered_in_same_turn(run: Run) -> None:
    assert run.result["final_response"] == RECOVERED
    assert "guardrail" not in run.result
    assert not run.result["turn_exit_reason"].startswith("guardrail")
    assert run.result["turn_exit_reason"].startswith("text_response"), run.result["turn_exit_reason"]


# Both flavours of "identical tool calls": identical results (no-progress streak) and
# identical failures (exact-failure replay). The real controller decides when each halts.
IDENTICAL_LOOPS = [
    pytest.param(json.dumps({"results": ["same"]}), id="identical-results"),
    pytest.param(json.dumps({"error": "boom"}), id="identical-failures"),
]


# ── recovery of identical tool-call loops ───────────────────────────────────


@pytest.mark.parametrize("tool_result", IDENTICAL_LOOPS)
def test_identical_tool_call_loop_is_recovered_within_the_same_turn(tool_result):
    run = run_turn(loops_until_heartbeat, tool_result=tool_result)

    _assert_recovered_in_same_turn(run)
    # The guardrail genuinely tripped (the model replayed the call many times) ...
    assert len(run.executed_args) >= 5
    # ... and recovery cost exactly one forced compaction and one heartbeat request.
    assert len(run.compress_calls) == 1
    assert len(run.heartbeats) == 1
    # One user prompt in, one run_conversation call, no second turn needed.
    real_user_rows = [
        m for m in run.result["messages"]
        if m.get("role") == "user" and not _is_heartbeat(m)
    ]
    assert len(real_user_rows) == 1


@pytest.mark.parametrize("tool_result", IDENTICAL_LOOPS)
def test_recovery_forces_the_existing_compression_path_on_the_looping_transcript(tool_result):
    run = run_turn(loops_until_heartbeat, tool_result=tool_result)

    (messages_in, kwargs), = run.compress_calls
    # Compacts the transcript that degenerated, not an empty or pre-loop one.
    assert sum(1 for m in messages_in if m.get("role") == "tool") >= 5
    # Forced: the threshold/cooldown gates that normally keep a small context uncompressed
    # must not apply (this transcript is far below any compression threshold).
    assert kwargs.get("force") or kwargs.get("bypass_cooldown"), kwargs


@pytest.mark.parametrize("compaction", ["summarize", "passthrough"])
def test_heartbeat_is_a_single_user_row_ending_the_request_after_compaction(compaction):
    run = run_turn(loops_until_heartbeat, compaction=compaction)

    _assert_recovered_in_same_turn(run)
    request = run.heartbeats[0]
    heartbeat_rows = [m for m in request if _is_heartbeat(m)]
    assert len(heartbeat_rows) == 1
    assert _is_heartbeat(request[-1])
    # It rides the context compaction produced: the looped tool batches are not re-sent
    # beyond what compaction kept.
    if compaction == "summarize":
        assert [m["role"] for m in request if m["role"] != "system"] == [
            "user", "assistant", "user",
        ]


@pytest.mark.parametrize("compaction", ["summarize", "passthrough"])
@pytest.mark.parametrize("policy", [loops_until_heartbeat, repetitive_final_until_heartbeat])
def test_every_request_during_recovery_is_role_legal_and_prefix_stable(policy, compaction):
    run = run_turn(policy, compaction=compaction)

    _assert_recovered_in_same_turn(run)
    assert len(run.heartbeats) == 1
    for request in run.requests:
        assert_legal_request(request)
    # Recovery rides a user row; the cached system prefix is never rebuilt.
    system_rows = {json.dumps(r[0], sort_keys=True) for r in run.requests if r[0]["role"] == "system"}
    assert len(system_rows) == 1
    # The transcript the caller gets back is legal too.
    assert_legal_request(run.result["messages"], may_end_on_assistant=True)


def test_recovery_leaves_the_loop_state_usable_so_the_model_gets_a_real_second_chance():
    """After recovery the model may do real work again: a DIFFERENT call is executed and
    its result reaches the model, rather than being refused by the halt that triggered
    recovery."""

    def policy(model, messages):
        if not any(_is_heartbeat(m) for m in messages):
            return _response("", [_tool_call(model.call_id())])
        if any("fresh-result" in _text(m) for m in messages if m.get("role") == "tool"):
            return _response(RECOVERED)
        args = json.dumps({"query": "something else"})
        return _response("", [_tool_call(model.call_id(), arguments=args)])

    def dispatch(args):
        fresh = args.get("query") != "same"
        return json.dumps({"results": ["fresh-result" if fresh else "same"]})

    run = run_turn(policy, dispatch=dispatch)

    _assert_recovered_in_same_turn(run)
    assert any(c.get("query") == "something else" for c in run.executed_args)
    for request in run.requests:
        assert_legal_request(request)


# ── exhaustion ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("max_attempts", [1, 2])
@pytest.mark.parametrize("tool_result", IDENTICAL_LOOPS)
def test_a_model_that_ignores_recovery_gets_exactly_max_attempts_then_the_normal_halt(
    max_attempts, tool_result
):
    run = run_turn(
        loops_forever,
        recovery={"enabled": True, "max_attempts": max_attempts},
        tool_result=tool_result,
    )

    assert len(run.compress_calls) == max_attempts
    assert len(run.heartbeats) == max_attempts
    # Then the pre-existing guardrail halt, unchanged: same exit, same metadata, and the
    # turn ended well before the iteration budget.
    assert run.result["turn_exit_reason"] == "guardrail_halt"
    assert run.result["guardrail"]["action"] in {"halt", "block"}
    assert run.result["final_response"]
    assert HEARTBEAT_PREFIX not in run.result["final_response"]
    assert len(run.requests) < 40
    for request in run.requests:
        assert_legal_request(request)


# ── disabled ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tool_result", IDENTICAL_LOOPS)
def test_disabled_recovery_keeps_the_original_guardrail_halt(tool_result):
    run = run_turn(
        loops_until_heartbeat,
        recovery={"enabled": False, "max_attempts": 2},
        tool_result=tool_result,
    )

    assert run.result["turn_exit_reason"] == "guardrail_halt"
    assert run.result["guardrail"]["action"] in {"halt", "block"}
    assert run.compress_calls == []
    assert run.heartbeats == []
    assert not any(_is_heartbeat(m) for r in run.requests for m in r)
    assert RECOVERED not in run.result["final_response"]


def test_disabled_recovery_keeps_the_original_repetitive_final_refusal():
    run = run_turn(repetitive_final_until_heartbeat, recovery={"enabled": False, "max_attempts": 2})

    assert run.compress_calls == []
    assert run.heartbeats == []
    assert run.result["final_response"] != RECOVERED
    assert LOOP_MARKER not in run.result["final_response"]
    assert len(run.requests) == 1


def test_recovery_is_on_by_default_when_the_config_section_is_absent():
    run = run_turn(loops_until_heartbeat, recovery=None)

    _assert_recovered_in_same_turn(run)
    assert len(run.compress_calls) == 1


# ── repetitive final answers ────────────────────────────────────────────────


@pytest.mark.parametrize("compaction", ["summarize", "passthrough"])
def test_repetitive_final_is_recovered_without_replaying_the_repeated_bytes(compaction):
    run = run_turn(repetitive_final_until_heartbeat, compaction=compaction)

    _assert_recovered_in_same_turn(run)
    assert len(run.compress_calls) == 1
    assert len(run.heartbeats) == 1
    # The looped final must not reach the model again (replaying it re-seeds the loop) ...
    recovery_request = run.heartbeats[0]
    assert not any(LOOP_MARKER in _text(m) for m in recovery_request)
    # ... nor the compaction input, nor the transcript the caller persists.
    assert not any(LOOP_MARKER in _text(m) for m in run.compress_calls[0][0])
    assert not any(LOOP_MARKER in _text(m) for m in run.result["messages"])
    assert LOOP_MARKER not in run.result["final_response"]


@pytest.mark.parametrize("stream_cut", [False, True], ids=["token-limit", "stream-cut"])
def test_repetitive_truncation_rebuilds_request_without_replaying_partial(stream_cut):
    def policy(model, messages):
        if _is_heartbeat(messages[-1]):
            return _response(RECOVERED)
        return _response(REPETITIVE_FINAL, finish_reason="length", stream_cut=stream_cut)

    run = run_turn(policy, compaction="passthrough")
    _assert_recovered_in_same_turn(run)
    assert len(run.compress_calls) == len(run.heartbeats) == 1
    assert len(run.requests) == 2
    assert not any(LOOP_MARKER in _text(m) for m in run.requests[-1])
    assert_legal_request(run.requests[-1])


def test_a_repetitive_final_that_persists_is_not_replayed_after_attempts_are_exhausted():
    run = run_turn(repetitive_final_forever, recovery={"enabled": True, "max_attempts": 2})

    assert len(run.compress_calls) == 2
    assert len(run.heartbeats) == 2
    # Ends as the pre-existing refusal does: nothing the model looped on is delivered,
    # persisted, or fed back.
    assert LOOP_MARKER not in run.result["final_response"]
    assert run.result["final_response"]
    assert not any(LOOP_MARKER in _text(m) for r in run.requests for m in r)
    assert not any(LOOP_MARKER in _text(m) for m in run.result["messages"])
    for request in run.requests:
        assert_legal_request(request)


def test_attempt_budget_resets_when_the_same_agent_runs_a_new_turn():
    run = run_turn(repetitive_final_until_heartbeat, turns=2, recovery={"max_attempts": 1})
    _assert_recovered_in_same_turn(run)
    assert len(run.compress_calls) == len(run.heartbeats) == 2


def test_real_compression_with_too_little_history_still_sends_the_heartbeat():
    run = run_turn(repetitive_final_until_heartbeat, compaction="real")
    _assert_recovered_in_same_turn(run)
    assert len(run.heartbeats) == 1
    assert "Context was compacted" not in _text(run.heartbeats[0][-1])
    assert_legal_request(run.heartbeats[0])


def test_an_asked_for_repetitive_answer_below_runaway_scale_is_delivered_untouched():
    short_repeat = "\n".join(["ok"] * 50)

    def policy(model, messages):
        return _response(short_repeat)

    run = run_turn(policy)

    assert run.result["final_response"] == short_repeat
    assert run.compress_calls == []
    assert run.heartbeats == []
