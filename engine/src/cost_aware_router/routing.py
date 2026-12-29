"""Deterministic + cautiously adaptive routing for Zed native multi-agent workflows.

Principles:
- Fast Path first: simple, low-risk tasks stay on the current main agent (0 subagents).
- Prefer L1 parallel tools over L3 subagents for independent reads/checks.
- Progressive learning: do NOT jump straight to complex bandits when samples are sparse.
  Under min_samples, keep explicit uncertainty and avoid locking rankings.
- Anti-selection-bias logging: record candidate_models, excluded_models, and
  selection_probabilities on every routing decision for future counterfactual review.
- High-risk protection: never explore unverified models on high-risk tasks.
"""

from __future__ import annotations

import hashlib
import random
from typing import Any, Dict, List, Optional, Tuple

from .budget import evaluate_call_budget
from .capabilities import (
    build_capability_profiles,
    infer_model_family,
    lookup_calibrated_score,
)
from .decision import evaluate_collaboration_voi
from .deliberation import decide_deliberation_level
from .ledger import Ledger
from .models import BudgetSnapshot, RoutingDecision, TaskSpec
from .statistics import percentile


def route_task(
    task: TaskSpec,
    policy: Dict[str, Any],
    available_models: Optional[List[str]] = None,
    ledger: Optional[Ledger] = None,
    rng_seed: Optional[int] = None,
    capability_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
) -> RoutingDecision:
    """Compute a transparent, bounded routing decision and role plan."""
    tunable = policy.get("tunable", {})
    guardrails = policy.get("frozen_guardrails", {})
    pricing = policy.get("pricing", {})
    system_mode = policy.get("system_mode", "observe")
    policy_version = str(policy.get("version", "v1"))

    max_conc = min(
        int(tunable.get("default_max_concurrent_subagents", 3)),
        int(guardrails.get("max_concurrent_subagents_cap", 3)),
    )
    max_calls = task.max_calls if task.max_calls is not None else int(
        tunable.get("default_max_calls_per_task", 8)
    )
    max_calls = min(max_calls, int(guardrails.get("max_calls_cap", 20)))

    warnings: List[str] = []
    max_budget_cap = float(guardrails.get("max_budget_usd_cap", 5.0))
    effective_budget_usd = task.task_budget_usd
    if effective_budget_usd is not None and effective_budget_usd > max_budget_cap:
        warnings.append(
            f"task_budget_usd ({effective_budget_usd}) exceeded frozen max_budget_usd_cap "
            f"({max_budget_cap}); clamped to {max_budget_cap}."
        )
        effective_budget_usd = max_budget_cap

    requires_auth = task.side_effect_level in ("external_write", "destructive")
    if requires_auth:
        warnings.append(
            f"side_effect_level={task.side_effect_level} requires explicit user authorization before execution"
        )

    # Step 1: Fast Path check
    if _is_fast_path(task):
        fast_voi = evaluate_collaboration_voi(
            task,
            profiles={},
            policy=policy,
            candidate_models=list(available_models or []),
            effective_max_calls=max_calls,
        )
        fast_snapshot = {
            "task": task.to_dict(),
            "available_models": list(available_models or []),
            "policy_version": policy_version,
            "capability_profiles": {},
        }
        return RoutingDecision(
            task_id=task.task_id,
            execution_path="L0" if task.task_class == "simple_qa" else "L1",
            deliberation_level="D0",
            roles=[],
            selected_models=[],
            candidate_models=list(available_models or []),
            excluded_models={},
            selection_probabilities={},
            is_exploration=False,
            policy_version=policy_version,
            system_mode=system_mode,
            reason="Fast Path: low-risk, obvious task handled directly by native main agent with 0 subagents.",
            advisory_only=True,
            fast_path=True,
            requires_authorization=requires_auth,
            budget_plan={
                "budget_mode": task.budget_mode,
                "max_calls": max_calls,
                "task_budget_usd": effective_budget_usd,
                "max_delegation_depth": int(guardrails.get("max_delegation_depth", 1)),
                "max_retries_per_subtask": int(tunable.get("default_max_retries_per_subtask", 1)),
                "max_escalations_per_task": int(tunable.get("default_max_escalations_per_task", 2)),
                "host_enforcement": "advisory_for_native_zed_calls",
            },
            warnings=warnings,
            execution_allowed=True,
            proposed_models=[],
            voi_assessment=fast_voi,
            decision_snapshot=fast_snapshot,
        )

    # Step 2: Deliberation level (with fixed D0 rule & frozen guardrails)
    delib = decide_deliberation_level(task, tunable=tunable, frozen_guardrails=guardrails)

    # Step 3: Role selection
    roles: List[str] = []
    if delib.roles:
        roles.extend(delib.roles)
    else:
        role_defaults = tunable.get("role_defaults", {})
        roles.extend(role_defaults.get(task.task_class, []))

    if task.requires_external_research and "researcher" not in roles:
        roles.append("researcher")

    if task.independent_subtasks > 1 and task.non_overlapping_writes and task.task_class == "parallel_modules":
        exec_count = min(task.independent_subtasks, max_conc)
        roles = ["executor"] * exec_count
    elif task.independent_subtasks > 1 and not task.non_overlapping_writes:
        warnings.append(
            "Overlapping write scope detected: parallel executors forbidden; run sequentially on one path."
        )
        roles = [r for r in roles if r != "executor"]
        if task.task_class == "parallel_modules":
            roles = []

    roles = roles[:max_conc]

    # Step 4: Execution path (L0-L4)
    if len(roles) == 0:
        execution_path = "L1"
        reason = delib.reason
    elif len(roles) == 1:
        execution_path = "L2"
        reason = f"Single specialist role ({roles[0]}): {delib.reason}"
    else:
        execution_path = "L3"
        reason = f"Parallel independent roles ({', '.join(roles)}): {delib.reason}"

    # Step 5: Model selection (progressive, cautious, anti-selection-bias)
    candidates = list(available_models or [])
    excluded: Dict[str, str] = {}
    selected: List[str] = []
    probs: Dict[str, float] = {}
    is_exploration = False
    profiles: Dict[str, Dict[str, Any]] = {}

    if roles and candidates:
        if capability_profiles is not None:
            profiles = capability_profiles if system_mode in ("assist", "adaptive") else {}
        else:
            profiles = (
                build_capability_profiles(
                    ledger=ledger,
                    min_samples=int(tunable.get("min_samples_for_model_preference", 20)),
                    half_life_days=float(tunable.get("half_life_days", 30.0)),
                    drift_window_size=int(tunable.get("drift_window_size", 10)),
                    drift_drop_threshold=float(tunable.get("drift_drop_threshold", 0.25)),
                )
                if (ledger is not None and system_mode in ("assist", "adaptive"))
                else {}
            )

        selected, excluded, probs, is_exploration, model_warnings = _select_models_for_roles(
            roles=roles,
            candidates=candidates,
            profiles=profiles,
            task=task,
            policy=policy,
            rng_seed=rng_seed,
        )
        warnings.extend(model_warnings)
    elif roles and not candidates:
        warnings.append(
            "No available_models supplied; call list_agents_and_models in Zed before pinning subagent model IDs."
        )

    voi_assessment = evaluate_collaboration_voi(
        task,
        profiles=profiles,
        policy=policy,
        candidate_models=[c for c in candidates if c not in excluded],
        effective_max_calls=max_calls,
    )

    # Step 6: Budget pre-flight note (honest about Zed native boundary)
    budget_plan: Dict[str, Any] = {
        "budget_mode": task.budget_mode,
        "task_budget_usd": effective_budget_usd,
        "max_calls": max_calls,
        "planned_subagent_calls": len(roles),
        "max_delegation_depth": int(guardrails.get("max_delegation_depth", 1)),
        "max_retries_per_subtask": int(tunable.get("default_max_retries_per_subtask", 1)),
        "max_escalations_per_task": int(tunable.get("default_max_escalations_per_task", 2)),
        "action_convergence_skips_cross_exam": bool(tunable.get("action_convergence_skips_cross_exam", True)),
        "pricing_version": pricing.get("version", "unset"),
        "host_enforcement": "advisory_for_native_zed_calls",
    }
    if task.budget_mode == "strict" and roles:
        if not candidates:
            budget_plan["strict_preflight_allowed"] = False
            budget_plan["strict_preflight_reason"] = (
                "strict mode blocked: roles are required but no available_models were provided"
            )
            budget_plan["strict_preflight_estimated_total_usd"] = None
            budget_plan["strict_preflight_checks"] = []
            warnings.append(
                f"Strict budget preflight blocked: {budget_plan['strict_preflight_reason']}"
            )
        elif len(selected) < len(roles):
            budget_plan["strict_preflight_allowed"] = False
            budget_plan["strict_preflight_reason"] = (
                f"strict mode blocked: selected {len(selected)} model(s) for {len(roles)} required role(s)"
            )
            budget_plan["strict_preflight_estimated_total_usd"] = None
            budget_plan["strict_preflight_checks"] = []
            warnings.append(
                f"Strict budget preflight blocked: {budget_plan['strict_preflight_reason']}"
            )
        else:
            pricing_ver = str(pricing.get("version", "unset"))
            base_snap: Optional[BudgetSnapshot] = None
            if ledger is not None:
                try:
                    existing_snap = ledger.get_budget_snapshot(task.task_id, pricing_version=pricing_ver)
                    base_snap = BudgetSnapshot(
                        task_id=existing_snap.task_id,
                        budget_mode="strict",
                        task_budget_usd=(
                            effective_budget_usd
                            if effective_budget_usd is not None
                            else existing_snap.task_budget_usd
                        ),
                        settled_cost_usd=existing_snap.settled_cost_usd,
                        reserved_cost_usd=existing_snap.reserved_cost_usd,
                        unknown_cost_calls=existing_snap.unknown_cost_calls,
                        calls_used=existing_snap.calls_used,
                        max_calls=max_calls,
                        pricing_version=pricing_ver,
                    )
                except KeyError:
                    base_snap = None
            if base_snap is None:
                base_snap = BudgetSnapshot(
                    task_id=task.task_id,
                    budget_mode="strict",
                    task_budget_usd=effective_budget_usd,
                    settled_cost_usd=0.0,
                    reserved_cost_usd=0.0,
                    unknown_cost_calls=0,
                    calls_used=0,
                    max_calls=max_calls,
                    pricing_version=pricing_ver,
                )

            running_reserved = base_snap.reserved_cost_usd
            running_calls = base_snap.calls_used
            preflight_allowed = True
            preflight_reason = "strict preflight passed for all planned calls"
            preflight_checks: List[Dict[str, Any]] = []
            total_upper_usd = 0.0

            for idx, model_id in enumerate(selected):
                step_snap = BudgetSnapshot(
                    task_id=base_snap.task_id,
                    budget_mode="strict",
                    task_budget_usd=base_snap.task_budget_usd,
                    settled_cost_usd=base_snap.settled_cost_usd,
                    reserved_cost_usd=running_reserved,
                    unknown_cost_calls=base_snap.unknown_cost_calls,
                    calls_used=running_calls,
                    max_calls=base_snap.max_calls,
                    pricing_version=base_snap.pricing_version,
                )
                check = evaluate_call_budget(
                    step_snap,
                    pricing,
                    model_id,
                    max_input_tokens=task.max_input_tokens_per_call,
                    max_output_tokens=task.max_output_tokens_per_call,
                    include_reasoning_tokens=task.max_reasoning_tokens_per_call,
                )
                preflight_checks.append({
                    "role": roles[idx] if idx < len(roles) else "subagent",
                    "model_id": model_id,
                    "allowed": check.allowed,
                    "estimated_upper_bound_usd": check.estimated_upper_bound_usd,
                    "reason": check.reason,
                })
                if not check.allowed or check.estimated_upper_bound_usd is None:
                    preflight_allowed = False
                    preflight_reason = (
                        check.reason
                        if not check.allowed
                        else f"strict mode blocked: missing verifiable cost upper bound for model '{model_id}'"
                    )
                    break
                running_reserved = round(running_reserved + check.estimated_upper_bound_usd, 8)
                total_upper_usd = round(total_upper_usd + check.estimated_upper_bound_usd, 8)
                running_calls += 1

            budget_plan["strict_preflight_allowed"] = preflight_allowed
            budget_plan["strict_preflight_reason"] = preflight_reason
            budget_plan["strict_preflight_estimated_total_usd"] = total_upper_usd if preflight_allowed else None
            budget_plan["strict_preflight_checks"] = preflight_checks
            if not preflight_allowed:
                warnings.append(f"Strict budget preflight blocked: {preflight_reason}")

    execution_allowed = True
    proposed_models: List[str] = list(selected)
    if task.budget_mode == "strict" and budget_plan.get("strict_preflight_allowed") is False:
        execution_allowed = False
        execution_path = "blocked"
        requires_auth = True
        selected = []
        reason = f"Blocked by strict budget preflight: {budget_plan.get('strict_preflight_reason')}"

    if system_mode == "observe":
        warnings.append("system_mode=observe: recommendation logged for observation only.")

    decision_snapshot = {
        "task": task.to_dict(),
        "available_models": list(candidates),
        "policy_version": policy_version,
        "capability_profiles": profiles,
    }

    return RoutingDecision(
        task_id=task.task_id,
        execution_path=execution_path,
        deliberation_level=delib.level,
        roles=roles,
        selected_models=selected,
        candidate_models=candidates,
        excluded_models=excluded,
        selection_probabilities=probs,
        is_exploration=is_exploration,
        policy_version=policy_version,
        system_mode=system_mode,
        reason=reason,
        advisory_only=True,
        fast_path=False,
        requires_authorization=requires_auth,
        budget_plan=budget_plan,
        warnings=warnings,
        execution_allowed=execution_allowed,
        proposed_models=proposed_models,
        voi_assessment=voi_assessment,
        decision_snapshot=decision_snapshot,
    )


def compare_shadow_policies(
    task: TaskSpec,
    baseline_policy: Dict[str, Any],
    candidate_policy: Dict[str, Any],
    available_models: Optional[List[str]] = None,
    ledger: Optional[Ledger] = None,
    rng_seed: Optional[int] = None,
    capability_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run candidate policy in shadow mode without altering active execution."""
    seed = (
        rng_seed
        if rng_seed is not None
        else int(hashlib.sha256(task.task_id.encode("utf-8")).hexdigest()[:8], 16)
    )
    base_dec = route_task(
        task,
        baseline_policy,
        available_models=available_models,
        ledger=ledger,
        rng_seed=seed,
        capability_profiles=capability_profiles,
    )
    cand_dec = route_task(
        task,
        candidate_policy,
        available_models=available_models,
        ledger=ledger,
        rng_seed=seed,
        capability_profiles=capability_profiles,
    )

    diffs: List[str] = []
    if base_dec.execution_path != cand_dec.execution_path:
        diffs.append(f"path: {base_dec.execution_path} -> {cand_dec.execution_path}")
    if base_dec.deliberation_level != cand_dec.deliberation_level:
        diffs.append(f"deliberation: {base_dec.deliberation_level} -> {cand_dec.deliberation_level}")
    if base_dec.roles != cand_dec.roles:
        diffs.append(f"roles: {base_dec.roles} -> {cand_dec.roles}")
    if base_dec.selected_models != cand_dec.selected_models:
        diffs.append(f"models: {base_dec.selected_models} -> {cand_dec.selected_models}")
    if base_dec.execution_allowed != cand_dec.execution_allowed:
        diffs.append(f"execution_allowed: {base_dec.execution_allowed} -> {cand_dec.execution_allowed}")

    return {
        "task_id": task.task_id,
        "baseline_version": base_dec.policy_version,
        "candidate_version": cand_dec.policy_version,
        "differs": len(diffs) > 0,
        "diff_summary": "; ".join(diffs) if diffs else "identical",
        "baseline": base_dec.to_dict(),
        "candidate": cand_dec.to_dict(),
        "note": "Shadow comparison reveals decision differences only; it cannot observe counterfactual outcomes of unexecuted models.",
    }


def _is_fast_path(task: TaskSpec) -> bool:
    return (
        task.task_class in ("simple_qa", "simple_edit")
        and task.risk_level == "low"
        and task.reversible
        and not task.material_uncertainty
        and not task.existing_disagreement
        and not task.user_requested_deliberation
        and not task.requires_external_research
        and task.independent_subtasks <= 1
    )


def _select_models_for_roles(
    roles: List[str],
    candidates: List[str],
    profiles: Dict[str, Dict[str, Any]],
    task: TaskSpec,
    policy: Dict[str, Any],
    rng_seed: Optional[int],
) -> Tuple[List[str], Dict[str, str], Dict[str, float], bool, List[str]]:
    tunable = policy.get("tunable", {})
    guardrails = policy.get("frozen_guardrails", {})
    system_mode = policy.get("system_mode", "observe")
    mode_weights = tunable.get("mode_weights", {}).get(task.mode, {"cost": 0.35, "latency": 0.15, "violation": 0.5})
    exp_rate = float(tunable.get("exploration_rate", 0.05))
    forbid_unverified_high = bool(guardrails.get("forbid_unverified_model_exploration_on_high_risk", True))
    rng = random.Random(rng_seed)

    excluded: Dict[str, str] = {}
    warnings: List[str] = []
    eligible: List[str] = []

    for model_id in candidates:
        prof = profiles.get(model_id)
        if prof and prof.get("drift_detected") and task.risk_level == "high":
            excluded[model_id] = "drift_detected_on_high_risk_task"
            continue
        eligible.append(model_id)

    if not eligible:
        warnings.append("All candidate models were excluded by risk/drift checks; falling back to candidate list with warning.")
        eligible = list(candidates)
        excluded = {}

    # Determine conservative cost imputation for calibrated models missing cost data
    known_costs = [
        float(profiles[m]["avg_cost_usd"])
        for m in eligible
        if profiles.get(m) and profiles[m].get("avg_cost_usd") is not None
    ]
    unknown_cost_fallback = float(
        percentile(known_costs, 50.0)
        if known_costs
        else tunable.get("unknown_cost_penalty_usd", 0.25)
    )
    use_conservative = task.risk_level == "high" or not task.reversible
    primary_role = roles[0] if roles else None
    hysteresis_margin = float(tunable.get("score_hysteresis_margin", 0.02))

    # Score only models that actually have calibrated data; otherwise keep neutral prior.
    # Tuple: (utility, model_id, status, ess, effective_cost)
    scored: List[Tuple[float, str, str, float, float]] = []
    any_calibrated = False
    unknown_cost_models: List[str] = []
    for model_id in eligible:
        prof = profiles.get(model_id)
        if not prof or prof.get("calibration_status") in ("unknown", "insufficient_data"):
            scored.append((0.5, model_id, "uncalibrated", 0.0, unknown_cost_fallback))
            continue
        any_calibrated = True
        success = lookup_calibrated_score(
            prof,
            task_class=task.task_class,
            role=primary_role,
            conservative=use_conservative,
        )
        if success is None:
            success = 0.5
        violation = prof.get("protocol_violation_rate") or 0.0
        raw_cost = prof.get("avg_cost_usd")
        if raw_cost is None:
            cost = unknown_cost_fallback
            unknown_cost_models.append(model_id)
        else:
            cost = float(raw_cost)
        latency_s = (prof.get("avg_latency_ms") or 0.0) / 1000.0
        utility = (
            success
            - mode_weights.get("cost", 0.35) * cost
            - mode_weights.get("violation", 0.5) * violation
            - mode_weights.get("latency", 0.15) * (latency_s / 60.0)
        )
        ess = float(prof.get("effective_sample_size") or prof.get("verified_attribution_samples") or 0.0)
        scored.append((utility, model_id, "calibrated", ess, cost))

    if unknown_cost_models:
        warnings.append(
            f"Unknown average cost for calibrated model(s) {', '.join(unknown_cost_models)}; "
            f"applied conservative fallback cost ${unknown_cost_fallback:.4f} instead of $0.0."
        )

    if not any_calibrated:
        warnings.append(
            "Insufficient verified historical samples; selecting distinct families evenly without inventing rankings."
        )

    scored.sort(key=lambda item: (-item[0], item[1]))

    # Hysteresis / stability tie-break: when adjacent calibrated models are within
    # hysteresis_margin, prefer the one with higher effective_sample_size (and lower cost).
    if hysteresis_margin > 0 and len(scored) > 1:
        for i in range(len(scored) - 1):
            a = scored[i]
            b = scored[i + 1]
            if a[2] == "calibrated" and b[2] == "calibrated" and abs(a[0] - b[0]) <= hysteresis_margin:
                if (b[3] > a[3] and b[4] <= a[4]) or (b[3] >= a[3] * 2.0 and b[4] <= a[4] * 1.1):
                    scored[i], scored[i + 1] = b, a

    # Conservative exploration only in adaptive mode on non-high-risk tasks.
    is_exploration = False
    if (
        system_mode == "adaptive"
        and any_calibrated
        and not (task.risk_level == "high" and forbid_unverified_high)
        and len(eligible) > len(roles)
        and rng.random() < exp_rate
    ):
        is_exploration = True

    selected: List[str] = []
    used_families = set()
    need = len(roles)

    # First pass: pick distinct inferred families to reduce correlated priors.
    pool = list(scored)
    if is_exploration:
        uncalibrated = [item for item in pool if item[2] == "uncalibrated"]
        if uncalibrated:
            pick = rng.choice(uncalibrated)
            selected.append(pick[1])
            used_families.add(infer_model_family(pick[1]))
            pool = [item for item in pool if item[1] != pick[1]]

    for _, model_id, _, _, _ in pool:
        if len(selected) >= need:
            break
        fam = infer_model_family(model_id)
        if fam not in used_families:
            selected.append(model_id)
            used_families.add(fam)

    # Second pass: fill remaining slots if fewer families than roles.
    for _, model_id, _, _, _ in pool:
        if len(selected) >= need:
            break
        if model_id not in selected:
            selected.append(model_id)

    if len(used_families) < len(selected) and len(selected) > 1:
        warnings.append(
            "Fewer distinct inferred model families than requested roles; label deliberation as multi-session where overlapping."
        )

    # Log honest selection probability proxy for future counterfactual auditing.
    probs: Dict[str, float] = {}
    n_elig = len(eligible)
    for m in eligible:
        if not any_calibrated:
            probs[m] = round(1.0 / n_elig, 4)
        elif m in selected:
            probs[m] = round(max(0.05, (1.0 - exp_rate) / max(1, len(selected))), 4)
        else:
            probs[m] = round(exp_rate / max(1, n_elig - len(selected)), 4) if n_elig > len(selected) else 0.0

    return selected, excluded, probs, is_exploration, warnings
