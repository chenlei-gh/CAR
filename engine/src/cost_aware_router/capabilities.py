"""Dynamic model capability calibration with honest uncertainty and drift detection.

Rules:
- Only `deterministic` and `human` verified outcomes contribute to calibrated reliability.
- Uses stage-level `attributions` when available so flawed initial proposals are NOT
  credited when a later reviewer/fixer rescued the task.
- Applies exponential time decay and flags recent performance drops as drift.
- Never invents composite scores when samples are below the configured threshold.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .ledger import Ledger
from .recovery import TOOL_ENV_FAILURE_ERRORS
from .statistics import (
    beta_posterior,
    cvar,
    ewma,
    ewma_and_cusum_drift,
    hierarchical_beta_posterior,
    is_finite_number,
    percentile,
)

_POSITIVE_CONTRIB = {"initial_correct", "caught_defect", "fixed_defect", "valid_arbitration"}
_NEGATIVE_CONTRIB = {"initial_flawed", "sycophantic_flip", "negative_flip"}
_TRUSTED_VERIFICATION = {"deterministic", "human"}

_LATENCY_WINDOW_SIZE = 50
_LATENCY_MIN_SAMPLES = 5
_LATENCY_PRIOR_STRENGTH = 5.0
_LATENCY_SLOW_FACTOR = 2.0
_LATENCY_DEGRADED_STREAK = 2
_LATENCY_OPEN_STREAK = 3
_LATENCY_COOLDOWN_SECONDS = 300.0
_LATENCY_HALF_OPEN_SUCCESSES = 2
_OBSERVATION_DURATION_SOURCES = {"end_to_end", "host", "manual"}


def build_capability_profiles(
    ledger: Ledger,
    min_samples: int = 20,
    half_life_days: float = 30.0,
    drift_window_size: int = 10,
    drift_drop_threshold: float = 0.25,
    reference_now: Optional[datetime] = None,
    include_observations: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Aggregate calibrated per-model profiles across task classes and roles.

    Experience observations are opt-in and feed latency only. They never contribute to
    attribution, verification, reliability, or drift calibration.
    """
    now = reference_now or datetime.now(timezone.utc)
    calls = ledger.list_calls(limit=None)
    attributions = ledger.list_attributions()
    observations = ledger.list_experiences() if include_observations else []

    # Build model -> chronological call/attribution stats
    by_model_calls: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in calls:
        by_model_calls[c["model_id"]].append(c)

    by_model_attr: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for a in attributions:
        by_model_attr[a["model_id"]].append(a)

    by_model_observations: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for observation in observations:
        model_id = observation.get("model_id")
        if isinstance(model_id, str) and model_id:
            # Exact IDs are isolation boundaries; never collapse aliases or families.
            by_model_observations[model_id].append(observation)

    all_models = sorted(
        set(by_model_calls.keys()) | set(by_model_attr.keys()) | set(by_model_observations.keys())
    )
    profiles: Dict[str, Dict[str, Any]] = {}

    for model_id in all_models:
        model_calls = sorted(by_model_calls[model_id], key=lambda x: x["created_at"])
        model_attrs = sorted(by_model_attr[model_id], key=lambda x: (x["created_at"], x.get("id", 0)))
        model_observations = by_model_observations[model_id]

        # Protocol compliance from actual structural/citation checks
        checked_calls = [c for c in model_calls if c["protocol_valid"] is not None]
        protocol_valid_count = sum(1 for c in checked_calls if c["protocol_valid"] == 1)
        protocol_violation_rate: Optional[float] = (
            round(1.0 - (protocol_valid_count / len(checked_calls)), 4)
            if checked_calls
            else None
        )

        # Cost & latency aggregates (only from calls that actually reported them)
        cost_vals = [float(c["cost_usd"]) for c in model_calls if c["cost_usd"] is not None]
        lat_vals = [int(c["latency_ms"]) for c in model_calls if c["latency_ms"] is not None]
        estimated_cost_calls = sum(
            1 for c in model_calls if c["cost_usd"] is not None and c.get("cost_is_estimated") == 1
        )
        unknown_cost_calls = sum(1 for c in model_calls if c["cost_usd"] is None)
        total_calls_n = len(model_calls)
        unknown_cost_ratio = round(unknown_cost_calls / total_calls_n, 4) if total_calls_n else 0.0
        estimated_cost_ratio = (
            round(estimated_cost_calls / len(cost_vals), 4) if cost_vals else 0.0
        )

        error_calls = [c for c in model_calls if c["error_kind"] is not None]
        # Single source of truth with recovery.py: tool/environment failures (including
        # tool_failure) are excluded from model reliability accounting.
        non_model_env_errors = [
            c for c in error_calls if c["error_kind"] in TOOL_ENV_FAILURE_ERRORS
        ]

        # Stage-level attributed reliability (only trusted verification)
        trusted_events: List[Tuple[float, float, str, str, str]] = []
        role_stats: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"positive": 0, "negative": 0, "_w_pos": 0.0, "_w_neg": 0.0}
        )
        class_stats: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"positive": 0, "negative": 0, "_w_pos": 0.0, "_w_neg": 0.0}
        )
        class_role_stats: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"positive": 0, "negative": 0, "_w_pos": 0.0, "_w_neg": 0.0}
        )

        for attr in model_attrs:
            if attr.get("verification_type") not in _TRUSTED_VERIFICATION:
                continue
            contrib = attr["contribution"]
            weight = _time_decay_weight(attr["created_at"], now, half_life_days)
            tc = attr["task_class"]
            role = attr["role"]
            pair_key = f"{tc}::{role}"
            if contrib in _POSITIVE_CONTRIB:
                score = 1.0
                role_stats[role]["positive"] += 1
                role_stats[role]["_w_pos"] += weight
                class_stats[tc]["positive"] += 1
                class_stats[tc]["_w_pos"] += weight
                class_role_stats[pair_key]["positive"] += 1
                class_role_stats[pair_key]["_w_pos"] += weight
            elif contrib in _NEGATIVE_CONTRIB:
                score = 0.0
                role_stats[role]["negative"] += 1
                role_stats[role]["_w_neg"] += weight
                class_stats[tc]["negative"] += 1
                class_stats[tc]["_w_neg"] += weight
                class_role_stats[pair_key]["negative"] += 1
                class_role_stats[pair_key]["_w_neg"] += weight
            else:
                continue
            trusted_events.append((weight, score, attr["created_at"], role, tc))

        total_trusted = len(trusted_events)
        weighted_pos = sum(w * s for w, s, _, _, _ in trusted_events)
        weighted_denom = sum(w for w, _, _, _, _ in trusted_events)
        weighted_neg = max(0.0, weighted_denom - weighted_pos)
        weighted_success: Optional[float] = (
            round(weighted_pos / weighted_denom, 4)
            if weighted_denom > 0
            else None
        )

        overall_post = (
            beta_posterior(weighted_pos, weighted_neg, alpha_prior=1.0, beta_prior=1.0)
            if weighted_denom > 0
            else None
        )
        parent_mean = overall_post["bayesian_mean"] if overall_post else 0.5

        # Hierarchical Empirical-Bayes shrinkage for task_class, role, and (task_class, role)
        formatted_class_stats: Dict[str, Dict[str, Any]] = {}
        for tc, st in class_stats.items():
            post = hierarchical_beta_posterior(st["_w_pos"], st["_w_neg"], parent_mean=parent_mean)
            formatted_class_stats[tc] = {
                "positive": st["positive"],
                "negative": st["negative"],
                "bayesian_mean": post["bayesian_mean"],
                "credible_lower": post["credible_lower"],
                "credible_upper": post["credible_upper"],
                "effective_sample_size": post["effective_sample_size"],
            }

        formatted_role_stats: Dict[str, Dict[str, Any]] = {}
        for role, st in role_stats.items():
            post = hierarchical_beta_posterior(st["_w_pos"], st["_w_neg"], parent_mean=parent_mean)
            formatted_role_stats[role] = {
                "positive": st["positive"],
                "negative": st["negative"],
                "bayesian_mean": post["bayesian_mean"],
                "credible_lower": post["credible_lower"],
                "credible_upper": post["credible_upper"],
                "effective_sample_size": post["effective_sample_size"],
            }

        formatted_pair_stats: Dict[str, Dict[str, Any]] = {}
        for pair_key, st in class_role_stats.items():
            tc = pair_key.split("::", 1)[0]
            tc_parent = formatted_class_stats.get(tc, {}).get("bayesian_mean", parent_mean)
            post = hierarchical_beta_posterior(st["_w_pos"], st["_w_neg"], parent_mean=tc_parent)
            formatted_pair_stats[pair_key] = {
                "positive": st["positive"],
                "negative": st["negative"],
                "bayesian_mean": post["bayesian_mean"],
                "credible_lower": post["credible_lower"],
                "credible_upper": post["credible_upper"],
                "effective_sample_size": post["effective_sample_size"],
            }

        # Drift detection: window drop + EWMA/CUSUM sustained downward shift
        scores_series = [s for _, s, _, _, _ in trusted_events]
        cusum_threshold = max(1.5, float(drift_window_size) * float(drift_drop_threshold))
        cusum_info = ewma_and_cusum_drift(
            scores_series,
            allowance_k=0.05,
            threshold_h=cusum_threshold,
        )
        cusum_drift = bool(
            len(trusted_events) >= max(10, drift_window_size)
            and cusum_info["drift_detected"]
        )

        drift_detected = False
        drift_note = None
        if len(trusted_events) >= drift_window_size + 5:
            recent = trusted_events[-drift_window_size:]
            prior = trusted_events[:-drift_window_size]
            recent_rate = sum(s for _, s, _, _, _ in recent) / len(recent)
            prior_rate = sum(s for _, s, _, _, _ in prior) / len(prior)
            if prior_rate - recent_rate >= drift_drop_threshold:
                drift_detected = True
                drift_note = (
                    f"Recent success rate dropped from {prior_rate:.2f} to {recent_rate:.2f} "
                    f"across last {drift_window_size} verified attributions."
                )

        if not drift_detected and cusum_drift:
            drift_detected = True
            drift_note = (
                f"Sustained downward drift detected by CUSUM "
                f"(cusum={cusum_info['cusum_downward']:.2f} >= {cusum_threshold:.2f}, "
                f"ewma={cusum_info['ewma']})."
            )

        if total_trusted == 0:
            calibration_status = "unknown"
        elif drift_detected:
            calibration_status = "drifted"
        elif total_trusted < min_samples:
            calibration_status = "insufficient_data"
        else:
            calibration_status = "calibrated"

        # Detect observed version changes
        versions = sorted({c["model_version"] for c in model_calls if c.get("model_version")})
        last_verified = trusted_events[-1][2] if trusted_events else None

        profile: Dict[str, Any] = {
            "model_id": model_id,
            "calibration_status": calibration_status,
            "verified_attribution_samples": total_trusted,
            "effective_sample_size": overall_post["effective_sample_size"] if overall_post else 0.0,
            "total_calls_logged": total_calls_n,
            "weighted_success_rate": weighted_success,
            "bayesian_mean": overall_post["bayesian_mean"] if overall_post else None,
            "credible_lower": overall_post["credible_lower"] if overall_post else None,
            "credible_upper": overall_post["credible_upper"] if overall_post else None,
            "protocol_violation_rate": protocol_violation_rate,
            "avg_cost_usd": round(sum(cost_vals) / len(cost_vals), 6) if cost_vals else None,
            "cost_p50_usd": percentile(cost_vals, 50.0),
            "cost_p95_usd": percentile(cost_vals, 95.0),
            "cost_cvar95_usd": cvar(cost_vals, 0.95),
            "unknown_cost_ratio": unknown_cost_ratio,
            "estimated_cost_ratio": estimated_cost_ratio,
            "avg_latency_ms": round(sum(lat_vals) / len(lat_vals), 1) if lat_vals else None,
            "latency_p95_ms": percentile(lat_vals, 95.0),
            "env_error_count": len(non_model_env_errors),
            "observed_versions": versions,
            "ewma": cusum_info["ewma"],
            "cusum_downward": cusum_info["cusum_downward"],
            "cusum_drift_detected": cusum_drift,
            "drift_detected": drift_detected,
            "drift_note": drift_note,
            "last_verified_at": last_verified,
            "by_role": formatted_role_stats,
            "by_task_class": formatted_class_stats,
            "by_task_class_and_role": formatted_pair_stats,
        }

        if include_observations:
            # Calls and tasks have different units of meaning. Keep their distributions and
            # circuit breakers independent instead of pooling call latency with task duration.
            call_latency = _build_latency_profile(model_calls, now, scope="call")
            task_latency = _build_latency_profile(model_observations, now, scope="task")
            by_pair: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for observation in model_observations:
                task_class = observation.get("task_class")
                role = observation.get("role")
                if isinstance(task_class, str) and task_class and isinstance(role, str) and role:
                    by_pair[f"{task_class}::{role}"].append(observation)
            profile["latency_by_task_role"] = {
                pair_key: _build_latency_profile(
                    pair_observations,
                    now,
                    scope="task",
                    parent_effective_ms=task_latency["effective_ms"],
                )
                for pair_key, pair_observations in sorted(by_pair.items())
            }
            call_latency["task"] = task_latency
            profile["latency"] = call_latency

        profiles[model_id] = profile

    return profiles


def _build_latency_profile(
    rows: List[Dict[str, Any]],
    reference_now: datetime,
    *,
    scope: str,
    parent_effective_ms: Optional[float] = None,
) -> Dict[str, Any]:
    """Build one call-scoped or task-scoped recent latency and circuit profile."""
    now = _as_utc(reference_now)
    events = _latency_events(rows, scope)
    recent = events[-_LATENCY_WINDOW_SIZE:]
    durations = [event["duration_ms"] for event in recent if event["duration_ms"] is not None]

    state = "closed"
    baseline_values: List[float] = []
    consecutive_slow = 0
    half_open_successes = 0
    opened_at: Optional[datetime] = None
    last_trip_at: Optional[datetime] = None
    recovered = False

    for event in events:
        timestamp = event["timestamp"]
        duration = event["duration_ms"]
        baseline = percentile(baseline_values, 50.0)
        is_slow = bool(
            duration is not None
            and baseline is not None
            and baseline > 0.0
            and duration > _LATENCY_SLOW_FACTOR * baseline
        )

        if state == "open":
            assert opened_at is not None
            if (timestamp - opened_at).total_seconds() < _LATENCY_COOLDOWN_SECONDS:
                # Cooldown suppresses both premature recovery and further streak accounting.
                continue
            state = "half_open"
            consecutive_slow = 0
            half_open_successes = 0

        if state == "half_open":
            if event["timeout"] or is_slow:
                state = "open"
                opened_at = timestamp
                last_trip_at = timestamp
                half_open_successes = 0
                recovered = False
            elif duration is not None:
                half_open_successes += 1
                baseline_values.append(duration)
                baseline_values = baseline_values[-_LATENCY_WINDOW_SIZE:]
                if half_open_successes >= _LATENCY_HALF_OPEN_SUCCESSES:
                    state = "closed"
                    opened_at = None
                    consecutive_slow = 0
                    recovered = True
            continue

        if event["timeout"]:
            # An explicit timeout has no reliable duration, but is unambiguous circuit evidence.
            state = "open"
            opened_at = timestamp
            last_trip_at = timestamp
            half_open_successes = 0
            recovered = False
            continue
        if duration is None:
            continue
        if is_slow:
            consecutive_slow += 1
            if consecutive_slow >= _LATENCY_OPEN_STREAK:
                state = "open"
                opened_at = timestamp
                last_trip_at = timestamp
                half_open_successes = 0
                recovered = False
            elif consecutive_slow >= _LATENCY_DEGRADED_STREAK:
                state = "degraded"
            continue

        baseline_values.append(duration)
        baseline_values = baseline_values[-_LATENCY_WINDOW_SIZE:]
        consecutive_slow = 0
        if state == "degraded":
            state = "closed"

    cooldown_until = (
        opened_at + timedelta(seconds=_LATENCY_COOLDOWN_SECONDS) if opened_at is not None else None
    )
    if state == "open" and cooldown_until is not None and now >= cooldown_until:
        state = "half_open"
        consecutive_slow = 0
        half_open_successes = 0

    if state in ("open", "half_open"):
        health = state
    elif state == "degraded":
        health = "degraded"
    elif not events or (len(durations) < _LATENCY_MIN_SAMPLES and not recovered):
        health = "unknown"
    else:
        # One slow sample alone never degrades a healthy profile.
        health = "healthy"

    p50_ms = percentile(durations, 50.0)
    ewma_ms = ewma(durations)
    samples = len(durations)
    p95_ms = percentile(durations, 95.0)
    cvar90_ms = cvar(durations, 0.90)
    # Avoid treating a single maximum as a reliable tail. Recent slowdowns
    # must still be visible even when most of the window was fast.
    estimate = ewma_ms
    if samples >= 20:
        estimate = max(ewma_ms, 0.4 * p50_ms + 0.3 * p95_ms + 0.3 * cvar90_ms)
    local_weight: Optional[float] = None
    if parent_effective_ms is not None:
        local_weight = samples / (samples + _LATENCY_PRIOR_STRENGTH)
        if ewma_ms is None:
            effective_ms = parent_effective_ms
            estimation = "parent_fallback"
        else:
            effective_ms = round(
                local_weight * estimate + (1.0 - local_weight) * parent_effective_ms,
                6,
            )
            estimation = "parent_shrinkage"
    elif samples >= _LATENCY_MIN_SAMPLES and ewma_ms is not None:
        effective_ms = round(estimate, 6)
        estimation = "tail_adjusted_ewma" if samples >= 20 else "ewma"
    else:
        effective_ms = None
        estimation = "insufficient_data" if samples else "unknown"

    baseline_ms = percentile(baseline_values, 50.0)
    result: Dict[str, Any] = {
        "scope": scope,
        "effective_ms": effective_ms,
        "samples": samples,
        "health": health,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "cvar90_ms": cvar90_ms,
        "ewma_ms": ewma_ms,
        "estimation": estimation,
        "parent_effective_ms": parent_effective_ms,
        "local_weight": round(local_weight, 6) if local_weight is not None else None,
        "window_size": _LATENCY_WINDOW_SIZE,
        "events": len(recent),
        "timeout_count": sum(1 for event in recent if event["timeout"]),
        "consecutive_slow": consecutive_slow,
        "slow_baseline_ms": baseline_ms,
        "slow_threshold_ms": (
            round(_LATENCY_SLOW_FACTOR * baseline_ms, 6) if baseline_ms is not None else None
        ),
        "half_open_successes": half_open_successes,
        "cooldown_seconds": _LATENCY_COOLDOWN_SECONDS,
        "last_trip_at": _isoformat(last_trip_at),
        "cooldown_until": _isoformat(cooldown_until),
        "last_event_at": events[-1]["created_at"] if events else None,
    }
    if scope == "task":
        result["duration_sources"] = _counts(
            event["duration_source"] for event in recent if event["duration_source"] is not None
        )
        result["complexity"] = _counts(
            event["complexity"] for event in recent if event["complexity"] is not None
        )
        retries = [event["retry_count"] for event in recent if event["retry_count"] is not None]
        result["retried_events"] = sum(1 for value in retries if value > 0)
        result["avg_retry_count"] = round(sum(retries) / len(retries), 4) if retries else None
    return result


def _latency_events(rows: List[Dict[str, Any]], scope: str) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for index, row in enumerate(rows):
        timestamp = _parse_timestamp(row.get("created_at"))
        if timestamp is None:
            continue
        if scope == "task":
            source = row.get("duration_source")
            duration = (
                _positive_number(row.get("duration_ms"))
                if source in _OBSERVATION_DURATION_SOURCES
                else None
            )
            timeout = _is_true(row.get("timeout")) or row.get("error_kind") == "timeout"
            retry_count = _non_negative_int(row.get("retry_count"))
            complexity = row.get("complexity") if isinstance(row.get("complexity"), str) else None
        else:
            source = None
            duration = _positive_number(row.get("latency_ms"))
            timeout = row.get("error_kind") in ("timeout", "network_timeout")
            retry_count = None
            complexity = None
        if duration is None and not timeout:
            continue
        events.append(
            {
                "timestamp": timestamp,
                "created_at": row.get("created_at"),
                "duration_ms": duration,
                "duration_source": source if duration is not None else None,
                "timeout": timeout,
                "retry_count": retry_count,
                "complexity": complexity,
                "index": index,
            }
        )
    events.sort(key=lambda event: (event["timestamp"], event["index"]))
    return events


def _positive_number(value: Any) -> Optional[float]:
    if not is_finite_number(value) or float(value) <= 0.0:
        return None
    return float(value)


def _non_negative_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _is_true(value: Any) -> bool:
    return value is True or (isinstance(value, int) and not isinstance(value, bool) and value == 1)


def _parse_timestamp(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _as_utc(parsed)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)



def _isoformat(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def _counts(values: Iterable[Any]) -> Dict[str, int]:
    counts: Dict[str, int] = defaultdict(int)
    for value in values:
        counts[str(value)] += 1
    return dict(sorted(counts.items()))


def lookup_calibrated_score(
    profile: Optional[Dict[str, Any]],
    task_class: Optional[str] = None,
    role: Optional[str] = None,
    conservative: bool = False,
) -> Optional[float]:
    """Return hierarchically shrunk Bayesian score (or conservative lower bound) for a model.

    Resolution priority:
    1. (task_class, role) pair if available
    2. task_class breakdown if available
    3. role breakdown if available
    4. overall model Bayesian posterior (falling back to weighted_success_rate)
    """
    if not profile:
        return None
    field = "credible_lower" if conservative else "bayesian_mean"

    if task_class and role:
        pair_entry = (profile.get("by_task_class_and_role") or {}).get(f"{task_class}::{role}")
        if isinstance(pair_entry, dict) and pair_entry.get(field) is not None:
            return float(pair_entry[field])

    if task_class:
        tc_entry = (profile.get("by_task_class") or {}).get(task_class)
        if isinstance(tc_entry, dict) and tc_entry.get(field) is not None:
            return float(tc_entry[field])

    if role:
        role_entry = (profile.get("by_role") or {}).get(role)
        if isinstance(role_entry, dict) and role_entry.get(field) is not None:
            return float(role_entry[field])

    if profile.get(field) is not None:
        return float(profile[field])
    if profile.get("weighted_success_rate") is not None:
        return float(profile["weighted_success_rate"])
    return None


def infer_model_family(model_id: str) -> str:
    """Best-effort family label for diversity preference (NOT proof of independence)."""
    lower = model_id.lower()
    for token in ("claude", "gpt", "gemini", "qwen", "glm", "kimi", "deepseek", "minimax", "grok", "llama"):
        if token in lower:
            return token
    return f"unknown:{lower}"


def _time_decay_weight(ts_iso: str, now: datetime, half_life_days: float) -> float:
    if half_life_days <= 0:
        return 1.0
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
        return math.pow(0.5, age_days / half_life_days)
    except ValueError:
        return 1.0
