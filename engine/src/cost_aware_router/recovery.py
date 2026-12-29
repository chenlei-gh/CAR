"""Failure classification, idempotency keys, checkpoints, and recovery audits."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

from .ledger import Ledger
from .policy import PolicyError, load_active_or_fallback, load_policy_file, validate_policy

NON_MODEL_ERRORS = {
    "network_timeout",
    "permission_denied",
    "missing_dependency",
    "schema_error",
    "rate_limit",
    "storage_unavailable",
}

UNCERTAIN_BILLING_ERRORS = {"network_timeout", "connection_reset", "unknown_response"}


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
    if error_kind in UNCERTAIN_BILLING_ERRORS:
        return {
            "error_kind": error_kind,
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
            "escalate_model": False,
            "auto_retry_allowed": False,
            "reservation_action": "hold_reservation_pending_reconciliation",
            "action": (
                "Stop new controlled/strict paid calls until the local ledger is writable again."
                if budget_mode in ("strict", "controlled")
                else "Log warning; continue only in observe mode if authorized."
            ),
        }

    if error_kind in ("permission_denied", "missing_dependency", "schema_error"):
        return {
            "error_kind": error_kind,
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
            "escalate_model": False,
            "auto_retry_allowed": True,
            "reservation_action": "release_full_reservation",
            "action": "Back off once or select another authorized model family within budget.",
        }

    if error_kind == "protocol_violation":
        return {
            "error_kind": error_kind,
            "escalate_model": False,
            "auto_retry_allowed": True,
            "reservation_action": "keep_settled_cost",
            "action": "Retry at most once with the explicit missing-field error; otherwise exclude and mark violation.",
        }

    if error_kind == "all_models_unavailable":
        return {
            "error_kind": error_kind,
            "escalate_model": False,
            "auto_retry_allowed": False,
            "reservation_action": "hold_reservation_pending_reconciliation",
            "action": "Return honest failure; never fabricate a deliberation verdict.",
        }

    return {
        "error_kind": error_kind,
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


def _inspect_snapshot(
    ledger: Ledger, active_policy_path: Optional[Path], snapshots_dir: Optional[Path]
) -> Dict[str, Any]:
    ok, integrity = ledger.health_check()
    schema_info = ledger.inspect_schema_compatibility()
    incomplete = ledger.list_incomplete_tasks()
    held = ledger.list_held_reservations()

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
    if incomplete:
        recommendations.append(
            f"{len(incomplete)} task(s) are open or pending_verification; verify outcome before closing or counting toward stats."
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
        "held_reservation_count": len(held),
        "held_reservations": held,
        "experiment_attention_items": items,
        "experiment_balance_mismatch_run_ids": mismatches,
        "recommendations": recommendations,
    }
