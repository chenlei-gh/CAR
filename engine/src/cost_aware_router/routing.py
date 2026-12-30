"""Deterministic + cautiously adaptive routing for Zed native multi-agent workflows.

Principles:
- Fast Path first: simple, low-risk tasks stay on the current main agent (0 subagents).
- Prefer L1 parallel tools over L3 subagents for independent reads/checks.
- Progressive learning: do NOT jump straight to complex bandits when samples are sparse.
  Under min_samples, keep explicit uncertainty and avoid locking rankings.
- Anti-selection-bias logging: record candidate_models, excluded_models, and
  selection_probabilities on every routing decision for future counterfactual review.
- High-risk protection: never explore unverified models on high-risk tasks.
- Proactive parallel phase planning: tasks with >= 2 explicitly conflict-free independent
  work items fan out to parallel workers (write-authorized executors, or read-only
  researchers) without displacing deliberation/verification roles or concurrency caps.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import random
from typing import Any, Dict, List, Optional, Tuple

from .autonomy import decide_autonomy_for_task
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
from .policy import build_role_denylist
from .statistics import percentile
from .scheduler import (
    _estimate_pricing_prior_usd,
    _resolve_cost,
    _resolve_latency,
    _stable_hash,
    evaluate_candidate_qualification,
    plan_assignment,
)


def route_task(
    task: TaskSpec,
    policy: Dict[str, Any],
    available_models: Optional[List[str]] = None,
    ledger: Optional[Ledger] = None,
    rng_seed: Optional[int] = None,
    capability_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    include_scheduler: Optional[bool] = None,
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
            "autonomy": decide_autonomy_for_task(
                task, tunable, deliberation_level="D0", frozen_guardrails=guardrails
            ).to_dict(),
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

    # Explicit overlap declaration: strip executors (never non-executor / required roles).
    if task.independent_subtasks > 1 and task.non_overlapping_writes is False and "executor" in roles:
        warnings.append(
            "Overlapping write scope detected: parallel executors forbidden; run sequentially on one path."
        )
        roles = [r for r in roles if r != "executor"]

    # Step 3b: Proactive parallel phase planning (independent work items >= 2).
    # Never drops deliberation/verification roles, never exceeds max_conc or adds
    # calls beyond max_calls.
    roles, phase_plan, phase_warnings = plan_parallel_phase(
        task=task,
        base_roles=roles,
        max_concurrent=max_conc,
        tunable=tunable,
        max_calls=max_calls,
    )
    warnings.extend(phase_warnings)

    # Step 3c: Write-role safety gate on EVERY non-fast path (static role_defaults,
    # switch off, expansion): executors require a write-authorized task, and more
    # than one executor (parallel writing) requires an explicit non_overlapping_writes=True.
    roles, gate_info, gate_warnings = enforce_write_role_safety(task, roles)
    phase_plan["write_role_gate"] = gate_info
    warnings.extend(gate_warnings)

    if len(roles) > max_calls:
        warnings.append(
            f"Planned {len(roles)} subagent calls exceed max_calls={max_calls}; required roles are not cut "
            "and added parallel calls are capped, so this overflow comes from the baseline plan - "
            "strict preflight or budget reservation will block the excess calls."
        )

    # Step 3d: Lay the roles out as ordered phases (support -> parallel work ->
    # independent verification). A phase holding more roles than max_conc is split
    # into sequential chunks, so no required role is ever dropped by the concurrency
    # cap; the flattened phase order is the single source of truth for `roles`.
    roles, phases = build_phases(roles, max_conc, worker_role=phase_plan.get("worker_role"))
    finalize_phase_plan(phase_plan, roles, phases, phase_plan.get("worker_role"))

    # Step 4: Execution path (L0-L4)
    if len(roles) == 0:
        execution_path = "L1"
        reason = delib.reason
    elif len(roles) == 1:
        execution_path = "L2"
        reason = f"Single specialist role ({roles[0]}): {delib.reason}"
    else:
        execution_path = "L3"
        mode = "Parallel" if any(p["parallel"] for p in phases) else "Sequential"
        reason = f"{mode} role plan ({', '.join(roles)}): {delib.reason}"

    # Step 5: Model selection (progressive, cautious, anti-selection-bias)
    candidates = list(available_models or [])
    excluded: Dict[str, str] = {}
    selected: List[str] = []
    slot_models: List[Optional[str]] = [None] * len(roles)
    probs: Dict[str, float] = {}
    is_exploration = False
    profiles: Dict[str, Dict[str, Any]] = {}

    scheduler_mode = tunable.get("scheduler_mode", "shadow")
    use_profiles = system_mode in ("assist", "adaptive")
    active = scheduler_mode == "active" and use_profiles
    run_scheduler = scheduler_mode != "off" and (active or include_scheduler is not False)
    scheduler_blocked = False
    observed = {}
    if roles and candidates:
        if capability_profiles is not None:
            observed = capability_profiles
        elif ledger is not None and (use_profiles or run_scheduler):
            observed = build_capability_profiles(
                ledger=ledger,
                min_samples=int(tunable.get("min_samples_for_model_preference", 20)),
                half_life_days=float(tunable.get("half_life_days", 30.0)),
                drift_window_size=int(tunable.get("drift_window_size", 10)),
                drift_drop_threshold=float(tunable.get("drift_drop_threshold", 0.25)),
                include_observations=run_scheduler,
            )
        if use_profiles:
            profiles = observed

        selected, slot_models, excluded, probs, is_exploration, model_warnings = _select_models_with_slots(
            roles=roles,
            candidates=candidates,
            profiles=profiles,
            task=task,
            policy=policy,
            rng_seed=rng_seed,
            deliberation_level=delib.level,
        )
        if run_scheduler:
            groups = []
            offset = 0
            for phase in phases:
                end = offset + phase["count"]
                if phase["parallel"]:
                    groups.append(list(range(offset, end)))
                offset = end
            planned_task = replace(task, metadata={"parallel_groups": groups})
            plan = plan_assignment(roles, candidates, observed, planned_task, policy, rng_seed)
            proposed = plan["selected_models"]
            plan.update(mode="active" if active else "shadow", advisory_only=True,
                        baseline_models=selected, changed=proposed != selected)
            phase_plan["scheduler"] = plan
            if active:
                scheduler_blocked = len(proposed) != len(roles) or not all(proposed)
                selected = [] if scheduler_blocked else list(proposed)
                slot_models = list(proposed) if len(proposed) == len(roles) else [None] * len(roles)
                excluded = plan["excluded"]
                is_exploration = plan["is_exploration"]
                probs = {}  # Joint assignment has no measured marginal propensities.
                model_warnings = plan["warnings"]
        warnings.extend(model_warnings)
    elif roles and not candidates:
        scheduler_blocked = active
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
        "sequential_phases": len(phases),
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
        slot_models = [None] * len(roles)
        reason = f"Blocked by strict budget preflight: {budget_plan.get('strict_preflight_reason')}"

    if (scheduler_blocked or (roles and candidates and not selected)) and execution_allowed:
        execution_allowed = False
        execution_path = "blocked"
        reason = "No complete eligible assignment; do not dispatch a partial plan."
    if roles and selected and any(m is None for m in slot_models):
        missing_roles = [r for r, m in zip(roles, slot_models) if m is None]
        warnings.append(
            f"Incomplete role assignment: unassigned role slot(s) {', '.join(missing_roles)}; "
            "do not zip roles with selected_models positionally."
        )
    if system_mode == "observe":
        warnings.append("system_mode=observe: recommendation logged for observation only.")

    decision_snapshot = {
        "task": task.to_dict(),
        "available_models": list(candidates),
        "policy_version": policy_version,
        "capability_profiles": observed if run_scheduler else profiles,
        "role_assignments": [[r, m] for r, m in zip(roles, slot_models)],
        "autonomy": decide_autonomy_for_task(
            task,
            tunable,
            deliberation_level=delib.level,
            deliberation_roles=list(delib.roles),
            frozen_guardrails=guardrails,
        ).to_dict(),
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
        phase_plan=phase_plan,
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


# Task classes whose independent work items may be fanned out to parallel executors.
PARALLEL_EXECUTOR_CLASSES = ("refactor_large", "complex_bugfix", "parallel_modules")
# Task class whose independent work items are split across read-only researchers.
PARALLEL_RESEARCHER_CLASS = "research"
# Roles that constitute the independent verification phase; never displaced by workers.
VERIFICATION_ROLES = ("reviewer", "critic", "verifier")
# The only write role; assigning it anywhere requires a write-authorized task.
WRITE_ROLE = "executor"
# Write levels that count as "write authorized" for assigning executors.
# external_write / destructive still require explicit user authorization the router
# cannot confirm at planning time, so they fail closed (no write executors).
PARALLEL_WRITE_LEVELS = ("reversible_write",)


def _write_authorized(task: TaskSpec) -> bool:
    return task.side_effect_level in PARALLEL_WRITE_LEVELS and task.reversible


def enforce_write_role_safety(
    task: TaskSpec,
    roles: List[str],
) -> Tuple[List[str], Dict[str, Any], List[str]]:
    """Apply the write-role gate on every non-fast routing path.

    - Any ``executor`` requires a write-authorized task; otherwise all executors are
      removed (read-only / unauthorized tasks never get write executors, not even
      from static ``role_defaults`` or when planning is switched off).
    - More than one ``executor`` is parallel writing and requires an explicit
      ``non_overlapping_writes=True``; otherwise the executors are collapsed to one
      (sequential write).
    - Non-executor roles (reviewer / critic / verifier / researcher) are never touched.
    """
    warnings: List[str] = []
    before = sum(1 for r in roles if r == WRITE_ROLE)
    info: Dict[str, Any] = {
        "write_authorized": _write_authorized(task),
        "non_overlapping_writes_confirmed": task.non_overlapping_writes is True,
        "executors_before": before,
        "executors_after": before,
        "action": "none",
    }
    if before == 0:
        return list(roles), info, warnings

    if not info["write_authorized"]:
        roles = [r for r in roles if r != WRITE_ROLE]
        info["action"] = "removed_all_executors"
        warnings.append(
            f"Removed {before} executor role(s): side_effect_level='{task.side_effect_level}' with "
            f"reversible={task.reversible} is not write-authorized; read-only/unauthorized tasks never "
            "get write executors (requires side_effect_level='reversible_write' and reversible=true)."
        )
    elif before > 1 and not info["non_overlapping_writes_confirmed"]:
        kept_one = False
        trimmed: List[str] = []
        for r in roles:
            if r == WRITE_ROLE:
                if kept_one:
                    continue
                kept_one = True
            trimmed.append(r)
        roles = trimmed
        info["action"] = "collapsed_to_single_executor"
        warnings.append(
            f"Parallel write execution requires explicit non_overlapping_writes=true "
            f"(got {task.non_overlapping_writes!r}); collapsed {before} executors to 1 sequential executor."
        )

    info["executors_after"] = sum(1 for r in roles if r == WRITE_ROLE)
    return roles, info, warnings


def _phase_category(role: str, worker_role: Optional[str]) -> str:
    """Map a role to its phase bucket: support, work, verification or other."""
    if worker_role is not None and role == worker_role:
        return "work"
    if role in VERIFICATION_ROLES:
        return "verification"
    if role == "researcher":
        return "support"
    return "other"


def build_phases(roles: List[str], max_conc: int, worker_role: Optional[str] = None) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Lay roles out as ordered phases and return ``(flattened_roles, phases)``.

    Roles keep their relative order inside one bucket; buckets run support -> other
    -> work -> verification so the independent verification phase stays last and
    required research (support) precedes the work it informs. Only the ``work``
    bucket (the proactive parallel workers) runs in parallel; every other bucket is
    sequential. A bucket with more roles than ``max_conc`` is split into sequential
    chunks of at most ``max_conc`` roles, so a low concurrency cap slows the plan
    down instead of silently dropping a required deliberation role.
    """
    order = ("support", "other", "work", "verification")
    buckets: Dict[str, List[str]] = {k: [] for k in order}
    for role in roles:
        buckets[_phase_category(role, worker_role)].append(role)

    names = {
        "support": "support",
        "other": "support",
        "work": "parallel_work",
        "verification": "independent_verification",
    }
    phases: List[Dict[str, Any]] = []
    flat: List[str] = []
    for key in order:
        bucket = buckets[key]
        if not bucket:
            continue
        parallel = key == "work"
        for start in range(0, len(bucket), max(1, max_conc)):
            chunk = bucket[start:start + max(1, max_conc)]
            phases.append({
                "phase": names[key],
                "roles": list(chunk),
                "count": len(chunk),
                "parallel": parallel and len(chunk) > 1,
                "read_only": all(r != WRITE_ROLE for r in chunk),
            })
            flat.extend(chunk)
    return flat, phases


def finalize_phase_plan(
    plan: Dict[str, Any],
    roles: List[str],
    phases: List[Dict[str, Any]],
    worker_role: Optional[str],
) -> None:
    """Derive the final plan metadata from the roles that survived every gate.

    Called after the write-role gate and phase layout, so ``parallel`` /
    ``worker_count`` / ``planned_role_count`` / ``added_calls`` always describe
    the plan that is actually returned. ``status`` keeps the planner's verdict
    (``withheld`` / ``off`` / ``not_applicable``) but never claims ``expanded``
    unless the final plan really runs >= 2 workers in parallel.
    """
    baseline_role_count = int(plan.get("baseline_role_count", 0))
    worker_count = sum(1 for r in roles if r == worker_role) if worker_role else 0
    parallel = any(p["parallel"] for p in phases)
    plan["phases"] = phases
    plan["worker_count"] = worker_count
    plan["planned_role_count"] = len(roles)
    plan["added_calls"] = max(0, len(roles) - baseline_role_count)
    plan["parallel"] = parallel
    if plan.get("status") in ("withheld", "off", "not_applicable"):
        plan["expanded"] = False
        return
    plan["status"] = "expanded" if parallel else "sequential"
    plan["expanded"] = int(plan.get("added_calls", 0)) > 0 and parallel


def plan_parallel_phase(
    task: TaskSpec,
    base_roles: List[str],
    max_concurrent: int,
    tunable: Optional[Dict[str, Any]] = None,
    max_calls: Optional[int] = None,
) -> Tuple[List[str], Dict[str, Any], List[str]]:
    """Plan proactive parallel worker phases for tasks with >= 2 independent work items.

    Hard gates (code-level, not tunable):
    - requires ``independent_subtasks >= 2``;
    - executor expansion (``PARALLEL_EXECUTOR_CLASSES``) requires an explicit
      ``non_overlapping_writes=True`` AND a write-authorized task
      (``side_effect_level='reversible_write'`` and ``reversible``);
    - ``research`` is split into read-only ``researcher`` roles only (never executors) and
      needs no write declaration at all;
    - workers form their own phase, so they never displace deliberation/verification
      roles (reviewer/critic/verifier) or a required researcher; concurrency is
      respected per phase by ``build_phases``;
    - newly added calls never push the plan beyond ``max_calls``; required roles are
      never cut to make room (the baseline plan is returned unchanged instead).

    Returns ``(roles, phase_plan, warnings)``. ``phase_plan['status']`` is one of
    ``expanded`` | ``sequential`` | ``withheld`` | ``off`` | ``not_applicable``.
    """
    cfg = tunable or {}
    enabled = bool(cfg.get("parallel_phase_planning_enabled", True))
    max_workers_cap = int(cfg.get("max_parallel_workers_per_task", max_concurrent))

    plan: Dict[str, Any] = {
        "enabled": enabled,
        "status": "not_applicable",
        "expanded": False,
        "parallel": False,
        "strategy": None,
        "independent_subtasks": int(task.independent_subtasks),
        "non_overlapping_writes": task.non_overlapping_writes,
        "non_overlapping_writes_confirmed": task.non_overlapping_writes is True,
        "write_authorized": _write_authorized(task),
        "worker_role": None,
        "worker_count": 0,
        "baseline_worker_count": 0,
        "baseline_role_count": len(base_roles),
        "planned_role_count": len(base_roles),
        "added_calls": 0,
        "max_calls": max_calls,
        "limited_by": None,
        "phases": [],
        "withheld_reason": None,
    }
    warnings: List[str] = []

    if task.independent_subtasks < 2:
        plan["withheld_reason"] = "independent_subtasks < 2"
        return list(base_roles), plan, warnings

    if task.task_class in PARALLEL_EXECUTOR_CLASSES:
        strategy = "parallel_executors"
        worker_role = WRITE_ROLE
    elif task.task_class == PARALLEL_RESEARCHER_CLASS:
        strategy = "parallel_researchers"
        worker_role = "researcher"
    else:
        plan["withheld_reason"] = (
            f"task_class '{task.task_class}' is not eligible for proactive parallel expansion"
        )
        return list(base_roles), plan, warnings

    if not enabled:
        plan["status"] = "off"
        plan["strategy"] = strategy
        plan["withheld_reason"] = "parallel_phase_planning_enabled is false"
        warnings.append(
            "Proactive parallel phase planning disabled by policy "
            "(tunable.parallel_phase_planning_enabled=false); keeping baseline roles."
        )
        return list(base_roles), plan, warnings

    if worker_role == WRITE_ROLE:
        if not _write_authorized(task):
            plan["status"] = "withheld"
            plan["strategy"] = strategy
            plan["withheld_reason"] = (
                f"side_effect_level='{task.side_effect_level}' (reversible={task.reversible}) is not "
                "write-authorized; executor expansion requires side_effect_level='reversible_write'"
            )
            warnings.append(
                "Parallel executor expansion withheld: task declares >= 2 independent work items but is not "
                "write-authorized (requires side_effect_level='reversible_write' and reversible=true)."
            )
            return list(base_roles), plan, warnings
        if task.non_overlapping_writes is not True:
            plan["status"] = "withheld"
            plan["strategy"] = strategy
            plan["withheld_reason"] = (
                "non_overlapping_writes is not explicitly true; parallel write expansion requires "
                "an explicit non_overlapping_writes=true confirmation"
                + (" (overlap declared)" if task.non_overlapping_writes is False else " (undeclared)")
            )
            if task.non_overlapping_writes is not False:
                warnings.append(
                    "Parallel executor expansion withheld: non_overlapping_writes was not explicitly confirmed "
                    "(pass non_overlapping_writes=true to enable parallel write expansion)."
                )
            return list(base_roles), plan, warnings

    baseline_worker_count = sum(1 for r in base_roles if r == worker_role)
    # Added calls (worker_count - baseline_worker_count) must keep the plan within max_calls;
    # required roles are never cut, so the floor is the baseline worker count itself.
    call_room = None if max_calls is None else int(max_calls) - len(base_roles)
    allowed_workers = (
        max(int(task.independent_subtasks), baseline_worker_count)
        if call_room is None
        else baseline_worker_count + max(0, call_room)
    )
    requested = min(int(task.independent_subtasks), max_workers_cap)
    # The worker phase runs in parallel, so it alone must fit inside max_concurrent.
    # (Non-worker roles never compete for these slots: they get their own phases.)
    worker_phase_room = max(1, max_concurrent)

    plan["strategy"] = strategy
    plan["worker_role"] = worker_role
    plan["baseline_worker_count"] = baseline_worker_count

    worker_count = min(requested, allowed_workers, max(worker_phase_room, baseline_worker_count))
    if worker_count < baseline_worker_count:
        # Baseline already exceeds a cap (max_calls); keep it intact, never cut.
        worker_count = baseline_worker_count

    bounds = []
    if worker_count < int(task.independent_subtasks):
        if worker_count == max_workers_cap:
            bounds.append("max_parallel_workers_per_task")
        if worker_count == worker_phase_room:
            bounds.append("max_concurrent_subagents")
        if worker_count == allowed_workers and max_calls is not None:
            bounds.append("max_calls")
    plan["limited_by"] = "+".join(bounds) if bounds else None

    if worker_count < 2:
        # Nothing can be added without cutting required roles or exceeding a cap:
        # a cap-bound single worker is withheld; a single independent item is simply sequential.
        capped = worker_count < requested
        plan["status"] = "withheld" if capped else "sequential"
        plan["worker_count"] = worker_count
        plan["withheld_reason"] = (
            f"no room to add parallel {worker_role} calls within max_calls={max_calls}; "
            f"baseline roles ({len(base_roles)}) are kept intact and required roles are never cut"
            if capped and worker_count == allowed_workers
            else (f"no room to add parallel {worker_role} calls within max_concurrent={max_concurrent}" if capped else None)
        )
        return list(base_roles), plan, warnings

    roles = [worker_role] * worker_count + [r for r in base_roles if r != worker_role]
    plan["status"] = "expanded"
    plan["expanded"] = worker_count > baseline_worker_count
    plan["worker_count"] = worker_count
    plan["planned_role_count"] = len(roles)
    plan["added_calls"] = len(roles) - len(base_roles)
    return roles, plan, warnings


_HIGH_CAPABILITY_EXECUTOR_CLASSES = ("complex_bugfix", "refactor_large", "high_impact_decision", "arch_decision")
_DEFAULT_TIER_UNASSIGNED_RANK = 3


def _build_tier_index(tunable: Dict[str, Any]) -> Tuple[Dict[str, str], bool]:
    """Return ({model_id: tier_name}, has_any_configured_tier) from policy tunable.model_tiers."""
    raw = tunable.get("model_tiers")
    if not isinstance(raw, dict):
        return {}, False
    index: Dict[str, str] = {}
    for tier in ("flagship", "balanced", "fast"):
        entries = raw.get(tier)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if isinstance(item, str) and item.strip():
                index[item.strip()] = tier
    return index, bool(index)


def _is_core_deliberation_role(role: str, deliberation_level: str, task: TaskSpec) -> bool:
    return role in VERIFICATION_ROLES and (
        deliberation_level in ("D1", "D2", "D3")
        or task.risk_level == "high"
        or task.task_class in ("arch_decision", "high_impact_decision", "conflict_resolution")
    )


def _tier_preference_for_role(role: str, deliberation_level: str, task: TaskSpec) -> Tuple[str, ...]:
    """Determine capability-tier preference order for a given role."""
    if _is_core_deliberation_role(role, deliberation_level, task) or role in VERIFICATION_ROLES:
        return ("flagship", "balanced", "fast")
    if role == "researcher":
        return ("fast", "balanced", "flagship")
    if task.risk_level == "high" or not task.reversible or task.task_class in _HIGH_CAPABILITY_EXECUTOR_CLASSES:
        return ("flagship", "balanced", "fast")
    return ("balanced", "fast", "flagship")


def _role_mode_weights(
    role: str,
    task: TaskSpec,
    deliberation_level: str,
    tunable: Dict[str, Any],
) -> Dict[str, float]:
    """Use quality-oriented weights for D2/D3 and verification roles under auto mode."""
    all_weights = tunable.get("mode_weights", {})
    if task.mode == "auto" and (
        deliberation_level in ("D2", "D3") or role in VERIFICATION_ROLES
    ):
        return all_weights.get("quality", {"cost": 0.1, "latency": 0.05, "violation": 0.6})
    return all_weights.get(task.mode, {"cost": 0.35, "latency": 0.15, "violation": 0.5})


def _select_models_for_roles(
    roles: List[str],
    candidates: List[str],
    profiles: Dict[str, Dict[str, Any]],
    task: TaskSpec,
    policy: Dict[str, Any],
    rng_seed: Optional[int],
    deliberation_level: str = "D0",
) -> Tuple[List[str], Dict[str, str], Dict[str, float], bool, List[str]]:
    selected, _slots, excluded, probs, is_exploration, warnings = _select_models_with_slots(
        roles=roles,
        candidates=candidates,
        profiles=profiles,
        task=task,
        policy=policy,
        rng_seed=rng_seed,
        deliberation_level=deliberation_level,
    )
    return selected, excluded, probs, is_exploration, warnings


def _select_models_with_slots(
    roles: List[str],
    candidates: List[str],
    profiles: Dict[str, Dict[str, Any]],
    task: TaskSpec,
    policy: Dict[str, Any],
    rng_seed: Optional[int],
    deliberation_level: str = "D0",
) -> Tuple[List[str], List[Optional[str]], Dict[str, str], Dict[str, float], bool, List[str]]:
    tunable = policy.get("tunable", {})
    guardrails = policy.get("frozen_guardrails", {})
    system_mode = policy.get("system_mode", "observe")
    exp_rate = float(tunable.get("exploration_rate", 0.05))
    forbid_unverified_high = bool(guardrails.get("forbid_unverified_model_exploration_on_high_risk", True))
    rng = random.Random(rng_seed)
    tier_index, has_tiers = _build_tier_index(tunable)
    role_denylist = build_role_denylist(tunable)
    role_denied_pairs: List[str] = []

    excluded: Dict[str, str] = {}
    warnings: List[str] = []
    eligible: List[str] = []

    strict = task.risk_level == "high" or not task.reversible
    strict_context = "high_risk" if task.risk_level == "high" else "irreversible"
    unique_roles = list(dict.fromkeys(roles))
    scheduler_mode = tunable.get("scheduler_mode", "shadow")

    for model_id in candidates:
        prof = profiles.get(model_id)
        lat_checks = [_resolve_latency(prof, task.task_class, r) for r in unique_roles] if unique_roles else [_resolve_latency(prof, task.task_class, None)]
        worst_health = "open" if any(c["health"] == "open" for c in lat_checks) else lat_checks[0]["health"]
        uncalibrated = (not prof) or prof.get("calibration_status") in ("unknown", "insufficient_data")
        drift_detected = bool(prof and prof.get("drift_detected"))
        excl_reason = evaluate_candidate_qualification(
            latency_health=worst_health,
            drift_detected=drift_detected,
            uncalibrated=uncalibrated,
            strict=strict,
            strict_context=strict_context,
            enforce_uncalibrated_on_strict=False,
        )
        if excl_reason is not None:
            excluded[model_id] = excl_reason
            continue
        eligible.append(model_id)

    if candidates and not eligible:
        warnings.append(
            "All candidate models were excluded by hard health/drift qualification checks; "
            "leaving selection empty (no fallback to open-health or drifted strict-task models)."
        )

    # Determine conservative cost fallback: empirical avg_cost_usd -> pricing_prior -> unknown penalty.
    pricing = policy.get("pricing", {}) if isinstance(policy, dict) else {}
    pricing_priors: Dict[str, float] = {}
    known_empirical_costs: List[float] = []
    for m in eligible:
        prof = profiles.get(m)
        if prof and prof.get("avg_cost_usd") is not None:
            known_empirical_costs.append(float(prof["avg_cost_usd"]))
        prior_val = _estimate_pricing_prior_usd(pricing, m, task)
        if prior_val is not None:
            pricing_priors[m] = prior_val
    known_costs = known_empirical_costs or list(pricing_priors.values())
    unknown_cost_fallback = float(
        percentile(known_costs, 50.0)
        if known_costs
        else tunable.get("unknown_cost_penalty_usd", 0.25)
    )
    use_conservative = strict
    hysteresis_margin = float(tunable.get("score_hysteresis_margin", 0.02))
    tie_seed = rng_seed if rng_seed is not None else task.task_id

    # Pre-score candidates independently per role (capability threshold first, then cost/speed).
    role_scores: Dict[str, List[Tuple[int, int, float, str, str, float, float, str, str]]] = {}
    any_calibrated = False
    unknown_cost_models: List[str] = []
    seen_unknown_cost = set()
    pricing_prior_models: List[str] = []
    seen_pricing_prior = set()
    missing_latency_models: List[str] = []
    seen_missing_latency = set()

    for slot_role in set(roles):
        mode_weights = _role_mode_weights(slot_role, task, deliberation_level, tunable)
        tier_order = _tier_preference_for_role(slot_role, deliberation_level, task)
        tier_rank_map = {tier: idx for idx, tier in enumerate(tier_order)}
        is_core = _is_core_deliberation_role(slot_role, deliberation_level, task)
        scored_for_role: List[Tuple[int, int, float, str, str, float, float, str, str]] = []

        for model_id in eligible:
            if slot_role in role_denylist.get(model_id, ()):
                role_denied_pairs.append(f"{model_id}:{slot_role}")
                continue
            tier_name = tier_index.get(model_id, "unassigned")
            tier_rank = tier_rank_map.get(tier_name, _DEFAULT_TIER_UNASSIGNED_RANK) if has_tiers else 0
            tie_hash = _stable_hash(tie_seed, task.task_id, slot_role, model_id)
            prof = profiles.get(model_id)
            cost_info = _resolve_cost(
                prof,
                unknown_cost_fallback,
                pricing_prior_usd=pricing_priors.get(model_id),
            )
            cost = float(cost_info["usd"])
            lat_info = _resolve_latency(prof, task.task_class, slot_role)
            if lat_info["ms"] is None and model_id not in seen_missing_latency:
                seen_missing_latency.add(model_id)
                missing_latency_models.append(model_id)

            if not prof or prof.get("calibration_status") in ("unknown", "insufficient_data"):
                if cost_info["source"] == "pricing_prior" and model_id not in seen_pricing_prior:
                    seen_pricing_prior.add(model_id)
                    pricing_prior_models.append(model_id)
                scored_for_role.append((0, tier_rank, 0.5, model_id, "uncalibrated", 0.0, cost, tier_name, tie_hash))
                continue
            any_calibrated = True
            success = lookup_calibrated_score(
                prof,
                task_class=task.task_class,
                role=slot_role,
                conservative=use_conservative,
            )
            if success is None:
                success = 0.5
            violation = prof.get("protocol_violation_rate") or 0.0
            if cost_info["source"] == "pricing_prior":
                if model_id not in seen_pricing_prior:
                    seen_pricing_prior.add(model_id)
                    pricing_prior_models.append(model_id)
            elif cost_info["source"] == "unknown_fallback":
                if model_id not in seen_unknown_cost:
                    seen_unknown_cost.add(model_id)
                    unknown_cost_models.append(model_id)
            latency_s = (lat_info["ms"] or 0.0) / 1000.0
            utility = (
                success
                - mode_weights.get("cost", 0.35) * cost
                - mode_weights.get("violation", 0.5) * violation
                - mode_weights.get("latency", 0.15) * (latency_s / 60.0)
            )
            ess = float(prof.get("effective_sample_size") or prof.get("verified_attribution_samples") or 0.0)
            # Only demote calibrated models below neutral prior when evidence shows poor reliability.
            demoted = 1 if (is_core and success < 0.5) else 0
            scored_for_role.append((demoted, tier_rank, utility, model_id, "calibrated", ess, cost, tier_name, tie_hash))

        scored_for_role.sort(key=lambda item: (item[0], item[1], -item[2], item[8], item[3]))

        # Hysteresis / stability tie-break within the same demotion and tier band.
        if hysteresis_margin > 0 and len(scored_for_role) > 1:
            for i in range(len(scored_for_role) - 1):
                a = scored_for_role[i]
                b = scored_for_role[i + 1]
                if (
                    a[0] == b[0]
                    and a[1] == b[1]
                    and a[4] == "calibrated"
                    and b[4] == "calibrated"
                    and abs(a[2] - b[2]) <= hysteresis_margin
                ):
                    if (b[5] > a[5] and b[6] <= a[6]) or (b[5] >= a[5] * 2.0 and b[6] <= a[6] * 1.1):
                        scored_for_role[i], scored_for_role[i + 1] = b, a

        if eligible and not scored_for_role and role_denylist:
            warnings.append(
                f"All eligible candidate models are excluded from role '{slot_role}' "
                "by tunable.role_denylist; leaving slot unfilled (no fallback to denied model)."
            )
        role_scores[slot_role] = scored_for_role

    if role_denied_pairs:
        warnings.append(
            "Excluded by tunable.role_denylist: " + ", ".join(sorted(set(role_denied_pairs))) + "."
        )

    if pricing_prior_models:
        warnings.append(
            f"Reference pricing_prior cost used for model(s) {', '.join(pricing_prior_models)} "
            "(estimated from policy.pricing, NOT billed cost)."
        )
    if unknown_cost_models:
        warnings.append(
            f"Unknown average cost for calibrated model(s) {', '.join(unknown_cost_models)}; "
            f"applied conservative fallback cost ${unknown_cost_fallback:.4f} instead of $0.0."
        )
    if missing_latency_models and eligible:
        warnings.append(
            f"Missing measured latency coverage for candidate(s): {', '.join(missing_latency_models)}; "
            "speed is NOT validated as measured fast."
        )

    has_core_slot = any(_is_core_deliberation_role(r, deliberation_level, task) for r in roles)
    if not any_calibrated and eligible:
        if has_tiers:
            warnings.append(
                "Insufficient verified historical samples; using configured tunable.model_tiers priors "
                "(initial capability grouping, not validated rankings) with distinct families."
            )
        elif has_core_slot:
            warnings.append(
                "No tunable.model_tiers configured and insufficient verified historical samples; "
                "current selection does NOT enforce a high-capability threshold for deliberation. "
                "Configure tunable.model_tiers or pin complementary high-capability models explicitly."
            )
        else:
            warnings.append(
                "Insufficient verified historical samples; selecting distinct families evenly without inventing rankings."
            )

    # Conservative exploration only in adaptive mode on non-high-risk, non-D2/D3 tasks.
    exploration_eligible = (
        system_mode == "adaptive"
        and any_calibrated
        and deliberation_level not in ("D2", "D3")
        and not (task.risk_level == "high" and forbid_unverified_high)
        and len(eligible) > len(roles)
    )
    exploration_triggered = bool(exploration_eligible and rng.random() < exp_rate)
    is_exploration = False
    exploration_probs: Dict[str, float] = {}

    selected: List[str] = []
    slot_models: List[Optional[str]] = [None] * len(roles)
    used_families = set()
    used_models = set()
    downgraded_core_notes: List[str] = []
    uncalibrated_flagship_used = False
    uncalibrated_selected: List[str] = []

    def _pick_for_slot(slot_role: str, prefer_exploration: bool) -> Optional[Tuple[str, str, str]]:
        nonlocal is_exploration
        pool = [item for item in role_scores[slot_role] if item[3] not in used_models]
        if not pool:
            return None
        if prefer_exploration:
            uncalibrated = [item for item in pool if item[4] == "uncalibrated"]
            if uncalibrated:
                pick = rng.choice(uncalibrated)
                is_exploration = True
                p_each = round(exp_rate / len(uncalibrated), 4)
                for item in uncalibrated:
                    exploration_probs[item[3]] = p_each
                return pick[3], pick[7], pick[4]
        # First pass: prefer distinct inferred families to reduce correlated priors.
        for item in pool:
            if infer_model_family(item[3]) not in used_families:
                return item[3], item[7], item[4]
        # Second pass: allow overlapping family when distinct families are exhausted.
        pick = pool[0]
        return pick[3], pick[7], pick[4]

    for idx, slot_role in enumerate(roles):
        chosen = _pick_for_slot(
            slot_role, prefer_exploration=(exploration_triggered and idx == 0)
        )
        if chosen is None:
            continue
        model_id, tier_name, cal_status = chosen
        selected.append(model_id)
        slot_models[idx] = model_id
        used_models.add(model_id)
        used_families.add(infer_model_family(model_id))
        if cal_status == "uncalibrated":
            uncalibrated_selected.append(model_id)

        if has_tiers and _is_core_deliberation_role(slot_role, deliberation_level, task):
            if tier_name != "flagship":
                excluded_flagships = [
                    m for m, reason in excluded.items() if tier_index.get(m) == "flagship"
                ]
                extra_reason = (
                    f" (excluded flagship: {', '.join(excluded_flagships)})"
                    if excluded_flagships
                    else ""
                )
                downgraded_core_notes.append(
                    f"{slot_role} -> {model_id} (tier={tier_name}, required=flagship){extra_reason}"
                )
            elif cal_status == "uncalibrated":
                uncalibrated_flagship_used = True

    if downgraded_core_notes:
        warnings.append(
            "Deliberation capability threshold downgraded due to insufficient eligible flagship models: "
            + "; ".join(downgraded_core_notes)
            + "."
        )
    if uncalibrated_flagship_used and any_calibrated:
        warnings.append(
            "Flagship deliberation seat(s) selected via tunable.model_tiers prior without sufficient verified samples; "
            "treat as initial prior until calibrated data accumulates."
        )
    if strict and uncalibrated_selected and scheduler_mode != "active":
        warnings.append(
            f"Strict task ({strict_context}): baseline selection includes uncalibrated model(s) "
            f"{', '.join(uncalibrated_selected)} via prior/fallback; scheduler_mode='active' blocks "
            "uncalibrated candidates on strict tasks."
        )

    if len(used_families) < len(selected) and len(selected) > 1:
        warnings.append(
            "Fewer distinct inferred model families than requested roles; label deliberation as multi-session where overlapping."
        )

    # Emit honest selection_probabilities: {} for deterministic picks (no fabricated proxies).
    probs: Dict[str, float] = exploration_probs if is_exploration else {}

    return selected, slot_models, excluded, probs, is_exploration, warnings
