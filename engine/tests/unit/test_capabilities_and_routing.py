from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cost_aware_router.capabilities import build_capability_profiles, infer_model_family
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import PolicyError, build_candidate_policy, load_default_policy
from cost_aware_router.routing import compare_shadow_policies, route_task


class TestCapabilitiesAndRouting(unittest.TestCase):
    def test_stage_level_attribution_and_drift_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                # 25 tasks where model-a starts flawed, model-b catches defect, model-c fixes.
                for i in range(25):
                    tid = f"t_{i}"
                    ledger.record_task(
                        task_id=tid,
                        task_class="complex_bugfix",
                        risk_level="medium",
                        reversible=True,
                        mode="auto",
                        budget_mode="controlled",
                        max_calls=8,
                        policy_version="v1",
                        system_mode="assist",
                    )
                    ledger.record_call(f"ca_{i}", tid, "executor", "initial", "model-a", "completed")
                    ledger.record_call(f"cb_{i}", tid, "reviewer", "review", "model-b", "completed")
                    ledger.record_call(f"cc_{i}", tid, "executor", "fix", "model-c", "completed")
                    ledger.record_outcome(tid, status="pass", verification_type="deterministic")
                    ledger.record_attribution(tid, "pa", "executor", "model-a", "initial_flawed")
                    ledger.record_attribution(tid, "pb", "reviewer", "model-b", "caught_defect")
                    ledger.record_attribution(tid, "pc", "executor", "model-c", "fixed_defect")

                profiles = build_capability_profiles(ledger, min_samples=20)
                self.assertEqual(profiles["model-a"]["calibration_status"], "calibrated")
                self.assertAlmostEqual(profiles["model-a"]["weighted_success_rate"], 0.0)
                self.assertAlmostEqual(profiles["model-b"]["weighted_success_rate"], 1.0)
                self.assertAlmostEqual(profiles["model-c"]["weighted_success_rate"], 1.0)

                # Unverified model-only task MUST NOT alter calibrated stats
                ledger.record_task(
                    task_id="t_unv",
                    task_class="complex_bugfix",
                    risk_level="low",
                    reversible=True,
                    mode="auto",
                    budget_mode="controlled",
                    max_calls=4,
                    policy_version="v1",
                    system_mode="assist",
                )
                ledger.record_outcome("t_unv", status="pass", verification_type="model_only")
                ledger.record_attribution("t_unv", "pa", "executor", "model-a", "initial_correct")
                profiles2 = build_capability_profiles(ledger, min_samples=20)
                self.assertEqual(profiles2["model-a"]["verified_attribution_samples"], 25)

    def test_drift_excludes_model_on_high_risk_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for i in range(20):
                    tid = f"d_{i}"
                    ledger.record_task(
                        task_id=tid,
                        task_class="arch_decision",
                        risk_level="high",
                        reversible=False,
                        mode="quality",
                        budget_mode="controlled",
                        max_calls=6,
                        policy_version="v1",
                        system_mode="assist",
                    )
                    ledger.record_outcome(tid, status="pass", verification_type="deterministic")
                    contrib = "initial_correct" if i < 10 else "initial_flawed"
                    ledger.record_attribution(tid, "p1", "reviewer", "nonelinear/gpt-x", contrib)

                profiles = build_capability_profiles(
                    ledger, min_samples=15, drift_window_size=10, drift_drop_threshold=0.25
                )
                self.assertTrue(profiles["nonelinear/gpt-x"]["drift_detected"])
                self.assertEqual(profiles["nonelinear/gpt-x"]["calibration_status"], "drifted")

                policy = load_default_policy()
                policy["system_mode"] = "assist"
                policy["tunable"]["min_samples_for_model_preference"] = 15
                task = TaskSpec(
                    task_id="hr_1",
                    task_class="high_impact_decision",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                dec = route_task(
                    task,
                    policy,
                    available_models=["nonelinear/gpt-x", "nonelinear/claude-y", "nonelinear/qwen-z"],
                    ledger=ledger,
                )
                self.assertIn("nonelinear/gpt-x", dec.excluded_models)
                self.assertNotIn("nonelinear/gpt-x", dec.selected_models)

    def test_fast_path_and_overlapping_write_guard_and_family_diversity(self) -> None:
        policy = load_default_policy()
        simple = TaskSpec(task_id="s1", task_class="simple_qa", risk_level="low", reversible=True)
        dec_s = route_task(simple, policy, available_models=["a", "b"])
        self.assertTrue(dec_s.fast_path)
        self.assertEqual(dec_s.execution_path, "L0")
        self.assertEqual(dec_s.roles, [])

        overlap = TaskSpec(
            task_id="ov1",
            task_class="parallel_modules",
            risk_level="medium",
            independent_subtasks=3,
            non_overlapping_writes=False,
        )
        dec_ov = route_task(overlap, policy, available_models=["nonelinear/claude-1", "nonelinear/gpt-1"])
        self.assertNotIn("executor", dec_ov.roles)
        self.assertTrue(any("Overlapping write scope" in w for w in dec_ov.warnings))

        arch = TaskSpec(
            task_id="ar1",
            task_class="arch_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
        )
        dec_ar = route_task(
            arch,
            policy,
            available_models=["p/claude-a", "p/claude-b", "p/qwen-a"],
        )
        self.assertEqual(dec_ar.deliberation_level, "D2")
        self.assertEqual(len(dec_ar.selected_models), 2)
        self.assertIn("p/qwen-a", dec_ar.selected_models)
        self.assertEqual(
            len({infer_model_family(m) for m in dec_ar.selected_models}), 2
        )

    def test_shadow_comparison_reports_diffs(self) -> None:
        base = load_default_policy()
        # Frozen safety rule cannot be weakened via tunable updates.
        with self.assertRaises(PolicyError):
            build_candidate_policy(
                base,
                "v2_bad",
                {"high_impact_irreversible_triggers_d2": False},
                "illegal safety weakening",
            )

        cand = build_candidate_policy(
            base,
            "v2",
            {"default_max_concurrent_subagents": 2},
            "cap concurrent subagents to 2",
        )
        task = TaskSpec(
            task_id="sh1",
            task_class="parallel_modules",
            risk_level="medium",
            reversible=True,
            mode="auto",
            independent_subtasks=3,
            non_overlapping_writes=True,
            # Executor expansion is only planned for write-authorized tasks.
            side_effect_level="reversible_write",
        )
        cmp_res = compare_shadow_policies(
            task, base, cand, available_models=["p/claude-1", "p/qwen-1", "p/gpt-1"]
        )
        self.assertTrue(cmp_res["differs"])
        self.assertIn("roles:", cmp_res["diff_summary"])

        # Deterministic shadow comparison: repeated call without explicit seed yields identical result.
        cmp_res2 = compare_shadow_policies(
            task, base, cand, available_models=["p/claude-1", "p/qwen-1", "p/gpt-1"]
        )
        self.assertEqual(cmp_res["diff_summary"], cmp_res2["diff_summary"])

    def test_strict_route_preflight_checks_all_planned_calls_and_clamps_budget_cap(self) -> None:
        policy = load_default_policy()
        policy["pricing"] = {
            "version": "2026-12-test",
            "models": {
                "p/claude-a": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 20.0},
                "p/qwen-b": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 20.0},
            },
        }

        # Budget exceeding frozen max_budget_usd_cap must be clamped with warning.
        over_cap_task = TaskSpec(
            task_id="cap_clamp",
            task_class="simple_edit",
            risk_level="low",
            reversible=True,
            budget_mode="strict",
            task_budget_usd=999.0,
        )
        dec_cap = route_task(over_cap_task, policy, available_models=["p/claude-a"])
        self.assertEqual(
            dec_cap.budget_plan["task_budget_usd"],
            float(policy["frozen_guardrails"]["max_budget_usd_cap"]),
        )
        self.assertTrue(any("clamped" in w for w in dec_cap.warnings))

        # Two planned D2 calls: each call upper bound = (10k*5 + 2k*20)/1e6 = 0.09 USD.
        # Single call fits in 0.12 USD, but cumulative 2 calls (0.18 USD) exceeds 0.12 USD -> must block!
        strict_panel = TaskSpec(
            task_id="strict_d2",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            budget_mode="strict",
            task_budget_usd=0.12,
            max_input_tokens_per_call=10_000,
            max_output_tokens_per_call=2_000,
        )
        dec_block = route_task(strict_panel, policy, available_models=["p/claude-a", "p/qwen-b"])
        self.assertFalse(dec_block.budget_plan["strict_preflight_allowed"])
        self.assertIn("strict budget exceeded", dec_block.budget_plan["strict_preflight_reason"])
        self.assertTrue(any("Strict budget preflight blocked" in w for w in dec_block.warnings))

        # With sufficient budget (0.20 >= 0.18), both planned calls pass preflight.
        strict_panel_ok = TaskSpec(
            task_id="strict_d2_ok",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            budget_mode="strict",
            task_budget_usd=0.20,
            max_input_tokens_per_call=10_000,
            max_output_tokens_per_call=2_000,
        )
        dec_ok = route_task(strict_panel_ok, policy, available_models=["p/claude-a", "p/qwen-b"])
        self.assertEqual(dec_ok.execution_path, "L3")
        self.assertTrue(dec_ok.budget_plan["strict_preflight_allowed"])
        self.assertAlmostEqual(dec_ok.budget_plan["strict_preflight_estimated_total_usd"], 0.18)

    def test_route_budget_plan_exposes_delegation_and_retry_tunables(self) -> None:
        policy = load_default_policy()
        task = TaskSpec(task_id="tun_1", task_class="standard_bugfix", risk_level="medium")
        dec = route_task(task, policy, available_models=["p/claude-a"])
        bp = dec.budget_plan
        self.assertEqual(bp["max_delegation_depth"], policy["frozen_guardrails"]["max_delegation_depth"])
        self.assertEqual(bp["max_retries_per_subtask"], policy["tunable"]["default_max_retries_per_subtask"])
        self.assertEqual(bp["max_escalations_per_task"], policy["tunable"]["default_max_escalations_per_task"])
        self.assertEqual(
            bp["action_convergence_skips_cross_exam"],
            policy["tunable"]["action_convergence_skips_cross_exam"],
        )


if __name__ == "__main__":
    unittest.main()
