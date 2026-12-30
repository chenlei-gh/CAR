"""Unit tests for tunable.role_denylist enforcement across policy, routing, scheduler, evolution, and CLI."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cost_aware_router.cli import _build_model_rankings
from cost_aware_router.evolution import update_policy_role_denylist
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import (
    PolicyError,
    build_role_denylist,
    load_default_policy,
    validate_policy,
    validate_role_denylist,
)
from cost_aware_router.routing import route_task
from cost_aware_router.scheduler import plan_assignment


def _make_policy_with_denylist(denylist: dict, *, tiers: dict | None = None) -> dict:
    pol = load_default_policy()
    pol["tunable"]["model_tiers"] = tiers or {
        "flagship": ["p1/expensive-a", "p2/expensive-b"],
        "balanced": ["p3/mid-coder"],
        "fast": ["p4/fast-helper"],
    }
    pol["tunable"]["role_denylist"] = denylist
    return pol


class RoleDenylistTest(unittest.TestCase):
    def test_validate_role_denylist_accepts_valid_and_rejects_invalid(self) -> None:
        self.assertEqual(
            validate_role_denylist({"p1/expensive-a": ["executor"], "p2/expensive-b": ["executor"]}),
            [],
        )
        self.assertTrue(validate_role_denylist(["not-a-dict"]))
        self.assertTrue(validate_role_denylist({"": ["executor"]}))
        self.assertTrue(validate_role_denylist({"m": "executor"}))
        self.assertTrue(validate_role_denylist({"m": ["nonexistent_role"]}))

        pol = _make_policy_with_denylist({"p1/expensive-a": ["executor"]})
        self.assertEqual(validate_policy(pol), [])

        bad_pol = _make_policy_with_denylist({"p1/expensive-a": ["bogus"]})
        self.assertTrue(validate_policy(bad_pol))

        self.assertEqual(
            build_role_denylist({"role_denylist": {"p1/a": ["executor", "executor"]}}),
            {"p1/a": ("executor",)},
        )

    def test_routing_blocks_denied_models_for_executor_even_on_high_risk(self) -> None:
        pol = _make_policy_with_denylist(
            {"p1/expensive-a": ["executor"], "p2/expensive-b": ["executor"]}
        )
        candidates = ["p1/expensive-a", "p2/expensive-b", "p3/mid-coder", "p4/fast-helper"]
        task = TaskSpec(
            task_id="t-refactor",
            task_class="refactor_large",
            risk_level="high",
            reversible=True,
            side_effect_level="reversible_write",
            material_uncertainty=False,
            independent_subtasks=2,
            non_overlapping_writes=True,
        )
        decision = route_task(task, pol, available_models=candidates)
        self.assertIn("executor", decision.roles)
        for role, model_id in zip(decision.roles, decision.selected_models):
            if role == "executor":
                self.assertNotIn(model_id, ("p1/expensive-a", "p2/expensive-b"))
        self.assertTrue(any("role_denylist" in w for w in decision.warnings))

    def test_routing_keeps_denied_executor_models_eligible_for_deliberation(self) -> None:
        pol = _make_policy_with_denylist(
            {"p1/expensive-a": ["executor"], "p2/expensive-b": ["executor"]}
        )
        candidates = ["p1/expensive-a", "p2/expensive-b", "p3/mid-coder", "p4/fast-helper"]
        task = TaskSpec(
            task_id="t-arch",
            task_class="arch_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
        )
        decision = route_task(task, pol, available_models=candidates)
        self.assertEqual(decision.deliberation_level, "D2")
        self.assertEqual(set(decision.roles), {"reviewer", "critic"})
        self.assertEqual(set(decision.selected_models), {"p1/expensive-a", "p2/expensive-b"})

    def test_routing_leaves_executor_unfilled_when_all_candidates_denied(self) -> None:
        pol = _make_policy_with_denylist(
            {"p1/expensive-a": ["executor"], "p2/expensive-b": ["executor"]}
        )
        task = TaskSpec(
            task_id="t-all-denied",
            task_class="parallel_modules",
            risk_level="medium",
            reversible=True,
            side_effect_level="reversible_write",
            independent_subtasks=2,
            non_overlapping_writes=True,
        )
        decision = route_task(task, pol, available_models=["p1/expensive-a", "p2/expensive-b"])
        self.assertIn("executor", decision.roles)
        self.assertEqual(decision.selected_models, [])
        self.assertTrue(any("leaving slot unfilled" in w for w in decision.warnings))

    def test_routing_keeps_other_roles_when_only_executor_slot_unfillable(self) -> None:
        pol = _make_policy_with_denylist(
            {"p1/expensive-a": ["executor"], "p2/expensive-b": ["executor"]}
        )
        task = TaskSpec(
            task_id="t-mixed",
            task_class="refactor_large",
            risk_level="high",
            reversible=True,
            side_effect_level="reversible_write",
            material_uncertainty=False,
            independent_subtasks=2,
            non_overlapping_writes=True,
        )
        decision = route_task(task, pol, available_models=["p1/expensive-a", "p2/expensive-b"])
        self.assertIn("executor", decision.roles)
        self.assertIn("reviewer", decision.roles)
        self.assertTrue(decision.selected_models)
        self.assertTrue(any("leaving slot unfilled" in w for w in decision.warnings))

    def test_scheduler_enforces_role_denylist(self) -> None:
        pol = _make_policy_with_denylist({"p1/expensive-a": ["executor"]})
        task = TaskSpec(
            task_id="t-sched",
            task_class="parallel_modules",
            risk_level="low",
            reversible=True,
            side_effect_level="reversible_write",
        )
        plan = plan_assignment(
            roles=["executor", "reviewer"],
            candidates=["p1/expensive-a", "p3/mid-coder"],
            profiles={},
            task=task,
            policy=pol,
            rng_seed=1,
        )
        exec_assignment = plan["assignments"][0]
        self.assertEqual(exec_assignment["selected_model"], "p3/mid-coder")
        self.assertEqual(
            exec_assignment["excluded_role_candidates"].get("p1/expensive-a"),
            "role_denied:executor",
        )

    def test_update_policy_role_denylist_persists_and_is_authoritative(self) -> None:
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
                updated = update_policy_role_denylist(
                    ledger,
                    role_denylist={"nonelinear/claude-fable-5.2": ["executor", "executor"]},
                    new_version="v2-deny",
                    active_path=active_path,
                    snapshots_dir=snaps_dir,
                    description="forbid fable executor",
                )
                self.assertEqual(
                    updated["tunable"]["role_denylist"],
                    {"nonelinear/claude-fable-5.2": ["executor"]},
                )
                auth = ledger.get_authoritative_policy()
                self.assertIsNotNone(auth)
                self.assertEqual(auth["version"], "v2-deny")
                self.assertEqual(
                    auth["policy"]["tunable"]["role_denylist"],
                    {"nonelinear/claude-fable-5.2": ["executor"]},
                )
                self.assertTrue(active_path.exists())
                disk = json.loads(active_path.read_text(encoding="utf-8"))
                self.assertEqual(disk["version"], "v2-deny")
                with self.assertRaises(PolicyError):
                    update_policy_role_denylist(
                        ledger,
                        role_denylist={"bad": ["invalid_role"]},
                        new_version="v3-bad",
                        active_path=active_path,
                        snapshots_dir=snaps_dir,
                    )

    def test_build_model_rankings_exposes_tier_and_denied_roles(self) -> None:
        report = _build_model_rankings(
            profiles={},
            health={},
            pricing={"version": "p1", "models": {"p1/expensive-a": {"input_per_1m_usd": 8.0, "output_per_1m_usd": 40.0}}},
            available_models=["p1/expensive-a", "p3/mid-coder"],
            ref_input_tokens=1000,
            ref_output_tokens=1000,
            model_tiers={"flagship": ["p1/expensive-a"], "balanced": ["p3/mid-coder"], "fast": []},
            role_denylist={"p1/expensive-a": ["executor"]},
        )
        self.assertEqual(report["role_denylist"], {"p1/expensive-a": ["executor"]})
        by_id = {row["model_id"]: row for row in report["models"]}
        self.assertEqual(by_id["p1/expensive-a"]["tier"], "flagship")
        self.assertEqual(by_id["p1/expensive-a"]["denied_roles"], ["executor"])
        self.assertEqual(by_id["p3/mid-coder"]["tier"], "balanced")
        self.assertEqual(by_id["p3/mid-coder"]["denied_roles"], [])


if __name__ == "__main__":
    unittest.main()
