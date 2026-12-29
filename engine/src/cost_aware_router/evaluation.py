"""Evaluation metrics, A/B/C/D experiment summaries, and fixture checks.

Only counts `deterministic` and `human` verified outcomes toward success rates.
Never invents missing costs (returns None when no real cost data is present).
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence

from .ledger import Ledger
from .statistics import cvar, percentile

TRUSTED_VERIFICATION_TYPES = {"deterministic", "human"}


def compute_metrics(
    ledger: Ledger,
    task_class: Optional[str] = None,
    experiment_group: Optional[str] = None,
    policy_version: Optional[str] = None,
) -> Dict[str, Any]:
    rows = ledger.list_tasks_with_outcomes(task_class=task_class, limit=None)
    if experiment_group is not None:
        rows = [r for r in rows if r.get("experiment_group") == experiment_group]
    if policy_version is not None:
        rows = [r for r in rows if r.get("policy_version") == policy_version]

    total_tasks = len(rows)
    verified_rows = [
        r for r in rows
        if r.get("outcome_status") in ("pass", "partial", "fail")
        and r.get("verification_type") in TRUSTED_VERIFICATION_TYPES
    ]
    unverified_count = total_tasks - len(verified_rows)

    pass_count = sum(1 for r in verified_rows if r["outcome_status"] == "pass")
    first_pass_rows = [r for r in verified_rows if r.get("first_pass_success") is not None]
    rework_rows = [r for r in verified_rows if r.get("rework_required") is not None]
    pos_corr_rows = [r for r in verified_rows if r.get("positive_correction") is not None]
    neg_flip_rows = [r for r in verified_rows if r.get("negative_flip") is not None]
    violation_count = sum(1 for r in rows if r.get("protocol_violation") == 1)

    task_ids = {r["task_id"] for r in rows}
    all_calls = [c for c in ledger.list_calls(limit=None) if c["task_id"] in task_ids]
    known_cost_calls = [c for c in all_calls if c.get("cost_usd") is not None]
    estimated_cost_calls = sum(1 for c in known_cost_calls if c.get("cost_is_estimated") == 1)
    unknown_cost_calls = len(all_calls) - len(known_cost_calls)
    total_cost_usd: Optional[float] = (
        round(sum(float(c["cost_usd"]) for c in known_cost_calls), 6)
        if known_cost_calls
        else None
    )

    # Per-task cost distribution (only for tasks whose calls all have known cost)
    calls_by_task: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in all_calls:
        calls_by_task[c["task_id"]].append(c)
    complete_task_costs: List[float] = []
    for tid in task_ids:
        tcalls = calls_by_task.get(tid, [])
        if tcalls and all(c.get("cost_usd") is not None for c in tcalls):
            complete_task_costs.append(round(sum(float(c["cost_usd"]) for c in tcalls), 8))

    lat_vals = [float(c["latency_ms"]) for c in all_calls if c.get("latency_ms") is not None]

    cost_per_success: Optional[float] = None
    if total_cost_usd is not None and pass_count > 0 and unknown_cost_calls == 0:
        cost_per_success = round(total_cost_usd / pass_count, 6)

    pos_corr_rate = _ratio(
        sum(1 for r in pos_corr_rows if r["positive_correction"] == 1),
        len(pos_corr_rows),
    )
    neg_flip_rate = _ratio(
        sum(1 for r in neg_flip_rows if r["negative_flip"] == 1),
        len(neg_flip_rows),
    )
    debate_net_gain: Optional[float] = (
        round(pos_corr_rate - neg_flip_rate, 4)
        if (pos_corr_rate is not None and neg_flip_rate is not None)
        else None
    )

    policy_versions_included = sorted(
        {str(r["policy_version"]) for r in rows if r.get("policy_version")}
    )

    return {
        "scope": {
            "task_class": task_class or "all",
            "experiment_group": experiment_group or "all",
            "policy_version": policy_version or "all",
        },
        "total_tasks": total_tasks,
        "verified_tasks": len(verified_rows),
        "verification_coverage": _ratio(len(verified_rows), total_tasks),
        "unverified_or_model_only_tasks": unverified_count,
        "trusted_verification_only": True,
        "verification_types_included": sorted({r["verification_type"] for r in verified_rows}),
        "policy_versions_included": policy_versions_included,
        "task_success_rate": _ratio(pass_count, len(verified_rows)),
        "first_pass_success_rate": _ratio(
            sum(1 for r in first_pass_rows if r["first_pass_success"] == 1),
            len(first_pass_rows),
        ),
        "rework_rate": _ratio(
            sum(1 for r in rework_rows if r["rework_required"] == 1),
            len(rework_rows),
        ),
        "positive_correction_rate": pos_corr_rate,
        "negative_flip_rate": neg_flip_rate,
        "debate_net_gain": debate_net_gain,
        "protocol_violation_rate": _ratio(violation_count, total_tasks),
        "total_calls": len(all_calls),
        "unknown_cost_calls": unknown_cost_calls,
        "unknown_cost_ratio": _ratio(unknown_cost_calls, len(all_calls)),
        "estimated_cost_calls": estimated_cost_calls,
        "estimated_cost_ratio": _ratio(estimated_cost_calls, len(known_cost_calls)),
        "total_observed_cost_usd": total_cost_usd,
        "cost_per_successful_task_usd": cost_per_success,
        "p50_task_cost_usd": percentile(complete_task_costs, 50.0),
        "p95_task_cost_usd": percentile(complete_task_costs, 95.0),
        "cvar95_task_cost_usd": cvar(complete_task_costs, 0.95),
        "p95_latency_ms": percentile(lat_vals, 95.0),
        "cost_note": (
            "Exact across observed calls"
            if (total_cost_usd is not None and unknown_cost_calls == 0)
            else "Incomplete or unavailable cost telemetry; missing values are NOT treated as zero."
        ),
    }


def compare_experiment_groups(
    ledger: Ledger,
    groups: Sequence[str] = ("A", "B", "C", "D"),
) -> Dict[str, Any]:
    """Compare A/B/C/D(/E/F) experiment arms and report pairwise deltas."""
    effective_groups = list(groups)
    # Automatically include E/F if present in the ledger when default A-D was requested
    if tuple(groups) == ("A", "B", "C", "D"):
        observed = {
            r.get("experiment_group")
            for r in ledger.list_tasks_with_outcomes(limit=None)
            if r.get("experiment_group") in ("E", "F")
        }
        for extra in ("E", "F"):
            if extra in observed and extra not in effective_groups:
                effective_groups.append(extra)

    results: Dict[str, Dict[str, Any]] = {}
    for group in effective_groups:
        results[group] = compute_metrics(ledger, experiment_group=group)

    def _delta(hi: str, lo: str) -> Optional[float]:
        r_hi = results.get(hi, {}).get("task_success_rate")
        r_lo = results.get(lo, {}).get("task_success_rate")
        if r_hi is not None and r_lo is not None:
            return round(r_hi - r_lo, 4)
        return None

    d_vs_c_delta = _delta("D", "C")
    deltas = {
        "B_vs_A": _delta("B", "A"),
        "C_vs_B": _delta("C", "B"),
        "D_vs_C": d_vs_c_delta,
        "E_vs_A": _delta("E", "A"),
        "F_vs_A": _delta("F", "A"),
    }

    recommendation = "insufficient_experiment_data"
    if d_vs_c_delta is not None:
        d_neg = results["D"].get("negative_flip_rate") or 0.0
        c_neg = results["C"].get("negative_flip_rate") or 0.0
        if d_vs_c_delta <= 0 and d_neg >= c_neg:
            recommendation = "reduce_cross_examination_prefer_independent_panel_C"
        elif d_vs_c_delta > 0 and d_neg <= c_neg:
            recommendation = "cross_examination_D_shows_positive_signal_check_cost"
        else:
            recommendation = "mixed_signal_inspect_negative_flips_and_cost"

    return {
        "groups": results,
        "D_vs_C_delta": d_vs_c_delta,
        "deltas": deltas,
        "recommendation": recommendation,
    }


def compute_net_evolution_benefit(
    avoided_execution_cost_usd: Optional[float],
    experiment_cost_usd: float,
    evolution_cost_usd: float,
    avoided_rework_note: str = "unknown",
) -> Dict[str, Any]:
    """Ensure evolution/experiment spend itself stays visible and cost-aware."""
    overhead = round(experiment_cost_usd + evolution_cost_usd, 6)
    net_monetary: Optional[float] = None
    if avoided_execution_cost_usd is not None:
        net_monetary = round(avoided_execution_cost_usd - overhead, 6)
    return {
        "avoided_execution_cost_usd": avoided_execution_cost_usd,
        "experiment_cost_usd": round(experiment_cost_usd, 6),
        "evolution_cost_usd": round(evolution_cost_usd, 6),
        "total_evolution_overhead_usd": overhead,
        "net_monetary_benefit_usd": net_monetary,
        "avoided_rework_value": avoided_rework_note,
    }


def summarize_attributions(ledger: Ledger) -> Dict[str, Dict[str, int]]:
    """Summarize verified credit-assignment counts per model and role."""
    summary: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in ledger.list_attributions():
        if row.get("verification_type") not in TRUSTED_VERIFICATION_TYPES:
            continue
        key = f"{row['model_id']}|{row['role']}"
        summary[key][row["contribution"]] += 1
    return {k: dict(v) for k, v in sorted(summary.items())}


def _ratio(num: int, den: int) -> Optional[float]:
    if den <= 0:
        return None
    return round(num / den, 4)
