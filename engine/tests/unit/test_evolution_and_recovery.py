from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cost_aware_router.cli import main as cli_main
from cost_aware_router.evolution import (
    activate_policy,
    diagnose_ledger,
    gate_policy_promotion,
    promote_or_rollback_check,
    propose_policy_candidate,
    rollback_policy,
)
from cost_aware_router.ledger import Ledger
from cost_aware_router.policy import (
    PolicyError,
    check_candidate_against_baseline,
    load_active_or_fallback,
    load_default_policy,
    save_policy_file,
)
from cost_aware_router.recovery import (
    classify_failure_action,
    inspect_recovery_state,
    make_idempotency_key,
)


class TestEvolutionAndRecovery(unittest.TestCase):
    def test_frozen_guardrails_and_pricing_tampering_rejected(self) -> None:
        base = load_default_policy()

        tampered = copy.deepcopy(base)
        tampered["frozen_guardrails"]["max_budget_usd_cap"] = 999.0
        ok, reasons = check_candidate_against_baseline(base, tampered)
        self.assertFalse(ok)
        self.assertTrue(any("max_budget_usd_cap" in r for r in reasons))

        tampered_eval = copy.deepcopy(base)
        tampered_eval["frozen_guardrails"]["allow_auto_modify_evaluator"] = True
        ok2, _ = check_candidate_against_baseline(base, tampered_eval)
        self.assertFalse(ok2)

        tampered_price = copy.deepcopy(base)
        tampered_price["pricing"]["models"]["m"] = {"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0}
        ok3, reasons3 = check_candidate_against_baseline(base, tampered_price)
        self.assertFalse(ok3)
        self.assertTrue(any("pricing" in r for r in reasons3))

    def test_heldout_gate_blocks_regression_and_approves_real_improvement(self) -> None:
        base = load_default_policy()
        cand = propose_policy_candidate(base, "v2", {"exploration_rate": 0.08}, "tunable change")

        base_ho = {
            "trusted_verification_only": True,
            "verification_types_included": ["deterministic"],
            "verified_tasks": 20,
            "task_success_rate": 0.80,
            "negative_flip_rate": 0.05,
            "protocol_violation_rate": 0.0,
            "cost_per_successful_task_usd": 0.20,
        }
        regressed_ho = {
            "trusted_verification_only": True,
            "verification_types_included": ["deterministic"],
            "verified_tasks": 20,
            "task_success_rate": 0.75,
            "negative_flip_rate": 0.10,
            "protocol_violation_rate": 0.0,
            "cost_per_successful_task_usd": 0.15,
        }
        ok_reg, reasons = gate_policy_promotion(base, cand, base_ho, regressed_ho, min_heldout_samples=10)
        self.assertFalse(ok_reg)
        self.assertTrue(any("task_success_rate regressed" in r for r in reasons))

        # Untrusted or missing provenance must be rejected even if numbers look better.
        untrusted_ho = {
            "verified_tasks": 20,
            "task_success_rate": 0.95,
            "negative_flip_rate": 0.0,
            "protocol_violation_rate": 0.0,
            "cost_per_successful_task_usd": 0.05,
        }
        ok_untrusted, reasons_untrusted = gate_policy_promotion(
            base, cand, base_ho, untrusted_ho, min_heldout_samples=10
        )
        self.assertFalse(ok_untrusted)
        self.assertTrue(any("trusted_verification_only" in r for r in reasons_untrusted))

        model_only_ho = dict(base_ho, verification_types_included=["deterministic", "model_only"])
        ok_mo, reasons_mo = gate_policy_promotion(base, cand, base_ho, model_only_ho, min_heldout_samples=10)
        self.assertFalse(ok_mo)
        self.assertTrue(any("untrusted verification types" in r for r in reasons_mo))

        # Identical metrics (no net improvement) must be rejected.
        ok_noop, reasons_noop = gate_policy_promotion(base, cand, base_ho, dict(base_ho), min_heldout_samples=10)
        self.assertFalse(ok_noop)
        self.assertTrue(any("no measurable improvement" in r for r in reasons_noop))

        # Small-sample cost-only improvement (0.80 vs 0.80, n=20) lacks non-inferiority power.
        small_cost_ho = {
            "trusted_verification_only": True,
            "verification_types_included": ["deterministic", "human"],
            "verified_tasks": 20,
            "task_success_rate": 0.80,
            "negative_flip_rate": 0.05,
            "protocol_violation_rate": 0.0,
            "cost_per_successful_task_usd": 0.14,
        }
        ok_small_cost, reasons_small_cost = gate_policy_promotion(
            base, cand, base_ho, small_cost_ho, min_heldout_samples=10
        )
        self.assertFalse(ok_small_cost)
        self.assertTrue(any("non-inferiority" in r for r in reasons_small_cost))

        # Sufficiently evidenced improvement (n=40, 0.80 -> 1.0, lower cost) passes gate.
        large_base_ho = dict(base_ho, verified_tasks=40, task_success_rate=0.80)
        improved_ho = {
            "trusted_verification_only": True,
            "verification_types_included": ["deterministic", "human"],
            "verified_tasks": 40,
            "task_success_rate": 1.0,
            "negative_flip_rate": 0.05,
            "protocol_violation_rate": 0.0,
            "cost_per_successful_task_usd": 0.14,
        }
        ok_imp, reasons_imp = gate_policy_promotion(
            base, cand, large_base_ho, improved_ho, min_heldout_samples=10
        )
        self.assertTrue(ok_imp, reasons_imp)

    def test_activate_rollback_and_corrupt_policy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active_path = root / "policies" / "active.json"
            snaps = root / "snapshots"
            base = load_default_policy()
            save_policy_file(base, active_path)
            save_policy_file(base, snaps / "policy_v1.json")

            with Ledger(root / "ledger.sqlite3") as ledger:
                ledger.save_policy_version("v1", None, "active", base, "baseline")
                cand = propose_policy_candidate(base, "v2", {"exploration_rate": 0.1}, "v2 exp", ledger=ledger)

                # Unvalidated draft policy MUST NOT be activatable.
                with self.assertRaises(PolicyError):
                    activate_policy(ledger, "v2", active_path, snaps)

                # Pass held-out gate with ledger persistence -> unlocks activation.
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
                approved, reasons = gate_policy_promotion(
                    base, cand, base_ho, cand_ho, min_heldout_samples=10, ledger=ledger
                )
                self.assertTrue(approved, reasons)
                self.assertEqual(ledger.get_policy_version("v2")["status"], "validated")

                activate_policy(ledger, "v2", active_path, snaps)

                # Draft policy cannot be used as rollback target.
                propose_policy_candidate(base, "v3_draft", {"exploration_rate": 0.12}, "draft", ledger=ledger)
                with self.assertRaises(PolicyError):
                    rollback_policy(ledger, "v3_draft", "v2", active_path, snaps, "invalid target")

                should_rb, rb_reason = promote_or_rollback_check(
                    base, recent_violations=2, baseline_cost_per_success=0.1, recent_cost_per_success=0.1
                )
                self.assertTrue(should_rb)
                restored = rollback_policy(ledger, "v1", "v2", active_path, snaps, rb_reason or "test")
                self.assertEqual(restored["version"], "v1")

                # Simulate corrupted active policy -> auto fallback to snapshot
                active_path.write_text("{corrupt json", encoding="utf-8")
                loaded, warn = load_active_or_fallback(active_path, snaps)
                self.assertIsNotNone(warn)
                self.assertIn(loaded["version"], ("v1", "v2"))

    def test_diagnosis_and_recovery_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="un1",
                    task_class="simple_edit",
                    risk_level="low",
                    reversible=True,
                    mode="auto",
                    budget_mode="controlled",
                    max_calls=4,
                    policy_version="v1",
                    system_mode="observe",
                    execution_path="L3",
                )
                ledger.record_outcome("un1", "fail", "deterministic", negative_flip=True, protocol_violation=True)
                ledger.record_call("c1", "un1", "executor", "edit", "m1", "failed", error_kind="network_timeout")
                diag = diagnose_ledger(ledger)
                kinds = {f["kind"] for f in diag["findings"]}
                self.assertIn("unnecessary_delegation", kinds)
                self.assertIn("negative_deliberation_flip", kinds)
                self.assertIn("protocol_violation", kinds)
                self.assertIn("non_model_failures_present", kinds)

                rec_timeout = classify_failure_action("network_timeout", "strict")
                self.assertFalse(rec_timeout["escalate_model"])
                self.assertFalse(rec_timeout["auto_retry_allowed"])
                self.assertEqual(rec_timeout["reservation_action"], "hold_reservation_pending_reconciliation")

                state = inspect_recovery_state(ledger)
                self.assertTrue(state["ledger_integrity_ok"])

    def _run_cli(self, argv: list) -> tuple:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli_main(argv)
        return code, json.loads(buf.getvalue())

    def test_recover_experiment_states(self) -> None:
        for status in ("running", "cost_unknown", "budget_blocked", "cost_overrun", "cost_unreconciled"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                    ledger.create_experiment_run("r", "audit", ["g"])
                    ledger.upsert_experiment_item("r", "c", "g", {"input": "private"}, status=status)
                    ledger.upsert_experiment_item("r", "other", "g", status="completed")
                    with patch.object(ledger, "experiment_balance_matches", create=True, return_value=True):
                        report = inspect_recovery_state(ledger)
                    self.assertFalse(ledger._conn.in_transaction)
                self.assertEqual(report["experiment_attention_items"], [
                    {"run_id": "r", "case_id": "c", "experiment_group": "g", "status": status}
                ])
                self.assertEqual(report["experiment_balance_mismatch_run_ids"], [])
                self.assertEqual(report["recovery_required"], status in ("cost_overrun", "cost_unreconciled"))
                advice = " ".join(report["recommendations"])
                self.assertIn(status, advice)
                if status == "running":
                    self.assertIn("may still be active", advice.lower())

    def test_recover_checks_all_run_balances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
            for index in range(51):
                ledger.create_experiment_run(str(index), "audit", ["g"])
            with patch.object(ledger, "experiment_balance_matches", create=True,
                              side_effect=lambda run_id: run_id != "0") as matches:
                report = inspect_recovery_state(ledger)
            self.assertEqual(matches.call_count, 51)
            self.assertEqual(report["experiment_balance_mismatch_run_ids"], ["0"])
            self.assertTrue(report["recovery_required"])
            self.assertIn("balance mismatch", " ".join(report["recommendations"]))

    def test_recover_single_read_only_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, init = self._run_cli(["--data-dir", tmp, "init"])
            db = Path(init["db_path"])
            with Ledger(db) as writer:
                writer.create_experiment_run("r", "audit", ["g"])
                original = Ledger.get_authoritative_policy

                def concurrent_write(reader):
                    policy = original(reader)
                    writer.upsert_experiment_item("r", "late", "g", status="cost_overrun")
                    return policy

                with patch("cost_aware_router.cli.Ledger", wraps=Ledger) as opened, \
                     patch.object(Ledger, "get_authoritative_policy", autospec=True, side_effect=concurrent_write) as read, \
                     patch.object(Ledger, "experiment_balance_matches", create=True, return_value=True):
                    code, report = self._run_cli(["--data-dir", tmp, "recover"])
                opened.assert_called_once_with(db, read_only=True)
                read.assert_called_once()
                self.assertEqual(code, 0)
                self.assertEqual(report["authoritative_policy_status"], "healthy")
                self.assertEqual(report["cli_authoritative_policy_status"], report["authoritative_policy_status"])
                self.assertEqual(report["experiment_attention_items"], [])
                self.assertEqual(len(writer.list_experiment_items("r")), 1)

    def test_idempotency_key_separates_retry_attempts(self) -> None:
        k0 = make_idempotency_key("t1", "reviewer", "phase1", 0, "m1", attempt=0)
        k0_dup = make_idempotency_key("t1", "reviewer", "phase1", 0, "m1", attempt=0)
        k1 = make_idempotency_key("t1", "reviewer", "phase1", 0, "m1", attempt=1)
        self.assertEqual(k0, k0_dup)
        self.assertNotEqual(k0, k1)
        with self.assertRaises(ValueError):
            make_idempotency_key("t1", "reviewer", "phase1", 0, "m1", attempt=-1)

    def test_cli_init_route_and_recover_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code_init, out_init = self._run_cli(["--data-dir", tmp, "init"])
            self.assertEqual(code_init, 0)
            self.assertTrue(out_init["ledger_integrity_ok"])
            task_json = json.dumps({
                "task_id": "cli_t1",
                "task_class": "high_impact_decision",
                "risk_level": "high",
                "reversible": False,
                "material_uncertainty": True,
            })
            code_route, out_route = self._run_cli(
                ["--data-dir", tmp, "route", "--input", task_json, "--models", "p/claude-a,p/qwen-b", "--record"]
            )
            self.assertEqual(code_route, 0)
            self.assertEqual(out_route["deliberation_level"], "D2")
            code_rec, out_rec = self._run_cli(["--data-dir", tmp, "recover"])
            self.assertEqual(code_rec, 0)
            self.assertEqual(out_rec["data_dir"], str(Path(tmp)))
            self.assertEqual(out_rec["db_path"], str(Path(tmp) / "ledger.sqlite3"))
            self.assertEqual(out_rec["incomplete_task_count"], 1)

    def test_cli_strict_budget_reconcile_shadow_and_policy_gate_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = self._run_cli(["--data-dir", tmp, "init"])
            self.assertEqual(code, 0)

            # Configure known pricing in SQLite authoritative policy + active.json copy.
            active_path = Path(tmp) / "policies" / "active.json"
            policy = json.loads(active_path.read_text(encoding="utf-8"))
            policy["pricing"] = {
                "version": "2026-12-cli-test",
                "models": {
                    "p/claude-a": {"input_per_1m_usd": 2.0, "output_per_1m_usd": 10.0},
                    "p/qwen-b": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 4.0},
                },
            }
            active_path.write_text(json.dumps(policy, indent=2), encoding="utf-8")
            with Ledger(Path(tmp) / "ledger.sqlite3") as _l:
                _l.save_policy_version(policy["version"], None, "active", policy, policy.get("description", ""))

            # Route strict task and record it.
            strict_task = json.dumps({
                "task_id": "cli_strict_1",
                "task_class": "standard_bugfix",
                "risk_level": "medium",
                "reversible": True,
                "material_uncertainty": True,
                "budget_mode": "strict",
                "task_budget_usd": 0.10,
                "max_calls": 3,
                "max_input_tokens_per_call": 1000,
                "max_output_tokens_per_call": 500,
            })
            code, route_out = self._run_cli(
                ["--data-dir", tmp, "route", "--input", strict_task, "--models", "p/claude-a", "--record"]
            )
            self.assertEqual(code, 0)
            self.assertTrue(route_out["budget_plan"]["strict_preflight_allowed"])

            # Over-budget reservation must be refused with exit code 2.
            code_over, over_out = self._run_cli([
                "--data-dir", tmp, "budget", "reserve",
                "--reservation-id", "res_over",
                "--task-id", "cli_strict_1",
                "--model", "p/claude-a",
                "--reserved-usd", "0.20",
            ])
            self.assertEqual(code_over, 2)
            self.assertFalse(over_out["allowed"])

            # Record a timed-out call with unknown cost + linked held reservation -> blocks strict check.
            call_payload = json.dumps({
                "call_id": "call_to_reconcile",
                "task_id": "cli_strict_1",
                "role": "executor",
                "phase": "edit",
                "round_index": 0,
                "attempt": 0,
                "model_id": "p/claude-a",
                "status": "timeout",
                "cost_usd": None,
            })
            code_rc, rc_out = self._run_cli(["--data-dir", tmp, "record", "call", "--input", call_payload])
            self.assertEqual(code_rc, 0)
            self.assertTrue(rc_out["inserted"])

            # Retry with attempt=1 must produce a distinct idempotency key and insert cleanly.
            call_retry = json.dumps({
                "call_id": "call_retry_1",
                "task_id": "cli_strict_1",
                "role": "executor",
                "phase": "edit",
                "round_index": 0,
                "attempt": 1,
                "model_id": "p/claude-a",
                "status": "completed",
                "cost_usd": 0.01,
            })
            code_rr, rr_out = self._run_cli(["--data-dir", tmp, "record", "call", "--input", call_retry])
            self.assertEqual(code_rr, 0)
            self.assertTrue(rr_out["inserted"])
            self.assertNotEqual(rc_out["idempotency_key"], rr_out["idempotency_key"])

            # Strict check blocked because call_to_reconcile still has cost_usd=None.
            code_chk, chk_out = self._run_cli([
                "--data-dir", tmp, "budget", "check",
                "--task-id", "cli_strict_1",
                "--model", "p/claude-a",
                "--max-input-tokens", "1000",
                "--max-output-tokens", "500",
            ])
            self.assertEqual(code_chk, 2)
            self.assertTrue(chk_out["requires_reconciliation"])

            # Reconcile call_to_reconcile via CLI -> unblocks strict mode.
            code_rec, rec_out = self._run_cli([
                "--data-dir", tmp, "budget", "reconcile",
                "--call-id", "call_to_reconcile",
                "--cost-usd", "0.02",
                "--status", "completed",
                "--no-cost-is-estimated",
                "--notes", "settled from billing",
            ])
            self.assertEqual(code_rec, 0)
            self.assertEqual(rec_out["call_id"], "call_to_reconcile")

            code_chk2, chk2_out = self._run_cli([
                "--data-dir", tmp, "budget", "check",
                "--task-id", "cli_strict_1",
                "--model", "p/claude-a",
                "--max-input-tokens", "1000",
                "--max-output-tokens", "500",
            ])
            self.assertEqual(code_chk2, 0)
            self.assertTrue(chk2_out["allowed"])

            # Propose candidate policy v2 -> direct activate fails until gate passes.
            code_prop, _ = self._run_cli([
                "--data-dir", tmp, "policy", "propose",
                "--version", "v2",
                "--description", "lower exploration",
                "--updates", json.dumps({"exploration_rate": 0.08}),
            ])
            self.assertEqual(code_prop, 0)

            code_act_fail, act_fail = self._run_cli([
                "--data-dir", tmp, "policy", "activate", "--version", "v2"
            ])
            self.assertEqual(code_act_fail, 1)
            self.assertEqual(act_fail["error"], "PolicyError")

            # Shadow --record on a brand new task_id must NOT fail with SQLite FK error.
            shadow_task = json.dumps({
                "task_id": "shadow_brand_new",
                "task_class": "simple_edit",
                "risk_level": "low",
                "reversible": True,
            })
            code_sh, sh_out = self._run_cli([
                "--data-dir", tmp, "shadow",
                "--input", shadow_task,
                "--candidate-version", "v2",
                "--models", "p/claude-a,p/qwen-b",
                "--record",
            ])
            self.assertEqual(code_sh, 0)
            self.assertEqual(sh_out["candidate_version"], "v2")

            # Seed deterministic held-out experiment groups in ledger and gate via --baseline-group/--candidate-group.
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for i in range(40):
                    bt = f"base_exp_{i}"
                    ledger.record_task(
                        bt, "standard_bugfix", "low", True, "auto", "controlled", 4, "v1", "observe"
                    )
                    ledger.record_call(f"bc_{i}", bt, "executor", "edit", "p/claude-a", "completed", cost_usd=0.20)
                    ledger.record_outcome(
                        bt, "pass" if i < 32 else "fail", "deterministic", experiment_group="grp_base"
                    )

                    ct = f"cand_exp_{i}"
                    ledger.record_task(
                        ct, "standard_bugfix", "low", True, "auto", "controlled", 4, "v2", "observe"
                    )
                    ledger.record_call(f"cc_{i}", ct, "executor", "edit", "p/qwen-b", "completed", cost_usd=0.10)
                    ledger.record_outcome(ct, "pass", "deterministic", experiment_group="grp_cand")

            code_gate, gate_out = self._run_cli([
                "--data-dir", tmp, "policy", "gate",
                "--candidate-version", "v2",
                "--baseline-group", "grp_base",
                "--candidate-group", "grp_cand",
                "--min-samples", "10",
            ])
            self.assertEqual(code_gate, 0)
            self.assertTrue(gate_out["approved"])

            # Now activation succeeds because gate verdict was persisted.
            code_act_ok, act_ok = self._run_cli([
                "--data-dir", tmp, "policy", "activate", "--version", "v2"
            ])
            self.assertEqual(code_act_ok, 0)
            self.assertEqual(act_ok["status"], "active")
            self.assertEqual(act_ok["version"], "v2")


if __name__ == "__main__":
    unittest.main()
