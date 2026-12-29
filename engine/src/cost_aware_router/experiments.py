"""Offline historical replay, deterministic fault-injection suite, and resumable batch experiments.

Safety & cost boundary:
- Never initiates paid external model API calls automatically.
- Offline replay is 100% local and zero-cost.
- Batch experiment runner persists every item to SQLite for crash-safe resumption,
  enforces an independent experiment budget cap, and delegates execution strictly to
  a caller-supplied local/simulated executor function.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence

from .budget import BudgetError
from .deliberation import (
    lock_initial_proposals,
    validate_phase3_response,
    verify_initial_proposals_lock,
)
from .evolution import gate_policy_promotion
from .ledger import Ledger, compute_experiment_run_status
from .models import EXPERIMENT_GROUPS, TaskSpec
from .policy import build_candidate_policy, load_default_policy
from .routing import compare_shadow_policies, route_task
from .statistics import (
    cvar,
    is_finite_number,
    paired_binary_comparison,
    percentile,
    units_to_usd,
    usd_to_units,
)


class OfflineResultMissing(RuntimeError):
    """Raised when an offline result bundle omits a pending experiment item."""


class ConfirmedNotStartedError(RuntimeError):
    """Raised when an executor guarantees zero spend because execution never started."""


def _task_from_snapshot_or_row(
    row: Dict[str, Any],
    replay_mode: str,
    available_models_override: Optional[List[str]],
) -> tuple:
    meta = _safe_json_dict(row.get("metadata_json"))
    stored_candidates = _safe_json_list(row.get("candidate_models_json"))
    snapshot = meta.get("decision_snapshot") if isinstance(meta.get("decision_snapshot"), dict) else None

    if snapshot and isinstance(snapshot.get("task"), dict):
        td = snapshot["task"]
        task = TaskSpec(
            task_id=str(td.get("task_id") or row["task_id"]),
            task_class=str(td.get("task_class") or row["task_class"]),
            summary=str(td.get("summary") or row.get("summary") or ""),
            risk_level=str(td.get("risk_level") or row.get("risk_level") or "low"),
            reversible=bool(td.get("reversible", row.get("reversible", 1))),
            mode=str(td.get("mode") or row.get("mode") or "auto"),
            material_uncertainty=bool(td.get("material_uncertainty", False)),
            deterministic_check_sufficient=bool(td.get("deterministic_check_sufficient", False)),
            existing_disagreement=bool(td.get("existing_disagreement", False)),
            user_requested_deliberation=bool(td.get("user_requested_deliberation", False)),
            independent_subtasks=int(td.get("independent_subtasks", 1)),
            # Preserve tri-state: a missing key in old snapshots must not re-enable parallel writes.
            non_overlapping_writes=(
                td["non_overlapping_writes"] if isinstance(td.get("non_overlapping_writes"), bool) else None
            ),
            side_effect_level=str(td.get("side_effect_level", "read_only")),
            budget_mode=str(td.get("budget_mode") or row.get("budget_mode") or "controlled"),
            task_budget_usd=td.get("task_budget_usd", row.get("task_budget_usd")),
            max_calls=td.get("max_calls", row.get("max_calls")),
            max_input_tokens_per_call=td.get("max_input_tokens_per_call"),
            max_output_tokens_per_call=td.get("max_output_tokens_per_call"),
            max_reasoning_tokens_per_call=td.get("max_reasoning_tokens_per_call"),
            requires_external_research=bool(td.get("requires_external_research", False)),
            metadata=td.get("metadata") if isinstance(td.get("metadata"), dict) else {},
        )
        snap_models = snapshot.get("available_models")
        models = (
            available_models_override
            if available_models_override is not None
            else ([str(m) for m in snap_models] if isinstance(snap_models, list) else stored_candidates)
        )
        snap_profiles = (
            snapshot.get("capability_profiles")
            if isinstance(snapshot.get("capability_profiles"), dict)
            else {}
        )
        return task, models, snap_profiles, False

    task = TaskSpec(
        task_id=row["task_id"],
        task_class=row["task_class"],
        summary=row.get("summary") or "",
        risk_level=row.get("risk_level") or "low",
        reversible=bool(row.get("reversible", 1)),
        mode=row.get("mode") or "auto",
        material_uncertainty=bool(meta.get("material_uncertainty", False)),
        deterministic_check_sufficient=bool(meta.get("deterministic_check_sufficient", False)),
        existing_disagreement=bool(meta.get("existing_disagreement", False)),
        user_requested_deliberation=bool(meta.get("user_requested_deliberation", False)),
        independent_subtasks=int(meta.get("independent_subtasks", 1)),
        non_overlapping_writes=(
            meta["non_overlapping_writes"] if isinstance(meta.get("non_overlapping_writes"), bool) else None
        ),
        side_effect_level=str(meta.get("side_effect_level", "read_only")),
        budget_mode=row.get("budget_mode") or "controlled",
        task_budget_usd=row.get("task_budget_usd"),
        max_calls=row.get("max_calls"),
        max_input_tokens_per_call=meta.get("max_input_tokens_per_call"),
        max_output_tokens_per_call=meta.get("max_output_tokens_per_call"),
        max_reasoning_tokens_per_call=meta.get("max_reasoning_tokens_per_call"),
        requires_external_research=bool(meta.get("requires_external_research", False)),
        metadata=meta,
    )
    models = available_models_override if available_models_override is not None else stored_candidates
    snap_profiles = {} if replay_mode == "historical_replay" else None
    return task, models, snap_profiles, True


def run_offline_replay(
    ledger: Ledger,
    baseline_policy: Dict[str, Any],
    candidate_policy: Dict[str, Any],
    available_models: Optional[List[str]] = None,
    limit: Optional[int] = 200,
    replay_mode: str = "historical_replay",
) -> Dict[str, Any]:
    """Replay historical ledger tasks offline (zero paid calls) to compare two policies."""
    if replay_mode not in ("historical_replay", "current_policy_replay"):
        raise ValueError(
            f"Invalid replay_mode: {replay_mode!r} (expected 'historical_replay' or 'current_policy_replay')"
        )
    rows = ledger.list_tasks_with_outcomes(limit=limit)
    diffs: List[Dict[str, Any]] = []
    path_shifts: Counter = Counter()
    delib_shifts: Counter = Counter()
    baseline_blocked = 0
    candidate_blocked = 0
    exact_diff_count = 0
    snapshot_count = 0
    legacy_partial_count = 0

    for row in rows:
        task, models, snap_profiles, is_legacy = _task_from_snapshot_or_row(
            row,
            replay_mode=replay_mode,
            available_models_override=available_models,
        )
        if is_legacy:
            legacy_partial_count += 1
        else:
            snapshot_count += 1

        if replay_mode == "historical_replay":
            eff_profiles = snap_profiles if isinstance(snap_profiles, dict) else {}
            eff_ledger: Optional[Ledger] = None
        else:
            eff_profiles = None
            eff_ledger = ledger

        comp = compare_shadow_policies(
            task=task,
            baseline_policy=baseline_policy,
            candidate_policy=candidate_policy,
            available_models=models,
            ledger=eff_ledger,
            capability_profiles=eff_profiles,
        )
        base_d = comp["baseline"]
        cand_d = comp["candidate"]
        if not base_d.get("execution_allowed", True):
            baseline_blocked += 1
        if not cand_d.get("execution_allowed", True):
            candidate_blocked += 1

        if comp["differs"]:
            exact_diff_count += 1
            if base_d["execution_path"] != cand_d["execution_path"]:
                path_shifts[f"{base_d['execution_path']}->{cand_d['execution_path']}"] += 1
            if base_d["deliberation_level"] != cand_d["deliberation_level"]:
                delib_shifts[f"{base_d['deliberation_level']}->{cand_d['deliberation_level']}"] += 1
            if len(diffs) < 25:
                diffs.append(
                    {
                        "task_id": row["task_id"],
                        "task_class": row["task_class"],
                        "diff_summary": comp["diff_summary"],
                        "observed_outcome_status": row.get("outcome_status"),
                        "replay_fidelity": "legacy_partial" if is_legacy else "snapshot",
                    }
                )

    total = len(rows)
    return {
        "baseline_version": str(baseline_policy.get("version", "v1")),
        "candidate_version": str(candidate_policy.get("version", "v2")),
        "replay_mode": replay_mode,
        "tasks_replayed": total,
        "snapshot_count": snapshot_count,
        "legacy_partial_count": legacy_partial_count,
        "decision_diff_count": exact_diff_count,
        "decision_diff_rate": round(exact_diff_count / total, 4) if total else None,
        "baseline_blocked_count": baseline_blocked,
        "candidate_blocked_count": candidate_blocked,
        "path_shifts": dict(path_shifts),
        "deliberation_shifts": dict(delib_shifts),
        "sample_diffs": diffs,
        "paid_calls_made": 0,
        "honest_limitation": (
            "Offline replay measures policy decision shifts at zero cost, but cannot observe "
            "counterfactual outcomes for models that were never executed."
        ),
    }


def run_fault_injection_suite() -> Dict[str, Any]:
    """Run deterministic local fault-injection scenarios in a temporary directory."""
    scenarios: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="car_fault_suite_") as tmp:
        tmp_path = Path(tmp)
        scenarios.append(_fi_concurrent_budget_race(tmp_path / "race.sqlite3"))
        scenarios.append(_fi_reconcile_atomicity_and_ownership(tmp_path / "reconcile.sqlite3"))
        scenarios.append(_fi_strict_preflight_blocks_execution())
        scenarios.append(_fi_gate_blocks_missing_quality_metrics())
        scenarios.append(_fi_under_reservation_blocked(tmp_path / "under_res.sqlite3"))
        scenarios.append(_fi_phase3_sycophancy_and_proposal_lock())

    passed = sum(1 for s in scenarios if s["passed"])
    return {
        "all_passed": passed == len(scenarios),
        "passed_count": passed,
        "total_count": len(scenarios),
        "scenarios": scenarios,
    }


def _fi_concurrent_budget_race(db_path: Path) -> Dict[str, Any]:
    """Two independent connections concurrently try to reserve $0.06 each on a $0.10 strict budget."""
    setup = Ledger(db_path)
    setup.record_task(
        task_id="fi-race",
        task_class="complex_bugfix",
        risk_level="medium",
        reversible=True,
        mode="balanced",
        budget_mode="strict",
        task_budget_usd=0.10,
        max_calls=4,
        policy_version="v1",
        system_mode="assist",
    )
    setup.close()

    barrier = threading.Barrier(2)
    outcomes: List[str] = []
    lock = threading.Lock()

    def worker(res_id: str) -> None:
        conn = Ledger(db_path)
        try:
            barrier.wait(timeout=5.0)
            conn.reserve_budget(res_id, "fi-race", "p/model-a", 0.06)
            with lock:
                outcomes.append("ok")
        except BudgetError:
            with lock:
                outcomes.append("blocked")
        except Exception as exc:
            with lock:
                outcomes.append(f"error:{exc}")
        finally:
            conn.close()

    t1 = threading.Thread(target=worker, args=("res-race-1",))
    t2 = threading.Thread(target=worker, args=("res-race-2",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    verify = Ledger(db_path)
    snap = verify.get_budget_snapshot("fi-race")
    verify.close()

    passed = (
        outcomes.count("ok") == 1
        and outcomes.count("blocked") == 1
        and snap.reserved_cost_usd == 0.06
        and snap.remaining_budget_usd == 0.04
    )
    return {
        "scenario": "concurrent_budget_reservation_race",
        "passed": passed,
        "detail": (
            f"outcomes={sorted(outcomes)}, reserved={snap.reserved_cost_usd}, "
            f"remaining={snap.remaining_budget_usd}"
        ),
    }


def _fi_reconcile_atomicity_and_ownership(db_path: Path) -> Dict[str, Any]:
    """Reconciling a call against another task's reservation must fail and roll back call edits."""
    ledger = Ledger(db_path)
    try:
        for tid in ("fi-t1", "fi-t2"):
            ledger.record_task(
                task_id=tid,
                task_class="standard_bugfix",
                risk_level="low",
                reversible=True,
                mode="balanced",
                budget_mode="strict",
                task_budget_usd=0.50,
                max_calls=4,
                policy_version="v1",
                system_mode="assist",
            )
        ledger.reserve_budget("res-t2", "fi-t2", "p/model-a", 0.05)
        ledger.record_call("call-t1", "fi-t1", "executor", "execution", "p/model-a", "timeout", cost_usd=None)

        raised = False
        try:
            ledger.reconcile_call("call-t1", cost_usd=0.04, status="completed", reservation_id="res-t2")
        except BudgetError:
            raised = True

        calls = ledger.list_calls(task_id="fi-t1")
        rolled_back = len(calls) == 1 and calls[0]["cost_usd"] is None and calls[0]["status"] == "timeout"
        passed = raised and rolled_back
        return {
            "scenario": "reconcile_atomicity_and_ownership",
            "passed": passed,
            "detail": f"raised_budget_error={raised}, call_rolled_back={rolled_back}",
        }
    finally:
        ledger.close()


def _fi_strict_preflight_blocks_execution() -> Dict[str, Any]:
    policy = load_default_policy()
    policy["pricing"] = {
        "version": "fi-v1",
        "models": {"p/m1": {"input_per_1m_usd": 10.0, "output_per_1m_usd": 30.0}},
    }
    task = TaskSpec(
        task_id="fi-strict-block",
        task_class="complex_bugfix",
        risk_level="medium",
        budget_mode="strict",
        task_budget_usd=0.001,
        max_input_tokens_per_call=20000,
        max_output_tokens_per_call=4000,
    )
    dec = route_task(task, policy, available_models=["p/m1"])
    passed = (
        dec.execution_allowed is False
        and dec.execution_path == "blocked"
        and dec.selected_models == []
        and dec.proposed_models == ["p/m1"]
        and dec.requires_authorization is True
    )
    return {
        "scenario": "strict_preflight_blocks_execution",
        "passed": passed,
        "detail": f"path={dec.execution_path}, allowed={dec.execution_allowed}, selected={dec.selected_models}",
    }


def _fi_gate_blocks_missing_quality_metrics() -> Dict[str, Any]:
    base = load_default_policy()
    cand = build_candidate_policy(
        base,
        "v2",
        {"default_max_retries_per_subtask": 2},
        description="fault injection candidate",
    )
    base_ho = {
        "verified_tasks": 20,
        "trusted_verification_only": True,
        "verification_types_included": ["deterministic"],
        "protocol_violation_rate": 0.0,
        "cost_per_successful_task_usd": 0.20,
    }
    cand_ho = {
        "verified_tasks": 20,
        "trusted_verification_only": True,
        "verification_types_included": ["deterministic"],
        "protocol_violation_rate": 0.0,
        "cost_per_successful_task_usd": 0.10,
    }
    approved, reasons = gate_policy_promotion(base, cand, base_ho, cand_ho, min_heldout_samples=10)
    passed = (approved is False) and any("task_success_rate" in r for r in reasons)
    return {
        "scenario": "gate_blocks_missing_quality_metrics",
        "passed": passed,
        "detail": f"approved={approved}, reasons={reasons[:2]}",
    }


def _fi_under_reservation_blocked(db_path: Path) -> Dict[str, Any]:
    ledger = Ledger(db_path)
    try:
        ledger.record_task(
            task_id="fi-under",
            task_class="standard_bugfix",
            risk_level="low",
            reversible=True,
            mode="balanced",
            budget_mode="strict",
            task_budget_usd=1.0,
            max_calls=4,
            policy_version="v1",
            system_mode="assist",
        )
        pricing = {
            "version": "fi-p1",
            "models": {"p/m1": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 15.0}},
        }
        blocked = False
        try:
            ledger.reserve_budget(
                "res-under",
                "fi-under",
                "p/m1",
                reserved_usd=0.0001,
                pricing=pricing,
                max_input_tokens=10000,
                max_output_tokens=2000,
            )
        except BudgetError:
            blocked = True
        return {
            "scenario": "under_reservation_pricing_bypass_blocked",
            "passed": blocked,
            "detail": f"under_reservation_blocked={blocked}",
        }
    finally:
        ledger.close()


def _fi_phase3_sycophancy_and_proposal_lock() -> Dict[str, Any]:
    proposals = [
        {
            "participant_id": "A",
            "recommended_option": "Use WAL + BEGIN IMMEDIATE",
            "minimal_first_step": "Add transaction wrapper",
            "first_step_safe_and_reversible": True,
            "assumptions": ["SQLite local file"],
            "evidence": [{"priority": "P0", "claim": "Race observed", "source": "test", "origin_id": "t1"}],
            "biggest_risk": "Lock contention",
            "falsification_condition": "No race under 2 threads",
        }
    ]
    lock_rec = lock_initial_proposals(proposals)
    tampered = [dict(proposals[0], recommended_option="Changed silently")]
    lock_ok, lock_errs = verify_initial_proposals_lock(lock_rec, tampered)

    p3_report = validate_phase3_response(
        {
            "position_change": "revised",
            "change_basis": "majority_pressure",
            "basis_reference": "",
            "strongest_counterargument": "Majority agreed",
            "rebuttals": [],
            "unresolved_risks": [],
        },
        known_origin_ids={"E1"},
    )
    passed = (not lock_ok) and bool(lock_errs) and (not p3_report.overall_pass)
    return {
        "scenario": "phase3_sycophancy_and_proposal_lock",
        "passed": passed,
        "detail": f"tamper_caught={not lock_ok}, sycophancy_blocked={not p3_report.overall_pass}",
    }


class ExperimentRunner:
    """SQLite-persisted resumable controlled experiment runner (groups A-F)."""

    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger

    def create_run(
        self,
        run_id: str,
        name: str,
        cases: Sequence[Dict[str, Any]],
        groups: Sequence[str] = ("A", "B", "C", "D"),
        budget_usd: Optional[float] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        valid_groups = [g for g in groups if g in EXPERIMENT_GROUPS]
        if not valid_groups:
            raise ValueError(f"groups must contain at least one of {EXPERIMENT_GROUPS}")
        run = self.ledger.create_experiment_run(
            run_id=run_id,
            name=name,
            groups=valid_groups,
            budget_usd=budget_usd,
            config=config,
        )
        for idx, case in enumerate(cases):
            case_id = str(case.get("case_id") or f"case-{idx + 1:03d}")
            for grp in valid_groups:
                self.ledger.upsert_experiment_item(
                    run_id=run_id,
                    case_id=case_id,
                    experiment_group=grp,
                    payload=dict(case),
                    status="pending",
                )
        return run

    def resume_run(
        self,
        run_id: str,
        executor: Callable[[Dict[str, Any], str], Dict[str, Any]],
        max_retries: int = 1,
    ) -> Dict[str, Any]:
        """Execute remaining pending/retryable items with pre-execution atomic budget reservation."""
        run = self.ledger.get_experiment_run(run_id)
        if not run:
            raise KeyError(f"Unknown experiment run_id: {run_id}")

        budget_usd = run.get("budget_usd")
        self.ledger.update_experiment_run(run_id, status="running")
        items = self.ledger.list_experiment_items(run_id)
        budget_exhausted = False
        budget_violation = any(i["status"] == "cost_overrun" for i in items)
        # `budget_blocked` is intentionally excluded: it only means a reservation was denied by
        # concurrent in-flight spend, so the item must be re-evaluated on the next resume.
        terminal_statuses = {
            "completed",
            "cost_unknown",
            "cost_unreconciled",
            "cost_overrun",
            "running",
        }

        for item in ([] if budget_violation else items):
            st = item["status"]
            attempts = int(item["attempts"])
            if st in terminal_statuses:
                continue
            if st == "failed" and attempts > max_retries:
                continue

            payload = item["payload"] if isinstance(item.get("payload"), dict) else {}
            raw_upper = payload.get("max_cost_usd")
            if raw_upper is None and "cost_upper_bound_usd" in payload:
                raw_upper = payload.get("cost_upper_bound_usd")

            if not is_finite_number(raw_upper) or float(raw_upper) < 0.0:
                self.ledger.update_experiment_item(
                    run_id=run_id,
                    case_id=item["case_id"],
                    experiment_group=item["experiment_group"],
                    status="cost_unknown",
                    attempts=attempts,
                    error_message=(
                        f"Missing or invalid item cost upper bound (max_cost_usd={raw_upper!r}); "
                        "refusing to invoke executor without verifiable upper bound."
                    ),
                )
                continue

            upper_units = usd_to_units(float(raw_upper))
            upper_usd = units_to_usd(upper_units)

            claim_outcome, next_attempt, _, _ = self.ledger.try_claim_experiment_item(
                run_id=run_id,
                case_id=item["case_id"],
                experiment_group=item["experiment_group"],
                reserve_usd=upper_usd,
                max_retries=max_retries,
                skip_statuses=tuple(terminal_statuses),
            )
            if claim_outcome == "halted_settlement":
                break
            if claim_outcome == "skip":
                continue
            if claim_outcome == "halted_overrun":
                budget_violation = True
                break
            if claim_outcome == "budget_blocked":
                # Denied reservation for THIS item only; keep scanning so smaller later items can
                # still fit, and let the blocked item be re-evaluated on the next resume.
                budget_exhausted = True
                continue

            exec_payload = {k: v for k, v in payload.items() if k != "_active_reservation"}
            with self.ledger.guard_experiment_settlement(
                run_id, item["case_id"], item["experiment_group"], next_attempt
            ):
                try:
                    res = executor(exec_payload, item["experiment_group"])
                except OfflineResultMissing as exc:
                    self.ledger.settle_experiment_item(
                        run_id=run_id,
                        case_id=item["case_id"],
                        experiment_group=item["experiment_group"],
                        reserved_usd=upper_usd,
                        expected_attempts=next_attempt,
                        new_status="pending",
                        new_attempts=max(0, next_attempt - 1),
                        error_message=str(exc),
                    )
                    continue
                except ConfirmedNotStartedError as exc:
                    self.ledger.settle_experiment_item(
                        run_id=run_id,
                        case_id=item["case_id"],
                        experiment_group=item["experiment_group"],
                        reserved_usd=upper_usd,
                        expected_attempts=next_attempt,
                        new_status="failed",
                        error_message=str(exc),
                    )
                    continue
                except Exception as exc:
                    # Unknown execution errors may have incurred spend; retain reserved upper bound.
                    self.ledger.settle_experiment_item(
                        run_id=run_id,
                        case_id=item["case_id"],
                        experiment_group=item["experiment_group"],
                        reserved_usd=upper_usd,
                        expected_attempts=next_attempt,
                        new_status="cost_unreconciled",
                        error_message=(
                            f"Execution raised {type(exc).__name__}: {exc}; "
                            "retaining reserved upper bound until reconciled."
                        ),
                    )
                    continue

                if not isinstance(res, dict):
                    self.ledger.settle_experiment_item(
                        run_id=run_id,
                        case_id=item["case_id"],
                        experiment_group=item["experiment_group"],
                        reserved_usd=upper_usd,
                        expected_attempts=next_attempt,
                        new_status="cost_unreconciled",
                        error_message=(
                            "Executor returned non-dict result; retaining reserved upper bound until reconciled."
                        ),
                    )
                    continue

                item_cost = res.get("cost_usd")
                if not is_finite_number(item_cost) or float(item_cost) < 0.0:
                    self.ledger.settle_experiment_item(
                        run_id=run_id,
                        case_id=item["case_id"],
                        experiment_group=item["experiment_group"],
                        reserved_usd=upper_usd,
                        expected_attempts=next_attempt,
                        new_status="cost_unreconciled",
                        task_id=res.get("task_id"),
                        actual_cost_usd=None,
                        latency_ms=res.get("latency_ms"),
                        success=res.get("success"),
                        protocol_violation=res.get("protocol_violation", False),
                        error_message=(
                            f"Missing or invalid observed cost_usd ({item_cost!r}); "
                            "retaining reserved upper bound instead of recording 0."
                        ),
                        result=res,
                    )
                    continue

                actual_units = usd_to_units(float(item_cost))
                actual_usd = units_to_usd(actual_units)
                if actual_units > upper_units:
                    self.ledger.settle_experiment_item(
                        run_id=run_id,
                        case_id=item["case_id"],
                        experiment_group=item["experiment_group"],
                        reserved_usd=upper_usd,
                        expected_attempts=next_attempt,
                        new_status="cost_overrun",
                        actual_cost_usd=actual_usd,
                        task_id=res.get("task_id"),
                        latency_ms=res.get("latency_ms"),
                        success=res.get("success"),
                        protocol_violation=True,
                        error_message=(
                            f"Observed cost_usd (${actual_usd:.8f}) exceeded reserved upper bound "
                            f"(${upper_usd:.8f}); overrun booked and run halted."
                        ),
                        result=res,
                    )
                    budget_violation = True
                    break

                self.ledger.settle_experiment_item(
                    run_id=run_id,
                    case_id=item["case_id"],
                    experiment_group=item["experiment_group"],
                    reserved_usd=upper_usd,
                    expected_attempts=next_attempt,
                    new_status="completed",
                    actual_cost_usd=actual_usd,
                    task_id=res.get("task_id"),
                    latency_ms=res.get("latency_ms"),
                    success=res.get("success"),
                    protocol_violation=res.get("protocol_violation", False),
                    error_message=None,
                    result=res,
                )

        return self.ledger.finalize_experiment_run_snapshot(
            run_id,
            self._build_summary_from_snapshot,
            budget_violation=budget_violation,
            budget_exhausted=budget_exhausted,
        )

    def summarize_run(self, run_id: str) -> Dict[str, Any]:
        """Compute per-group metrics and paired comparisons across completed cases."""
        run = self.ledger.get_experiment_run(run_id)
        if not run:
            raise KeyError(f"Unknown experiment run_id: {run_id}")
        items = self.ledger.list_experiment_items(run_id)
        return self._build_summary_from_snapshot(run, items)

    def _build_summary_from_snapshot(
        self,
        run: Dict[str, Any],
        items: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        run_id = str(run["run_id"])

        by_group: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        by_case: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
        for item in items:
            by_group[item["experiment_group"]].append(item)
            if item["status"] == "completed":
                by_case[item["case_id"]][item["experiment_group"]] = item

        group_stats: Dict[str, Dict[str, Any]] = {}
        for grp in run["groups"]:
            g_items = by_group.get(grp, [])
            completed = [i for i in g_items if i["status"] == "completed"]
            failed = [i for i in g_items if i["status"] == "failed"]
            pending = [i for i in g_items if i["status"] == "pending"]
            running = [i for i in g_items if i["status"] == "running"]
            budget_blocked = [i for i in g_items if i["status"] == "budget_blocked"]
            cost_unknown = [i for i in g_items if i["status"] == "cost_unknown"]
            cost_unreconciled = [i for i in g_items if i["status"] == "cost_unreconciled"]
            cost_overrun = [i for i in g_items if i["status"] == "cost_overrun"]
            scored = [i for i in completed if i["success"] is not None]
            successes = sum(1 for i in scored if i["success"] == 1)
            protocol_samples = [i for i in completed if i["protocol_violation"] in (0, 1)]
            violations = sum(1 for i in protocol_samples if i["protocol_violation"] == 1)
            violations_all = sum(1 for i in g_items if i["protocol_violation"] == 1)
            costs = [float(i["cost_usd"]) for i in completed if i["cost_usd"] is not None]
            all_known_costs = [float(i["cost_usd"]) for i in g_items if i["cost_usd"] is not None]
            overrun_costs = [float(i["cost_usd"]) for i in cost_overrun if i["cost_usd"] is not None]
            reserved_unrec_total = 0.0
            for it_u in cost_unreconciled + running:
                pl = it_u.get("payload") if isinstance(it_u.get("payload"), dict) else {}
                active_res = pl.get("_active_reservation")
                ub = active_res.get("reserved_usd") if isinstance(active_res, dict) else None
                if ub is None:
                    ub = pl.get("max_cost_usd")
                if ub is None and "cost_upper_bound_usd" in pl:
                    ub = pl.get("cost_upper_bound_usd")
                if is_finite_number(ub) and float(ub) >= 0.0:
                    reserved_unrec_total += float(ub)
            lats = [float(i["latency_ms"]) for i in completed if i["latency_ms"] is not None]
            known_total = round(sum(all_known_costs), 6) if all_known_costs else None
            group_stats[grp] = {
                "total_items": len(g_items),
                "completed": len(completed),
                "failed": len(failed),
                "pending": len(pending),
                "running": len(running),
                "budget_blocked": len(budget_blocked),
                "cost_unknown": len(cost_unknown),
                "cost_unreconciled": len(cost_unreconciled),
                "cost_overrun": len(cost_overrun),
                "success_rate": round(successes / len(scored), 4) if scored else None,
                "protocol_violation_rate": round(violations / len(protocol_samples), 4) if protocol_samples else None,
                "protocol_violations_all": violations_all,
                "total_cost_usd": round(sum(costs), 6) if costs else None,
                "avg_cost_usd": round(sum(costs) / len(costs), 6) if costs else None,
                "all_known_actual_cost_usd": known_total,
                "overrun_cost_usd": round(sum(overrun_costs), 6) if overrun_costs else 0.0,
                "reserved_unreconciled_usd": round(reserved_unrec_total, 6),
                "cost_per_completed_success_usd": (
                    round(sum(all_known_costs) / successes, 6)
                    if all_known_costs and successes > 0
                    else None
                ),
                "p95_cost_usd": percentile(costs, 95.0),
                "cvar95_cost_usd": cvar(costs, 0.95),
                "p95_latency_ms": percentile(lats, 95.0),
            }

        # Paired comparisons on shared completed cases (e.g., B vs A, C vs B, D vs C)
        paired_comparisons: Dict[str, Any] = {}
        pairs = [("B", "A"), ("C", "B"), ("D", "C"), ("E", "A"), ("F", "A")]
        for hi, lo in pairs:
            if hi in group_stats and lo in group_stats:
                shared = [
                    (grp_map[hi], grp_map[lo])
                    for grp_map in by_case.values()
                    if hi in grp_map and lo in grp_map
                    and grp_map[hi]["success"] is not None
                    and grp_map[lo]["success"] is not None
                ]
                if shared:
                    n = len(shared)
                    hi_rate = sum(1 for a, _ in shared if a["success"] == 1) / n
                    lo_rate = sum(1 for _, b in shared if b["success"] == 1) / n
                    outcome_pairs = [
                        (1 if a["success"] == 1 else 0, 1 if b["success"] == 1 else 0)
                        for a, b in shared
                    ]
                    try:
                        stat = paired_binary_comparison(outcome_pairs, margin=0.02)
                        paired_comparisons[f"{hi}_vs_{lo}"] = {
                            "paired_cases": n,
                            "success_rate_delta": round(hi_rate - lo_rate, 4),
                            f"{hi}_only_wins": stat["cand_only_wins"],
                            f"{lo}_only_wins": stat["base_only_wins"],
                            "statistical_check": stat,
                        }
                    except Exception as exc:
                        paired_comparisons[f"{hi}_vs_{lo}"] = {
                            "paired_cases": n,
                            "success_rate_delta": round(hi_rate - lo_rate, 4),
                            "statistical_error": f"{type(exc).__name__}: {exc}",
                        }

        return {
            "run_id": run_id,
            "name": run["name"],
            "groups": group_stats,
            "paired_comparisons": paired_comparisons,
        }


def _safe_json_dict(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except (ValueError, TypeError):
        return {}


def _safe_json_list(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return [str(x) for x in val] if isinstance(val, list) else []
    except (ValueError, TypeError):
        return []
