"""Shared data models and constants for the local routing engine."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

AGENT_ROLES = (
    "orchestrator",
    "executor",
    "researcher",
    "reviewer",
    "critic",
    "verifier",
)

TASK_CLASSES = (
    "simple_qa",
    "simple_edit",
    "standard_bugfix",
    "complex_bugfix",
    "refactor_large",
    "arch_decision",
    "research",
    "high_impact_decision",
    "parallel_modules",
    "conflict_resolution",
)

RISK_LEVELS = ("low", "medium", "high")
EXECUTION_MODES = ("auto", "economy", "balanced", "quality", "speed")
SYSTEM_MODES = ("observe", "assist", "adaptive")
BUDGET_MODES = ("strict", "controlled", "observe")
EXECUTION_PATHS = ("L0", "L1", "L2", "L3", "L4", "blocked")
DELIBERATION_LEVELS = ("D0", "D1", "D2", "D3")
AUTONOMY_LEVELS = ("A0", "A1", "A2", "A3", "A4")
AUTONOMY_MODES = ("conservative", "balanced", "autonomous")
DECISION_TYPES = (
    "factual_check",
    "technical_choice",
    "architecture_tradeoff",
    "requirement_ambiguity",
    "business_rule",
    "authorization",
    "destructive_action",
)
DECISION_SOURCES = (
    "tool_verification",
    "main_agent",
    "independent_review",
    "multi_model_deliberation",
    "human_confirmation",
)
EXPERIMENT_GROUPS = ("A", "B", "C", "D", "E", "F")
SIDE_EFFECT_LEVELS = ("read_only", "reversible_write", "external_write", "destructive")
OUTCOME_STATUSES = ("pass", "partial", "fail", "unverified")
VERIFICATION_TYPES = ("deterministic", "human", "model_only", "none")
CONTRIBUTION_TYPES = (
    "initial_correct",
    "initial_flawed",
    "caught_defect",
    "fixed_defect",
    "valid_arbitration",
    "sycophantic_flip",
    "negative_flip",
    "unknown",
)
DISAGREEMENT_TYPES = (
    "none",
    "fake_disagreement",
    "factual",
    "assumption",
    "analytical",
    "design_tradeoff",
    "value_tradeoff",
    "goal_or_risk_preference",
)
EVIDENCE_PRIORITIES = ("P0", "P1", "P2", "P3", "P4", "P5", "P6")
EVIDENCE_PRIORITY_RANK: Dict[str, int] = {
    "P0": 0,
    "P1": 1,
    "P2": 2,
    "P3": 3,
    "P4": 4,
    "P5": 5,
    "P6": 6,
}
COMPLIANCE_LAYERS = ("structural", "citation", "semantic")
POLICY_STATUSES = ("draft", "validated", "shadow", "active", "superseded", "rolled_back", "rejected")
INVENTORY_STATUSES = ("available", "configured_unverified", "unavailable", "unknown")

SAMPLE_KINDS = ("real", "test", "benchmark", "rehearsal", "unknown")
SYNTHETIC_SAMPLE_KINDS = ("test", "benchmark", "rehearsal")
SAMPLE_PROVENANCES = (
    "car_sample_record",
    "zed_telemetry",
    "legacy_experience",
    "manual_import",
    "unknown",
)
CREDIBILITY_TIERS = (
    "verified_host_telemetry",
    "verified_task_record",
    "unverified_task_record",
    "synthetic_excluded",
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with microsecond precision."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class TaskSpec:
    task_id: str
    task_class: str
    summary: str = ""
    risk_level: str = "low"
    reversible: bool = True
    mode: str = "auto"
    material_uncertainty: bool = False
    deterministic_check_sufficient: bool = False
    existing_disagreement: bool = False
    user_requested_deliberation: bool = False
    independent_subtasks: int = 1
    # Tri-state: True = caller explicitly confirmed no overlapping write scope,
    # False = caller declared overlap, None = undeclared (safe default; parallel
    # write execution and proactive expansion require an explicit True).
    non_overlapping_writes: Optional[bool] = None
    side_effect_level: str = "read_only"
    budget_mode: str = "controlled"
    task_budget_usd: Optional[float] = None
    max_calls: Optional[int] = None
    max_input_tokens_per_call: Optional[int] = None
    max_output_tokens_per_call: Optional[int] = None
    max_reasoning_tokens_per_call: Optional[int] = None
    requires_external_research: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class EvidenceItem:
    evidence_id: str
    priority: str
    claim: str
    source: str
    origin_id: str
    stance: str = "neutral"  # support | refute | neutral
    participant_id: str = "unknown"
    verified: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RoutingDecision:
    task_id: str
    execution_path: str
    deliberation_level: str
    roles: List[str]
    selected_models: List[str]
    candidate_models: List[str]
    excluded_models: Dict[str, str]
    selection_probabilities: Dict[str, float]
    is_exploration: bool
    policy_version: str
    system_mode: str
    reason: str
    advisory_only: bool = True
    fast_path: bool = False
    requires_authorization: bool = False
    execution_allowed: bool = True
    proposed_models: List[str] = field(default_factory=list)
    budget_plan: Dict[str, Any] = field(default_factory=dict)
    voi_assessment: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    decision_snapshot: Dict[str, Any] = field(default_factory=dict)
    # Proactive parallel phase plan (empty on Fast Path, where no planning is performed).
    phase_plan: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class BudgetSnapshot:
    task_id: str
    budget_mode: str
    task_budget_usd: Optional[float]
    settled_cost_usd: float
    reserved_cost_usd: float
    unknown_cost_calls: int
    calls_used: int
    max_calls: int
    pricing_version: str
    host_enforcement: str = "advisory_for_native_zed_calls"
    estimated_cost_usd: float = 0.0
    estimated_cost_calls: int = 0

    @property
    def actual_settled_cost_usd(self) -> float:
        from .statistics import units_to_usd, usd_to_units

        actual_units = max(0, usd_to_units(self.settled_cost_usd) - usd_to_units(self.estimated_cost_usd))
        return units_to_usd(actual_units)

    @property
    def committed_cost_usd(self) -> float:
        from .statistics import units_to_usd, usd_to_units

        return units_to_usd(usd_to_units(self.settled_cost_usd) + usd_to_units(self.reserved_cost_usd))

    @property
    def remaining_budget_usd(self) -> Optional[float]:
        if self.task_budget_usd is None:
            return None
        from .statistics import units_to_usd, usd_to_units

        rem_units = usd_to_units(self.task_budget_usd) - (
            usd_to_units(self.settled_cost_usd) + usd_to_units(self.reserved_cost_usd)
        )
        return units_to_usd(rem_units)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["actual_settled_cost_usd"] = self.actual_settled_cost_usd
        data["committed_cost_usd"] = self.committed_cost_usd
        data["remaining_budget_usd"] = self.remaining_budget_usd
        return data
