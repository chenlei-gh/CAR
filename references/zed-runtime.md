# Zed Runtime Integration Reference

Use this guide when running inside Zed. Keep other skills/references host-agnostic; fall back to generic routing rules whenever these host tools are absent.

## 1. Exposed Tool Capabilities in Zed

When the following tools are present in the current session, use them directly instead of guessing:

| Tool / Parameter | Purpose | Rule |
|---|---|---|
| `list_agents_and_models` | Discover agents and models actually selectable right now | Discover before fresh delegation or explicit selection; reuse valid session inventory. Skip on Fast Path. |
| `spawn_agent` | Create a native Zed subagent | Prefer over inventing external orchestration. Pass complete self-contained context. |
| `spawn_agent.model` | Select a specific subagent model | Pass only an exact `models[].id` from the native agent entry where `is_native` is `true`. Pin even a selected default; see fallback below. |
| `spawn_agent.session_id` | Continue an existing subagent session | Reuse for related follow-ups while context stays valid. **Never combine `session_id` with `model`.** |
| Parallel native tool calls | Concurrent reads/searches/checks | Prefer over spawning subagents for independent lookups or deterministic operations. |

## 2. Discovery Order (Cross-Host + Zed)

1. `list_agents_and_models` (or equivalent host-provided runtime API).
2. Explicit model/agent settings exposed in the current session.
3. Provider model-list endpoints **only** when credentials, endpoint, and authorization are explicitly available.
4. User-maintained registry as a fallback.
5. Ask the user only for a missing detail that actually blocks the decision.

Do not inspect arbitrary files, environment variables, credentials, or hidden application state. Do not assume a model is callable merely because its name appeared in a config file or earlier conversation.

Cache discovery only for the current session; recheck after availability failures or configuration changes.

## 3. Known Zed Host Boundaries

Do **not** promise or imply capabilities that this skill cannot perform in Zed:

- **Cannot switch the parent agent's active model** directly unless the host exposes a control to do so. Recommend a model and let the user switch if needed.
- **Cannot intercept every underlying model request** made by the host.
- **Cannot read live exact billing telemetry** or guaranteed per-call token invoices from inside the skill.
- **Cannot automatically persist cross-session model profiles** unless explicitly configured and authorized by the user.
- **Cannot override parent model inheritance or configured subagent defaults** beyond the documented `spawn_agent` parameters.
- **Synchronous subagents — `session_id` is not a background handle:** `spawn_agent` blocks until the subagent finishes. There is no background task handle, completion webhook, or per-item wait API in the current Zed skill contract. Therefore:
  - After deciding to delegate, emit **all currently ready, mutually non-conflicting** `spawn_agent` calls and native tool calls in the **same parallel tool-call batch** (`phase_plan.coordination.execution_batches[0]` plus independent parent L1 calls).
  - Do **not** busy-poll, sleep-loop, or re-run already-dispatched work while waiting (`wait_policy: consume_returned_results_no_idle_polling`). When a parallel batch returns, consume the returned results immediately; steps that depend on other returned items (`phase_index` / `depends_on_phases`) proceed without waiting on unrelated slow items.
  - Do **not** claim the parent "continued in the background while subagents ran" after the batch already blocked, and do not build cross-turn async schedulers until Zed exposes verifiable per-item completion or wait primitives.
- **ACP / external agents** are separate runtimes with their own model selection, authentication, tools, and permissions; never assume one is installed or authorized.
- **Advisory skill compliance (not host-enforced):** Zed's native Agent obeys `SKILL.md` and `AGENTS.md` instructionally; `car` cannot hard-intercept native Zed model calls that bypass `car route` / `car sample record`. Verify real-session adherence using Section 6 below.

## 4. Exact-ID & Fallback Discipline

- Never invent, normalize, or paraphrase a model ID. Copy the exact string returned by `list_agents_and_models`.
- If a user requests a specific model that is absent or unsupported for native `spawn_agent`, mark it `unavailable` (or `unknown` if the listing is incomplete), explain clearly, and do **not** silently substitute another model.
- Only omit `model` to inherit the user's configured default when no specific override was requested and fallback is allowed.
- `models recommend` and `models --rank` never substitute for `list_agents_and_models`: `models recommend` marks `requires_live_models: true` and returns `recommended: null` unless explicit `--models` are given. Rows in `--rank` include `dispatchable` (in `available_models` if supplied, and `model_kind != "reference_only"`), but host confirmation still comes from Zed's native inventory.
- Constraints come **only** from explicit user instruction encoded into `metadata.model_constraints`; mentioning a model in conversation is not a pin or ban. Also do not silently substitute a model without logging why: pass `deviation_reason` on that attempt in `car sample record` and report `recommendation_alignment`.

For dispatch labels, `> \*` chat notices (`路由决策`, optional host-supplied `主代理` line), batch recaps, and empty-output stop-loss, use the single authoritative rules in `SKILL.md` ("Decision Checkpoint" and "Zed Runtime & Dispatch Display") rather than duplicating them here.

## 5. Skill Installation Locations in Zed

- **Global (available in all projects):** `~/.agents/skills/cost-aware-router/SKILL.md`
  - Recommended companion entries via sibling relative symlinks: `~/.agents/skills/multi-model-deliberation -> cost-aware-router/multi-model-deliberation` and `~/.agents/skills/native-multi-agent -> cost-aware-router/native-multi-agent`.
  - When using `native-multi-agent`, keep real paths (`~/.agents/skills/cost-aware-router/agents/`, `~/.agents/skills/cost-aware-router/engine/`, and the `car` launcher in `PATH`) explicitly noted in personal `AGENTS.md` in case a host normalizes `../` lexically across symlinks.
- **Project-local (shared via repo):** `<project>/.agents/skills/cost-aware-router/SKILL.md` (keep sibling `agents/` and `engine/` reachable if also installing `native-multi-agent`).

See `README.md` for full setup, `car` launcher creation, initialization, verification, upgrade, and rollback steps. Opening the `cost-aware-router/` folder directly as a standalone workspace does **not** automatically register it in Zed's active skill catalog unless placed under one of the two locations above.

## 6. Repeatable New-Session Acceptance Checklist

Run these checks manually in a **fresh** Zed Agent session (unit/temp-ledger smoke tests alone do not prove live Zed UI adherence):

1. Start a non-Fast-Path task (e.g., multi-file investigation or 2-slice edit) in a new Zed thread without mentioning routing internals.
2. Confirm the Agent calls `list_agents_and_models` and runs `car route --record --compact` **before** dispatching any subagent (and respects `role_denylist` / `execution_allowed` / `coordination`).
3. Run `car sample pending` mid-task (or inspect after interruption): confirm `sample_pending:<task_id>` exists with `route_snapshot_ids`.
4. After completion, confirm `car sample record --expected-attempts N` ran cleanly (`bypassed_route: false`, `pending_checkpoint_closed: true`, and `recommendation_alignment` populated).
5. Run `car recover` and `car telemetry import --dry-run`: confirm no new actionable `warnings` (`pending_import_events`, `malformed_lines`, `unmatched_threads_count`), noting that non-allowlisted line deltas appear under `info`.
6. For multi-phase tasks, confirm `tasks.metadata_json.route_snapshots` retains all phase snapshots and `summarize_recommendation_alignment` returns `phase_alignments`.
