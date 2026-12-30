"""Value of Information (VOI) and collaboration scheme (A-E) assessment.

Design principles:
- Compares collaboration schemes A-E using explicit qualitative / ordinal trade-offs
  and calibrated model uncertainty — NEVER invents fake dollar loss numbers.
- Safety guardrails ALWAYS outrank VOI: irreversible, destructive, or high-risk tasks
  cannot be downgraded to unreviewed single-model execution just to save marginal calls.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .models import TaskSpec

COLLABORATION_SCHEMES: Dict[str, Dict[str, Any]] = {
    "A": {
        "code": "A",
        "name": "single_model_direct",
        "typical_model_calls": 1,
        "uses_tool_verification": False,
        "description": "Single model direct execution without external verification or peer review.",
    },
    "B": {
        "code": "B",
        "name": "single_model_plus_tool_verification",
        "typical_model_calls": 1,
        "uses_tool_verification": True,
        "description": "Single model paired with deterministic tool verification (tests, build, lint, static checks).",
    },
    "C": {
        "code": "C",
        "name": "dual_model_independent_review",
        "typical_model_calls": 2,
        "uses_tool_verification": True,
        "description": "Two models executing independent review or proposer + adversarial reviewer.",
    },
    "D": {
        "code": "D",
        "name": "structured_deliberation",
        "typical_model_calls": 3,
        "uses_tool_verification": True,
        "description": "Full Delphi-style independent proposals, cross-examination, and evidence-first arbitration.",
    },
    "E": {
        "code": "E",
        "name": "human_decision_or_approval_gate",
        "typical_model_calls": 2,
        "uses_tool_verification": True,
        "description": "Requires explicit human confirmation or value-preference arbitration before irreversible/destructive action.",
    },
}


def evaluate_collaboration_voi(
    task: TaskSpec,
    profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    policy: Optional[Dict[str, Any]] = None,
    candidate_models: Optional[List[str]] = None,
    effective_max_calls: Optional[int] = None,
) -> Dict[str, Any]:
    """Assess Value of Information (VOI) of additional review/deliberation calls.

    Returns a structured recommendation over schemes A-E with explicit separation
    between safety guardrails and VOI economics.
    """
    profiles = profiles or {}
    policy = policy or {}
    candidates = list(candidate_models or [])
    max_calls = effective_max_calls if effective_max_calls is not None else task.max_calls

    uncertainty_level = _assess_model_uncertainty(profiles, candidates)
    guardrail_override = False
    guardrail_reason: Optional[str] = None
    rationale: List[str] = []

    is_destructive = task.side_effect_level == "destructive"
    is_external_write = task.side_effect_level == "external_write"

    # 1. Safety guardrails ALWAYS outrank VOI
    if is_destructive or (task.risk_level == "high" and not task.reversible):
        guardrail_override = True
        guardrail_reason = (
            "destructive or irreversible high-risk task requires structured review and explicit human approval gate (Scheme E)"
        )
        recommended = "E"
        voi_rating = "mandatory_guardrail"
        rationale.append(
            "Safety guardrail overrides VOI: irreversible/destructive high-risk actions require multi-perspective review plus explicit human sign-off."
        )
    elif task.risk_level == "high" and (task.material_uncertainty or task.existing_disagreement or not task.deterministic_check_sufficient):
        guardrail_override = True
        guardrail_reason = "high-risk task with uncertainty/disagreement requires structured deliberation (Scheme D)"
        recommended = "D"
        voi_rating = "high"
        rationale.append(
            "High risk without cheap deterministic proof makes independent cross-examination mandatory."
        )
    elif not task.reversible or is_external_write:
        guardrail_override = True
        guardrail_reason = "irreversible or external-write task requires at least independent second-model review (Scheme C)"
        recommended = "C"
        voi_rating = "high"
        rationale.append(
            "Irreversibility or external side effects raise mistake severity; independent second-model review outranks single-model speed."
        )
    else:
        # 2. Pure VOI trade-off when within reversible, non-destructive boundaries
        if task.deterministic_check_sufficient and task.risk_level == "low" and not task.existing_disagreement:
            recommended = "B"
            voi_rating = "low_for_extra_models_high_for_tools"
            rationale.append(
                "Low-risk task with sufficient deterministic check: tool verification (Scheme B) yields higher VOI per unit cost than extra LLM calls."
            )
        elif task.task_class in ("arch_decision", "high_impact_decision", "conflict_resolution"):
            recommended = "D" if (task.material_uncertainty or task.existing_disagreement or uncertainty_level != "low") else "C"
            voi_rating = "high" if recommended == "D" else "moderate_to_high"
            rationale.append(
                f"Task class '{task.task_class}' carries architectural/conflict ambiguity; "
                f"independent multi-model review (Scheme {recommended}) has positive expected VOI."
            )
        elif task.risk_level == "medium" or task.material_uncertainty or task.existing_disagreement:
            if task.deterministic_check_sufficient and not task.existing_disagreement and uncertainty_level == "low":
                recommended = "B"
                voi_rating = "moderate_tool_first"
                rationale.append(
                    "Medium-risk task with deterministic check and well-calibrated models: "
                    "start with single model + tool verification (Scheme B), escalate to C only on failure."
                )
            else:
                recommended = "C"
                voi_rating = "moderate_to_high"
                rationale.append(
                    f"Non-trivial risk/uncertainty (risk={task.risk_level}, deterministic_check_sufficient={task.deterministic_check_sufficient}, "
                    f"model_uncertainty={uncertainty_level}): independent review (Scheme C) has positive VOI."
                )
        else:
            if task.task_class == "simple_edit":
                recommended = "B"
                voi_rating = "low_model_moderate_tool"
                rationale.append("Simple reversible code edit: single model + quick deterministic check (Scheme B).")
            else:
                recommended = "A"
                voi_rating = "low"
                rationale.append(
                    "Low-risk reversible task without ambiguity: extra model calls have low marginal VOI; "
                    "direct single-model execution (Scheme A) is preferred."
                )

    # Budget-pressure note (never silently disables a safety guardrail)
    if max_calls is not None and max_calls <= 1 and recommended in ("C", "D", "E"):
        if guardrail_override:
            rationale.append(
                "max_calls<=1 conflicts with safety guardrail; do not silently downgrade—require user authorization or higher cap."
            )
        else:
            recommended = "B" if task.deterministic_check_sufficient else "A"
            rationale.append("Tight call cap (max_calls<=1) restricts non-guardrail task to single-model scheme.")

    comparison = []
    for code in ("A", "B", "C", "D", "E"):
        meta = COLLABORATION_SCHEMES[code]
        fits_guardrail = True
        if (is_destructive or (task.risk_level == "high" and not task.reversible)) and code != "E":
            fits_guardrail = False
        elif task.risk_level == "high" and code in ("A", "B"):
            fits_guardrail = False
        elif (not task.reversible or is_external_write) and code in ("A", "B"):
            fits_guardrail = False
        comparison.append(
            {
                "scheme": code,
                "name": meta["name"],
                "typical_model_calls": meta["typical_model_calls"],
                "uses_tool_verification": meta["uses_tool_verification"],
                "satisfies_safety_guardrail": fits_guardrail,
                "selected": code == recommended,
            }
        )

    if recommended in ("A", "B"):
        aligned_deliberation_level = "D0"
    elif recommended == "C":
        aligned_deliberation_level = "D1"
    elif task.task_class == "high_impact_decision" and task.existing_disagreement:
        aligned_deliberation_level = "D3"
    else:
        aligned_deliberation_level = "D2"

    return {
        "recommended_scheme": recommended,
        "recommended_scheme_name": COLLABORATION_SCHEMES[recommended]["name"],
        "aligned_deliberation_level": aligned_deliberation_level,
        "alignment_note": (
            "Scheme A/B map to D0, C to D1, and D/E to D2 (D3 for high-impact decisions "
            "with existing disagreement); Scheme E still requires explicit human approval."
        ),
        "voi_rating": voi_rating,
        "model_uncertainty": uncertainty_level,
        "override_by_safety_guardrail": guardrail_override,
        "guardrail_reason": guardrail_reason,
        "rationale": rationale,
        "scheme_comparison": comparison,
        "cost_model_note": "Qualitative VOI + calibrated uncertainty only (no fabricated dollar loss estimates).",
    }


def _assess_model_uncertainty(
    profiles: Dict[str, Dict[str, Any]], candidates: List[str]
) -> str:
    if not candidates:
        return "unknown"
    calibrated = 0
    drifted = 0
    wide_ci = 0
    for mid in candidates:
        prof = profiles.get(mid)
        if not prof:
            continue
        status = prof.get("calibration_status")
        if status == "calibrated":
            calibrated += 1
            lo = prof.get("credible_lower")
            hi = prof.get("credible_upper")
            if lo is not None and hi is not None and (hi - lo) > 0.25:
                wide_ci += 1
        elif status == "drifted":
            drifted += 1
    if drifted > 0 or calibrated == 0:
        return "high"
    if wide_ci > 0 or calibrated < len(candidates):
        return "moderate"
    return "low"
