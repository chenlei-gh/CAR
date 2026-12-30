"""Controlled offline diagnosis, candidate evolution, gating, and rollback.

Hard boundaries:
- Evolution never runs automatically inline during production tasks.
- Candidates may only modify `tunable` policy fields; any change to `frozen_guardrails`
  or `pricing` is deterministically rejected.
- Promotion requires trusted verification (deterministic or human) on held-out metrics
  showing no regression in task success, negative flip rate, or protocol violations.
"""

from __future__ import annotations

from collections import Counter
import contextlib
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

from .budget import compute_evolution_budget_allowance
from .evaluation import TRUSTED_VERIFICATION_TYPES, compute_metrics
from .ledger import Ledger
from .models import AUTONOMY_MODES, utc_now_iso
from .policy import (
    MODEL_TIER_NAMES,
    PolicyError,
    build_candidate_policy,
    check_candidate_against_baseline,
    load_policy_file,
    restore_policy_file_bytes,
    save_policy_file,
    validate_model_tiers,
    validate_role_denylist,
    validate_policy,
    validate_pricing,
)
from .recovery import TOOL_ENV_FAILURE_ERRORS, classify_error_source
from .statistics import is_finite_number, non_inferiority_proportion_test


def diagnose_ledger(
    ledger: Ledger,
    policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Identify recurring, evidence-backed failure patterns without modifying policy."""
    tasks = ledger.list_tasks_with_outcomes(limit=None)
    calls = ledger.list_calls(limit=None)
    tunable = (policy or {}).get("tunable", {})
    guardrails = (policy or {}).get("frozen_guardrails", {})
    min_evo_samples = int(tunable.get("min_samples_for_evolution", 30))
    evo_ratio = float(tunable.get("evolution_budget_ratio", 0.1))
    max_budget_cap = float(guardrails.get("max_budget_usd_cap", 5.0))

    findings: List[Dict[str, Any]] = []
    unnecessary_delegations = [
        t for t in tasks
        if t.get("task_class") in ("simple_qa", "simple_edit")
        and t.get("execution_path") in ("L2", "L3")
    ]
    if unnecessary_delegations:
        findings.append({
            "kind": "unnecessary_delegation",
            "count": len(unnecessary_delegations),
            "sample_task_ids": [t["task_id"] for t in unnecessary_delegations[:5]],
            "suggested_action": "Tighten Fast Path adherence for simple_qa / simple_edit.",
        })

    negative_flips = [t for t in tasks if t.get("negative_flip") == 1]
    if negative_flips:
        findings.append({
            "kind": "negative_deliberation_flip",
            "count": len(negative_flips),
            "sample_task_ids": [t["task_id"] for t in negative_flips[:5]],
            "suggested_action": (
                "Inspect whether cross-examination overturned verified initial answers; "
                "consider stronger evidence checks or preferring independent panel over debate."
            ),
        })

    violations = [t for t in tasks if t.get("protocol_violation") == 1]
    if violations:
        findings.append({
            "kind": "protocol_violation",
            "count": len(violations),
            "sample_task_ids": [t["task_id"] for t in violations[:5]],
            "suggested_action": "Audit which role/model violated structural or citation rules.",
        })

    error_counts = Counter(c["error_kind"] for c in calls if c.get("error_kind"))
    # Attribute every failure to its source. Model failures are the model's fault;
    # tool/env failures must never be used as evidence to escalate or demote a model.
    failure_source_counts = Counter(classify_error_source(c.get("error_kind")) for c in calls if c.get("error_kind"))
    model_failures = {
        k: v for k, v in error_counts.items() if classify_error_source(k) == "model"
    }
    if model_failures:
        findings.append({
            "kind": "model_failures_present",
            "count": sum(model_failures.values()),
            "breakdown": dict(model_failures),
            "suggested_action": (
                "Review model-attributed failures (invalid/empty output, context overflow); "
                "consider routing or prompt fixes for the affected models."
            ),
        })
    # "Non-model" is the complement of model-attributed failures. Billing-uncertain kinds
    # (e.g. network_timeout) are included here for compatibility with the historical
    # `non_model_failures_present` finding, and additionally counted separately below.
    non_model_failures = {
        k: v for k, v in error_counts.items()
        if k not in model_failures and classify_error_source(k) != "unclassified"
    }
    if non_model_failures:
        findings.append({
            "kind": "non_model_failures_present",
            "count": sum(non_model_failures.values()),
            "breakdown": dict(non_model_failures),
            "suggested_action": (
                "Do not escalate models for infrastructure, tool, schema, permission, or "
                "billing-uncertain errors; reconcile uncertain charges before retrying."
            ),
        })
    tool_env_failures = {
        k: v for k, v in error_counts.items() if classify_error_source(k) == "tool_env"
    }
    billing_uncertain_failures = {
        k: v for k, v in error_counts.items() if classify_error_source(k) == "billing_uncertain"
    }

    rework_tasks = [t for t in tasks if t.get("rework_required") == 1]
    if rework_tasks:
        by_class = Counter(t["task_class"] for t in rework_tasks)
        findings.append({
            "kind": "rework_detected",
            "count": len(rework_tasks),
            "by_task_class": dict(by_class),
            "suggested_action": "Add earlier deterministic verification or independent review for affected task classes.",
        })

    trusted_count = len(
        [t for t in tasks if t.get("verification_type") in TRUSTED_VERIFICATION_TYPES]
    )
    known_cost_vals = [float(c["cost_usd"]) for c in calls if c.get("cost_usd") is not None]
    observed_prod_cost = round(sum(known_cost_vals), 6) if known_cost_vals else None
    evolution_allowance = (
        compute_evolution_budget_allowance(
            observed_prod_cost, evo_ratio, hard_cap_usd=max_budget_cap
        )
        if observed_prod_cost is not None
        else None
    )

    return {
        "analyzed_tasks": len(tasks),
        "analyzed_calls": len(calls),
        "trusted_verified_tasks": trusted_count,
        "min_samples_for_evolution": min_evo_samples,
        "evolution_budget_ratio": evo_ratio,
        "observed_production_cost_usd": observed_prod_cost,
        "evolution_budget_allowance_usd": evolution_allowance,
        "model_failures": {
            "count": sum(model_failures.values()),
            "breakdown": dict(model_failures),
        },
        "tool_env_failures": {
            "count": sum(tool_env_failures.values()),
            "breakdown": dict(tool_env_failures),
        },
        "billing_uncertain_failures": int(sum(billing_uncertain_failures.values())),
        "billing_uncertain_breakdown": dict(billing_uncertain_failures),
        "unclassified_failures": int(failure_source_counts.get("unclassified", 0)),
        "non_model_failures_present": bool(non_model_failures),
        "findings": findings,
        "ready_for_automatic_policy_proposal": trusted_count >= min_evo_samples,
    }


def propose_policy_candidate(
    baseline: Dict[str, Any],
    new_version: str,
    tunable_updates: Dict[str, Any],
    description: str,
    ledger: Optional[Ledger] = None,
    system_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Create and persist a draft candidate policy if it satisfies all frozen guardrails."""
    candidate = build_candidate_policy(
        baseline=baseline,
        new_version=new_version,
        tunable_updates=tunable_updates,
        description=description,
        system_mode=system_mode,
    )
    if ledger is not None:
        ledger.save_policy_version(
            version=new_version,
            parent_version=baseline.get("version"),
            status="draft",
            policy=candidate,
            description=description,
        )
        ledger.log_audit(
            event_type="policy_candidate_proposed",
            severity="info",
            detail=f"Proposed candidate policy {new_version} from {baseline.get('version')}",
            payload={"updates": sorted(tunable_updates.keys())},
        )
    return candidate


def _check_trusted_heldout_provenance(label: str, metrics: Dict[str, Any]) -> List[str]:
    """Ensure held-out metrics come strictly from deterministic/human verification."""
    errors: List[str] = []
    if not isinstance(metrics, dict):
        return [f"{label} held-out metrics must be an object"]

    if metrics.get("trusted_verification_only") is not True:
        errors.append(
            f"{label} held-out metrics must declare trusted_verification_only=true "
            "(computed from deterministic/human verification only)"
        )

    vtypes = metrics.get("verification_types_included")
    if not isinstance(vtypes, list) or len(vtypes) == 0:
        errors.append(
            f"{label} held-out metrics must list non-empty verification_types_included "
            f"(subset of {sorted(TRUSTED_VERIFICATION_TYPES)})"
        )
    else:
        untrusted = [v for v in vtypes if v not in TRUSTED_VERIFICATION_TYPES]
        if untrusted:
            errors.append(
                f"{label} held-out metrics include untrusted verification types: {untrusted}"
            )
    return errors


def _validate_rate(label: str, field_name: str, value: Any, required: bool = True) -> Tuple[Optional[float], Optional[str]]:
    if value is None:
        if required:
            return None, f"{label} held-out metrics missing required field '{field_name}'"
        return None, None
    if not is_finite_number(value):
        return None, f"{label} held-out '{field_name}' must be a finite number (got {value!r})"
    fval = float(value)
    if fval < 0.0 or fval > 1.0:
        return None, f"{label} held-out '{field_name}' out of range [0, 1] (got {fval})"
    return fval, None


def _validate_non_negative_metric(label: str, field_name: str, value: Any) -> Tuple[Optional[float], Optional[str]]:
    if value is None:
        return None, None
    if not is_finite_number(value) or float(value) < 0.0:
        return None, f"{label} held-out '{field_name}' must be a finite non-negative number (got {value!r})"
    return float(value), None


def gate_policy_promotion(
    baseline_policy: Dict[str, Any],
    candidate_policy: Dict[str, Any],
    baseline_heldout: Dict[str, Any],
    candidate_heldout: Dict[str, Any],
    min_heldout_samples: int = 10,
    ledger: Optional[Ledger] = None,
    provenance_mode: str = "declared_external_json",
    min_rate_improvement: float = 0.005,
    min_cost_reduction_ratio: float = 0.02,
    max_unknown_cost_ratio: float = 0.10,
) -> Tuple[bool, List[str]]:
    """Fail-closed promotion gate verifying guardrails, provenance, required quality metrics, and held-out non-regression."""
    ok, reasons = check_candidate_against_baseline(baseline_policy, candidate_policy)
    if not ok:
        _persist_gate_verdict(
            ledger, candidate_policy, False, reasons, baseline_heldout, candidate_heldout,
            provenance_mode=provenance_mode,
        )
        return False, reasons

    require_trusted = bool(
        baseline_policy.get("frozen_guardrails", {}).get(
            "require_deterministic_or_human_verification_for_promotion", True
        )
    )
    if require_trusted:
        reasons.extend(_check_trusted_heldout_provenance("baseline", baseline_heldout))
        reasons.extend(_check_trusted_heldout_provenance("candidate", candidate_heldout))
        if reasons:
            _persist_gate_verdict(
                ledger, candidate_policy, False, reasons, baseline_heldout, candidate_heldout,
                provenance_mode=provenance_mode,
            )
            return False, reasons

    raw_base_n = baseline_heldout.get("verified_tasks")
    raw_cand_n = candidate_heldout.get("verified_tasks")
    if isinstance(raw_base_n, bool) or not isinstance(raw_base_n, int) or raw_base_n < 0:
        reasons.append(f"baseline held-out 'verified_tasks' must be a non-negative integer (got {raw_base_n!r})")
    if isinstance(raw_cand_n, bool) or not isinstance(raw_cand_n, int) or raw_cand_n < 0:
        reasons.append(f"candidate held-out 'verified_tasks' must be a non-negative integer (got {raw_cand_n!r})")
    if reasons:
        _persist_gate_verdict(
            ledger, candidate_policy, False, reasons, baseline_heldout, candidate_heldout,
            provenance_mode=provenance_mode,
        )
        return False, reasons

    base_n = int(raw_base_n)
    cand_n = int(raw_cand_n)
    if base_n < min_heldout_samples or cand_n < min_heldout_samples:
        reasons.append(
            f"insufficient held-out verified samples (baseline={base_n}, candidate={cand_n}, required={min_heldout_samples})"
        )
        _persist_gate_verdict(
            ledger, candidate_policy, False, reasons, baseline_heldout, candidate_heldout,
            provenance_mode=provenance_mode,
        )
        return False, reasons

    # Mandatory fail-closed quality metrics
    base_succ, err = _validate_rate("baseline", "task_success_rate", baseline_heldout.get("task_success_rate"), required=True)
    if err:
        reasons.append(err)
    cand_succ, err = _validate_rate("candidate", "task_success_rate", candidate_heldout.get("task_success_rate"), required=True)
    if err:
        reasons.append(err)

    base_viol, err = _validate_rate("baseline", "protocol_violation_rate", baseline_heldout.get("protocol_violation_rate"), required=True)
    if err:
        reasons.append(err)
    cand_viol, err = _validate_rate("candidate", "protocol_violation_rate", candidate_heldout.get("protocol_violation_rate"), required=True)
    if err:
        reasons.append(err)

    base_neg, err = _validate_rate("baseline", "negative_flip_rate", baseline_heldout.get("negative_flip_rate"), required=False)
    if err:
        reasons.append(err)
    cand_neg, err = _validate_rate("candidate", "negative_flip_rate", candidate_heldout.get("negative_flip_rate"), required=False)
    if err:
        reasons.append(err)
    if base_neg is not None and cand_neg is None:
        reasons.append("candidate held-out missing 'negative_flip_rate' while baseline reported it")

    base_cost, err = _validate_non_negative_metric("baseline", "cost_per_successful_task_usd", baseline_heldout.get("cost_per_successful_task_usd"))
    if err:
        reasons.append(err)
    cand_cost, err = _validate_non_negative_metric("candidate", "cost_per_successful_task_usd", candidate_heldout.get("cost_per_successful_task_usd"))
    if err:
        reasons.append(err)

    cand_unknown_ratio, err = _validate_rate("candidate", "unknown_cost_ratio", candidate_heldout.get("unknown_cost_ratio"), required=False)
    if err:
        reasons.append(err)
    elif cand_unknown_ratio is not None and cand_unknown_ratio > max_unknown_cost_ratio:
        reasons.append(
            f"candidate unknown_cost_ratio ({cand_unknown_ratio:.2%}) exceeds maximum allowed ({max_unknown_cost_ratio:.2%})"
        )

    if reasons:
        _persist_gate_verdict(
            ledger, candidate_policy, False, reasons, baseline_heldout, candidate_heldout,
            provenance_mode=provenance_mode,
        )
        return False, reasons

    assert base_succ is not None and cand_succ is not None
    assert base_viol is not None and cand_viol is not None

    if cand_succ < base_succ:
        reasons.append(f"held-out task_success_rate regressed ({base_succ} -> {cand_succ})")

    if base_neg is not None and cand_neg is not None and cand_neg > base_neg:
        reasons.append(f"held-out negative_flip_rate worsened ({base_neg} -> {cand_neg})")

    if cand_viol > base_viol:
        reasons.append(f"held-out protocol_violation_rate worsened ({base_viol} -> {cand_viol})")

    cost_improved = (
        base_cost is not None
        and cand_cost is not None
        and base_cost > 0
        and ((base_cost - cand_cost) / base_cost) >= min_cost_reduction_ratio
    )
    has_improvement = (
        (cand_succ - base_succ >= min_rate_improvement)
        or (base_neg is not None and cand_neg is not None and (base_neg - cand_neg) >= min_rate_improvement)
        or (base_viol - cand_viol >= min_rate_improvement)
        or cost_improved
    )
    if not reasons and not has_improvement:
        reasons.append(
            "no measurable improvement beyond noise deadband on held-out set across "
            "success rate, negative flips, violations, or cost"
        )

    stat_check = non_inferiority_proportion_test(base_succ, base_n, cand_succ, cand_n, margin=0.02)
    if cost_improved and cand_succ >= base_succ and not stat_check.get("non_inferior", False):
        reasons.append(
            "cost-improvement promotion failed non-inferiority test "
            f"(lower_bound={stat_check.get('lower_bound')}, margin=-0.02, "
            f"base_n={base_n}, cand_n={cand_n})"
        )

    approved = len(reasons) == 0
    _persist_gate_verdict(
        ledger,
        candidate_policy,
        approved,
        reasons,
        baseline_heldout,
        candidate_heldout,
        provenance_mode=provenance_mode,
        statistical_check=stat_check,
    )
    return (approved, reasons)


def gate_policy_from_ledger(
    ledger: Ledger,
    baseline_policy: Dict[str, Any],
    candidate_version: str,
    baseline_group: str,
    candidate_group: str,
    min_heldout_samples: int = 10,
    enforce_policy_version_binding: bool = True,
) -> Tuple[bool, List[str], Dict[str, Any], Dict[str, Any]]:
    """Compute held-out metrics directly from the SQLite ledger and run the promotion gate."""
    cand_entry = ledger.get_policy_version(candidate_version)
    if not cand_entry:
        raise PolicyError(f"Unknown candidate policy version: {candidate_version}")
    base_ho = compute_metrics(ledger, experiment_group=baseline_group)
    cand_ho = compute_metrics(ledger, experiment_group=candidate_group)

    if enforce_policy_version_binding:
        binding_errors: List[str] = []
        expected_base_ver = str(baseline_policy.get("version"))
        base_vers = base_ho.get("policy_versions_included") or []
        cand_vers = cand_ho.get("policy_versions_included") or []
        if base_vers != [expected_base_ver]:
            binding_errors.append(
                f"baseline_group '{baseline_group}' policy versions {base_vers} do not match "
                f"baseline policy version '{expected_base_ver}'"
            )
        if cand_vers != [str(candidate_version)]:
            binding_errors.append(
                f"candidate_group '{candidate_group}' policy versions {cand_vers} do not match "
                f"candidate policy version '{candidate_version}'"
            )
        if binding_errors:
            _persist_gate_verdict(
                ledger,
                cand_entry["policy"],
                False,
                binding_errors,
                base_ho,
                cand_ho,
                provenance_mode="ledger_verified",
            )
            return False, binding_errors, base_ho, cand_ho

    approved, reasons = gate_policy_promotion(
        baseline_policy=baseline_policy,
        candidate_policy=cand_entry["policy"],
        baseline_heldout=base_ho,
        candidate_heldout=cand_ho,
        min_heldout_samples=min_heldout_samples,
        ledger=ledger,
        provenance_mode="ledger_verified",
    )
    return approved, reasons, base_ho, cand_ho


def _persist_gate_verdict(
    ledger: Optional[Ledger],
    candidate_policy: Dict[str, Any],
    approved: bool,
    reasons: List[str],
    baseline_heldout: Dict[str, Any],
    candidate_heldout: Dict[str, Any],
    provenance_mode: str = "declared_external_json",
    statistical_check: Optional[Dict[str, Any]] = None,
) -> None:
    if ledger is None:
        return
    version = str(candidate_policy.get("version"))
    entry = ledger.get_policy_version(version)
    new_status = "validated" if approved else "rejected"
    updated_policy = dict(candidate_policy)
    updated_policy["status"] = new_status
    evaluation_record = {
        "approved": approved,
        "reasons": list(reasons),
        "evaluated_at": utc_now_iso(),
        "provenance_mode": provenance_mode,
        "statistical_check": statistical_check,
        "baseline_heldout": baseline_heldout,
        "candidate_heldout": candidate_heldout,
    }
    ledger.save_policy_version(
        version=version,
        parent_version=updated_policy.get("parent_version"),
        status=new_status,
        policy=updated_policy,
        description=(entry.get("description", "") if entry else updated_policy.get("description", "")),
        evaluation=evaluation_record,
    )
    ledger.log_audit(
        event_type="policy_gate_evaluated",
        severity="info" if approved else "warning",
        detail=f"Promotion gate for policy {version}: {'approved' if approved else 'rejected'}",
        payload={
            "version": version,
            "approved": approved,
            "provenance_mode": provenance_mode,
            "reasons": reasons,
        },
    )


def promote_or_rollback_check(
    baseline_policy: Dict[str, Any],
    recent_violations: int,
    baseline_cost_per_success: Optional[float],
    recent_cost_per_success: Optional[float],
) -> Tuple[bool, Optional[str]]:
    """Return (should_rollback, reason) as an advisory offline rollback check.

    Note: not invoked automatically by ``route_task`` or ``car policy rollback``.
    """
    tunable = baseline_policy.get("tunable", {})
    max_viol = int(tunable.get("rollback_violation_count", 2))
    max_cost_reg = float(tunable.get("rollback_cost_regression_ratio", 0.1))

    if recent_violations >= max_viol:
        return True, f"protocol violations reached rollback threshold ({recent_violations} >= {max_viol})"

    if (
        baseline_cost_per_success is not None
        and recent_cost_per_success is not None
        and baseline_cost_per_success > 0
    ):
        ratio = (recent_cost_per_success - baseline_cost_per_success) / baseline_cost_per_success
        if ratio > max_cost_reg:
            return (
                True,
                f"cost_per_successful_task regressed by {ratio:.1%} (> {max_cost_reg:.1%})",
            )

    return False, None


def activate_policy(
    ledger: Ledger,
    version: str,
    active_path: Path,
    snapshots_dir: Path,
    evaluation: Optional[Dict[str, Any]] = None,
    require_validated: bool = True,
    cooldown_hours: Optional[float] = None,
    force_cooldown_override: bool = False,
) -> Dict[str, Any]:
    """Activate a gated/validated policy version and archive a snapshot for rollback.

    File compensation wraps the *entire* ``ledger.transaction()`` block: the SQLite
    COMMIT runs when the ``with`` exits, so a COMMIT failure must also restore the
    active policy and snapshot files that were written inside the transaction.
    """
    snapshot_path = snapshots_dir / f"policy_{version}.json"
    prev_active_bytes: Optional[bytes] = None
    prev_snapshot_bytes: Optional[bytes] = None
    prev_captured = False
    policy: Dict[str, Any]
    try:
        with ledger.transaction():
            entry = ledger.get_policy_version(version)
            if not entry:
                raise PolicyError(f"Unknown policy version: {version}")

            policy = entry["policy"]
            eff_eval = evaluation or entry.get("evaluation")
            if require_validated:
                if entry.get("status") not in ("validated", "shadow", "active"):
                    raise PolicyError(
                        f"Refusing to activate policy '{version}' with status='{entry.get('status')}'; "
                        "candidate must pass gate_policy_promotion first."
                    )
                if entry.get("status") != "active" and not (
                    isinstance(eff_eval, dict) and eff_eval.get("approved") is True
                ):
                    raise PolicyError(
                        f"Refusing to activate policy '{version}': no passing gate evaluation record found."
                    )

            eff_cooldown = (
                float(cooldown_hours)
                if cooldown_hours is not None
                else float((policy.get("tunable") or {}).get("policy_activation_cooldown_hours", 0.0))
            )
            if eff_cooldown > 0.0 and not force_cooldown_override:
                last_activation = ledger.latest_audit_event("policy_activated")
                if last_activation is not None:
                    last_ts = last_activation.get("created_at")
                    if not last_ts:
                        raise PolicyError(
                            "Policy activation cooldown check failed: latest policy_activated audit event missing created_at timestamp."
                        )
                    try:
                        last_dt = datetime.fromisoformat(str(last_ts).replace("Z", "+00:00"))
                        if last_dt.tzinfo is None:
                            last_dt = last_dt.replace(tzinfo=timezone.utc)
                    except (ValueError, TypeError) as exc:
                        raise PolicyError(
                            f"Policy activation cooldown check failed: invalid policy_activated timestamp {last_ts!r}"
                        ) from exc
                    elapsed_hours = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600.0
                    if elapsed_hours < eff_cooldown:
                        raise PolicyError(
                            f"Policy activation cooldown active: last activation was {elapsed_hours:.2f}h ago "
                            f"(required cooldown={eff_cooldown:.2f}h)."
                        )

            prev_active_version: Optional[str] = None
            if active_path.exists():
                current_active = load_policy_file(active_path)
                prev_active_version = current_active.get("version")
                if prev_active_version != version:
                    ok, reasons = check_candidate_against_baseline(current_active, policy)
                    if not ok:
                        raise PolicyError(
                            f"Refusing to activate policy '{version}': guardrail check against active policy failed: "
                            + "; ".join(reasons)
                        )

            policy["status"] = "active"
            prev_active_bytes = active_path.read_bytes() if active_path.exists() else None
            prev_snapshot_bytes = snapshot_path.read_bytes() if snapshot_path.exists() else None
            prev_captured = True

            save_policy_file(policy, snapshot_path)
            ledger.save_policy_version(
                version=version,
                parent_version=policy.get("parent_version"),
                status="active",
                policy=policy,
                description=entry.get("description", ""),
                evaluation=eff_eval,
            )
            ledger.log_audit(
                event_type="policy_activated",
                severity="info",
                detail=f"Activated policy {version}",
                payload={"version": version, "previous_version": prev_active_version},
            )
            save_policy_file(policy, active_path)
    except BaseException:
        # SQLite has already been rolled back by ledger.transaction(); restore the files
        # to the exact bytes captured before the first write so disk and ledger agree.
        if prev_captured:
            restore_policy_file_bytes(active_path, prev_active_bytes)
            restore_policy_file_bytes(snapshot_path, prev_snapshot_bytes)
        raise
    return policy


def rollback_policy(
    ledger: Ledger,
    target_version: str,
    from_version: str,
    active_path: Path,
    snapshots_dir: Path,
    reason: str,
) -> Dict[str, Any]:
    """Roll active policy back to a previously validated version.

    File compensation wraps the entire ``ledger.transaction()`` block so a SQLite
    COMMIT failure also restores the active policy and snapshot files.
    """
    snapshot_path = snapshots_dir / f"policy_{target_version}.json"
    prev_active_bytes: Optional[bytes] = None
    prev_snapshot_bytes: Optional[bytes] = None
    prev_captured = False
    restored: Dict[str, Any]
    try:
        with ledger.transaction():
            target = ledger.get_policy_version(target_version)
            if not target:
                raise PolicyError(f"Rollback target version not found: {target_version}")
            if target.get("status") in ("draft", "rejected"):
                raise PolicyError(
                    f"Refusing to roll back to unvalidated/rejected policy '{target_version}' (status={target.get('status')})"
                )
            current = ledger.get_policy_version(from_version)
            restored = target["policy"]
            restored["status"] = "active"
            prev_active_bytes = active_path.read_bytes() if active_path.exists() else None
            prev_snapshot_bytes = snapshot_path.read_bytes() if snapshot_path.exists() else None
            prev_captured = True

            save_policy_file(restored, snapshot_path)
            if current:
                current["policy"]["status"] = "rolled_back"
                ledger.save_policy_version(
                    version=from_version,
                    parent_version=current.get("parent_version"),
                    status="rolled_back",
                    policy=current["policy"],
                    description=current.get("description", ""),
                    evaluation=current.get("evaluation"),
                )
            ledger.save_policy_version(
                version=target_version,
                parent_version=restored.get("parent_version"),
                status="active",
                policy=restored,
                description=target.get("description", ""),
                evaluation=target.get("evaluation"),
            )
            ledger.log_audit(
                event_type="policy_rolled_back",
                severity="warning",
                detail=f"Rolled back policy {from_version} -> {target_version}: {reason}",
                payload={"from_version": from_version, "target_version": target_version},
            )
            save_policy_file(restored, active_path)
    except BaseException:
        if prev_captured:
            restore_policy_file_bytes(active_path, prev_active_bytes)
            restore_policy_file_bytes(snapshot_path, prev_snapshot_bytes)
        raise
    return restored


_SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_policy_version_id(version: Any, field_name: str = "version") -> str:
    if not isinstance(version, str) or not version.strip():
        raise PolicyError(f"{field_name} must be a non-empty string")
    cleaned = version.strip()
    if ".." in cleaned or not _SAFE_VERSION_RE.match(cleaned):
        raise PolicyError(
            f"{field_name} '{cleaned}' contains invalid characters; "
            "use alphanumeric characters with '.', '_', or '-' only"
        )
    return cleaned


def _resolve_snapshot_path(snapshots_dir: Path, version: str) -> Path:
    safe_version = _validate_policy_version_id(version, "policy version")
    base = snapshots_dir.resolve()
    candidate = (base / f"policy_{safe_version}.json").resolve()
    if candidate.parent != base:
        raise PolicyError(f"Snapshot path for version '{safe_version}' escapes snapshots directory")
    return candidate


def _load_authoritative_for_operator_update(
    ledger: Ledger,
    new_version: str,
    action_label: str,
) -> tuple[Dict[str, Any], str]:
    """Load and validate the current authoritative policy before an operator update."""
    if ledger.get_policy_version(new_version) is not None:
        raise PolicyError(
            f"Policy version '{new_version}' already exists; choose a new version identifier."
        )
    auth = ledger.get_authoritative_policy()
    if auth is None:
        raise PolicyError(
            f"No authoritative active policy found in ledger; run 'car init' or 'car recover' before {action_label}."
        )
    if auth.get("error") or not isinstance(auth.get("policy"), dict):
        raise PolicyError(
            str(auth.get("error") or "Authoritative policy in ledger is unreadable.")
        )
    current = auth["policy"]
    prev_version = str(current.get("version") or "v1").strip() or "v1"
    if new_version == prev_version:
        raise PolicyError(
            f"new_version '{new_version}' must differ from active version '{prev_version}'."
        )
    return current, prev_version


class _OperatorFileSnapshot(NamedTuple):
    """Bytes captured before an operator policy update touched any file.

    ``prev_captured`` is False until every ``prev_*`` field has been read, so a failure
    before that point never "restores" (i.e. deletes) a file that was never touched.
    """

    prev_active_bytes: Optional[bytes]
    prev_snapshot_bytes: Optional[bytes]
    prev_parent_snapshot_bytes: Optional[bytes]
    parent_snapshot_path: Optional[Path]
    parent_snapshot_written: bool
    prev_captured: bool


_UNCAPTURED_SNAPSHOT = _OperatorFileSnapshot(None, None, None, None, False, False)


def _restore_operator_policy_files(
    active_path: Path,
    snapshot_path: Path,
    snap: _OperatorFileSnapshot,
) -> None:
    """Compensate on-disk files after a failed operator policy update.

    Mirrors the SQLite rollback already performed by ``ledger.transaction()`` so the
    active policy copy and snapshots never disagree with the authoritative ledger.
    """
    if not snap.prev_captured:
        return
    restore_policy_file_bytes(active_path, snap.prev_active_bytes)
    restore_policy_file_bytes(snapshot_path, snap.prev_snapshot_bytes)
    if snap.parent_snapshot_written and snap.parent_snapshot_path is not None:
        restore_policy_file_bytes(snap.parent_snapshot_path, snap.prev_parent_snapshot_bytes)


@contextlib.contextmanager
def _operator_policy_transaction(
    ledger: Ledger,
    active_path: Path,
    snapshot_path: Path,
) -> Iterator[List[_OperatorFileSnapshot]]:
    """``ledger.transaction()`` whose file compensation spans the SQLite COMMIT.

    Yields a one-element list the body fills with the snapshot returned by
    ``_commit_operator_policy_version``. If anything raises — including the COMMIT
    executed when the inner ``with`` exits — the files are restored to that snapshot.
    """
    snap_box: List[_OperatorFileSnapshot] = [_UNCAPTURED_SNAPSHOT]
    try:
        with ledger.transaction():
            yield snap_box
    except BaseException:
        _restore_operator_policy_files(active_path, snapshot_path, snap_box[0])
        raise


def _commit_operator_policy_version(
    ledger: Ledger,
    *,
    current: Dict[str, Any],
    prev_version: str,
    updated: Dict[str, Any],
    new_version: str,
    active_path: Path,
    snapshots_dir: Path,
    snapshot_path: Path,
    audit_event_type: str,
    audit_detail: str,
    audit_payload: Dict[str, Any],
) -> _OperatorFileSnapshot:
    """Persist a validated operator policy update with snapshots, supersede, audit, and rollback.

    Must be called inside the caller's ``ledger.transaction()``. On an internal failure
    the files already written are restored before re-raising. On success the pre-write
    file snapshot is returned so the caller can restore files if the SQLite COMMIT itself
    fails; the caller owns that compensation because the COMMIT runs when its ``with`` exits.
    """
    parent_snapshot_path: Optional[Path] = None
    snap = _UNCAPTURED_SNAPSHOT

    policy_errors = validate_policy(updated)
    if policy_errors:
        raise PolicyError("Updated policy failed validation: " + "; ".join(policy_errors))

    prev_active_bytes: Optional[bytes] = active_path.read_bytes() if active_path.exists() else None
    prev_snapshot_bytes: Optional[bytes] = snapshot_path.read_bytes() if snapshot_path.exists() else None

    try:
        parent_snapshot_path = _resolve_snapshot_path(snapshots_dir, prev_version)
    except PolicyError as exc:
        parent_snapshot_path = None
        ledger.log_audit(
            event_type="policy_parent_snapshot_skipped",
            severity="warning",
            detail=f"Skipped parent snapshot for legacy active version '{prev_version}': {exc}",
            payload={"previous_version": prev_version, "new_version": new_version},
        )

    # The parent snapshot is only ever created, never overwritten; compensation for it
    # is therefore always "remove the file we created" (prev bytes = None).
    snap = _OperatorFileSnapshot(
        prev_active_bytes=prev_active_bytes,
        prev_snapshot_bytes=prev_snapshot_bytes,
        prev_parent_snapshot_bytes=None,
        parent_snapshot_path=parent_snapshot_path,
        parent_snapshot_written=False,
        prev_captured=True,
    )

    try:
        if parent_snapshot_path is not None and not parent_snapshot_path.exists():
            save_policy_file(current, parent_snapshot_path)
            snap = snap._replace(parent_snapshot_written=True)

        # Warn if on-disk active.json drifted from the authoritative ledger version before overwriting.
        if active_path.exists():
            try:
                disk_policy = json.loads(active_path.read_text(encoding="utf-8"))
                disk_version = disk_policy.get("version") if isinstance(disk_policy, dict) else None
            except Exception:
                disk_version = "<unreadable>"
            if disk_version != prev_version:
                ledger.log_audit(
                    event_type="active_policy_drift_overwritten",
                    severity="warning",
                    detail=(
                        f"Overwriting drifted active.json (disk={disk_version!r}, "
                        f"authoritative={prev_version!r}) with new version '{new_version}'."
                    ),
                    payload={
                        "disk_version": str(disk_version),
                        "authoritative_version": prev_version,
                        "new_version": new_version,
                    },
                )

        save_policy_file(updated, snapshot_path)

        prev_row = ledger.get_policy_version(prev_version)
        if prev_row is not None and prev_row.get("status") == "active":
            prev_policy_copy = copy.deepcopy(prev_row["policy"])
            prev_policy_copy["status"] = "superseded"
            ledger.save_policy_version(
                version=prev_version,
                parent_version=prev_row.get("parent_version"),
                status="superseded",
                policy=prev_policy_copy,
                description=prev_row.get("description", ""),
                evaluation=prev_row.get("evaluation"),
            )

        ledger.save_policy_version(
            version=new_version,
            parent_version=prev_version,
            status="active",
            policy=updated,
            description=updated["description"],
        )
        ledger.log_audit(
            event_type=audit_event_type,
            severity="info",
            detail=audit_detail,
            payload=audit_payload,
        )
        save_policy_file(updated, active_path)
    except BaseException:
        _restore_operator_policy_files(active_path, snapshot_path, snap)
        raise
    return snap


def update_policy_pricing(
    ledger: Ledger,
    pricing: Dict[str, Any],
    new_version: str,
    active_path: Path,
    snapshots_dir: Path,
    *,
    description: str = "",
    merge: bool = False,
) -> Dict[str, Any]:
    """Explicit operator-initiated pricing update.

    Creates and activates a new policy version whose ONLY behavioral change relative
    to the current authoritative active policy is the ``pricing`` block.
    ``frozen_guardrails``, ``tunable``, and ``system_mode`` are preserved verbatim.
    Archives a rollback snapshot of the previous active policy if not already present.
    """
    new_version = _validate_policy_version_id(new_version, "new_version")

    if not isinstance(pricing, dict):
        raise PolicyError("pricing payload must be a JSON object")

    snapshot_path = _resolve_snapshot_path(snapshots_dir, new_version)

    with _operator_policy_transaction(ledger, active_path, snapshot_path) as snap_box:
        current, prev_version = _load_authoritative_for_operator_update(
            ledger, new_version, "updating pricing"
        )
        updated = copy.deepcopy(current)
        now = utc_now_iso()
        if merge:
            merged_pricing = copy.deepcopy(current.get("pricing") or {})
            merged_models = dict(merged_pricing.get("models") or {})
            incoming_models = pricing.get("models")
            if not isinstance(incoming_models, dict):
                raise PolicyError("pricing must be an object with a 'models' dict")
            merged_models.update(copy.deepcopy(incoming_models))
            for k, v in pricing.items():
                if k != "models":
                    merged_pricing[k] = copy.deepcopy(v)
            merged_pricing["models"] = merged_models
            new_pricing = merged_pricing
        else:
            new_pricing = copy.deepcopy(pricing)

        if not new_pricing.get("updated_at"):
            new_pricing["updated_at"] = now
        if not new_pricing.get("currency"):
            new_pricing["currency"] = "USD"

        pricing_errors = validate_pricing(new_pricing, require_configured=True)
        if pricing_errors:
            raise PolicyError("Invalid pricing configuration: " + "; ".join(pricing_errors))

        updated["version"] = new_version
        updated["parent_version"] = prev_version
        updated["created_at"] = now
        updated["status"] = "active"
        updated["description"] = (
            description.strip()
            if isinstance(description, str) and description.strip()
            else f"Manual pricing update ({new_pricing.get('version')}) from {prev_version}"
        )
        updated["pricing"] = new_pricing

        snap = _commit_operator_policy_version(
            ledger,
            current=current,
            prev_version=prev_version,
            updated=updated,
            new_version=new_version,
            active_path=active_path,
            snapshots_dir=snapshots_dir,
            snapshot_path=snapshot_path,
            audit_event_type="policy_pricing_updated",
            audit_detail=(
                f"Updated pricing via manual operator command: {prev_version} -> {new_version} "
                f"(pricing_version={new_pricing.get('version')}, models={len(new_pricing['models'])})"
            ),
            audit_payload={
                "version": new_version,
                "previous_version": prev_version,
                "pricing_version": new_pricing.get("version"),
                "model_count": len(new_pricing["models"]),
                "merge": bool(merge),
            },
        )
        snap_box[0] = snap
    return updated


def update_policy_model_tiers(
    ledger: Ledger,
    model_tiers: Dict[str, Any],
    new_version: str,
    active_path: Path,
    snapshots_dir: Path,
    *,
    description: str = "",
) -> Dict[str, Any]:
    """Explicit operator-initiated ``tunable.model_tiers`` update.

    Creates and activates a new policy version whose ONLY change relative to the
    current authoritative active policy is ``tunable.model_tiers``.
    ``frozen_guardrails``, ``pricing``, ``system_mode``, and all other ``tunable``
    keys are preserved verbatim. Archives a rollback snapshot of the previous active
    policy if not already present.
    """
    new_version = _validate_policy_version_id(new_version, "new_version")

    tier_errors = validate_model_tiers(model_tiers)
    if tier_errors:
        raise PolicyError("Invalid model_tiers configuration: " + "; ".join(tier_errors))

    normalized_tiers: Dict[str, List[str]] = {
        tier: [m.strip() for m in model_tiers.get(tier, [])]
        for tier in MODEL_TIER_NAMES
    }
    tier_counts = {tier: len(models) for tier, models in normalized_tiers.items()}
    snapshot_path = _resolve_snapshot_path(snapshots_dir, new_version)

    with _operator_policy_transaction(ledger, active_path, snapshot_path) as snap_box:
        current, prev_version = _load_authoritative_for_operator_update(
            ledger, new_version, "updating model tiers"
        )
        updated = copy.deepcopy(current)
        now = utc_now_iso()
        updated["version"] = new_version
        updated["parent_version"] = prev_version
        updated["created_at"] = now
        updated["status"] = "active"
        updated["description"] = (
            description.strip()
            if isinstance(description, str) and description.strip()
            else f"Manual model_tiers update from {prev_version}"
        )
        updated_tunable = dict(updated.get("tunable") or {})
        updated_tunable["model_tiers"] = normalized_tiers
        updated["tunable"] = updated_tunable

        snap = _commit_operator_policy_version(
            ledger,
            current=current,
            prev_version=prev_version,
            updated=updated,
            new_version=new_version,
            active_path=active_path,
            snapshots_dir=snapshots_dir,
            snapshot_path=snapshot_path,
            audit_event_type="policy_model_tiers_updated",
            audit_detail=(
                f"Updated model_tiers via manual operator command: {prev_version} -> {new_version} "
                f"(flagship={tier_counts['flagship']}, balanced={tier_counts['balanced']}, fast={tier_counts['fast']})"
            ),
            audit_payload={
                "version": new_version,
                "previous_version": prev_version,
                "tier_counts": tier_counts,
            },
        )
        snap_box[0] = snap
    return updated


def update_policy_role_denylist(
    ledger: Ledger,
    role_denylist: Dict[str, Any],
    new_version: str,
    active_path: Path,
    snapshots_dir: Path,
    *,
    description: str = "",
) -> Dict[str, Any]:
    """Explicit operator-initiated ``tunable.role_denylist`` update.

    Creates and activates a new policy version whose ONLY change relative to the
    current authoritative active policy is ``tunable.role_denylist``.
    """
    new_version = _validate_policy_version_id(new_version, "new_version")

    deny_errors = validate_role_denylist(role_denylist)
    if deny_errors:
        raise PolicyError("Invalid role_denylist configuration: " + "; ".join(deny_errors))

    normalized: Dict[str, List[str]] = {}
    for model_id, roles in sorted(role_denylist.items()):
        cleaned = list(dict.fromkeys(roles))
        if cleaned:
            normalized[model_id.strip()] = cleaned
    snapshot_path = _resolve_snapshot_path(snapshots_dir, new_version)

    with _operator_policy_transaction(ledger, active_path, snapshot_path) as snap_box:
        current, prev_version = _load_authoritative_for_operator_update(
            ledger, new_version, "updating role denylist"
        )
        updated = copy.deepcopy(current)
        updated["version"] = new_version
        updated["parent_version"] = prev_version
        updated["created_at"] = utc_now_iso()
        updated["status"] = "active"
        updated["description"] = (
            description.strip()
            if isinstance(description, str) and description.strip()
            else f"Manual role_denylist update from {prev_version}"
        )
        updated_tunable = dict(updated.get("tunable") or {})
        updated_tunable["role_denylist"] = normalized
        updated["tunable"] = updated_tunable

        snap = _commit_operator_policy_version(
            ledger,
            current=current,
            prev_version=prev_version,
            updated=updated,
            new_version=new_version,
            active_path=active_path,
            snapshots_dir=snapshots_dir,
            snapshot_path=snapshot_path,
            audit_event_type="policy_role_denylist_updated",
            audit_detail=(
                f"Updated role_denylist via manual operator command: {prev_version} -> {new_version} "
                f"(models={len(normalized)})"
            ),
            audit_payload={
                "version": new_version,
                "previous_version": prev_version,
                "role_denylist": normalized,
            },
        )
        snap_box[0] = snap
    return updated


def update_policy_autonomy_mode(
    ledger: Ledger,
    autonomy_mode: str,
    new_version: str,
    active_path: Path,
    snapshots_dir: Path,
    *,
    description: str = "",
) -> Dict[str, Any]:
    """Explicit operator-initiated ``tunable.autonomy_mode`` update.

    Creates and activates a new policy version whose ONLY change relative to the
    current authoritative active policy is ``tunable.autonomy_mode``.
    """
    new_version = _validate_policy_version_id(new_version, "new_version")
    if not isinstance(autonomy_mode, str) or autonomy_mode.strip() not in AUTONOMY_MODES:
        raise PolicyError(
            f"Invalid autonomy_mode: {autonomy_mode!r}; allowed: {', '.join(AUTONOMY_MODES)}"
        )
    normalized_mode = autonomy_mode.strip()
    snapshot_path = _resolve_snapshot_path(snapshots_dir, new_version)

    with _operator_policy_transaction(ledger, active_path, snapshot_path) as snap_box:
        current, prev_version = _load_authoritative_for_operator_update(
            ledger, new_version, "updating autonomy mode"
        )
        updated = copy.deepcopy(current)
        updated["version"] = new_version
        updated["parent_version"] = prev_version
        updated["created_at"] = utc_now_iso()
        updated["status"] = "active"
        updated["description"] = (
            description.strip()
            if isinstance(description, str) and description.strip()
            else f"Manual autonomy_mode update ({normalized_mode}) from {prev_version}"
        )
        updated_tunable = dict(updated.get("tunable") or {})
        updated_tunable["autonomy_mode"] = normalized_mode
        updated["tunable"] = updated_tunable

        snap = _commit_operator_policy_version(
            ledger,
            current=current,
            prev_version=prev_version,
            updated=updated,
            new_version=new_version,
            active_path=active_path,
            snapshots_dir=snapshots_dir,
            snapshot_path=snapshot_path,
            audit_event_type="policy_autonomy_updated",
            audit_detail=(
                f"Updated autonomy_mode via manual operator command: {prev_version} -> {new_version} "
                f"(autonomy_mode={normalized_mode})"
            ),
            audit_payload={
                "version": new_version,
                "previous_version": prev_version,
                "autonomy_mode": normalized_mode,
            },
        )
        snap_box[0] = snap
    return updated
