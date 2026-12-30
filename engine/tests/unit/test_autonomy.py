"""Unit and CLI integration tests for Autonomous Decision Gate (A0-A4)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from cost_aware_router.autonomy import (
    build_autonomy_stats,
    classify_autonomy_decision,
    decide_autonomy_for_task,
)
from cost_aware_router.cli import main as cli_main
from cost_aware_router.evolution import update_policy_autonomy_mode
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import PolicyError, load_default_policy, validate_policy
from cost_aware_router.routing import route_task


def _run_cli(*argv: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli_main(list(argv))
    return code, json.loads(buf.getvalue())


class AutonomyDecisionTest(unittest.TestCase):
    def test_authorization_and_destructive_always_route_to_a4_without_models(self) -> None:
        for mode in ("conservative", "balanced", "autonomous"):
            d1 = classify_autonomy_decision(
                decision_type="technical_choice",
                risk_level="high",
                side_effect_level="destructive",
                autonomy_mode=mode,
                independent_subtasks=3,
            )
            self.assertEqual(d1.level, "A4")
            self.assertEqual(d1.deliberation_level, "D0")
            self.assertTrue(d1.requires_user_confirmation)
            self.assertTrue(d1.should_skip_model_escalation)
            self.assertTrue(d1.continue_non_blocked_work)

            d2 = classify_autonomy_decision(
                decision_type="authorization",
                requires_authorization=True,
                has_authorization=False,
                autonomy_mode=mode,
            )
            self.assertEqual(d2.level, "A4")
            self.assertTrue(d2.should_skip_model_escalation)

    def test_deterministic_check_always_routes_to_a0(self) -> None:
        d = classify_autonomy_decision(
            decision_type="technical_choice",
            risk_level="high",
            deterministic_check_sufficient=True,
            material_uncertainty=True,
            autonomy_mode="conservative",
        )
        self.assertEqual(d.level, "A0")
        self.assertEqual(d.deliberation_level, "D0")
        self.assertFalse(d.requires_user_confirmation)
        self.assertTrue(d.should_skip_model_escalation)

    def test_business_rule_and_missing_intent_go_straight_to_a4(self) -> None:
        biz = classify_autonomy_decision(
            decision_type="business_rule",
            risk_level="medium",
            has_business_doc_evidence=False,
            autonomy_mode="autonomous",
        )
        self.assertEqual(biz.level, "A4")
        self.assertTrue(biz.should_skip_model_escalation)

        amb = classify_autonomy_decision(
            decision_type="requirement_ambiguity",
            risk_level="low",
            has_project_convention=False,
            has_business_doc_evidence=False,
            autonomy_mode="autonomous",
        )
        self.assertEqual(amb.level, "A4")

        conv = classify_autonomy_decision(
            decision_type="requirement_ambiguity",
            risk_level="low",
            reversible=True,
            has_project_convention=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(conv.level, "A1")
        self.assertFalse(conv.requires_user_confirmation)

    def test_uncertainty_and_architecture_tradeoffs_route_to_a2_and_a3(self) -> None:
        rev = classify_autonomy_decision(
            decision_type="technical_choice",
            risk_level="medium",
            reversible=True,
            material_uncertainty=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(rev.level, "A2")
        self.assertEqual(rev.deliberation_level, "D1")
        self.assertEqual(rev.recommended_roles, ["reviewer"])
        self.assertFalse(rev.requires_user_confirmation)
        self.assertIn("Independent check", rev.prompt_template)

        arch = classify_autonomy_decision(
            decision_type="architecture_tradeoff",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            existing_disagreement=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(arch.level, "A3")
        self.assertEqual(arch.deliberation_level, "D3")
        self.assertEqual(arch.recommended_roles, ["reviewer", "critic"])
        self.assertFalse(arch.requires_user_confirmation)

        arch_cons = classify_autonomy_decision(
            decision_type="architecture_tradeoff",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            autonomy_mode="conservative",
        )
        self.assertEqual(arch_cons.level, "A3")
        self.assertTrue(arch_cons.requires_user_confirmation)

    def test_policy_validation_and_routing_snapshot(self) -> None:
        pol = load_default_policy()
        pol["tunable"]["autonomy_mode"] = "autonomous"
        self.assertEqual(validate_policy(pol), [])

        bad = load_default_policy()
        bad["tunable"]["autonomy_mode"] = "reckless"
        self.assertTrue(validate_policy(bad))

        task = TaskSpec(
            task_id="t-snap",
            task_class="arch_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
        )
        dec = route_task(task, pol, available_models=["p1/a", "p2/b"])
        self.assertEqual(dec.decision_snapshot["autonomy"]["level"], "A3")
        self.assertEqual(dec.decision_snapshot["autonomy"]["autonomy_mode"], "autonomous")

        auto = decide_autonomy_for_task(task, pol["tunable"], deliberation_level="D2")
        self.assertEqual(auto.deliberation_level, "D2")

    def test_ledger_evolution_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ledger.sqlite3"
            active_path = root / "policies" / "active.json"
            snaps_dir = root / "snapshots"
            base = load_default_policy()
            base["version"] = "v1-base"
            base["status"] = "active"
            with Ledger(db_path) as ledger:
                ledger.save_policy_version("v1-base", None, "active", base)
                ledger.log_audit("policy_activated", "info", "init", payload={"version": "v1-base"})

                updated = update_policy_autonomy_mode(
                    ledger,
                    autonomy_mode="autonomous",
                    new_version="v2-auto",
                    active_path=active_path,
                    snapshots_dir=snaps_dir,
                    description="enable autonomous mode",
                )
                self.assertEqual(updated["tunable"]["autonomy_mode"], "autonomous")
                auth = ledger.get_authoritative_policy()
                self.assertIsNotNone(auth)
                self.assertEqual(auth["version"], "v2-auto")
                self.assertEqual(auth["policy"]["tunable"]["autonomy_mode"], "autonomous")

                with self.assertRaises(PolicyError):
                    update_policy_autonomy_mode(
                        ledger,
                        autonomy_mode="invalid",
                        new_version="v3-bad",
                        active_path=active_path,
                        snapshots_dir=snaps_dir,
                    )

                ledger.record_autonomy_decision({
                    "decision_id": "d1",
                    "task_id": "t1",
                    "decision_type": "technical_choice",
                    "autonomy_level": "A2",
                    "deliberation_level": "D1",
                    "autonomy_mode": "autonomous",
                    "decision_source": "independent_review",
                    "verification_type": "deterministic",
                    "outcome": "pass",
                    "user_override": False,
                    "model_ids": ["p1/reviewer"],
                })
                ledger.record_autonomy_decision({
                    "decision_id": "d2",
                    "task_id": "t2",
                    "decision_type": "authorization",
                    "autonomy_level": "A4",
                    "deliberation_level": "D0",
                    "autonomy_mode": "autonomous",
                    "decision_source": "human_confirmation",
                    "verification_type": "human",
                    "outcome": "pass",
                    "user_interruption": True,
                })
                stats = ledger.summarize_autonomy_decisions()
                self.assertEqual(stats["total_decisions"], 2)
                self.assertEqual(stats["by_level"]["A2"], 1)
                self.assertEqual(stats["by_level"]["A4"], 1)
                self.assertEqual(stats["user_interruption_rate"], 0.5)
                self.assertEqual(stats["autonomous_success_rate"], 1.0)
                self.assertEqual(stats["user_override_rate"], 0.0)
                self.assertEqual(stats["unauthorized_action_count"], 0)

    def test_cli_autonomy_flow_and_uninitialized_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Uninitialized read-only commands must work without creating a ledger.
            code, empty_stats = _run_cli("--data-dir", tmp, "autonomy", "stats")
            self.assertEqual(code, 0)
            self.assertEqual(empty_stats["total_decisions"], 0)

            code, dec = _run_cli(
                "--data-dir", tmp, "autonomy", "decide",
                "--models", "p1/a,p2/b",
                "--input", json.dumps({
                    "decision_type": "architecture_tradeoff",
                    "risk_level": "high",
                    "reversible": False,
                    "material_uncertainty": True,
                    "autonomy_mode": "autonomous",
                }),
            )
            self.assertEqual(code, 0)
            self.assertEqual(dec["level"], "A3")
            self.assertTrue(dec["suggested_models"])

            code, err = _run_cli(
                "--data-dir", tmp, "autonomy", "record",
                "--input", json.dumps({
                    "decision_type": "technical_choice",
                    "autonomy_level": "A1",
                    "decision_source": "main_agent",
                }),
            )
            self.assertEqual(code, 2)
            self.assertEqual(err["error"], "LedgerNotInitialized")

            # After init, set-autonomy-mode + record + stats work end-to-end.
            code, _ = _run_cli("--data-dir", tmp, "init")
            self.assertEqual(code, 0)
            code, upd = _run_cli(
                "--data-dir", tmp, "policy", "set-autonomy-mode",
                "--version", "v2-auto-cli",
                "--mode", "autonomous",
            )
            self.assertEqual(code, 0)
            self.assertEqual(upd["autonomy_mode"], "autonomous")

            code, rec = _run_cli(
                "--data-dir", tmp, "autonomy", "record",
                "--input", json.dumps({
                    "decision_id": "cli-d1",
                    "decision_type": "technical_choice",
                    "autonomy_level": "A1",
                    "decision_source": "main_agent",
                    "verification_type": "deterministic",
                    "outcome": "pass",
                }),
            )
            self.assertEqual(code, 0)
            self.assertEqual(rec["decision_id"], "cli-d1")

            code, stats = _run_cli("--data-dir", tmp, "autonomy", "stats")
            self.assertEqual(code, 0)
            self.assertEqual(stats["total_decisions"], 1)
            self.assertEqual(stats["autonomous_success_rate"], 1.0)

    def test_build_autonomy_stats_empty_and_unauthorized_counter(self) -> None:
        empty = build_autonomy_stats([])
        self.assertEqual(empty["total_decisions"], 0)
        self.assertIsNone(empty["autonomous_success_rate"])
        flagged = build_autonomy_stats([
            {"autonomy_level": "A1", "unauthorized_action": True, "outcome": "fail", "verification_type": "human"}
        ])
        self.assertEqual(flagged["unauthorized_action_count"], 1)
        self.assertEqual(flagged["autonomous_success_rate"], 0.0)
        self.assertEqual(flagged["rework_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
