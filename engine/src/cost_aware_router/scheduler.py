"""Pure-function, explainable model assignment scheduler.

``plan_assignment`` never performs I/O, never reads a ledger, never executes
anything: it takes already-built capability profiles and returns a plain JSON
dict describing which model is assigned to each role, why, and what was
excluded.

Design summary
--------------
- Per role, quality is looked up through ``lookup_calibrated_score`` (pair ->
  task_class -> role -> overall) and then shrunk toward 0.5 when effective
  samples are small, so sparse evidence never locks a ranking.
- Cold start (equal / missing evidence) is broken deterministically with a
  SHA-256 hash of the seed, task id, role and model id, so iteration order of
  ``candidates`` / ``profiles`` cannot bias the pick.
- Latency resolves ``profile['latency_by_task_role']['task_class::role']`` ->
  ``profile['latency']['task']`` -> call-level ``profile['latency']`` /
  ``profile['avg_latency_ms']``;
  ``effective_ms``, ``samples`` and ``health`` (unknown/healthy/degraded/open/
  half_open). Missing latency is imputed with a conservative non-zero value.
  ``open`` models are excluded; ``degraded`` / ``half_open`` are down-weighted.
- Cost and risk are normalized per role and shown in the explainable
  breakdown. The task-level SLO penalty is convex: ``r + 2*max(0, r-1)**2``
  with ``tunable.slo_seconds[task_class]`` (default 90s). Parallel groups use
  makespan (max latency) while serial stages sum; parallel groups of up to 3
  roles enumerate full combinations (default cap 10 candidates/role, 2000
  combos); larger groups fall back to greedy.
- Model family diversity is only a secondary tie-break, never a primary score.
- High-risk or irreversible tasks forbid uncalibrated / drifted models and
  exploration. Open health is always excluded; exclusions never fall back.
- Thompson sampling is gated strictly on ``system_mode == 'adaptive'`` AND
  ``tunable.thompson_enabled`` (default false) AND low-risk reversible task,
  and only fires with probability ``tunable.exploration_rate``.
- A cascade plan is advisory only (``advisory_only=True``, ``executed=False``);
  it is offered only when evidence is sufficient, policy allows it, costs and
  latencies are credible, and expected cost (primary + verification + failed
  escalation) is strictly cheaper than direct escalation.

Parallel groups are read from ``task.metadata['parallel_groups']``: a list of
groups, each a list of role indices or role names (each name matches the next
unassigned occurrence of that role). Roles not covered form serial singleton
stages in their original order. Without metadata every role is its own serial
stage.
"""

from __future__ import annotations

import hashlib
import itertools
import random
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .capabilities import infer_model_family, lookup_calibrated_score
from .policy import build_role_denylist
from .statistics import percentile

HEALTH_STATES = ("unknown", "healthy", "degraded", "open", "half_open")
HEALTH_FACTORS: Dict[str, float] = {
    "healthy": 1.0,
    "unknown": 1.0,
    "degraded": 0.75,
    "half_open": 0.6,
    "open": 0.0,
}
DEFAULT_SLO_SECONDS = 90.0
DEFAULT_UNKNOWN_LATENCY_MS = 30000.0
DEFAULT_SHRINK_STRENGTH = 4.0
DEFAULT_UNKNOWN_COST_PENALTY_USD = 0.25
DEFAULT_REFERENCE_INPUT_TOKENS = 20_000
DEFAULT_REFERENCE_OUTPUT_TOKENS = 4_000
DEFAULT_BEAM_WIDTH = 3
DEFAULT_PARALLEL_ENUM_ROLES = 3
DEFAULT_PARALLEL_CANDIDATES_PER_ROLE = 10
DEFAULT_PARALLEL_COMBINATIONS = 2000
VERIFICATION_ROLES = ("reviewer", "critic", "verifier")


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------

def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _stable_hash(*parts: Any) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()[:16]


def _round(value: Optional[float], digits: int = 6) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), digits)


def _positive_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")) or num <= 0.0:
        return None
    return num


def _non_negative_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")) or num < 0.0:
        return default
    return num


def _resolve_seed(task: Any, rng_seed: Optional[int]) -> int:
    if rng_seed is not None:
        try:
            return int(rng_seed)
        except (TypeError, ValueError):
            pass
    task_id = str(_field(task, "task_id", "") or "")
    return int(hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:8], 16)


# ---------------------------------------------------------------------------
# Latency / quality / cost resolution
# ---------------------------------------------------------------------------

def _resolve_latency(
    profile: Any,
    task_class: str,
    role: str,
) -> Dict[str, Any]:
    """Resolve latency value and health.

    Value priority: latency_by_task_role['tc::role'] -> latency.task -> calls
    level (latency / avg_latency_ms).
    Health is aggregated across every present level by severity (open >
    half_open > degraded > healthy > unknown), so a call-level ``open`` can
    never be masked by a local unknown/healthy value.
    """
    healths: List[str] = []
    samples: Optional[float] = None
    ms: Optional[float] = None
    source = "unknown_fallback"

    def _note(entry: Mapping[str, Any]) -> None:
        nonlocal samples
        raw_health = entry.get("health")
        if raw_health in HEALTH_STATES:
            healths.append(str(raw_health))
        if samples is None and entry.get("samples") is not None:
            samples = _non_negative_float(entry.get("samples"), None)

    def _take(entry: Mapping[str, Any], src: str) -> None:
        nonlocal ms, source
        if ms is None:
            candidate_ms = _positive_float(entry.get("effective_ms"))
            if candidate_ms is not None:
                ms = candidate_ms
                source = src

    if isinstance(profile, Mapping):
        by_pair = profile.get("latency_by_task_role")
        pair_entry = None
        if isinstance(by_pair, Mapping):
            pair_entry = by_pair.get(f"{task_class}::{role}")
        if isinstance(pair_entry, Mapping):
            _note(pair_entry)
            _take(pair_entry, "latency_by_task_role")

        lat = profile.get("latency")
        if isinstance(lat, Mapping):
            raw_task = lat.get("task")
            task_entry = None
            if isinstance(raw_task, Mapping):
                if "effective_ms" in raw_task or "health" in raw_task:
                    task_entry = raw_task
                else:
                    keyed = raw_task.get(f"{task_class}::{role}")
                    if not isinstance(keyed, Mapping):
                        keyed = raw_task.get(task_class)
                    if isinstance(keyed, Mapping):
                        task_entry = keyed
            if isinstance(task_entry, Mapping):
                _note(task_entry)
                _take(task_entry, "latency_task")
            _note(lat)
            _take(lat, "latency")

        if ms is None:
            avg = _positive_float(profile.get("avg_latency_ms"))
            if avg is not None:
                ms = avg
                source = "avg_latency_ms"

    health_state = "unknown"
    for severity in ("open", "half_open", "degraded", "healthy"):
        if severity in healths:
            health_state = severity
            break
    return {
        "ms": ms,
        "source": source,
        "health": health_state,
        "health_factor": HEALTH_FACTORS.get(health_state, 1.0),
        "samples": samples if samples is not None else 0.0,
        "unknown": ms is None,
    }


def _lookup_entry_stats(
    profile: Mapping[str, Any],
    task_class: str,
    role: str,
    conservative: bool,
) -> Tuple[float, str, float, float]:
    """Mirror lookup_calibrated_score priority and also return sample counts.

    Returns ``(samples, source_level, positive, negative)``.
    """
    field = "credible_lower" if conservative else "bayesian_mean"

    pair_entry = (profile.get("by_task_class_and_role") or {}).get(f"{task_class}::{role}")
    if isinstance(pair_entry, Mapping) and pair_entry.get(field) is not None:
        pos = _non_negative_float(pair_entry.get("positive"), 0.0) or 0.0
        neg = _non_negative_float(pair_entry.get("negative"), 0.0) or 0.0
        ess = _non_negative_float(pair_entry.get("effective_sample_size"), None)
        samples = ess if ess is not None else pos + neg
        return samples, "task_class_role", pos, neg

    tc_entry = (profile.get("by_task_class") or {}).get(task_class)
    if isinstance(tc_entry, Mapping) and tc_entry.get(field) is not None:
        pos = _non_negative_float(tc_entry.get("positive"), 0.0) or 0.0
        neg = _non_negative_float(tc_entry.get("negative"), 0.0) or 0.0
        ess = _non_negative_float(tc_entry.get("effective_sample_size"), None)
        samples = ess if ess is not None else pos + neg
        return samples, "task_class", pos, neg

    role_entry = (profile.get("by_role") or {}).get(role)
    if isinstance(role_entry, Mapping) and role_entry.get(field) is not None:
        pos = _non_negative_float(role_entry.get("positive"), 0.0) or 0.0
        neg = _non_negative_float(role_entry.get("negative"), 0.0) or 0.0
        ess = _non_negative_float(role_entry.get("effective_sample_size"), None)
        samples = ess if ess is not None else pos + neg
        return samples, "role", pos, neg

    total = _non_negative_float(profile.get("verified_attribution_samples"), 0.0) or 0.0
    ess = _non_negative_float(profile.get("effective_sample_size"), None)
    samples = ess if ess is not None else total
    rate = profile.get("weighted_success_rate")
    if rate is None:
        rate = profile.get("bayesian_mean")
    if rate is not None and total > 0:
        success = max(0.0, min(1.0, float(rate)))
        return samples, "overall", success * total, (1.0 - success) * total
    return samples, "overall", 0.0, 0.0


def _resolve_quality(
    profile: Any,
    task_class: str,
    role: str,
    conservative: bool,
    shrink_k: float,
) -> Dict[str, Any]:
    if not isinstance(profile, Mapping):
        return {
            "raw_score": 0.5,
            "shrunk_score": 0.5,
            "samples": 0.0,
            "source_level": "prior",
            "calibration_status": "unknown",
            "uncalibrated": True,
            "drift_detected": False,
            "positive": 0.0,
            "negative": 0.0,
        }

    status = str(profile.get("calibration_status") or "unknown")
    drift = bool(profile.get("drift_detected"))
    score = lookup_calibrated_score(
        dict(profile),
        task_class=task_class,
        role=role,
        conservative=conservative,
    )
    if score is None:
        return {
            "raw_score": 0.5,
            "shrunk_score": 0.5,
            "samples": 0.0,
            "source_level": "prior",
            "calibration_status": status,
            "uncalibrated": True,
            "drift_detected": drift,
            "positive": 0.0,
            "negative": 0.0,
        }

    samples, level, pos, neg = _lookup_entry_stats(profile, task_class, role, conservative)
    k = max(0.0, float(shrink_k))
    shrunk = (samples * float(score) + k * 0.5) / (samples + k) if (samples + k) > 0 else 0.5
    return {
        "raw_score": float(score),
        "shrunk_score": float(shrunk),
        "samples": float(samples),
        "source_level": level,
        "calibration_status": status,
        "uncalibrated": status in ("unknown", "insufficient_data"),
        "drift_detected": drift,
        "positive": float(pos),
        "negative": float(neg),
    }


def _estimate_pricing_prior_usd(
    pricing: Any,
    model_id: str,
    task: Any,
) -> Optional[float]:
    """Derive a deterministic reference per-call USD prior from policy pricing.

    Used only when empirical ``avg_cost_usd`` is absent; never treated as billed cost
    and never accepted as empirical cost for advisory cascade savings.
    """
    if not isinstance(pricing, Mapping):
        return None
    models = pricing.get("models")
    if not isinstance(models, Mapping):
        return None
    entry = models.get(model_id)
    if not isinstance(entry, Mapping):
        return None
    in_rate = _non_negative_float(entry.get("input_per_1m_usd"), None)
    out_rate = _non_negative_float(entry.get("output_per_1m_usd"), None)
    if in_rate is None or out_rate is None:
        return None
    raw_in_tok = _field(task, "max_input_tokens_per_call", None)
    raw_out_tok = _field(task, "max_output_tokens_per_call", None)
    if (
        isinstance(raw_in_tok, int) and not isinstance(raw_in_tok, bool) and raw_in_tok >= 0
        and isinstance(raw_out_tok, int) and not isinstance(raw_out_tok, bool) and raw_out_tok >= 0
    ):
        in_tokens = raw_in_tok
        out_tokens = raw_out_tok
    else:
        in_tokens = DEFAULT_REFERENCE_INPUT_TOKENS
        out_tokens = DEFAULT_REFERENCE_OUTPUT_TOKENS
    return round(((in_tokens * in_rate) + (out_tokens * out_rate)) / 1_000_000.0, 8)


def evaluate_candidate_qualification(
    *,
    latency_health: str,
    drift_detected: bool,
    uncalibrated: bool,
    strict: bool,
    strict_context: str,
    enforce_uncalibrated_on_strict: bool = True,
) -> Optional[str]:
    """Return a hard exclusion reason for a candidate, or None if eligible.

    Shared between ``routing.py`` and ``scheduler.py`` so open-health and strict
    drift/uncalibrated gating stay aligned.
    """
    if latency_health == "open":
        return "health_open"
    if strict:
        if enforce_uncalibrated_on_strict and uncalibrated:
            return f"uncalibrated_on_{strict_context}"
        if drift_detected:
            return f"drift_detected_on_{strict_context}"
    return None


def is_core_deliberation_role(role: str, deliberation_level: Optional[str], task: Any) -> bool:
    """Core deliberation seats vs. ordinary D0 verification checks."""
    return role in VERIFICATION_ROLES and (
        deliberation_level in ("D1", "D2", "D3")
        or _field(task, "risk_level") == "high"
        or _field(task, "task_class") in ("arch_decision", "high_impact_decision", "conflict_resolution")
    )


def role_mode_weights_for(
    role: str,
    task: Any,
    deliberation_level: Optional[str],
    tunable: Mapping[str, Any],
) -> Dict[str, float]:
    mode = _field(task, "mode", "auto") or "auto"
    weights = tunable.get("mode_weights", {}) or {}
    if mode == "auto" and is_core_deliberation_role(role, deliberation_level, task):
        return weights.get("quality", {"cost": 0.1, "latency": 0.05, "violation": 0.6})
    return weights.get(mode, {"cost": 0.35, "latency": 0.15, "violation": 0.5})


def tier_preference_for_role(role: str, deliberation_level: Optional[str], task: Any) -> Tuple[str, ...]:
    if is_core_deliberation_role(role, deliberation_level, task):
        return ("flagship", "balanced", "fast")
    if role in VERIFICATION_ROLES:
        return ("balanced", "fast", "flagship")
    if role == "researcher":
        return ("fast", "balanced", "flagship")
    if (
        _field(task, "risk_level") == "high"
        or not _field(task, "reversible", True)
        or _field(task, "task_class") in ("complex_bugfix", "refactor_large", "high_impact_decision", "arch_decision")
    ):
        return ("flagship", "balanced", "fast")
    return ("balanced", "fast", "flagship")


def resolve_model_constraints(task: Any) -> Dict[str, Any]:
    """Read explicit metadata.model_constraints only; free-text mentions never constrain models."""
    meta = _field(task, "metadata", None)
    raw = meta.get("model_constraints") if isinstance(meta, Mapping) else None
    if not isinstance(raw, Mapping):
        raw = {}

    def _ids(val: Any) -> set:
        if isinstance(val, str):
            return {val.strip()} if val.strip() else set()
        if isinstance(val, (list, tuple, set)):
            return {str(v).strip() for v in val if str(v).strip()}
        return set()

    include_only: Optional[set] = None
    if "include_only_models" in raw and isinstance(raw.get("include_only_models"), (list, tuple, set)):
        include_only = _ids(raw.get("include_only_models"))

    pin_by_role: Dict[str, set] = {}
    raw_pin = raw.get("pin_by_role")
    if isinstance(raw_pin, Mapping):
        for role_key, val in raw_pin.items():
            pin_by_role[str(role_key)] = _ids(val)

    return {
        "exclude_models": _ids(raw.get("exclude_models")),
        "include_only_models": include_only,
        "pin_by_role": pin_by_role,
        "warnings": [],
    }


def has_trusted_strict_price(entry: Any) -> bool:
    """Strict budget accepts policy/channel prices, never reference-only, unknown, or stale prices."""
    if not isinstance(entry, Mapping):
        return False
    if entry.get("input_per_1m_usd") is None or entry.get("output_per_1m_usd") is None:
        return False
    if entry.get("price_origin", "policy") in ("reference", "unknown"):
        return False
    if entry.get("is_stale", False):
        return False
    return True


def _build_tier_lookup(tunable: Mapping[str, Any]) -> Tuple[Dict[str, str], bool]:
    raw = tunable.get("model_tiers") if isinstance(tunable, Mapping) else None
    if not isinstance(raw, Mapping):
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


def _unknown_cost_fallback_usd(
    candidates: Sequence[str],
    profiles: Mapping[str, Any],
    pricing: Mapping[str, Any],
    task: Any,
    tunable: Mapping[str, Any],
) -> float:
    priors: List[float] = []
    empirical: List[float] = []
    for mid in candidates:
        prof = profiles.get(mid)
        if isinstance(prof, Mapping):
            val = _non_negative_float(prof.get("avg_cost_usd"), None)
            if val is not None:
                empirical.append(val)
        pv = _estimate_pricing_prior_usd(pricing, mid, task)
        if pv is not None:
            priors.append(pv)
    known = empirical or priors
    if known:
        ordered = sorted(known)
        med = percentile(ordered, 50.0)
        if med is not None:
            return float(med)
    fallback = _non_negative_float(tunable.get("unknown_cost_penalty_usd"), None)
    return float(fallback) if fallback is not None else DEFAULT_UNKNOWN_COST_PENALTY_USD


def evaluate_role_candidates(
    role: str,
    candidates: Sequence[str],
    profiles: Mapping[str, Any],
    task: Any,
    policy: Mapping[str, Any],
    deliberation_level: Optional[str] = None,
    kind_map: Optional[Mapping[str, str]] = None,
    intelligence_signals: Optional[Mapping[str, Any]] = None,
    enforce_uncalibrated_on_strict: bool = True,
    tie_seed: Optional[Any] = None,
) -> Dict[str, Any]:
    """Single source of truth for per-role hard qualification and baseline utility scoring."""
    tunable = policy.get("tunable", {}) if isinstance(policy, Mapping) else {}
    pricing = policy.get("pricing", {}) if isinstance(policy, Mapping) else {}
    pricing_models = pricing.get("models", {}) if isinstance(pricing, Mapping) else {}
    if not isinstance(pricing_models, Mapping):
        pricing_models = {}
    role_denylist = build_role_denylist(tunable)
    constraints = resolve_model_constraints(task)

    task_class = str(_field(task, "task_class", "") or "")
    task_id = str(_field(task, "task_id", "") or "")
    risk_level = str(_field(task, "risk_level", "low") or "low")
    reversible_raw = _field(task, "reversible", True)
    reversible = True if reversible_raw is None else bool(reversible_raw)
    strict_risk = risk_level == "high" or not reversible
    strict_context = "high_risk" if risk_level == "high" else "irreversible"
    budget_strict = _field(task, "budget_mode", "controlled") == "strict"
    shrink_k = _non_negative_float(tunable.get("small_sample_shrink_strength"), DEFAULT_SHRINK_STRENGTH)
    if shrink_k is None:
        shrink_k = DEFAULT_SHRINK_STRENGTH

    is_core = is_core_deliberation_role(role, deliberation_level, task)
    rw = role_mode_weights_for(role, task, deliberation_level, tunable)
    tier_order = tier_preference_for_role(role, deliberation_level, task)
    tier_rank_map = {t: i for i, t in enumerate(tier_order)}
    tier_index, has_tiers = _build_tier_lookup(tunable)

    unknown_cost_fallback = _unknown_cost_fallback_usd(candidates, profiles, pricing, task, tunable)
    seed_part = tie_seed if tie_seed is not None else task_id

    excluded: Dict[str, str] = {}
    global_excluded: Dict[str, str] = {}
    items: Dict[str, Dict[str, Any]] = {}
    role_denied: List[str] = []

    for mid in candidates:
        mid = str(mid)
        if mid in constraints["exclude_models"] or (
            constraints["include_only_models"] is not None and mid not in constraints["include_only_models"]
        ):
            excluded[mid] = "explicit_model_constraint_excluded"
            global_excluded[mid] = "explicit_model_constraint_excluded"
            continue
        if role in role_denylist.get(mid, ()):
            excluded[mid] = f"role_denied:{role}"
            role_denied.append(mid)
            continue

        prof = profiles.get(mid)
        q = _resolve_quality(prof, task_class, role, strict_risk, shrink_k)
        lat = _resolve_latency(prof, task_class, role)
        drift_flag = bool(q["drift_detected"] or (isinstance(prof, Mapping) and prof.get("drift_detected")))
        reason = evaluate_candidate_qualification(
            latency_health=lat["health"],
            drift_detected=drift_flag,
            uncalibrated=bool(q["uncalibrated"]),
            strict=strict_risk,
            strict_context=strict_context,
            enforce_uncalibrated_on_strict=enforce_uncalibrated_on_strict,
        )
        if reason is not None:
            excluded[mid] = reason
            global_excluded[mid] = reason
            continue

        if budget_strict and not has_trusted_strict_price(pricing_models.get(mid)):
            excluded[mid] = "no_trusted_price_for_strict_budget"
            global_excluded[mid] = "no_trusted_price_for_strict_budget"
            continue
        if kind_map is not None and kind_map.get(mid) == "reference_only":
            excluded[mid] = "reference_only_not_local"
            global_excluded[mid] = "reference_only_not_local"
            continue

        pinned = constraints["pin_by_role"].get(role)
        if pinned and mid not in pinned:
            excluded[mid] = "not_pinned_for_role"
            continue

        local_cal = (not q["uncalibrated"]) and (
            lookup_calibrated_score(prof if isinstance(prof, dict) else dict(prof) if isinstance(prof, Mapping) else None,
                                    task_class=task_class, role=role, conservative=strict_risk) is not None
        )
        sig = (intelligence_signals or {}).get(mid, {}) if isinstance(intelligence_signals, Mapping) else {}
        fused = sig.get("fused_score") if isinstance(sig, Mapping) else None
        if fused is not None and not isinstance(fused, (int, float)):
            fused = None
        utility_quality = float(q["raw_score"]) if (local_cal and q["samples"] <= 0) else float(q["shrunk_score"])
        if not local_cal and q["samples"] <= 0 and fused is not None:
            utility_quality = float(fused) / 100.0
        has_quality_evidence = bool(local_cal or fused is not None)

        prior_usd = _estimate_pricing_prior_usd(pricing, mid, task)
        cost_info = _resolve_cost(prof, unknown_cost_fallback, prior_usd)
        cost = float(cost_info["usd"])
        violation = float(prof.get("protocol_violation_rate") or 0.0) if isinstance(prof, Mapping) else 0.0
        lat_ms = lat["ms"]
        utility = (
            utility_quality
            - float(rw.get("cost", 0.35)) * cost
            - float(rw.get("violation", 0.5)) * violation
            - float(rw.get("latency", 0.15)) * ((lat_ms or 0.0) / 60000.0)
        )
        tier_name = tier_index.get(mid, "unassigned")
        tier_rank = tier_rank_map.get(tier_name, 3) if has_tiers else 0
        demoted = 1 if (is_core and has_quality_evidence and utility_quality < 0.5) else 0
        tie_hash = _stable_hash(seed_part, task_id, role, mid)

        if is_core:
            sort_key: Tuple[Any, ...] = (demoted, tier_rank, -round(utility, 9), tie_hash, mid)
        else:
            sort_key = (
                0 if has_quality_evidence else 1,
                -round(utility, 9) if has_quality_evidence else tier_rank,
                tier_rank if has_quality_evidence else -round(utility, 9),
                tie_hash,
                mid,
            )

        items[mid] = {
            "model_id": mid,
            "quality": q,
            "utility_quality": utility_quality,
            "has_quality_evidence": has_quality_evidence,
            "cost": cost_info,
            "latency": lat,
            "violation": violation,
            "tier_name": tier_name,
            "tier_rank": tier_rank,
            "demoted": demoted,
            "utility": utility,
            "sort_key": sort_key,
            "cal_status": "calibrated" if has_quality_evidence else "uncalibrated",
            "ess": q["samples"],
        }

    eligible = sorted(items.keys(), key=lambda m: items[m]["sort_key"])
    return {
        "role": role,
        "is_core": is_core,
        "eligible": eligible,
        "excluded": excluded,
        "items": items,
        "role_denied": role_denied,
        "global_excluded": global_excluded,
    }


def _resolve_cost(
    profile: Any,
    fallback_usd: float,
    pricing_prior_usd: Optional[float] = None,
) -> Dict[str, Any]:
    if isinstance(profile, Mapping):
        raw = _non_negative_float(profile.get("avg_cost_usd"), None)
        if raw is not None:
            return {"usd": float(raw), "source": "avg_cost_usd", "unknown": False}
    if pricing_prior_usd is not None:
        return {"usd": float(pricing_prior_usd), "source": "pricing_prior", "unknown": False}
    return {"usd": float(fallback_usd), "source": "unknown_fallback", "unknown": True}


# ---------------------------------------------------------------------------
# Stage resolution
# ---------------------------------------------------------------------------

def _resolve_stages(
    roles: Sequence[str],
    task: Any,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    warnings: List[str] = []
    n = len(roles)
    metadata = _field(task, "metadata", {}) or {}
    raw_groups = metadata.get("parallel_groups") if isinstance(metadata, Mapping) else None

    assigned: Dict[int, int] = {}
    stages_raw: List[Dict[str, Any]] = []

    if raw_groups is not None:
        if not isinstance(raw_groups, (list, tuple)):
            warnings.append("task.metadata.parallel_groups is not a list; treating all roles as serial stages.")
            raw_groups = None
        else:
            for group_idx, group in enumerate(raw_groups):
                if not isinstance(group, (list, tuple)) or not group:
                    warnings.append(f"parallel_groups[{group_idx}] is empty or invalid; ignored.")
                    continue
                indices: List[int] = []
                valid = True
                for item in group:
                    if isinstance(item, bool):
                        valid = False
                        break
                    if isinstance(item, int):
                        if 0 <= item < n and item not in assigned and item not in indices:
                            indices.append(item)
                        else:
                            valid = False
                            break
                    elif isinstance(item, str):
                        match = None
                        for i, role_name in enumerate(roles):
                            if role_name == item and i not in assigned and i not in indices:
                                match = i
                                break
                        if match is None:
                            valid = False
                            break
                        indices.append(match)
                    else:
                        valid = False
                        break
                if not valid or not indices:
                    warnings.append(
                        f"parallel_groups[{group_idx}] contains unknown/duplicate role references; ignored."
                    )
                    continue
                for i in indices:
                    assigned[i] = group_idx
                stages_raw.append({
                    "role_indices": indices,
                    "parallel": len(indices) > 1,
                })

    for i in range(n):
        if i not in assigned:
            stages_raw.append({"role_indices": [i], "parallel": False})

    stages_raw.sort(key=lambda s: min(s["role_indices"]))
    for stage_no, stage in enumerate(stages_raw):
        stage["stage"] = stage_no
        stage["roles"] = [roles[i] for i in stage["role_indices"]]
    return stages_raw, warnings


# ---------------------------------------------------------------------------
# Optimization
# ---------------------------------------------------------------------------

def _slo_penalty(latency_ms: float, slo_seconds: float) -> float:
    slo = slo_seconds if slo_seconds > 0 else DEFAULT_SLO_SECONDS
    ratio = (max(0.0, latency_ms) / 1000.0) / slo
    return ratio + 2.0 * max(0.0, ratio - 1.0) ** 2


def _combo_hash(seed: int, task_id: str, choices: Sequence[Tuple[int, str]]) -> str:
    return _stable_hash(seed, task_id, *[f"{ri}:{m}" for ri, m in sorted(choices)])


def _optimize(
    stages: List[Dict[str, Any]],
    roles: Sequence[str],
    records_by_role: Dict[int, Dict[str, Dict[str, Any]]],
    eligible_by_role: Dict[int, List[str]],
    role_terms: Dict[int, Dict[str, float]],
    quality_eff: Dict[int, Dict[str, float]],
    lat_w: float,
    slo_seconds: float,
    tunable: Mapping[str, Any],
    seed: int,
    task_id: str,
    warnings: List[str],
    core_penalty: Optional[Mapping[int, Mapping[str, float]]] = None,
) -> Dict[str, Any]:
    core_penalty = core_penalty or {}

    def _cp(role_idx: int, model_id: str) -> float:
        return float(core_penalty.get(role_idx, {}).get(model_id, 0.0))

    def _cp_sum(choices: Any) -> float:
        return sum(_cp(ri, m) for ri, m in choices)

    beam_width = max(1, int(tunable.get("scheduler_beam_width", DEFAULT_BEAM_WIDTH)))
    max_enum_roles = max(1, int(tunable.get("scheduler_max_parallel_enumeration_roles", DEFAULT_PARALLEL_ENUM_ROLES)))
    max_cand = max(1, int(tunable.get("scheduler_max_parallel_candidates_per_role", DEFAULT_PARALLEL_CANDIDATES_PER_ROLE)))
    max_combos = max(1, int(tunable.get("scheduler_max_parallel_combinations", DEFAULT_PARALLEL_COMBINATIONS)))

    def _model_sort_key(role_idx: int, model_id: str) -> Tuple[float, float, float, str]:
        return (
            _cp(role_idx, model_id),
            -round(role_terms[role_idx][model_id], 9),
            -round(quality_eff[role_idx][model_id], 9),
            _stable_hash(seed, task_id, roles[role_idx], model_id),
        )

    def _stage_options(role_indices: List[int]) -> List[Dict[str, Any]]:
        if len(role_indices) == 1:
            ri = role_indices[0]
            models = sorted(eligible_by_role[ri], key=lambda m: _model_sort_key(ri, m))
            options = []
            for m in models:
                rec = records_by_role[ri][m]
                options.append({
                    "choices": ((ri, m),),
                    "role_term": role_terms[ri][m],
                    "quality_sum": quality_eff[ri][m],
                    "latency_ms": rec["latency_ms"],
                })
            return options

        if len(role_indices) <= max_enum_roles:
            pools = []
            for ri in role_indices:
                models = sorted(eligible_by_role[ri], key=lambda m: _model_sort_key(ri, m))
                if len(models) > max_cand:
                    warnings.append(
                        f"Parallel group role '{roles[ri]}' has {len(models)} candidates; truncated to top "
                        f"{max_cand} (scheduler_max_parallel_candidates_per_role)."
                    )
                    models = models[:max_cand]
                pools.append(models)
            total = 1
            for pool in pools:
                total *= len(pool)
            truncated = False
            combos: List[Dict[str, Any]] = []
            for combo in itertools.product(*pools):
                if len(combos) >= max_combos:
                    truncated = True
                    break
                choices = tuple(zip(role_indices, combo))
                role_term_sum = sum(role_terms[ri][m] for ri, m in choices)
                quality_sum = sum(quality_eff[ri][m] for ri, m in choices)
                makespan = max(records_by_role[ri][m]["latency_ms"] for ri, m in choices)
                combos.append({
                    "choices": choices,
                    "role_term": role_term_sum,
                    "quality_sum": quality_sum,
                    "latency_ms": makespan,
                })
            if truncated:
                warnings.append(
                    f"Parallel group {role_indices} exceeded bounded enumeration cap "
                    f"({max_combos} combinations); truncated deterministically."
                )
            combos.sort(key=lambda o: (
                _cp_sum(o["choices"]),
                -round(o["role_term"] - lat_w * _slo_penalty(o["latency_ms"], slo_seconds), 9),
                -round(o["quality_sum"], 9),
                round(o["latency_ms"], 6),
                _combo_hash(seed, task_id, o["choices"]),
            ))
            return combos[:beam_width]

        # Larger parallel group: greedy bounded selection.
        chosen: List[Tuple[int, str]] = []
        role_term_sum = 0.0
        quality_sum = 0.0
        makespan = 0.0
        for ri in role_indices:
            best = None
            for m in sorted(eligible_by_role[ri], key=lambda x: _model_sort_key(ri, x)):
                rec = records_by_role[ri][m]
                new_makespan = max(makespan, rec["latency_ms"])
                incremental = role_terms[ri][m] - lat_w * (
                    _slo_penalty(new_makespan, slo_seconds) - _slo_penalty(makespan, slo_seconds)
                )
                key = (
                    _cp(ri, m),
                    -round(incremental, 9),
                    -round(quality_eff[ri][m], 9),
                    _stable_hash(seed, task_id, roles[ri], m),
                )
                if best is None or key < best[0]:
                    best = (key, m, new_makespan)
            assert best is not None
            _, model_id, makespan = best
            chosen.append((ri, model_id))
            role_term_sum += role_terms[ri][model_id]
            quality_sum += quality_eff[ri][model_id]
        return [{
            "choices": tuple(chosen),
            "role_term": role_term_sum,
            "quality_sum": quality_sum,
            "latency_ms": makespan,
        }]

    partials: List[Dict[str, Any]] = [{
        "choices": {},
        "role_terms": 0.0,
        "quality_sum": 0.0,
        "latency_ms": 0.0,
    }]

    for stage in stages:
        options = _stage_options(stage["role_indices"])
        if not options:
            continue
        expanded: List[Dict[str, Any]] = []
        for partial in partials:
            for option in options:
                new_choices = dict(partial["choices"])
                for ri, m in option["choices"]:
                    new_choices[ri] = m
                latency = partial["latency_ms"] + option["latency_ms"]
                expanded.append({
                    "choices": new_choices,
                    "role_terms": partial["role_terms"] + option["role_term"],
                    "quality_sum": partial["quality_sum"] + option["quality_sum"],
                    "latency_ms": latency,
                })
        expanded.sort(key=lambda p: (
            _cp_sum(p["choices"].items()),
            -round(p["role_terms"] - lat_w * _slo_penalty(p["latency_ms"], slo_seconds), 9),
            -round(p["quality_sum"], 9),
            _combo_hash(seed, task_id, sorted(p["choices"].items())),
        ))
        partials = expanded[:beam_width]

    def _family_collisions(choices: Mapping[int, str]) -> int:
        seen: Dict[str, int] = {}
        collisions = 0
        for ri in sorted(choices):
            fam = infer_model_family(choices[ri])
            collisions += seen.get(fam, 0)
            seen[fam] = seen.get(fam, 0) + 1
        return collisions

    best = None
    for partial in partials:
        choices = partial["choices"]
        total_latency = partial["latency_ms"]
        penalty = _slo_penalty(total_latency, slo_seconds)
        objective = partial["role_terms"] - lat_w * penalty
        collisions = _family_collisions(choices)
        key = (
            _cp_sum(choices.items()),
            -round(objective, 9),
            -round(partial["quality_sum"], 9),
            collisions,
            _combo_hash(seed, task_id, sorted(choices.items())),
        )
        if best is None or key < best[0]:
            best = (key, {
                "choices": dict(choices),
                "objective": objective,
                "total_latency_ms": total_latency,
                "slo_penalty": penalty,
                "family_collisions": collisions,
            })
    if best is None:
        return {"choices": {}, "objective": 0.0, "total_latency_ms": 0.0, "slo_penalty": 0.0, "family_collisions": 0}
    return best[1]


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def plan_assignment(
    roles: Sequence[str],
    candidates: Sequence[str],
    profiles: Optional[Mapping[str, Any]],
    task: Any,
    policy: Mapping[str, Any],
    rng_seed: Optional[int] = None,
    kind_map: Optional[Mapping[str, str]] = None,
    intelligence_signals: Optional[Mapping[str, Any]] = None,
    deliberation_level: Optional[str] = None,
) -> Dict[str, Any]:
    """Plan model assignments per role. Pure function; returns a JSON dict."""
    roles_list = [str(r) for r in (roles or [])]
    candidates_list = [str(c) for c in (candidates or [])]
    profiles_map: Mapping[str, Any] = profiles if isinstance(profiles, Mapping) else {}
    policy_map: Mapping[str, Any] = policy if isinstance(policy, Mapping) else {}
    tunable: Mapping[str, Any] = policy_map.get("tunable", {}) or {}
    guardrails: Mapping[str, Any] = policy_map.get("frozen_guardrails", {}) or {}

    system_mode = str(policy_map.get("system_mode", "observe"))
    task_class = str(_field(task, "task_class", "") or "")
    task_id = str(_field(task, "task_id", "") or "")
    risk_level = str(_field(task, "risk_level", "low") or "low")
    reversible = bool(_field(task, "reversible", True)) if _field(task, "reversible", True) is not None else True
    mode = str(_field(task, "mode", "auto") or "auto")

    seed = _resolve_seed(task, rng_seed)
    warnings: List[str] = []

    if not roles_list:
        return {
            "selected_models": [],
            "excluded": {},
            "warnings": ["No roles requested; nothing to assign."],
            "is_exploration": False,
            "assignments": [],
            "cascade_plan": {
                "status": "not_applicable",
                "advisory_only": True,
                "executed": False,
                "reason": "no roles requested",
            },
            "stages": [],
            "slo": {
                "task_class": task_class,
                "slo_seconds": _slo_seconds_for(tunable, task_class),
                "task_latency_ms": 0.0,
                "slo_ratio": 0.0,
                "slo_penalty": 0.0,
            },
            "objective": 0.0,
            "objective_breakdown": {
                "quality_term": 0.0,
                "cost_term": 0.0,
                "risk_term": 0.0,
                "slo_term": 0.0,
                "family_collisions": 0,
                "objective": 0.0,
            },
            "seed": seed,
            "system_mode": system_mode,
            "thompson_enabled": bool(tunable.get("thompson_enabled", False)),
            "exploration": {
                "gate_eligible": False,
                "thompson_enabled": bool(tunable.get("thompson_enabled", False)),
                "exploration_rate": float(tunable.get("exploration_rate", 0.05)),
                "draw": None,
                "triggered": False,
            },
            "mode_weights": {},
            "candidate_models": list(candidates_list),
        }

    slo_seconds = _slo_seconds_for(tunable, task_class)
    stages, stage_warnings = _resolve_stages(roles_list, task)
    warnings.extend(stage_warnings)

    strict = risk_level == "high" or not reversible
    strict_context = "high_risk" if risk_level == "high" else "irreversible"
    shrink_k = _non_negative_float(tunable.get("small_sample_shrink_strength"), DEFAULT_SHRINK_STRENGTH) or 0.0
    forbid_unverified_high = bool(guardrails.get("forbid_unverified_model_exploration_on_high_risk", True))
    min_samples = int(tunable.get("min_samples_for_model_preference", 20))

    mode_weights = (tunable.get("mode_weights", {}) or {}).get(
        mode, {"cost": 0.35, "latency": 0.15, "violation": 0.5}
    ) or {"cost": 0.35, "latency": 0.15, "violation": 0.5}
    cost_w = float(mode_weights.get("cost", 0.35))
    lat_w = float(mode_weights.get("latency", 0.15))
    viol_w = float(mode_weights.get("violation", 0.5))
    quality_w = float(tunable.get("scheduler_quality_weight", 1.0))

    thompson_enabled = bool(tunable.get("thompson_enabled", False))
    exploration_rate = _non_negative_float(tunable.get("exploration_rate"), 0.05) or 0.0
    gate_eligible = (
        system_mode == "adaptive"
        and thompson_enabled
        and risk_level == "low"
        and reversible
        and not (risk_level == "high" and forbid_unverified_high)
    )
    rng = random.Random(seed)
    draw: Optional[float] = None
    triggered = False
    if gate_eligible and exploration_rate > 0.0:
        draw = rng.random()
        triggered = draw < exploration_rate
    is_exploration = bool(triggered)
    if is_exploration:
        warnings.append(
            f"Thompson sampling exploration triggered (seed={seed}, draw={draw:.4f} < "
            f"exploration_rate={exploration_rate}); low-risk reversible adaptive task only."
        )

    # Known-cost conservative fallback (median of empirical avg costs, or pricing priors when cold-start).
    pricing = policy.get("pricing", {}) if isinstance(policy, Mapping) else {}
    pricing_priors: Dict[str, float] = {}
    known_empirical_costs: List[float] = []
    for c in candidates_list:
        prof = profiles_map.get(c)
        if isinstance(prof, Mapping):
            val = _non_negative_float(prof.get("avg_cost_usd"), None)
            if val is not None:
                known_empirical_costs.append(val)
        prior_val = _estimate_pricing_prior_usd(pricing, c, task)
        if prior_val is not None:
            pricing_priors[c] = prior_val
    known_costs = known_empirical_costs or list(pricing_priors.values())
    if known_costs:
        median_cost = percentile(known_costs, 50.0)
        unknown_cost_fallback = float(median_cost) if median_cost is not None else DEFAULT_UNKNOWN_COST_PENALTY_USD
    else:
        unknown_cost_fallback = float(
            tunable.get("unknown_cost_penalty_usd", DEFAULT_UNKNOWN_COST_PENALTY_USD)
        )

    # Build base per (role, model) records.
    role_denylist = build_role_denylist(tunable)
    constraints = resolve_model_constraints(task)
    pricing_models = pricing.get("models", {}) if isinstance(pricing, Mapping) else {}
    if not isinstance(pricing_models, Mapping):
        pricing_models = {}
    budget_strict = _field(task, "budget_mode", "controlled") == "strict"

    def _default_extra_exclusion(mid: str, role: str) -> Optional[str]:
        if mid in constraints["exclude_models"] or (
            constraints["include_only_models"] is not None and mid not in constraints["include_only_models"]
        ):
            return "explicit_model_constraint_excluded"
        if budget_strict and not has_trusted_strict_price(pricing_models.get(mid)):
            return "no_trusted_price_for_strict_budget"
        if kind_map is not None and kind_map.get(mid) == "reference_only":
            return "reference_only_not_local"
        return None

    use_role_eval = deliberation_level is not None
    role_evals: Dict[int, Dict[str, Any]] = {}
    core_penalty: Optional[Dict[int, Dict[str, float]]] = {} if use_role_eval else None

    records_by_role: Dict[int, Dict[str, Dict[str, Any]]] = {}
    excluded_by_role: Dict[int, Dict[str, str]] = {}
    eligible_by_role: Dict[int, List[str]] = {}

    for ri, role in enumerate(roles_list):
        records_by_role[ri] = {}
        excluded_by_role[ri] = {}
        ev: Optional[Dict[str, Any]] = None
        if use_role_eval:
            ev = evaluate_role_candidates(
                role,
                candidates_list,
                profiles_map,
                task,
                policy,
                deliberation_level=deliberation_level,
                kind_map=kind_map,
                intelligence_signals=intelligence_signals,
                enforce_uncalibrated_on_strict=(not is_core_deliberation_role(role, deliberation_level, task)),
                tie_seed=_resolve_seed(task, rng_seed),
            )
            role_evals[ri] = ev

        for model_id in candidates_list:
            prof = profiles_map.get(model_id)
            quality = _resolve_quality(
                prof,
                task_class=task_class,
                role=role,
                conservative=strict,
                shrink_k=shrink_k,
            )
            latency = _resolve_latency(prof, task_class, role)
            cost = _resolve_cost(
                prof,
                unknown_cost_fallback,
                pricing_prior_usd=pricing_priors.get(model_id),
            )
            violation_raw = None
            if isinstance(prof, Mapping):
                violation_raw = _non_negative_float(prof.get("protocol_violation_rate"), None)
            violation = float(violation_raw) if violation_raw is not None else 0.0
            drift_penalty = 0.15 if quality["drift_detected"] else 0.0
            uncalibrated_penalty = 0.25 if quality["uncalibrated"] else 0.0
            risk_raw = min(1.0, violation + drift_penalty + uncalibrated_penalty)

            records_by_role[ri][model_id] = {
                "model_id": model_id,
                "family": infer_model_family(model_id),
                "quality": quality,
                "latency": latency,
                "cost": cost,
                "violation_rate": violation,
                "violation_rate_missing": violation_raw is None,
                "drift_penalty": drift_penalty,
                "uncalibrated_penalty": uncalibrated_penalty,
                "risk_raw": risk_raw,
            }

            if ev is not None:
                reason = ev["excluded"].get(model_id)
                item = ev["items"].get(model_id)
                if item is not None:
                    records_by_role[ri][model_id]["utility_quality"] = item["utility_quality"]
            else:
                if role in role_denylist.get(model_id, ()):
                    reason = f"role_denied:{role}"
                else:
                    reason = evaluate_candidate_qualification(
                        latency_health=latency["health"],
                        drift_detected=bool(quality["drift_detected"]),
                        uncalibrated=bool(quality["uncalibrated"]),
                        strict=strict,
                        strict_context=strict_context,
                        enforce_uncalibrated_on_strict=True,
                    )
                    if reason is None:
                        reason = _default_extra_exclusion(model_id, role)
            if reason is not None:
                excluded_by_role[ri][model_id] = reason
                records_by_role[ri][model_id]["excluded_reason"] = reason

    # Exclusions are hard: never fall back to open-health models, and on
    # high-risk / irreversible tasks never fall back to uncalibrated/drifted ones.
    for ri, role in enumerate(roles_list):
        elig = [c for c in candidates_list if c not in excluded_by_role[ri]]
        if candidates_list and not elig:
            warnings.append(
                f"All candidates were excluded for role '{role}'; role left unassigned (no fallback to "
                "open-health models or, on strict tasks, uncalibrated/drifted models)."
            )
        eligible_by_role[ri] = elig

    if not candidates_list:
        warnings.append(
            "No candidate models supplied; selected_models is empty and assignments have no selected model."
        )

    # Latency fallback (conservative non-zero) per role among eligible models.
    unknown_latency_warned = False
    for ri in range(len(roles_list)):
        elig = eligible_by_role[ri]
        known_lat = [
            records_by_role[ri][m]["latency"]["ms"]
            for m in elig
            if records_by_role[ri][m]["latency"]["ms"] is not None
        ]
        if known_lat:
            fallback_ms = max(known_lat)
        else:
            fallback_ms = float(tunable.get("unknown_latency_fallback_ms", DEFAULT_UNKNOWN_LATENCY_MS))
            if fallback_ms <= 0:
                fallback_ms = DEFAULT_UNKNOWN_LATENCY_MS
        for m in elig:
            lat = records_by_role[ri][m]["latency"]
            if lat["ms"] is None:
                lat["ms"] = fallback_ms
                lat["unknown"] = True
                lat["source"] = "unknown_fallback"
                if not unknown_latency_warned:
                    warnings.append(
                        f"Unknown latency for candidate(s) in role '{roles_list[ri]}'; imputed conservative "
                        f"non-zero {fallback_ms:.0f} ms."
                    )
                    unknown_latency_warned = True

    # Per-role normalization, TS sampling, and role terms.
    role_terms: Dict[int, Dict[str, float]] = {}
    quality_eff: Dict[int, Dict[str, float]] = {}
    for ri in range(len(roles_list)):
        elig = eligible_by_role[ri]
        models_sorted = sorted(elig)
        ts_samples: Dict[str, float] = {}
        if is_exploration:
            for m in models_sorted:
                q = records_by_role[ri][m]["quality"]
                alpha = 1.0 + max(0.0, q["positive"])
                beta = 1.0 + max(0.0, q["negative"])
                ts_samples[m] = rng.betavariate(alpha, beta)

        costs = [records_by_role[ri][m]["cost"]["usd"] for m in elig]
        risks = [records_by_role[ri][m]["risk_raw"] for m in elig]
        cost_min, cost_max = (min(costs), max(costs)) if costs else (0.0, 0.0)
        risk_min, risk_max = (min(risks), max(risks)) if risks else (0.0, 0.0)

        role_terms[ri] = {}
        quality_eff[ri] = {}
        unknown_cost_warned = False
        uncalibrated_warned = False
        rw_eff = (
            role_mode_weights_for(roles_list[ri], task, deliberation_level, tunable)
            if use_role_eval
            else mode_weights
        )
        rw_cost_w = float(rw_eff.get("cost", cost_w))
        rw_viol_w = float(rw_eff.get("violation", viol_w))
        for m in elig:
            rec = records_by_role[ri][m]
            q = rec["quality"]
            lat = rec["latency"]
            if is_exploration:
                base_quality = ts_samples[m]
            elif use_role_eval:
                base_quality = rec.get("utility_quality", q["shrunk_score"])
            else:
                base_quality = q["shrunk_score"]
            q_effective = float(base_quality) * float(lat["health_factor"])
            quality_eff[ri][m] = q_effective
            rec["quality"]["effective_score"] = q_effective
            rec["quality"]["sampling"] = "thompson" if is_exploration else "greedy"
            if is_exploration:
                rec["quality"]["thompson_sample"] = ts_samples[m]
            cost_norm = ((rec["cost"]["usd"] - cost_min) / (cost_max - cost_min)) if cost_max > cost_min else 0.0
            risk_norm = ((rec["risk_raw"] - risk_min) / (risk_max - risk_min)) if risk_max > risk_min else 0.0
            rec["cost"]["normalized"] = cost_norm
            rec["risk_normalized"] = risk_norm
            role_terms[ri][m] = (
                quality_w * q_effective
                - rw_cost_w * cost_norm
                - rw_viol_w * risk_norm
            )
            if use_role_eval and core_penalty is not None and role_evals[ri]["is_core"]:
                item = role_evals[ri]["items"][m]
                core_penalty.setdefault(ri, {})[m] = 1000.0 * float(item["demoted"]) + float(item["tier_rank"])
            rec["role_term"] = role_terms[ri][m]
            rec["latency_ms"] = float(lat["ms"])
            if rec["cost"]["unknown"] and not unknown_cost_warned:
                warnings.append(
                    f"Unknown average cost for candidate(s) in role '{roles_list[ri]}'; applied conservative "
                    f"fallback ${unknown_cost_fallback:.4f} instead of $0.0."
                )
                unknown_cost_warned = True
            if q["uncalibrated"] and not uncalibrated_warned and not strict:
                warnings.append(
                    f"Insufficient verified historical samples for role '{roles_list[ri]}' candidate(s); "
                    "quality uses a conservative 0.5 prior shrink and cold-start tie-breaking is deterministic."
                )
                uncalibrated_warned = True

    # Map stage lookup.
    stage_of_role: Dict[int, Dict[str, Any]] = {}
    for stage in stages:
        for ri in stage["role_indices"]:
            stage_of_role[ri] = stage

    choice_info: Dict[str, Any]
    if candidates_list:
        choice_info = _optimize(
            stages=stages,
            roles=roles_list,
            records_by_role=records_by_role,
            eligible_by_role=eligible_by_role,
            role_terms=role_terms,
            quality_eff=quality_eff,
            lat_w=lat_w,
            slo_seconds=slo_seconds,
            tunable=tunable,
            seed=seed,
            task_id=task_id,
            warnings=warnings,
            core_penalty=core_penalty,
        )
    else:
        choice_info = {
            "choices": {},
            "objective": 0.0,
            "total_latency_ms": 0.0,
            "slo_penalty": 0.0,
            "family_collisions": 0,
        }

    choices: Dict[int, str] = choice_info["choices"]
    selected_models = [choices.get(ri) for ri in range(len(roles_list))] if candidates_list else []

    # Global excluded dict: models excluded for every role.
    excluded_global: Dict[str, str] = {}
    if candidates_list and roles_list:
        for m in candidates_list:
            reasons = [excluded_by_role[ri].get(m) for ri in range(len(roles_list))]
            if all(r is not None for r in reasons) and reasons:
                excluded_global[m] = str(reasons[0])
    if excluded_global:
        warnings.append(
            "Excluded candidate model(s): "
            + ", ".join(f"{m} ({r})" for m, r in sorted(excluded_global.items()))
        )

    # Assignments (explainable breakdown) in role order.
    assignments: List[Dict[str, Any]] = []
    for ri, role in enumerate(roles_list):
        stage = stage_of_role.get(ri, {"stage": ri, "parallel": False})
        chosen = choices.get(ri)
        if chosen is None:
            assignments.append({
                "role": role,
                "stage": stage["stage"],
                "parallel_stage": bool(stage["parallel"]),
                "selected_model": None,
                "status": (
                    "unassigned_all_excluded_risk_gate"
                    if candidates_list and excluded_by_role[ri]
                    else "unassigned_no_candidates"
                ),
                "excluded_role_candidates": dict(excluded_by_role[ri]),
                "options_considered": [],
            })
            continue
        rec = records_by_role[ri][chosen]
        q = rec["quality"]
        lat = rec["latency"]
        cost = rec["cost"]
        options = []
        for m in sorted(eligible_by_role[ri], key=lambda x: (-round(role_terms[ri][x], 9), x)):
            orec = records_by_role[ri][m]
            options.append({
                "model_id": m,
                "family": orec["family"],
                "role_term": _round(orec["role_term"]),
                "quality_effective": _round(orec["quality"]["effective_score"]),
                "quality_shrunk": _round(orec["quality"]["shrunk_score"]),
                "samples": _round(orec["quality"]["samples"], 2),
                "latency_ms": _round(orec["latency_ms"], 1),
                "latency_source": orec["latency"]["source"],
                "latency_health": orec["latency"]["health"],
                "cost_usd": _round(orec["cost"]["usd"]),
                "cost_source": orec["cost"]["source"],
                "cost_normalized": _round(orec["cost"]["normalized"]),
                "risk_normalized": _round(orec["risk_normalized"]),
                "selected": m == chosen,
            })
        assignments.append({
            "role": role,
            "stage": stage["stage"],
            "parallel_stage": bool(stage["parallel"]),
            "selected_model": chosen,
            "family": rec["family"],
            "quality": {
                "raw_score": _round(q["raw_score"]),
                "shrunk_score": _round(q["shrunk_score"]),
                "effective_score": _round(q["effective_score"]),
                "samples": _round(q["samples"], 2),
                "source_level": q["source_level"],
                "calibration_status": q["calibration_status"],
                "uncalibrated": bool(q["uncalibrated"]),
                "drift_detected": bool(q["drift_detected"]),
                "evidence_sufficient": bool(
                    (not q["uncalibrated"]) and q["samples"] >= min_samples
                ),
                "health_factor": _round(lat["health_factor"]),
                "sampling": q.get("sampling", "greedy"),
                "thompson_sample": _round(q.get("thompson_sample")),
            },
            "latency": {
                "ms": _round(lat["ms"], 1),
                "source": lat["source"],
                "health": lat["health"],
                "samples": _round(lat["samples"], 2),
                "unknown_imputed": bool(lat["unknown"]),
                "health_factor": _round(lat["health_factor"]),
            },
            "cost": {
                "usd": _round(cost["usd"]),
                "source": cost["source"],
                "unknown_imputed": bool(cost["unknown"]),
                "normalized": _round(cost["normalized"]),
            },
            "risk": {
                "protocol_violation_rate": _round(rec["violation_rate"]),
                "protocol_violation_rate_missing": bool(rec["violation_rate_missing"]),
                "drift_penalty": _round(rec["drift_penalty"]),
                "uncalibrated_penalty": _round(rec["uncalibrated_penalty"]),
                "raw_total": _round(rec["risk_raw"]),
                "normalized": _round(rec["risk_normalized"]),
            },
            "score_breakdown": {
                "quality_term": _round(quality_w * q["effective_score"]),
                "cost_term": _round(-cost_w * cost["normalized"]),
                "risk_term": _round(-viol_w * rec["risk_normalized"]),
                "role_term": _round(rec["role_term"]),
            },
            "excluded_role_candidates": dict(excluded_by_role[ri]),
            "options_considered": options,
        })

    # Stage summary with makespan for parallel, additive for serial.
    stage_summaries: List[Dict[str, Any]] = []
    for stage in stages:
        models_in_stage = [choices.get(ri) for ri in stage["role_indices"]]
        if any(m is None for m in models_in_stage):
            makespan = 0.0
            stage_cost = 0.0
        else:
            makespan = max(records_by_role[ri][m]["latency_ms"] for ri, m in zip(stage["role_indices"], models_in_stage))
            stage_cost = sum(records_by_role[ri][m]["cost"]["usd"] for ri, m in zip(stage["role_indices"], models_in_stage))
        stage_summaries.append({
            "stage": stage["stage"],
            "roles": list(stage["roles"]),
            "parallel": bool(stage["parallel"]),
            "selected_models": list(models_in_stage),
            "latency_ms": _round(makespan, 1),
            "latency_mode": "makespan" if stage["parallel"] else "single",
            "cost_usd": _round(stage_cost),
        })

    total_latency_ms = float(choice_info["total_latency_ms"])
    slo_ratio = (total_latency_ms / 1000.0) / slo_seconds if slo_seconds > 0 else 0.0
    objective = float(choice_info["objective"])

    quality_term = 0.0
    cost_term = 0.0
    risk_term = 0.0
    for ri, m in choices.items():
        rec = records_by_role[ri][m]
        quality_term += quality_w * rec["quality"]["effective_score"]
        cost_term += -cost_w * rec["cost"]["normalized"]
        risk_term += -viol_w * rec["risk_normalized"]
    slo_term = -lat_w * float(choice_info["slo_penalty"])

    family_collisions = int(choice_info["family_collisions"])
    if family_collisions > 0 and len(roles_list) > 1:
        warnings.append(
            f"Fewer distinct inferred model families than roles ({family_collisions} family collision(s)); "
            "family diversity is only a secondary preference."
        )

    cascade_plan = _build_cascade_plan(
        roles=roles_list,
        candidates=candidates_list,
        profiles_map=profiles_map,
        records_by_role=records_by_role,
        excluded_by_role=excluded_by_role,
        eligible_by_role=eligible_by_role,
        choices=choices,
        task=task,
        task_class=task_class,
        risk_level=risk_level,
        reversible=reversible,
        system_mode=system_mode,
        tunable=tunable,
        min_samples=min_samples,
        strict=strict,
        seed=seed,
        task_id=task_id,
    )

    return {
        "selected_models": selected_models,
        "excluded": excluded_global,
        "warnings": warnings,
        "is_exploration": is_exploration,
        "assignments": assignments,
        "cascade_plan": cascade_plan,
        "stages": stage_summaries,
        "slo": {
            "task_class": task_class,
            "slo_seconds": _round(slo_seconds),
            "task_latency_ms": _round(total_latency_ms),
            "slo_ratio": _round(slo_ratio),
            "slo_penalty": _round(choice_info["slo_penalty"]),
        },
        "objective": _round(objective),
        "objective_breakdown": {
            "quality_term": _round(quality_term),
            "cost_term": _round(cost_term),
            "risk_term": _round(risk_term),
            "slo_term": _round(slo_term),
            "family_collisions": family_collisions,
            "objective": _round(objective),
        },
        "seed": seed,
        "system_mode": system_mode,
        "thompson_enabled": thompson_enabled,
        "exploration": {
            "gate_eligible": bool(gate_eligible),
            "thompson_enabled": thompson_enabled,
            "exploration_rate": _round(exploration_rate),
            "draw": _round(draw),
            "triggered": bool(triggered),
        },
        "mode_weights": {
            "cost": _round(cost_w),
            "latency": _round(lat_w),
            "violation": _round(viol_w),
            "quality": _round(quality_w),
        },
        "candidate_models": list(candidates_list),
    }


def _slo_seconds_for(tunable: Mapping[str, Any], task_class: str) -> float:
    slo_cfg = tunable.get("slo_seconds")
    if isinstance(slo_cfg, Mapping):
        value = _positive_float(slo_cfg.get(task_class))
        if value is not None:
            return value
    return DEFAULT_SLO_SECONDS


# ---------------------------------------------------------------------------
# Advisory cascade plan
# ---------------------------------------------------------------------------

def _build_cascade_plan(
    roles: Sequence[str],
    candidates: Sequence[str],
    profiles_map: Mapping[str, Any],
    records_by_role: Dict[int, Dict[str, Dict[str, Any]]],
    excluded_by_role: Dict[int, Dict[str, str]],
    eligible_by_role: Dict[int, List[str]],
    choices: Mapping[int, str],
    task: Any,
    task_class: str,
    risk_level: str,
    reversible: bool,
    system_mode: str,
    tunable: Mapping[str, Any],
    min_samples: int,
    strict: bool,
    seed: int,
    task_id: str,
) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "status": "not_applicable",
        "advisory_only": True,
        "executed": False,
        "reason": "",
    }

    def _withheld(reason: str) -> Dict[str, Any]:
        out = dict(base)
        out["status"] = "withheld"
        out["reason"] = reason
        return out

    if not roles or not candidates:
        out = dict(base)
        out["reason"] = "no roles or no candidate models"
        return out

    enabled = bool(tunable.get("cascade_enabled", True))
    if not enabled:
        return _withheld("cascade_enabled is false in policy tunable")

    if system_mode not in ("assist", "adaptive"):
        return _withheld(f"system_mode='{system_mode}' does not allow cascade suggestions")

    if strict:
        return _withheld(
            f"task is {('high-risk' if risk_level == 'high' else 'irreversible')}; cascade suggestions are withheld"
        )

    primary_model = choices.get(0)
    if primary_model is None:
        return _withheld("no model selected for the first role")

    primary_rec = records_by_role[0][primary_model]
    primary_q = primary_rec["quality"]

    def _evidence_ok(rec: Dict[str, Any]) -> bool:
        q = rec["quality"]
        return (not q["uncalibrated"]) and q["samples"] >= min_samples and not q["drift_detected"]

    if not _evidence_ok(primary_rec):
        return _withheld(
            f"insufficient evidence for primary model '{primary_model}' "
            f"(samples={primary_q['samples']:.1f} < required {min_samples} or uncalibrated/drifted)"
        )

    # Escalation candidate: eligible for first role, sufficient evidence, higher quality.
    escalation_pool = [
        m for m in eligible_by_role.get(0, [])
        if m != primary_model and _evidence_ok(records_by_role[0][m])
    ]
    if not escalation_pool:
        return _withheld("no stronger calibrated escalation model with sufficient evidence")

    def _has_empirical_cost(rec: Dict[str, Any]) -> bool:
        return (not rec["cost"]["unknown"]) and rec["cost"].get("source") == "avg_cost_usd"

    if (not _has_empirical_cost(primary_rec)) or primary_rec["latency"]["unknown"]:
        return _withheld(f"primary model '{primary_model}' lacks credible cost or latency data")

    def _esc_key(m: str) -> Tuple[float, float, str]:
        rec = records_by_role[0][m]
        return (
            -round(rec["quality"]["shrunk_score"], 9),
            rec["cost"]["usd"],
            _stable_hash(seed, task_id, "cascade", m),
        )

    escalation_model = min(escalation_pool, key=_esc_key)
    escalation_rec = records_by_role[0][escalation_model]
    if escalation_rec["quality"]["shrunk_score"] <= primary_q["shrunk_score"] + 1e-9:
        return _withheld(
            f"no escalation model with higher shrunk quality than primary '{primary_model}'"
        )
    if (not _has_empirical_cost(escalation_rec)) or escalation_rec["latency"]["unknown"]:
        return _withheld(f"escalation model '{escalation_model}' lacks credible cost or latency data")

    # Verification cost: prefer an already-assigned verification role, else cheapest calibrated model.
    verification_role_idx: Optional[int] = None
    for ri, role in enumerate(roles):
        if role in VERIFICATION_ROLES:
            verification_role_idx = ri
            break
    verification_model: Optional[str] = None
    verification_cost = 0.0
    verification_source = "unavailable_zero"
    if verification_role_idx is not None and choices.get(verification_role_idx) is not None:
        verification_model = choices[verification_role_idx]
        vrec = records_by_role[verification_role_idx][verification_model]
        if (not _has_empirical_cost(vrec)) or vrec["latency"]["unknown"]:
            return _withheld(
                f"verification model '{verification_model}' lacks credible cost or latency data"
            )
        verification_cost = vrec["cost"]["usd"]
        verification_source = "assigned_verification_role"
    else:
        calibrated_costs = [
            rec["cost"]["usd"]
            for ri in range(len(roles))
            for m, rec in records_by_role[ri].items()
            if (m not in excluded_by_role[ri]) and rec["quality"]["samples"] >= min_samples
            and not rec["quality"]["uncalibrated"] and _has_empirical_cost(rec)
        ]
        if calibrated_costs:
            verification_cost = min(calibrated_costs)
            verification_source = "estimated_cheapest_calibrated"

    if verification_source == "unavailable_zero":
        return _withheld("no credible verification cost available")

    primary_cost = primary_rec["cost"]["usd"]
    escalation_cost = escalation_rec["cost"]["usd"]
    success_prob = max(0.0, min(1.0, float(primary_q["shrunk_score"])))
    failure_prob = 1.0 - success_prob
    expected_total_cost = primary_cost + failure_prob * (verification_cost + escalation_cost)
    direct_escalation_cost = escalation_cost
    if not (expected_total_cost < direct_escalation_cost - 1e-9):
        return _withheld(
            f"expected cascade cost ${expected_total_cost:.4f} is not cheaper than direct escalation "
            f"${direct_escalation_cost:.4f} after verification and failure escalation"
        )

    out = {
        "status": "available",
        "advisory_only": True,
        "executed": False,
        "trigger": "verification_failure_or_low_confidence",
        "primary_role": roles[0],
        "primary_model": primary_model,
        "primary_cost_usd": _round(primary_cost),
        "primary_expected_success": _round(success_prob),
        "escalation_model": escalation_model,
        "escalation_cost_usd": _round(escalation_cost),
        "escalation_quality": _round(escalation_rec["quality"]["shrunk_score"]),
        "verification_role": roles[verification_role_idx] if verification_role_idx is not None else None,
        "verification_model": verification_model,
        "verification_cost_usd": _round(verification_cost),
        "verification_cost_source": verification_source,
        "expected_failure_probability": _round(failure_prob),
        "expected_total_cost_usd": _round(expected_total_cost),
        "direct_escalation_cost_usd": _round(direct_escalation_cost),
        "savings_vs_direct_escalation_usd": _round(direct_escalation_cost - expected_total_cost),
        "cost_effective_vs_direct": bool(expected_total_cost <= direct_escalation_cost),
        "min_samples_required": int(min_samples),
        "reason": (
            "Advisory cascade only: try the cheaper primary, verify, and escalate on failure or low confidence. "
            "Not executed by the scheduler."
        ),
    }
    return out

