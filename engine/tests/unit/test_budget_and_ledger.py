from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cost_aware_router.budget import (
    BudgetError,
    estimate_call_upper_bound,
    evaluate_call_budget,
    reservation_action_on_status,
)
from cost_aware_router.ledger import Ledger, SecretDetectedError
from cost_aware_router.models import BudgetSnapshot


class TestBudgetAndLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.pricing = {
            "version": "2026-12-test",
            "models": {
                "model-a": {
                    "input_per_1m_usd": 2.0,
                    "output_per_1m_usd": 10.0,
                    "reasoning_per_1m_usd": 10.0,
                }
            },
        }

    def test_budget_invariant_no_double_counting(self) -> None:
        snap = BudgetSnapshot(
            task_id="t1",
            budget_mode="strict",
            task_budget_usd=0.10,
            settled_cost_usd=0.04,
            reserved_cost_usd=0.02,
            unknown_cost_calls=0,
            calls_used=1,
            max_calls=5,
            pricing_version="2026-12-test",
        )
        self.assertAlmostEqual(snap.remaining_budget_usd, 0.04)
        # upper = (10_000 * 2 + 1_000 * 10) / 1e6 = 0.03 -> 0.04 + 0.02 + 0.03 = 0.09 <= 0.10
        dec = evaluate_call_budget(snap, self.pricing, "model-a", 10_000, 1_000)
        self.assertTrue(dec.allowed)
        self.assertAlmostEqual(dec.projected_total_usd, 0.09)

        # upper = (10_000 * 2 + 3_000 * 10) / 1e6 = 0.05 -> 0.04 + 0.02 + 0.05 = 0.11 > 0.10
        dec_over = evaluate_call_budget(snap, self.pricing, "model-a", 10_000, 3_000)
        self.assertFalse(dec_over.allowed)
        self.assertIn("strict budget exceeded", dec_over.reason)

    def test_strict_mode_refuses_unknown_price_without_silent_downgrade(self) -> None:
        snap = BudgetSnapshot(
            task_id="t2",
            budget_mode="strict",
            task_budget_usd=1.0,
            settled_cost_usd=0.0,
            reserved_cost_usd=0.0,
            unknown_cost_calls=0,
            calls_used=0,
            max_calls=10,
            pricing_version="unset",
        )
        dec = evaluate_call_budget(snap, {"models": {}}, "unknown-model", 1000, 1000)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.cost_source, "unknown")
        self.assertIn("refusing silent downgrade", dec.reason)

    def test_strict_mode_blocks_when_prior_call_unreconciled(self) -> None:
        snap = BudgetSnapshot(
            task_id="t3",
            budget_mode="strict",
            task_budget_usd=1.0,
            settled_cost_usd=0.01,
            reserved_cost_usd=0.0,
            unknown_cost_calls=1,
            calls_used=1,
            max_calls=10,
            pricing_version="2026-12-test",
        )
        dec = evaluate_call_budget(snap, self.pricing, "model-a", 100, 100)
        self.assertFalse(dec.allowed)
        self.assertTrue(dec.requires_reconciliation)

    def test_timeout_holds_reservation(self) -> None:
        self.assertEqual(reservation_action_on_status("timeout"), "hold_reservation_pending_reconciliation")
        self.assertEqual(reservation_action_on_status("settled"), "release_and_record_actual")
        self.assertEqual(reservation_action_on_status("rejected_before_send"), "release_full_reservation")

    def test_ledger_idempotency_and_timeout_hold_and_secret_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite3"
            with Ledger(db) as ledger:
                ledger.record_task(
                    task_id="task_1",
                    task_class="arch_decision",
                    risk_level="high",
                    reversible=False,
                    mode="quality",
                    budget_mode="strict",
                    max_calls=5,
                    policy_version="v1",
                    system_mode="observe",
                    task_budget_usd=0.5,
                )
                ledger.reserve_budget("res_1", "task_1", "model-a", 0.05)
                action = ledger.resolve_reservation("res_1", "timeout")
                self.assertEqual(action, "hold_reservation_pending_reconciliation")

                snap = ledger.get_budget_snapshot("task_1", pricing_version="2026-12-test")
                self.assertAlmostEqual(snap.reserved_cost_usd, 0.05)

                first = ledger.record_call(
                    call_id="c1",
                    idempotency_key="idk_same",
                    task_id="task_1",
                    role="reviewer",
                    phase="phase1",
                    model_id="model-a",
                    status="completed",
                    cost_usd=0.02,
                )
                second = ledger.record_call(
                    call_id="c2",
                    idempotency_key="idk_same",
                    task_id="task_1",
                    role="reviewer",
                    phase="phase1",
                    model_id="model-a",
                    status="completed",
                    cost_usd=0.02,
                )
                self.assertTrue(first)
                self.assertFalse(second)
                snap2 = ledger.get_budget_snapshot("task_1")
                self.assertEqual(snap2.calls_used, 1)
                self.assertAlmostEqual(snap2.settled_cost_usd, 0.02)

                with self.assertRaises(SecretDetectedError):
                    ledger.record_outcome(
                        task_id="task_1",
                        status="pass",
                        verification_type="deterministic",
                        summary="leaked sk-1234567890abcdefghijklmnop",
                    )

                ok, detail = ledger.health_check()
                self.assertTrue(ok, detail)

    def test_upper_bound_includes_reasoning_and_cache_write(self) -> None:
        pricing = {
            "models": {
                "m": {
                    "input_per_1m_usd": 1.0,
                    "cache_write_per_1m_usd": 1.5,
                    "output_per_1m_usd": 4.0,
                    "reasoning_per_1m_usd": 6.0,
                }
            }
        }
        val = estimate_call_upper_bound(pricing, "m", 1_000_000, 500_000, 100_000)
        # 1.5 + 2.0 + 0.6 = 4.1
        self.assertAlmostEqual(val, 4.1)

    def test_reserve_budget_enforces_strict_budget_and_call_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="strict_res",
                    task_class="standard_bugfix",
                    risk_level="medium",
                    reversible=True,
                    mode="auto",
                    budget_mode="strict",
                    task_budget_usd=0.10,
                    max_calls=2,
                    policy_version="v1",
                    system_mode="observe",
                )
                dec1 = ledger.reserve_budget("r1", "strict_res", "model-a", 0.06)
                self.assertTrue(dec1.allowed)

                # Second reservation pushing total to 0.12 > 0.10 must be rejected.
                with self.assertRaises(BudgetError):
                    ledger.reserve_budget("r2", "strict_res", "model-a", 0.06)

                # Second reservation within budget succeeds (0.06 + 0.03 = 0.09 <= 0.10).
                dec2 = ledger.reserve_budget("r2_ok", "strict_res", "model-a", 0.03)
                self.assertTrue(dec2.allowed)

                # Third reservation exceeds max_calls=2 even with remaining dollars.
                with self.assertRaises(BudgetError):
                    ledger.reserve_budget("r3_over_cap", "strict_res", "model-a", 0.005)

                # Non-finite / negative / bool amounts are rejected.
                for bad in (-0.01, float("nan"), float("inf"), True):
                    with self.assertRaises(ValueError):
                        ledger.reserve_budget("r_bad", "strict_res", "model-a", bad)  # type: ignore[arg-type]

    def test_resolve_reservation_settled_included_without_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="t_settle",
                    task_class="standard_bugfix",
                    risk_level="low",
                    reversible=True,
                    mode="auto",
                    budget_mode="strict",
                    task_budget_usd=1.0,
                    max_calls=5,
                    policy_version="v1",
                    system_mode="observe",
                )
                with self.assertRaises(KeyError):
                    ledger.resolve_reservation("missing_res", "released")

                # Unlinked reservation settled with settled_usd must be counted in settled_cost_usd.
                ledger.reserve_budget("res_unlinked", "t_settle", "model-a", 0.10)
                with self.assertRaises(ValueError):
                    ledger.resolve_reservation("res_unlinked", "settled")
                ledger.resolve_reservation("res_unlinked", "settled", settled_usd=0.07)

                snap1 = ledger.get_budget_snapshot("t_settle")
                self.assertAlmostEqual(snap1.settled_cost_usd, 0.07)
                self.assertAlmostEqual(snap1.reserved_cost_usd, 0.0)

                # Linked reservation + recorded call with cost_usd must NOT double-count.
                ledger.record_call(
                    call_id="c_linked",
                    task_id="t_settle",
                    role="executor",
                    phase="edit",
                    model_id="model-a",
                    status="completed",
                    cost_usd=0.05,
                )
                ledger.reserve_budget("res_linked", "t_settle", "model-a", 0.08, call_id="c_linked")
                ledger.resolve_reservation("res_linked", "settled", settled_usd=0.05)

                snap2 = ledger.get_budget_snapshot("t_settle")
                self.assertAlmostEqual(snap2.settled_cost_usd, 0.12)
                self.assertAlmostEqual(snap2.reserved_cost_usd, 0.0)

    def test_reconcile_call_unblocks_strict_mode_and_releases_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="t_rec",
                    task_class="standard_bugfix",
                    risk_level="medium",
                    reversible=True,
                    mode="auto",
                    budget_mode="strict",
                    task_budget_usd=0.50,
                    max_calls=5,
                    policy_version="v1",
                    system_mode="observe",
                )
                ledger.record_call(
                    call_id="c_unknown",
                    task_id="t_rec",
                    role="executor",
                    phase="phase1",
                    model_id="model-a",
                    status="timeout",
                    cost_usd=None,
                )
                ledger.reserve_budget(
                    "res_timeout", "t_rec", "model-a", 0.08, call_id="c_unknown", enforce_budget=False
                )
                ledger.resolve_reservation("res_timeout", "timeout")

                blocked_snap = ledger.get_budget_snapshot("t_rec", pricing_version="2026-12-test")
                self.assertEqual(blocked_snap.unknown_cost_calls, 1)
                self.assertAlmostEqual(blocked_snap.reserved_cost_usd, 0.08)
                blocked_dec = evaluate_call_budget(blocked_snap, self.pricing, "model-a", 1000, 500)
                self.assertFalse(blocked_dec.allowed)
                self.assertTrue(blocked_dec.requires_reconciliation)

                rec = ledger.reconcile_call(
                    call_id="c_unknown",
                    cost_usd=0.03,
                    status="completed",
                    cost_is_estimated=False,
                    notes="reconciled from provider invoice",
                )
                self.assertEqual(rec["call_id"], "c_unknown")
                self.assertEqual(
                    [r["reservation_id"] for r in rec["resolved_reservations"]],
                    ["res_timeout"],
                )

                ok_snap = ledger.get_budget_snapshot("t_rec", pricing_version="2026-12-test")
                self.assertEqual(ok_snap.unknown_cost_calls, 0)
                self.assertAlmostEqual(ok_snap.settled_cost_usd, 0.03)
                self.assertAlmostEqual(ok_snap.reserved_cost_usd, 0.0)
                ok_dec = evaluate_call_budget(ok_snap, self.pricing, "model-a", 1000, 500)
                self.assertTrue(ok_dec.allowed)

    def test_record_task_conflict_updates_budget_and_nested_secret_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="t_upd",
                    task_class="standard_bugfix",
                    risk_level="low",
                    reversible=True,
                    mode="auto",
                    budget_mode="controlled",
                    task_budget_usd=1.0,
                    max_calls=8,
                    policy_version="v1",
                    system_mode="observe",
                )
                ledger.record_task(
                    task_id="t_upd",
                    task_class="standard_bugfix",
                    risk_level="high",
                    reversible=False,
                    mode="quality",
                    budget_mode="strict",
                    task_budget_usd=0.25,
                    max_calls=3,
                    policy_version="v1",
                    system_mode="assist",
                )
                snap = ledger.get_budget_snapshot("t_upd")
                self.assertEqual(snap.budget_mode, "strict")
                self.assertAlmostEqual(snap.task_budget_usd, 0.25)
                self.assertEqual(snap.max_calls, 3)

                with self.assertRaises(SecretDetectedError):
                    ledger.record_task(
                        task_id="t_sec",
                        task_class="standard_bugfix",
                        risk_level="low",
                        reversible=True,
                        mode="auto",
                        budget_mode="controlled",
                        max_calls=4,
                        policy_version="v1",
                        system_mode="observe",
                        metadata={"nested": ["ok", {"token": "ghp_1234567890abcdefghij1234567890abcd"}]},
                    )

                with self.assertRaises(SecretDetectedError):
                    ledger.save_checkpoint(
                        "chk_1", "t_upd", "phase1", {"debug": {"header": "Bearer sk-ant-secretvalue1234567890"}}
                    )

                with self.assertRaises(SecretDetectedError):
                    ledger.log_audit(
                        "test_evt",
                        "info",
                        "audit detail",
                        payload={"key": "AIzaSyD-1234567890abcdefghij1234567890"},
                    )


if __name__ == "__main__":
    unittest.main()
