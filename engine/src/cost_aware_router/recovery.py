"""Failure classification, idempotency keys, checkpoints, and recovery audits."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ledger import Ledger
from .policy import PolicyError, load_active_or_fallback, load_policy_file, validate_policy

# Model-side failures: the chosen model produced a wrong/invalid/unusable result.
# These are the only kinds that may legitimately count against a model's reliability.
MODEL_FAILURE_ERRORS = {
    "context_overflow",
    "empty_output",
    "invalid_output",
    "quality_failure",
    "provider_error",
    "model_error",
}

# Tool/environment-side failures: infrastructure, schema, authorization, or local
# tooling broke. Escalating to a larger model can never fix these.
TOOL_ENV_FAILURE_ERRORS = {
    "tool_failure",
    "schema_error",
    "missing_dependency",
    "permission_denied",
    "storage_unavailable",
    "network_timeout",
    "rate_limit",
}

# Backwards-compatible alias: the old name only ever described non-model errors.
NON_MODEL_ERRORS = TOOL_ENV_FAILURE_ERRORS

UNCERTAIN_BILLING_ERRORS = {"network_timeout", "connection_reset", "unknown_response"}


def classify_error_source(error_kind: Optional[str]) -> str:
    """Attribute a failure to the side that caused it.

    Returns one of ``'model'`` | ``'tool_env'`` | ``'billing_uncertain'`` | ``'unclassified'``.

    Billing-uncertain kinds are checked first: a network timeout may have been billed
    upstream, so it must be reconciled before being treated as a plain environment error.
    """
    if not isinstance(error_kind, str) or not error_kind:
        return "unclassified"
    kind = error_kind.strip()
    if kind in UNCERTAIN_BILLING_ERRORS:
        return "billing_uncertain"
    if kind in MODEL_FAILURE_ERRORS:
        return "model"
    if kind in TOOL_ENV_FAILURE_ERRORS:
        return "tool_env"
    return "unclassified"


def make_idempotency_key(
    task_id: str,
    role: str,
    phase: str,
    round_index: int,
    model_id: str,
    attempt: int = 0,
) -> str:
    """Create a deterministic key preventing accidental duplicate paid call logs/retries.

    Keeps the legacy hash format for `attempt == 0` so pre-existing ledger entries
    remain deduplicable, while isolating explicit retry attempts (`attempt > 0`).
    """
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        raise ValueError("attempt must be a non-negative integer")
    raw = f"{task_id}|{role}|{phase}|{round_index}|{model_id}"
    if attempt > 0:
        raw = f"{raw}|attempt={attempt}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"idk_{digest}"


def classify_failure_action(
    error_kind: str,
    budget_mode: str = "controlled",
    is_external_write: bool = False,
) -> Dict[str, Any]:
    """Recommend safe local recovery without blindly retrying or upgrading models."""
    failure_source = classify_error_source(error_kind)
    if error_kind in UNCERTAIN_BILLING_ERRORS:
        return {
            "error_kind": error_kind,
            "failure_source": failure_source,
            "escalate_model": False,
            "auto_retry_allowed": False,
            "reservation_action": "hold_reservation_pending_reconciliation",
            "action": (
                "Check whether the upstream call or external write already completed before retrying; "
                "do NOT release reserved budget or switch to a larger model."
            ),
        }

    if error_kind == "storage_unavailable":
        return {
            "error_kind": error_kind,
            "failure_source": failure_source,
            "escalate_model": False,
            "auto_retry_allowed": False,
            "reservation_action": "hold_reservation_pending_reconciliation",
            "action": (
                "Stop new controlled/strict paid calls until the local ledger is writable again."
                if budget_mode in ("strict", "controlled")
                else "Log warning; continue only in observe mode if authorized."
            ),
        }

    if error_kind == "tool_failure":
        # A tool call failed (bad arguments, wrong tool, upstream tool error). The model
        # choice is not the cause, so never escalate; retry only if the operation is
        # idempotent, otherwise the external side effect may already have happened.
        return {
            "error_kind": error_kind,
            "failure_source": failure_source,
            "escalate_model": False,
            "auto_retry_allowed": not is_external_write,
            "reservation_action": "release_full_reservation" if not is_external_write else "hold_reservation_pending_reconciliation",
            "action": (
                "Fix the tool invocation, parameters, or tool environment directly; "
                "retry only if the operation is idempotent, otherwise verify the external "
                "side effect first. Upgrading models does not solve tool failures."
                if is_external_write
                else "Fix the tool invocation, parameters, or tool environment directly; "
                "an idempotent call may be retried as-is. Upgrading models does not solve tool failures."
            ),
        }

    if error_kind in ("permission_denied", "missing_dependency", "schema_error"):
        return {
            "error_kind": error_kind,
            "failure_source": failure_source,
            "escalate_model": False,
            "auto_retry_allowed": False,
            "reservation_action": "release_full_reservation" if not is_external_write else "hold_reservation_pending_reconciliation",
            "action": (
                "Fix the environment, schema, or authorization boundary directly — "
                "upgrading models does not solve non-model errors."
            ),
        }

    if error_kind == "rate_limit":
        return {
            "error_kind": error_kind,
            "failure_source": failure_source,
            "escalate_model": False,
            "auto_retry_allowed": True,
            "reservation_action": "release_full_reservation",
            "action": "Back off once or select another authorized model family within budget.",
        }

    if error_kind == "protocol_violation":
        return {
            "error_kind": error_kind,
            "failure_source": failure_source,
            "escalate_model": False,
            "auto_retry_allowed": True,
            "reservation_action": "keep_settled_cost",
            "action": "Retry at most once with the explicit missing-field error; otherwise exclude and mark violation.",
        }

    if error_kind == "all_models_unavailable":
        return {
            "error_kind": error_kind,
            "failure_source": failure_source,
            "escalate_model": False,
            "auto_retry_allowed": False,
            "reservation_action": "hold_reservation_pending_reconciliation",
            "action": "Return honest failure; never fabricate a deliberation verdict.",
        }

    return {
        "error_kind": error_kind,
        "failure_source": failure_source,
        "escalate_model": False,
        "auto_retry_allowed": False,
        "reservation_action": "hold_reservation_pending_reconciliation",
        "action": "Diagnose root cause before retrying or changing models.",
    }


def inspect_recovery_state(
    ledger: Ledger,
    active_policy_path: Optional[Path] = None,
    snapshots_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Audit ledger integrity, unfinished tasks, held reservations, and policy health."""
    # A savepoint pins one SQLite snapshot without ending a caller's transaction.
    ledger._conn.execute("SAVEPOINT recovery_audit")
    try:
        return _inspect_snapshot(ledger, active_policy_path, snapshots_dir)
    finally:
        ledger._conn.execute("RELEASE recovery_audit")


_EXPERIMENT_ACTIONS = {
    "cost_unreconciled": "Verify upstream charges and use experiment reconcile before retrying.",
    "cost_overrun": "Review actual charges and budget limits before resuming.",
    "running": "May still be active; verify worker and upstream status before intervening.",
    "cost_unknown": "Provide a reliable cost estimate before execution.",
    "budget_blocked": "Review available budget before resuming; reservation was denied.",
}

# `reservation_class` values reported in reservation_actions. Only `orphaned_unlinked`
# has no call_id at all and can be suggested for $0 release; dangling/terminal calls
# require reconciling against upstream billing or the recorded call row.
ORPHANED_RESERVATION_CLASS = "orphaned_unlinked"
_ORPHANED_RESERVATION_CLASSES = (
    ORPHANED_RESERVATION_CLASS,
    "orphaned_missing_call",
    "orphaned_terminal_call",
)
_IN_PROGRESS_RESERVATION_CLASSES = ("in_progress_linked", "held_pending")


def _classify_held_reservation(row: Dict[str, Any]) -> str:
    """Triage a held reservation as orphaned vs in-progress.

    An explicit ``reservation_class`` on the row wins when present; otherwise fall back to
    whether the reservation is linked to a call (``call_id``) and its status. A reservation
    with no ``call_id`` was never attached to a paid call and is therefore orphaned.
    """
    explicit = row.get("reservation_class")
    if isinstance(explicit, str) and explicit:
        explicit = explicit.strip()
        if explicit in ("orphaned", ORPHANED_RESERVATION_CLASS):
            return ORPHANED_RESERVATION_CLASS
        if explicit in ("orphaned_missing_call", "orphaned_terminal_call"):
            return explicit
        if explicit in ("in_progress", "in_progress_linked"):
            return "in_progress_linked"
        if explicit == "held_pending":
            return "held_pending"
    if not row.get("call_id"):
        return ORPHANED_RESERVATION_CLASS
    if row.get("status") == "in_flight":
        return "in_progress_linked"
    return "held_pending"


def _build_reservation_actions(held: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int, int]:
    """Return (reservation_actions, orphaned_count, in_progress_count) for held reservations.

    Never includes payload or result data; only identifiers, status, and a suggested fix.
    """
    actions: List[Dict[str, Any]] = []
    orphaned_count = 0
    in_progress_count = 0
    for row in held:
        reservation_class = _classify_held_reservation(row)
        reservation_id = row.get("reservation_id")
        task_id = row.get("task_id")
        call_id = row.get("call_id")
        if reservation_class == ORPHANED_RESERVATION_CLASS:
            orphaned_count += 1
            suggested_action = "release_orphaned_reservation"
            suggested_command = (
                f"car budget resolve --reservation-id {reservation_id} --status rejected_before_send"
            )
            hint = f"Task {task_id!r} has no linked call; release the reservation."
            if call_id:
                hint = f"Task {task_id!r} / call {call_id!r} is flagged orphaned; release the reservation."
        elif reservation_class == "orphaned_missing_call":
            orphaned_count += 1
            suggested_action = "verify_upstream_then_release_or_settle"
            suggested_command = None
            hint = (
                f"Task {task_id!r} / call {call_id!r} has no matching row in calls; verify whether "
                "the call was sent or billed upstream before releasing or settling."
            )
        elif reservation_class == "orphaned_terminal_call":
            orphaned_count += 1
            suggested_action = "reconcile_with_terminal_call"
            suggested_command = None
            hint = (
                f"Task {task_id!r} / call {call_id!r} is already in terminal state "
                f"{row.get('call_state')!r}; settle or reconcile the reservation against the recorded call."
            )
        else:
            in_progress_count += 1
            suggested_action = "verify_upstream_then_settle_or_hold"
            suggested_command = None
            hint = (
                f"Task {task_id!r} / call {call_id!r} may have been billed upstream; verify the upstream "
                "bill and call status before resolving it as settled or held."
            )
        actions.append({
            "reservation_id": reservation_id,
            "task_id": task_id,
            "call_id": call_id,
            "status": row.get("status"),
            "reservation_class": reservation_class,
            "suggested_action": suggested_action,
            "suggested_command": suggested_command,
            "hint": hint,
        })
    return actions, orphaned_count, in_progress_count


def _inspect_snapshot(
    ledger: Ledger, active_policy_path: Optional[Path], snapshots_dir: Optional[Path]
) -> Dict[str, Any]:
    ok, integrity = ledger.health_check()
    schema_info = ledger.inspect_schema_compatibility()
    incomplete = ledger.list_incomplete_tasks()
    held = ledger.list_held_reservations()
    pending_samples = ledger.list_pending_samples()
    stale_pending = [item for item in pending_samples if item.get("stale")]
    tel_summary = ledger.summarize_telemetry_status()
    unmatched_tel_threads = int(tel_summary.get("unmatched_threads_count", 0))
    unclosed_autonomy = ledger.list_unclosed_autonomy_decisions()
    unclosed_autonomy_count = int(unclosed_autonomy.get("count", 0))
    missing_snapshot_count = ledger.count_real_tasks_missing_snapshot()

    recommendations: List[str] = []
    if not ok:
        recommendations.append("SQLite integrity check failed; pause new paid calls and restore backup.")
    if not schema_info["schema_compatible"]:
        for issue in schema_info["issues"]:
            recommendations.append(issue)

    authoritative_policy_status = "not_checked"
    active_copy_status = "not_checked"
    policy_consistency = "not_checked"
    policy_status = "not_checked"
    policy_version: Optional[str] = None
    authoritative_policy_error: Optional[str] = None

    auth: Optional[Dict[str, Any]] = None
    try:
        auth = ledger.get_authoritative_policy()
    except Exception as exc:
        authoritative_policy_status = "corrupted"
        authoritative_policy_error = f"Failed to read authoritative policy from SQLite ledger: {exc}"
    else:
        if not auth:
            authoritative_policy_status = "missing"
        else:
            auth_ver = auth.get("version")
            auth_pol = auth.get("policy")
            auth_err = auth.get("error")
            if auth_err:
                authoritative_policy_status = "corrupted"
                authoritative_policy_error = str(auth_err)
                policy_version = str(auth_ver) if auth_ver is not None else None
            elif auth_pol is None:
                authoritative_policy_status = "missing"
            else:
                val_errors = validate_policy(auth_pol)
                if val_errors:
                    authoritative_policy_status = "corrupted"
                    authoritative_policy_error = (
                        "Authoritative SQLite policy failed validation: " + "; ".join(val_errors)
                    )
                    policy_version = str(auth_ver) if auth_ver is not None else None
                else:
                    authoritative_policy_status = "healthy"
                    policy_version = str(auth_pol.get("version") or auth_ver)

    if authoritative_policy_error:
        recommendations.append(
            f"Authoritative SQLite policy error: {authoritative_policy_error}"
        )

    if active_policy_path is not None and snapshots_dir is not None:
        file_policy: Optional[Dict[str, Any]] = None
        if not active_policy_path.exists():
            active_copy_status = "missing"
        else:
            try:
                file_policy = load_policy_file(active_policy_path)
                active_copy_status = "healthy"
            except PolicyError as exc:
                active_copy_status = "corrupted"
                recommendations.append(f"Active policy copy '{active_policy_path.name}' corrupted: {exc}")

        if authoritative_policy_status == "healthy":
            auth_pol = auth["policy"]
            if active_copy_status == "healthy" and file_policy is not None:
                if file_policy == auth_pol and file_policy.get("version") == auth_pol.get("version"):
                    policy_consistency = "consistent"
                    policy_status = "healthy"
                else:
                    policy_consistency = "divergent"
                    policy_status = "inconsistent_copy"
                    recommendations.append(
                        f"Active policy copy (version={file_policy.get('version')!r}) diverges from "
                        f"SQLite authoritative policy (version={policy_version!r}); rebuild copy from SQLite."
                    )
            elif active_copy_status == "missing":
                policy_consistency = "copy_missing"
                policy_status = "fallback_used"
                recommendations.append(
                    f"Active policy copy missing; SQLite authoritative policy '{policy_version}' is intact."
                )
            else:
                policy_consistency = "copy_corrupted"
                policy_status = "fallback_used"
        elif authoritative_policy_status == "corrupted":
            policy_consistency = "authoritative_corrupted"
            policy_status = "authoritative_corrupted"
            recommendations.append(
                "Repair or restore the authoritative policy record in SQLite before running normal commands."
            )
        else:
            # No authoritative SQLite policy recorded yet; inspect file/snapshot fallback.
            fallback_pol, warning = load_active_or_fallback(active_policy_path, snapshots_dir)
            policy_version = fallback_pol.get("version")
            policy_consistency = "uninitialized_ledger"
            policy_status = "fallback_used" if warning else "healthy"
            if warning:
                recommendations.append(warning)
    else:
        if authoritative_policy_status == "corrupted":
            policy_status = "authoritative_corrupted"
            policy_consistency = "authoritative_corrupted"
        elif authoritative_policy_status == "healthy":
            policy_status = "healthy"

    if held:
        recommendations.append(
            f"{len(held)} budget reservation(s) remain in-flight or pending reconciliation; confirm settlement before releasing."
        )
    reservation_actions, orphaned_count, in_progress_count = _build_reservation_actions(held)
    if orphaned_count:
        recommendations.append(
            f"{orphaned_count} orphaned reservation(s) are not linked to any call; release unlinked ones with "
            "'car budget resolve --reservation-id <id> --status rejected_before_send'."
        )
    if in_progress_count:
        recommendations.append(
            f"{in_progress_count} in-progress reservation(s) are linked to a call; verify the upstream "
            "bill and call status before resolving them as settled or held."
        )
    if incomplete:
        recommendations.append(
            f"{len(incomplete)} task(s) are open or pending_verification; verify outcome before closing or counting toward stats."
        )
    if stale_pending:
        recommendations.append(
            f"{len(stale_pending)} stale pending sample checkpoint(s) found; run 'car sample pending' and finalize or reconcile them."
        )
    elif pending_samples:
        recommendations.append(
            f"{len(pending_samples)} active pending sample checkpoint(s) awaiting final 'car sample record'."
        )
    if unmatched_tel_threads > 0:
        recommendations.append(
            f"{unmatched_tel_threads} imported host telemetry thread(s) have no linked CAR task; run 'car telemetry reconcile' to audit coverage."
        )
    if unclosed_autonomy_count > 0:
        recommendations.append(
            f"{unclosed_autonomy_count} autonomy decision(s) remain unverified; close them with "
            "'car autonomy record --input ...' using the same decision_id."
        )
    if missing_snapshot_count > 0:
        recommendations.append(
            f"{missing_snapshot_count} real task(s) lack a persisted decision_snapshot; run 'car route --record' "
            "before dispatching multi-agent batches."
        )

    # A run's aggregate status can mask other item states. Never include payloads or results.
    placeholders = ', '.join('?' for _ in _EXPERIMENT_ACTIONS)
    items = [dict(row) for row in ledger._conn.execute(
        f"SELECT run_id, case_id, experiment_group, status FROM experiment_items "
        f"WHERE status IN ({placeholders}) ORDER BY run_id, case_id, experiment_group",
        tuple(_EXPERIMENT_ACTIONS),
    )]
    statuses = {item["status"] for item in items}
    for status, action in _EXPERIMENT_ACTIONS.items():
        if status in statuses:
            recommendations.append(f"Experiment {status}: {action}")
    mismatches = [
        run_id for (run_id,) in ledger._conn.execute("SELECT run_id FROM experiment_runs ORDER BY run_id")
        if not ledger.experiment_balance_matches(run_id)
    ]
    if mismatches:
        recommendations.append("Experiment balance mismatch: audit run totals against item charges and reservations.")

    recovery_required = (
        (not ok)
        or (not schema_info["schema_compatible"])
        or authoritative_policy_status == "corrupted"
        or active_copy_status == "corrupted"
        or policy_consistency in ("divergent", "copy_corrupted", "authoritative_corrupted")
        or bool(held)
        or bool(statuses & {"cost_unreconciled", "cost_overrun"})
        or bool(mismatches)
        or bool(stale_pending)
    )

    return {
        "ledger_integrity_ok": ok,
        "ledger_integrity_detail": integrity,
        "schema_compatible": schema_info["schema_compatible"],
        "schema_status": schema_info["schema_status"],
        "schema_issues": schema_info["issues"],
        "migrations_available": schema_info["migrations_available"],
        "policy_status": policy_status,
        "authoritative_policy_status": authoritative_policy_status,
        "authoritative_policy_error": authoritative_policy_error,
        "active_copy_status": active_copy_status,
        "policy_consistency": policy_consistency,
        "recovery_required": recovery_required,
        "active_policy_version": policy_version,
        "incomplete_task_count": len(incomplete),
        "incomplete_tasks": incomplete,
        "pending_sample_count": len(pending_samples),
        "stale_pending_sample_count": len(stale_pending),
        "pending_samples": pending_samples,
        "unmatched_telemetry_threads_count": unmatched_tel_threads,
        "unclosed_autonomy_decisions_count": unclosed_autonomy_count,
        "unclosed_autonomy_decisions": unclosed_autonomy.get("items", []),
        "real_tasks_missing_snapshot_count": missing_snapshot_count,
        "held_reservation_count": len(held),
        "held_reservations": held,
        "orphaned_count": orphaned_count,
        "in_progress_count": in_progress_count,
        "reservation_actions": reservation_actions,
        "experiment_attention_items": items,
        "experiment_balance_mismatch_run_ids": mismatches,
        "recommendations": recommendations,
    }
