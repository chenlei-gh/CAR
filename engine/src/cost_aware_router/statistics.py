"""Zero-dependency statistical utilities for calibration, risk, and drift control.

Implements:
- Fixed-point currency conversion (1e-8 USD integer units) to prevent float drift.
- Beta-Binomial Bayesian posterior & conservative lower bounds (prevents 3/3 > 94/100 traps).
- Hierarchical Empirical-Bayes shrinkage for (model, task_class, role) breakdowns.
- Two-proportion non-inferiority & superiority checks for policy gating.
- Tail risk metrics: P50 / P95 / P99 percentiles and CVaR (Conditional Value at Risk).
- Control-theory EWMA and one-sided downward CUSUM drift detection.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

USD_SCALE = 100_000_000  # 1e-8 USD precision (matches 8-decimal ledger storage)

# Standard normal quantiles for common one-sided / two-sided confidence levels
_Z_TABLE = {
    0.80: 1.28155,
    0.90: 1.64485,
    0.95: 1.95996,
    0.99: 2.57583,
}


def is_finite_number(value: Any) -> bool:
    """Return True iff value is a real finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def usd_to_units(amount_usd: float) -> int:
    """Convert a finite USD float into fixed-point integer units (1e-8 USD)."""
    if not is_finite_number(amount_usd):
        raise ValueError(f"Expected finite USD amount, got {amount_usd!r}")
    return int(round(float(amount_usd) * USD_SCALE))


def units_to_usd(units: int) -> float:
    """Convert fixed-point integer units back to a rounded USD float."""
    return round(int(units) / USD_SCALE, 8)


def _z_score(confidence: float) -> float:
    if confidence in _Z_TABLE:
        return _Z_TABLE[confidence]
    if confidence <= 0.85:
        return 1.28155
    if confidence <= 0.925:
        return 1.64485
    if confidence <= 0.975:
        return 1.95996
    return 2.57583


def wilson_interval(
    successes: float,
    total: float,
    confidence: float = 0.95,
) -> Dict[str, float]:
    """Compute Wilson score confidence interval for weighted or unweighted Bernoulli data."""
    if total <= 0.0:
        return {"lower": 0.0, "upper": 1.0, "center": 0.5}
    p = max(0.0, min(1.0, float(successes) / float(total)))
    n = float(total)
    z = _z_score(confidence)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    return {
        "lower": round(max(0.0, center - half), 6),
        "upper": round(min(1.0, center + half), 6),
        "center": round(center, 6),
    }


def beta_posterior(
    successes: float,
    failures: float,
    alpha_prior: float = 1.0,
    beta_prior: float = 1.0,
    confidence: float = 0.95,
) -> Dict[str, float]:
    """Compute Beta-Binomial posterior mean, variance, ESS, and conservative lower bound.

    Uses the conservative minimum of the posterior normal-approximated lower bound and
    the Wilson lower bound (computed on pseudo-observations alpha+beta-2 if positive, else prior),
    preventing tiny samples (e.g. 3/3 = 100%) from outranking high-sample reliable models (94/100).
    """
    s = max(0.0, float(successes))
    f = max(0.0, float(failures))
    a0 = max(1e-6, float(alpha_prior))
    b0 = max(1e-6, float(beta_prior))
    alpha = a0 + s
    beta = b0 + f
    total_post = alpha + beta
    mean = alpha / total_post
    variance = (alpha * beta) / ((total_post * total_post) * (total_post + 1.0))
    std = math.sqrt(max(0.0, variance))
    z = _z_score(confidence)

    # Normal-approx Beta interval (clamped)
    beta_lower = max(0.0, mean - z * std)
    beta_upper = min(1.0, mean + z * std)

    ess = s + f
    if ess > 0.0:
        w = wilson_interval(s, ess, confidence=confidence)
        # Blend conservatively: never exceed Wilson upper or stay unrealistically above Wilson lower
        # when ess is small; take min(beta_lower, w["lower"]) for conservative lower bound.
        conservative_lower = min(beta_lower, w["lower"])
        conservative_upper = max(beta_upper, w["upper"])
    else:
        conservative_lower = 0.0
        conservative_upper = 1.0

    return {
        "alpha": round(alpha, 6),
        "beta": round(beta, 6),
        "effective_sample_size": round(ess, 4),
        "bayesian_mean": round(mean, 6),
        "posterior_std": round(std, 6),
        "credible_lower": round(conservative_lower, 6),
        "credible_upper": round(conservative_upper, 6),
    }


def hierarchical_beta_posterior(
    local_successes: float,
    local_failures: float,
    parent_mean: float,
    prior_strength: float = 4.0,
    confidence: float = 0.95,
) -> Dict[str, float]:
    """Empirical-Bayes hierarchical shrinkage toward parent_mean when local samples are scarce."""
    pm = max(0.01, min(0.99, float(parent_mean)))
    strength = max(0.5, float(prior_strength))
    alpha_prior = pm * strength
    beta_prior = (1.0 - pm) * strength
    return beta_posterior(
        local_successes,
        local_failures,
        alpha_prior=alpha_prior,
        beta_prior=beta_prior,
        confidence=confidence,
    )


def non_inferiority_proportion_test(
    base_rate: float,
    base_n: int,
    cand_rate: float,
    cand_n: int,
    margin: float = 0.02,
    confidence: float = 0.90,
) -> Dict[str, Any]:
    """One-sided Wald/Agresti-style non-inferiority check for candidate vs baseline rate.

    Checks whether the lower bound of (cand_rate - base_rate) is >= -margin.
    Note: With small N, wide standard errors honestly report `statistically_confirmed=False`
    instead of pretending noise is proven improvement.
    """
    if base_n <= 0 or cand_n <= 0:
        return {
            "diff": None,
            "se": None,
            "lower_bound": None,
            "non_inferior": False,
            "statistically_superior": False,
            "note": "insufficient sample size",
        }
    p1 = max(0.0, min(1.0, float(base_rate)))
    p2 = max(0.0, min(1.0, float(cand_rate)))
    # Agresti-Caffo (+1 success / +1 failure) stabilizes variance when p is 0 or 1
    p1_adj = (p1 * base_n + 1.0) / (base_n + 2.0)
    p2_adj = (p2 * cand_n + 1.0) / (cand_n + 2.0)
    se = math.sqrt(
        (p1_adj * (1.0 - p1_adj)) / (base_n + 2.0)
        + (p2_adj * (1.0 - p2_adj)) / (cand_n + 2.0)
    )
    z = _z_score(confidence)
    diff = p2 - p1
    lower = diff - z * se
    upper = diff + z * se
    return {
        "diff": round(diff, 6),
        "se": round(se, 6),
        "lower_bound": round(lower, 6),
        "upper_bound": round(upper, 6),
        "non_inferior": lower >= -abs(margin),
        "statistically_superior": lower > 0.0,
    }


def _exact_mcnemar_two_sided_p(cand_only: int, base_only: int) -> float:
    """Compute exact two-sided McNemar binomial p-value without float overflow.

    Uses lgamma for the peak term log P(X=k) and downward ratio recurrence
    from k = min(b, c) to 0, which is strictly non-increasing for k <= n / 2.
    """
    discordant = cand_only + base_only
    if discordant <= 0:
        return 1.0
    k = min(cand_only, base_only)
    log_p_k = (
        math.lgamma(discordant + 1)
        - math.lgamma(k + 1)
        - math.lgamma(discordant - k + 1)
        - float(discordant) * math.log(2.0)
    )
    # Fast conservative underflow bound before iterating.
    if log_p_k + math.log(float(k + 1)) < -745.0:
        return 0.0

    scaled_sum = 1.0
    ratio_term = 1.0
    for i in range(k, 0, -1):
        ratio_term *= float(i) / float(discordant - i + 1)
        scaled_sum += ratio_term
        if ratio_term <= scaled_sum * 1e-16:
            break

    log_tail = log_p_k + math.log(scaled_sum)
    if log_tail < -745.0:
        return 0.0
    return min(1.0, 2.0 * math.exp(log_tail))


def paired_binary_comparison(
    pairs: Sequence[Tuple[int, int]],
    margin: float = 0.02,
    confidence: float = 0.90,
    min_paired_samples: int = 20,
) -> Dict[str, Any]:
    """Paired binary outcome comparison for (candidate_ok, baseline_ok) on identical cases.

    Uses the paired difference p_cand - p_base = (b - c) / n with Wald variance
    ((b + c) - (b - c)^2 / n) / n^2 clipped to [-1, 1], plus overflow-safe exact
    McNemar two-sided p-value on discordant pairs (b, c). Zero external dependencies.
    """
    n = len(pairs)
    alpha = max(1e-6, 1.0 - float(confidence))
    if n <= 0:
        return {
            "paired_cases": 0,
            "min_paired_samples": min_paired_samples,
            "confidence": confidence,
            "diff": None,
            "se": None,
            "lower_bound": None,
            "upper_bound": None,
            "observed_improvement": False,
            "sample_sufficient": False,
            "non_inferior": False,
            "statistically_superior": False,
            "promotion_eligible": False,
            "promotion_note": "requires_full_promotion_gate",
            "cand_only_wins": 0,
            "base_only_wins": 0,
            "discordant_pairs": 0,
            "mcnemar_exact_p": None,
            "note": "insufficient paired sample size",
        }
    cand_only = sum(1 for hi, lo in pairs if hi == 1 and lo == 0)
    base_only = sum(1 for hi, lo in pairs if hi == 0 and lo == 1)
    discordant = cand_only + base_only
    diff = (cand_only - base_only) / float(n)
    # Tang/Tango-safe variance floor with +1/+1 pseudocount when discordant == 0 to avoid false certainty.
    if discordant == 0:
        se = math.sqrt(2.0 / float((n + 2) ** 2))
    else:
        raw_var = ((cand_only + base_only) - ((cand_only - base_only) ** 2) / float(n)) / float(n * n)
        se = math.sqrt(max(raw_var, 1.0 / float((n + 2) ** 2)))
    z = _z_score(confidence)
    lower = max(-1.0, min(1.0, diff - z * se))
    upper = max(-1.0, min(1.0, diff + z * se))

    mcnemar_p = _exact_mcnemar_two_sided_p(cand_only, base_only)
    sample_sufficient = n >= int(min_paired_samples)
    observed_improvement = diff > 0.0
    non_inferior = bool(sample_sufficient and lower >= -abs(margin))
    statistically_superior = bool(sample_sufficient and lower > 0.0 and mcnemar_p < alpha)

    out: Dict[str, Any] = {
        "paired_cases": n,
        "min_paired_samples": int(min_paired_samples),
        "confidence": confidence,
        "diff": round(diff, 6),
        "se": round(se, 6),
        "lower_bound": round(lower, 6),
        "upper_bound": round(upper, 6),
        "observed_improvement": observed_improvement,
        "sample_sufficient": sample_sufficient,
        "non_inferior": non_inferior,
        "statistically_superior": statistically_superior,
        "promotion_eligible": False,
        "promotion_note": "requires_full_promotion_gate",
        "cand_only_wins": cand_only,
        "base_only_wins": base_only,
        "discordant_pairs": discordant,
        "mcnemar_exact_p": round(mcnemar_p, 6),
    }
    if not sample_sufficient:
        out["note"] = (
            f"insufficient paired sample size (n={n} < min_paired_samples={min_paired_samples}); "
            "statistical inference suppressed"
        )
    return out


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Compute linear-interpolated percentile q in [0, 100] over finite numeric values."""
    clean = sorted(float(v) for v in values if is_finite_number(v))
    if not clean:
        return None
    if q <= 0:
        return round(clean[0], 6)
    if q >= 100:
        return round(clean[-1], 6)
    pos = (len(clean) - 1) * (q / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(clean[lo], 6)
    frac = pos - lo
    return round(clean[lo] * (1.0 - frac) + clean[hi] * frac, 6)


def cvar(values: Sequence[float], alpha: float = 0.95) -> Optional[float]:
    """Compute upper-tail Conditional Value at Risk (mean of values >= VaR_alpha)."""
    clean = sorted(float(v) for v in values if is_finite_number(v))
    if not clean:
        return None
    var_val = percentile(clean, alpha * 100.0)
    if var_val is None:
        return None
    tail = [v for v in clean if v >= var_val]
    if not tail:
        return var_val
    return round(sum(tail) / len(tail), 6)


def ewma(values: Sequence[float], alpha: float = 0.3) -> Optional[float]:
    """Compute an exponentially weighted moving average over finite numeric values.

    Values must be chronological (oldest to newest). Invalid values are ignored, matching
    ``percentile`` and ``cvar``; an empty or entirely invalid series has no estimate.
    """
    if not 0.0 < float(alpha) <= 1.0:
        raise ValueError("alpha must be in (0, 1]")
    clean = [float(v) for v in values if is_finite_number(v)]
    if not clean:
        return None
    result = clean[0]
    for value in clean[1:]:
        result = float(alpha) * value + (1.0 - float(alpha)) * result
    return round(result, 6)


def ewma_and_cusum_drift(
    series: Sequence[float],
    target_mean: Optional[float] = None,
    ewma_alpha: float = 0.3,
    allowance_k: float = 0.05,
    threshold_h: float = 0.35,
) -> Dict[str, Any]:
    """Detect sustained downward performance drift using EWMA and one-sided CUSUM.

    `series` should be ordered chronologically (oldest -> newest) with values in [0, 1].
    """
    clean = [float(v) for v in series if is_finite_number(v)]
    if len(clean) < 4:
        return {
            "ewma": round(clean[-1], 6) if clean else None,
            "cusum_downward": 0.0,
            "drift_detected": False,
            "target_mean": target_mean,
            "samples": len(clean),
        }

    # If target_mean is not given, use the earlier half as reference baseline.
    if target_mean is None:
        half = max(2, len(clean) // 2)
        mu0 = sum(clean[:half]) / half
        monitor = clean[half:]
    else:
        mu0 = float(target_mean)
        monitor = clean

    ewma_val = clean[0]
    for x in clean[1:]:
        ewma_val = ewma_alpha * x + (1.0 - ewma_alpha) * ewma_val

    cusum_neg = 0.0
    max_cusum_neg = 0.0
    for x in monitor:
        # Accumulate sustained negative deviations below (mu0 - allowance_k)
        cusum_neg = max(0.0, cusum_neg + (mu0 - x - allowance_k))
        if cusum_neg > max_cusum_neg:
            max_cusum_neg = cusum_neg

    return {
        "ewma": round(ewma_val, 6),
        "cusum_downward": round(cusum_neg, 6),
        "max_cusum_downward": round(max_cusum_neg, 6),
        "drift_detected": cusum_neg >= threshold_h,
        "target_mean": round(mu0, 6),
        "samples": len(clean),
    }
