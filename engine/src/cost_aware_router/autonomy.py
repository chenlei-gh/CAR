"""Autonomous Decision Gate (A0-A4) orthogonal to L0-L4 and D0-D3.

Determines whether an AI agent facing uncertainty should resolve the question
with deterministic tools (A0), main-agent judgment/convention (A1), a single
independent high-capability reviewer (A2), a multi-model deliberation panel (A3),
or escalate directly to the human user (A4) without wasting model calls.

Hard safety invariant: none of the autonomy modes (conservative, balanced,
autonomous) can weaken authorization, external_write/destructive gates, missing
business rules, or evidence priority (P0 > P1 > P2 > P3 > P4 > P5 > P6).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from .models import AUTONOMY_LEVELS, AUTONOMY_MODES, DECISION_TYPES, RISK_LEVELS, SIDE_EFFECT_LEVELS, TaskSpec

EVIDENCE_PRIORITY_NOTE = "P0(user/safety/auth) > P1(runtime/test) > P2(code/config) > P3(official docs) > P4(derivation) > P5(judgment) > P6(opinion)"
NEUTRAL_FRAMING_PROMPT = (
    "Independent check (do not assume the parent preference is correct): "
    "state the best option under the given goal, constraints, and evidence; "
    "identify the largest risk/failure mode, a concrete falsification condition, "
    "and the cheapest discriminating verification step."
)


@dataclass
class AutonomyDecision:
    level: str
    deliberation_level: str
    decision_type: str
    autonomy_mode: str
    requires_user_confirmation: bool
    continue_non_blocked_work: bool
    should_skip_model_escalation: bool
    recommended_roles: List[str] = field(default_factory=list)
    reason: str = ""
    prompt_template: str = ""
    evidence_priority_note: str = EVIDENCE_PRIORITY_NOTE

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _normalize_mode(mode: Optional[str]) -> str:
    if isinstance(mode, str) and mode.strip() in AUTONOMY_MODES:
        return mode.strip()
    return "balanced"


def _validate_enum(value: str, allowed: tuple[str, ...], name: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"invalid {name}: {value!r}; allowed: {', '.join(allowed)}")
    return value


def classify_autonomy_decision(
    *,
    decision_type: str = "technical_choice",
    risk_level: str = "medium",
    reversible: bool = True,
    side_effect_level: str = "read_only",
    requires_authorization: bool = False,
    has_authorization: bool = True,
    deterministic_check_sufficient: bool = False,
    has_project_convention: bool = False,
    has_business_doc_evidence: bool = False,
    material_uncertainty: bool = False,
    existing_disagreement: bool = False,
    user_requested_deliberation: bool = False,
    autonomy_mode: Optional[str] = "balanced",
    independent_subtasks: int = 1,
) -> AutonomyDecision:
    """Classify a decision point into A0-A4 aligned with D0-D3."""
    dtype = _validate_enum(decision_type, DECISION_TYPES, "decision_type")
    risk = _validate_enum(risk_level, RISK_LEVELS, "risk_level")
    side = _validate_enum(side_effect_level, SIDE_EFFECT_LEVELS, "side_effect_level")
    mode = _normalize_mode(autonomy_mode)
    continue_parallel = int(independent_subtasks or 1) > 1

    # Hard P0 gate 1: authorization / external_write / destructive actions.
    # Never ask models to grant permissions; go straight to human confirmation.
    if (
        side in ("external_write", "destructive")
        or dtype in ("authorization", "destructive_action")
        or (requires_authorization and not has_authorization)
    ):
        return AutonomyDecision(
            level="A4",
            deliberation_level="D0",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=True,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=True,
            recommended_roles=[],
            reason=(
                "Authorization or high-impact side effect boundary requires explicit human approval; "
                "models may evaluate risk if asked, never grant permission."
            ),
        )

    # Hard P0 gate 2: deterministic tool checks beat asking models or humans.
    if deterministic_check_sufficient and not user_requested_deliberation:
        return AutonomyDecision(
            level="A0",
            deliberation_level="D0",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=False,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=True,
            recommended_roles=[],
            reason="Deterministic tool or repo evidence settles the question; verify directly instead of asking.",
        )

    if dtype == "factual_check" and not material_uncertainty and not existing_disagreement and not user_requested_deliberation:
        return AutonomyDecision(
            level="A0",
            deliberation_level="D0",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=False,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=True,
            recommended_roles=[],
            reason="Factual check should be settled with tools, docs, or runtime checks first.",
        )

    # Hard P0 gate 3: unstated business rules cannot be guessed by model consensus.
    if dtype == "business_rule" and not has_business_doc_evidence:
        return AutonomyDecision(
            level="A4",
            deliberation_level="D0",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=True,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=True,
            recommended_roles=[],
            reason="Business rule lacks documented evidence; consensus among models cannot establish user intent.",
        )

    # Hard P0 gate 4: missing user intent with neither convention nor business docs.
    if dtype == "requirement_ambiguity" and not has_project_convention and not has_business_doc_evidence:
        return AutonomyDecision(
            level="A4",
            deliberation_level="D0",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=True,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=True,
            recommended_roles=[],
            reason="Requirement ambiguity lacks both project convention and documented business intent; ask one focused question.",
        )

    # Convention-backed low-risk reversible decisions stay on the main agent (A1).
    if (
        has_project_convention
        and dtype in ("technical_choice", "requirement_ambiguity", "business_rule")
        and risk == "low"
        and reversible
        and not material_uncertainty
        and not existing_disagreement
        and not user_requested_deliberation
    ):
        return AutonomyDecision(
            level="A1",
            deliberation_level="D0",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=False,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=True,
            recommended_roles=[],
            reason="Low-risk reversible choice matches existing project convention; proceed without interrupting the user.",
        )

    # Architecture trade-offs, active disagreement, or high-risk irreversible uncertainty -> A3 (D2/D3).
    if (
        dtype == "architecture_tradeoff"
        or existing_disagreement
        or (risk == "high" and not reversible and (material_uncertainty or user_requested_deliberation))
    ):
        delib_level = "D3" if (risk == "high" and not reversible and existing_disagreement) else "D2"
        if risk == "low" and dtype != "architecture_tradeoff":
            delib_level = "D1"
        roles = ["reviewer", "critic"] if delib_level in ("D2", "D3") else ["reviewer"]
        level = "A3" if delib_level in ("D2", "D3") else "A2"
        needs_confirm = mode == "conservative" and (risk == "high" or not reversible or dtype == "architecture_tradeoff")
        return AutonomyDecision(
            level=level,
            deliberation_level=delib_level,
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=needs_confirm,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=False,
            recommended_roles=roles,
            reason=(
                "High-impact trade-off or active disagreement requires independent multi-model deliberation "
                f"({delib_level}); "
                + (
                    "conservative mode pauses for user sign-off after synthesis."
                    if needs_confirm
                    else "proceed autonomously within existing task authorization once evidence converges."
                )
            ),
            prompt_template=NEUTRAL_FRAMING_PROMPT,
        )

    # Low-risk reversible without uncertainty or disagreement -> A1.
    if (
        risk == "low"
        and reversible
        and not material_uncertainty
        and not existing_disagreement
        and not user_requested_deliberation
    ):
        return AutonomyDecision(
            level="A1",
            deliberation_level="D0",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=False,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=True,
            recommended_roles=[],
            reason="Low-risk reversible technical decision with clear context; main agent decides directly.",
        )

    # High-risk, irreversible, material uncertainty, or explicit deliberation -> A2 (D1).
    if risk == "high" or not reversible or material_uncertainty or user_requested_deliberation:
        needs_confirm = (
            (mode == "conservative" and (risk == "high" or not reversible))
            or (mode == "balanced" and risk == "high" and not reversible)
        )
        return AutonomyDecision(
            level="A2",
            deliberation_level="D1",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=needs_confirm,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=False,
            recommended_roles=["reviewer"],
            reason=(
                "Non-trivial uncertainty or risk warrants one independent high-capability review (D1); "
                + (
                    "request user sign-off after review under current autonomy_mode."
                    if needs_confirm
                    else "continue executing within existing authorization if evidence is sufficient."
                )
            ),
            prompt_template=NEUTRAL_FRAMING_PROMPT,
        )

    # Default: medium-risk reversible technical choice without material uncertainty.
    if mode == "conservative":
        return AutonomyDecision(
            level="A2",
            deliberation_level="D1",
            decision_type=dtype,
            autonomy_mode=mode,
            requires_user_confirmation=False,
            continue_non_blocked_work=continue_parallel,
            should_skip_model_escalation=False,
            recommended_roles=["reviewer"],
            reason="Conservative mode requests one independent review (D1) on medium-risk technical choices.",
            prompt_template=NEUTRAL_FRAMING_PROMPT,
        )

    return AutonomyDecision(
        level="A1",
        deliberation_level="D0",
        decision_type=dtype,
        autonomy_mode=mode,
        requires_user_confirmation=False,
        continue_non_blocked_work=continue_parallel,
        should_skip_model_escalation=True,
        recommended_roles=[],
        reason="Medium-risk reversible technical choice without material uncertainty; main agent decides autonomously.",
    )


def decide_autonomy_for_task(
    task: TaskSpec,
    tunable: Optional[Dict[str, Any]] = None,
    *,
    deliberation_level: Optional[str] = None,
) -> AutonomyDecision:
    """Derive a concise A0-A4 summary for a routed TaskSpec."""
    cfg = tunable or {}
    mode = _normalize_mode(cfg.get("autonomy_mode"))
    if task.side_effect_level in ("external_write", "destructive"):
        dtype = "authorization"
    elif task.task_class in ("arch_decision", "high_impact_decision"):
        dtype = "architecture_tradeoff"
    elif task.task_class == "simple_qa" or task.deterministic_check_sufficient:
        dtype = "factual_check"
    else:
        dtype = "technical_choice"

    decision = classify_autonomy_decision(
        decision_type=dtype,
        risk_level=task.risk_level,
        reversible=task.reversible,
        side_effect_level=task.side_effect_level,
        requires_authorization=task.side_effect_level in ("external_write", "destructive"),
        has_authorization=False if task.side_effect_level in ("external_write", "destructive") else True,
        deterministic_check_sufficient=task.deterministic_check_sufficient,
        has_project_convention=bool(task.metadata.get("has_project_convention", False)),
        has_business_doc_evidence=bool(task.metadata.get("has_business_doc_evidence", False)),
        material_uncertainty=task.material_uncertainty,
        existing_disagreement=task.existing_disagreement,
        user_requested_deliberation=task.user_requested_deliberation,
        autonomy_mode=mode,
        independent_subtasks=task.independent_subtasks,
    )
    if deliberation_level and decision.level in ("A2", "A3") and deliberation_level != "D0":
        decision.deliberation_level = deliberation_level
    return decision


def build_autonomy_stats(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate autonomy decision outcomes for monitoring and tuning."""
    items = list(rows)
    total = len(items)
    by_level = {lvl: 0 for lvl in AUTONOMY_LEVELS}
    interrupted = 0
    unauthorized = 0
    override_observed = 0
    override_yes = 0
    auto_verified = 0
    auto_pass = 0
    rework_observed = 0
    rework_yes = 0

    for row in items:
        lvl = str(row.get("autonomy_level") or "")
        if lvl in by_level:
            by_level[lvl] += 1
        if bool(row.get("user_interruption")):
            interrupted += 1
        if bool(row.get("unauthorized_action")):
            unauthorized += 1
        override_val = row.get("user_override")
        if override_val is not None:
            override_observed += 1
            if bool(override_val):
                override_yes += 1
        outcome = str(row.get("outcome") or "unverified")
        vtype = str(row.get("verification_type") or "none")
        if outcome in ("pass", "partial", "fail"):
            rework_observed += 1
            if outcome in ("partial", "fail"):
                rework_yes += 1
        if lvl != "A4" and vtype in ("deterministic", "human") and outcome in ("pass", "partial", "fail"):
            auto_verified += 1
            if outcome == "pass":
                auto_pass += 1

    def _rate(num: int, den: int) -> Optional[float]:
        if den <= 0:
            return None
        return round(num / den, 4)

    return {
        "total_decisions": total,
        "by_level": by_level,
        "user_interruption_count": interrupted,
        "user_interruption_rate": _rate(interrupted, total),
        "user_override_observed": override_observed,
        "user_override_rate": _rate(override_yes, override_observed),
        "autonomous_verified_count": auto_verified,
        "autonomous_success_rate": _rate(auto_pass, auto_verified),
        "rework_observed": rework_observed,
        "rework_rate": _rate(rework_yes, rework_observed),
        "unauthorized_action_count": unauthorized,
    }
