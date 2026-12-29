# Failure Recovery & Escalation Reference

Use this guide when a tool call, test, subagent, or model step fails, times out, or produces unsatisfactory output.

## 1. Diagnose Before Escalating

Do **not** upgrade models to solve non-capability failures. Classify the failure first:

| Failure Class | Preferred First Action | Escalate Model? |
|---|---|---|
| Transient network / rate-limit / timeout | Safe bounded retry (after checking side effects if non-idempotent) | **No** |
| Tool schema / argument error | Inspect exact tool schema and fix parameters | **No** |
| Missing dependency / environment issue | Inspect project environment, versions, and config | **No** |
| Permission / auth / credential denial | Request authorization or report the blocker | **No** |
| Missing or ambiguous requirement | Ask the user a focused question | **No** |
| Missing context / stale file info | Fetch targeted context or refresh stale assumptions | Usually **no** |
| Persistent reasoning / logic / debugging error | Re-frame or switch to a stronger model on that capability | **Yes** |
| Repeated failure to meet objective acceptance criteria | Diagnose root cause; adjust context/decomposition or escalate | **Conditional** |

## 2. One-Variable Escalation Rule

When escalating after a concrete failure signal, change **one variable at a time** where practical:
- context (add missing evidence or prune noise), OR
- tool / domain skill, OR
- decomposition (smaller, clearer subtask), OR
- model capability, OR
- verification method.

This keeps outcomes interpretable and prevents wasted spend on shotgun retries.

Concrete escalation signals: failed test, contradictory evidence, repeated tool/schema errors, missing required information, or unmet acceptance criteria.

## 3. Availability Fallback Ladder

When a selected model or agent is unavailable:

1. Retry only if the failure looks transient and retrying is safe.
2. Select the next suitable **confirmed-available** (`available`) model or path.
3. Reduce context or split the task if the failure is due to limits.
4. Ask the user if no safe, adequate route remains.

Never silently substitute a model when the change materially affects **privacy, data destination, cost, or expected quality**.

## 4. Side-Effect Check Before Retrying Writes

Before retrying a failed or timed-out action classified as `external_write` or `destructive`:

1. Check whether the previous attempt **already succeeded** (query remote state, list created records, inspect git status/log, etc.).
2. Do **not** blindly resubmit non-idempotent requests (creating tasks, sending messages, submitting approvals, deploying, charging APIs) until state is verified.
3. If state cannot be determined, stop and report the ambiguity to the user.

## 5. Partial Completion & Incremental Recovery

Track multi-step work with lightweight states:

`pending` -> `running` -> `completed` -> `verified`  
(or `blocked`, `failed`, `skipped`)

Rules:
- Do **not** re-run already `verified` subtasks when an unrelated subtask fails.
- Check whether the failure invalidates any upstream or downstream artifacts.
- Preserve reusable intermediate findings and artifacts.
- Re-run only the failed subtask and genuinely affected dependents.
- Limit re-delegation to `1` attempt per failed subtask under default budget before escalating or reporting a blocker.

## 6. Verification Proportionality

Define objective acceptance criteria before substantial execution:

- **Low risk:** sanity check the output.
- **Medium risk:** run relevant tests, inspect changed files, verify key claims against sources.
- **High risk:** independent evidence, targeted tests, fresh-context review where warranted, and explicit user authorization for consequential actions.
