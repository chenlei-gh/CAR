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
    parallel_work_status: str = "single"
    authorization_status: str = "not_required"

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


def _parse_strict_bool(value: Any, field_name: str, default: bool = False) -> bool:
    """Strictly parse a boolean value without treating non-empty strings like 'false' as True."""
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
    raise ValueError(f"invalid boolean for {field_name}: {value!r}")


def _parse_optional_strict_bool(value: Any, field_name: str) -> Optional[bool]:
    if value is None:
        return None
    return _parse_strict_bool(value, field_name)


def _evaluate_parallel_work(
    independent_subtasks: int,
    subtasks_disjoint: Optional[bool],
    unblocked_subtasks_authorized: Optional[bool],
) -> tuple[bool, str]:
    """Allow continuing unblocked parallel work only when disjointness and authorization are verified."""
    count = int(independent_subtasks or 1)
    if count <= 1:
        return False, "single"
    if subtasks_disjoint is False or unblocked_subtasks_authorized is False:
        return False, "blocked"
    if subtasks_disjoint is True and unblocked_subtasks_authorized is True:
        return True, "eligible"
    return False, "pending_verification"


def classify_autonomy_decision(
    *,
    decision_type: str = "technical_choice",
    risk_level: str = "medium",
    reversible: bool = True,
    side_effect_level: str = "read_only",
    requires_authorization: bool = False,
    has_authorization: bool = False,
    authorization_scope_verified: bool = False,
    deterministic_check_sufficient: bool = False,
    has_project_convention: bool = False,
    has_business_doc_evidence: bool = False,
    material_uncertainty: bool = False,
    existing_disagreement: bool = False,
    user_requested_deliberation: bool = False,
    autonomy_mode: Optional[str] = "balanced",
    independent_subtasks: int = 1,
    subtasks_disjoint: Optional[bool] = None,
    unblocked_subtasks_authorized: Optional[bool] = None,
    task_class: Optional[str] = None,
    frozen_guardrails: Optional[Dict[str, Any]] = None,
) -> AutonomyDecision:
    """Classify a decision point into A0-A4 aligned with D0-D3."""
    dtype = _validate_enum(decision_type, DECISION_TYPES, "decision_type")
    risk = _validate_enum(risk_level, RISK_LEVELS, "risk_level")
    side = _validate_enum(side_effect_level, SIDE_EFFECT_LEVELS, "side_effect_level")
    mode = _normalize_mode(autonomy_mode)
    req_auth = _parse_strict_bool(requires_authorization, "requires_authorization")
    has_auth = _parse_strict_bool(has_authorization, "has_authorization")
    scope_verified = _parse_strict_bool(authorization_scope_verified, "authorization_scope_verified")
    det_sufficient = _parse_strict_bool(deterministic_check_sufficient, "deterministic_check_sufficient")
    has_conv = _parse_strict_bool(has_project_convention, "has_project_convention")
    has_biz_doc = _parse_strict_bool(has_business_doc_evidence, "has_business_doc_evidence")
    mat_unc = _parse_strict_bool(material_uncertainty, "material_uncertainty")
    disagree = _parse_strict_bool(existing_disagreement, "existing_disagreement")
    user_delib = _parse_strict_bool(user_requested_deliberation, "user_requested_deliberation")
    is_reversible = _parse_strict_bool(reversible, "reversible", default=True)
    disjoint_opt = _parse_optional_strict_bool(subtasks_disjoint, "subtasks_disjoint")
    unblocked_auth_opt = _parse_optional_strict_bool(
        unblocked_subtasks_authorized, "unblocked_subtasks_authorized"
    )
    guard = frozen_guardrails or {}
    high_impact_d1 = bool(guard.get("high_impact_triggers_d1_without_disagreement", True))
    high_impact_irrev_d2 = bool(guard.get("high_impact_irreversible_triggers_d2", True))

    continue_parallel, parallel_status = _evaluate_parallel_work(
        independent_subtasks, disjoint_opt, unblocked_auth_opt
    )

    # Hard P0 gate 1: authorization / external_write / destructive actions.
    # Never ask models to grant permissions; allow proceeding only when explicit
    # human authorization AND exact scope verification are both true.
    needs_auth_gate = (
        side in ("external_write", "destructive")
        or dtype in ("authorization", "destructive_action")
        or req_auth
    )
    auth_status = "not_required"
    if needs_auth_gate:
        if not has_auth:
            auth_status = "missing"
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
                parallel_work_status=parallel_status,
                authorization_status=auth_status,
            )
        if not scope_verified:
            auth_status = "scope_unverified"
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
                    "Authorization is claimed but scope match for this specific action is unverified; "
                    "pause for explicit human confirmation before executing."
                ),
                parallel_work_status=parallel_status,
                authorization_status=auth_status,
            )
        auth_status = "verified"

    # Hard P0 gate 2: unstated business rules cannot be guessed by model consensus
    # or bypassed by deterministic factual lookups.
    if dtype == "business_rule" and not has_biz_doc:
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
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    # Hard P0 gate 3: missing user intent with neither convention nor business docs
    # cannot be bypassed by deterministic factual lookups.
    if dtype == "requirement_ambiguity" and not has_conv and not has_biz_doc:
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
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    # Hard P0 gate 4: deterministic tool checks beat asking models or humans.
    if det_sufficient and not user_delib:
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
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    if dtype == "factual_check" and not mat_unc and not disagree and not user_delib:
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
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    # Convention-backed low-risk reversible decisions stay on the main agent (A1).
    if (
        has_conv
        and dtype in ("technical_choice", "requirement_ambiguity", "business_rule")
        and risk == "low"
        and is_reversible
        and not mat_unc
        and not disagree
        and not user_delib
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
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    # High-impact irreversible + uncertain (aligned with deliberation.py:decide_deliberation_level).
    if risk == "high" and not is_reversible and (mat_unc or user_delib):
        if task_class is not None:
            is_d3 = task_class == "high_impact_decision" and disagree
        else:
            is_d3 = disagree
        if is_d3:
            delib_level = "D3"
            roles = ["reviewer", "critic"]
        elif high_impact_irrev_d2:
            delib_level = "D2"
            roles = ["reviewer", "critic"]
        else:
            delib_level = "D1"
            roles = ["reviewer"]
        level = "A3" if delib_level in ("D2", "D3") else "A2"
        needs_confirm = mode == "conservative"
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
                "High-impact irreversible decision requires independent deliberation "
                f"({delib_level}); "
                + (
                    "conservative mode pauses for user sign-off after synthesis."
                    if needs_confirm
                    else "proceed autonomously within existing verified authorization once evidence converges."
                )
            ),
            prompt_template=NEUTRAL_FRAMING_PROMPT,
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    # Architecture trade-offs, conflict_resolution, or active disagreement -> A3 (D2) or A2 (D1 on low risk).
    if (
        dtype == "architecture_tradeoff"
        or disagree
        or task_class in ("arch_decision", "conflict_resolution")
    ):
        roles = ["reviewer", "critic"] if risk != "low" else ["reviewer"]
        delib_level = "D2" if len(roles) >= 2 else "D1"
        if task_class == "conflict_resolution" and not det_sufficient:
            roles = ["reviewer", "verifier"]
            delib_level = "D2"
        level = "A3" if delib_level in ("D2", "D3") else "A2"
        needs_confirm = mode == "conservative" and (
            risk == "high" or not is_reversible or dtype == "architecture_tradeoff" or task_class == "arch_decision"
        )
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
                    else "proceed autonomously within existing verified authorization once evidence converges."
                )
            ),
            prompt_template=NEUTRAL_FRAMING_PROMPT,
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    # Low-risk reversible without uncertainty or disagreement -> A1.
    if risk == "low" and is_reversible and not mat_unc and not disagree and not user_delib:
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
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
        )

    # High-impact reversible, irreversible, material uncertainty, or explicit deliberation -> A2 (D1).
    if (risk == "high" and high_impact_d1) or (not is_reversible and mat_unc) or (not is_reversible and user_delib) or (mat_unc and not det_sufficient) or user_delib or not is_reversible:
        needs_confirm = (
            (mode == "conservative" and (risk == "high" or not is_reversible))
            or (mode == "balanced" and risk == "high" and not is_reversible)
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
                    else "continue executing within existing verified authorization if evidence is sufficient."
                )
            ),
            prompt_template=NEUTRAL_FRAMING_PROMPT,
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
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
            parallel_work_status=parallel_status,
            authorization_status=auth_status,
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
        parallel_work_status=parallel_status,
        authorization_status=auth_status,
    )


def decide_autonomy_for_task(
    task: TaskSpec,
    tunable: Optional[Dict[str, Any]] = None,
    *,
    deliberation_level: Optional[str] = None,
    deliberation_roles: Optional[List[str]] = None,
    frozen_guardrails: Optional[Dict[str, Any]] = None,
) -> AutonomyDecision:
    """Derive a concise A0-A4 summary for a routed TaskSpec."""
    cfg = tunable or {}
    meta = task.metadata if isinstance(task.metadata, dict) else {}
    mode = _normalize_mode(cfg.get("autonomy_mode"))
    if task.side_effect_level in ("external_write", "destructive"):
        dtype = "authorization"
    elif task.task_class in ("arch_decision", "high_impact_decision"):
        dtype = "architecture_tradeoff"
    elif task.task_class == "simple_qa" or task.deterministic_check_sufficient:
        dtype = "factual_check"
    else:
        dtype = "technical_choice"

    requires_auth = (
        task.side_effect_level in ("external_write", "destructive")
        or _parse_strict_bool(meta.get("requires_authorization"), "metadata.requires_authorization", False)
    )
    has_auth = _parse_strict_bool(meta.get("has_authorization"), "metadata.has_authorization", False)
    scope_verified = _parse_strict_bool(
        meta.get("authorization_scope_verified"), "metadata.authorization_scope_verified", False
    )

    decision = classify_autonomy_decision(
        decision_type=dtype,
        risk_level=task.risk_level,
        reversible=task.reversible,
        side_effect_level=task.side_effect_level,
        requires_authorization=requires_auth,
        has_authorization=has_auth,
        authorization_scope_verified=scope_verified,
        deterministic_check_sufficient=task.deterministic_check_sufficient,
        has_project_convention=_parse_strict_bool(meta.get("has_project_convention"), "metadata.has_project_convention", False),
        has_business_doc_evidence=_parse_strict_bool(meta.get("has_business_doc_evidence"), "metadata.has_business_doc_evidence", False),
        material_uncertainty=task.material_uncertainty,
        existing_disagreement=task.existing_disagreement,
        user_requested_deliberation=task.user_requested_deliberation,
        autonomy_mode=mode,
        independent_subtasks=task.independent_subtasks,
        subtasks_disjoint=_parse_optional_strict_bool(meta.get("subtasks_disjoint"), "metadata.subtasks_disjoint"),
        unblocked_subtasks_authorized=_parse_optional_strict_bool(
            meta.get("unblocked_subtasks_authorized"), "metadata.unblocked_subtasks_authorized"
        ),
        task_class=task.task_class,
        frozen_guardrails=frozen_guardrails,
    )
    if deliberation_level and decision.level != "A4" and deliberation_level != "D0":
        old_level = decision.level
        old_delib = decision.deliberation_level
        decision.deliberation_level = deliberation_level
        if deliberation_level in ("D2", "D3"):
            decision.level = "A3"
            decision.should_skip_model_escalation = False
            decision.recommended_roles = (
                list(deliberation_roles)
                if deliberation_roles
                else (["reviewer", "verifier"] if task.task_class == "conflict_resolution" else ["reviewer", "critic"])
            )
            if not decision.prompt_template:
                decision.prompt_template = NEUTRAL_FRAMING_PROMPT
        elif deliberation_level == "D1":
            decision.level = "A2"
            decision.should_skip_model_escalation = False
            decision.recommended_roles = list(deliberation_roles) if deliberation_roles else ["reviewer"]
            if not decision.prompt_template:
                decision.prompt_template = NEUTRAL_FRAMING_PROMPT
        if decision.level != old_level or decision.deliberation_level != old_delib:
            decision.reason = (
                f"{decision.reason} [Aligned with routed deliberation_level={decision.deliberation_level}, "
                f"roles={decision.recommended_roles}]"
            )
    return decision


def build_autonomy_stats(
    rows: Iterable[Dict[str, Any]],
    *,
    window_limit: Optional[int] = None,
    truncated: bool = False,
    total_available: Optional[int] = None,
) -> Dict[str, Any]:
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
        if _parse_strict_bool(row.get("user_interruption"), "user_interruption", False):
            interrupted += 1
        if _parse_strict_bool(row.get("unauthorized_action"), "unauthorized_action", False):
            unauthorized += 1
        override_val = row.get("user_override")
        if override_val is not None:
            override_observed += 1
            if _parse_strict_bool(override_val, "user_override", False):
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
        "total_available": total_available if total_available is not None else total,
        "window_limit": window_limit,
        "truncated": bool(truncated),
        "by_level": by_level,
        "user_interruption_count": interrupted,
        "user_interruption_rate": _rate(interrupted, total),
        "user_override_observed": override_observed,
        "user_override_rate": _rate(override_yes, override_observed),
        "autonomous_verified_count": auto_verified,
        "autonomous_success_rate": _rate(auto_pass, auto_verified),
        "rework_observed": rework_observed,
        "rework_rate": _rate(rework_yes, rework_observed),
        "rework_rate_basis": "proxy_partial_or_fail_outcome",
        "unauthorized_action_count": unauthorized,
    }
