from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cost_aware_router.deliberation import decide_deliberation_level
from cost_aware_router.evaluation import compare_experiment_groups, compute_net_evolution_benefit
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "deliberation_fixtures.json"


class TestProtocolRegressions(unittest.TestCase):
    def test_deliberation_fixture_cases(self) -> None:
        data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        for case in data["cases"]:
            with self.subTest(case=case["id"]):
                task = TaskSpec(**case["task"])
                plan = decide_deliberation_level(task)
                self.assertEqual(plan.level, case["expected_level"], case["description"])
                self.assertEqual(plan.roles, case["expected_roles"], case["description"])

    def test_abcd_experiment_comparison_flags_unhelpful_cross_exam(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                # Group C (independent panel) beats Group D (cross-exam with negative flip).
                specs = [
                    ("A", "pass", 0.10, False),
                    ("B", "pass", 0.18, False),
                    ("C", "pass", 0.24, False),
                    ("C", "pass", 0.24, False),
                    ("D", "pass", 0.36, False),
                    ("D", "fail", 0.36, True),
                ]
                for idx, (grp, status, cost, neg_flip) in enumerate(specs):
                    tid = f"exp_{grp}_{idx}"
                    ledger.record_task(
                        task_id=tid,
                        task_class="arch_decision",
                        risk_level="high",
                        reversible=False,
                        mode="quality",
                        budget_mode="controlled",
                        max_calls=8,
                        policy_version="v1",
                        system_mode="observe",
                    )
                    ledger.record_call(
                        call_id=f"c_{idx}",
                        task_id=tid,
                        role="reviewer",
                        phase="phase1",
                        model_id="m1",
                        status="completed",
                        cost_usd=cost,
                    )
                    ledger.record_outcome(
                        task_id=tid,
                        status=status,
                        verification_type="deterministic",
                        negative_flip=neg_flip,
                        experiment_group=grp,
                    )

                report = compare_experiment_groups(ledger)
                self.assertAlmostEqual(report["D_vs_C_delta"], -0.5)
                self.assertEqual(
                    report["recommendation"],
                    "reduce_cross_examination_prefer_independent_panel_C",
                )
                self.assertAlmostEqual(report["groups"]["C"]["cost_per_successful_task_usd"], 0.24)
                self.assertAlmostEqual(report["groups"]["D"]["negative_flip_rate"], 0.5)

                net = compute_net_evolution_benefit(
                    avoided_execution_cost_usd=0.5,
                    experiment_cost_usd=1.2,
                    evolution_cost_usd=0.3,
                )
                self.assertAlmostEqual(net["net_monetary_benefit_usd"], -1.0)


if __name__ == "__main__":
    unittest.main()
