"""Command-line interface (`car`) for the local Cost-Aware Router engine.

All commands emit structured JSON to stdout so Zed's native Agent can parse
results reliably without fragile text scraping.
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import json
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .autonomy import build_autonomy_stats, classify_autonomy_decision, decide_autonomy_for_task
from .budget import BudgetError, evaluate_call_budget
from .capabilities import build_capability_profiles
from .deliberation import (
    ProtocolError,
    anonymize_proposals,
    arbitrate_evidence,
    classify_disagreement,
    decide_deliberation_level,
    evaluate_action_convergence,
    lock_initial_proposals,
    validate_phase1_response,
    validate_phase3_response,
    validate_subtasks_proposal,
    verify_initial_proposals_lock,
    workflow_finalize,
    workflow_next,
    workflow_resolve,
    workflow_resume,
    workflow_start,
    workflow_submit,
    workflow_verify,
)
from .evaluation import (
    compare_experiment_groups,
    compute_metrics,
    summarize_attributions,
)
from .evolution import (
    activate_policy,
    diagnose_ledger,
    gate_policy_from_ledger,
    gate_policy_promotion,
    propose_policy_candidate,
    rollback_policy,
    update_policy_autonomy_mode,
    update_policy_model_tiers,
    update_policy_role_denylist,
    update_policy_pricing,
)
from .experiments import (
    ExperimentRunner,
    OfflineResultMissing,
    run_fault_injection_suite,
    run_offline_replay,
)
from .ledger import (
    DEFAULT_DATA_DIR, Ledger, SchemaIncompatibleError, EXPERIENCE_DURATION_SOURCES,
    EXPERIENCE_COMPLEXITY_LEVELS, EXPERIENCE_VERIFICATION_SOURCES,
    EXPERIENCE_ERROR_KINDS, EXPERIENCE_CONTEXT_BUCKETS,
    provider_for_model_id, resolve_model_identity,
)
from .models import (
    AGENT_ROLES,
    AUTONOMY_MODES,
    BUDGET_MODES,
    EvidenceItem,
    OUTCOME_STATUSES,
    SAMPLE_KINDS,
    SAMPLE_PROVENANCES,
    SYNTHETIC_SAMPLE_KINDS,
    TASK_CLASSES,
    TaskSpec,
    utc_now_iso,
)
from .policy import (
    PolicyError,
    load_active_or_fallback,
    load_default_policy,
    load_policy_file,
    save_policy_file,
    validate_policy,
)
from .recovery import classify_failure_action, inspect_recovery_state, make_idempotency_key
from .routing import compare_shadow_policies, route_task


def _paths(data_dir: Path) -> Dict[str, Path]:
    return {
        "root": data_dir,
        "db": data_dir / "ledger.sqlite3",
        "active_policy": data_dir / "policies" / "active.json",
        "snapshots": data_dir / "snapshots",
        "candidates": data_dir / "candidates",
        "reports": data_dir / "reports",
    }


def _load_json_arg(raw_or_path: str) -> Any:
    if raw_or_path == "-":
        return json.load(sys.stdin)
    stripped = raw_or_path.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(raw_or_path)
    p = Path(raw_or_path)
    try:
        is_file = p.exists() and p.is_file()
    except OSError:
        is_file = False
    if is_file:
        with p.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(raw_or_path)


def _emit(payload: Any, exit_code: int = 0) -> int:
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return exit_code


def _tier_map_from_tunable(tunable: Optional[Dict[str, Any]]) -> Dict[str, str]:
    raw = (tunable or {}).get("model_tiers") if isinstance(tunable, dict) else None
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    for tier in ("flagship", "balanced", "fast"):
        entries = raw.get(tier)
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, str) and item.strip():
                    out[item.strip()] = tier
    return out


def _build_model_rankings(
    *,
    profiles: Dict[str, Any],
    health: Dict[str, Any],
    pricing: Dict[str, Any],
    available_models: List[str],
    ref_input_tokens: int,
    ref_output_tokens: int,
    model_tiers: Optional[Dict[str, Any]] = None,
    role_denylist: Optional[Dict[str, Any]] = None,
    intelligence_store: Any = None,
) -> Dict[str, Any]:
    """Build full multi-dimensional model rankings without hiding cold-start models.

    Missing metrics stay ``None`` with ``status='insufficient_data'``; never coerces unknown
    quality, speed, or stability to zero.
    """
    pricing_models = pricing.get("models") if isinstance(pricing, dict) and isinstance(pricing.get("models"), dict) else {}
    call_by_model = {
        row["model_id"]: row
        for row in (health.get("calls", {}).get("by_model") or [])
    }
    legacy_by_model = {
        row["model_id"]: row
        for row in (health.get("legacy_experiences", {}).get("by_model_delivery") or [])
    }
    legacy_stab_by_model = {
        row["model_id"]: row
        for row in (health.get("legacy_experiences", {}).get("by_model_stability") or [])
    }
    all_ids = sorted(
        set(available_models)
        | set(profiles.keys())
        | set(pricing_models.keys())
        | set(call_by_model.keys())
        | set(legacy_by_model.keys())
    )
    ref_in = max(0, int(ref_input_tokens))
    ref_out = max(0, int(ref_output_tokens))
    tier_map = _tier_map_from_tunable({"model_tiers": model_tiers or {}})
    norm_denylist = role_denylist if isinstance(role_denylist, dict) else {}
    intel_kind_map: Dict[str, str] = {}
    if intelligence_store is not None:
        try:
            intel_kind_map = intelligence_store._model_kind_map()
        except Exception:
            intel_kind_map = {}

    intel_cache: Dict[str, Dict[str, Any]] = {}

    def _model_intelligence_info(mid: str) -> Dict[str, Any]:
        if intelligence_store is None:
            return {"status": "unavailable"}
        if mid in intel_cache:
            return intel_cache[mid]
        try:
            prof = intelligence_store.build_model_profile(mid, _kind_map=intel_kind_map)
            p_eff = prof.get("pricing") or {}
            eff_rec = p_eff.get("effective") or {}
            fus = prof.get("fusion") or {}
            lv = prof.get("local_verified") or {}
            bm = prof.get("benchmarks") or {}
            info = {
                "status": "ok",
                "model_kind": (prof.get("registry") or {}).get("model_kind", "local") if isinstance(prof.get("registry"), dict) else "unregistered",
                "effective_price_track": p_eff.get("effective_track"),
                "input_per_1m_usd": eff_rec.get("input_per_1m_usd"),
                "output_per_1m_usd": eff_rec.get("output_per_1m_usd"),
                "price_warnings": p_eff.get("warnings") or [],
                "fused_score": fus.get("fused_score"),
                "score_basis": fus.get("basis"),
                "benchmark_prior_score": bm.get("prior_score"),
                "benchmark_harness_warning": bm.get("harness_warning", False),
                "local_success_rate": lv.get("success_rate"),
                "local_effective_n": lv.get("effective_n", 0),
            }
        except Exception as exc:
            info = {"status": "error", "message": f"{type(exc).__name__}: {exc}"}
        intel_cache[mid] = info
        return info

    rows: List[Dict[str, Any]] = []
    for mid in all_ids:
        prof = profiles.get(mid) or {}
        price_entry = pricing_models.get(mid) if isinstance(pricing_models.get(mid), dict) else None
        ref_usd: Optional[float] = None
        ref_raw_cny: Optional[float] = None
        cost_source = "unavailable"
        if price_entry is not None:
            in_r = price_entry.get("input_per_1m_usd")
            out_r = price_entry.get("output_per_1m_usd")
            if isinstance(in_r, (int, float)) and not isinstance(in_r, bool) and isinstance(out_r, (int, float)) and not isinstance(out_r, bool):
                ref_usd = round(((ref_in * float(in_r)) + (ref_out * float(out_r))) / 1_000_000.0, 8)
                cost_source = "pricing_prior"
            raw_in = price_entry.get("raw_input_per_1m")
            raw_out = price_entry.get("raw_output_per_1m")
            if (
                price_entry.get("raw_currency") == "CNY"
                and isinstance(raw_in, (int, float)) and not isinstance(raw_in, bool)
                and isinstance(raw_out, (int, float)) and not isinstance(raw_out, bool)
            ):
                ref_raw_cny = round(((ref_in * float(raw_in)) + (ref_out * float(raw_out))) / 1_000_000.0, 6)
        avg_cost_usd = prof.get("avg_cost_usd")
        if avg_cost_usd is not None:
            cost_source = "avg_cost_usd"

        latency_block = prof.get("latency") or {}
        task_lat = latency_block.get("task") or {}
        speed_ms = latency_block.get("effective_ms")
        speed_source = "call_latency" if speed_ms is not None else None
        if speed_ms is None and task_lat.get("effective_ms") is not None:
            speed_ms = task_lat.get("effective_ms")
            speed_source = "task_duration"

        call_stats = call_by_model.get(mid)
        leg_stats = legacy_by_model.get(mid)
        leg_stab = legacy_stab_by_model.get(mid)
        call_obs = (
            call_stats["observation_count"]
            if call_stats and "observation_count" in call_stats
            else (call_stats["total"] if call_stats else 0)
        )
        call_issues = (
            call_stats["stability_issue_count"]
            if call_stats and "stability_issue_count" in call_stats
            else (
                call_stats["empty_output_count"] + call_stats["invalid_output_count"] + call_stats["timeout_count"]
                if call_stats else 0
            )
        )
        leg_obs = leg_stab["observation_count"] if leg_stab else (leg_stats["observation_count"] if leg_stats else 0)
        leg_issues = leg_stab["issue_count"] if leg_stab else (leg_stats["delivery_issue_count"] if leg_stats else 0)
        stability_obs = call_obs + leg_obs
        stability_issues = call_issues + leg_issues
        stability_issue_rate = round(stability_issues / stability_obs, 4) if stability_obs > 0 else None

        trusted_n = int(prof.get("verified_attribution_samples") or 0)
        bayes_mean = prof.get("bayesian_mean") if trusted_n > 0 else None
        cred_lower = prof.get("credible_lower") if trusted_n > 0 else None

        eff_cost = avg_cost_usd if avg_cost_usd is not None else ref_usd
        cost_per_success = (
            round(float(eff_cost) / float(bayes_mean), 8)
            if (eff_cost is not None and bayes_mean is not None and float(bayes_mean) > 0.0)
            else None
        )

        identity = resolve_model_identity(mid, available_models) if available_models else {
            "match_status": "exact" if "/" in mid else "unmapped",
            "canonical_id": mid if "/" in mid else None,
            "provider": provider_for_model_id(mid),
        }

        rows.append({
            "model_id": mid,
            "provider": identity["provider"],
            "match_status": identity["match_status"],
            "in_live_inventory": mid in set(available_models) if available_models else None,
            "dispatchable": bool(
                (mid in set(available_models) if available_models else True)
                and intel_kind_map.get(mid, "local") != "reference_only"
            ),
            "price": {
                "status": "ok" if ref_usd is not None or avg_cost_usd is not None else "insufficient_data",
                "reference_cost_usd": ref_usd,
                "reference_cost_cny": ref_raw_cny,
                "empirical_avg_cost_usd": avg_cost_usd,
                "source": cost_source,
            },
            "speed": {
                "status": "ok" if speed_ms is not None else "insufficient_data",
                "effective_ms": speed_ms,
                "source": speed_source,
                "p50_ms": latency_block.get("p50_ms") if latency_block.get("p50_ms") is not None else task_lat.get("p50_ms"),
                "p95_ms": latency_block.get("p95_ms") if latency_block.get("p95_ms") is not None else task_lat.get("p95_ms"),
                "cvar90_ms": latency_block.get("cvar90_ms") if latency_block.get("cvar90_ms") is not None else task_lat.get("cvar90_ms"),
                "call_health": latency_block.get("health"),
                "task_health": task_lat.get("health"),
            },
            "stability": {
                "status": "ok" if stability_obs > 0 else "insufficient_data",
                "observed_count": stability_obs,
                "issue_count": stability_issues,
                "issue_rate": stability_issue_rate,
                "empty_output_count": (call_stats["empty_output_count"] if call_stats else 0) + (leg_stats["empty_output_count"] if leg_stats else 0),
                "invalid_output_count": (call_stats["invalid_output_count"] if call_stats else 0) + (leg_stats["invalid_output_count"] if leg_stats else 0),
                "timeout_count": (call_stats["timeout_count"] if call_stats else 0) + (leg_stab["timeout_count"] if leg_stab else 0),
            },
            "quality": {
                "status": prof.get("calibration_status", "insufficient_data") if trusted_n > 0 else "insufficient_data",
                "verified_samples": trusted_n,
                "bayesian_mean": bayes_mean,
                "credible_lower": cred_lower,
                "credible_upper": prof.get("credible_upper") if trusted_n > 0 else None,
            },
            "cost_effectiveness": {
                "status": "ok" if cost_per_success is not None else "insufficient_data",
                "expected_cost_per_success_usd": cost_per_success,
                "cost_source": cost_source if cost_per_success is not None else "unavailable",
            },
            "tier": tier_map.get(mid, "unassigned"),
            "denied_roles": list(norm_denylist.get(mid, [])),
            "by_task_class": prof.get("by_task_class") or {},
            "model_intelligence": _model_intelligence_info(mid),
        })

    def _sorted_view(key_fn, *, reverse: bool = False):
        scored = [r for r in rows if key_fn(r) is not None]
        missing = [r for r in rows if key_fn(r) is None]
        scored.sort(key=lambda r: (key_fn(r), r["model_id"]), reverse=reverse)
        missing.sort(key=lambda r: r["model_id"])
        ranked = []
        for idx, r in enumerate(scored, start=1):
            ranked.append({"rank": idx, "model_id": r["model_id"], "status": "ok", "value": key_fn(r)})
        for r in missing:
            ranked.append({"rank": None, "model_id": r["model_id"], "status": "insufficient_data", "value": None})
        return ranked

    # Pareto frontier on (lower reference/empirical cost, higher bayesian quality)
    pq_candidates = [
        r for r in rows
        if (r["price"]["empirical_avg_cost_usd"] is not None or r["price"]["reference_cost_usd"] is not None)
        and r["quality"]["bayesian_mean"] is not None
    ]
    pareto_pq: List[str] = []
    for a in pq_candidates:
        ca = a["price"]["empirical_avg_cost_usd"] if a["price"]["empirical_avg_cost_usd"] is not None else a["price"]["reference_cost_usd"]
        qa = a["quality"]["bayesian_mean"]
        dominated = False
        for b in pq_candidates:
            if b["model_id"] == a["model_id"]:
                continue
            cb = b["price"]["empirical_avg_cost_usd"] if b["price"]["empirical_avg_cost_usd"] is not None else b["price"]["reference_cost_usd"]
            qb = b["quality"]["bayesian_mean"]
            if cb <= ca and qb >= qa and (cb < ca or qb > qa):
                dominated = True
                break
        if not dominated:
            pareto_pq.append(a["model_id"])

    return {
        "total_models": len(rows),
        "reference_tokens": {"input": ref_in, "output": ref_out},
        "pricing_version": pricing.get("version") if isinstance(pricing, dict) else "unset",
        "rankings": {
            "price": _sorted_view(lambda r: r["price"]["empirical_avg_cost_usd"] if r["price"]["empirical_avg_cost_usd"] is not None else r["price"]["reference_cost_usd"]),
            "speed": _sorted_view(lambda r: r["speed"]["effective_ms"]),
            "stability": _sorted_view(lambda r: r["stability"]["issue_rate"]),
            "quality": _sorted_view(lambda r: r["quality"]["bayesian_mean"], reverse=True),
            "cost_effectiveness": _sorted_view(lambda r: r["cost_effectiveness"]["expected_cost_per_success_usd"]),
        },
        "pareto_price_quality": sorted(pareto_pq),
        "role_denylist": norm_denylist,
        "models": rows,
        "alias_matches": health.get("alias_matches", []),
        "note": (
            "Cold-start price rankings reflect configured list prices only—not capability, speed, or live billing. "
            "Dimensions with insufficient verified data are explicitly marked 'insufficient_data' instead of zero."
        ),
    }


def _parse_bool(value: Any, field_name: str, default: Optional[bool] = False) -> Optional[bool]:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes"):
            return True
        if norm in ("false", "0", "no"):
            return False
    raise ValueError(f"Invalid boolean for '{field_name}': {value!r}")


def _parse_optional_bool(value: Any, field_name: str) -> Optional[bool]:
    if value is None:
        return None
    return _parse_bool(value, field_name)


def _resolve_policy_ref(
    ref: str,
    ledger: Ledger,
    active_policy: Dict[str, Any],
) -> Dict[str, Any]:
    if ref == "active":
        return active_policy
    entry = ledger.get_policy_version(ref)
    if entry is not None:
        return entry["policy"]
    p = Path(ref)
    try:
        exists = p.exists() and p.is_file()
    except OSError:
        exists = False
    if exists:
        return load_policy_file(p)
    raise PolicyError(f"Unknown policy version or file path: {ref}")


class TaskInputError(ValueError):
    """Raised when task JSON input violates the TaskSpec CLI contract."""


_TASK_ALLOWED_FIELDS = frozenset(f.name for f in dataclasses.fields(TaskSpec))
_TASK_ENVELOPE_FIELDS = frozenset(("sample_kind", "provenance", "is_synthetic", "host_thread_id"))
_TASK_FIELD_ALIAS_HINTS: Dict[str, str] = {
    "task_type": "task_class",
    "type": "task_class",
    "impact": "risk_level",
    "risk": "risk_level",
    "severity": "risk_level",
    "disagreement_present": "existing_disagreement",
    "has_disagreement": "existing_disagreement",
}


def _task_from_dict(data: Dict[str, Any]) -> TaskSpec:
    if not isinstance(data, dict):
        raise TaskInputError(
            f"Task input must be a JSON object, got {type(data).__name__}."
        )
    allowed_all = _TASK_ALLOWED_FIELDS | _TASK_ENVELOPE_FIELDS
    unknown = sorted(set(data.keys()) - allowed_all)
    if unknown:
        hints: List[str] = []
        allowed_sorted = sorted(allowed_all)
        for key in unknown:
            mapped = _TASK_FIELD_ALIAS_HINTS.get(key)
            if mapped:
                hints.append(f"{key} -> {mapped}")
            else:
                close = difflib.get_close_matches(key, allowed_sorted, n=1, cutoff=0.6)
                if close:
                    hints.append(f"{key} -> did you mean {close[0]}?")
        hint_part = f" Hints: {'; '.join(hints)}." if hints else ""
        raise TaskInputError(
            f"Unknown task field(s) rejected: {', '.join(unknown)}.{hint_part} "
            f"Use 'metadata' for custom caller fields. "
            f"Allowed fields: {', '.join(allowed_sorted)}."
        )
    metadata_raw = data.get("metadata")
    if metadata_raw is not None and not isinstance(metadata_raw, dict):
        raise TaskInputError(f"metadata must be a JSON object, got {type(metadata_raw).__name__}.")
    metadata: Dict[str, Any] = dict(metadata_raw) if isinstance(metadata_raw, dict) else {}
    if "sample_kind" in data and data["sample_kind"] is not None:
        sk = str(data["sample_kind"]).strip()
        if sk not in SAMPLE_KINDS:
            raise TaskInputError(f"Unknown sample_kind {data['sample_kind']!r}. Allowed values: {', '.join(SAMPLE_KINDS)}.")
        metadata.setdefault("sample_kind", sk)
        if sk in SYNTHETIC_SAMPLE_KINDS:
            metadata["is_synthetic"] = True
    if "provenance" in data and data["provenance"] is not None:
        pv = str(data["provenance"]).strip()
        if pv not in SAMPLE_PROVENANCES:
            raise TaskInputError(f"Unknown provenance {data['provenance']!r}. Allowed values: {', '.join(SAMPLE_PROVENANCES)}.")
        metadata.setdefault("provenance", pv)
    if "is_synthetic" in data and data["is_synthetic"] is not None:
        if not isinstance(data["is_synthetic"], bool):
            raise TaskInputError("is_synthetic must be a boolean.")
        metadata.setdefault("is_synthetic", data["is_synthetic"])
        if metadata.get("sample_kind") in SYNTHETIC_SAMPLE_KINDS:
            metadata["is_synthetic"] = True
    if "host_thread_id" in data and data["host_thread_id"] is not None:
        if not isinstance(data["host_thread_id"], str):
            raise TaskInputError("host_thread_id must be a string.")
        htid = data["host_thread_id"].strip()
        if htid:
            metadata.setdefault("host_thread_id", htid)
    task_id = data.get("task_id") or f"task_{uuid.uuid4().hex[:10]}"
    task_class = data.get("task_class", "standard_bugfix")
    if not isinstance(task_class, str) or task_class not in TASK_CLASSES:
        raise TaskInputError(
            f"Unknown task_class {task_class!r}. Allowed values: {', '.join(TASK_CLASSES)}."
        )
    budget_mode = data.get("budget_mode", "controlled")
    if not isinstance(budget_mode, str) or budget_mode not in BUDGET_MODES:
        raise TaskInputError(
            f"Unknown budget_mode {budget_mode!r}. Allowed values: {', '.join(BUDGET_MODES)}."
        )
    return TaskSpec(
        task_id=task_id,
        task_class=task_class,
        summary=data.get("summary", ""),
        risk_level=data.get("risk_level", "low"),
        reversible=_parse_bool(data.get("reversible"), "reversible", default=True),
        mode=data.get("mode", "auto"),
        material_uncertainty=_parse_bool(data.get("material_uncertainty"), "material_uncertainty", default=False),
        deterministic_check_sufficient=_parse_bool(
            data.get("deterministic_check_sufficient"), "deterministic_check_sufficient", default=False
        ),
        existing_disagreement=_parse_bool(data.get("existing_disagreement"), "existing_disagreement", default=False),
        user_requested_deliberation=_parse_bool(
            data.get("user_requested_deliberation"), "user_requested_deliberation", default=False
        ),
        independent_subtasks=int(data.get("independent_subtasks", 1)),
        # Safe default: undeclared (None) never enables parallel write execution.
        non_overlapping_writes=_parse_bool(
            data.get("non_overlapping_writes"), "non_overlapping_writes", default=None
        ),
        side_effect_level=data.get("side_effect_level", "read_only"),
        budget_mode=budget_mode,
        task_budget_usd=data.get("task_budget_usd"),
        max_calls=data.get("max_calls"),
        max_input_tokens_per_call=data.get("max_input_tokens_per_call"),
        max_output_tokens_per_call=data.get("max_output_tokens_per_call"),
        max_reasoning_tokens_per_call=data.get("max_reasoning_tokens_per_call"),
        requires_external_research=_parse_bool(
            data.get("requires_external_research"), "requires_external_research", default=False
        ),
        metadata=metadata,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="car",
        description="Local experience, budget, protocol, routing, and evolution engine for Zed.",
    )
    parser.add_argument(
        "--data-dir",
        default=str(DEFAULT_DATA_DIR),
        help="User data directory for SQLite ledger, policies, and snapshots.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Initialize ledger, baseline policy, and data directories.")

    p_route = sub.add_parser("route", help="Compute a routing and role plan for a task JSON.")
    p_route.add_argument("--input", required=True, help="Task JSON string, file path, or '-' for stdin.")
    p_route.add_argument("--models", default="", help="Comma-separated exact native model IDs.")
    p_route.add_argument("--explain", action="store_true", help="Include role scores and shadow assignment details.")
    p_route.add_argument("--compact", action="store_true", help="Emit a concise summary instead of the full routing payload.")
    p_route.add_argument("--record", action="store_true", help="Persist task & routing metadata to ledger.")

    p_pd = sub.add_parser("plan-deliberation", help="Decide D0-D3 deliberation plan for a task JSON.")
    p_pd.add_argument("--input", required=True, help="Task JSON string, file path, or '-'.")

    p_vd = sub.add_parser(
        "validate-deliberation",
        help="Validate responses/subtasks, deduplicate evidence, anonymize/lock proposals, or classify disagreement.",
    )
    p_vd.add_argument(
        "--mode",
        required=True,
        choices=(
            "phase1",
            "phase3",
            "arbitrate",
            "action-convergence",
            "anonymize",
            "lock-proposals",
            "verify-lock",
            "classify-disagreement",
            "validate-subtasks",
        ),
    )
    p_vd.add_argument("--input", required=True, help="JSON payload string, file path, or '-'.")
    p_vd.add_argument("--known-origins", default="", help="Comma-separated known origin_id values (for phase3).")

    p_budget = sub.add_parser("budget", help="Budget status, pre-flight check, reserve, resolve, or reconcile.")
    p_budget_sub = p_budget.add_subparsers(dest="budget_cmd", required=True)
    p_bs = p_budget_sub.add_parser("status")
    p_bs.add_argument("--task-id", required=True)
    p_bc = p_budget_sub.add_parser("check")
    p_bc.add_argument("--task-id", required=True)
    p_bc.add_argument("--model", required=True)
    p_bc.add_argument("--max-input-tokens", type=int, default=None)
    p_bc.add_argument("--max-output-tokens", type=int, default=None)
    p_bc.add_argument("--reasoning-tokens", type=int, default=None)
    p_br = p_budget_sub.add_parser("reserve")
    p_br.add_argument("--reservation-id", default=None)
    p_br.add_argument("--task-id", required=True)
    p_br.add_argument("--model", required=True)
    p_br.add_argument("--reserved-usd", type=float, required=True)
    p_br.add_argument("--call-id", default=None)
    p_br.add_argument("--max-input-tokens", type=int, default=None)
    p_br.add_argument("--max-output-tokens", type=int, default=None)
    p_br.add_argument("--reasoning-tokens", type=int, default=None)
    p_br.add_argument(
        "--bind-pricing",
        action="store_true",
        help="Enforce worst-case pricing check against reserved_usd using active policy pricing.",
    )
    p_bres = p_budget_sub.add_parser("resolve")
    p_bres.add_argument("--reservation-id", required=True)
    p_bres.add_argument("--status", required=True)
    p_bres.add_argument("--settled-usd", type=float, default=None)
    p_bres.add_argument("--task-id", default=None, help="Optional ownership guard: expected task_id.")
    p_bres.add_argument("--call-id", default=None, help="Optional ownership guard: expected call_id.")
    p_brec = p_budget_sub.add_parser("reconcile")
    p_brec.add_argument("--call-id", required=True)
    p_brec.add_argument("--cost-usd", type=float, default=None)
    p_brec.add_argument("--status", default=None)
    p_brec.add_argument("--cost-is-estimated", action=argparse.BooleanOptionalAction, default=None)
    p_brec.add_argument("--input-tokens", type=int, default=None)
    p_brec.add_argument("--output-tokens", type=int, default=None)
    p_brec.add_argument("--reasoning-tokens", type=int, default=None)
    p_brec.add_argument("--cached-tokens", type=int, default=None)
    p_brec.add_argument("--reservation-id", default=None)
    p_brec.add_argument("--reservation-status", default=None)
    p_brec.add_argument("--notes", default=None)

    p_rec = sub.add_parser("record", help="Record call, outcome, or stage-level attribution.")
    p_rec_sub = p_rec.add_subparsers(dest="record_cmd", required=True)
    p_rc = p_rec_sub.add_parser("call")
    p_rc.add_argument("--input", required=True, help="Call JSON string, file path, or '-'.")
    p_ro = p_rec_sub.add_parser("outcome")
    p_ro.add_argument("--input", required=True, help="Outcome JSON string, file path, or '-'.")
    p_ra = p_rec_sub.add_parser("attribution")
    p_ra.add_argument("--input", required=True, help="Attribution JSON string, file path, or '-'.")

    p_hist = sub.add_parser("history", help="List recent tasks with outcomes.")
    p_hist.add_argument("--task-class", default=None)
    p_hist.add_argument("--limit", type=int, default=20)

    sub.add_parser("capabilities", help="Show calibrated per-model capability profiles.")
    models_parser = sub.add_parser("models", help="Read historical model observations, not live inventory.")
    view = models_parser.add_mutually_exclusive_group()
    view.add_argument("--health", action="store_true")
    view.add_argument("--performance", action="store_true")
    view.add_argument("--rank", action="store_true", help="Show full multi-dimensional rankings across all known/candidate models.")
    view.add_argument("--funnel", action="store_true", help="Show model selection funnel excluding synthetic tasks (read-only).")
    models_parser.add_argument("--models", default="", help="Optional comma-separated candidate model IDs for --rank/--funnel.")
    models_parser.add_argument("--task-class", default=None, help="Optional task_class filter for --funnel.")
    models_parser.add_argument("--role", default=None, help="Optional role filter for --funnel call counts.")
    models_parser.add_argument("--input-tokens", type=int, default=20000, help="Reference input tokens for price ranking (default: 20000).")
    models_parser.add_argument("--output-tokens", type=int, default=4000, help="Reference output tokens for price ranking (default: 4000).")
    models_sub = models_parser.add_subparsers(dest="models_cmd", required=False)
    p_mprof = models_sub.add_parser("profile", help="Show fused benchmark + local verified profile for a model (read-only).")
    p_mprof.add_argument("--model", required=True, help="Exact model ID.")
    p_mprof.add_argument("--task-class", default=None, help="Optional task class to focus benchmark prior.")
    p_mprof.add_argument("--role", default=None, help="Optional role filter for local outcomes.")
    p_mprof.add_argument("--prior-strength", type=float, default=15.0, help="Bayesian shrinkage prior strength (default: 15.0).")
    p_mprof.add_argument("--harness", default=None, help="Optional benchmark harness filter.")
    p_mrec = models_sub.add_parser("recommend", help="Rank candidates by expected total completion cost (read-only).")
    p_mrec.add_argument("--task-class", required=True, help="CAR task_class.")
    p_mrec.add_argument("--role", default="executor", help="Target agent role (default: executor).")
    p_mrec.add_argument("--models", default="", help="Optional comma-separated candidate model IDs.")
    p_mrec.add_argument("--mode", choices=("auto", "economy", "balanced", "quality", "speed"), default="auto")
    p_mrec.add_argument("--est-input", type=int, default=20000, help="Estimated input tokens (default: 20000).")
    p_mrec.add_argument("--est-output", type=int, default=4000, help="Estimated output tokens (default: 4000).")
    p_mrec.add_argument("--min-score", type=float, default=None, help="Optional minimum fused score (0-100).")
    p_mrec.add_argument("--prior-strength", type=float, default=15.0, help="Bayesian shrinkage prior strength (default: 15.0).")
    p_mrec.add_argument("--harness", default=None, help="Optional benchmark harness filter.")

    p_eval = sub.add_parser("evaluate", help="Compute metrics, experiment comparison, or attribution summary.")
    p_eval.add_argument("--mode", choices=("metrics", "experiments", "attributions"), default="metrics")
    p_eval.add_argument("--task-class", default=None)
    p_eval.add_argument("--group", default=None)

    sub.add_parser("diagnose", help="Run offline failure-mode diagnosis on the ledger.")

    p_sh = sub.add_parser("shadow", help="Compare active policy against a candidate policy in shadow mode.")
    p_sh.add_argument("--input", required=True, help="Task JSON string, file path, or '-'.")
    p_sh.add_argument("--candidate-version", required=True)
    p_sh.add_argument("--models", default="")
    p_sh.add_argument("--record", action="store_true")

    p_pol = sub.add_parser("policy", help="Inspect, propose, gate, activate, or roll back policy versions.")
    p_pol_sub = p_pol.add_subparsers(dest="policy_cmd", required=True)
    p_pol_sub.add_parser("show")
    p_pol_sub.add_parser("list")
    p_pp = p_pol_sub.add_parser("propose")
    p_pp.add_argument("--version", required=True)
    p_pp.add_argument("--description", required=True)
    p_pp.add_argument("--updates", required=True, help="JSON dict of tunable field updates.")
    p_pp.add_argument("--system-mode", choices=("observe", "assist", "adaptive"), default=None)
    p_pa = p_pol_sub.add_parser("activate")
    p_pa.add_argument("--version", required=True)
    p_pa.add_argument("--cooldown-hours", type=float, default=None)
    p_pa.add_argument("--force-cooldown-override", action="store_true")
    p_prb = p_pol_sub.add_parser("rollback")
    p_prb.add_argument("--to-version", required=True)
    p_prb.add_argument("--reason", required=True)
    p_psp = p_pol_sub.add_parser(
        "set-pricing",
        help="Explicit operator-initiated pricing table update (creates a versioned active policy without altering guardrails or tunable rules).",
    )
    p_psp.add_argument("--version", required=True, help="New policy version identifier (must not already exist).")
    p_psp.add_argument("--pricing", required=True, help="JSON file path or inline JSON object for the pricing block.")
    p_psp.add_argument("--description", default="", help="Optional description for this pricing update.")
    p_psp.add_argument(
        "--merge",
        action="store_true",
        help="Merge provided pricing.models into the current active pricing.models instead of replacing them.",
    )
    p_pst = p_pol_sub.add_parser(
        "set-tiers",
        help="Explicit operator-initiated tunable.model_tiers update (creates a versioned active policy without altering guardrails, pricing, or other tunable rules).",
    )
    p_pst.add_argument("--version", required=True, help="New policy version identifier (must not already exist).")
    p_pst.add_argument(
        "--tiers",
        required=True,
        help="JSON file path or inline JSON object mapping flagship/balanced/fast to model ID lists.",
    )
    p_pst.add_argument("--description", default="", help="Optional description for this model_tiers update.")
    p_prd = p_pol_sub.add_parser(
        "set-role-denylist",
        help="Explicit operator-initiated tunable.role_denylist update (forbid specific models from specific roles without altering other rules).",
    )
    p_prd.add_argument("--version", required=True, help="New policy version identifier (must not already exist).")
    p_prd.add_argument(
        "--denylist",
        required=True,
        help="JSON file path or inline JSON object mapping model_id to list of forbidden role names.",
    )
    p_prd.add_argument("--description", default="", help="Optional description for this role_denylist update.")
    p_pam = p_pol_sub.add_parser(
        "set-autonomy-mode",
        help="Explicit operator-initiated tunable.autonomy_mode update (conservative, balanced, or autonomous).",
    )
    p_pam.add_argument("--version", required=True, help="New policy version identifier (must not already exist).")
    p_pam.add_argument("--mode", required=True, choices=AUTONOMY_MODES, help="Autonomy mode to activate.")
    p_pam.add_argument("--description", default="", help="Optional description for this autonomy_mode update.")
    p_pg = p_pol_sub.add_parser("gate")
    p_pg.add_argument("--candidate-version", required=True)
    p_pg.add_argument("--baseline-heldout", default=None)
    p_pg.add_argument("--candidate-heldout", default=None)
    p_pg.add_argument("--baseline-group", default=None)
    p_pg.add_argument("--candidate-group", default=None)
    p_pg.add_argument("--min-samples", type=int, default=10)
    p_pg.add_argument(
        "--no-enforce-version-binding",
        action="store_true",
        help="Disable strict policy_version matching when gating by ledger experiment groups.",
    )

    p_replay = sub.add_parser(
        "replay",
        help="Offline historical replay comparing baseline and candidate policies (zero paid calls).",
    )
    p_replay.add_argument(
        "--baseline",
        default="active",
        help="Baseline policy version, policy JSON path, or 'active' (default: active).",
    )
    p_replay.add_argument(
        "--candidate",
        required=True,
        help="Candidate policy version or policy JSON path.",
    )
    p_replay.add_argument("--models", default="", help="Optional comma-separated model IDs override.")
    p_replay.add_argument("--limit", type=int, default=200)
    p_replay.add_argument(
        "--mode",
        choices=("historical_replay", "current_policy_replay"),
        default="historical_replay",
        help="Replay using recorded decision snapshots (historical_replay) or current profiles (current_policy_replay).",
    )

    sub.add_parser(
        "fault-test",
        help="Run deterministic local fault-injection suite in an isolated temporary directory.",
    )

    p_exp = sub.add_parser(
        "experiment",
        help="Manage SQLite-persisted resumable controlled experiment runs (groups A-F).",
    )
    p_exp_sub = p_exp.add_subparsers(dest="experiment_cmd", required=True)
    p_exp_create = p_exp_sub.add_parser("create")
    p_exp_create.add_argument("--run-id", default=None)
    p_exp_create.add_argument("--name", required=True)
    p_exp_create.add_argument("--cases", required=True, help="JSON list of cases, file path, or '-'.")
    p_exp_create.add_argument("--groups", default="A,B,C,D", help="Comma-separated experiment groups (A-F).")
    p_exp_create.add_argument("--budget-usd", type=float, default=None)
    p_exp_create.add_argument("--config", default=None, help="Optional JSON dict of experiment config.")
    p_exp_list = p_exp_sub.add_parser("list")
    p_exp_list.add_argument("--limit", type=int, default=50)
    p_exp_status = p_exp_sub.add_parser("status")
    p_exp_status.add_argument("--run-id", required=True)
    p_exp_status.add_argument("--item-status", default=None)
    p_exp_sum = p_exp_sub.add_parser("summary")
    p_exp_sum.add_argument("--run-id", required=True)
    p_exp_res = p_exp_sub.add_parser(
        "resume",
        help="Resume an experiment run using an offline JSON result bundle (no network or code execution).",
    )
    p_exp_res.add_argument("--run-id", required=True)
    p_exp_res.add_argument(
        "--results",
        required=True,
        help="JSON list of result dicts (with case_id, experiment_group) or dict keyed by 'case_id:group', file path, or '-'.",
    )
    p_exp_res.add_argument("--max-retries", type=int, default=1)
    p_exp_rec = p_exp_sub.add_parser(
        "reconcile",
        help="Reconcile a 'running' or 'cost_unreconciled' experiment item atomically.",
    )
    p_exp_rec.add_argument("--run-id", required=True)
    p_exp_rec.add_argument("--case-id", required=True)
    p_exp_rec.add_argument("--group", required=True)
    p_exp_rec.add_argument(
        "--outcome",
        required=True,
        choices=("completed", "not_started", "still_unknown"),
    )
    p_exp_rec.add_argument("--actual-cost-usd", type=float, default=None)
    p_exp_rec.add_argument("--reserved-usd", type=float, default=None)
    p_exp_rec.add_argument("--success", default=None, help="Optional boolean: true/false/1/0/yes/no.")
    p_exp_rec.add_argument("--latency-ms", type=int, default=None)
    p_exp_rec.add_argument("--protocol-violation", action="store_true")
    p_exp_rec.add_argument("--error-message", default=None)
    p_exp_rec.add_argument("--result", default=None, help="Optional JSON object, file path, or '-'.")
    p_exp_rec.add_argument("--task-id", default=None)

    p_wf = sub.add_parser(
        "workflow",
        help="Persist and step through deliberation protocol state machine via SQLite checkpoints.",
    )
    p_wf_sub = p_wf.add_subparsers(dest="workflow_cmd", required=True)
    p_wf_start = p_wf_sub.add_parser("start")
    p_wf_start.add_argument("--input", required=True, help="Task JSON string, file path, or '-'.")
    p_wf_next = p_wf_sub.add_parser("next")
    p_wf_next.add_argument("--task-id", required=True)
    p_wf_submit = p_wf_sub.add_parser("submit")
    p_wf_submit.add_argument("--task-id", required=True)
    p_wf_submit.add_argument(
        "--stage",
        required=True,
        help="Stage name: d0_skip, phase1, phase2, tool_verify, phase3, phase4, failed.",
    )
    p_wf_submit.add_argument("--input", default="{}", help="Stage payload JSON string, file path, or '-'.")
    p_wf_submit.add_argument("--reason", default=None)
    p_wf_submit.add_argument("--has-new-evidence", action="store_true")
    p_wf_ver = p_wf_sub.add_parser("verify")
    p_wf_ver.add_argument("--task-id", required=True)
    p_wf_ver.add_argument("--status", required=True, choices=("pass", "partial", "fail", "unverified"))
    p_wf_ver.add_argument("--verification-type", default="manual")
    p_wf_ver.add_argument("--summary", default="")
    p_wf_ver.add_argument("--evidence-ref", default=None)
    p_wf_resolve = p_wf_sub.add_parser(
        "resolve",
        help="Explicitly resolve an open disagreement on a non-terminal workflow (invalidates prior verification).",
    )
    p_wf_resolve.add_argument("--task-id", required=True)
    p_wf_resolve.add_argument("--disagreement-id", required=True)
    p_wf_resolve.add_argument("--resolution", required=True)
    p_wf_resolve.add_argument(
        "--evidence-ref",
        dest="evidence_refs",
        action="append",
        required=True,
        help="Repeatable non-empty evidence reference string.",
    )
    p_wf_resolve.add_argument("--resolved-by", default="operator")
    p_wf_resolve.add_argument(
        "--user-confirmation-ref",
        default=None,
        help="Required when resolving a goal_or_risk_preference disagreement.",
    )
    p_wf_fin = p_wf_sub.add_parser("finalize")
    p_wf_fin.add_argument("--task-id", required=True)
    p_wf_fin.add_argument("--summary", default="")
    p_wf_fin.add_argument("--dissent", default="", help="Optional comma-separated preserved dissent notes.")
    p_wf_fin.add_argument("--allow-unverified", action="store_true")
    p_wf_res = p_wf_sub.add_parser("resume")
    p_wf_res.add_argument("--task-id", required=True)

    p_recov = sub.add_parser("recover", help="Audit ledger integrity, unfinished tasks, and error actions.")
    p_recov.add_argument("--error-kind", default=None)
    p_recov.add_argument("--budget-mode", default="controlled")

    p_migrate = sub.add_parser(
        "migrate",
        help="Back up and migrate known legacy ledger schemas atomically.",
    )
    p_migrate.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect schema and report planned migrations without writing files or backups.",
    )
    p_migrate.add_argument(
        "--backup-dir",
        default=None,
        help="Directory for pre-migration SQLite backups (default: <data-dir>/backups).",
    )

    p_experience = sub.add_parser(
        "experience",
        help="Record or summarize lightweight experience observations keyed by event-id (no budget impact).",
    )
    p_experience_sub = p_experience.add_subparsers(dest="experience_cmd", required=True)
    p_experience_add = p_experience_sub.add_parser(
        "add",
        help="Record one experience observation; retrying with the same --event-id is idempotent.",
    )
    p_experience_add.add_argument(
        "--event-id",
        required=True,
        help="32-char lowercase hex ID, one per independent work item; reuse the same value on retry.",
    )
    p_experience_add.add_argument("--task-class", required=True, choices=TASK_CLASSES)
    p_experience_add.add_argument("--role", required=True, choices=AGENT_ROLES)
    p_experience_add.add_argument(
        "--model",
        default="unknown",
        help="Exact requested model ID (Unicode letters/digits with . _ : / - separators), or 'unknown' (default).",
    )
    p_experience_add.add_argument("--verification", required=True, choices=OUTCOME_STATUSES)
    p_experience_add.add_argument("--duration-ms", type=int)
    p_experience_add.add_argument("--duration-source", choices=EXPERIENCE_DURATION_SOURCES)
    p_experience_add.add_argument("--timeout", action="store_true", default=None)
    p_experience_add.add_argument("--retry-count", type=int)
    p_experience_add.add_argument("--complexity", choices=EXPERIENCE_COMPLEXITY_LEVELS)
    p_experience_add.add_argument("--verification-source", choices=EXPERIENCE_VERIFICATION_SOURCES)
    p_experience_add.add_argument("--error-kind", choices=EXPERIENCE_ERROR_KINDS)
    p_experience_add.add_argument("--context-bucket", choices=EXPERIENCE_CONTEXT_BUCKETS)
    p_experience_sub.add_parser("summary", help="Aggregate experience counts by model, task class, and role.")

    p_sample = sub.add_parser(
        "sample",
        help="Atomically record a structured work item, its call attempts, outcome, and gated attributions.",
    )
    p_sample_sub = p_sample.add_subparsers(dest="sample_cmd", required=True)
    p_sample_begin = p_sample_sub.add_parser("begin", help="Register a pending sample checkpoint before work/dispatch finishes.")
    p_sample_begin.add_argument("--input", required=True, help="JSON object with task, optional expected_attempts, known_attempt_ids, autonomy_decision_ids.")
    p_sample_pending = p_sample_sub.add_parser("pending", help="List unclosed pending sample checkpoints (read-only).")
    p_sample_pending.add_argument("--stale-seconds", type=int, default=3600, help="Mark checkpoints older than this as stale (default: 3600).")
    p_sample_rec = p_sample_sub.add_parser("record")
    p_sample_rec.add_argument("--expected-attempts", type=int, help="Validate final sample count including one orchestrator and require an outcome.")
    p_sample_rec.add_argument("--require-autonomy-resolved", action="store_true", help="Fail closed if any linked autonomy decision is missing or unverified.")
    p_sample_rec.add_argument("--input", required=True, help="Sample JSON string, file path, or '-'.")

    p_tel = sub.add_parser(
        "telemetry",
        help="Import, inspect, and reconcile local Zed host telemetry logs (privacy-safe metadata only).",
    )
    p_tel_sub = p_tel.add_subparsers(dest="telemetry_cmd", required=True)
    p_tel_imp = p_tel_sub.add_parser("import", help="Import allow-listed metadata from Zed telemetry.log into the ledger.")
    p_tel_imp.add_argument("--source", default="", help="Optional path to telemetry.log (defaults to local Zed log).")
    p_tel_imp.add_argument("--dry-run", action="store_true", help="Parse and summarize without writing to the ledger.")
    p_tel_sub.add_parser("status", help="Summarize imported host telemetry and thread linkage (read-only).")
    p_tel_rec = p_tel_sub.add_parser("reconcile", help="Link host telemetry threads to CAR tasks/calls and optionally fill NULL telemetry fields.")
    p_tel_rec.add_argument("--link", action="append", default=[], help="Explicit link in format thread_id:task_id or thread_id:task_id:call_id (repeatable).")
    p_tel_rec.add_argument("--enrich", action="store_true", help="Fill NULL token/cached/turn_time_ms fields on explicitly linked calls (never overwrites or fabricates cost).")


    p_intel = sub.add_parser(
        "intelligence",
        help="Model Intelligence: auto-discovery, dual-track pricing, benchmarks, and fusion status.",
    )
    p_intel_sub = p_intel.add_subparsers(dest="intelligence_cmd", required=True)
    p_intel_sub.add_parser("status", help="Inspect registered models, pricing freshness/locks, and benchmark coverage (read-only).")
    p_intel_sub.add_parser("discover", help="Discover models from active policy, ledger calls, and imported Zed telemetry.")
    p_intel_ref = p_intel_sub.add_parser("refresh", help="Sync policy pricing, discover models, and optionally fetch online price sources.")
    p_intel_ref.add_argument("--online", action="store_true", help="Allow HTTPS fetch from structured price sources.")
    p_intel_ref.add_argument("--sources", default="openrouter,litellm", help="Comma-separated sources (default: openrouter,litellm).")
    p_intel_ref.add_argument("--provider-url", default="", help="Optional custom HTTPS provider pricing endpoint.")
    p_intel_ref.add_argument("--provider-name", default="provider_api", help="Source label for custom provider API.")
    p_intel_ref.add_argument("--all-models", action="store_true", help="Ingest all upstream models instead of filtering to known/aliased models.")
    p_intel_ref.add_argument("--force", action="store_true", help="Bypass unchanged-value dedupe and anomaly guardrails.")
    p_intel_ref.add_argument("--dry-run", action="store_true", help="Preview fetched matches without writing to the ledger.")
    p_intel_ref.add_argument("--if-stale", action="store_true", help="Only fetch online when an unlocked price is expired or no reference price exists.")
    p_intel_map = p_intel_sub.add_parser(
        "map",
        help="Explicitly set or clear human-confirmed upstream_model/canonical_alias mapping for a model.",
    )
    p_intel_map.add_argument("--model", required=True, help="Local model ID to map.")
    p_intel_map.add_argument("--upstream-model", default=None, help="Explicit upstream model ID for reference price/benchmark lookup (pass '' to clear).")
    p_intel_map.add_argument("--canonical-alias", default=None, help="Optional canonical alias ID (pass '' to clear).")
    p_intel_map.add_argument("--provider", default=None, help="Optional provider label override (pass '' to clear/keep).")
    p_intel_map.add_argument("--notes", default="", help="Optional mapping note (must not contain secrets).")
    p_intel_cand = p_intel_sub.add_parser(
        "candidates",
        help="Preview candidate upstream pricing keys per model (strictly read-only, advisory only).",
    )
    p_intel_cand.add_argument("--online", action="store_true", help="Allow HTTPS fetch from structured price sources.")
    p_intel_cand.add_argument("--sources", default="openrouter,litellm", help="Comma-separated sources (default: openrouter,litellm).")
    p_intel_cand.add_argument("--provider-url", default="", help="Optional custom HTTPS provider pricing endpoint.")
    p_intel_cand.add_argument("--provider-name", default="provider_api", help="Source label for custom provider API.")
    p_intel_cand.add_argument("--model", action="append", default=None, help="Optional model ID to preview (repeatable).")
    p_intel_cand.add_argument("--limit", type=int, default=5, help="Max candidate keys per model (default: 5).")

    p_price = sub.add_parser(
        "pricing",
        help="Dual-track versioned model pricing (channel vs reference) with anomaly/lock guards.",
    )
    p_price_sub = p_price.add_subparsers(dest="pricing_cmd", required=True)
    p_price_set = p_price_sub.add_parser("set", help="Record a new versioned price entry for a model.")
    p_price_set.add_argument("--model", required=True, help="Exact model ID.")
    p_price_set.add_argument("--track", choices=("channel", "reference"), required=True)
    p_price_set.add_argument("--input", required=True, help="Price JSON string, file path, or '-'.")
    p_price_set.add_argument("--priority", default="P2", help="Evidence priority P0-P6 (default: P2).")
    p_price_set.add_argument("--source", default="manual", help="Source label (default: manual).")
    p_price_set.add_argument("--lock", action="store_true", help="Lock this price against automatic overwrites.")
    p_price_set.add_argument("--force", action="store_true", help="Override lock/conflict/jump quarantine guards.")
    p_price_ref = p_price_sub.add_parser("refresh", help="Refresh pricing from policy and optional structured HTTPS sources.")
    p_price_ref.add_argument("--online", action="store_true", help="Allow HTTPS fetch from structured price sources.")
    p_price_ref.add_argument("--sources", default="openrouter,litellm", help="Comma-separated sources (default: openrouter,litellm).")
    p_price_ref.add_argument("--provider-url", default="", help="Optional custom HTTPS provider pricing endpoint.")
    p_price_ref.add_argument("--provider-name", default="provider_api", help="Source label for custom provider API.")
    p_price_ref.add_argument("--all-models", action="store_true", help="Ingest all upstream models instead of filtering to known/aliased models.")
    p_price_ref.add_argument("--force", action="store_true")
    p_price_ref.add_argument("--dry-run", action="store_true")
    p_price_ref.add_argument("--if-stale", action="store_true", help="Only fetch online when an unlocked price is expired or no reference price exists.")
    p_price_hist = p_price_sub.add_parser("history", help="List immutable versioned price history (read-only).")
    p_price_hist.add_argument("--model", default=None)
    p_price_hist.add_argument("--track", choices=("channel", "reference"), default=None)
    p_price_hist.add_argument("--limit", type=int, default=100)
    p_price_diff = p_price_sub.add_parser("diff", help="Diff latest two versions on a track, or channel vs reference (read-only).")
    p_price_diff.add_argument("--model", required=True)
    p_price_diff.add_argument("--track", choices=("channel", "reference"), default=None)
    p_price_rb = p_price_sub.add_parser("rollback", help="Append a new active price version restoring a previous version.")
    p_price_rb.add_argument("--model", required=True)
    p_price_rb.add_argument("--track", choices=("channel", "reference"), required=True)
    p_price_rb.add_argument("--version", type=int, required=True)
    p_price_ap = p_price_sub.add_parser("approve", help="Approve a pending_review or quarantined price version as active.")
    p_price_ap.add_argument("--model", required=True)
    p_price_ap.add_argument("--track", choices=("channel", "reference"), required=True)
    p_price_ap.add_argument("--version", type=int, required=True)
    p_price_est = p_price_sub.add_parser("estimate", help="Compute deterministic tiered USD cost breakdown (read-only).")
    p_price_est.add_argument("--model", required=True)
    p_price_est.add_argument("--input-tokens", type=int, default=0)
    p_price_est.add_argument("--output-tokens", type=int, default=0)
    p_price_est.add_argument("--cache-read", type=int, default=0)
    p_price_est.add_argument("--cache-write", type=int, default=0)
    p_price_est.add_argument("--reasoning", type=int, default=0)

    p_bench = sub.add_parser(
        "benchmarks",
        help="Multi-source model benchmark records (deduplicated & harness-isolated).",
    )
    p_bench_sub = p_bench.add_subparsers(dest="benchmarks_cmd", required=True)
    p_bench_imp = p_bench_sub.add_parser("import", help="Import benchmark JSON array (or {records:[...]}).")
    p_bench_imp.add_argument("--input", required=True, help="JSON string, file path, or '-'.")
    p_bench_ref = p_bench_sub.add_parser("refresh", help="Check benchmark staleness, ingest a snapshot JSON, or fetch online benchmarks.")
    p_bench_ref.add_argument("--input", default="", help="Optional benchmark snapshot JSON string/file/'-'.")
    p_bench_ref.add_argument("--stale-days", type=int, default=7)
    p_bench_ref.add_argument("--online", action="store_true", help="Fetch benchmarks from online public sources (SWE-bench, LiveBench).")
    p_bench_ref.add_argument("--sources", default="swe_bench,livebench", help="Comma-separated online benchmark sources (default: swe_bench,livebench).")
    p_bench_ref.add_argument("--dry-run", action="store_true", help="Preview online/offline refresh without writing to the ledger.")
    p_bench_ref.add_argument("--release", default="", help="Optional LiveBench release date (YYYY-MM-DD); auto-discovered if omitted.")
    p_bench_ref.add_argument("--all-models", action="store_true", help="Also store unmatched (non-ambiguous) benchmark labels as reference_only.")
    p_bench_ref.add_argument("--harness", default=None, help="Optional agent harness filter for benchmark records.")
    p_bench_cmp = p_bench_sub.add_parser("compare", help="Compare normalized scores without mixing harnesses (read-only).")
    p_bench_cmp.add_argument("--dimension", default=None)
    p_bench_cmp.add_argument("--models", default="")
    p_bench_cmp.add_argument("--harness", default=None)

    p_sampling = sub.add_parser(
        "sampling",
        help="Inspect sampling pipeline health, timing coverage, and attribution gaps.",
    )
    p_sampling_sub = p_sampling.add_subparsers(dest="sampling_cmd", required=True)
    p_sampling_health = p_sampling_sub.add_parser("health")
    p_sampling_health.add_argument("--models", default="", help="Optional comma-separated live model IDs to compute coverage and alias hints.")

    p_auto = sub.add_parser(
        "autonomy",
        help="Autonomous Decision Gate (A0-A4): classify whether to verify, decide, review, deliberate, or ask the user.",
    )
    p_auto_sub = p_auto.add_subparsers(dest="autonomy_cmd", required=True)
    p_auto_dec = p_auto_sub.add_parser("decide", help="Classify a decision point into A0-A4 (read-only).")
    p_auto_dec.add_argument("--input", required=True, help="Decision JSON string, file path, or '-'.")
    p_auto_dec.add_argument(
        "--models",
        default="",
        help="Optional comma-separated exact native model IDs to suggest eligible reviewer/critic models for A2/A3.",
    )
    p_auto_rec = p_auto_sub.add_parser("record", help="Record an autonomous decision outcome in the ledger.")
    p_auto_rec.add_argument("--input", required=True, help="Decision outcome JSON string, file path, or '-'.")
    p_auto_sub.add_parser("stats", help="Aggregate autonomy decision metrics from the ledger (read-only).")

    p_aud = sub.add_parser("export-audit", help="Export recent audit events.")
    p_aud.add_argument("--limit", type=int, default=50)

    return parser


def _build_telemetry_lag_report(
    parsed: Dict[str, Any],
    *,
    ledger_total_events: int,
    pending_import_events: int,
    unmatched_threads_count: int,
) -> Tuple[Dict[str, int], List[str], List[str]]:
    log_total_lines = int(parsed.get("total_lines", 0))
    log_events_parsed = int(parsed.get("events_parsed", 0))
    log_ignored_events = int(parsed.get("ignored_events", 0))
    log_malformed_lines = int(parsed.get("malformed_lines", 0))
    log_non_allowlisted_delta = max(0, log_total_lines - log_events_parsed)
    ledger_total = int(ledger_total_events)
    log_vs_ledger_lines_delta = log_total_lines - ledger_total
    pending_import = max(0, int(pending_import_events))

    telemetry_lag = {
        "log_total_lines": log_total_lines,
        "log_events_parsed": log_events_parsed,
        "log_ignored_events": log_ignored_events,
        "log_malformed_lines": log_malformed_lines,
        "log_non_allowlisted_delta": log_non_allowlisted_delta,
        "ledger_total_events": ledger_total,
        "log_vs_ledger_lines_delta": log_vs_ledger_lines_delta,
        "pending_import_events": pending_import,
    }
    warnings: List[str] = []
    info: List[str] = []
    if pending_import > 0:
        warnings.append(
            f"{pending_import} parsed telemetry event(s) are pending import into the ledger; "
            "run 'car telemetry import' to persist them."
        )
    if log_total_lines > 0 and log_events_parsed == 0:
        warnings.append(
            f"Telemetry log has {log_total_lines} line(s) but 0 allow-listed agent events were parsed "
            f"({log_ignored_events} ignored, {log_malformed_lines} malformed)."
        )
    if log_malformed_lines > 0:
        warnings.append(
            f"Telemetry log contains {log_malformed_lines} malformed line(s) that could not be parsed."
        )
    if log_vs_ledger_lines_delta > 0:
        info.append(
            f"Telemetry log has {log_total_lines} total lines vs {ledger_total} imported event(s) in ledger "
            f"(delta={log_vs_ledger_lines_delta}; {log_ignored_events} non-allowlisted ignored, "
            f"{log_malformed_lines} malformed)."
        )
    if int(unmatched_threads_count) > 0:
        warnings.append(
            f"{int(unmatched_threads_count)} telemetry thread(s) have no linked CAR task; "
            "run 'car telemetry reconcile' to audit coverage."
        )
    return telemetry_lag, warnings, info


def _execute_route_command(
    args: Any,
    policy: Dict[str, Any],
    policy_warning: Optional[str],
    paths: Dict[str, Path],
    ledger: Any = None,
) -> int:
    task = _task_from_dict(_load_json_arg(args.input))
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    route_policy = policy
    intel_injected: Dict[str, str] = {}
    policy_price_models = ((policy.get("pricing") or {}).get("models") or {})
    missing_policy_price = [m for m in models if m not in policy_price_models]
    store_route = ledger.intelligence() if ledger is not None else None
    if (
        missing_policy_price
        and store_route is not None
        and store_route.tables_status().get("model_price_versions")
    ):
        for m in missing_policy_price:
            resolved = store_route.resolve_effective_price(m, policy=policy)
            eff_rec = resolved.get("effective")
            if not isinstance(eff_rec, dict):
                continue
            if eff_rec.get("input_per_1m_usd") is None or eff_rec.get("output_per_1m_usd") is None:
                continue
            intel_injected[m] = str(resolved.get("effective_track"))
    include_scheduler = bool(args.explain or args.record)
    decision = route_task(
        task,
        route_policy,
        available_models=models,
        ledger=ledger,
        include_scheduler=include_scheduler,
    )
    if intel_injected:
        decision.warnings.append(
            "Model intelligence pricing used for unpriced --models entries "
            f"(reference track is upstream list price, not channel billing): {intel_injected}"
        )
    route_snapshot_id: Optional[str] = None
    pending_checkpoint_key: Optional[str] = None
    pending_checkpoint_created: Optional[bool] = None
    if args.record and ledger is not None:
        meta_to_store = dict(task.metadata) if isinstance(task.metadata, dict) else {}
        if decision.decision_snapshot:
            route_snapshot_id = f"rs_{uuid.uuid4().hex[:12]}"
            snap_entry = dict(decision.decision_snapshot)
            snap_entry["route_snapshot_id"] = route_snapshot_id
            snap_entry["recorded_at"] = utc_now_iso()
            meta_to_store["decision_snapshot"] = snap_entry
            meta_to_store["route_snapshots"] = [snap_entry]
        ledger.record_task(
            task_id=task.task_id,
            task_class=task.task_class,
            summary=task.summary,
            risk_level=task.risk_level,
            reversible=task.reversible,
            mode=task.mode,
            budget_mode=task.budget_mode,
            task_budget_usd=decision.budget_plan.get("task_budget_usd"),
            max_calls=int(decision.budget_plan["max_calls"]),
            execution_path=decision.execution_path,
            deliberation_level=decision.deliberation_level,
            policy_version=decision.policy_version,
            system_mode=decision.system_mode,
            candidate_models=decision.candidate_models,
            excluded_models=decision.excluded_models,
            selection_probabilities=decision.selection_probabilities,
            is_exploration=decision.is_exploration,
            metadata=meta_to_store,
        )
        begin_task_payload: Dict[str, Any] = {
            "task_id": task.task_id,
            "task_class": task.task_class,
            "sample_kind": str(meta_to_store.get("sample_kind") or "real"),
        }
        if meta_to_store.get("host_thread_id"):
            begin_task_payload["host_thread_id"] = str(meta_to_store["host_thread_id"])
        try:
            ck = ledger.begin_sample(
                task=begin_task_payload,
                route_snapshot_ids=[route_snapshot_id] if route_snapshot_id else None,
            )
            pending_checkpoint_key = str(ck.get("checkpoint_key"))
            pending_checkpoint_created = bool(ck.get("created"))
        except ValueError as exc:
            decision.warnings.append(f"Pending sample checkpoint skipped: {exc}")
    if args.compact:
        scheduler_info = decision.phase_plan.get("scheduler")
        if isinstance(scheduler_info, dict) and scheduler_info.get("mode") is not None:
            effective_scheduler_mode = scheduler_info.get("mode")
        else:
            configured_sched = str((route_policy.get("tunable") or {}).get("scheduler_mode", "shadow"))
            if configured_sched == "off":
                effective_scheduler_mode = "off"
            elif configured_sched == "active" and decision.system_mode not in ("assist", "adaptive"):
                effective_scheduler_mode = "shadow"
            else:
                effective_scheduler_mode = configured_sched
        raw_coord = decision.phase_plan.get("coordination") if isinstance(decision.phase_plan, dict) else None
        coord_compact: Dict[str, Any] = {}
        if isinstance(raw_coord, dict):
            for ck_key in ("mode", "parallel_safe", "execution_batches", "batch_of", "conflicts", "wait_policy"):
                if ck_key in raw_coord:
                    coord_compact[ck_key] = raw_coord[ck_key]
        out = {
            "task_id": decision.task_id,
            "execution_path": decision.execution_path,
            "execution_allowed": decision.execution_allowed,
            "deliberation_level": decision.deliberation_level,
            "roles": decision.roles,
            "selected_models": decision.selected_models,
            "excluded_models": decision.excluded_models,
            "warnings": decision.warnings,
            "reason": decision.reason,
            "requires_authorization": decision.requires_authorization,
            "budget_mode": decision.budget_plan.get("budget_mode", task.budget_mode),
            "scheduler_mode": effective_scheduler_mode,
            "coordination": coord_compact,
        }
        if route_snapshot_id is not None:
            out["route_snapshot_id"] = route_snapshot_id
        if pending_checkpoint_key is not None:
            out["pending_checkpoint_key"] = pending_checkpoint_key
            out["pending_checkpoint_created"] = pending_checkpoint_created
        if args.explain:
            if isinstance(scheduler_info, dict):
                compact_assignments = [
                    {k: v for k, v in item.items() if k != "options_considered"}
                    for item in (scheduler_info.get("assignments") or [])
                    if isinstance(item, dict)
                ]
                out["explanation"] = {
                    k: v
                    for k, v in scheduler_info.items()
                    if k != "assignments" and k != "options_considered"
                }
                if compact_assignments:
                    out["explanation"]["assignments"] = compact_assignments
            else:
                out["explanation"] = {"status": "not_applicable"}
    else:
        out = decision.to_dict()
        if route_snapshot_id is not None:
            out["route_snapshot_id"] = route_snapshot_id
        if pending_checkpoint_key is not None:
            out["pending_checkpoint_key"] = pending_checkpoint_key
            out["pending_checkpoint_created"] = pending_checkpoint_created
        if intel_injected:
            out["intelligence_pricing_injected"] = intel_injected
        if args.explain:
            out["explanation"] = decision.phase_plan.get("scheduler", {"status": "not_applicable"})
        else:
            for item in out["phase_plan"].get("scheduler", {}).get("assignments", []):
                item.pop("options_considered", None)
    if policy_warning:
        out["policy_warning"] = policy_warning
    return _emit(out, 0 if decision.execution_allowed else 2)


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = _paths(Path(args.data_dir))

    try:
        if args.command == "fault-test":
            report = run_fault_injection_suite()
            return _emit(report, 0 if report.get("all_passed") else 2)

        if args.command == "init":
            for key in ("root", "snapshots", "candidates", "reports"):
                paths[key].mkdir(parents=True, exist_ok=True)
            paths["active_policy"].parent.mkdir(parents=True, exist_ok=True)
            policy = load_default_policy()
            if not paths["active_policy"].exists():
                save_policy_file(policy, paths["active_policy"])
                save_policy_file(policy, paths["snapshots"] / f"policy_{policy['version']}.json")
            with Ledger(paths["db"]) as ledger:
                if ledger.get_policy_version(policy["version"]) is None:
                    ledger.save_policy_version(
                        version=policy["version"],
                        parent_version=None,
                        status="active",
                        policy=policy,
                        description=policy.get("description", ""),
                    )
                ok, integrity = ledger.health_check()
            return _emit({
                "status": "initialized",
                "data_dir": str(paths["root"]),
                "db_path": str(paths["db"]),
                "active_policy_path": str(paths["active_policy"]),
                "ledger_integrity_ok": ok,
                "ledger_integrity_detail": integrity,
            })

        authoritative_version: Optional[str] = None
        authoritative_policy: Optional[Dict[str, Any]] = None
        authoritative_error: Optional[str] = None
        exp_schema_info: Optional[Dict[str, Any]] = None
        if args.command not in ("recover", "migrate") and paths["db"].exists():
            try:
                is_read_only_cmd = (
                    args.command in ("experience", "models")
                    or (args.command == "intelligence" and (args.intelligence_cmd in ("status", "candidates") or (args.intelligence_cmd == "refresh" and args.dry_run)))
                    or (args.command == "pricing" and (args.pricing_cmd in ("history", "diff", "estimate") or (args.pricing_cmd == "refresh" and args.dry_run)))
                    or (args.command == "benchmarks" and (args.benchmarks_cmd == "compare" or (args.benchmarks_cmd == "refresh" and (args.dry_run or (not args.input and not args.online)))))
                    or (args.command == "route" and not args.record)
                )
                with Ledger(paths["db"], read_only=is_read_only_cmd) as auth_ledger:
                    auth = auth_ledger.get_authoritative_policy()
                    if args.command == "experience" and args.experience_cmd == "add":
                        exp_schema_info = auth_ledger.inspect_schema_compatibility()
                if auth is not None:
                    authoritative_version = auth.get("version")
                    authoritative_policy = auth.get("policy")
                    authoritative_error = auth.get("error")
                    if not authoritative_error and authoritative_policy is not None:
                        # Mirror inspect_recovery_state: a structurally invalid authoritative
                        # policy is corruption, not merely "present".
                        val_errors = validate_policy(authoritative_policy)
                        if val_errors:
                            authoritative_error = (
                                "Authoritative SQLite policy failed validation: "
                                + "; ".join(val_errors)
                            )
            except Exception as exc:
                authoritative_error = f"Failed to read authoritative policy from SQLite ledger: {exc}"

        if args.command == "experience" and args.experience_cmd == "summary":
            if not paths["db"].exists():
                return _emit(Ledger.empty_experience_summary())
            with Ledger(paths["db"], read_only=True) as ledger:
                return _emit(ledger.summarize_experiences())

        recovery_commands = {"recover", "migrate", "export-audit", "init", "fault-test"}
        if authoritative_error:
            if args.command not in recovery_commands:
                return _emit({"error": "PolicyError", "detail": authoritative_error}, 2)

        if args.command == "migrate":
            if not paths["db"].exists():
                return _emit(
                    {
                        "error": "LedgerNotInitialized",
                        "message": "Ledger is not initialized; run 'car init' before migrating.",
                        "data_dir": str(paths["root"]),
                        "db_path": str(paths["db"]),
                        "ledger_exists": False,
                    },
                    2,
                )
            with Ledger(paths["db"], read_only=True) as ro_ledger:
                pre_schema = ro_ledger.inspect_schema_compatibility()
            if args.dry_run:
                if pre_schema["schema_status"] == "compatible":
                    return _emit(
                        {
                            "status": "up_to_date",
                            "migrated": False,
                            "dry_run": True,
                            "backup_path": None,
                            "planned_migrations": [],
                            "data_dir": str(paths["root"]),
                            "db_path": str(paths["db"]),
                            "schema": pre_schema,
                        }
                    )
                if pre_schema["schema_status"] == "incompatible":
                    return _emit(
                        {
                            "error": "SchemaIncompatibleError",
                            "message": "; ".join(pre_schema["issues"])
                            or "Ledger schema is incompatible and cannot be auto-migrated.",
                            "dry_run": True,
                            "data_dir": str(paths["root"]),
                            "db_path": str(paths["db"]),
                            "schema": pre_schema,
                        },
                        2,
                    )
                return _emit(
                    {
                        "status": "migration_required",
                        "migrated": False,
                        "dry_run": True,
                        "backup_path": None,
                        "planned_migrations": list(pre_schema["migrations_available"]),
                        "data_dir": str(paths["root"]),
                        "db_path": str(paths["db"]),
                        "schema": pre_schema,
                    }
                )
            if pre_schema["schema_status"] == "compatible":
                return _emit(
                    {
                        "status": "up_to_date",
                        "migrated": False,
                        "dry_run": False,
                        "backup_path": None,
                        "migrations_applied": [],
                        "rows_migrated": 0,
                        "data_dir": str(paths["root"]),
                        "db_path": str(paths["db"]),
                        "schema": pre_schema,
                    }
                )
            if pre_schema["schema_status"] == "incompatible":
                return _emit(
                    {
                        "error": "SchemaIncompatibleError",
                        "message": "; ".join(pre_schema["issues"])
                        or "Ledger schema is incompatible and cannot be auto-migrated.",
                        "data_dir": str(paths["root"]),
                        "db_path": str(paths["db"]),
                        "schema": pre_schema,
                    },
                    2,
                )
            backup_dir = Path(args.backup_dir) if args.backup_dir else None
            with Ledger(paths["db"]) as mig_ledger:
                result = mig_ledger.migrate_schema(backup_dir=backup_dir, dry_run=False)
            result["data_dir"] = str(paths["root"])
            result["db_path"] = str(paths["db"])
            return _emit(result)

        if args.command == "recover":
            if not paths["db"].exists():
                out = {
                    "data_dir": str(paths["root"]),
                    "db_path": str(paths["db"]),
                    "ledger_exists": False,
                    "ledger_missing": True,
                    "ledger_integrity_ok": False,
                    "ledger_integrity_detail": (
                        "Ledger database does not exist; recover did not create or initialize it."
                    ),
                    "authoritative_policy_status": "not_checked",
                    "recovery_required": True,
                    "recommendations": [
                        "Ledger database is missing; run init for a new data directory or "
                        "restore the ledger from backup before continuing."
                    ],
                }
                out["cli_authoritative_policy_status"] = out["authoritative_policy_status"]
                if args.error_kind:
                    out["failure_action"] = classify_failure_action(args.error_kind, args.budget_mode)
                return _emit(out)
            # Diagnosis must not depend on the component being diagnosed: never load/validate the
            # effective policy here, so a corrupted authoritative record still yields a full report.
            # Open read-only so diagnosis cannot create or initialize a database.
            try:
                with Ledger(paths["db"], read_only=True) as rec_ledger:
                    out = inspect_recovery_state(rec_ledger, paths["active_policy"], paths["snapshots"])
            except Exception as exc:
                out = {
                    "ledger_integrity_ok": False,
                    "ledger_integrity_detail": f"unable to complete ledger audit: {exc}",
                    "authoritative_policy_status": "not_checked",
                    "recovery_required": True,
                    "recommendations": [
                        "Check the audit error before resuming paid calls."
                    ],
                }
            out["data_dir"] = str(paths["root"])
            out["db_path"] = str(paths["db"])
            out["cli_authoritative_policy_status"] = out["authoritative_policy_status"]
            if out.get("authoritative_policy_error"):
                out["cli_authoritative_policy_error"] = out["authoritative_policy_error"]
            if args.error_kind:
                out["failure_action"] = classify_failure_action(args.error_kind, args.budget_mode)
            return _emit(out)

        try:
            policy, policy_warning = load_active_or_fallback(
                paths["active_policy"],
                paths["snapshots"],
                authoritative_version=authoritative_version,
                authoritative_policy=authoritative_policy,
            )
        except PolicyError as exc:
            if args.command in recovery_commands:
                policy = load_default_policy()
                policy_warning = str(exc)
            else:
                return _emit({"error": "PolicyError", "detail": str(exc)}, 2)
        if authoritative_error:
            policy_warning = (
                f"{authoritative_error}; {policy_warning}" if policy_warning else authoritative_error
            )

        if args.command == "plan-deliberation":
            task = _task_from_dict(_load_json_arg(args.input))
            gate = decide_autonomy_for_task(
                task,
                policy.get("tunable", {}),
                frozen_guardrails=policy.get("frozen_guardrails", {}),
            )
            plan = decide_deliberation_level(
                task,
                tunable=policy.get("tunable", {}),
                frozen_guardrails=policy.get("frozen_guardrails", {}),
            )
            out = {"task_id": task.task_id, "plan": plan.to_dict(), "autonomy": gate.to_dict()}
            if gate.level == "A4":
                out["blocked"] = True
                out["requires_user_confirmation"] = True
                out["blocking_reason"] = gate.reason
                out["plan"] = {
                    **plan.to_dict(), "level": "D0", "roles": [],
                    "requires_cross_exam_if_divergent": False,
                    "max_cross_exam_rounds": 0, "max_extra_rounds": 0,
                    "reason": gate.reason, "check_first_with_tools": True,
                }
                return _emit(out, 2)
            return _emit(out)

        if args.command == "validate-deliberation":
            payload = _load_json_arg(args.input)
            if args.mode == "phase1":
                rep = validate_phase1_response(payload)
                return _emit(rep.to_dict(), 0 if rep.overall_pass else 2)
            if args.mode == "phase3":
                known = {x.strip() for x in args.known_origins.split(",") if x.strip()} or None
                rep = validate_phase3_response(payload, known_origin_ids=known)
                return _emit(rep.to_dict(), 0 if rep.overall_pass else 2)
            if args.mode == "arbitrate":
                items = [
                    EvidenceItem(
                        evidence_id=e.get("evidence_id", f"ev_{i}"),
                        priority=e["priority"],
                        claim=e["claim"],
                        source=e["source"],
                        origin_id=e.get("origin_id", e["source"]),
                        stance=e.get("stance", "neutral"),
                        participant_id=e.get("participant_id", "unknown"),
                        verified=_parse_bool(e.get("verified"), "verified", default=False),
                    )
                    for i, e in enumerate(payload if isinstance(payload, list) else payload.get("evidence", []))
                ]
                return _emit(arbitrate_evidence(items, frozen_guardrails=policy.get("frozen_guardrails", {})))
            if args.mode == "action-convergence":
                props = payload if isinstance(payload, list) else payload.get("proposals", [])
                allow_short_circuit = bool(
                    policy.get("tunable", {}).get("action_convergence_skips_cross_exam", True)
                )
                return _emit(evaluate_action_convergence(props, allow_short_circuit=allow_short_circuit).to_dict())
            if args.mode == "anonymize":
                props = payload if isinstance(payload, list) else payload.get("proposals", [])
                return _emit({"proposals": anonymize_proposals(props)})
            if args.mode == "lock-proposals":
                props = payload if isinstance(payload, list) else payload.get("proposals", [])
                return _emit(lock_initial_proposals(props))
            if args.mode == "verify-lock":
                if not isinstance(payload, dict) or "lock_record" not in payload or "proposals" not in payload:
                    raise ValueError("verify-lock input must be a JSON object with 'lock_record' and 'proposals'.")
                valid, errors = verify_initial_proposals_lock(payload["lock_record"], payload["proposals"])
                return _emit({"valid": valid, "errors": errors}, 0 if valid else 2)
            if args.mode == "classify-disagreement":
                props = payload if isinstance(payload, list) else payload.get("proposals", [])
                return _emit(classify_disagreement(props))
            if args.mode == "validate-subtasks":
                subtasks = (
                    payload
                    if isinstance(payload, list)
                    else (payload.get("subtasks") if isinstance(payload, dict) else None)
                )
                errors = validate_subtasks_proposal(subtasks)
                return _emit({"valid": not errors, "errors": errors}, 0 if not errors else 2)

        if args.command == "autonomy" and args.autonomy_cmd == "stats":
            if not paths["db"].exists():
                return _emit(build_autonomy_stats([]))
            with Ledger(paths["db"], read_only=True) as ledger:
                return _emit(ledger.summarize_autonomy_decisions())

        if args.command == "autonomy" and args.autonomy_cmd == "decide":
            payload = _load_json_arg(args.input)
            if not isinstance(payload, dict):
                raise TaskInputError("autonomy decide input must be a JSON object")
            cfg = policy.get("tunable") or {}
            guardrails = policy.get("frozen_guardrails") or {}
            has_auth = _parse_bool(payload.get("has_authorization", False), "has_authorization")
            scope_verified = _parse_bool(
                payload.get("authorization_scope_verified", False), "authorization_scope_verified"
            )
            has_conv = _parse_bool(
                payload.get("has_project_convention", False), "has_project_convention"
            )
            has_biz_doc = _parse_bool(
                payload.get("has_business_doc_evidence", False), "has_business_doc_evidence"
            )
            reversible = _parse_bool(payload.get("reversible", True), "reversible")
            side_effect_level = str(payload.get("side_effect_level", "read_only"))
            req_auth = _parse_bool(payload.get("requires_authorization", False), "requires_authorization")
            det_sufficient = _parse_bool(
                payload.get("deterministic_check_sufficient", False), "deterministic_check_sufficient"
            )
            mat_unc = _parse_bool(payload.get("material_uncertainty", False), "material_uncertainty")
            disagree = _parse_bool(payload.get("existing_disagreement", False), "existing_disagreement")
            user_delib = _parse_bool(
                payload.get("user_requested_deliberation", False), "user_requested_deliberation"
            )
            disjoint = _parse_optional_bool(payload.get("subtasks_disjoint"), "subtasks_disjoint")
            unblocked_auth = _parse_optional_bool(
                payload.get("unblocked_subtasks_authorized"), "unblocked_subtasks_authorized"
            )
            raw_task_class = payload.get("task_class")
            task_class_opt = str(raw_task_class) if raw_task_class is not None else None
            if task_class_opt is not None and task_class_opt not in TASK_CLASSES:
                raise TaskInputError(f"invalid task_class: {task_class_opt!r}; allowed: {', '.join(TASK_CLASSES)}")
            decision = classify_autonomy_decision(
                decision_type=str(payload.get("decision_type", "technical_choice")),
                risk_level=str(payload.get("risk_level", "medium")),
                reversible=reversible,
                side_effect_level=side_effect_level,
                requires_authorization=req_auth,
                has_authorization=has_auth,
                authorization_scope_verified=scope_verified,
                deterministic_check_sufficient=det_sufficient,
                has_project_convention=has_conv,
                has_business_doc_evidence=has_biz_doc,
                material_uncertainty=mat_unc,
                existing_disagreement=disagree,
                user_requested_deliberation=user_delib,
                autonomy_mode=payload.get("autonomy_mode") or cfg.get("autonomy_mode", "balanced"),
                independent_subtasks=int(payload.get("independent_subtasks", 1) or 1),
                subtasks_disjoint=disjoint,
                unblocked_subtasks_authorized=unblocked_auth,
                task_class=task_class_opt,
                frozen_guardrails=guardrails,
                target_environment=payload.get("target_environment"),
                production_impact=payload.get("production_impact", False),
                production_action_types=payload.get("production_action_types"),
                action_kinds=payload.get("action_kinds"),
                required_scope=payload.get("required_scope"),
                authorized_scope=payload.get("authorized_scope"),
            )
            out: Dict[str, Any] = decision.to_dict()
            out["policy_version"] = str(policy.get("version", "v1"))
            avail = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else []
            if decision.recommended_roles and avail:
                if task_class_opt is not None:
                    synth_task_class = task_class_opt
                elif decision.recommended_roles == ["reviewer", "verifier"]:
                    synth_task_class = "conflict_resolution"
                elif decision.deliberation_level == "D3":
                    synth_task_class = "high_impact_decision"
                elif decision.decision_type == "architecture_tradeoff" or decision.level == "A3":
                    synth_task_class = "arch_decision"
                else:
                    synth_task_class = "standard_bugfix"
                synth_task = TaskSpec(
                    task_id=str(payload.get("task_id") or f"auto-{uuid.uuid4().hex[:8]}"),
                    task_class=synth_task_class,
                    risk_level=str(payload.get("risk_level", "medium")),
                    reversible=reversible,
                    side_effect_level=side_effect_level,
                    material_uncertainty=mat_unc,
                    existing_disagreement=disagree,
                    deterministic_check_sufficient=det_sufficient,
                    user_requested_deliberation=user_delib,
                    independent_subtasks=int(payload.get("independent_subtasks", 1) or 1),
                    metadata={
                        "decision_type": decision.decision_type,
                        "requires_authorization": req_auth,
                        "has_authorization": has_auth,
                        "authorization_scope_verified": scope_verified,
                        "has_project_convention": has_conv,
                        "has_business_doc_evidence": has_biz_doc,
                        "subtasks_disjoint": disjoint,
                        "unblocked_subtasks_authorized": unblocked_auth,
                    },
                )
                route_policy = {**policy, "tunable": {**cfg, "autonomy_mode": decision.autonomy_mode}}
                routed = route_task(synth_task, route_policy, available_models=avail)
                assignments = routed.decision_snapshot["role_assignments"]
                pairs = [(role, model) for role, model in assignments if model and role in decision.recommended_roles]
                missing = [role for role in decision.recommended_roles if role not in {r for r, _ in pairs}]
                out["execution_allowed"] = routed.execution_allowed and not missing and (
                    routed.deliberation_level == decision.deliberation_level
                )
                out["suggested_models"] = pairs if out["execution_allowed"] else []
                if not out["execution_allowed"]:
                    out["proposed_models"] = pairs
                    out["blocking_reason"] = routed.reason
                if missing:
                    out["unassigned_roles"] = missing
                out["routing_warnings"] = routed.warnings
            if decision.level == "A4":
                out["execution_allowed"] = False
            return _emit(out, 2 if decision.level == "A4" or out.get("execution_allowed") is False else 0)

        if args.command == "sampling" and args.sampling_cmd == "health":
            avail = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else []
            if not paths["db"].exists():
                return _emit({
                    "scope": "registered_records_only",
                    "collection": Ledger.collection_health([], 0),
                    "available_models_count": len(avail) if avail else None,
                    "observed_models_count": 0,
                    "covered_models_count": 0 if avail else None,
                    "uncovered_models": sorted(set(avail)),
                    "tasks": {"total": 0, "open": 0, "closed": 0, "pending_verification": 0, "by_status": {}},
                    "calls": {"total": 0, "timed_count": 0, "latency_coverage": 0.0, "empty_output_count": 0, "invalid_output_count": 0, "timeout_count": 0, "error_count": 0, "by_model": []},
                    "outcomes": {"total": 0, "by_verification_type": {}},
                    "attributions": {"total": 0, "trusted_count": 0, "untrusted_count": 0, "by_model": []},
                    "unattributed_reasons": {},
                    "legacy_experiences": {"total": 0, "observation_count": 0, "observation_coverage": 0.0, "timed_count": 0, "latency_coverage": 0.0, "empty_output_count": 0, "invalid_output_count": 0, "timeout_count": 0, "by_model_delivery": [], "by_model_timing": [], "by_model_stability": []},
                    "alias_matches": [],
                    "unmapped_models": [],
                })
            with Ledger(paths["db"], read_only=True) as ledger:
                return _emit(ledger.summarize_sampling_health(available_models=avail or None))

        if args.command == "sample" and args.sample_cmd == "pending":
            if args.stale_seconds < 0:
                return _emit({"error": "ValueError", "message": "--stale-seconds must be >= 0"}, 2)
            if not paths["db"].exists():
                return _emit({"pending_count": 0, "stale_count": 0, "pending": [], "ledger_exists": False})
            with Ledger(paths["db"], read_only=True) as ledger:
                items = ledger.list_pending_samples(stale_after_seconds=args.stale_seconds)
                return _emit({
                    "pending_count": len(items),
                    "stale_count": sum(1 for it in items if it.get("stale")),
                    "pending": items,
                    "ledger_exists": True,
                })

        if args.command == "telemetry" and args.telemetry_cmd == "status":
            if not paths["db"].exists():
                from .telemetry import summarize_telemetry_rows
                return _emit({"ledger_exists": False, "table_exists": False, "summary": summarize_telemetry_rows([])})
            with Ledger(paths["db"], read_only=True) as ledger:
                return _emit({
                    "ledger_exists": True,
                    "table_exists": ledger.host_telemetry_table_exists(),
                    "summary": ledger.summarize_telemetry_status(),
                })

        if args.command == "telemetry" and args.telemetry_cmd == "import" and args.dry_run:
            from .telemetry import default_zed_telemetry_path, parse_zed_telemetry_log, summarize_telemetry_rows
            src_path = Path(args.source) if args.source else default_zed_telemetry_path()
            try:
                parsed = parse_zed_telemetry_log(src_path)
            except FileNotFoundError as exc:
                return _emit({"error": "FileNotFoundError", "message": str(exc)}, 2)
            dry_summary = summarize_telemetry_rows(parsed["events"])
            event_keys = list(dict.fromkeys(
                str(ev["event_key"]) for ev in parsed["events"] if ev.get("event_key")
            ))
            if paths["db"].exists():
                with Ledger(paths["db"], read_only=True) as ro_ledger:
                    existing_count = ro_ledger.count_existing_telemetry_keys(event_keys)
                    ro_status = ro_ledger.summarize_telemetry_status()
                ledger_total_events = int(ro_status.get("total_events", 0))
                pending_import_events = max(0, len(event_keys) - existing_count)
                unmatched_threads_count = int(ro_status.get("unmatched_threads_count", 0))
            else:
                ledger_total_events = 0
                pending_import_events = len(event_keys)
                unmatched_threads_count = int(dry_summary.get("unmatched_threads_count", 0))
            telemetry_lag, lag_warnings, lag_info = _build_telemetry_lag_report(
                parsed,
                ledger_total_events=ledger_total_events,
                pending_import_events=pending_import_events,
                unmatched_threads_count=unmatched_threads_count,
            )
            return _emit({
                "dry_run": True,
                "source_path": parsed["source_path"],
                "session_anchor": parsed["session_anchor"],
                "total_lines": parsed["total_lines"],
                "events_parsed": parsed["events_parsed"],
                "ignored_events": parsed["ignored_events"],
                "malformed_lines": parsed["malformed_lines"],
                "telemetry_lag": telemetry_lag,
                "warnings": lag_warnings,
                "info": lag_info,
                "summary": dry_summary,
            })

        if args.command == "intelligence" and args.intelligence_cmd == "status":
            if not paths["db"].exists():
                return _emit({"ledger_exists": False, "registered_models": 0, "tables": {}})
            with Ledger(paths["db"], read_only=True) as ledger:
                return _emit({"ledger_exists": True, **ledger.intelligence().intelligence_status()})

        if args.command == "intelligence" and args.intelligence_cmd == "candidates":
            srcs = [s.strip() for s in args.sources.split(",") if s.strip()]
            limit_val = max(1, min(25, int(args.limit)))
            if paths["db"].exists():
                with Ledger(paths["db"], read_only=True) as ledger:
                    res = ledger.intelligence().preview_upstream_candidates(
                        policy=policy,
                        models=args.model,
                        sources=srcs,
                        provider_url=args.provider_url.strip() or None,
                        provider_name=args.provider_name.strip() or "provider_api",
                        online=bool(args.online),
                        limit_per_model=limit_val,
                    )
                return _emit({"ledger_exists": True, **res})
            import sqlite3
            from .intelligence import IntelligenceStore
            with sqlite3.connect(":memory:") as mem_conn:
                mem_conn.row_factory = sqlite3.Row
                store = IntelligenceStore(mem_conn)
                res = store.preview_upstream_candidates(
                    policy=policy,
                    models=args.model,
                    sources=srcs,
                    provider_url=args.provider_url.strip() or None,
                    provider_name=args.provider_name.strip() or "provider_api",
                    online=bool(args.online),
                    limit_per_model=limit_val,
                )
            return _emit({"ledger_exists": False, **res})

        if (
            (args.command == "intelligence" and args.intelligence_cmd == "refresh" and args.dry_run)
            or (args.command == "pricing" and args.pricing_cmd == "refresh" and args.dry_run)
        ):
            srcs = [s.strip() for s in args.sources.split(",") if s.strip()]
            if paths["db"].exists():
                with Ledger(paths["db"], read_only=True) as ledger:
                    store = ledger.intelligence()
                    res = store.refresh_pricing(
                        policy=policy,
                        sources=srcs,
                        provider_url=args.provider_url.strip() or None,
                        provider_name=args.provider_name.strip() or "provider_api",
                        online=bool(args.online),
                        dry_run=True,
                        force=bool(args.force),
                        filter_to_known=not bool(args.all_models),
                        if_stale=bool(args.if_stale),
                    )
                    if args.command == "intelligence":
                        res["status"] = store.intelligence_status()
                return _emit({"ledger_exists": True, **res})
            import sqlite3
            from .intelligence import IntelligenceStore
            with sqlite3.connect(":memory:") as mem_conn:
                mem_conn.row_factory = sqlite3.Row
                store = IntelligenceStore(mem_conn)
                res = store.refresh_pricing(
                    policy=policy,
                    sources=srcs,
                    provider_url=args.provider_url.strip() or None,
                    provider_name=args.provider_name.strip() or "provider_api",
                    online=bool(args.online),
                    dry_run=True,
                    force=bool(args.force),
                    filter_to_known=not bool(args.all_models),
                    if_stale=bool(args.if_stale),
                )
                if args.command == "intelligence":
                    res["status"] = store.intelligence_status()
            return _emit({"ledger_exists": False, **res})

        if args.command == "pricing" and args.pricing_cmd == "history":
            if not paths["db"].exists():
                return _emit({"ledger_exists": False, "count": 0, "history": []})
            with Ledger(paths["db"], read_only=True) as ledger:
                hist = ledger.intelligence().list_price_history(
                    model_id=args.model, track=args.track, limit=args.limit
                )
                return _emit({"ledger_exists": True, "count": len(hist), "history": hist})

        if args.command == "pricing" and args.pricing_cmd == "diff":
            if not paths["db"].exists():
                return _emit({"ledger_exists": False, "model_id": args.model, "has_changes": False, "changes": {}})
            with Ledger(paths["db"], read_only=True) as ledger:
                return _emit({"ledger_exists": True, **ledger.intelligence().diff_prices(model_id=args.model, track=args.track)})

        if args.command == "pricing" and args.pricing_cmd == "estimate":
            from .intelligence import compute_cost_breakdown
            resolved = None
            price_entry = None
            track_used = "unknown"
            if paths["db"].exists():
                with Ledger(paths["db"], read_only=True) as ledger:
                    resolved = ledger.intelligence().resolve_effective_price(args.model)
                    price_entry = resolved.get("effective")
                    track_used = resolved.get("effective_track", "unknown")
            if price_entry is None:
                p_models = ((policy.get("pricing") or {}).get("models") or {}) if isinstance(policy, dict) else {}
                if args.model in p_models and isinstance(p_models[args.model], dict):
                    price_entry = p_models[args.model]
                    track_used = "policy_active_fallback"
            bd = compute_cost_breakdown(
                price_entry,
                input_tokens=args.input_tokens,
                output_tokens=args.output_tokens,
                cache_read_tokens=args.cache_read,
                cache_write_tokens=args.cache_write,
                reasoning_tokens=args.reasoning,
            )
            warnings = (
                ["policy_active_fallback"]
                if track_used == "policy_active_fallback"
                else (resolved.get("warnings", []) if resolved else ["price_unknown"])
            )
            return _emit({
                "model_id": args.model,
                "effective_track": track_used,
                "warnings": warnings,
                **bd,
            })

        if args.command == "benchmarks" and args.benchmarks_cmd == "compare":
            m_list = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else None
            if not paths["db"].exists():
                return _emit({"ledger_exists": False, "count": 0, "harnesses_seen": [], "harness_warning": False, "rankings": []})
            with Ledger(paths["db"], read_only=True) as ledger:
                try:
                    res = ledger.intelligence().compare_benchmarks(
                        dimension=args.dimension, models=m_list, harness=args.harness
                    )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit({"ledger_exists": True, **res})

        if (
            args.command == "benchmarks"
            and args.benchmarks_cmd == "refresh"
            and (args.dry_run or (not args.input and not args.online))
        ):
            if args.dry_run and (args.input or args.online):
                srcs = [s.strip() for s in args.sources.split(",") if s.strip()]

                def _run_bench_preview(store):
                    out: Dict[str, Any] = {
                        "staleness": store.benchmark_staleness(stale_days=args.stale_days)
                    }
                    if args.input:
                        payload = _load_json_arg(args.input)
                        records = payload.get("records") if isinstance(payload, dict) else payload
                        if not isinstance(records, list):
                            return {"error": "ValueError", "message": "benchmarks refresh input must be a JSON array or {records:[...]}"}, 2
                        out["input_preview"] = {"records": len(records), "sample": records[:5]}
                    if args.online:
                        out["online_preview"] = store.refresh_benchmarks(
                            policy=policy,
                            online=True,
                            sources=srcs,
                            dry_run=True,
                            release=args.release or None,
                            filter_to_known=not args.all_models,
                            harness=args.harness,
                            stale_days=args.stale_days,
                        )
                    return out, 0

                if paths["db"].exists():
                    with Ledger(paths["db"], read_only=True) as ledger:
                        res_b, rc_b = _run_bench_preview(ledger.intelligence())
                        return _emit({"ledger_exists": True, **res_b}, rc_b)
                import sqlite3
                from .intelligence import IntelligenceStore
                with sqlite3.connect(":memory:") as mem_conn:
                    mem_conn.row_factory = sqlite3.Row
                    res_b, rc_b = _run_bench_preview(IntelligenceStore(mem_conn))
                return _emit({"ledger_exists": False, **res_b}, rc_b)
            if not paths["db"].exists():
                return _emit({"ledger_exists": False, "total_active": 0, "stale_count": 0, "stale_sources": []})
            with Ledger(paths["db"], read_only=True) as ledger:
                return _emit({"ledger_exists": True, **ledger.intelligence().benchmark_staleness(stale_days=args.stale_days)})

        if args.command == "models" and getattr(args, "models_cmd", None) == "profile":
            if not paths["db"].exists():
                return _emit({"ledger_exists": False, "model_id": args.model, "pricing": {"effective_track": "unknown", "is_unknown": True}})
            with Ledger(paths["db"], read_only=True) as ledger:
                try:
                    prof = ledger.intelligence().build_model_profile(
                        args.model,
                        task_class=args.task_class,
                        role=args.role,
                        prior_strength=args.prior_strength,
                        harness=args.harness,
                        policy=policy,
                    )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit({"ledger_exists": True, **prof})

        if args.command == "models" and getattr(args, "models_cmd", None) == "recommend":
            cands = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else None
            if cands is None or not paths["db"].exists():
                return _emit({
                    "ledger_exists": paths["db"].exists(),
                    "requires_live_models": True,
                    "task_class": args.task_class,
                    "role": args.role,
                    "recommended": None,
                    "ranked": [],
                    "excluded": [],
                })
            with Ledger(paths["db"], read_only=True) as ledger:
                try:
                    rec = ledger.intelligence().recommend_models(
                        task_class=args.task_class,
                        role=args.role,
                        candidates=cands,
                        policy=policy,
                        mode=args.mode,
                        est_input_tokens=args.est_input,
                        est_output_tokens=args.est_output,
                        min_score=args.min_score,
                        prior_strength=args.prior_strength,
                        available_models=cands,
                        harness=args.harness,
                    )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                rec["requires_live_models"] = True
                return _emit({"ledger_exists": True, **rec})

        if args.command == "models":
            avail_rank = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else []
            if getattr(args, "funnel", False):
                f_models = avail_rank if avail_rank else None
                if not paths["db"].exists():
                    fstats = {
                        mid: {
                            "candidate_count": 0,
                            "available_count": 0,
                            "excluded_count": 0,
                            "eligible_count": 0,
                            "recommended_count": 0,
                            "called_count": 0,
                            "verified_pass_count": 0,
                            "exclusion_reasons": {},
                        }
                        for mid in (f_models or [])
                    }
                    return _emit({
                        "ledger_exists": False,
                        "models": fstats,
                        "synthetic_tasks_excluded": 0,
                        "task_class": args.task_class,
                        "role": args.role,
                    })
                with Ledger(paths["db"], read_only=True) as ledger:
                    res_f = ledger.build_model_funnel(
                        model_ids=f_models, task_class=args.task_class, role=args.role
                    )
                    return _emit({"ledger_exists": True, **res_f})
            if not paths["db"].exists():
                if args.rank:
                    return _emit(_build_model_rankings(
                        profiles={},
                        health={},
                        pricing=policy.get("pricing") or {},
                        available_models=avail_rank,
                        ref_input_tokens=args.input_tokens,
                        ref_output_tokens=args.output_tokens,
                        model_tiers=(policy.get("tunable") or {}).get("model_tiers"),
                        role_denylist=(policy.get("tunable") or {}).get("role_denylist"),
                    ))
                return _emit({"models": {}})
            with Ledger(paths["db"], read_only=True) as ledger:
                cfg = policy["tunable"]
                profiles = build_capability_profiles(
                    ledger, cfg["min_samples_for_model_preference"], cfg.get("half_life_days", 30),
                    cfg.get("drift_window_size", 10), cfg.get("drift_drop_threshold", 0.25),
                    include_observations=True,
                )
                delivery_by_model: Dict[str, Dict[str, Any]] = {}
                if args.health:
                    delivery_by_model = {
                        row["model_id"]: {
                            "count": row["count"],
                            "observation_count": row["observation_count"],
                            "observation_coverage": row["observation_coverage"],
                            "empty_output_count": row["empty_output_count"],
                            "invalid_output_count": row["invalid_output_count"],
                            "delivery_issue_count": row["delivery_issue_count"],
                            "delivery_issue_rate": row["delivery_issue_rate"],
                            "delivery_issue_rate_all": row["delivery_issue_rate_all"],
                        }
                        for row in ledger.summarize_experiences().get("by_model_delivery", [])
                    }
                if args.rank:
                    health_summary = ledger.summarize_sampling_health(available_models=avail_rank or None)
                    return _emit(_build_model_rankings(
                        profiles=profiles,
                        health=health_summary,
                        pricing=policy.get("pricing") or {},
                        available_models=avail_rank,
                        ref_input_tokens=args.input_tokens,
                        ref_output_tokens=args.output_tokens,
                        model_tiers=cfg.get("model_tiers"),
                        role_denylist=cfg.get("role_denylist"),
                        intelligence_store=ledger.intelligence(),
                    ))
            if args.performance:
                return _emit({"models": profiles})
            default_delivery = {
                "count": 0,
                "observation_count": 0,
                "observation_coverage": 0.0,
                "empty_output_count": 0,
                "invalid_output_count": 0,
                "delivery_issue_count": 0,
                "delivery_issue_rate": None,
                "delivery_issue_rate_all": None,
            }
            return _emit({
                **({"role_denylist": cfg.get("role_denylist") or {}} if args.health else {}),
                "models": {mid: {
                    "calibration": p["calibration_status"],
                    "call_health": p["latency"]["health"],
                    "task_health": p["latency"]["task"]["health"],
                    "effective_task_ms": p["latency"]["task"]["effective_ms"],
                    **({
                        "by_task_role": {k: v["health"] for k, v in p["latency_by_task_role"].items()},
                        "delivery": delivery_by_model.get(mid, dict(default_delivery)),
                    } if args.health else {}),
                } for mid, p in profiles.items()},
            })

        if args.command == "route" and not args.record:
            if paths["db"].exists():
                with Ledger(paths["db"], read_only=True) as ro_ledger:
                    return _execute_route_command(args, policy, policy_warning, paths, ledger=ro_ledger)
            return _execute_route_command(args, policy, policy_warning, paths, ledger=None)

        # experience add, sample record, autonomy record, route --record, and manual policy updates must never bootstrap a ledger: require an initialized, healthy ledger first.
        if (
            (args.command == "experience" and args.experience_cmd == "add")
            or (args.command == "sample" and args.sample_cmd in ("begin", "record"))
            or (args.command == "autonomy" and args.autonomy_cmd == "record")
            or (args.command == "telemetry" and args.telemetry_cmd in ("import", "reconcile"))
            or (args.command == "intelligence" and (args.intelligence_cmd in ("discover", "map") or (args.intelligence_cmd == "refresh" and not args.dry_run)))
            or (args.command == "pricing" and (args.pricing_cmd in ("set", "rollback", "approve") or (args.pricing_cmd == "refresh" and not args.dry_run)))
            or (args.command == "benchmarks" and (args.benchmarks_cmd == "import" or (args.benchmarks_cmd == "refresh" and not args.dry_run and (bool(args.input) or args.online))))
            or (args.command == "policy" and args.policy_cmd in ("set-pricing", "set-tiers", "set-role-denylist", "set-autonomy-mode"))
            or (args.command == "route" and args.record)
        ) and authoritative_policy is None:
            if args.command == "route":
                action_label = "recording route decisions"
            elif args.command == "experience":
                action_label = "recording experiences"
            elif args.command == "sample":
                action_label = "recording samples"
            elif args.command == "autonomy":
                action_label = "recording autonomy decisions"
            elif args.command == "telemetry":
                action_label = "importing or reconciling telemetry"
            elif args.command in ("intelligence", "pricing", "benchmarks"):
                action_label = f"updating {args.command}"
            elif args.policy_cmd == "set-tiers":
                action_label = "updating model tiers"
            elif args.policy_cmd == "set-role-denylist":
                action_label = "updating role denylist"
            elif args.policy_cmd == "set-autonomy-mode":
                action_label = "updating autonomy mode"
            else:
                action_label = "updating pricing"
            out = {
                "error": "PolicyError" if authoritative_error else "LedgerNotInitialized",
                "message": authoritative_error
                or f"Ledger is not initialized; run 'car init' before {action_label}.",
                "db_path": str(paths["db"]),
                "ledger_exists": paths["db"].exists(),
            }
            return _emit(out, 2)
        if (
            args.command == "experience"
            and args.experience_cmd == "add"
            and exp_schema_info is not None
            and not exp_schema_info["schema_compatible"]
        ):
            return _emit(
                {
                    "error": "SchemaIncompatibleError",
                    "message": "; ".join(exp_schema_info["issues"])
                    or "Ledger experiences table schema is incompatible; run 'car migrate'.",
                    "remediation": "Run 'car migrate' to back up and upgrade the ledger schema.",
                    "db_path": str(paths["db"]),
                    "schema": exp_schema_info,
                },
                2,
            )

        with Ledger(paths["db"]) as ledger:
            if args.command == "route":
                return _execute_route_command(args, policy, policy_warning, paths, ledger=ledger)

            if args.command == "budget":
                if args.budget_cmd == "status":
                    snap = ledger.get_budget_snapshot(
                        args.task_id, pricing_version=str(policy.get("pricing", {}).get("version", "unset"))
                    )
                    return _emit(snap.to_dict())
                if args.budget_cmd == "check":
                    snap = ledger.get_budget_snapshot(
                        args.task_id, pricing_version=str(policy.get("pricing", {}).get("version", "unset"))
                    )
                    dec = evaluate_call_budget(
                        snap,
                        policy.get("pricing", {}),
                        args.model,
                        max_input_tokens=args.max_input_tokens,
                        max_output_tokens=args.max_output_tokens,
                        include_reasoning_tokens=args.reasoning_tokens,
                    )
                    return _emit(dec.to_dict(), 0 if dec.allowed else 2)
                if args.budget_cmd == "reserve":
                    rid = args.reservation_id or f"res_{uuid.uuid4().hex[:10]}"
                    bind_pricing = (
                        args.bind_pricing
                        or args.max_input_tokens is not None
                        or args.max_output_tokens is not None
                        or args.reasoning_tokens is not None
                    )
                    try:
                        dec = ledger.reserve_budget(
                            rid,
                            args.task_id,
                            args.model,
                            args.reserved_usd,
                            call_id=args.call_id,
                            pricing=policy.get("pricing", {}) if bind_pricing else None,
                            max_input_tokens=args.max_input_tokens,
                            max_output_tokens=args.max_output_tokens,
                            include_reasoning_tokens=args.reasoning_tokens,
                        )
                    except BudgetError as exc:
                        return _emit(
                            {
                                "allowed": False,
                                "error": "BudgetError",
                                "message": str(exc),
                                "reservation_id": rid,
                            },
                            2,
                        )
                    return _emit({"reservation_id": rid, "status": "in_flight", "decision": dec.to_dict()})
                if args.budget_cmd == "resolve":
                    action = ledger.resolve_reservation(
                        args.reservation_id,
                        args.status,
                        args.settled_usd,
                        expected_task_id=args.task_id,
                        expected_call_id=args.call_id,
                    )
                    return _emit({"reservation_id": args.reservation_id, "action": action})
                if args.budget_cmd == "reconcile":
                    result = ledger.reconcile_call(
                        call_id=args.call_id,
                        cost_usd=args.cost_usd,
                        status=args.status,
                        cost_is_estimated=args.cost_is_estimated,
                        input_tokens=args.input_tokens,
                        output_tokens=args.output_tokens,
                        reasoning_tokens=args.reasoning_tokens,
                        cached_tokens=args.cached_tokens,
                        notes=args.notes,
                        reservation_id=args.reservation_id,
                        reservation_status=args.reservation_status,
                    )
                    return _emit(result)

            if args.command == "record":
                data = _load_json_arg(args.input)
                if args.record_cmd == "call":
                    _call_allowed_fields = frozenset({
                        "call_id",
                        "idempotency_key",
                        "task_id",
                        "role",
                        "phase",
                        "round_index",
                        "attempt",
                        "model_id",
                        "model_version",
                        "selection_probability",
                        "is_exploration",
                        "status",
                        "input_tokens",
                        "output_tokens",
                        "reasoning_tokens",
                        "cached_tokens",
                        "cost_usd",
                        "cost_is_estimated",
                        "latency_ms",
                        "protocol_valid",
                        "compliance_layer",
                        "error_kind",
                        "notes",
                    })
                    if not isinstance(data, dict):
                        raise TaskInputError(
                            f"Call input must be a JSON object, got {type(data).__name__}."
                        )
                    unknown_fields = sorted(set(data.keys()) - _call_allowed_fields)
                    if unknown_fields:
                        raise TaskInputError(
                            f"Unknown call field(s) rejected: {', '.join(unknown_fields)}. "
                            f"Allowed fields: {', '.join(sorted(_call_allowed_fields))}."
                        )
                    missing_fields = [
                        k for k in ("task_id", "role", "phase", "model_id")
                        if not isinstance(data.get(k), str) or not data[k].strip()
                    ]
                    if missing_fields:
                        raise TaskInputError(
                            f"Missing or invalid required call field(s): {', '.join(missing_fields)}."
                        )
                    round_index = data.get("round_index", 0)
                    if isinstance(round_index, bool) or not isinstance(round_index, int) or round_index < 0:
                        raise TaskInputError(
                            f"round_index must be a non-negative integer, got {round_index!r}."
                        )
                    attempt = data.get("attempt", 0)
                    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
                        raise TaskInputError(
                            f"attempt must be a non-negative integer, got {attempt!r}."
                        )
                    call_id = data.get("call_id") or f"call_{uuid.uuid4().hex[:10]}"
                    if not isinstance(call_id, str) or not call_id.strip():
                        raise TaskInputError(f"call_id must be a non-empty string, got {call_id!r}.")
                    try:
                        idk = data.get("idempotency_key") or make_idempotency_key(
                            data["task_id"],
                            data["role"],
                            data["phase"],
                            round_index,
                            data["model_id"],
                            attempt=attempt,
                        )
                        inserted = ledger.record_call(
                            call_id=call_id,
                            idempotency_key=idk,
                            task_id=data["task_id"],
                            role=data["role"],
                            phase=data["phase"],
                            model_id=data["model_id"],
                            model_version=data.get("model_version"),
                            selection_probability=data.get("selection_probability"),
                            is_exploration=_parse_bool(data.get("is_exploration"), "is_exploration", default=False),
                            status=data.get("status", "completed"),
                            input_tokens=data.get("input_tokens"),
                            output_tokens=data.get("output_tokens"),
                            reasoning_tokens=data.get("reasoning_tokens"),
                            cached_tokens=data.get("cached_tokens"),
                            cost_usd=data.get("cost_usd"),
                            cost_is_estimated=_parse_bool(
                                data.get("cost_is_estimated"), "cost_is_estimated", default=False
                            ),
                            latency_ms=data.get("latency_ms"),
                            protocol_valid=_parse_optional_bool(data.get("protocol_valid"), "protocol_valid"),
                            compliance_layer=data.get("compliance_layer"),
                            error_kind=data.get("error_kind"),
                            notes=data.get("notes", ""),
                        )
                    except BudgetError:
                        raise
                    except ValueError as exc:
                        raise TaskInputError(str(exc)) from exc
                    return _emit({"inserted": inserted, "call_id": call_id, "idempotency_key": idk})
                if args.record_cmd == "outcome":
                    ledger.record_outcome(
                        task_id=data["task_id"],
                        status=data["status"],
                        verification_type=data.get("verification_type", "none"),
                        first_pass_success=_parse_optional_bool(
                            data.get("first_pass_success"), "first_pass_success"
                        ),
                        rework_required=_parse_optional_bool(data.get("rework_required"), "rework_required"),
                        positive_correction=_parse_optional_bool(
                            data.get("positive_correction"), "positive_correction"
                        ),
                        negative_flip=_parse_optional_bool(data.get("negative_flip"), "negative_flip"),
                        protocol_violation=_parse_bool(
                            data.get("protocol_violation"), "protocol_violation", default=False
                        ),
                        experiment_group=data.get("experiment_group"),
                        summary=data.get("summary", ""),
                    )
                    return _emit({"recorded": True, "task_id": data["task_id"]})
                if args.record_cmd == "attribution":
                    ledger.record_attribution(
                        task_id=data["task_id"],
                        participant_id=data["participant_id"],
                        role=data["role"],
                        model_id=data["model_id"],
                        contribution=data["contribution"],
                        evidence_ref=data.get("evidence_ref"),
                        notes=data.get("notes", ""),
                    )
                    return _emit({"recorded": True, "task_id": data["task_id"]})

            if args.command == "history":
                return _emit({"tasks": ledger.list_tasks_with_outcomes(args.task_class, args.limit)})

            if args.command == "capabilities":
                tunable = policy.get("tunable", {})
                profiles = build_capability_profiles(
                    ledger,
                    min_samples=int(tunable.get("min_samples_for_model_preference", 20)),
                    half_life_days=float(tunable.get("half_life_days", 30.0)),
                    drift_window_size=int(tunable.get("drift_window_size", 10)),
                    drift_drop_threshold=float(tunable.get("drift_drop_threshold", 0.25)),
                )
                return _emit({"profiles": profiles})

            if args.command == "evaluate":
                if args.mode == "metrics":
                    return _emit(compute_metrics(ledger, args.task_class, args.group))
                if args.mode == "experiments":
                    return _emit(compare_experiment_groups(ledger))
                if args.mode == "attributions":
                    return _emit({"attributions": summarize_attributions(ledger)})

            if args.command == "diagnose":
                return _emit(diagnose_ledger(ledger, policy=policy))

            if args.command == "shadow":
                task = _task_from_dict(_load_json_arg(args.input))
                cand_policy = _resolve_policy_ref(args.candidate_version, ledger, policy)
                models = [m.strip() for m in args.models.split(",") if m.strip()]
                cmp_res = compare_shadow_policies(
                    task, policy, cand_policy, available_models=models, ledger=ledger
                )
                if args.record:
                    try:
                        ledger.get_budget_snapshot(task.task_id)
                    except KeyError:
                        base_dec = cmp_res["baseline"]
                        meta_to_store = dict(task.metadata) if isinstance(task.metadata, dict) else {}
                        if isinstance(base_dec.get("decision_snapshot"), dict) and base_dec["decision_snapshot"]:
                            meta_to_store["decision_snapshot"] = base_dec["decision_snapshot"]
                        ledger.record_task(
                            task_id=task.task_id,
                            task_class=task.task_class,
                            summary=task.summary,
                            risk_level=task.risk_level,
                            reversible=task.reversible,
                            mode=task.mode,
                            budget_mode=task.budget_mode,
                            task_budget_usd=base_dec.get("budget_plan", {}).get("task_budget_usd"),
                            max_calls=int(base_dec.get("budget_plan", {}).get("max_calls", 6)),
                            execution_path=base_dec["execution_path"],
                            deliberation_level=base_dec["deliberation_level"],
                            policy_version=base_dec["policy_version"],
                            system_mode=base_dec["system_mode"],
                            candidate_models=base_dec.get("candidate_models", []),
                            excluded_models=base_dec.get("excluded_models", []),
                            selection_probabilities=base_dec.get("selection_probabilities", {}),
                            is_exploration=bool(base_dec.get("is_exploration", False)),
                            metadata=meta_to_store,
                        )
                    ledger.record_shadow_comparison(
                        task_id=task.task_id,
                        baseline_policy_version=cmp_res["baseline_version"],
                        candidate_policy_version=cmp_res["candidate_version"],
                        baseline_recommendation=cmp_res["baseline"],
                        candidate_recommendation=cmp_res["candidate"],
                        diff_summary=cmp_res["diff_summary"],
                    )
                return _emit(cmp_res)

            if args.command == "policy":
                if args.policy_cmd == "show":
                    out = {"policy": policy}
                    if policy_warning:
                        out["warning"] = policy_warning
                    return _emit(out)
                if args.policy_cmd == "list":
                    return _emit({"versions": ledger.list_policy_versions()})
                if args.policy_cmd == "propose":
                    updates = _load_json_arg(args.updates)
                    cand = propose_policy_candidate(
                        baseline=policy,
                        new_version=args.version,
                        tunable_updates=updates,
                        description=args.description,
                        ledger=ledger,
                        system_mode=args.system_mode,
                    )
                    return _emit({"status": "draft", "candidate": cand})
                if args.policy_cmd == "gate":
                    use_groups = args.baseline_group is not None or args.candidate_group is not None
                    use_json = args.baseline_heldout is not None or args.candidate_heldout is not None
                    if use_groups and use_json:
                        raise ValueError(
                            "Provide either (--baseline-group and --candidate-group) or "
                            "(--baseline-heldout and --candidate-heldout), not both."
                        )
                    if use_groups:
                        if not (args.baseline_group and args.candidate_group):
                            raise ValueError("Both --baseline-group and --candidate-group are required.")
                        ok, reasons, base_ho, cand_ho = gate_policy_from_ledger(
                            ledger=ledger,
                            baseline_policy=policy,
                            candidate_version=args.candidate_version,
                            baseline_group=args.baseline_group,
                            candidate_group=args.candidate_group,
                            min_heldout_samples=args.min_samples,
                            enforce_policy_version_binding=not args.no_enforce_version_binding,
                        )
                        return _emit(
                            {
                                "approved": ok,
                                "reasons": reasons,
                                "baseline_heldout": base_ho,
                                "candidate_heldout": cand_ho,
                            },
                            0 if ok else 2,
                        )
                    if not (args.baseline_heldout and args.candidate_heldout):
                        raise ValueError(
                            "Provide either (--baseline-group and --candidate-group) or "
                            "(--baseline-heldout and --candidate-heldout)."
                        )
                    cand_entry = ledger.get_policy_version(args.candidate_version)
                    if not cand_entry:
                        raise PolicyError(f"Unknown candidate policy version: {args.candidate_version}")
                    ok, reasons = gate_policy_promotion(
                        policy,
                        cand_entry["policy"],
                        _load_json_arg(args.baseline_heldout),
                        _load_json_arg(args.candidate_heldout),
                        min_heldout_samples=args.min_samples,
                        ledger=ledger,
                    )
                    return _emit({"approved": ok, "reasons": reasons}, 0 if ok else 2)
                if args.policy_cmd == "activate":
                    activated = activate_policy(
                        ledger,
                        args.version,
                        paths["active_policy"],
                        paths["snapshots"],
                        cooldown_hours=args.cooldown_hours,
                        force_cooldown_override=args.force_cooldown_override,
                    )
                    return _emit({"status": "active", "version": activated["version"]})
                if args.policy_cmd == "rollback":
                    restored = rollback_policy(
                        ledger,
                        target_version=args.to_version,
                        from_version=str(policy.get("version")),
                        active_path=paths["active_policy"],
                        snapshots_dir=paths["snapshots"],
                        reason=args.reason,
                    )
                    return _emit({"status": "rolled_back", "active_version": restored["version"]})
                if args.policy_cmd == "set-pricing":
                    pricing_payload = _load_json_arg(args.pricing)
                    updated = update_policy_pricing(
                        ledger,
                        pricing=pricing_payload,
                        new_version=args.version,
                        active_path=paths["active_policy"],
                        snapshots_dir=paths["snapshots"],
                        description=args.description,
                        merge=args.merge,
                    )
                    return _emit(
                        {
                            "status": "active",
                            "version": updated["version"],
                            "parent_version": updated["parent_version"],
                            "pricing_version": updated["pricing"].get("version"),
                            "model_count": len(updated["pricing"].get("models", {})),
                        }
                    )
                if args.policy_cmd == "set-tiers":
                    tiers_payload = _load_json_arg(args.tiers)
                    updated = update_policy_model_tiers(
                        ledger,
                        model_tiers=tiers_payload,
                        new_version=args.version,
                        active_path=paths["active_policy"],
                        snapshots_dir=paths["snapshots"],
                        description=args.description,
                    )
                    tiers = updated["tunable"]["model_tiers"]
                    return _emit(
                        {
                            "status": "active",
                            "version": updated["version"],
                            "parent_version": updated["parent_version"],
                            "tier_counts": {k: len(v) for k, v in tiers.items()},
                        }
                    )
                if args.policy_cmd == "set-role-denylist":
                    deny_payload = _load_json_arg(args.denylist)
                    updated = update_policy_role_denylist(
                        ledger,
                        role_denylist=deny_payload,
                        new_version=args.version,
                        active_path=paths["active_policy"],
                        snapshots_dir=paths["snapshots"],
                        description=args.description,
                    )
                    return _emit(
                        {
                            "status": "active",
                            "version": updated["version"],
                            "parent_version": updated["parent_version"],
                            "role_denylist": updated["tunable"]["role_denylist"],
                        }
                    )
                if args.policy_cmd == "set-autonomy-mode":
                    updated = update_policy_autonomy_mode(
                        ledger,
                        autonomy_mode=args.mode,
                        new_version=args.version,
                        active_path=paths["active_policy"],
                        snapshots_dir=paths["snapshots"],
                        description=args.description,
                    )
                    return _emit(
                        {
                            "status": "active",
                            "version": updated["version"],
                            "parent_version": updated["parent_version"],
                            "autonomy_mode": updated["tunable"]["autonomy_mode"],
                        }
                    )

            if args.command == "replay":
                baseline_pol = _resolve_policy_ref(args.baseline, ledger, policy)
                candidate_pol = _resolve_policy_ref(args.candidate, ledger, policy)
                models_override = [m.strip() for m in args.models.split(",") if m.strip()] or None
                report = run_offline_replay(
                    ledger=ledger,
                    baseline_policy=baseline_pol,
                    candidate_policy=candidate_pol,
                    available_models=models_override,
                    limit=args.limit,
                    replay_mode=args.mode,
                )
                return _emit(report)

            if args.command == "experiment":
                runner = ExperimentRunner(ledger)
                if args.experiment_cmd == "create":
                    cases = _load_json_arg(args.cases)
                    if not isinstance(cases, list):
                        raise ValueError("--cases must be a JSON list of case objects.")
                    groups = [g.strip() for g in args.groups.split(",") if g.strip()]
                    cfg = _load_json_arg(args.config) if args.config else None
                    run_id = args.run_id or f"exp_{uuid.uuid4().hex[:10]}"
                    run = runner.create_run(
                        run_id=run_id,
                        name=args.name,
                        cases=cases,
                        groups=groups,
                        budget_usd=args.budget_usd,
                        config=cfg,
                    )
                    return _emit({"created": True, "run": run})
                if args.experiment_cmd == "list":
                    return _emit({"runs": ledger.list_experiment_runs(limit=args.limit)})
                if args.experiment_cmd == "status":
                    run = ledger.get_experiment_run(args.run_id)
                    if not run:
                        raise KeyError(f"Unknown experiment run_id: {args.run_id}")
                    items = ledger.list_experiment_items(args.run_id, status=args.item_status)
                    counts: Dict[str, int] = {}
                    for it in items:
                        st = str(it.get("status", "unknown"))
                        counts[st] = counts.get(st, 0) + 1
                    return _emit({"run": run, "status_counts": counts, "items": items})
                if args.experiment_cmd == "summary":
                    return _emit(runner.summarize_run(args.run_id))
                if args.experiment_cmd == "resume":
                    raw_results = _load_json_arg(args.results)
                    lookup: Dict[str, Any] = {}
                    if isinstance(raw_results, list):
                        for entry in raw_results:
                            if not isinstance(entry, dict) or "case_id" not in entry or "experiment_group" not in entry:
                                raise ValueError(
                                    "Each item in --results list must be a JSON object with 'case_id' and 'experiment_group'."
                                )
                            key = f"{entry['case_id']}:{entry['experiment_group']}"
                            lookup[key] = entry.get("result", entry)
                    elif isinstance(raw_results, dict):
                        lookup = dict(raw_results)
                    else:
                        raise ValueError("--results must be a JSON list or dict keyed by 'case_id:group'.")

                    def _offline_executor(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                        case_id = str(payload.get("case_id", ""))
                        key = f"{case_id}:{group}"
                        if key not in lookup:
                            raise OfflineResultMissing(
                                f"Offline result missing for {key}; item remains pending without consuming attempts."
                            )
                        return lookup[key]

                    res = runner.resume_run(
                        args.run_id,
                        executor=_offline_executor,
                        max_retries=args.max_retries,
                    )
                    return _emit(res)
                if args.experiment_cmd == "reconcile":
                    parsed_result = _load_json_arg(args.result) if args.result is not None else None
                    if parsed_result is not None and not isinstance(parsed_result, dict):
                        raise ValueError("--result must be a JSON object.")
                    res = ledger.reconcile_experiment_item(
                        run_id=args.run_id,
                        case_id=args.case_id,
                        experiment_group=args.group,
                        outcome=args.outcome,
                        actual_cost_usd=args.actual_cost_usd,
                        reserved_usd=args.reserved_usd,
                        success=_parse_optional_bool(args.success, "success"),
                        latency_ms=args.latency_ms,
                        protocol_violation=args.protocol_violation,
                        error_message=args.error_message,
                        result=parsed_result,
                        task_id=args.task_id,
                    )
                    return _emit(res)

            if args.command == "workflow":
                if args.workflow_cmd == "start":
                    task = _task_from_dict(_load_json_arg(args.input))
                    gate = decide_autonomy_for_task(
                        task,
                        policy.get("tunable", {}),
                        frozen_guardrails=policy.get("frozen_guardrails", {}),
                    )
                    if gate.level == "A4":
                        return _emit({
                            "error": "AutonomyGateBlocked",
                            "message": gate.reason,
                            "task_id": task.task_id,
                            "autonomy": gate.to_dict(),
                            "requires_user_confirmation": True,
                        }, 2)
                    res = workflow_start(
                        ledger,
                        task,
                        tunable=policy.get("tunable", {}),
                        frozen_guardrails=policy.get("frozen_guardrails", {}),
                    )
                    res["autonomy"] = gate.to_dict()
                    return _emit(res, 2 if gate.requires_user_confirmation else 0)
                if args.workflow_cmd == "next":
                    return _emit(workflow_next(ledger, args.task_id))
                if args.workflow_cmd == "submit":
                    payload = _load_json_arg(args.input)
                    res = workflow_submit(
                        ledger,
                        args.task_id,
                        stage=args.stage,
                        payload=payload,
                        reason=args.reason,
                        has_new_evidence=args.has_new_evidence,
                        frozen_guardrails=policy.get("frozen_guardrails", {}),
                    )
                    return _emit(res)
                if args.workflow_cmd == "verify":
                    res = workflow_verify(
                        ledger,
                        args.task_id,
                        status=args.status,
                        verification_type=args.verification_type,
                        summary=args.summary,
                        evidence_ref=args.evidence_ref,
                    )
                    return _emit(res)
                if args.workflow_cmd == "resolve":
                    res = workflow_resolve(
                        ledger,
                        args.task_id,
                        disagreement_id=args.disagreement_id,
                        resolution=args.resolution,
                        evidence_refs=list(args.evidence_refs),
                        resolved_by=args.resolved_by,
                        user_confirmation_ref=args.user_confirmation_ref,
                    )
                    return _emit(res)
                if args.workflow_cmd == "finalize":
                    dissent = [d.strip() for d in args.dissent.split(",") if d.strip()]
                    res = workflow_finalize(
                        ledger,
                        args.task_id,
                        summary=args.summary,
                        preserved_dissent=dissent,
                        require_verification=not args.allow_unverified,
                    )
                    return _emit(res)
                if args.workflow_cmd == "resume":
                    return _emit(workflow_resume(ledger, args.task_id))

            if args.command == "export-audit":
                return _emit({"events": ledger.list_audit_events(args.limit)})

            if args.command == "sample" and args.sample_cmd == "begin":
                payload = _load_json_arg(args.input)
                if not isinstance(payload, dict) or not isinstance(payload.get("task"), dict):
                    return _emit(
                        {"error": "ValueError", "message": "sample begin input must be a JSON object with a 'task' dict"},
                        2,
                    )
                try:
                    result = ledger.begin_sample(
                        task=payload["task"],
                        expected_attempts=payload.get("expected_attempts"),
                        known_attempt_ids=payload.get("known_attempt_ids"),
                        autonomy_decision_ids=payload.get("autonomy_decision_ids"),
                    )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(result)

            if args.command == "sample" and args.sample_cmd == "record":
                payload = _load_json_arg(args.input)
                if not isinstance(payload, dict) or not isinstance(payload.get("task"), dict):
                    return _emit(
                        {"error": "ValueError", "message": "sample record input must be a JSON object with a 'task' dict"},
                        2,
                    )
                try:
                    result = ledger.record_sample(
                        expected_attempts=args.expected_attempts,
                        require_autonomy_resolved=bool(args.require_autonomy_resolved),
                        task=payload["task"],
                        attempts=payload.get("attempts"),
                        outcome=payload.get("outcome"),
                        attributions=payload.get("attributions"),
                        policy_version=policy["version"],
                        system_mode=policy["system_mode"],
                    )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                result["recommendation_alignment"] = ledger.summarize_recommendation_alignment(
                    result["task_id"]
                )
                return _emit(result)

            if args.command == "telemetry" and args.telemetry_cmd == "import":
                from .telemetry import default_zed_telemetry_path, parse_zed_telemetry_log
                src_path = Path(args.source) if args.source else default_zed_telemetry_path()
                try:
                    parsed = parse_zed_telemetry_log(src_path)
                except FileNotFoundError as exc:
                    return _emit({"error": "FileNotFoundError", "message": str(exc)}, 2)
                imp = ledger.import_telemetry_events(parsed["events"])
                tel_summary = ledger.summarize_telemetry_status()
                telemetry_lag, lag_warnings, lag_info = _build_telemetry_lag_report(
                    parsed,
                    ledger_total_events=int(tel_summary.get("total_events", 0)),
                    pending_import_events=0,
                    unmatched_threads_count=int(tel_summary.get("unmatched_threads_count", 0)),
                )
                return _emit({
                    "dry_run": False,
                    "source_path": parsed["source_path"],
                    "session_anchor": parsed["session_anchor"],
                    "total_lines": parsed["total_lines"],
                    "events_parsed": parsed["events_parsed"],
                    "ignored_events": parsed["ignored_events"],
                    "malformed_lines": parsed["malformed_lines"],
                    **imp,
                    "telemetry_lag": telemetry_lag,
                    "warnings": lag_warnings,
                    "info": lag_info,
                    "summary": tel_summary,
                })

            if args.command == "telemetry" and args.telemetry_cmd == "reconcile":
                links_list = []
                for spec in args.link:
                    parts = [x.strip() for x in spec.split(":")]
                    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
                        return _emit(
                            {"error": "ValueError", "message": f"Invalid --link format {spec!r}; expected thread_id:task_id[:call_id]"},
                            2,
                        )
                    links_list.append({
                        "thread_id": parts[0],
                        "task_id": parts[1],
                        "call_id": parts[2] if len(parts) == 3 and parts[2] else None,
                    })
                try:
                    res = ledger.reconcile_telemetry(
                        links=links_list,
                        enrich_null_fields=bool(args.enrich),
                    )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(res)

            if args.command == "intelligence" and args.intelligence_cmd == "discover":
                with ledger.transaction():
                    res = ledger.intelligence().discover_models(policy=policy)
                return _emit(res)

            if args.command == "intelligence" and args.intelligence_cmd == "map":
                if (
                    args.upstream_model is None
                    and args.canonical_alias is None
                    and args.provider is None
                    and not args.notes
                ):
                    return _emit(
                        {
                            "error": "ValueError",
                            "message": "Provide at least one of --upstream-model, --canonical-alias, --provider, or --notes.",
                        },
                        2,
                    )
                try:
                    with ledger.transaction():
                        res = ledger.intelligence().set_model_mapping(
                            args.model,
                            upstream_model=args.upstream_model,
                            canonical_alias=args.canonical_alias,
                            provider=args.provider,
                            notes=args.notes,
                        )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(res)

            if args.command == "intelligence" and args.intelligence_cmd == "refresh":
                srcs = [s.strip() for s in args.sources.split(",") if s.strip()]
                with ledger.transaction():
                    res = ledger.intelligence().refresh_pricing(
                        policy=policy,
                        sources=srcs,
                        provider_url=args.provider_url.strip() or None,
                        provider_name=args.provider_name.strip() or "provider_api",
                        online=bool(args.online),
                        dry_run=bool(args.dry_run),
                        force=bool(args.force),
                        filter_to_known=not bool(args.all_models),
                        if_stale=bool(args.if_stale),
                    )
                    res["status"] = ledger.intelligence().intelligence_status()
                return _emit(res)

            if args.command == "pricing" and args.pricing_cmd == "set":
                payload = _load_json_arg(args.input)
                if not isinstance(payload, dict):
                    return _emit({"error": "ValueError", "message": "pricing set input must be a JSON object"}, 2)
                try:
                    with ledger.transaction():
                        res = ledger.intelligence().record_price_version(
                            model_id=args.model,
                            track=args.track,
                            source_priority=args.priority,
                            source_name=args.source,
                            source_url=payload.get("source_url"),
                            currency=payload.get("currency") or "USD",
                            fx_rate_cny_per_usd=payload.get("fx_rate_cny_per_usd"),
                            input_per_1m_usd=payload.get("input_per_1m_usd"),
                            output_per_1m_usd=payload.get("output_per_1m_usd"),
                            cache_read_per_1m_usd=payload.get("cache_read_per_1m_usd"),
                            cache_write_per_1m_usd=payload.get("cache_write_per_1m_usd"),
                            reasoning_per_1m_usd=payload.get("reasoning_per_1m_usd"),
                            long_context_tiers=payload.get("long_context_tiers") if isinstance(payload.get("long_context_tiers"), list) else None,
                            raw_payload=payload.get("raw_payload") if isinstance(payload.get("raw_payload"), dict) else {},
                            effective_at=payload.get("effective_at"),
                            is_locked=bool(args.lock),
                            force=bool(args.force),
                        )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(res)

            if args.command == "pricing" and args.pricing_cmd == "refresh":
                srcs = [s.strip() for s in args.sources.split(",") if s.strip()]
                with ledger.transaction():
                    res = ledger.intelligence().refresh_pricing(
                        policy=policy,
                        sources=srcs,
                        provider_url=args.provider_url.strip() or None,
                        provider_name=args.provider_name.strip() or "provider_api",
                        online=bool(args.online),
                        dry_run=bool(args.dry_run),
                        force=bool(args.force),
                        filter_to_known=not bool(args.all_models),
                        if_stale=bool(args.if_stale),
                    )
                return _emit(res)

            if args.command == "pricing" and args.pricing_cmd == "rollback":
                try:
                    with ledger.transaction():
                        res = ledger.intelligence().rollback_price_version(
                            model_id=args.model, track=args.track, target_version=args.version
                        )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(res)

            if args.command == "pricing" and args.pricing_cmd == "approve":
                try:
                    with ledger.transaction():
                        res = ledger.intelligence().approve_price_version(
                            model_id=args.model, track=args.track, version=args.version
                        )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(res)

            if args.command == "benchmarks" and args.benchmarks_cmd == "import":
                payload = _load_json_arg(args.input)
                records = payload.get("records") if isinstance(payload, dict) else payload
                if not isinstance(records, list):
                    return _emit({"error": "ValueError", "message": "benchmarks import input must be a JSON array or {records:[...]}"}, 2)
                try:
                    with ledger.transaction():
                        res = ledger.intelligence().import_benchmarks(records)
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(res)

            if args.command == "benchmarks" and args.benchmarks_cmd == "refresh" and not args.dry_run and (args.input or args.online):
                srcs = [s.strip() for s in args.sources.split(",") if s.strip()]
                try:
                    with ledger.transaction():
                        store = ledger.intelligence()
                        if args.input:
                            payload = _load_json_arg(args.input)
                            records = payload.get("records") if isinstance(payload, dict) else payload
                            if not isinstance(records, list):
                                return _emit({"error": "ValueError", "message": "benchmarks refresh input must be a JSON array or {records:[...]}"}, 2)
                            imp = store.import_benchmarks(records)
                            imp["staleness"] = store.benchmark_staleness(stale_days=args.stale_days)
                            if not args.online:
                                return _emit(imp)
                        out_online = store.refresh_benchmarks(
                            policy=policy,
                            online=True,
                            sources=srcs,
                            dry_run=False,
                            release=args.release or None,
                            filter_to_known=not args.all_models,
                            harness=args.harness,
                            stale_days=args.stale_days,
                        )
                        if args.input:
                            out_online["input_import"] = imp
                        out_online["tables_initialized"] = True
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(out_online)

            if args.command == "experience":
                if args.experience_cmd == "add":
                    try:
                        inserted = ledger.record_experience(
                            event_id=args.event_id,
                            task_class=args.task_class,
                            role=args.role,
                            model_id=args.model,
                            verification=args.verification,
                            duration_ms=args.duration_ms, duration_source=args.duration_source,
                            timeout=args.timeout, retry_count=args.retry_count,
                            complexity=args.complexity, verification_source=args.verification_source,
                            error_kind=args.error_kind, context_bucket=args.context_bucket,
                        )
                    except ValueError as exc:
                        return _emit({"error": "ValueError", "message": str(exc)}, 2)
                    return _emit(
                        {
                            "inserted": inserted,
                            "event_id": args.event_id,
                            "task_class": args.task_class,
                            "role": args.role,
                            "model_id": args.model,
                            "verification": args.verification,
                        }
                    )

            if args.command == "autonomy" and args.autonomy_cmd == "record":
                payload = _load_json_arg(args.input)
                try:
                    recorded = ledger.record_autonomy_decision(
                        payload,
                        default_autonomy_mode=(policy.get("tunable") or {}).get("autonomy_mode"),
                    )
                except ValueError as exc:
                    return _emit({"error": "ValueError", "message": str(exc)}, 2)
                return _emit(recorded)

        return _emit({"error": "Unhandled command"}, 1)
    except SchemaIncompatibleError as exc:
        return _emit(
            {
                "error": "SchemaIncompatibleError",
                "message": str(exc),
                "remediation": "Run 'car migrate' to back up and upgrade the ledger schema.",
            },
            2,
        )
    except ProtocolError as exc:
        return _emit({"error": "ProtocolError", "message": str(exc)}, 2)
    except TaskInputError as exc:
        return _emit({"error": "TaskInputError", "message": str(exc)}, 2)
    except Exception as exc:
        return _emit({"error": type(exc).__name__, "message": str(exc)}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
