"""Batch 3: atomic policy persistence, COMMIT-window file rollback, failure-source
classification, held-reservation triage, and model-reliability isolation."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from cost_aware_router.budget import compute_evolution_budget_allowance  # noqa: F401  (import sanity)
from cost_aware_router.capabilities import build_capability_profiles
from cost_aware_router.evolution import (
    activate_policy,
    diagnose_ledger,
    gate_policy_promotion,
    propose_policy_candidate,
    rollback_policy,
    update_policy_pricing,
)
from cost_aware_router.ledger import Ledger
from cost_aware_router.policy import (
    PolicyError,
    load_default_policy,
    restore_policy_file_bytes,
    save_policy_file,
)
from cost_aware_router.recovery import (
    MODEL_FAILURE_ERRORS,
    NON_MODEL_ERRORS,
    TOOL_ENV_FAILURE_ERRORS,
    classify_error_source,
    classify_failure_action,
    inspect_recovery_state,
)


def _tmp_debris(directory: Path) -> List[str]:
    """Leftover unique temp files created by the atomic writer (never the target itself)."""
    if not directory.exists():
        return []
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


class _CommitFailingConn:
    """Proxy around a sqlite3 connection whose COMMIT always fails.

    ``Ledger.transaction()`` executes ``COMMIT;`` after the ``with`` body yields, so this
    reproduces the exact window the old in-``with`` compensation could never observe.
    """

    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        if sql.strip().upper().startswith("COMMIT"):
            raise sqlite3.OperationalError("simulated COMMIT failure")
        return self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _gated_candidate(ledger: Ledger, base: Dict[str, Any], version: str, tweak: Dict[str, Any]) -> Dict[str, Any]:
    cand = propose_policy_candidate(base, version, tweak, version, ledger=ledger)
    base_ho = {
        "trusted_verification_only": True,
        "verification_types_included": ["deterministic"],
        "verified_tasks": 40,
        "task_success_rate": 0.80,
        "negative_flip_rate": 0.05,
        "protocol_violation_rate": 0.0,
        "cost_per_successful_task_usd": 0.20,
    }
    cand_ho = dict(base_ho, task_success_rate=1.0, cost_per_successful_task_usd=0.14)
    ok, reasons = gate_policy_promotion(base, cand, base_ho, cand_ho, min_heldout_samples=10, ledger=ledger)
    assert ok, reasons
    return cand


class TestAtomicPolicyFiles(unittest.TestCase):
    def test_save_and_restore_are_atomic_and_leave_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "policies"
            target = target_dir / "active.json"
            base = load_default_policy()
            save_policy_file(base, target)
            original = target.read_bytes()
            self.assertEqual(json.loads(original.decode("utf-8"))["version"], base["version"])
            self.assertEqual(_tmp_debris(target_dir), [])

            # Overwrite with a different version, then restore the exact previous bytes.
            newer = json.loads(original.decode("utf-8"))
            newer["version"] = "v_next"
            newer["parent_version"] = base["version"]
            save_policy_file(newer, target)
            self.assertNotEqual(target.read_bytes(), original)
            self.assertEqual(_tmp_debris(target_dir), [])

            restore_policy_file_bytes(target, original)
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(_tmp_debris(target_dir), [])

    def test_restore_with_none_removes_file_and_is_missing_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "policies"
            target = target_dir / "active.json"
            save_policy_file(load_default_policy(), target)
            self.assertTrue(target.exists())

            restore_policy_file_bytes(target, None)
            self.assertFalse(target.exists())
            # A second call on a missing path must not raise.
            restore_policy_file_bytes(target, None)
            self.assertFalse(target.exists())
            self.assertEqual(_tmp_debris(target_dir), [])

    def test_save_policy_file_failure_cleans_temp_and_keeps_previous_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "policies"
            target = target_dir / "active.json"
            base = load_default_policy()
            save_policy_file(base, target)
            original = target.read_bytes()

            newer = json.loads(original.decode("utf-8"))
            newer["version"] = "v_fail"

            real_replace = os.replace

            def failing_replace(src: Any, dst: Any) -> None:
                raise OSError("simulated os.replace failure")

            with patch("cost_aware_router.policy.os.replace", side_effect=failing_replace):
                with self.assertRaises(OSError):
                    save_policy_file(newer, target)
            self.assertIs(real_replace, os.replace)
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(_tmp_debris(target_dir), [])

    def test_save_policy_file_rejects_invalid_policy_without_touching_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "policies"
            target = target_dir / "active.json"
            bad = load_default_policy()
            bad["frozen_guardrails"]["allow_auto_modify_budget_caps"] = True
            with self.assertRaises(PolicyError):
                save_policy_file(bad, target)
            self.assertFalse(target_dir.exists())


class TestCommitWindowRollback(unittest.TestCase):
    def _setup(self, root: Path) -> Dict[str, Any]:
        active = root / "policies" / "active.json"
        snaps = root / "snapshots"
        base = load_default_policy()
        save_policy_file(base, active)
        return {"active": active, "snaps": snaps, "base": base, "orig": active.read_bytes()}

    def test_activate_policy_rolls_back_files_when_sqlite_commit_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._setup(Path(tmp))
            active, snaps, base = ctx["active"], ctx["snaps"], ctx["base"]
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.save_policy_version(base["version"], None, "active", base, "base")
                _gated_candidate(ledger, base, "v2_commit", {"default_max_retries_per_subtask": 2})

                real_conn = ledger._conn
                ledger._conn = _CommitFailingConn(real_conn)  # type: ignore[assignment]
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        activate_policy(ledger, "v2_commit", active, snaps, cooldown_hours=0.0)
                finally:
                    ledger._conn = real_conn  # type: ignore[assignment]

                # Disk must agree with the rolled-back ledger: old active bytes, no new snapshot.
                self.assertEqual(active.read_bytes(), ctx["orig"])
                self.assertFalse((snaps / "policy_v2_commit.json").exists())
                self.assertEqual(_tmp_debris(snaps), [])
                self.assertEqual(_tmp_debris(active.parent), [])
                self.assertEqual(ledger.get_policy_version("v2_commit")["status"], "validated")
                self.assertIsNone(ledger.latest_audit_event("policy_activated"))
                self.assertEqual(ledger._tx_depth, 0)
                self.assertFalse(real_conn.in_transaction)

                # After restoration the same activation must succeed normally.
                activated = activate_policy(ledger, "v2_commit", active, snaps, cooldown_hours=0.0)
                self.assertEqual(activated["version"], "v2_commit")
                self.assertEqual(json.loads(active.read_text(encoding="utf-8"))["version"], "v2_commit")
                self.assertTrue((snaps / "policy_v2_commit.json").exists())

    def test_rollback_policy_rolls_back_files_when_sqlite_commit_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._setup(Path(tmp))
            active, snaps, base = ctx["active"], ctx["snaps"], ctx["base"]
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.save_policy_version(base["version"], None, "active", base, "base")
                _gated_candidate(ledger, base, "v2_rb", {"default_max_retries_per_subtask": 2})
                activate_policy(ledger, "v2_rb", active, snaps, cooldown_hours=0.0)
                v2_active = active.read_bytes()
                self.assertNotEqual(v2_active, ctx["orig"])

                real_conn = ledger._conn
                ledger._conn = _CommitFailingConn(real_conn)  # type: ignore[assignment]
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        rollback_policy(ledger, base["version"], "v2_rb", active, snaps, "commit boom")
                finally:
                    ledger._conn = real_conn  # type: ignore[assignment]

                self.assertEqual(active.read_bytes(), v2_active)
                self.assertFalse((snaps / f"policy_{base['version']}.json").exists())
                self.assertEqual(_tmp_debris(snaps), [])
                self.assertEqual(ledger.get_policy_version("v2_rb")["status"], "active")
                self.assertIsNone(ledger.latest_audit_event("policy_rolled_back"))

                restored = rollback_policy(ledger, base["version"], "v2_rb", active, snaps, "real rollback")
                self.assertEqual(restored["version"], base["version"])
                self.assertEqual(json.loads(active.read_text(encoding="utf-8"))["version"], base["version"])

    def test_operator_pricing_update_rolls_back_files_when_sqlite_commit_fails(self) -> None:
        pricing = {
            "version": "2026-12-30",
            "models": {"p/a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._setup(Path(tmp))
            active, snaps, base = ctx["active"], ctx["snaps"], ctx["base"]
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.save_policy_version(base["version"], None, "active", base, "base")

                real_conn = ledger._conn
                ledger._conn = _CommitFailingConn(real_conn)  # type: ignore[assignment]
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        update_policy_pricing(ledger, pricing, "v_price_commit", active, snaps, description="x")
                finally:
                    ledger._conn = real_conn  # type: ignore[assignment]

                self.assertEqual(active.read_bytes(), ctx["orig"])
                self.assertEqual(_tmp_debris(snaps), [])
                self.assertFalse((snaps / f"policy_{base['version']}.json").exists())
                self.assertFalse((snaps / "policy_v_price_commit.json").exists())
                self.assertEqual(ledger.get_authoritative_policy()["policy"]["version"], base["version"])
                self.assertIsNone(ledger.latest_audit_event("policy_pricing_updated"))

                # Success path still archives the parent snapshot and the new version.
                out = update_policy_pricing(ledger, pricing, "v_price_ok", active, snaps, description="x")
                self.assertEqual(out["version"], "v_price_ok")
                self.assertTrue((snaps / f"policy_{base['version']}.json").exists())
                self.assertTrue((snaps / "policy_v_price_ok.json").exists())
                self.assertEqual(_tmp_debris(snaps), [])


class TestFailureSourceClassification(unittest.TestCase):
    def test_constants_and_compat_alias(self) -> None:
        self.assertIs(NON_MODEL_ERRORS, TOOL_ENV_FAILURE_ERRORS)
        for kind in (
            "tool_failure", "schema_error", "missing_dependency", "permission_denied",
            "storage_unavailable", "network_timeout", "rate_limit",
        ):
            self.assertIn(kind, TOOL_ENV_FAILURE_ERRORS)
        self.assertFalse(MODEL_FAILURE_ERRORS & TOOL_ENV_FAILURE_ERRORS)

    def test_classify_error_source(self) -> None:
        self.assertEqual(classify_error_source("tool_failure"), "tool_env")
        self.assertEqual(classify_error_source("permission_denied"), "tool_env")
        self.assertEqual(classify_error_source("storage_unavailable"), "tool_env")
        self.assertEqual(classify_error_source("rate_limit"), "tool_env")
        for kind in ("invalid_output", "empty_output", "context_overflow", "quality_failure", "provider_error"):
            self.assertEqual(classify_error_source(kind), "model", kind)
        # Billing-uncertain wins over the tool/env bucket: a timeout may have been billed.
        self.assertEqual(classify_error_source("network_timeout"), "billing_uncertain")
        self.assertEqual(classify_error_source("connection_reset"), "billing_uncertain")
        self.assertEqual(classify_error_source("unknown_response"), "billing_uncertain")
        self.assertEqual(classify_error_source("protocol_violation"), "unclassified")
        self.assertEqual(classify_error_source(None), "unclassified")
        self.assertEqual(classify_error_source(""), "unclassified")

    def test_classify_failure_action_has_failure_source_everywhere(self) -> None:
        for kind in (
            "tool_failure", "network_timeout", "storage_unavailable", "permission_denied",
            "rate_limit", "protocol_violation", "all_models_unavailable", "something_new", None,
        ):
            out = classify_failure_action(kind, "strict")  # type: arg-type
            self.assertIn("failure_source", out, kind)
            self.assertEqual(out["failure_source"], classify_error_source(kind))
            self.assertFalse(out["escalate_model"], kind)

    def test_classify_failure_action_tool_failure_never_escalates(self) -> None:
        out = classify_failure_action("tool_failure", "strict")
        self.assertEqual(out["failure_source"], "tool_env")
        self.assertFalse(out["escalate_model"])
        self.assertTrue(out["auto_retry_allowed"])
        self.assertEqual(out["reservation_action"], "release_full_reservation")
        self.assertIn("tool", out["action"].lower())

        # An external write may already have taken effect: hold, do not auto-retry.
        ext = classify_failure_action("tool_failure", "strict", is_external_write=True)
        self.assertEqual(ext["failure_source"], "tool_env")
        self.assertFalse(ext["escalate_model"])
        self.assertFalse(ext["auto_retry_allowed"])
        self.assertEqual(ext["reservation_action"], "hold_reservation_pending_reconciliation")

        # Model failures are attributed to the model and must not be retried blindly.
        model = classify_failure_action("invalid_output", "controlled")
        self.assertEqual(model["failure_source"], "model")
        self.assertFalse(model["auto_retry_allowed"])

        uncertain = classify_failure_action("connection_reset", "strict")
        self.assertEqual(uncertain["failure_source"], "billing_uncertain")
        self.assertFalse(uncertain["auto_retry_allowed"])
        self.assertEqual(uncertain["reservation_action"], "hold_reservation_pending_reconciliation")


class TestDiagnoseLedgerFailureSources(unittest.TestCase):
    def test_diagnose_ledger_reports_model_and_tool_env_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="t1", task_class="simple_edit", risk_level="low", reversible=True,
                    mode="auto", budget_mode="controlled", max_calls=8, policy_version="v1",
                    system_mode="observe",
                )
                for i, kind in enumerate(
                    ("tool_failure", "schema_error", "storage_unavailable", "rate_limit",
                     "invalid_output", "context_overflow", "network_timeout")
                ):
                    ledger.record_call(f"c{i}", "t1", "executor", "edit", "m1", "failed", error_kind=kind)

                diag = diagnose_ledger(ledger)
                self.assertEqual(diag["tool_env_failures"]["count"], 4)
                self.assertEqual(
                    diag["tool_env_failures"]["breakdown"],
                    {"tool_failure": 1, "schema_error": 1, "storage_unavailable": 1, "rate_limit": 1},
                )
                self.assertEqual(diag["model_failures"]["count"], 2)
                self.assertEqual(diag["model_failures"]["breakdown"], {"invalid_output": 1, "context_overflow": 1})
                self.assertEqual(diag["billing_uncertain_failures"], 1)
                self.assertEqual(diag["billing_uncertain_breakdown"], {"network_timeout": 1})
                self.assertEqual(diag["unclassified_failures"], 0)
                # Compatibility field: true for any non-model failure, including billing-uncertain.
                self.assertTrue(diag["non_model_failures_present"])

                kinds = {f["kind"]: f for f in diag["findings"]}
                # The legacy finding keeps its historical meaning: everything that is not a
                # model failure (tool/env + billing-uncertain), so network_timeout is included.
                self.assertIn("non_model_failures_present", kinds)
                self.assertEqual(kinds["non_model_failures_present"]["count"], 5)
                self.assertEqual(
                    kinds["non_model_failures_present"]["breakdown"],
                    {"tool_failure": 1, "schema_error": 1, "storage_unavailable": 1, "rate_limit": 1, "network_timeout": 1},
                )
                self.assertIn("model_failures_present", kinds)
                self.assertEqual(kinds["model_failures_present"]["count"], 2)

    def test_diagnose_ledger_without_failures_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                diag = diagnose_ledger(ledger)
                self.assertEqual(diag["model_failures"], {"count": 0, "breakdown": {}})
                self.assertEqual(diag["tool_env_failures"], {"count": 0, "breakdown": {}})
                self.assertFalse(diag["non_model_failures_present"])
                self.assertNotIn("non_model_failures_present", {f["kind"] for f in diag["findings"]})
                self.assertNotIn("model_failures_present", {f["kind"] for f in diag["findings"]})


class TestHeldReservationTriage(unittest.TestCase):
    def _ledger_with_reservations(self, db_path: Path, with_class_column: bool = False) -> Ledger:
        ledger = Ledger(db_path)
        for tid in ("t_orph", "t_prog", "t_held", "t_override"):
            ledger.record_task(
                task_id=tid, task_class="simple_edit", risk_level="low", reversible=True,
                mode="auto", budget_mode="controlled", max_calls=8, policy_version="v1",
                system_mode="observe",
            )
        # Orphaned: reserved but never linked to a call.
        ledger.reserve_budget("r_orphan", "t_orph", "m1", 0.01)
        # In progress: linked to a call that is still in flight.
        ledger.reserve_budget("r_inflight", "t_prog", "m1", 0.01, call_id="c_inflight")
        ledger.record_call("c_inflight", "t_prog", "executor", "edit", "m1", "unknown")
        # Held: linked to a call whose outcome is uncertain (timeout).
        ledger.reserve_budget("r_held", "t_held", "m1", 0.01, call_id="c_held")
        ledger.record_call("c_held", "t_held", "executor", "edit", "m1", "failed", error_kind="network_timeout")
        ledger.resolve_reservation("r_held", "timeout")
        # Explicit class overrides the call_id heuristic (has call_id but is orphaned).
        ledger.reserve_budget("r_override", "t_override", "m1", 0.01, call_id="c_override")
        ledger._conn.execute(
            "UPDATE budget_reservations SET reservation_class = 'orphaned' WHERE reservation_id = 'r_override'"
        ) if with_class_column else None
        return ledger

    def test_inspect_recovery_state_triages_orphaned_vs_in_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite3"
            ledger = self._ledger_with_reservations(db_path)
            try:
                # Current schema has no reservation_class column; simulate an optional
                # column populated by a future migration to prove the explicit override wins.
                ledger._conn.execute("ALTER TABLE budget_reservations ADD COLUMN reservation_class TEXT")
                ledger._conn.execute(
                    "UPDATE budget_reservations SET reservation_class = 'orphaned' WHERE reservation_id = 'r_override'"
                )
                state = inspect_recovery_state(ledger, active_policy_path=None, snapshots_dir=None)
            finally:
                ledger.close()

            self.assertTrue(state["recovery_required"])
            self.assertEqual(state["held_reservation_count"], 4)
            self.assertEqual(state["orphaned_count"], 2)  # r_orphan + explicitly-classified r_override
            self.assertEqual(state["in_progress_count"], 2)  # r_inflight + r_held
            self.assertEqual(len(state["reservation_actions"]), 4)

            by_id = {a["reservation_id"]: a for a in state["reservation_actions"]}
            orphan = by_id["r_orphan"]
            self.assertEqual(orphan["reservation_class"], "orphaned_unlinked")
            self.assertIsNone(orphan["call_id"])
            self.assertEqual(orphan["task_id"], "t_orph")
            self.assertEqual(orphan["status"], "in_flight")
            self.assertEqual(orphan["suggested_action"], "release_orphaned_reservation")
            self.assertEqual(
                orphan["suggested_command"],
                "car budget resolve --reservation-id r_orphan --status rejected_before_send",
            )
            self.assertIn("t_orph", orphan["hint"])

            override = by_id["r_override"]
            self.assertEqual(override["reservation_class"], "orphaned_unlinked")
            self.assertEqual(override["call_id"], "c_override")
            self.assertIn("c_override", override["hint"])
            self.assertIn(
                "car budget resolve --reservation-id r_override --status rejected_before_send",
                override["suggested_command"],
            )

            inflight = by_id["r_inflight"]
            self.assertEqual(inflight["reservation_class"], "in_progress_linked")
            self.assertEqual(inflight["suggested_action"], "verify_upstream_then_settle_or_hold")
            self.assertIsNone(inflight["suggested_command"])
            self.assertIn("upstream", inflight["hint"].lower())

            held = by_id["r_held"]
            self.assertEqual(held["reservation_class"], "held_pending")
            self.assertEqual(held["status"], "held_pending_reconciliation")
            self.assertEqual(held["suggested_action"], "verify_upstream_then_settle_or_hold")
            self.assertIsNone(held["suggested_command"])

            # Per-reservation keys are exactly the documented set plus a hint; no payloads leak.
            for action in state["reservation_actions"]:
                self.assertTrue(
                    {"reservation_id", "task_id", "call_id", "status", "reservation_class",
                     "suggested_action", "suggested_command", "hint"} >= set(action)
                )

            recs = "\n".join(state["recommendations"])
            self.assertIn("orphaned reservation(s)", recs)
            self.assertIn("in-progress reservation(s)", recs)
            self.assertIn("--status rejected_before_send", recs)
            # Original aggregate held-reservation guidance is retained.
            self.assertIn("remain in-flight or pending reconciliation", recs)

    def test_fallback_classification_without_reservation_class_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite3"
            ledger = self._ledger_with_reservations(db_path, with_class_column=False)
            try:
                state = inspect_recovery_state(ledger)
            finally:
                ledger.close()
            by_id = {a["reservation_id"]: a for a in state["reservation_actions"]}
            # No explicit class anywhere -> ledger LEFT JOIN calls classifies missing call row.
            self.assertEqual(by_id["r_orphan"]["reservation_class"], "orphaned_unlinked")
            self.assertEqual(by_id["r_inflight"]["reservation_class"], "in_progress_linked")
            self.assertEqual(by_id["r_held"]["reservation_class"], "held_pending")
            self.assertEqual(by_id["r_override"]["reservation_class"], "orphaned_missing_call")
            self.assertIsNone(by_id["r_override"]["suggested_command"])
            self.assertEqual(state["orphaned_count"], 2)
            self.assertEqual(state["in_progress_count"], 2)

    def test_no_held_reservations_yields_zero_counts_and_empty_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                state = inspect_recovery_state(ledger)
                self.assertEqual(state["held_reservation_count"], 0)
                self.assertEqual(state["orphaned_count"], 0)
                self.assertEqual(state["in_progress_count"], 0)
                self.assertEqual(state["reservation_actions"], [])
                self.assertFalse(state["recovery_required"])


class TestCapabilitiesIsolateToolFailures(unittest.TestCase):
    def test_tool_failure_excluded_from_model_reliability_penalty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="t1", task_class="simple_edit", risk_level="low", reversible=True,
                    mode="auto", budget_mode="controlled", max_calls=50, policy_version="v1",
                    system_mode="observe",
                )
                ledger.record_task(
                    task_id="t2", task_class="simple_edit", risk_level="low", reversible=True,
                    mode="auto", budget_mode="controlled", max_calls=50, policy_version="v1",
                    system_mode="observe",
                )
                # Same model on both tasks. On t1 the model produced valid output but the
                # *tool* failed; on t2 the model itself was verified correct.
                ledger.record_call("c1", "t1", "executor", "edit", "m1", "completed", protocol_valid=True)
                ledger.record_call("c_tool", "t1", "executor", "edit", "m1", "failed", error_kind="tool_failure")
                ledger.record_call("c2", "t2", "executor", "edit", "m1", "completed", protocol_valid=True)
                ledger.record_attribution(
                    task_id="t1", participant_id="p1", role="executor", model_id="m1",
                    contribution="initial_correct",
                )
                ledger.record_attribution(
                    task_id="t2", participant_id="p2", role="executor", model_id="m1",
                    contribution="initial_correct",
                )
                # Attributions only count under trusted verification.
                ledger.record_outcome("t1", "pass", "deterministic")
                ledger.record_outcome("t2", "pass", "deterministic")

                profiles = build_capability_profiles(ledger, min_samples=1)
                m1 = profiles["m1"]
                # tool_failure is counted as an environment error, not a model failure.
                self.assertEqual(m1["env_error_count"], 1)
                self.assertEqual(m1["protocol_violation_rate"], 0.0)
                self.assertEqual(m1["verified_attribution_samples"], 2)
                self.assertEqual(m1["weighted_success_rate"], 1.0)
                # Beta(1,1) prior + 2 positive observations -> (1+2)/(2+2) = 0.75.
                # A tool failure on t1 did not add a negative observation (which would give 0.5).
                self.assertEqual(m1["bayesian_mean"], 0.75)

                # Every kind in the shared constant is excluded; a model-kind failure is not.
                for kind in sorted(TOOL_ENV_FAILURE_ERRORS):
                    self.assertEqual(classify_error_source(kind) in ("tool_env", "billing_uncertain"), True, kind)
                self.assertEqual(classify_error_source("invalid_output"), "model")


if __name__ == "__main__":
    unittest.main()
