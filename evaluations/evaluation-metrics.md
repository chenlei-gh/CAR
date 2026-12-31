# Evaluation Metrics & P2 Roadmap

Use this guide when auditing whether routing decisions actually improve outcomes and lower total cost, or when planning future extensions beyond v2.

## 1. North-Star Metric

Do **not** optimize raw token count or per-call price alone. Track:

```text
cost_per_successful_task = total_actual_cost_across_comparable_tasks / successful_task_count
```

Include retries, orchestration, context copying, integration, and verification calls in `total_actual_cost_across_comparable_tasks`.

## 2. Core Metrics

| Metric | What It Measures | Why It Matters |
|---|---|---|
| `task_success_rate` | Fraction of tasks meeting acceptance criteria | Primary effectiveness floor |
| `first_pass_success_rate` | Accepted on the first attempt without rework | Captures hidden retry cost |
| `cost_per_successful_task` | Total spend per verified success | True cost efficiency |
| `time_to_completion` | End-to-end wall-clock latency | Captures parallelism payoff & overhead |
| `retry_rate` | Share of tasks requiring retries | Flags poor diagnosis or weak model fit |
| `escalation_rate` | Share of tasks escalating model/path | Tracks initial routing accuracy |
| `delegation_overhead` | Extra time/tokens spent briefing and merging | Catches over-orchestration |
| `tool_error_rate` | Share of malformed or mis-targeted tool calls | Measures `tool_use` reliability |
| `constraint_violation_rate` | Violations of explicit user/safety constraints | Measures `instruction_following` gate |
| `rework_rate` | Verified-looking steps later reverted/fixed | Reveals premature completion |
| `unnecessary_delegation_rate` | Subagents spawned for Fast Path / L1 tasks | Measures Fast Path discipline |

Only report metrics backed by actual observations. Leave unavailable billing or timing fields as `unknown`.

### Recommendation alignment and the model funnel (implemented, engine-verified)

- **Alignment (`Ledger.summarize_recommendation_alignment(task_id)` / `recommendation_alignment` in `sample record`):** compares `decision_snapshot.recommended_models` (falling back to `selected_models` or `role_assignments`) with distinct `calls.model_id` where `role != 'orchestrator'`. `matched` is true only when `dispatch_deviations` is empty and sorted `actual` equals sorted `recommended`. Explicit attempt-level `deviation_reason` entries (stored in `metadata_json.dispatch_deviations`, merged by `call_id`) explain each departure.
- **Per-model funnel (`Ledger.build_model_funnel` / `car models --funnel`):** reports `candidate_count`, `available_count`, `excluded_count` (+ `exclusion_reasons`), `eligible_count`, `recommended_count`, `called_count` (excludes `orchestrator` and filters by `--role` if given), and `verified_pass_count` (deduplicated per `(task_id, model_id)` for `status='pass'` with `deterministic`/`human` verification). Tasks marked `is_synthetic` or with synthetic `sample_kind` (`test`/`benchmark`/`rehearsal`) are skipped and counted in `synthetic_tasks_excluded`.
- **Interpretation rule:** a model with `recommended_count == 0` and non-empty `exclusion_reasons` was filtered by constraints/tiers/health/price, not ignored by chance. Low usage alone never justifies brand quotas, mention-based bonuses, or exploration on high-risk tasks.
- **Exploration and coordination honesty:** bounded cold-start exploration is allowed only in `adaptive` + `low` risk + `reversible` + `deterministic_check_sufficient=True` + D0 non-core role + `price_spread <= cold_start_exploration_max_extra_usd` (default `0.05`) + `exploration_rate` draw (policy validation enforces `exploration_rate` in `[0, 0.3]`). `voi_assessment.economics` and `coordination.voi_economics` carry `estimated_not_measured` and must never be reported as measured cost/time savings.

## 3. Lightweight In-Session Decision Log

Keep a brief log only for non-trivial tasks when helpful:

- Task class, mode, and active constraints
- Execution path (L0–L4), skills/tools, and model ID(s)
- Reason selected
- Actual outcome (`pass` / `partial` / `fail`) and verification evidence
- Observed cost/latency (only if exposed)
- One concrete adjustment for next time

Separate task-specific observations from general model capability; do not overfit to a single success or failure.

## 4. Explicitly Deferred Capabilities (Do Not Build Prematurely)

| Feature | Why Deferred |
|---|---|
| Live web scraping of provider price tables | Fragile, adds network overhead, billing tiers vary by account |
| Automatic benchmark runs per session | Directly conflicts with saving cost and latency |
| Static global model leaderboard | Goes stale quickly and ignores user-specific constraints |
| Forced weighted composite score per model | Creates an illusion of precision without data |
| Bandit / RL auto-routing | Requires substantial controlled outcome samples |
| Multi-model majority voting | High cost; agreement does not guarantee correctness |
| Unconditional independent review | Negative ROI on low-risk tasks |
| Auto-editing host configuration | Outside the safe scope of a portable skill |
| Automatic parent-model switching | Not exposed by current Zed skill/tool contract |

## 5. P2 Roadmap (Implement Only After Prerequisites Are Met)

See the [CAR implementation roadmap](../ROADMAP.md) for sequencing, rollout gates, and end-to-end acceptance criteria.

| Capability | Prerequisite |
|---|---|
| Cross-session capability memory | Explicit user opt-in, privacy/redaction rules, simple storage |
| Dynamic capability calibration | Enough comparable, labeled real outcomes |
| Actual billing/cost tracking | Reliable host/provider telemetry |
| Model version drift detection | Stable version identifiers exposed by runtime |
| Adaptive budget allocation | Historical cost-vs-success baselines per task class |
| Automated routing regression harness | Controlled test runner and reproducible fixtures |
