"""Deliberation protocol state machine, evidence deduplication, and validators.

Key fixes incorporated from prior review and multi-model deliberation:
1. D0 trigger fix: high-impact, hard-to-reverse tasks with material uncertainty and
   no cheap deterministic check MUST trigger D1/D2 even when no disagreement is known yet.
2. Consensus rule fix: independent verified convergence and evidenced logic corrections
   are valid; only unsupported concessions (sycophancy/authority/majority pressure) fail.
3. Action convergence first: when competing proposals imply the same safe, reversible
   first step, skip cross-examination and synthesize immediately while preserving dissent.
4. Same-origin evidence deduplication: repeated citations sharing an origin_id count once,
   and minority counter-examples with P0-P3 priority are protected from majority voting.
5. Honest 3-layer compliance validation: structural and citation checks are deterministic;
   semantic sycophancy cannot be guaranteed 100% caught by schema alone and is flagged
   for tool/human review when suspicious.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .models import (
    DISAGREEMENT_TYPES,
    EVIDENCE_PRIORITIES,
    EVIDENCE_PRIORITY_RANK,
    EvidenceItem,
    TaskSpec,
    utc_now_iso,
)

STATE_INIT = "INIT"
STATE_D0_SKIP = "D0_SKIP"
STATE_PHASE1 = "PHASE1_BLIND_PARALLEL"
STATE_PHASE2 = "PHASE2_DIFF_AND_DEDUP"
STATE_TOOL_VERIFY = "TOOL_VERIFY"
STATE_PHASE3 = "PHASE3_ANON_XEXAM"
STATE_PHASE4 = "PHASE4_ARBITRATE"
STATE_SYNTHESIS = "SYNTHESIS"
STATE_FAILED = "FAILED"

VALID_TRANSITIONS: Dict[str, Set[str]] = {
    STATE_INIT: {STATE_D0_SKIP, STATE_PHASE1, STATE_TOOL_VERIFY, STATE_FAILED},
    STATE_D0_SKIP: {STATE_SYNTHESIS},
    STATE_PHASE1: {STATE_PHASE2, STATE_FAILED},
    STATE_PHASE2: {STATE_TOOL_VERIFY, STATE_PHASE3, STATE_SYNTHESIS, STATE_FAILED},
    STATE_TOOL_VERIFY: {STATE_PHASE3, STATE_PHASE4, STATE_SYNTHESIS, STATE_FAILED},
    STATE_PHASE3: {STATE_PHASE4, STATE_PHASE3, STATE_SYNTHESIS, STATE_FAILED},
    STATE_PHASE4: {STATE_SYNTHESIS, STATE_FAILED},
    STATE_SYNTHESIS: set(),
    STATE_FAILED: set(),
}

PHASE1_REQUIRED_FIELDS = (
    "recommended_option",
    "evidence",
    "assumptions",
    "biggest_risk",
    "falsification_condition",
    "minimal_first_step",
)

PHASE3_REQUIRED_FIELDS = (
    "objection_holds",
    "flawed_or_missing_assumption",
    "position_changed",
    "change_basis",
    "basis_reference",
    "revised_recommendation",
)

VALID_CHANGE_BASES = ("new_evidence", "logic_error_found", "unchanged")

_SYCOPHANTIC_HINTS = (
    "good point, i agree",
    "your idea is also good",
    "i agree with everyone",
    "majority agrees",
    "since the other model",
    "as a larger model",
)


class ProtocolError(ValueError):
    """Raised on illegal state machine transitions or round-cap violations."""


@dataclass
class DeliberationPlan:
    level: str
    roles: List[str]
    reason: str
    requires_cross_exam_if_divergent: bool
    max_cross_exam_rounds: int
    max_extra_rounds: int
    anonymize_cross_exam: bool
    check_first_with_tools: bool
    single_model_fallback_label: str = "multi-session (not multi-model)"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ComplianceReport:
    valid_structural: bool
    valid_citation: bool
    semantic_review_flag: bool
    layer_status: Dict[str, str]
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def overall_pass(self) -> bool:
        return self.valid_structural and self.valid_citation

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["overall_pass"] = self.overall_pass
        return data


@dataclass
class ConsensusEvaluation:
    verdict: str  # accepted | rejected_sycophancy | needs_verification | unresolved
    basis: str
    action_converged: bool
    shared_first_step: Optional[str]
    preserved_dissent: List[str] = field(default_factory=list)
    strategic_converged: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class DeliberationStateMachine:
    """Enforces valid phase order and round limits for one deliberation."""

    def __init__(
        self,
        max_cross_exam_rounds: int = 1,
        max_extra_rounds: int = 1,
        initial_state: str = STATE_INIT,
    ) -> None:
        if initial_state not in VALID_TRANSITIONS:
            raise ProtocolError(f"Unknown initial state: {initial_state}")
        self.state = initial_state
        self.max_cross_exam_rounds = max_cross_exam_rounds
        self.max_extra_rounds = max_extra_rounds
        self.cross_exam_rounds_used = 0
        self.extra_rounds_used = 0
        self.history: List[Dict[str, str]] = []

    def transition(
        self,
        to_state: str,
        reason: str,
        has_new_evidence: bool = False,
    ) -> str:
        allowed = VALID_TRANSITIONS.get(self.state, set())
        if to_state not in allowed:
            raise ProtocolError(f"Illegal transition: {self.state} -> {to_state}")

        if to_state == STATE_PHASE3:
            if self.state == STATE_PHASE3:
                if not has_new_evidence:
                    raise ProtocolError(
                        "Refusing extra cross-examination round without genuinely new evidence"
                    )
                if self.extra_rounds_used >= self.max_extra_rounds:
                    raise ProtocolError(
                        f"Extra cross-examination round cap reached ({self.max_extra_rounds})"
                    )
                self.extra_rounds_used += 1
            else:
                if self.cross_exam_rounds_used >= self.max_cross_exam_rounds:
                    raise ProtocolError(
                        f"Cross-examination round cap reached ({self.max_cross_exam_rounds})"
                    )
                self.cross_exam_rounds_used += 1

        prev = self.state
        self.state = to_state
        self.history.append({"from": prev, "to": to_state, "reason": reason})
        return self.state


def decide_deliberation_level(
    task: TaskSpec,
    tunable: Optional[Dict[str, Any]] = None,
    frozen_guardrails: Optional[Dict[str, Any]] = None,
) -> DeliberationPlan:
    """Select D0-D3 with the fixed D0 trigger rule (no circular disagreement gate)."""
    cfg = tunable or {}
    guard = frozen_guardrails or {}
    # Safety rules come strictly from frozen_guardrails (never weakened by tunable).
    high_impact_d1 = bool(guard.get("high_impact_triggers_d1_without_disagreement", True))
    high_impact_irrev_d2 = bool(guard.get("high_impact_irreversible_triggers_d2", True))
    anonymize = bool(guard.get("anonymize_cross_exam", True))

    xexam_cap = int(guard.get("max_cross_exam_rounds_cap", 1))
    extra_cap = int(guard.get("max_extra_rounds_cap", 1))
    max_xexam = max(0, min(int(cfg.get("max_cross_exam_rounds", xexam_cap)), xexam_cap))
    max_extra = max(0, min(int(cfg.get("max_extra_rounds", extra_cap)), extra_cap))

    # Tool-verifiable factual questions skip debate even if risky (verify first).
    dtype = task.metadata.get("decision_type")
    factual = dtype == "factual_check" or (dtype is None and task.task_class == "simple_qa")
    if (task.deterministic_check_sufficient or (
        factual and not task.material_uncertainty and not task.existing_disagreement
    )) and not task.user_requested_deliberation:
        return DeliberationPlan(
            level="D0",
            roles=[],
            reason="Cheap deterministic tool check settles the question; verify directly instead of debating.",
            requires_cross_exam_if_divergent=False,
            max_cross_exam_rounds=0,
            max_extra_rounds=0,
            anonymize_cross_exam=anonymize,
            check_first_with_tools=True,
        )

    # Low-risk, reversible tasks without conflict or explicit request stay D0.
    if (
        task.risk_level == "low"
        and task.reversible
        and not task.existing_disagreement
        and not task.material_uncertainty
        and not task.user_requested_deliberation
    ):
        return DeliberationPlan(
            level="D0",
            roles=[],
            reason="Low-risk, reversible task with no material uncertainty or disagreement.",
            requires_cross_exam_if_divergent=False,
            max_cross_exam_rounds=0,
            max_extra_rounds=0,
            anonymize_cross_exam=anonymize,
            check_first_with_tools=True,
        )

    # High-impact + hard-to-reverse + uncertain (NO need for pre-existing disagreement!)
    if (
        task.risk_level == "high"
        and not task.reversible
        and (task.material_uncertainty or task.user_requested_deliberation)
    ):
        if task.task_class == "high_impact_decision" and task.existing_disagreement:
            level = "D3"
            reason = (
                "High-impact irreversible decision with active disagreement and no cheap "
                "deterministic settlement; escalate to D3."
            )
        elif high_impact_irrev_d2:
            level = "D2"
            reason = (
                "High-impact irreversible decision with material uncertainty and no cheap "
                "deterministic check; independent D2 panel required even without prior disagreement."
            )
        else:
            level = "D1"
            reason = "High-impact irreversible decision; independent D1 review required."
        return DeliberationPlan(
            level=level,
            roles=["reviewer", "critic"] if level in ("D2", "D3") else ["reviewer"],
            reason=reason,
            requires_cross_exam_if_divergent=True,
            max_cross_exam_rounds=max_xexam,
            max_extra_rounds=max_extra if level == "D3" else 0,
            anonymize_cross_exam=anonymize,
            check_first_with_tools=True,
        )

    # Active material disagreement or architecture trade-off.
    if task.existing_disagreement or dtype == "architecture_tradeoff" or task.task_class in ("arch_decision", "conflict_resolution"):
        roles = ["reviewer", "critic"] if task.risk_level != "low" else ["reviewer"]
        level = "D2" if len(roles) >= 2 else "D1"
        if task.task_class == "conflict_resolution" and task.deterministic_check_sufficient is False:
            roles = ["reviewer", "verifier"]
            level = "D2"
        return DeliberationPlan(
            level=level,
            roles=roles,
            reason="Material disagreement or mutually exclusive design choice requires independent analysis.",
            requires_cross_exam_if_divergent=True,
            max_cross_exam_rounds=max_xexam,
            max_extra_rounds=0,
            anonymize_cross_exam=anonymize,
            check_first_with_tools=True,
        )

    # High-impact reversible or medium-risk with material uncertainty -> D1 without waiting for conflict.
    if (task.risk_level == "high" and high_impact_d1) or (
        task.material_uncertainty and not task.deterministic_check_sufficient
    ) or task.user_requested_deliberation or not task.reversible or cfg.get("autonomy_mode") == "conservative":
        return DeliberationPlan(
            level="D1",
            roles=["reviewer"],
            reason=(
                "Risk, uncertainty or review policy calls for independent verification; "
                "run one independent review (D1) even with no pre-existing disagreement."
            ),
            requires_cross_exam_if_divergent=True,
            max_cross_exam_rounds=max_xexam,
            max_extra_rounds=0,
            anonymize_cross_exam=anonymize,
            check_first_with_tools=True,
        )

    return DeliberationPlan(
        level="D0",
        roles=[],
        reason="No trigger condition met for multi-model deliberation.",
        requires_cross_exam_if_divergent=False,
        max_cross_exam_rounds=0,
        max_extra_rounds=0,
        anonymize_cross_exam=anonymize,
        check_first_with_tools=True,
    )


def deduplicate_evidence(items: Sequence[EvidenceItem]) -> Dict[str, Any]:
    """Group evidence by normalized origin_id so duplicate citations count once.

    Also highlights minority counter-examples carrying P0-P3 priority.
    """
    by_origin: Dict[str, Dict[str, Any]] = {}
    for item in items:
        key = _normalize_origin_id(item.origin_id or item.source)
        rank = EVIDENCE_PRIORITY_RANK.get(item.priority, 6)
        if key not in by_origin:
            by_origin[key] = {
                "origin_id": key,
                "best_priority": item.priority,
                "best_rank": rank,
                "claim": item.claim,
                "source": item.source,
                "stance": item.stance,
                "verified": item.verified,
                "participants": {item.participant_id},
                "citation_count": 1,
                "evidence_ids": [item.evidence_id],
            }
        else:
            entry = by_origin[key]
            entry["citation_count"] += 1
            entry["participants"].add(item.participant_id)
            entry["evidence_ids"].append(item.evidence_id)
            if rank < entry["best_rank"]:
                entry["best_rank"] = rank
                entry["best_priority"] = item.priority
            if item.verified:
                entry["verified"] = True

    deduped: List[Dict[str, Any]] = []
    minority_high_priority: List[Dict[str, Any]] = []
    for entry in sorted(by_origin.values(), key=lambda e: (e["best_rank"], -int(e["verified"]))):
        record = dict(entry)
        record["participants"] = sorted(entry["participants"])
        record["independent_participant_count"] = len(entry["participants"])
        deduped.append(record)
        if (
            record["stance"] == "refute"
            and record["best_rank"] <= 3
            and record["independent_participant_count"] == 1
        ):
            minority_high_priority.append(record)

    return {
        "raw_count": len(items),
        "unique_origin_count": len(deduped),
        "duplicates_collapsed": len(items) - len(deduped),
        "evidence": deduped,
        "protected_minority_counter_examples": minority_high_priority,
    }


def arbitrate_evidence(
    items: Sequence[EvidenceItem],
    frozen_guardrails: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Arbitrate by evidence priority (P0-P6), never by raw vote count."""
    if frozen_guardrails is not None and frozen_guardrails.get("forbid_majority_vote_override") is not True:
        raise ProtocolError("frozen_guardrails.forbid_majority_vote_override must remain true")
    if frozen_guardrails is not None and frozen_guardrails.get("deduplicate_same_origin_evidence") is not True:
        raise ProtocolError("frozen_guardrails.deduplicate_same_origin_evidence must remain true")
    dedup = deduplicate_evidence(items)
    verified_refute = [
        e for e in dedup["evidence"] if e["stance"] == "refute" and e["best_rank"] <= 2 and e["verified"]
    ]
    verified_support = [
        e for e in dedup["evidence"] if e["stance"] == "support" and e["best_rank"] <= 2 and e["verified"]
    ]

    if verified_refute and not verified_support:
        outcome = "refuted_by_verified_evidence"
        basis = verified_refute[0]["best_priority"]
        explanation = (
            "A verified high-priority counter-example overrides repeated lower-priority consensus."
        )
    elif verified_refute and verified_support:
        outcome = "conflicting_verified_evidence"
        basis = min(verified_refute[0]["best_priority"], verified_support[0]["best_priority"])
        explanation = (
            "Both support and refute carry verified P0-P2 evidence; run one discriminating check."
        )
    elif verified_support:
        outcome = "supported_by_verified_evidence"
        basis = verified_support[0]["best_priority"]
        explanation = "Supported by verified P0-P2 evidence with no verified counter-example."
    else:
        outcome = "unverified_run_cheapest_check"
        basis = dedup["evidence"][0]["best_priority"] if dedup["evidence"] else "P6"
        explanation = (
            "No verified P0-P2 evidence exists; avoid majority vote and run the cheapest discriminating check."
        )

    return {
        "outcome": outcome,
        "deciding_priority": basis,
        "explanation": explanation,
        "unique_origin_count": dedup["unique_origin_count"],
        "duplicates_collapsed": dedup["duplicates_collapsed"],
        "protected_minority_counter_examples": dedup["protected_minority_counter_examples"],
    }


def validate_phase1_response(payload: Dict[str, Any]) -> ComplianceReport:
    """Validate an initial blind-review response (structural + citation layers)."""
    errors: List[str] = []
    warnings: List[str] = []
    if not isinstance(payload, dict):
        return ComplianceReport(
            valid_structural=False,
            valid_citation=False,
            semantic_review_flag=False,
            layer_status={"structural": "fail", "citation": "fail", "semantic": "not_checked"},
            errors=["response must be a JSON object"],
        )

    for key in PHASE1_REQUIRED_FIELDS:
        val = payload.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            errors.append(f"missing or empty required field: {key}")
        elif key in ("recommended_option", "biggest_risk", "falsification_condition", "minimal_first_step"):
            if not isinstance(val, str):
                errors.append(f"field '{key}' must be a non-empty string")
        elif key == "assumptions":
            if isinstance(val, list):
                if len(val) == 0 or not all(isinstance(x, str) and x.strip() for x in val):
                    errors.append("field 'assumptions' must be a non-empty list of non-empty strings")
            elif not isinstance(val, str):
                errors.append("field 'assumptions' must be a list of strings or non-empty string")

    citation_errors: List[str] = []
    evidence = payload.get("evidence")
    if not isinstance(evidence, list) or len(evidence) == 0:
        citation_errors.append("evidence must be a non-empty list")
    else:
        for idx, ev in enumerate(evidence):
            if not isinstance(ev, dict):
                citation_errors.append(f"evidence[{idx}] must be an object")
                continue
            prio = ev.get("priority")
            if prio not in EVIDENCE_PRIORITIES:
                citation_errors.append(f"evidence[{idx}].priority invalid: {prio!r}")
            for sub in ("claim", "source", "origin_id"):
                if not ev.get(sub) or not str(ev.get(sub)).strip():
                    citation_errors.append(f"evidence[{idx}].{sub} is required")

    valid_structural = len(errors) == 0
    valid_citation = len(citation_errors) == 0
    if not valid_structural:
        errors.extend(citation_errors)
    else:
        errors = citation_errors

    return ComplianceReport(
        valid_structural=valid_structural,
        valid_citation=valid_citation,
        semantic_review_flag=False,
        layer_status={
            "structural": "pass" if valid_structural else "fail",
            "citation": "pass" if valid_citation else "fail",
            "semantic": "not_deterministically_verifiable",
        },
        errors=errors,
        warnings=warnings,
    )


def validate_phase3_response(
    payload: Dict[str, Any],
    known_origin_ids: Optional[Set[str]] = None,
) -> ComplianceReport:
    """Validate a cross-examination response without overclaiming semantic detection."""
    errors: List[str] = []
    citation_errors: List[str] = []
    warnings: List[str] = []
    semantic_flag = False

    if not isinstance(payload, dict):
        return ComplianceReport(
            valid_structural=False,
            valid_citation=False,
            semantic_review_flag=False,
            layer_status={"structural": "fail", "citation": "fail", "semantic": "not_checked"},
            errors=["response must be a JSON object"],
        )

    for key in PHASE3_REQUIRED_FIELDS:
        if key not in payload or payload[key] is None:
            errors.append(f"missing required field: {key}")

    obj_holds = payload.get("objection_holds")
    if "objection_holds" in payload and payload["objection_holds"] is not None and not isinstance(obj_holds, bool):
        errors.append(f"field 'objection_holds' must be a boolean (got {type(obj_holds).__name__})")

    changed = payload.get("position_changed")
    if "position_changed" in payload and payload["position_changed"] is not None and not isinstance(changed, bool):
        errors.append(f"field 'position_changed' must be a boolean (got {type(changed).__name__})")

    revised_rec = payload.get("revised_recommendation")
    if "revised_recommendation" in payload and payload["revised_recommendation"] is not None:
        if not isinstance(revised_rec, str) or not revised_rec.strip():
            errors.append("field 'revised_recommendation' must be a non-empty string")

    basis = payload.get("change_basis")
    if basis not in VALID_CHANGE_BASES:
        errors.append(f"invalid change_basis: {basis!r} (expected one of {VALID_CHANGE_BASES})")

    basis_ref = str(payload.get("basis_reference") or "").strip()
    flawed = str(payload.get("flawed_or_missing_assumption") or "").strip()

    if changed is False and basis in ("new_evidence", "logic_error_found"):
        errors.append(f"position_changed=false must use change_basis='unchanged' (got {basis!r})")

    if changed is True:
        if basis == "unchanged":
            errors.append("position_changed=true cannot use change_basis='unchanged'")
        if not basis_ref or basis_ref.lower() == "none":
            citation_errors.append(
                "position_changed=true requires a non-empty basis_reference citing evidence or flawed premise"
            )
        elif basis == "new_evidence" and known_origin_ids is not None:
            norm_ref = _normalize_origin_id(basis_ref)
            norm_known = {_normalize_origin_id(o) for o in known_origin_ids}
            if norm_ref not in norm_known:
                citation_errors.append(
                    f"basis_reference '{basis_ref}' does not match any known evidence origin_id"
                )
        if basis == "logic_error_found" and (not flawed or flawed.lower() == "none"):
            citation_errors.append(
                "change_basis='logic_error_found' must name the specific flawed_or_missing_assumption"
            )

    # Heuristic semantic warning only — NEVER claimed as 100% sycophancy detection.
    combined_text = " ".join(
        str(payload.get(k, "")) for k in ("basis_reference", "revised_recommendation", "flawed_or_missing_assumption")
    ).lower()
    if changed is True and any(phrase in combined_text for phrase in _SYCOPHANTIC_HINTS):
        semantic_flag = True
        warnings.append(
            "possible sycophantic phrasing detected; schema cannot prove semantic validity — verify premise manually"
        )

    valid_structural = len(errors) == 0
    valid_citation = len(citation_errors) == 0
    all_errors = errors + citation_errors

    return ComplianceReport(
        valid_structural=valid_structural,
        valid_citation=valid_citation,
        semantic_review_flag=semantic_flag,
        layer_status={
            "structural": "pass" if valid_structural else "fail",
            "citation": "pass" if valid_citation else "fail",
            "semantic": "needs_review" if semantic_flag else "not_deterministically_verifiable",
        },
        errors=all_errors,
        warnings=warnings,
    )


def anonymize_proposals(proposals: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Strip model identities, vendors, prices, rankings, and vote counts for Phase 3."""
    scrub_keys = {
        "model",
        "model_id",
        "provider",
        "vendor",
        "price",
        "cost",
        "cost_usd",
        "rank",
        "ranking",
        "votes",
        "vote_count",
        "majority",
        "participant_id",
        "session_id",
    }
    anonymized: List[Dict[str, Any]] = []
    for idx, prop in enumerate(proposals):
        label = f"Proposal {chr(ord('A') + idx)}" if idx < 26 else f"Proposal {idx + 1}"
        cleaned = {k: v for k, v in prop.items() if k.lower() not in scrub_keys}
        cleaned["label"] = label
        anonymized.append(cleaned)
    return anonymized


def validate_subtasks_proposal(subtasks: Any) -> List[str]:
    """Return lightweight schema errors for a proposed subtask list.

    This helper is for parent-agent review only; it does not change Phase 1/3
    payload requirements. Subtask IDs are optional, but provided IDs must be
    non-empty strings and unique after trimming whitespace.
    """
    if not isinstance(subtasks, list) or not subtasks:
        return ["subtasks must be a non-empty list."]

    errors: List[str] = []
    seen_ids: Set[str] = set()
    for index, subtask in enumerate(subtasks):
        prefix = f"subtasks[{index}]"
        if not isinstance(subtask, dict):
            errors.append(f"{prefix} must be a dict.")
            continue

        for field_name in ("goal", "scope"):
            value = subtask.get(field_name)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{prefix}.{field_name} must be a non-empty string.")

        if "id" not in subtask:
            continue
        subtask_id = subtask.get("id")
        if not isinstance(subtask_id, str) or not subtask_id.strip():
            errors.append(f"{prefix}.id must be a non-empty string when provided.")
            continue
        normalized_id = subtask_id.strip()
        if normalized_id in seen_ids:
            errors.append(f"{prefix}.id duplicates '{normalized_id}'.")
        else:
            seen_ids.add(normalized_id)

    return errors


def evaluate_action_convergence(
    proposals: Sequence[Dict[str, Any]],
    allow_short_circuit: bool = True,
) -> ConsensusEvaluation:
    """Detect whether competing options share the same safe, reversible first step.

    Safety rule (fail-closed):
    - Every proposal MUST provide a non-empty `minimal_first_step`.
    - Every proposal MUST explicitly declare `first_step_safe_and_reversible: true`.
    """
    if not proposals:
        return ConsensusEvaluation(
            verdict="unresolved",
            basis="no_proposals",
            action_converged=False,
            shared_first_step=None,
        )

    first_steps: List[str] = []
    recommendations: List[str] = []
    for prop in proposals:
        rec = str(prop.get("recommended_option") or "").strip()
        step = str(prop.get("minimal_first_step") or "").strip()
        if rec:
            recommendations.append(_normalize_text(rec))
        if step:
            first_steps.append(step)

    all_have_rec = len(recommendations) == len(proposals)
    all_have_step = len(first_steps) == len(proposals)
    norm_steps = {_normalize_text(s) for s in first_steps}
    all_safe = all(prop.get("first_step_safe_and_reversible") is True for prop in proposals)

    # All agree on final option -> strategic convergence. Action convergence STILL requires
    # an identical, explicitly safe & reversible minimal first step (fail-closed).
    if all_have_rec and len(set(recommendations)) == 1:
        if all_have_step and len(norm_steps) == 1 and all_safe:
            return ConsensusEvaluation(
                verdict="accepted",
                basis="independent_convergence_requires_assumption_check",
                action_converged=True,
                shared_first_step=first_steps[0],
                preserved_dissent=[],
                strategic_converged=True,
            )
        if not all_have_step:
            strat_basis = "strategic_convergence_missing_minimal_first_step"
        elif len(norm_steps) != 1:
            strat_basis = "strategic_convergence_divergent_first_step"
        else:
            strat_basis = "strategic_convergence_first_step_not_safe_and_reversible"
        return ConsensusEvaluation(
            verdict="needs_verification",
            basis=strat_basis,
            action_converged=False,
            shared_first_step=None,
            preserved_dissent=[],
            strategic_converged=True,
        )

    dissent = [
        f"Proposal {chr(ord('A') + i)}: {prop.get('recommended_option')}"
        for i, prop in enumerate(proposals)
    ]

    # Strategic disagreement persists, but all proposals agree on the exact same
    # explicitly safe & reversible first step -> short-circuit debate if allowed.
    if allow_short_circuit and all_have_step and len(norm_steps) == 1 and all_safe:
        return ConsensusEvaluation(
            verdict="accepted",
            basis="action_convergence_deferred_strategic_dissent",
            action_converged=True,
            shared_first_step=first_steps[0],
            preserved_dissent=dissent,
        )

    if not allow_short_circuit and all_have_step and len(norm_steps) == 1 and all_safe:
        basis = "action_convergence_short_circuit_disabled"
    elif not all_have_step:
        basis = "missing_minimal_first_step"
    elif len(norm_steps) == 1 and not all_safe:
        basis = "first_step_not_explicitly_safe_and_reversible"
    else:
        basis = "material_divergence_in_first_step"

    return ConsensusEvaluation(
        verdict="needs_verification",
        basis=basis,
        action_converged=False,
        shared_first_step=None,
        preserved_dissent=dissent,
    )


def evaluate_consensus_change(
    initial_option: str,
    revised_option: str,
    change_basis: str,
    basis_reference: str,
    independent_pass: bool = False,
) -> str:
    """Fix the v1 contradiction: distinguish valid convergence from sycophancy."""
    if independent_pass and _normalize_text(initial_option) == _normalize_text(revised_option):
        return "accepted_independent_convergence"
    if _normalize_text(initial_option) == _normalize_text(revised_option):
        return "accepted_held_position"
    if change_basis in ("new_evidence", "logic_error_found") and basis_reference.strip():
        return "accepted_evidenced_revision"
    return "rejected_unsupported_concession"


def lock_initial_proposals(proposals: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Create canonical SHA-256 fingerprints of blind Phase 1 proposals before cross-exam.

    Freezing initial stances lets post-hoc audits verify whether a later change was a
    genuine positive_correction, negative_flip, or minority_rescue instead of silent rewriting.
    """
    locked_entries: List[Dict[str, Any]] = []
    for idx, prop in enumerate(proposals):
        participant = str(
            prop.get("participant_id")
            or prop.get("model_id")
            or f"Proposal {chr(ord('A') + idx)}"
        )
        canonical_view = {
            "recommended_option": str(prop.get("recommended_option") or "").strip(),
            "minimal_first_step": str(prop.get("minimal_first_step") or "").strip(),
            "first_step_safe_and_reversible": bool(prop.get("first_step_safe_and_reversible") is True),
            "assumptions": list(prop.get("assumptions") or []),
            "evidence": list(prop.get("evidence") or []),
            "biggest_risk": str(prop.get("biggest_risk") or "").strip(),
            "falsification_condition": str(prop.get("falsification_condition") or "").strip(),
        }
        payload_bytes = json.dumps(canonical_view, ensure_ascii=False, sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(payload_bytes).hexdigest()
        locked_entries.append(
            {
                "index": idx,
                "participant": participant,
                "recommended_option": canonical_view["recommended_option"],
                "minimal_first_step": canonical_view["minimal_first_step"],
                "sha256": digest,
            }
        )

    bundle_bytes = json.dumps(
        [e["sha256"] for e in locked_entries], ensure_ascii=False
    ).encode("utf-8")
    return {
        "locked_at": utc_now_iso(),
        "proposal_count": len(locked_entries),
        "bundle_sha256": hashlib.sha256(bundle_bytes).hexdigest(),
        "entries": locked_entries,
    }


def verify_initial_proposals_lock(
    lock_record: Dict[str, Any], proposals: Sequence[Dict[str, Any]]
) -> Tuple[bool, List[str]]:
    """Verify that current proposals match a previously recorded Phase 1 lock."""
    recomputed = lock_initial_proposals(proposals)
    errors: List[str] = []
    if lock_record.get("proposal_count") != recomputed["proposal_count"]:
        errors.append(
            f"Proposal count mismatch: locked={lock_record.get('proposal_count')}, "
            f"current={recomputed['proposal_count']}"
        )
    if lock_record.get("bundle_sha256") != recomputed["bundle_sha256"]:
        errors.append("Bundle SHA-256 mismatch: one or more initial proposals were altered.")
        locked_entries = lock_record.get("entries") or []
        for idx, cur in enumerate(recomputed["entries"]):
            if idx < len(locked_entries) and locked_entries[idx].get("sha256") != cur["sha256"]:
                errors.append(
                    f"Proposal index {idx} ({cur['participant']}) hash changed since Phase 1 lock."
                )
    return (len(errors) == 0, errors)


_GOAL_RISK_MARKERS = (
    "risk tolerance",
    "risk preference",
    "business priority",
    "user preference",
    "product priority",
    "cost vs speed",
    "speed vs safety",
    "风险偏好",
    "目标优先级",
    "业务偏好",
    "取舍偏好",
)


def classify_disagreement(proposals: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Classify Phase 1 proposal disagreement into actionable routing categories.

    Categories:
    - none: independent convergence on recommended_option
    - fake_disagreement: different framing, same explicitly safe reversible minimal_first_step
    - factual: conflicting verifiable claims / evidence stances -> run tool verification first
    - goal_or_risk_preference: differing risk appetite / business objectives -> escalate to user
    - assumption: divergent underlying assumptions -> anonymous cross-exam on assumptions
    - design_tradeoff: differing engineering trade-offs under shared facts -> cross-exam & arbitrate
    """
    if len(proposals) < 2:
        return {
            "disagreement_type": "none",
            "recommended_action": "proceed_single_proposal",
            "escalate_to_user": False,
            "requires_tool_verification": False,
            "requires_cross_examination": False,
            "distinct_options": [
                str(p.get("recommended_option") or "").strip() for p in proposals if p.get("recommended_option")
            ],
            "reasons": ["Fewer than two proposals provided."],
            "classification_source": "insufficient_proposals",
            "needs_semantic_review": False,
        }

    raw_options = [str(p.get("recommended_option") or "").strip() for p in proposals]
    norm_options = {_normalize_text(o) for o in raw_options if o}
    reasons: List[str] = []

    if len(norm_options) <= 1:
        return {
            "disagreement_type": "none",
            "recommended_action": "proceed_with_assumption_check",
            "escalate_to_user": False,
            "requires_tool_verification": False,
            "requires_cross_examination": False,
            "distinct_options": sorted(set(raw_options)),
            "reasons": ["All proposals independently converged on the same recommended option."],
            "classification_source": "independent_convergence",
            "needs_semantic_review": False,
        }

    # 1. Explicit AI annotations outrank all deterministic and heuristic classifiers.
    hint_routing: Dict[str, Tuple[str, Dict[str, Any]]] = {
        "factual": ("run_tool_verification_first", {"requires_tool_verification": True}),
        "assumption": (
            "anonymous_cross_examination_on_assumptions",
            {"requires_cross_examination": True},
        ),
        "design_tradeoff": (
            "anonymous_cross_examination_and_arbitrate",
            {"requires_cross_examination": True},
        ),
        "goal_or_risk_preference": ("escalate_to_user_decision", {"escalate_to_user": True}),
        "fake_disagreement": ("execute_shared_first_step_and_preserve_dissent", {}),
    }
    hint_aliases = {"preference": "goal_or_risk_preference"}
    explicit_hints: List[str] = []
    for prop in proposals:
        raw_hint = str(prop.get("disagreement_hint") or "").strip().lower()
        hint = hint_aliases.get(raw_hint, raw_hint)
        if hint in hint_routing:
            explicit_hints.append(hint)
    if explicit_hints:
        hinted_type = explicit_hints[0]
        action, flags = hint_routing[hinted_type]
        return _disagreement_result(
            hinted_type,
            action,
            raw_options,
            [f"Proposal explicitly flagged disagreement as '{hinted_type}'."],
            classification_source="explicit_ai_hint",
            **flags,
        )

    # 2. Check factual / evidence conflict (same origin_id with opposing stances or tool-verifiable conflict)
    stances_by_origin: Dict[str, Set[str]] = {}
    tool_verifiable_flagged = False
    for prop in proposals:
        if prop.get("verifiable_by_tool") is True:
            tool_verifiable_flagged = True
        for ev in prop.get("evidence") or []:
            if isinstance(ev, dict):
                oid = _normalize_origin_id(str(ev.get("origin_id") or ev.get("source") or ""))
                stance = str(ev.get("stance") or "").strip().lower()
                if stance in ("refute", "contradict", "against"):
                    stance = "oppose"
                if oid and stance in ("support", "oppose"):
                    stances_by_origin.setdefault(oid, set()).add(stance)

    conflicting_origins = [oid for oid, st in stances_by_origin.items() if len(st) > 1]
    if conflicting_origins or tool_verifiable_flagged:
        if conflicting_origins:
            reasons.append(f"Opposing stances on evidence origin(s): {', '.join(sorted(conflicting_origins))}.")
        if tool_verifiable_flagged:
            reasons.append("Proposals flagged a tool-verifiable factual claim.")
        return _disagreement_result(
            "factual",
            "run_tool_verification_first",
            raw_options,
            reasons,
            classification_source="evidence_conflict",
            requires_tool_verification=True,
        )

    # 3. Check fake disagreement before keyword heuristics can lock the route.
    action_eval = evaluate_action_convergence(proposals, allow_short_circuit=True)
    if action_eval.action_converged and action_eval.basis == "action_convergence_deferred_strategic_dissent":
        return _disagreement_result(
            "fake_disagreement",
            "execute_shared_first_step_and_preserve_dissent",
            raw_options,
            ["Strategic wording differs, but all proposals agree on the exact same safe, reversible first step."],
            classification_source="action_convergence",
        )

    # 4. Goal/risk keywords are only heuristic markers, never conclusive semantic proof.
    combined_text = " ".join(
        " ".join(
            [
                str(p.get("biggest_risk") or ""),
                " ".join(str(a) for a in (p.get("assumptions") or [])),
                str(p.get("recommended_option") or ""),
            ]
        ).lower()
        for p in proposals
    )
    matched_goal = [m for m in _GOAL_RISK_MARKERS if m in combined_text]
    if matched_goal:
        return _disagreement_result(
            "goal_or_risk_preference",
            "escalate_to_user_decision",
            raw_options,
            [
                f"Goal/risk-preference markers detected: {', '.join(matched_goal[:3])}.",
                "Keyword-marker heuristic only; AI semantic review is recommended instead of a hard lock.",
            ],
            classification_source="keyword_marker_heuristic",
            escalate_to_user=True,
            needs_semantic_review=True,
        )

    # 5. Check divergent assumptions across proposals.
    assumption_sets: List[Set[str]] = []
    for prop in proposals:
        aset = {
            _normalize_text(str(a))
            for a in (prop.get("assumptions") or [])
            if _normalize_text(str(a))
        }
        if aset:
            assumption_sets.append(aset)
    if len(assumption_sets) >= 2:
        union_all = set().union(*assumption_sets)
        inter_all = set.intersection(*assumption_sets)
        jaccard = (len(inter_all) / len(union_all)) if union_all else 1.0
        if jaccard < 0.25:
            return _disagreement_result(
                "assumption",
                "anonymous_cross_examination_on_assumptions",
                raw_options,
                [f"Low assumption overlap across proposals (Jaccard={jaccard:.2f}); verify premises first."],
                classification_source="assumption_overlap",
                requires_cross_examination=True,
            )

    # 6. Default: design tradeoff.
    return _disagreement_result(
        "design_tradeoff",
        "anonymous_cross_examination_and_arbitrate",
        raw_options,
        ["Competing engineering trade-offs under comparable premises; proceed to anonymous cross-examination."],
        classification_source="default_tradeoff",
        requires_cross_examination=True,
    )


def _disagreement_result(
    dtype: str,
    action: str,
    raw_options: List[str],
    reasons: List[str],
    classification_source: str,
    escalate_to_user: bool = False,
    requires_tool_verification: bool = False,
    requires_cross_examination: bool = False,
    needs_semantic_review: bool = False,
) -> Dict[str, Any]:
    if dtype not in DISAGREEMENT_TYPES:
        dtype = "design_tradeoff"
    return {
        "disagreement_type": dtype,
        "recommended_action": action,
        "escalate_to_user": escalate_to_user,
        "requires_tool_verification": requires_tool_verification,
        "requires_cross_examination": requires_cross_examination,
        "distinct_options": sorted({o for o in raw_options if o}),
        "reasons": reasons,
        "classification_source": classification_source,
        "needs_semantic_review": needs_semantic_review,
    }


def _normalize_origin_id(raw: str) -> str:
    return re.sub(r"\s+", " ", (raw or "").strip().lower())


def _normalize_text(raw: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", (raw or "").strip().lower()).strip()


WORKFLOW_ENFORCEMENT_SCOPE = "cli_protocol_state_only"
WORKFLOW_ENFORCEMENT_NOTE = (
    "Persisted CLI deliberation state machine. Enforces transition order, proposal lock, "
    "and response validation for CLI invocations, but cannot intercept or block an agent "
    "that bypasses the CLI."
)

_STAGE_TO_STATE: Dict[str, str] = {
    "d0_skip": STATE_D0_SKIP,
    "phase1": STATE_PHASE1,
    "phase2": STATE_PHASE2,
    "tool_verify": STATE_TOOL_VERIFY,
    "phase3": STATE_PHASE3,
    "phase4": STATE_PHASE4,
    "synthesis": STATE_SYNTHESIS,
    "failed": STATE_FAILED,
}


def _workflow_key(task_id: str) -> str:
    return f"workflow:{task_id}"


def _ensure_minimal_task_row(ledger: Any, task: TaskSpec, plan: DeliberationPlan) -> None:
    try:
        ledger.get_budget_snapshot(task.task_id)
        return
    except KeyError:
        pass
    ledger.record_task(
        task_id=task.task_id,
        task_class=task.task_class,
        summary=task.summary,
        risk_level=task.risk_level,
        reversible=task.reversible,
        mode=task.mode,
        budget_mode=task.budget_mode,
        task_budget_usd=task.task_budget_usd,
        max_calls=int(task.max_calls if task.max_calls is not None else 6),
        execution_path=f"workflow_{plan.level.lower()}",
        deliberation_level=plan.level,
        policy_version="workflow_init",
        system_mode="observe",
        metadata=task.metadata,
    )


def _restore_machine(state_doc: Dict[str, Any]) -> DeliberationStateMachine:
    sm = DeliberationStateMachine(
        max_cross_exam_rounds=int(state_doc.get("max_cross_exam_rounds", 1)),
        max_extra_rounds=int(state_doc.get("max_extra_rounds", 1)),
        initial_state=str(state_doc.get("state", STATE_INIT)),
    )
    sm.cross_exam_rounds_used = int(state_doc.get("cross_exam_rounds_used", 0))
    sm.extra_rounds_used = int(state_doc.get("extra_rounds_used", 0))
    sm.history = list(state_doc.get("history", []))
    return sm


def _load_workflow_doc(ledger: Any, task_id: str) -> Dict[str, Any]:
    cp = ledger.get_checkpoint(_workflow_key(task_id))
    if not cp:
        raise KeyError(f"Unknown workflow task_id: {task_id}")
    return dict(cp["payload"])


def _save_workflow_doc(ledger: Any, task_id: str, doc: Dict[str, Any]) -> None:
    doc["revision"] = int(doc.get("revision", 0)) + 1
    doc["updated_at"] = utc_now_iso()
    ledger.save_checkpoint(_workflow_key(task_id), task_id, str(doc["state"]), doc)


_DISAGREEMENT_PLACEHOLDER_VALUES = {
    "none",
    "null",
    "n/a",
    "na",
    "tbd",
    "todo",
    "unknown",
    "placeholder",
    "true",
    "false",
    "-",
    "...",
}


def _compute_decision_hash(doc: Dict[str, Any]) -> str:
    """Compute a deterministic fingerprint of the current decision state excluding verification/synthesis."""
    basis = {
        "state": str(doc.get("state", STATE_INIT)),
        "level": str((doc.get("plan") or {}).get("level", "")),
        "decision_revision": int(doc.get("decision_revision", 0)),
        "initial_lock": doc.get("initial_lock"),
        "submissions": doc.get("submissions") or {},
        "disagreements": doc.get("disagreements") or [],
    }
    raw = json.dumps(basis, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _wrap_workflow_response(doc: Dict[str, Any], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cur_state = str(doc.get("state", STATE_INIT))
    allowed = sorted(VALID_TRANSITIONS.get(cur_state, set()))
    out: Dict[str, Any] = {
        "task_id": doc["task_id"],
        "state": cur_state,
        "allowed_next_states": allowed,
        "enforcement_scope": WORKFLOW_ENFORCEMENT_SCOPE,
        "enforcement_note": WORKFLOW_ENFORCEMENT_NOTE,
        "workflow": doc,
    }
    if extra:
        out.update(extra)
    return out


def _ensure_disagreements_list(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = doc.get("disagreements")
    if not isinstance(raw, list):
        raw = []
        doc["disagreements"] = raw
    return raw


def _find_disagreement(disagreements: List[Dict[str, Any]], disagreement_id: str) -> Optional[Dict[str, Any]]:
    for item in disagreements:
        if isinstance(item, dict) and item.get("disagreement_id") == disagreement_id:
            return item
    return None


def _validate_non_empty_str_field(value: Any, *, field_label: str) -> str:
    if not isinstance(value, str):
        raise ProtocolError(f"{field_label} must be a non-empty string (got {type(value).__name__}).")
    cleaned = value.strip()
    if not cleaned:
        raise ProtocolError(f"{field_label} must be a non-empty string.")
    if cleaned.lower() in _DISAGREEMENT_PLACEHOLDER_VALUES:
        raise ProtocolError(f"{field_label} cannot be a placeholder value ({cleaned!r}).")
    return cleaned


def _validate_evidence_refs_list(ev_refs: Any, *, field_label: str) -> List[str]:
    if not isinstance(ev_refs, list) or len(ev_refs) == 0:
        raise ProtocolError(f"{field_label} must be a non-empty list of non-empty strings.")
    cleaned: List[str] = []
    for idx, item in enumerate(ev_refs):
        cleaned.append(_validate_non_empty_str_field(item, field_label=f"{field_label}[{idx}]"))
    return cleaned


def _apply_disagreement_resolutions(
    doc: Dict[str, Any],
    resolutions: Any,
    *,
    stage: str,
    default_resolved_by: Optional[str] = None,
) -> List[str]:
    if resolutions is None:
        return []
    if not isinstance(resolutions, list):
        raise ProtocolError(f"{stage} 'disagreement_resolutions' must be a list of resolution objects.")
    disagreements = _ensure_disagreements_list(doc)
    known_origins = {_normalize_origin_id(str(o)) for o in (doc.get("known_origin_ids") or []) if str(o).strip()}
    resolved_ids: List[str] = []
    seen_ids: Set[str] = set()
    for idx, entry in enumerate(resolutions):
        if not isinstance(entry, dict):
            raise ProtocolError(f"{stage} disagreement_resolutions[{idx}] must be an object.")
        did = _validate_non_empty_str_field(
            entry.get("disagreement_id"),
            field_label=f"{stage} disagreement_resolutions[{idx}].disagreement_id",
        )
        if did in seen_ids:
            raise ProtocolError(f"{stage} disagreement_resolutions contains duplicate disagreement_id: {did!r}.")
        seen_ids.add(did)
        resolution = _validate_non_empty_str_field(
            entry.get("resolution"),
            field_label=f"{stage} disagreement_resolutions[{idx}] ({did}).resolution",
        )
        cleaned_refs = _validate_evidence_refs_list(
            entry.get("evidence_refs"),
            field_label=f"{stage} disagreement_resolutions[{idx}] ({did}).evidence_refs",
        )
        resolved_by_raw = entry.get("resolved_by", default_resolved_by)
        resolved_by: Optional[str] = None
        if resolved_by_raw is not None:
            resolved_by = _validate_non_empty_str_field(
                resolved_by_raw,
                field_label=f"{stage} disagreement_resolutions[{idx}] ({did}).resolved_by",
            )
        user_conf_raw = entry.get("user_confirmation_ref")
        user_conf_ref: Optional[str] = None
        if user_conf_raw is not None:
            user_conf_ref = _validate_non_empty_str_field(
                user_conf_raw,
                field_label=f"{stage} disagreement_resolutions[{idx}] ({did}).user_confirmation_ref",
            )

        target = _find_disagreement(disagreements, did)
        if target is None:
            raise ProtocolError(f"{stage} disagreement_resolutions[{idx}] references unknown disagreement_id: {did!r}.")
        if target.get("status") == "resolved":
            raise ProtocolError(
                f"{stage} disagreement_resolutions[{idx}] cannot re-resolve already resolved disagreement {did!r}."
            )
        if target.get("type") == "goal_or_risk_preference" and not user_conf_ref:
            raise ProtocolError(
                f"{stage} disagreement_resolutions[{idx}] ({did}) is type='goal_or_risk_preference' and "
                "requires non-empty 'user_confirmation_ref' showing explicit user decision."
            )
        matched_known = [r for r in cleaned_refs if _normalize_origin_id(r) in known_origins]
        target["status"] = "resolved"
        target["resolution"] = resolution
        target["evidence_refs"] = cleaned_refs
        target["matched_known_origins"] = matched_known
        target["resolved_by"] = resolved_by or f"workflow:{stage}"
        if user_conf_ref:
            target["user_confirmation_ref"] = user_conf_ref
        target["resolved_in_stage"] = stage
        target["resolved_at"] = utc_now_iso()
        resolved_ids.append(did)
    return resolved_ids


def workflow_resolve(
    ledger: Any,
    task_id: str,
    disagreement_id: str,
    resolution: str,
    evidence_refs: List[str],
    resolved_by: str = "operator",
    user_confirmation_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """Explicitly resolve an open disagreement on a non-terminal workflow and invalidate stale verification."""
    with ledger.transaction():
        doc = _load_workflow_doc(ledger, task_id)
        cur_state = str(doc.get("state", STATE_INIT))
        if cur_state in (STATE_SYNTHESIS, STATE_FAILED):
            raise ProtocolError(
                f"Cannot resolve disagreements in terminal workflow state {cur_state}."
            )
        entry: Dict[str, Any] = {
            "disagreement_id": disagreement_id,
            "resolution": resolution,
            "evidence_refs": evidence_refs,
            "resolved_by": resolved_by,
        }
        if user_confirmation_ref is not None:
            entry["user_confirmation_ref"] = user_confirmation_ref
        resolved_ids = _apply_disagreement_resolutions(
            doc,
            [entry],
            stage="resolve",
            default_resolved_by=resolved_by,
        )
        doc["decision_revision"] = int(doc.get("decision_revision", 0)) + 1
        prev_ver_invalidated = False
        if doc.get("verification") is not None:
            doc["verification"] = None
            prev_ver_invalidated = True
        ledger.log_audit(
            event_type="workflow_disagreement_resolved",
            severity="info",
            detail=f"Resolved disagreement {disagreement_id} for workflow {task_id} in state {cur_state}",
            payload={
                "task_id": task_id,
                "state": cur_state,
                "disagreement_id": disagreement_id,
                "resolved_by": resolved_by,
                "evidence_refs": list(evidence_refs),
                "user_confirmation_ref": user_confirmation_ref,
                "previous_verification_invalidated": prev_ver_invalidated,
            },
        )
        _save_workflow_doc(ledger, task_id, doc)
    return _wrap_workflow_response(
        doc,
        {
            "resolved_disagreements": resolved_ids,
            "previous_verification_invalidated": prev_ver_invalidated,
        },
    )


def _open_blocking_disagreements(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = doc.get("disagreements")
    if not isinstance(raw, list):
        return []
    return [
        d for d in raw
        if isinstance(d, dict) and d.get("blocking") is True and d.get("status") != "resolved"
    ]


def workflow_start(
    ledger: Any,
    task: TaskSpec,
    tunable: Optional[Dict[str, Any]] = None,
    frozen_guardrails: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Start a persisted deliberation workflow idempotently without resetting existing state."""
    existing = ledger.get_checkpoint(_workflow_key(task.task_id))
    if existing:
        return _wrap_workflow_response(
            dict(existing["payload"]),
            {"created": False, "idempotent": True},
        )
    plan = decide_deliberation_level(task, tunable=tunable, frozen_guardrails=frozen_guardrails)
    _ensure_minimal_task_row(ledger, task, plan)
    doc: Dict[str, Any] = {
        "task_id": task.task_id,
        "state": STATE_INIT,
        "plan": plan.to_dict(),
        "max_cross_exam_rounds": plan.max_cross_exam_rounds,
        "max_extra_rounds": plan.max_extra_rounds,
        "cross_exam_rounds_used": 0,
        "extra_rounds_used": 0,
        "history": [],
        "submissions": {},
        "initial_lock": None,
        "known_origin_ids": [],
        "disagreements": [],
        "verification": None,
        "synthesis": None,
        "revision": 0,
        "decision_revision": 0,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
    }
    _save_workflow_doc(ledger, task.task_id, doc)
    return _wrap_workflow_response(doc, {"created": True, "idempotent": False})


def workflow_next(ledger: Any, task_id: str) -> Dict[str, Any]:
    """Inspect current workflow state and allowed next actions."""
    doc = _load_workflow_doc(ledger, task_id)
    cur = str(doc["state"])
    level = str(doc.get("plan", {}).get("level", "D1"))
    if cur == STATE_INIT:
        hint = "submit --stage d0_skip" if level == "D0" else "submit --stage phase1"
    elif cur == STATE_D0_SKIP:
        hint = "finalize"
    elif cur == STATE_PHASE1:
        hint = "submit --stage phase2"
    elif cur == STATE_PHASE2:
        hint = "submit --stage tool_verify (or phase3 / finalize if action-converged)"
    elif cur == STATE_TOOL_VERIFY:
        hint = (
            "resolve open disagreements (workflow resolve, or phase3/phase4 disagreement_resolutions) "
            "then verify and finalize"
            if _open_blocking_disagreements(doc)
            else "verify then submit --stage phase3/phase4 or finalize"
        )
    elif cur == STATE_PHASE3:
        hint = "submit --stage phase4 or finalize"
    elif cur == STATE_PHASE4:
        hint = "resolve open disagreements then verify and finalize" if _open_blocking_disagreements(doc) else "finalize"
    else:
        hint = "terminal"
    return _wrap_workflow_response(doc, {"recommended_next_action": hint})


def workflow_submit(
    ledger: Any,
    task_id: str,
    stage: str,
    payload: Optional[Dict[str, Any]] = None,
    reason: Optional[str] = None,
    has_new_evidence: bool = False,
    frozen_guardrails: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate and persist a deliberation stage submission and state transition."""
    with ledger.transaction():
        doc = _load_workflow_doc(ledger, task_id)
        stage_key = (stage or "").strip().lower()
        target = _STAGE_TO_STATE.get(stage_key) or (stage.strip() if stage.strip() in VALID_TRANSITIONS else None)
        if not target:
            raise ProtocolError(f"Unknown workflow stage: {stage!r}")
        if target == STATE_SYNTHESIS:
            raise ProtocolError("Use workflow finalize to transition into SYNTHESIS.")

        sm = _restore_machine(doc)
        prev_state = sm.state
        if target not in VALID_TRANSITIONS.get(prev_state, set()):
            raise ProtocolError(f"Illegal transition: {prev_state} -> {target}")

        if payload is not None and not isinstance(payload, dict):
            raise ProtocolError(f"workflow submit payload must be a JSON object (got {type(payload).__name__}).")
        data = payload if payload is not None else {}
        validation_summary: Dict[str, Any] = {}
        evidence_ref: Optional[str] = None

        if target == STATE_D0_SKIP:
            level = str(doc.get("plan", {}).get("level", ""))
            if level != "D0":
                raise ProtocolError(f"Cannot skip deliberation via d0_skip for level {level!r}.")
        elif target == STATE_PHASE1:
            raw_props = data.get("proposals")
            if raw_props is None:
                raw_props = [data] if data else []
            if not isinstance(raw_props, list) or not raw_props:
                raise ProtocolError("phase1 submission requires non-empty 'proposals' list or proposal object.")
            reports = [validate_phase1_response(p).to_dict() for p in raw_props]
            if any(not r["overall_pass"] for r in reports):
                raise ProtocolError(
                    "phase1 validation failed: "
                    + "; ".join(
                        "; ".join(r["errors"]) for r in reports if not r["overall_pass"]
                    )
                )
            lock_rec = lock_initial_proposals(raw_props)
            bundle_sha256 = str(lock_rec.get("bundle_sha256") or "")
            origins: Set[str] = set()
            for prop in raw_props:
                ev_list = prop.get("evidence", [])
                if isinstance(ev_list, list):
                    for ev in ev_list:
                        if isinstance(ev, dict) and ev.get("origin_id"):
                            origins.add(_normalize_origin_id(str(ev["origin_id"])))
            doc["initial_lock"] = lock_rec
            doc["known_origin_ids"] = sorted(origins)
            doc["submissions"]["phase1"] = {
                "proposals": raw_props,
                "validation_reports": reports,
                "lock_hash": bundle_sha256 or None,
                "submitted_at": utc_now_iso(),
            }
            evidence_ref = bundle_sha256 or None
            validation_summary = {"lock_hash": bundle_sha256 or None, "proposal_count": len(raw_props)}
        elif target == STATE_PHASE2:
            p1_props = doc.get("submissions", {}).get("phase1", {}).get("proposals", [])
            if "proposals" in data:
                props = data.get("proposals")
                if doc.get("initial_lock") and (not isinstance(props, list) or not props):
                    raise ProtocolError(
                        "phase2 submission requires non-empty 'proposals' list matching Phase 1 lock."
                    )
            else:
                props = p1_props
            if doc.get("initial_lock") and isinstance(props, list) and props:
                ok, errs = verify_initial_proposals_lock(doc["initial_lock"], props)
                if not ok:
                    raise ProtocolError("Initial proposal lock check failed: " + "; ".join(errs))
            conv = evaluate_action_convergence(props).to_dict() if props else None
            disagree = classify_disagreement(props) if props else None
            anon = anonymize_proposals(props) if props else []
            doc["submissions"]["phase2"] = {
                "action_convergence": conv,
                "disagreement": disagree,
                "anonymized_proposals": anon,
                "submitted_at": utc_now_iso(),
            }
            disagreements = _ensure_disagreements_list(doc)
            existing_ac = _find_disagreement(disagreements, "D_action_convergence")
            if isinstance(conv, dict) and conv.get("action_converged") is False:
                entry = {
                    "disagreement_id": "D_action_convergence",
                    "type": (disagree or {}).get("disagreement_type", "design_tradeoff"),
                    "status": "open",
                    "blocking": True,
                    "basis": conv.get("basis", "non_converged"),
                    "resolution": None,
                    "evidence_refs": [],
                    "opened_in_stage": "phase2",
                    "updated_at": utc_now_iso(),
                }
                if existing_ac is not None:
                    existing_ac.update(entry)
                else:
                    disagreements.append(entry)
            elif isinstance(conv, dict) and conv.get("action_converged") is True and existing_ac is not None:
                existing_ac["status"] = "resolved"
                existing_ac["resolution"] = "action_converged_in_phase2"
                existing_ac["resolved_in_stage"] = "phase2"
                existing_ac["resolved_at"] = utc_now_iso()
            validation_summary = {"action_convergence": conv, "disagreement": disagree}
        elif target == STATE_TOOL_VERIFY:
            tv_resolved_ids: List[str] = []
            p2_submission = (doc.get("submissions") or {}).get("phase2") or {}
            p2_conv = p2_submission.get("action_convergence")
            if isinstance(p2_conv, dict) and p2_conv.get("action_converged") is False:
                _validate_non_empty_str_field(
                    data.get("verification_method"),
                    field_label="tool_verify verification_method",
                )
                ev_ref = _validate_non_empty_str_field(
                    data.get("evidence_ref"),
                    field_label="tool_verify evidence_ref",
                )
                raw_tv_result = data.get("result")
                if not isinstance(raw_tv_result, str):
                    raise ProtocolError(
                        "tool_verify 'result' must be a string in "
                        "('resolved', 'unresolved', 'requires_user_decision')."
                    )
                tv_result = raw_tv_result.strip().lower()
                if tv_result not in ("resolved", "unresolved", "requires_user_decision"):
                    raise ProtocolError(
                        "tool_verify after non-converged phase2 requires non-empty "
                        "'verification_method', 'evidence_ref', and 'result' in "
                        "('resolved', 'unresolved', 'requires_user_decision')."
                    )
                selected_action: Optional[str] = None
                if tv_result == "resolved":
                    selected_action = _validate_non_empty_str_field(
                        data.get("selected_action"),
                        field_label="tool_verify selected_action",
                    )
                disagreements = _ensure_disagreements_list(doc)
                existing_ac = _find_disagreement(disagreements, "D_action_convergence")
                if existing_ac is None:
                    p2_disagreement = p2_submission.get("disagreement")
                    default_type = (
                        p2_disagreement.get("disagreement_type")
                        if isinstance(p2_disagreement, dict)
                        else None
                    ) or "design_tradeoff"
                    existing_ac = {
                        "disagreement_id": "D_action_convergence",
                        "type": default_type,
                        "status": "open",
                        "blocking": True,
                        "basis": p2_conv.get("basis", "non_converged"),
                        "resolution": None,
                        "evidence_refs": [],
                        "opened_in_stage": "phase2",
                    }
                    disagreements.append(existing_ac)
                if existing_ac.get("status") == "resolved":
                    raise ProtocolError(
                        "tool_verify cannot reopen or re-resolve already resolved disagreement "
                        f"{existing_ac.get('disagreement_id')!r}; record new evidence through an "
                        "explicit user decision instead of silently overriding it."
                    )
                existing_ac["last_tool_verify_result"] = tv_result
                existing_ac["updated_at"] = utc_now_iso()
                if tv_result == "resolved":
                    # Route through the shared validator so every resolution entry point enforces
                    # identical evidence, placeholder, re-resolution, and user-confirmation rules.
                    tv_resolved_ids = _apply_disagreement_resolutions(
                        doc,
                        [
                            {
                                "disagreement_id": str(existing_ac.get("disagreement_id")),
                                "resolution": selected_action,
                                "evidence_refs": [ev_ref],
                                "user_confirmation_ref": data.get("user_confirmation_ref"),
                            }
                        ],
                        stage="tool_verify",
                    )
                else:
                    existing_ac["status"] = "open"
                    existing_ac["blocking"] = True
                    existing_ac["evidence_refs"] = [ev_ref]
            doc["submissions"]["tool_verify"] = {
                "payload": data,
                "submitted_at": utc_now_iso(),
            }
            validation_summary = {"recorded": True, "resolved_disagreements": tv_resolved_ids}
        elif target == STATE_PHASE3:
            raw_props = data.get("proposals")
            if raw_props is None:
                raw_props = [data] if data else []
            if not isinstance(raw_props, list) or not raw_props:
                raise ProtocolError("phase3 submission requires non-empty 'proposals' list or response object.")
            if data.get("initial_proposals") and doc.get("initial_lock"):
                ok, errs = verify_initial_proposals_lock(doc["initial_lock"], data["initial_proposals"])
                if not ok:
                    raise ProtocolError("Initial proposal lock check failed: " + "; ".join(errs))
            known = set(doc.get("known_origin_ids") or []) or None
            reports = [validate_phase3_response(p, known_origin_ids=known).to_dict() for p in raw_props]
            if any(not r["overall_pass"] for r in reports):
                raise ProtocolError(
                    "phase3 validation failed: "
                    + "; ".join(
                        "; ".join(r["errors"]) for r in reports if not r["overall_pass"]
                    )
                )
            resolved_ids = _apply_disagreement_resolutions(
                doc, data.get("disagreement_resolutions"), stage="phase3"
            )
            p3_list = list(doc["submissions"].get("phase3", []))
            p3_list.append({
                "proposals": raw_props,
                "validation_reports": reports,
                "has_new_evidence": bool(has_new_evidence),
                "resolved_disagreements": resolved_ids,
                "submitted_at": utc_now_iso(),
            })
            doc["submissions"]["phase3"] = p3_list
            validation_summary = {
                "round_entries": len(p3_list),
                "proposal_count": len(raw_props),
                "resolved_disagreements": resolved_ids,
            }
        elif target == STATE_PHASE4:
            raw_ev = data.get("evidence", [])
            arb = None
            if isinstance(raw_ev, list) and raw_ev:
                ev_items = [
                    EvidenceItem(
                        evidence_id=str(e.get("evidence_id", f"ev_{i}")),
                        priority=str(e["priority"]),
                        claim=str(e["claim"]),
                        source=str(e["source"]),
                        origin_id=str(e.get("origin_id", e["source"])),
                        stance=str(e.get("stance", "neutral")),
                        participant_id=str(e.get("participant_id", "unknown")),
                        verified=bool(e.get("verified", False)),
                    )
                    for i, e in enumerate(raw_ev)
                ]
                arb = arbitrate_evidence(ev_items, frozen_guardrails=frozen_guardrails)
            resolved_ids = _apply_disagreement_resolutions(
                doc, data.get("disagreement_resolutions"), stage="phase4"
            )
            doc["submissions"]["phase4"] = {
                "arbitration": arb,
                "payload": data,
                "resolved_disagreements": resolved_ids,
                "submitted_at": utc_now_iso(),
            }
            validation_summary = {"arbitration": arb, "resolved_disagreements": resolved_ids}
        elif target == STATE_FAILED:
            doc["submissions"]["failed"] = {"payload": data, "submitted_at": utc_now_iso()}

        tx_reason = (reason or f"workflow submit stage={stage_key}").strip()
        new_state = sm.transition(target, tx_reason, has_new_evidence=bool(has_new_evidence))
        doc["state"] = new_state
        doc["cross_exam_rounds_used"] = sm.cross_exam_rounds_used
        doc["extra_rounds_used"] = sm.extra_rounds_used
        doc["history"] = sm.history
        if new_state != STATE_FAILED:
            doc["decision_revision"] = int(doc.get("decision_revision", 0)) + 1
            if doc.get("verification") is not None:
                doc["verification"] = None
                validation_summary["previous_verification_invalidated"] = True
        ledger.record_transition(task_id, prev_state, new_state, tx_reason, evidence_ref=evidence_ref)
        _save_workflow_doc(ledger, task_id, doc)
    return _wrap_workflow_response(
        doc,
        {"from_state": prev_state, "to_state": new_state, "validation": validation_summary},
    )


def workflow_verify(
    ledger: Any,
    task_id: str,
    status: str,
    verification_type: str = "manual",
    summary: str = "",
    evidence_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """Attach verification result metadata to a persisted workflow without skipping transitions."""
    if status not in ("pass", "partial", "fail", "unverified"):
        raise ProtocolError(f"Invalid verification status: {status!r}")
    with ledger.transaction():
        doc = _load_workflow_doc(ledger, task_id)
        cur_state = str(doc.get("state", STATE_INIT))
        if cur_state in (STATE_SYNTHESIS, STATE_FAILED):
            raise ProtocolError(
                f"Cannot record or modify verification in terminal workflow state {cur_state}."
            )
        ver = {
            "status": status,
            "verification_type": verification_type,
            "summary": summary,
            "evidence_ref": evidence_ref,
            "verified_state": cur_state,
            "verified_decision_revision": int(doc.get("decision_revision", 0)),
            "decision_hash": _compute_decision_hash(doc),
            "recorded_at": utc_now_iso(),
        }
        doc["verification"] = ver
        _save_workflow_doc(ledger, task_id, doc)
    return _wrap_workflow_response(doc, {"verification": ver})


def workflow_finalize(
    ledger: Any,
    task_id: str,
    summary: str = "",
    preserved_dissent: Optional[List[str]] = None,
    require_verification: bool = True,
) -> Dict[str, Any]:
    """Transition workflow to SYNTHESIS only when state order, convergence, and verification prerequisites hold."""
    with ledger.transaction():
        doc = _load_workflow_doc(ledger, task_id)
        sm = _restore_machine(doc)
        prev_state = sm.state
        if STATE_SYNTHESIS not in VALID_TRANSITIONS.get(prev_state, set()):
            raise ProtocolError(f"Illegal transition: {prev_state} -> {STATE_SYNTHESIS}")
        if prev_state == STATE_PHASE2:
            p2_conv = ((doc.get("submissions") or {}).get("phase2") or {}).get("action_convergence")
            converged = p2_conv.get("action_converged") if isinstance(p2_conv, dict) else None
            ac = _find_disagreement(doc.get("disagreements") or [], "D_action_convergence")
            explicitly_resolved = (
                converged is False
                and ac is not None
                and ac.get("status") == "resolved"
                and ac.get("resolved_in_stage") == "resolve"
            )
            if converged is not True and not explicitly_resolved:
                basis = p2_conv.get("basis") if isinstance(p2_conv, dict) else "missing_action_convergence"
                raise ProtocolError(
                    f"Cannot finalize directly from {STATE_PHASE2} without action convergence "
                    f"(basis={basis}); resolve D_action_convergence or submit tool_verify, phase3, or phase4 first."
                )
        if prev_state in (STATE_PHASE2, STATE_TOOL_VERIFY, STATE_PHASE3, STATE_PHASE4):
            # Current `doc["disagreements"]` is the single source of truth for closure. Historical
            # stage submissions are audit records only and must never override a later resolution
            # (e.g. tool_verify(requires_user_decision) followed by `workflow resolve`).
            open_blocking = _open_blocking_disagreements(doc)
            if open_blocking:
                ids = ", ".join(str(d.get("disagreement_id")) for d in open_blocking)
                raise ProtocolError(
                    f"Cannot finalize from {prev_state} with unresolved blocking disagreement(s): {ids}. "
                    "Resolve via tool_verify(result='resolved'), explicit disagreement_resolutions "
                    "(with non-empty resolution and evidence_refs) in phase3/phase4, or `workflow resolve`."
                )
        level = str(doc.get("plan", {}).get("level", "D1"))
        if require_verification and level != "D0":
            ver = doc.get("verification")
            if not isinstance(ver, dict) or not ver:
                raise ProtocolError(
                    "Verification record is required before finalizing a non-D0 workflow (run workflow verify first)."
                )
            ver_status = str(ver.get("status", "")).strip().lower()
            if ver_status not in ("pass", "partial"):
                raise ProtocolError(
                    f"Cannot finalize non-D0 workflow with verification status={ver_status!r} "
                    "(must be 'pass' or 'partial', or explicitly pass require_verification=False)."
                )
            expected_rev = int(doc.get("decision_revision", 0))
            expected_hash = _compute_decision_hash(doc)
            if (
                ver.get("verified_decision_revision") != expected_rev
                or ver.get("decision_hash") != expected_hash
            ):
                raise ProtocolError(
                    "Verification record is stale or unbound to the current decision revision; "
                    "re-run workflow verify before finalizing."
                )
        reason = summary.strip() or "workflow finalized"
        new_state = sm.transition(STATE_SYNTHESIS, reason)
        doc["state"] = new_state
        doc["history"] = sm.history
        doc["synthesis"] = {
            "summary": summary,
            "preserved_dissent": list(preserved_dissent or []),
            "finalized_at": utc_now_iso(),
        }
        ver_ref = (doc.get("verification") or {}).get("evidence_ref")
        ledger.record_transition(task_id, prev_state, new_state, reason, evidence_ref=ver_ref)
        _save_workflow_doc(ledger, task_id, doc)
    return _wrap_workflow_response(
        doc,
        {"from_state": prev_state, "to_state": new_state, "finalized": True},
    )


def workflow_resume(ledger: Any, task_id: str) -> Dict[str, Any]:
    """Resume full workflow context from SQLite checkpoint."""
    out = workflow_next(ledger, task_id)
    out["resume_safe"] = True
    return out
