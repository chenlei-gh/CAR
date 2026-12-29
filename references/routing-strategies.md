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

- Explicitly assess splitting. Default to splitting independent work; stay unsplit only for a stated coupling, overhead, risk, or authorization reason.
- Keep lightweight lookups on L1. Two or more independent deep-research questions default to L3 parallel `read_only` researchers returning concise cited summaries.
- Fix contracts/interfaces, ownership, and acceptance criteria before parallel implementation; assign disjoint files/resources. The parent integrates and verifies, with independent review according to risk.
- Set least-privilege access and explicit budget, delegation-depth, and concurrency limits (normally depth **1**, at most **3 concurrent subagents**).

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
