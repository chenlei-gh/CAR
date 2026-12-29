# Multi-Agent Coordination & Conflict Resolution Reference

Use this guide when considering or executing L2 (single subagent), L3 (parallel subagents), or L4 (external agent) workflows.

## 1. Parallel Tool Calls vs Parallel Subagents

- **Use L1 parallel tool calls** when tasks are independent lookups, reads, searches, or deterministic checks.
- **Use L2 single subagent** when one bounded task benefits from a different model, isolated context, or focused specialist scope.
- **Use L3 parallel subagents** only when subtasks are genuinely independent, non-trivial enough to justify orchestration overhead, and have non-overlapping write/resource scopes.
- **Use L4 external agent** only when configured, authorized, and offering a material capability (required tool, modality, or isolated runtime) unavailable natively.

Normally keep L3 to **2–3 concurrent subagents** and delegation depth to **1**.

### Good vs Bad Parallel Splits
- **Good:** independent investigation of separate technical options; separate test design and code review (with read-only scopes); disjoint module edits with fixed contracts.
- **Bad:** asking multiple agents the same broad question; parallel edits to the same file; spawning agents with no merge plan; starting a subtask that depends on another agent's unfinished output.

## 2. Shared-Resource Conflict Detection

Parallel safety depends on **both** file disjointness and implicit shared resources. Do **not** parallelize conflicting operations:

| Agent A | Agent B | Hidden Conflict |
|---|---|---|
| Edit frontend API client | Edit backend API endpoint | Unstable API contract |
| Edit package manifest | Install dependencies | Shared lockfile |
| Edit tests | Run test suite | Shared test DB / fixtures |
| Edit module A | Build project | Shared build output dir |
| Edit source files | Run auto-formatter | Overwritten edits |
| Process workflow A | Append shared log/file | Concurrent write race |

Fix contracts or sequence dependent writes before parallelizing.

## 3. Delegation Checklist (Every Subagent Call)

Include:
1. One precise objective and explicit non-goals/scope boundaries.
2. Relevant context only (prefer the handoff brief in `context-management.md`).
3. Allowed tools and action level (`read_only` vs `reversible_write`).
4. Explicit instruction not to delegate further or touch shared state unless authorized.
5. Required output format with file/line/test/URL citations.
6. Objective acceptance criteria.

The **parent agent** remains responsible for integration, conflict resolution, verification, and the final user response.

## 4. Resolving Multi-Agent Disagreements

When agents disagree, do **not** vote by majority, model price, brand reputation, or self-reported confidence.

### Default Evidence Hierarchy
1. Reproducible execution output in the actual environment.
2. Targeted automated tests.
3. Current repository source code and active configuration.
4. Authoritative documentation matching the exact version in use.
5. Verifiable logical derivation with explicit premises.
6. Unsubstantiated model judgment.

Adapt cautiously when a task has no executable oracle (e.g. architecture trade-offs), making value trade-offs explicit.

### Resolution Procedure
1. Pinpoint the exact factual or design disagreement.
2. Separate verified facts from inferences and guesses.
3. Check whether agents relied on stale or different context slices.
4. Run the **cheapest discriminating verification step** (command, test, targeted read).
5. Only spawn another independent review if verification cannot settle it and fresh context adds real evidence.
6. If uncertainty remains unresolved, report the competing explanations and evidence honestly to the user.

Note: agreement between two models is **not** proof of correctness—especially if both saw the same flawed context.
