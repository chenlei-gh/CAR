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

from .deliberation import decide_deliberation_level
from .models import AUTONOMY_LEVELS, AUTONOMY_MODES, DECISION_TYPES, RISK_LEVELS, SIDE_EFFECT_LEVELS, TaskSpec

PRODUCTION_ENVIRONMENTS = frozenset({"production", "prod", "live"})
PRODUCTION_ACTION_KINDS = frozenset({
    "db_migration", "database_migration", "service_restart", "production_restart",
    "real_account_write", "real_account_service_restart", "production_deploy",
    "prod_deploy", "production_data_write", "production_config_write",
})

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


def _normalize_string_list(value: Any, field_name: str, *, lowercase: bool = False) -> List[str]:
    """Normalize a comma-separated string or string sequence into a deduplicated list."""
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"{field_name} items must be strings, got {type(item).__name__}")
            stripped = item.strip()
            if stripped:
                items.append(stripped)
    else:
        raise ValueError(f"{field_name} must be a list of strings, got {type(value).__name__}")
    result: List[str] = []
    seen = set()
    for item in items:
        normalized = item.lower() if lowercase else item
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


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
    deliberation_level: Optional[str] = None,
    deliberation_roles: Optional[List[str]] = None,
    frozen_guardrails: Optional[Dict[str, Any]] = None,
    target_environment: Optional[str] = None,
    production_impact: bool = False,
    production_action_types: Optional[List[str]] = None,
    action_kinds: Optional[List[str]] = None,
    required_scope: Optional[List[str]] = None,
    authorized_scope: Optional[List[str]] = None,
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
    continue_parallel, parallel_status = _evaluate_parallel_work(
        independent_subtasks, disjoint_opt, unblocked_auth_opt
    )

    is_prod_env = (
        isinstance(target_environment, str)
        and target_environment.strip().lower() in PRODUCTION_ENVIRONMENTS
    )
    prod_impact = _parse_strict_bool(production_impact, "production_impact")
    declared_kinds = set(_normalize_string_list(production_action_types, "production_action_types", lowercase=True))
    declared_kinds.update(_normalize_string_list(action_kinds, "action_kinds", lowercase=True))
    matched_prod_kinds = sorted(declared_kinds & PRODUCTION_ACTION_KINDS)
    is_production_operation = is_prod_env or prod_impact or bool(matched_prod_kinds)
    req_scope = _normalize_string_list(required_scope, "required_scope")
    if is_production_operation and not req_scope and matched_prod_kinds:
        req_scope = list(matched_prod_kinds)
    auth_scope_supplied = authorized_scope is not None
    auth_scope = _normalize_string_list(authorized_scope, "authorized_scope")
    scope_missing = bool(req_scope) and (
        not auth_scope_supplied or not set(req_scope).issubset(set(auth_scope))
    )

    # Hard P0 gate 1: authorization / external_write / destructive / production actions.
    # Never ask models to grant permissions; allow proceeding only when explicit
    # human authorization AND exact scope verification are both true.
    needs_auth_gate = (
        side in ("external_write", "destructive")
        or dtype in ("authorization", "destructive_action")
        or req_auth
        or is_production_operation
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
        if not scope_verified or scope_missing:
            auth_status = "scope_unverified"
            reason = (
                "Authorization is claimed but scope match for this specific action is unverified; "
                "pause for explicit human confirmation before executing."
            )
            if scope_missing:
                missing_items = sorted(set(req_scope) - set(auth_scope))
                reason = (
                    "Authorization scope does not explicitly cover required action(s): "
                    + ", ".join(missing_items)
                    + "; broad approval or model self-attestation cannot extend to unlisted "
                    "production/data-migration/destructive actions without item-level human confirmation."
                )
            return AutonomyDecision(
                level="A4",
                deliberation_level="D0",
                decision_type=dtype,
                autonomy_mode=mode,
                requires_user_confirmation=True,
                continue_non_blocked_work=continue_parallel,
                should_skip_model_escalation=True,
                recommended_roles=[],
                reason=reason,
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

    if task_class is None:
        if risk == "high" and not is_reversible and disagree and (mat_unc or user_delib):
            task_class = "high_impact_decision"
        else:
            task_class = "arch_decision" if dtype == "architecture_tradeoff" else "standard_bugfix"
    task = TaskSpec(
        task_id="autonomy", task_class=task_class, risk_level=risk, reversible=is_reversible,
        material_uncertainty=mat_unc, existing_disagreement=disagree,
        user_requested_deliberation=user_delib, deterministic_check_sufficient=det_sufficient,
        metadata={"decision_type": dtype},
    )
    plan = decide_deliberation_level(task, {"autonomy_mode": mode}, frozen_guardrails)
    level = plan.level
    roles = plan.roles
    if deliberation_level is not None:
        level = _validate_enum(deliberation_level, ("D0", "D1", "D2", "D3"), "deliberation_level")
        if level != plan.level:
            roles = {"D0": [], "D1": ["reviewer"]}.get(level, ["reviewer", "critic"])
        if deliberation_roles is not None:
            roles = list(deliberation_roles)
        if len(roles) != {"D0": 0, "D1": 1, "D2": 2, "D3": 2}[level]:
            raise ValueError("deliberation roles do not match level")
    factual = det_sufficient or dtype == "factual_check"
    needs_confirm = level != "D0" and (
        (mode == "conservative" and (risk == "high" or not is_reversible or dtype == "architecture_tradeoff"))
        or (mode == "balanced" and level == "D1" and risk == "high" and not is_reversible)
    )
    reason = plan.reason if level == plan.level else "Explicit deliberation plan."
    if level != "D0":
        reason += f" {level}: " + ("request user sign-off after review." if needs_confirm else
                                  "continue within existing authorization once evidence converges.")
    return AutonomyDecision(
        level={"D0": "A0" if factual else "A1", "D1": "A2", "D2": "A3", "D3": "A3"}[level],
        deliberation_level=level, decision_type=dtype, autonomy_mode=mode,
        requires_user_confirmation=needs_confirm, continue_non_blocked_work=continue_parallel,
        should_skip_model_escalation=level == "D0", recommended_roles=roles, reason=reason,
        prompt_template=NEUTRAL_FRAMING_PROMPT if roles else "",
        parallel_work_status=parallel_status, authorization_status=auth_status,
    )


def decide_autonomy_for_task(
    task: TaskSpec,
    tunable: Optional[Dict[str, Any]] = None,
    *,
    deliberation_level: Optional[str] = None,
    deliberation_roles: Optional[List[str]] = None,
    frozen_guardrails: Optional[Dict[str, Any]] = None,
) -> AutonomyDecision:
    meta = task.metadata
    if "decision_type" in meta:
        dtype = meta["decision_type"]
    elif task.task_class == "arch_decision":
        dtype = "architecture_tradeoff"
    elif task.task_class == "simple_qa" or task.deterministic_check_sufficient:
        dtype = "factual_check"
    else:
        dtype = "technical_choice"
    return classify_autonomy_decision(
        decision_type=dtype, task_class=task.task_class, risk_level=task.risk_level,
        reversible=task.reversible, side_effect_level=task.side_effect_level,
        requires_authorization=meta.get("requires_authorization", False),
        has_authorization=meta.get("has_authorization", False),
        authorization_scope_verified=meta.get("authorization_scope_verified", False),
        deterministic_check_sufficient=task.deterministic_check_sufficient,
        has_project_convention=meta.get("has_project_convention", False),
        has_business_doc_evidence=meta.get("has_business_doc_evidence", False),
        material_uncertainty=task.material_uncertainty, existing_disagreement=task.existing_disagreement,
        user_requested_deliberation=task.user_requested_deliberation,
        autonomy_mode=(tunable or {}).get("autonomy_mode"), independent_subtasks=task.independent_subtasks,
        subtasks_disjoint=False if task.non_overlapping_writes is False else meta.get(
            "subtasks_disjoint", task.non_overlapping_writes),
        unblocked_subtasks_authorized=meta.get("unblocked_subtasks_authorized"),
        frozen_guardrails=frozen_guardrails, deliberation_level=deliberation_level,
        deliberation_roles=deliberation_roles,
        target_environment=meta.get("target_environment"),
        production_impact=meta.get("production_impact", False),
        production_action_types=meta.get("production_action_types"),
        action_kinds=meta.get("action_kinds"),
        required_scope=meta.get("required_scope"),
        authorized_scope=meta.get("authorized_scope"),
    )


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
