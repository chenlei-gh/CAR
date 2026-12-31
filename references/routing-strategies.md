# Routing Strategies Reference

Use this guide for non-trivial tasks involving task classification, specialized skills, multi-phase workflows, execution modes, or mid-task re-routing.

## 1. Task Classification Axes

Assess only the axes relevant to the decision:

- **Complexity:** `low` / `medium` / `high`
- **Risk (impact if wrong):** `low` / `medium` / `high`
- **Ambiguity:** `low` / `medium` / `high`
- **Tool dependence:** `none` / `moderate` / `essential`
- **Context demand:** `small` / `large` / `very_large`
- **Parallelizability:** `none` / `partial` / `high`
- **Verification need:** `ordinary` / `strong` / `independent`

### Default Task Classes
- `simple`: direct explanation, small edit, short transform, obvious fix.
- `standard`: multi-step task with clear goal and bounded uncertainty.
- `complex`: architecture, substantial coding, cross-module debugging, broad research, or interacting constraints.
- `high_stakes`: security-sensitive, destructive, financial/legal/medical, or production-impacting work.

`high_stakes` strengthens verification and authorization requirements; it does **not** automatically mean selecting the most expensive model.

> **Qualitative strategy tiers, not the engine enumeration.** `simple`/`standard`/`complex`/`high_stakes` are qualitative routing tiers that set path depth and verification strength. The engine CLI instead uses the flat `TASK_CLASSES` enumeration (`engine/src/cost_aware_router/models.py`): `simple_qa`, `simple_edit`, `standard_bugfix`, `complex_bugfix`, `refactor_large`, `arch_decision`, `research`, `high_impact_decision`, `parallel_modules`, `conflict_resolution`. The two are not 1:1; an approximate correspondence is `simple` ≈ `simple_qa`/`simple_edit`; `standard` ≈ `standard_bugfix`; `complex` ≈ `complex_bugfix`/`refactor_large`/`arch_decision`/`research`/`parallel_modules`/`conflict_resolution`. `high_stakes` is a risk overlay (typically `high_impact_decision`): any class should be handled as `high_stakes` — stronger verification and authorization — when impact is high or the work is hard to reverse.

## 2. Skill-First Routing

Prefer matching domain skills and deterministic tools before escalating to a stronger model. A missing domain procedure is not a model capability failure.

Examples of good skill/tool routing:
- A domain-specific workflow skill exists -> load that skill instead of rediscovering APIs ad hoc.
- A documentation/data/platform skill exists -> load it and follow its authorization rules.
- Searching symbols or reading files -> use native search/read tools directly instead of spawning a search subagent.

Rules:
- Never load all available skill bodies just to discover which one applies; match from catalog names/descriptions first.
- Never recursively load `cost-aware-router` from itself.
- Never override a domain skill's own safety or permission constraints.
- Treat a skill's presence as **procedural knowledge**, not as proof that you have service credentials or user permission.

## 3. Phase-Aware Routing

For complex tasks, route distinct execution phases independently when their capability requirements differ materially.

### Split Decision (Required for Large Tasks)

See `../SKILL.md` → "Decision Checkpoint" (Explore / Implement / Reassess & Stall) and "Hard Rules" (bounds: depth **1**, at most **3 concurrent subagents**, least-privilege) for the authoritative split, dispatch, and recovery rules. Always assess splitting for large tasks; default to splitting independent work and stay unsplit only for a stated coupling, overhead, risk, or authorization reason. When subtasks share contracts or core files (e.g., ports, composition root, migrations, schemas), treat closing those shared files as a small serial parent slice first, then re-evaluate remaining independent files for parallel dispatch; do not reject parallelism solely because files sit in the same package/compilation unit.

| Phase | Primary Capabilities | Typical Route |
|---|---|---|
| Structure scan / lookup | search, extraction | L1 native tools (parallel) |
| Code localization | `code_understanding` | L1 parent or cost-effective L2 |
| Root-cause analysis | `reasoning`, `debugging` | Parent or strong-reasoning L2 |
| Solution design | `architecture`, trade-offs | Parent or specialist L2 |
| Implementation | `code_generation`, `instruction_following` | Reliable coding path |
| Test design | `verification`, edge cases | Parent or independent L2 |
| Test / build execution | deterministic execution | L1 native tools |
| Final review | `review`, `verification` | Parent or fresh-context L2 (when justified) |

Keep tightly coupled phases together when context-transfer overhead or risk of lost constraints outweighs the benefit of specialization. The parent agent always owns continuity, integration, acceptance criteria, and the final result.

## 4. Execution Modes

| Mode | Goal | Routing Tendency |
|---|---|---|
| `auto` | Adaptive balance (default) | Start simple; specialize only on clear payoff. |
| `economy` | Lower total completion cost | Minimize delegation; reuse valid context; trim non-essential context. |
| `balanced` | Balance reliability and cost | Selective L2/L3 delegation when clearly beneficial. |
| `quality` | Maximize correctness/reliability | Stronger evidence, tighter checks, independent review for high-risk work. |
| `speed` | Minimize critical-path latency | Safely parallelize independent L1 tool calls or L3 subtasks. |

**Invariant:** Execution modes only shift optimization weights. They must never bypass minimum correctness checks, safety boundaries, or required user authorization. (`economy` cannot skip necessary tests; `speed` cannot skip approvals.)

**Explicit model constraints only (`metadata.model_constraints`):** Free-text mentions of a model ("what about Gemini/Grok?"), comparisons, or complaints about expensive models must **never** be turned into hard `include_only`/`exclude` filters. The engine (`resolve_model_constraints`) reads only `metadata.model_constraints`:
- `exclude_models`: list of exact model IDs excluded everywhere (role evaluation and assignment).
- `include_only_models`: list of exact model IDs forming the allowed set.
- `pin_by_role`: mapping `{"<role>": ["<model_id>", ...]}` restricting a role to specific model IDs.

When the user objects to cost, switch `mode` to `"economy"` and re-run routing so cost weight rises naturally — do not ban delegation or pin flagship models from conversation tone.

### D0 verification vs core deliberation seats

`scheduler.is_core_deliberation_role(role, deliberation_level, task)` is true only for `VERIFICATION_ROLES` when `deliberation_level` is `D1`/`D2`/`D3`, `risk_level == "high"`, or `task_class` is `arch_decision`/`high_impact_decision`/`conflict_resolution`:
- **Core seats:** in `auto` mode use `quality` weights (`role_mode_weights_for`) and tier order `("flagship", "balanced", "fast")` (`tier_preference_for_role`), plus capability floor and `core_penalty` demotion for `utility_quality < 0.5` in `plan_assignment` (when `deliberation_level` is passed).
- **Ordinary D0 checks / routine researchers:** do **not** inherit flagship-first preference — `VERIFICATION_ROLES` get `("balanced", "fast", "flagship")` and `researcher` gets `("fast", "balanced", "flagship")`. When `deterministic_check_sufficient` is true on a low-risk, reversible D0 task with no material uncertainty, disagreement, external research, user deliberation request, or `arch_decision`/`conflict_resolution`/`high_impact_decision` class and `independent_subtasks <= 1`, `route_task` trims optional verification roles not in `gate.recommended_roles` and records `phase_plan.d0_review_trim` (`applied`, `removed_roles`, `reason`). `score_hysteresis_margin` swap logic has been retired.

### Phase coordination and waiting (`phase_plan.coordination`, `phase_index`, `depends_on_phases`)

Phases carry `phase_index` and `depends_on_phases` (sequential phase indices). `build_coordination_plan` emits `phase_plan.coordination` with `mode: "zed_sync_batches"`:
- Pass optional `metadata.work_items` (`id`, `write_paths`/`writes`, `read_paths`/`reads`, `shared_resources`/`shared`). Two items conflict on `write-write`, `write-read`, or shared `shared_resources`. `conflicts`, `parallel_safe`, `batch_of`, and `execution_batches` greedily group mutually non-conflicting items into the same batch.
- Zed `spawn_agent` is synchronous: `session_id` is **not** a background task handle. Dispatch all mutually non-conflicting work items of the current batch (plus independent parent tool calls) in one parallel tool-call turn. When results return, consume returned results immediately (`wait_policy: "consume_returned_results_no_idle_polling"`) instead of idle-polling slow subagents; only steps that genuinely `depends_on` pending outputs wait. Do not declare overall completion until all required phase outcomes are verified. `coordination.voi_economics` copies `voi_assessment.economics` (flagged `cost_basis`/`time_basis: "estimated_not_measured"`).

## 5. Adaptive Re-Routing (Both Directions)

Re-evaluate the active route only when new evidence materially changes complexity, risk, capability requirements, available tools, or remaining budget.

| Signal | Adjustment |
|---|---|
| Actual complexity turns out higher | Upgrade analysis depth, split phases, or escalate capability. |
| New independent subtasks emerge | Apply the split decision and check shared resources before parallelizing. |
| Phase change, stall, or confirmed compaction | Preserve verified results and schedule only unfinished or unverified work; do not restart completed tasks. |
| Task turns out simpler than expected | De-escalate and cancel unnecessary planned delegation. |
| Clear root cause found early | Stop unrelated exploration and proceed to fix + verify. |
| Context grows noisy or constrained | Compress non-essential context or isolate in a focused subtask. |
| Budget running tight | Re-plan remaining work around essential acceptance criteria. |
| Tool becomes unavailable | Switch to an authorized fallback tool or report the blocker. |
| Conflicting verification evidence | Run a discriminating check before adding more model opinions. |
| Risk level rises | Re-check authorization and verification level. |

Never continue an expensive plan purely because of sunk cost.
