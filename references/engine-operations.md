# CAR Local Engine Operations & Reference

On-demand reference for low-frequency `car` CLI maintenance, model intelligence, pricing/benchmark refresh, telemetry reconciliation, funnel diagnostics, and recovery. Keep routine task dispatch on the 3-step hot path in `../SKILL.md`.

## 1. Planning, Funnel & Health Diagnostics

- **`car route`**: Read-only by default (never creates or mutates `ledger.sqlite3`, including with `--explain` or `--compact`).
  - Input JSON accepts optional top-level `sample_kind`, `provenance`, `is_synthetic`, and `host_thread_id` (validated and folded into `metadata`) so it aligns with `car sample record`; unknown/typo fields remain rejected.
  - Pass `--record` to append an immutable snapshot (with `route_snapshot_id` and `recorded_at`) to `tasks.metadata_json.route_snapshots`, update `decision_snapshot` to the latest snapshot, and idempotently create/update `sample_pending:<task_id>` (requires initialized ledger or exits `2`).
  - `--compact` returns top-level `budget_mode`, effective `scheduler_mode` (`shadow` / `active` / `off`), and concise `coordination` (`mode`, `parallel_safe`, `execution_batches`, `batch_of`, `conflicts`, `wait_policy`), plus `route_snapshot_id` / `pending_checkpoint_key` when `--record` is set. Passing `--compact --explain` also includes a concise `explanation` without verbose `options_considered`.
  - Under `budget_mode: "strict"`, if all candidates fail trusted-price checks, `proposed_models` / snapshot `recommended_models` retains the price-gated candidates for audit while `selected_models` stays `[]` and `execution_allowed=false` exits `2`.
  - Never dispatch partial, proposed, shadow, or cascade assignments as a complete panel; refresh live models and reroute on missing seats.
- **`car models --health`**: Run when measured latency/reliability matters for a phase.
- **`car models --rank`**: Inspect configured `model_tiers`, reference prices, `role_denylist`, and `dispatchable` status.
- **`car models --funnel [--models a,b] [--task-class <cls>] [--role <role>]`**:
  - Tracks `candidate_count -> available_count -> excluded_count -> eligible_count -> recommended_count -> called_count -> verified_pass_count`.
  - Excludes synthetic tasks and excludes `orchestrator` from `called_count`; deduplicates `verified_pass_count` by `(task_id, model_id)`.
  - Also includes historical real `calls` from tasks lacking a `decision_snapshot`, reporting `tasks_total`, `tasks_with_snapshot`, and `tasks_without_snapshot`.

## 2. Sample Lifecycle, Deviations & Legacy Fallback

- **Long/interrupted tasks (auto + optional start checkpoint):** `car route --record` automatically creates/updates `sample_pending:<task_id>` (recording `route_snapshot_ids`). Call `car sample begin --input '{"task":{"task_id":"<id>","task_class":"<cls>","sample_kind":"real","host_thread_id":"<optional>"}}'` explicitly when you need to pre-register `expected_attempts` or `autonomy_decision_ids` before work completes; interrupted runs surface in `car sample pending` and `car recover`.
- **Closing a task (`car sample record`):**
  - Detects missing `decision_snapshot`/`route_snapshots`, persists `metadata.bypassed_route` (`true`/`false`), and emits an explicit warning when `bypassed_route=true`.
  - Returns `recommendation_alignment` comparing `recommended_models` with non-`orchestrator` `actual_models`, plus `route_snapshot_count` and `phase_alignments` when multiple snapshots or `route_snapshot_id` links exist.
  - Optional `route_snapshot_id` on each attempt is merged into `tasks.metadata_json.call_route_links` (`{call_id: route_snapshot_id}`) so multi-phase calls link back to their exact routing snapshot.
  - Pass `deviation_reason` on any attempt deliberately dispatched to a model other than the routed recommendation; stored in `tasks.metadata_json.dispatch_deviations`, merged by `call_id`, and preserved across partial `record_task` updates.
  - Mark non-production runs explicitly with `sample_kind: test|benchmark|rehearsal` so they remain excluded from real routing health (`synthetic_excluded`).
  - Set `latency_ms` or `started_at`+`ended_at` **only** with `duration_source` in `end_to_end|host|manual` (reject `is_batch_shared=true`; never estimate from chat text).
  - `attributions` are persisted only when `verification_type` is `deterministic` or `human`, `evidence_ref` is non-empty, `model_id != "unknown"`, and `contribution != "unknown"`.
  - Retry uncertain writes with identical IDs only; require exit `0` and `inserted + skipped + enriched = expected_attempts`.
- **Legacy fallback (`car experience add`):** Requires a fresh 32-char lowercase hex `event_id` per failed attempt and per final outcome (reuse only when retrying the exact same write). Never store raw prompts, code, credentials, or fabricated fees.

## 3. Autonomy Tracking & Ledger Recovery

- **`car autonomy decide --input <json> [--models <ids>]`**: Read-only A0–A4 classifier; does not write an outcome. `A4` or `execution_allowed: false` exits `2`.
- **`car autonomy record --input <json>`**: Persists or updates (upserts by `decision_id`) a privacy-safe autonomy decision outcome (`pass|partial|fail|unverified`). Include `task_id`, resolved `outcome`, and concise `notes` whenever known (avoid orphaned contextless `unverified` entries); record only models actually called, never simulated checks or proposed assignments.
- **`car autonomy stats`**: Aggregates autonomy outcomes, interruption rates, and rework proxies.
- **`car recover`**: Strictly DB-only read-only health check. Reports SQLite integrity, schema/policy consistency, held/orphaned reservations, stale pending samples, unmatched telemetry threads, **`unclosed_autonomy_decisions_count` / `unclosed_autonomy_decisions`** (`outcome='unverified'`), and **`real_tasks_missing_snapshot_count`** (the last two emit actionable recommendations without altering `recovery_required` failure semantics).

## 4. Host Telemetry (Zed)

- **`car telemetry import [--source <path>] [--dry-run]`**:
  - Imports allow-listed, prompt-free metadata (models, deduplicated token usage, `turn_time_ms`, subagent hierarchy) from local Zed `telemetry.log` without fabricating `cost_usd` or per-completion wall-clock latency.
  - `--dry-run` is strictly non-mutating and never creates an uninitialized `ledger.sqlite3`.
  - Both `--dry-run` and real `import` return `telemetry_lag` (`log_total_lines`, `log_events_parsed`, `log_ignored_events`, `log_malformed_lines`, `log_non_allowlisted_delta`, `ledger_total_events`, `log_vs_ledger_lines_delta`, `pending_import_events`), actionable `warnings` (`pending_import_events > 0`, `log_total_lines > 0 and log_events_parsed == 0`, `log_malformed_lines > 0`, `unmatched_threads_count > 0`), and informational `info` (non-actionable `log_vs_ledger_lines_delta` explanation).
- **`car telemetry status`**: Summarizes imported host telemetry coverage.
- **`car telemetry reconcile [--link <thread_id>:<task_id>[:<call_id>]] [--enrich]`**: Detects unmatched host threads (emitting `multi_turn_warnings` when aggregating multi-turn threads into one call) and fills `NULL` call fields only.

## 5. Model Intelligence, Pricing & Benchmarks (Offline-by-Default)

- **Commands:**
  - Registry & mapping: `car intelligence status|discover|candidates|map|refresh`
  - Pricing: `car pricing set|refresh|history|diff|rollback|estimate|approve`
  - Benchmarks: `car benchmarks import|refresh|compare`
  - Profiles & recommendations: `car models profile|recommend`
- **Model identity & isolation:**
  - `candidates` is strictly read-only/advisory; never auto-bind cross-vendor models by bare name. Use explicit human-confirmed `intelligence map` for `upstream_model`/`canonical_alias`.
  - `model_kind` separates `local` models from `reference_only` upstream-only entries (`intelligence map` bindings are never downgraded; `reference_only` entries are excluded from `recommend`).
  - `models recommend` requires `--models` for actionable candidates: without `--models` it returns `requires_live_models: true`, `recommended: null`, `ranked: []` instead of guessing live inventory. Even with `--models`, `requires_live_models` stays `true` (confirm against `list_agents_and_models`).
  - Eligibility checks (`available_models`, `reference_only`, `role_denylist`, health/drift, strict price trust via `has_trusted_strict_price`, explicit `min_score`) run before score ranking. `gate_score` uses `fused_score` and falls back to `local_capability_profile` (`local_calibrated_score` / `gate_score` / `score_basis`) only when `fused_score` is `None`.
- **Dual-track versioned pricing & strict budget trust:**
  - Tracks: `channel` (actual billing) vs `reference` (public list price), with lock/jump/sudden-zero/conflict guards, append-only rollback, long-context tiers, and `unknown != 0`.
  - `route` stays offline and resolves prices by `price_origin`: `channel_locked` > `channel` > `policy_mirror` (unless active policy moved on, else `policy`) > `reference` > `unknown`. Non-policy channel prices (even expired ones, flagged `is_stale`) are never replaced by `reference` prices, and policy mirrors never override a moved-on active policy price.
  - Strict budget accepts only non-stale prices with `price_origin` in `channel_locked|channel|policy|policy_mirror` and non-null input/output rates — **never** `reference` or `unknown`.
  - Non-forced locked conflicts quarantine to `pending_review` / `quarantined` (surfaced in `intelligence status` as `pending_review_price_items` / `quarantined_price_items`). Approve explicitly via `car pricing approve --model <id> --track channel|reference --version <v>` (requires initialized ledger; retains `anomaly_flags`, supersedes prior active version, refreshes TTL only for unlocked expired entries).
- **Online maintenance (explicit opt-in only):**
  - Network fetches require `--online` and HTTPS only; `--dry-run` and read-only commands never mutate the ledger or create a DB file.
  - `car pricing refresh --online --if-stale`: skips network when fresh; same-price expired entries receive an append-only `reverified` version.
  - `car benchmarks refresh --online [--dry-run]`: keyless SWE-bench official leaderboard + LiveBench v1/v2 auto-discovery, deduplicated (`origin_id`) and harness-isolated, smooth Bayesian prior+local fusion, and drift detection. Online benchmarks bind to a local `model_id` **only** on unique high-confidence matches (ambiguous labels skipped even with `--all-models`; numeric build suffixes such as `-1017` vs `-1214` are never stripped).
