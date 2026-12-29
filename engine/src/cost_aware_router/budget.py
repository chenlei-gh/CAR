"""Budget planning, reservation, settlement, and honest-boundary checks.

Core invariant (avoiding double counting):
    settled_cost_usd + reserved_cost_usd + new_request_upper_bound <= task_budget_usd

Important boundary:
    Inside Zed's native Agent panel, this engine cannot intercept host-level model
    requests. Budget decisions returned here are strictly enforced inside the local
    ledger/planner and advisory for native Zed calls.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Dict, Optional

from .models import BUDGET_MODES, BudgetSnapshot
from .statistics import units_to_usd, usd_to_units


class BudgetError(ValueError):
    """Raised when a budget reservation or reconciliation violates budget invariants."""


@dataclass
class BudgetDecision:
    allowed: bool
    reason: str
    budget_mode: str
    estimated_upper_bound_usd: Optional[float]
    cost_source: str  # pricing_table | unknown
    projected_total_usd: Optional[float]
    host_enforcement: str = "advisory_for_native_zed_calls"
    requires_reconciliation: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def estimate_call_upper_bound(
    pricing: Dict[str, Any],
    model_id: str,
    max_input_tokens: Optional[int],
    max_output_tokens: Optional[int],
    include_reasoning_tokens: Optional[int] = None,
) -> Optional[float]:
    """Compute a conservative upper bound in USD if pricing and token bounds exist.

    Returns None whenever pricing or token upper bounds are missing/invalid so callers
    never invent fake dollar costs.
    """
    if not isinstance(pricing, dict):
        return None
    models = pricing.get("models") or {}
    entry = models.get(model_id)
    if not isinstance(entry, dict):
        return None
    if max_input_tokens is None or max_output_tokens is None:
        return None
    if isinstance(max_input_tokens, bool) or isinstance(max_output_tokens, bool):
        return None
    if max_input_tokens < 0 or max_output_tokens < 0:
        return None

    in_rate = entry.get("input_per_1m_usd")
    out_rate = entry.get("output_per_1m_usd")
    if not _is_non_negative_number(in_rate) or not _is_non_negative_number(out_rate):
        return None

    reasoning_rate = entry.get("reasoning_per_1m_usd", out_rate)
    if not _is_non_negative_number(reasoning_rate):
        return None

    reasoning_tokens = include_reasoning_tokens or 0
    if isinstance(reasoning_tokens, bool) or reasoning_tokens < 0:
        return None

    # Optional cache write premium if caller configures worst-case write rate
    cache_write_rate = entry.get("cache_write_per_1m_usd")
    effective_in_rate = max(in_rate, cache_write_rate) if _is_non_negative_number(cache_write_rate) else in_rate

    total = (
        (max_input_tokens * effective_in_rate)
        + (max_output_tokens * out_rate)
        + (reasoning_tokens * reasoning_rate)
    ) / 1_000_000.0
    return round(total, 8)


def evaluate_call_budget(
    snapshot: BudgetSnapshot,
    pricing: Dict[str, Any],
    model_id: str,
    max_input_tokens: Optional[int] = None,
    max_output_tokens: Optional[int] = None,
    include_reasoning_tokens: Optional[int] = None,
) -> BudgetDecision:
    """Check whether a new call is allowed under the task budget invariant."""
    mode = snapshot.budget_mode
    if mode not in BUDGET_MODES:
        return BudgetDecision(
            allowed=False,
            reason=f"Invalid budget mode: {mode}",
            budget_mode=mode,
            estimated_upper_bound_usd=None,
            cost_source="unknown",
            projected_total_usd=None,
        )

    upper = estimate_call_upper_bound(
        pricing=pricing,
        model_id=model_id,
        max_input_tokens=max_input_tokens,
        max_output_tokens=max_output_tokens,
        include_reasoning_tokens=include_reasoning_tokens,
    )
    cost_source = "pricing_table" if upper is not None else "unknown"

    if mode == "observe":
        projected = round(snapshot.committed_cost_usd + upper, 8) if upper is not None else None
        return BudgetDecision(
            allowed=True,
            reason="observe mode: call recorded without blocking",
            budget_mode=mode,
            estimated_upper_bound_usd=upper,
            cost_source=cost_source,
            projected_total_usd=projected,
        )

    if snapshot.calls_used >= snapshot.max_calls:
        return BudgetDecision(
            allowed=False,
            reason=f"call cap reached ({snapshot.calls_used}/{snapshot.max_calls})",
            budget_mode=mode,
            estimated_upper_bound_usd=upper,
            cost_source=cost_source,
            projected_total_usd=None,
        )

    if mode == "strict":
        if snapshot.task_budget_usd is None:
            return BudgetDecision(
                allowed=False,
                reason="strict mode requires an explicit task_budget_usd",
                budget_mode=mode,
                estimated_upper_bound_usd=upper,
                cost_source=cost_source,
                projected_total_usd=None,
            )
        if snapshot.unknown_cost_calls > 0:
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"strict mode blocked: {snapshot.unknown_cost_calls} prior call(s) "
                    "have unknown or unreconciled cost"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=upper,
                cost_source=cost_source,
                projected_total_usd=None,
                requires_reconciliation=True,
            )
        if upper is None:
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"strict mode blocked: no verifiable cost upper bound for model '{model_id}' "
                    "(refusing silent downgrade to call/token limit)"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=None,
                cost_source="unknown",
                projected_total_usd=None,
            )
        projected_units = (
            usd_to_units(snapshot.settled_cost_usd)
            + usd_to_units(snapshot.reserved_cost_usd)
            + usd_to_units(upper)
        )
        projected = units_to_usd(projected_units)
        if projected_units > usd_to_units(snapshot.task_budget_usd):
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"strict budget exceeded: settled({snapshot.settled_cost_usd}) + "
                    f"reserved({snapshot.reserved_cost_usd}) + upper({upper}) = "
                    f"{projected} > budget({snapshot.task_budget_usd})"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=upper,
                cost_source="pricing_table",
                projected_total_usd=projected,
            )
        return BudgetDecision(
            allowed=True,
            reason="strict budget check passed with verified upper bound",
            budget_mode=mode,
            estimated_upper_bound_usd=upper,
            cost_source="pricing_table",
            projected_total_usd=projected,
        )

    # controlled mode
    if upper is not None and snapshot.task_budget_usd is not None:
        projected_units = (
            usd_to_units(snapshot.settled_cost_usd)
            + usd_to_units(snapshot.reserved_cost_usd)
            + usd_to_units(upper)
        )
        projected = units_to_usd(projected_units)
        if projected_units > usd_to_units(snapshot.task_budget_usd):
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"controlled budget exceeded: settled({snapshot.settled_cost_usd}) + "
                    f"reserved({snapshot.reserved_cost_usd}) + upper({upper}) = "
                    f"{projected} > budget({snapshot.task_budget_usd})"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=upper,
                cost_source="pricing_table",
                projected_total_usd=projected,
            )
        return BudgetDecision(
            allowed=True,
            reason="controlled budget check passed",
            budget_mode=mode,
            estimated_upper_bound_usd=upper,
            cost_source="pricing_table",
            projected_total_usd=projected,
        )

    return BudgetDecision(
        allowed=True,
        reason=(
            f"controlled mode allowed under call cap ({snapshot.calls_used}/{snapshot.max_calls}); "
            "cost upper bound unavailable (marked unknown)"
        ),
        budget_mode=mode,
        estimated_upper_bound_usd=upper,
        cost_source=cost_source,
        projected_total_usd=None,
    )


def validate_reservation_request(
    snapshot: BudgetSnapshot,
    reserved_usd: float,
    active_unlinked_reservations: int = 0,
    pricing: Optional[Dict[str, Any]] = None,
    model_id: Optional[str] = None,
    max_input_tokens: Optional[int] = None,
    max_output_tokens: Optional[int] = None,
    include_reasoning_tokens: Optional[int] = None,
) -> BudgetDecision:
    """Validate a concrete budget reservation against the task budget invariant.

    When pricing and model/token bounds are provided, also validates that
    ``reserved_usd`` is not lower than the computed pricing upper bound (preventing
    under-reservation bypasses in strict/controlled modes).
    """
    if not _is_non_negative_number(reserved_usd):
        return BudgetDecision(
            allowed=False,
            reason=f"reserved_usd must be a finite non-negative number (got {reserved_usd!r})",
            budget_mode=snapshot.budget_mode,
            estimated_upper_bound_usd=None,
            cost_source="unknown",
            projected_total_usd=None,
        )

    mode = snapshot.budget_mode
    if mode not in BUDGET_MODES:
        return BudgetDecision(
            allowed=False,
            reason=f"Invalid budget mode: {mode}",
            budget_mode=mode,
            estimated_upper_bound_usd=round(float(reserved_usd), 8),
            cost_source="unknown",
            projected_total_usd=None,
        )

    amount_units = usd_to_units(float(reserved_usd))
    amount = units_to_usd(amount_units)

    computed_upper: Optional[float] = None
    pricing_bound_requested = any(
        x is not None for x in (pricing, model_id, max_input_tokens, max_output_tokens, include_reasoning_tokens)
    )
    if pricing is not None and model_id is not None:
        computed_upper = estimate_call_upper_bound(
            pricing=pricing,
            model_id=model_id,
            max_input_tokens=max_input_tokens,
            max_output_tokens=max_output_tokens,
            include_reasoning_tokens=include_reasoning_tokens,
        )

    projected_units = (
        usd_to_units(snapshot.settled_cost_usd)
        + usd_to_units(snapshot.reserved_cost_usd)
        + amount_units
    )
    projected = units_to_usd(projected_units)

    if mode == "observe":
        return BudgetDecision(
            allowed=True,
            reason="observe mode: reservation recorded without blocking",
            budget_mode=mode,
            estimated_upper_bound_usd=amount,
            cost_source="pricing_table" if computed_upper is not None else "declared",
            projected_total_usd=projected,
        )

    if computed_upper is not None:
        if amount_units < usd_to_units(computed_upper):
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"under-reservation blocked: reserved_usd({amount}) < "
                    f"pricing upper bound({computed_upper}) for model '{model_id}'"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=computed_upper,
                cost_source="pricing_table",
                projected_total_usd=projected,
            )
    elif pricing_bound_requested and mode == "strict":
        return BudgetDecision(
            allowed=False,
            reason=(
                f"strict reservation blocked: unable to compute verifiable pricing upper bound "
                f"for model '{model_id}'"
            ),
            budget_mode=mode,
            estimated_upper_bound_usd=None,
            cost_source="unknown",
            projected_total_usd=projected,
        )

    effective_calls = snapshot.calls_used + max(0, int(active_unlinked_reservations))
    if effective_calls >= snapshot.max_calls:
        return BudgetDecision(
            allowed=False,
            reason=f"call cap reached ({effective_calls}/{snapshot.max_calls})",
            budget_mode=mode,
            estimated_upper_bound_usd=amount,
            cost_source="pricing_table",
            projected_total_usd=projected,
        )

    if mode == "strict":
        if snapshot.task_budget_usd is None or not _is_non_negative_number(snapshot.task_budget_usd):
            return BudgetDecision(
                allowed=False,
                reason="strict mode requires a finite non-negative task_budget_usd",
                budget_mode=mode,
                estimated_upper_bound_usd=amount,
                cost_source="pricing_table",
                projected_total_usd=None,
            )
        if snapshot.unknown_cost_calls > 0:
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"strict mode blocked: {snapshot.unknown_cost_calls} prior call(s) "
                    "have unknown or unreconciled cost"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=amount,
                cost_source="pricing_table",
                projected_total_usd=projected,
                requires_reconciliation=True,
            )
        if projected_units > usd_to_units(snapshot.task_budget_usd):
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"strict reservation exceeds budget: settled({snapshot.settled_cost_usd}) + "
                    f"reserved({snapshot.reserved_cost_usd}) + new({amount}) = "
                    f"{projected} > budget({snapshot.task_budget_usd})"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=amount,
                cost_source="pricing_table",
                projected_total_usd=projected,
            )
        return BudgetDecision(
            allowed=True,
            reason="strict reservation passed budget invariant",
            budget_mode=mode,
            estimated_upper_bound_usd=amount,
            cost_source="pricing_table",
            projected_total_usd=projected,
        )

    # controlled mode
    if snapshot.task_budget_usd is not None:
        if not _is_non_negative_number(snapshot.task_budget_usd):
            return BudgetDecision(
                allowed=False,
                reason=f"invalid task_budget_usd: {snapshot.task_budget_usd!r}",
                budget_mode=mode,
                estimated_upper_bound_usd=amount,
                cost_source="pricing_table",
                projected_total_usd=None,
            )
        if projected_units > usd_to_units(snapshot.task_budget_usd):
            return BudgetDecision(
                allowed=False,
                reason=(
                    f"controlled reservation exceeds budget: settled({snapshot.settled_cost_usd}) + "
                    f"reserved({snapshot.reserved_cost_usd}) + new({amount}) = "
                    f"{projected} > budget({snapshot.task_budget_usd})"
                ),
                budget_mode=mode,
                estimated_upper_bound_usd=amount,
                cost_source="pricing_table",
                projected_total_usd=projected,
            )
    return BudgetDecision(
        allowed=True,
        reason="controlled reservation passed budget invariant",
        budget_mode=mode,
        estimated_upper_bound_usd=amount,
        cost_source="pricing_table",
        projected_total_usd=projected,
    )


def reservation_action_on_status(status: str) -> str:
    """Decide what to do with a reserved budget entry when a call finishes or fails.

    Crucially, timeouts and unknown outcomes MUST hold the reservation until reconciled,
    because the upstream provider may still have billed the request.
    """
    if status == "settled":
        return "release_and_record_actual"
    if status in ("timeout", "unknown", "in_flight"):
        return "hold_reservation_pending_reconciliation"
    if status == "rejected_before_send":
        return "release_full_reservation"
    if status == "failed_unbilled_confirmed":
        return "release_full_reservation"
    return "hold_reservation_pending_reconciliation"


def compute_evolution_budget_allowance(
    production_cost_usd: float,
    ratio: float,
    hard_cap_usd: Optional[float] = None,
) -> float:
    """Bound evolution/experiment spend as a fraction of observed production spend."""
    if production_cost_usd <= 0 or ratio <= 0:
        return 0.0
    allowance = round(production_cost_usd * ratio, 6)
    if hard_cap_usd is not None:
        allowance = min(allowance, hard_cap_usd)
    return allowance


def _is_non_negative_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )
