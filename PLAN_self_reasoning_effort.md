# Plan: let the model raise or lower its own reasoning effort

Owner request: allow the model to change its own thinking level (e.g. medium -> high) without
breaking the per-conversation prompt cache. Today only the user can (`/reasoning`,
`agent.reasoning_effort`).

## 1. Existing work (checked 2026-12-15)

| PR | What it does | Verdict |
|---|---|---|
| #82578 feat(agent): adaptive per-turn reasoning (open, +5643/-75) | The HARNESS picks a per-turn effort with a local heuristic over the user message; restores after the turn; children inherit. | Not taken. (1) The model never asks, so it does not meet the request. (2) It does not apply to this fork: a 3-way apply of its single commit (`4abf4a3e029`) onto `feat/self-reasoning-effort` conflicts in 16 files, 3 of them modify/delete (`agent/subagents/spawn.py`, `agent/plugin_session_fork.py`, `tests/tui_gateway/test_tui_gateway_server_config_and_slash.py` no longer exist here). Its tests could therefore not run on this tree. Borrowed: the rule "no explicit baseline -> inert" (toggling thinking presence mid-conversation is a mode switch) and the `config_defaults_reasoning.py` sibling that moves the reasoning knobs out of the over-cap `config_defaults.py`. |
| #63316 feat: runtime reasoning_effort tool (closed 2026-11-18, author closed it for the open-PR limit) and its predecessor #7282 (closed) | A model-facing `reasoning_effort` tool that mutates `agent.reasoning_config`, optionally persists to config, plus a static system-prompt guidance block. | Closest prior art, but closed and conflicting in 17 files on this fork. It also lets the model persist a new default and has no ceiling, no per-turn limit and no restore. Not ported; the design below keeps its interception idea. Issue #7273 (open) asks for exactly this. |
| #167821 delegate_task picks a child's model/provider/effort | Parent chooses effort for CHILDREN only. | Orthogonal. |
| #152969 escalate thinking-only recovery | Changes retry nudges; explicitly never changes reasoning settings. | Orthogonal. |
| #163878 MiniMax M4 adaptive thinking | Routes M4 to `output_config.effort`. | Orthogonal (wire mapping). |

Searches run: `reasoning effort tool`, `self-adjust reasoning`, `think harder`, `escalate effort`,
`set_reasoning_effort`, `thinking budget tool` (PRs and issues). Nothing open gives the model control.

## 2. Cache facts (from provider docs and this tree's code)

- Anthropic, top-level `thinking` / `output_config.effort`: "The thinking configuration ... is
  rendered into the prompt, so changing it always invalidates message blocks; tool and system caches
  are also invalidated on models that render the configuration ahead of them." Effort: "can
  invalidate message blocks, and on some models tool and system caches too ... Setting effort
  explicitly to the model's default is equivalent to omitting it."
  https://platform.claude.com/docs/en/build-with-claude/prompt-caching (What invalidates the cache);
  https://platform.claude.com/docs/en/build-with-claude/extended-thinking (budget change -> cache miss,
  measured there: `cache_creation_input_tokens=1370, cache_read_input_tokens=0`).
- Anthropic per-message effort (beta `mid-conversation-output-config-2026-07-01`, Opus 5/5.5,
  Sonnet 5.5, Haiku 5.5, Fable/Mythos 5.x) keeps the cache, BUT the new level only starts "at the
  next user turn with new input"; "a user turn that holds only tool_result blocks doesn't count",
  and the system message must stay in place forever.
  https://platform.claude.com/docs/en/build-with-claude/effort-per-message
- OpenAI Responses: "Keep the top-level reasoning.effort at its original value as changing that
  setting can rewrite instructions in the hidden system instructions" (whole prefix lost); the
  cache-preserving path is a `configuration_update` input item on GPT-6+, which must be replayed in
  its original position on every later request.
  https://developers.openai.com/api/docs/guides/prompt-caching ,
  https://developers.openai.com/api/docs/guides/reasoning (Change reasoning mid-conversation).
- OpenAI-compatible chat completions (OpenRouter, Nous, custom relays): effort is a request field
  (`agent/transports/chat_completions.py`); no provider documents its cache effect. Assume the
  worst case (one prefix miss), as for Anthropic.
- Hermes code: effort reaches every wire only through `agent.reasoning_config`
  (`agent/chat_completion_helpers.py:1293 _reasoning_config_for_wire`, `agent/codex_runtime.py:581`,
  `agent/anthropic_adapter.py:623 _thinking_kwargs`). It is not part of the system prompt, the tool
  schemas or any message. The gateway already re-sets it on a cached agent every turn
  (`gateway/run_turn_runner.py:506`) and keeps it out of the agent-cache signature
  (`gateway/run_agent_cache.py:132`: "no prompt/tool effect").

Consequence: a top-level change costs, on the next request, a rewrite of the cached message prefix
(Anthropic: always; system+tools too on some models; OpenAI Responses: possibly the whole prefix).
Restoring costs the same once more. The per-message mechanisms avoid that, but cannot take effect
inside the current tool loop (Anthropic, documented) and need a new persisted transcript item kept
in place forever, which the core does not model (strict role alternation, append-only persistence,
provider/fallback switches). They are the right follow-up for "lower effort for the next user turn"
on supported models, not for "think harder now".

## 3. Options

1. Merge #82578 — rejected (harness decides; does not apply here).
2. Port #63316 — rejected as-is (persisting, unbounded, prompt block, 17 conflicts).
3. Parameter on an existing tool (e.g. `todo_list`) — rejected: hidden side effect in an unrelated schema.
4. Text marker in the assistant reply (`<effort:high>`) — rejected: parsing model prose, invisible contract.
5. **Service-gated agent-level tool `set_reasoning_effort`, default off** — chosen. Footprint ladder:
   the model can only act through a tool; the existing slash command and config are user surfaces.
   The tool is in `_HERMES_CORE_TOOLS` but its `check_fn` answers the opt-in
   (`agent.self_reasoning_effort.enabled`), like the HA / kanban / computer_use entries, so with the
   default config no schema byte is sent. The `reasoning` toolset is listed in `CONFIGURABLE_TOOLSETS`
   (so `hermes tools` can switch it off) and in `_RECENTLY_SHIPPED_TOOLSETS` (so platforms with a saved
   toolset list receive it; the check_fn still gates it). When enabled, the schema is resolved at agent build and is
   therefore present from the first request; nothing is added mid-conversation.

## 4. Design

- `tools/reasoning_effort_tool.py`: schema + registry entry (toolset `reasoning`), static enum
  `low|medium|high|xhigh|max` and an optional short `reason`. Description states the scope (rest of
  this turn), the one-change limit and the cache cost. It names no other tool.
- `agent/model_reasoning_effort.py`: the inline executor (registered in
  `agent/inline_tool_executors.py`, so both the sequential and concurrent paths intercept it) and
  the turn-end restore.
  - Baseline = `agent.reasoning_config` at the first call in the turn (or the provider profile's
    unset default on chat-completions routes, `unset_reasoning_default`).
  - Refuses (tool error JSON, nothing changes) when: the feature is off; the baseline is unset
    with no profile default, or reasoning is off (a change would switch thinking on/off — a mode
    switch); the model catalog says the model has no reasoning; the route already rejected an effort
    (`_reasoning_effort_rejected`); a voice route owns this turn; the session runs a level the user
    chose (baseline differs from `resolve_reasoning_config(config, model)`: `/reasoning`,
    `--reasoning`, a Desktop effort pick, a one-turn `/model --reasoning`, an API request's level);
    the effort was already changed once this turn.
  - Bounds: request clamped into `[min_effort, max_effort]` from config (defaults `low`, `high`);
    a raise never resolves below the current level and a lower never above it (at ceiling/floor ->
    refused as "unchanged"); the route's entry clamp (`route_supported_efforts`) decides whether the
    wire would actually change — if not, "unchanged", no state, no cache cost. Transports still clamp
    to each provider's vocabulary as before.
  - Applies by setting `agent.reasoning_config = {**baseline, "enabled": True, "effort": level}`;
    the next API call (the next tool-round boundary) carries it. One-line status notice:
    `🧠 Reasoning effort medium → high for the rest of this turn (model: <reason>)`.
  - Restore: `end_turn_overrides(agent)` replaces the two `end_voice_turn_route(agent)` turn-exit
    calls (`agent/conversation_loop.py` finally, `agent/turn_finalizer.py`), restores the baseline
    and clears `_reasoning_effort_rejected` if it was set by the raised level, then ends the voice
    route as before.
  - `session_runtime_view` (what Desktop/TUI/gateway report and persist as the SESSION's effort)
    shows the baseline mid-turn, as it already does for the voice route.
- Config (`agent.self_reasoning_effort: {enabled: false, max_effort: high, min_effort: low}`) lives
  in a new `hermes_cli/config_defaults_reasoning.py` with the other reasoning knobs, which shrinks
  the over-cap `config_defaults.py`.

Cost bound: zero with the feature off; with it on, at most one change per user turn, so at most two
cached-prefix rewrites (change, restore) in a turn where the model used it, and none otherwise.

## 5. Tests (new file `tests/agent/test_model_reasoning_effort.py`, real AIAgent against the loopback `FakeLLMServer`)

1. The model's call raises effort for the rest of the turn (the next request's `reasoning_effort`
   is `high`), and the next user turn goes out at the baseline again.
2. A request above the ceiling is clamped to it; a request above the ceiling when already at it is
   refused and nothing changes.
3. A session level the user chose (`reasoning_config` differing from config) is never changed.
4. Second change in one turn is refused.
5. The system prompt and the `tools` payload of the requests before and after a change are
   byte-identical; only the effort field differs.
6. Off by default: the tool's schema is absent unless `agent.self_reasoning_effort.enabled`.
7. Unset baseline with no profile default / reasoning off -> refused.
8. A rejection of the raised level does not survive the restore.

Red on base: the tool does not exist on base, so 1–8 fail there (proved by running the file on a
base checkout).
