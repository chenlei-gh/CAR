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
