# Cost, Budget, and Parallel ROI Reference

Use this guide when making explicit cost/latency trade-offs, setting delegation budgets, or deciding whether parallelism pays off.

## 1. Expected Total Completion Cost

Optimize for the full task, never a single call:

```text
expected_total_cost ≈ initial_cost
                    + retry_probability × retry_cost
                    + verification_cost
                    + orchestration_cost
                    + integration_cost
```

Do **not** treat "smallest model" as synonymous with "lowest cost." A cheaper call that fails repeatedly, misses constraints, or triggers expensive rework often costs more overall.

Treat this formula as a qualitative decision aid unless you have real observed outcome data and verified pricing.

## 2. Mutually Exclusive Token Billing Formula

Different providers define `input_tokens` and `output_tokens` differently (some include cached reads or reasoning tokens inside totals). **Use mutually exclusive billing buckets matching the provider's actual documentation** to avoid double counting:

```text
estimated_cost = (
    uncached_input_tokens  × uncached_input_rate
  + cache_read_tokens      × cache_read_rate
  + cache_write_tokens     × cache_write_rate
  + billable_output_tokens × output_rate
) / 1,000,000
+ separately_billed_fees
```

Rules:
- Never double-count cached tokens that are already included in `input_tokens`.
- Never double-count reasoning/thinking tokens that are already included in `output_tokens`.
- Include separately billed tool/API fees only when actually charged.
- Distinguish **usage-based API pricing**, **subscription/quota plans**, and **local models** (compute/latency cost, not per-token fee).
- Account for parent-agent decomposition, context-copying, integration, and verification calls.

## 3. When Prices or Token Counts Are Unknown

- Never invent numeric dollar estimates or percentage savings.
- Use qualitative cost bands only when grounded in real host/provider information.
- Do **not** invoke multiple extra models solely to hunt for the cheapest option when pricing is unknown.
- When quality is expected to be comparable and risk is unchanged, prefer fewer calls, lower context duplication, and simpler paths.

### Six-value `price_origin` precedence and strict budgets

Dual-track resolution (`resolve_effective_price` / `resolve_route_pricing` in `intelligence.py`, also used by `route_task` via `merge_policy_only_pricing` and `models recommend`) labels every resolved price with `price_origin`:

| `price_origin` | Meaning | Precedence |
|---|---|---|
| `channel_locked` | Locked, non-`policy_active` channel price | 1 (highest) |
| `channel` | Non-`policy_active` channel price — **even if expired** (`is_stale: true`, `channel_price_stale` warning) | 2 |
| `policy_mirror` | Channel price synced from `policy_active` and matching current policy `pricing.models` entry | 3 |
| `policy` | Current active policy `pricing.models` entry (wins immediately over a stale `policy_mirror` whose rates differ from the updated policy) | 4 |
| `reference` | Public/upstream reference listing (`using_reference_price_not_channel` warning; may use unique bare-name fallback on explicit upstream alias) | 5 |
| `unknown` | No usable rate (`is_unknown: true`, `price_unknown` warning); missing rates stay `None`, never `0` | 6 (lowest) |

Key rules:
- An expired real `channel` or `channel_locked` price **never** falls back to a `reference` price. When a newer `channel` version sits in `pending_review` or `quarantined`, resolution adds `newer_channel_price_pending_review` to `warnings`.
- **Strict budget (`budget_mode="strict"`)** accepts only non-stale rates (`is_stale` false, non-null input & output rates) whose `price_origin` is `channel_locked`, `channel`, `policy`, or `policy_mirror` (`has_trusted_strict_price`). `reference` and `unknown` prices are rejected (`no_trusted_price_for_strict_budget` exclusion).
- When all candidates are excluded by strict price checks, `route` keeps `selected_models: []` and `execution_allowed: false` (exit code `2`) but preserves the price-gated models in `proposed_models` and `decision_snapshot.recommended_models` for audit.
- **Approving pending/quarantined prices:** `car pricing approve --model <id> --track channel|reference --version <v>` activates a `pending_review` or `quarantined` version (requires an initialized ledger; exits `2` otherwise or if the version does not exist). It marks the previous active version `superseded`, refreshes `expires_at` only for unlocked entries whose TTL expired, and **retains `anomaly_flags`** on the approved record. It never approves itself automatically; `intelligence status` surfaces `pending_review_price_items` and `quarantined_price_items` so reviewers know what awaits a decision. `--force` on `pricing set` remains the explicit override when writing new rates.
- **Cold-start exploration cap:** bounded cold-start exploration (`cold_start_exploration_max_extra_usd`, default `0.05` USD) only considers candidate pools whose estimated price spread is `<=` this cap, in addition to all eligibility gates (see `routing-strategies.md` / `SKILL.md`).

## 4. Parallel ROI Check

"Can be parallelized" does not mean "should use parallel subagents."

Compare qualitatively:

```text
serial_effort   ≈ sum(subtask_efforts)
parallel_effort ≈ max(subtask_efforts)
                + spawn_overhead
                + context_duplication_overhead
                + integration_overhead
```

Factors to weigh:
- Independence of deliverables and absence of shared-resource conflicts.
- Size of each subtask (tiny independent lookups -> **L1 parallel tool calls**, not L3 subagents).
- Context duplication ratio across agents.
- Interface coupling and merge/integration risk.
- Host concurrency limits and provider rate limits.
- Critical-path latency benefit vs total token spend.

## 5. Default Delegation & Retry Budgets

Use these defaults unless the user or host specifies stricter/looser limits:

| Parameter | Default Limit | Notes |
|---|---:|---|
| Max delegation depth | `1` | Subagents do not spawn further subagents unless explicitly authorized and supported. |
| Max concurrent subagents | `3` | Exceed only when task structure clearly justifies it. |
| Re-delegation per failed subtask | `1` | Diagnose cause first; reuse existing agent if context stays valid. |
| Model escalations per task | `2` | Change one variable at a time where practical. |
| Duplicate execution of same task | Disallowed | Exception: genuinely independent review/verification with a concrete checklist. |

Never exceed explicit user or host cost/token/time budgets. If approaching a limit, stop expanding scope, preserve verified partial results, and report remaining work clearly.
