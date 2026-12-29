"""Regression tests for proactive parallel phase planning in routing.py.

Invariants that must hold under every expansion:
- mandatory deliberation (D-level + reviewer/critic/verifier roles) is never dropped;
- concurrency cap (max_concurrent_subagents) is never exceeded;
- strict budget preflight still covers every planned call (expansion can block, never bypass);
- read-only tasks never gain executors; research splits into read-only researchers only;
- the independent verification phase is preserved after the parallel worker phase.
"""

from __future__ import annotations

import copy
import unittest
from typing import Dict

from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import PolicyError, build_candidate_policy, load_default_policy, validate_policy
from cost_aware_router.routing import route_task

MODELS = ["p/claude-1", "p/qwen-1", "p/gpt-1", "p/llama-1"]


def _write_task(task_class: str, subtasks: int, **overrides) -> TaskSpec:
    kwargs = dict(
        task_id=f"pp_{task_class}_{subtasks}",
        task_class=task_class,
        risk_level="medium",
        reversible=True,
        independent_subtasks=subtasks,
        non_overlapping_writes=True,
        side_effect_level="reversible_write",
    )
    kwargs.update(overrides)
    return TaskSpec(**kwargs)


class TestParallelExecutorExpansion(unittest.TestCase):
    def test_refactor_large_expands_to_independent_subtasks_and_keeps_reviewer_last(self) -> None:
        policy = load_default_policy()
        dec = route_task(_write_task("refactor_large", 3), policy, available_models=MODELS)
        # Worker phase = 3 (fits the cap); reviewer runs in its own sequential phase after it.
        self.assertEqual(dec.roles, ["executor", "executor", "executor", "reviewer"])
        self.assertEqual(dec.execution_path, "L3")
        self.assertEqual(dec.deliberation_level, "D0")
        pp = dec.phase_plan
        self.assertEqual(pp["status"], "expanded")
        self.assertEqual(pp["strategy"], "parallel_executors")
        self.assertEqual(pp["worker_role"], "executor")
        self.assertEqual(pp["worker_count"], 3)
        self.assertTrue(pp["expanded"])
        self.assertTrue(pp["parallel"])
        self.assertIsNone(pp["limited_by"])
        self.assertEqual(pp["phases"][0]["phase"], "parallel_work")
        self.assertEqual(pp["phases"][0]["count"], 3)
        self.assertTrue(pp["phases"][0]["parallel"])
        self.assertFalse(pp["phases"][0]["read_only"])
        self.assertEqual(pp["phases"][-1]["phase"], "independent_verification")
        self.assertEqual(pp["phases"][-1]["roles"], ["reviewer"])
        self.assertEqual(dec.budget_plan["planned_subagent_calls"], 4)
        self.assertEqual(dec.budget_plan["sequential_phases"], 2)
        self.assertEqual(len(dec.selected_models), 4)
        self.assertEqual(dec.roles[-1], "reviewer")

    def test_complex_bugfix_gains_executors_and_keeps_reviewer(self) -> None:
        policy = load_default_policy()
        dec = route_task(_write_task("complex_bugfix", 2), policy, available_models=MODELS[:3])
        self.assertEqual(dec.roles, ["executor", "executor", "reviewer"])
        self.assertEqual(dec.phase_plan["worker_count"], 2)
        self.assertEqual(dec.phase_plan["baseline_worker_count"], 0)
        self.assertTrue(dec.phase_plan["expanded"])

    def test_parallel_modules_baseline_expansion_preserved(self) -> None:
        policy = load_default_policy()
        dec = route_task(_write_task("parallel_modules", 2), policy, available_models=MODELS[:2])
        self.assertEqual(dec.roles, ["executor", "executor"])
        self.assertEqual(dec.phase_plan["status"], "expanded")
        self.assertEqual(dec.phase_plan["worker_count"], 2)
        self.assertFalse(dec.phase_plan["expanded"])  # same as role_defaults baseline (2 executors)

    def test_single_subtask_does_not_expand(self) -> None:
        policy = load_default_policy()
        dec = route_task(_write_task("refactor_large", 1), policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["executor", "reviewer"])
        self.assertEqual(dec.phase_plan["status"], "not_applicable")
        self.assertIn("independent_subtasks < 2", dec.phase_plan["withheld_reason"])
        # not_applicable still gets a phase layout so roles == flatten(phases) everywhere.
        self.assertEqual([r for p in dec.phase_plan["phases"] for r in p["roles"]], dec.roles)
        self.assertFalse(dec.phase_plan["parallel"])

    def test_research_splits_into_read_only_researchers_never_executors(self) -> None:
        policy = load_default_policy()
        # Default research task is read-only: no write authorization needed for researchers.
        research = TaskSpec(
            task_id="pp_research_3",
            task_class="research",
            risk_level="low",
            reversible=True,
            independent_subtasks=3,
            non_overlapping_writes=True,
            side_effect_level="read_only",
        )
        dec = route_task(research, policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["researcher", "researcher", "researcher"])
        self.assertNotIn("executor", dec.roles)
        pp = dec.phase_plan
        self.assertEqual(pp["status"], "expanded")
        self.assertEqual(pp["strategy"], "parallel_researchers")
        self.assertTrue(pp["phases"][0]["read_only"])
        self.assertFalse(pp["write_authorized"])

        # Even a write-level research task only ever yields researchers.
        dec_w = route_task(
            TaskSpec(**{**research.to_dict(), "task_id": "pp_research_w", "side_effect_level": "reversible_write"}),
            policy,
            available_models=MODELS,
        )
        self.assertEqual(dec_w.roles, ["researcher", "researcher", "researcher"])

    def test_research_with_deliberation_keeps_reviewer_as_verification_phase(self) -> None:
        policy = load_default_policy()
        research = TaskSpec(
            task_id="pp_research_d1",
            task_class="research",
            risk_level="medium",
            reversible=True,
            material_uncertainty=True,
            independent_subtasks=3,
            non_overlapping_writes=True,
            side_effect_level="read_only",
        )
        dec = route_task(research, policy, available_models=MODELS)
        self.assertEqual(dec.deliberation_level, "D1")
        # Worker phase holds all 3 researchers; the reviewer gets its own phase.
        self.assertEqual(dec.roles, ["researcher", "researcher", "researcher", "reviewer"])
        self.assertEqual(dec.phase_plan["phases"][0]["count"], 3)
        self.assertEqual(dec.phase_plan["phases"][-1]["roles"], ["reviewer"])


class TestParallelPhaseGates(unittest.TestCase):
    def test_read_only_task_never_gets_executors_on_any_path(self) -> None:
        policy = load_default_policy()
        expected = {"refactor_large": ["reviewer"], "complex_bugfix": ["reviewer"], "parallel_modules": []}
        gate_action = {
            "refactor_large": "removed_all_executors",  # static default has 1 executor
            "complex_bugfix": "none",  # baseline is reviewer-only: nothing to strip
            "parallel_modules": "removed_all_executors",  # static default has 2 executors
        }
        for cls, exp in expected.items():
            task = _write_task(cls, 3, task_id=f"pp_ro_{cls}", side_effect_level="read_only")
            dec = route_task(task, policy, available_models=MODELS)
            self.assertEqual(dec.roles, exp, cls)
            self.assertEqual(dec.phase_plan["status"], "withheld", cls)
            self.assertFalse(dec.phase_plan["write_authorized"], cls)
            self.assertEqual(dec.phase_plan["write_role_gate"]["action"], gate_action[cls], cls)
        self.assertTrue(any("Removed 1 executor role" in w for w in route_task(
            _write_task("refactor_large", 3, task_id="pp_ro_w", side_effect_level="read_only"), policy, available_models=MODELS
        ).warnings))

        # Static role_defaults path with planning switched off must also strip executors.
        off = load_default_policy()
        off["tunable"]["parallel_phase_planning_enabled"] = False
        dec_off = route_task(
            _write_task("parallel_modules", 3, task_id="pp_ro_off", side_effect_level="read_only"),
            off,
            available_models=MODELS,
        )
        self.assertEqual(dec_off.roles, [])
        self.assertEqual(dec_off.execution_path, "L1")
        self.assertEqual(dec_off.phase_plan["status"], "off")
        self.assertEqual(dec_off.phase_plan["write_role_gate"]["action"], "removed_all_executors")

    def test_external_write_and_destructive_fail_closed(self) -> None:
        policy = load_default_policy()
        for level in ("external_write", "destructive"):
            task = _write_task("refactor_large", 3, task_id=f"pp_xw_{level}", side_effect_level=level)
            dec = route_task(task, policy, available_models=MODELS)
            self.assertEqual(dec.roles, ["reviewer"], level)
            self.assertEqual(dec.phase_plan["status"], "withheld", level)
            self.assertEqual(dec.phase_plan["write_role_gate"]["action"], "removed_all_executors", level)
            # Pre-existing authorization gate is untouched.
            self.assertTrue(dec.requires_authorization, level)

    def test_irreversible_write_is_not_authorized(self) -> None:
        policy = load_default_policy()
        dec = route_task(_write_task("refactor_large", 3, reversible=False), policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["reviewer"])
        self.assertEqual(dec.phase_plan["status"], "withheld")
        self.assertFalse(dec.phase_plan["write_authorized"])

    def test_explicit_overlap_declaration_never_expands_and_keeps_required_roles(self) -> None:
        policy = load_default_policy()
        overlap = _write_task("refactor_large", 3, task_id="pp_overlap_rf", non_overlapping_writes=False)
        dec = route_task(overlap, policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["reviewer"])
        self.assertEqual(dec.phase_plan["status"], "withheld")
        self.assertIn("overlap declared", dec.phase_plan["withheld_reason"])
        self.assertTrue(any("Overlapping write scope" in w for w in dec.warnings))

        overlap_pm = _write_task("parallel_modules", 3, task_id="pp_overlap_pm", non_overlapping_writes=False)
        dec_pm = route_task(overlap_pm, policy, available_models=MODELS)
        self.assertEqual(dec_pm.roles, [])
        self.assertEqual(dec_pm.execution_path, "L1")
        self.assertEqual(dec_pm.phase_plan["status"], "withheld")

        # Declared overlap never drops a deliberation-required reviewer (parallel_modules D1).
        overlap_d1 = _write_task(
            "parallel_modules", 3, task_id="pp_overlap_d1", non_overlapping_writes=False,
            risk_level="high", material_uncertainty=True,
        )
        dec_d1 = route_task(overlap_d1, policy, available_models=MODELS)
        self.assertEqual(dec_d1.deliberation_level, "D1")
        self.assertEqual(dec_d1.roles, ["reviewer"])

    def test_undeclared_non_overlapping_writes_needs_explicit_confirmation(self) -> None:
        policy = load_default_policy()
        # TaskSpec default is None (undeclared): no proactive expansion, no spurious overlap warning.
        self.assertIsNone(TaskSpec(task_id="x", task_class="refactor_large").non_overlapping_writes)
        undeclared = _write_task("refactor_large", 3, task_id="pp_undeclared", non_overlapping_writes=None)
        dec = route_task(undeclared, policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["executor", "reviewer"])
        self.assertEqual(dec.phase_plan["status"], "withheld")
        self.assertFalse(dec.phase_plan["non_overlapping_writes_confirmed"])
        self.assertIsNone(dec.phase_plan["non_overlapping_writes"])
        self.assertIn("undeclared", dec.phase_plan["withheld_reason"])
        self.assertTrue(any("not explicitly confirmed" in w for w in dec.warnings))
        self.assertFalse(any("Overlapping write scope" in w for w in dec.warnings))

        # Static parallel executors (role_defaults) without explicit confirmation collapse to one.
        pm = _write_task("parallel_modules", 3, task_id="pm_undeclared", non_overlapping_writes=None)
        dec_pm = route_task(pm, policy, available_models=MODELS)
        self.assertEqual(dec_pm.roles, ["executor"])
        self.assertEqual(dec_pm.phase_plan["write_role_gate"]["action"], "collapsed_to_single_executor")
        self.assertTrue(any("collapsed 2 executors to 1" in w for w in dec_pm.warnings))

        # With the switch off the collapse still applies (all paths).
        off = load_default_policy()
        off["tunable"]["parallel_phase_planning_enabled"] = False
        dec_off = route_task(pm, off, available_models=MODELS)
        self.assertEqual(dec_off.roles, ["executor"])
        self.assertEqual(dec_off.phase_plan["write_role_gate"]["action"], "collapsed_to_single_executor")

        # CLI default is also undeclared (safe).
        from cost_aware_router.cli import _task_from_dict

        self.assertIsNone(_task_from_dict({"task_id": "c1", "task_class": "refactor_large"}).non_overlapping_writes)
        self.assertIs(
            _task_from_dict({"task_id": "c2", "non_overlapping_writes": True}).non_overlapping_writes, True
        )
        self.assertIs(
            _task_from_dict({"task_id": "c3", "non_overlapping_writes": "false"}).non_overlapping_writes, False
        )

    def test_research_needs_no_write_declaration(self) -> None:
        policy = load_default_policy()
        for declared in (None, False, True):
            rs = TaskSpec(
                task_id=f"pp_rs_decl_{declared}",
                task_class="research",
                risk_level="low",
                reversible=True,
                independent_subtasks=3,
                non_overlapping_writes=declared,
            )
            dec = route_task(rs, policy, available_models=MODELS)
            self.assertEqual(dec.roles, ["researcher", "researcher", "researcher"], declared)
            self.assertEqual(dec.phase_plan["status"], "expanded", declared)
            self.assertNotIn("executor", dec.roles, declared)
            self.assertFalse(any("Overlapping write scope" in w for w in dec.warnings), declared)

    def test_switch_off_keeps_baseline_roles(self) -> None:
        policy = load_default_policy()
        policy["tunable"]["parallel_phase_planning_enabled"] = False
        dec = route_task(_write_task("refactor_large", 3, task_id="pp_off_rf"), policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["executor", "reviewer"])
        self.assertEqual(dec.phase_plan["status"], "off")
        self.assertFalse(dec.phase_plan["enabled"])
        self.assertTrue(any("disabled by policy" in w for w in dec.warnings))

        dec_pm = route_task(_write_task("parallel_modules", 3, task_id="pp_off_pm"), policy, available_models=MODELS)
        self.assertEqual(dec_pm.roles, ["executor", "executor"])
        self.assertEqual(dec_pm.phase_plan["status"], "off")

        dec_rs = route_task(
            TaskSpec(task_id="pp_off_rs", task_class="research", risk_level="low", independent_subtasks=3),
            policy,
            available_models=MODELS,
        )
        self.assertEqual(dec_rs.roles, ["researcher"])
        self.assertEqual(dec_rs.phase_plan["status"], "off")

    def test_ineligible_class_is_not_expanded(self) -> None:
        policy = load_default_policy()
        for cls in ("standard_bugfix", "arch_decision", "high_impact_decision", "conflict_resolution", "simple_edit"):
            task = _write_task(cls, 3, task_id=f"pp_na_{cls}", risk_level="high", reversible=False,
                               material_uncertainty=True)
            dec = route_task(task, policy, available_models=MODELS)
            self.assertEqual(dec.phase_plan["status"], "not_applicable", cls)
            self.assertIn("not eligible", dec.phase_plan["withheld_reason"], cls)
            self.assertFalse(dec.phase_plan["parallel"], cls)
            self.assertEqual([r for p in dec.phase_plan["phases"] for r in p["roles"]], dec.roles, cls)
        # Deliberation-driven plan for high-impact decisions is untouched.
        dec = route_task(
            _write_task("high_impact_decision", 3, task_id="pp_na_hid", risk_level="high", reversible=False,
                        material_uncertainty=True),
            policy,
            available_models=MODELS,
        )
        self.assertEqual(dec.deliberation_level, "D2")
        self.assertEqual(dec.roles, ["reviewer", "critic"])

    def test_fast_path_has_empty_phase_plan(self) -> None:
        policy = load_default_policy()
        dec = route_task(TaskSpec(task_id="pp_fast", task_class="simple_qa", risk_level="low"), policy,
                         available_models=MODELS)
        self.assertTrue(dec.fast_path)
        self.assertEqual(dec.phase_plan, {})
        self.assertEqual(dec.to_dict()["phase_plan"], {})


class TestParallelPhaseConstraints(unittest.TestCase):
    def test_concurrency_cap_reserves_slots_for_required_roles(self) -> None:
        policy = load_default_policy()
        # Worker phase = min(5 items, cap 3) = 3; reviewer keeps its own phase afterwards.
        dec = route_task(_write_task("refactor_large", 5, task_id="pp_cap_rf"), policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["executor", "executor", "executor", "reviewer"])
        self.assertEqual(dec.phase_plan["worker_count"], 3)
        self.assertIn("max_concurrent_subagents", dec.phase_plan["limited_by"])
        self.assertEqual(dec.budget_plan["planned_subagent_calls"], 4)

        # Lower cap via a candidate policy: the worker phase is capped at 1 (sequential),
        # but the reviewer is NEVER dropped - it runs in its own phase after the worker.
        cand = build_candidate_policy(policy, "v2_cap1", {"default_max_concurrent_subagents": 1}, "cap 1")
        dec1 = route_task(_write_task("refactor_large", 5, task_id="pp_cap_rf1"), cand, available_models=MODELS)
        self.assertEqual(dec1.roles, ["executor", "reviewer"])
        self.assertEqual(dec1.phase_plan["status"], "withheld")
        self.assertEqual(dec1.phase_plan["worker_count"], 1)
        self.assertEqual(dec1.phase_plan["limited_by"], "max_concurrent_subagents")
        self.assertFalse(dec1.phase_plan["parallel"])
        self.assertEqual([p["roles"] for p in dec1.phase_plan["phases"]], [["executor"], ["reviewer"]])

    def test_reviewer_critic_survive_low_concurrency_cap(self) -> None:
        """Regression (review #1): roles[:max_conc] silently dropped mandatory roles.

        D2 deliberation requires reviewer + critic. With max_concurrent=1 the old code
        truncated to the first role. Now each role gets its own sequential phase.
        """
        policy = load_default_policy()
        cand = build_candidate_policy(policy, "v2_cap1_d2", {"default_max_concurrent_subagents": 1}, "cap 1")
        for cls in ("high_impact_decision", "arch_decision", "conflict_resolution"):
            task = _write_task(
                cls, 3, task_id=f"pp_cap1_d2_{cls}", risk_level="high", reversible=False, material_uncertainty=True,
            )
            dec = route_task(task, cand, available_models=MODELS)
            self.assertEqual(dec.deliberation_level, "D2", cls)
            self.assertEqual(dec.roles, ["reviewer", "critic"], cls)
            self.assertEqual(dec.phase_plan["status"], "not_applicable", cls)
            self.assertEqual(len(dec.phase_plan["phases"]), 2, cls)
            self.assertEqual([p["count"] for p in dec.phase_plan["phases"]], [1, 1], cls)
            self.assertFalse(dec.phase_plan["parallel"], cls)
            self.assertEqual(dec.budget_plan["planned_subagent_calls"], 2, cls)
            self.assertEqual(dec.budget_plan["sequential_phases"], 2, cls)
            self.assertEqual(len(dec.selected_models), 2, cls)

        # Same for an expanded class: D2 on parallel_modules with cap 1. delib.roles replaces
        # role_defaults (no executor in the baseline), so the plan is the 2 deliberation roles
        # laid out sequentially - neither is dropped.
        dec = route_task(
            _write_task("parallel_modules", 3, task_id="pp_cap1_d2_pm", existing_disagreement=True),
            cand,
            available_models=MODELS,
        )
        self.assertEqual(dec.deliberation_level, "D2")
        self.assertEqual(dec.roles, ["reviewer", "critic"])
        self.assertEqual(dec.budget_plan["planned_subagent_calls"], 2)
        self.assertEqual([p["count"] for p in dec.phase_plan["phases"]], [1, 1])

    def test_mandatory_deliberation_roles_are_preserved_and_level_unchanged(self) -> None:
        policy = load_default_policy()
        # D1 via high-impact reversible: delib.roles == ["reviewer"] replaces role_defaults.
        d1 = _write_task("refactor_large", 3, task_id="pp_d1", risk_level="high", material_uncertainty=True)
        dec = route_task(d1, policy, available_models=MODELS)
        self.assertEqual(dec.deliberation_level, "D1")
        self.assertEqual(dec.roles, ["executor", "executor", "executor", "reviewer"])
        self.assertEqual(dec.phase_plan["phases"][-1]["roles"], ["reviewer"])

        # D2 on parallel_modules previously dropped the reviewer; it must now be preserved.
        d2 = _write_task("parallel_modules", 3, task_id="pp_d2", existing_disagreement=True, risk_level="medium")
        dec2 = route_task(d2, policy, available_models=MODELS)
        self.assertEqual(dec2.deliberation_level, "D2")
        self.assertEqual(dec2.roles, ["executor", "executor", "executor", "reviewer", "critic"])
        self.assertEqual(dec2.phase_plan["phases"][-1]["roles"], ["reviewer", "critic"])
        self.assertEqual(len(dec2.roles), 5)

        # D2 + required researcher: roles used to fill the cap and block expansion. Now the
        # researcher (support) and reviewer+critic (verification) run in their own phases
        # around the parallel worker phase, and expansion still happens.
        d2r = _write_task("parallel_modules", 3, task_id="pp_d2r", existing_disagreement=True, risk_level="medium",
                          requires_external_research=True)
        dec3 = route_task(d2r, policy, available_models=MODELS)
        self.assertEqual(dec3.roles, ["researcher", "executor", "executor", "executor", "reviewer", "critic"])
        self.assertEqual(dec3.phase_plan["status"], "expanded")
        self.assertEqual(dec3.phase_plan["worker_count"], 3)
        self.assertEqual([p["phase"] for p in dec3.phase_plan["phases"]],
                         ["support", "parallel_work", "independent_verification"])

    def test_max_parallel_workers_knob_bounds_expansion(self) -> None:
        policy = load_default_policy()
        policy["tunable"]["max_parallel_workers_per_task"] = 2
        policy["tunable"]["default_max_concurrent_subagents"] = 3
        dec = route_task(_write_task("research", 5, task_id="pp_knob"), policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["researcher", "researcher"])
        self.assertEqual(dec.phase_plan["limited_by"], "max_parallel_workers_per_task")

    def test_single_worker_knob_is_sequential_not_expanded(self) -> None:
        """Regression (review #3): knob=1 never runs in parallel, so status must say so."""
        policy = load_default_policy()
        policy["tunable"]["max_parallel_workers_per_task"] = 1
        worker_role = {"research": "researcher"}
        for cls in ("refactor_large", "complex_bugfix", "research"):
            task = _write_task(cls, 4, task_id=f"pp_knob1_{cls}")
            dec = route_task(task, policy, available_models=MODELS)
            pp = dec.phase_plan
            wr = worker_role.get(cls, "executor")
            self.assertEqual(pp["status"], "sequential", cls)
            self.assertFalse(pp["parallel"], cls)
            self.assertFalse(pp["expanded"], cls)
            self.assertLessEqual(pp["worker_count"], 1, cls)
            self.assertEqual(pp["added_calls"], 0, cls)
            self.assertEqual(pp["limited_by"], "max_parallel_workers_per_task", cls)
            self.assertEqual(pp["planned_role_count"], len(dec.roles), cls)
            self.assertEqual(pp["worker_count"], dec.roles.count(wr), cls)
            self.assertFalse(any(p["parallel"] for p in pp["phases"]), cls)
            self.assertEqual(dec.budget_plan["planned_subagent_calls"], len(dec.roles), cls)

    def test_required_researcher_kept_when_executors_expand(self) -> None:
        policy = load_default_policy()
        dec = route_task(
            _write_task("complex_bugfix", 3, task_id="pp_ext_rs", requires_external_research=True),
            policy,
            available_models=MODELS,
        )
        # Regression (review #2): support (research) -> work -> verification; flat roles
        # follow the exact same order as the phases.
        self.assertEqual(dec.roles, ["researcher", "executor", "executor", "executor", "reviewer"])
        pp = dec.phase_plan
        self.assertEqual(pp["worker_count"], 3)
        self.assertEqual([p["phase"] for p in pp["phases"]],
                         ["support", "parallel_work", "independent_verification"])
        self.assertEqual(pp["phases"][0]["roles"], ["researcher"])
        self.assertEqual(pp["phases"][0]["count"], 1)
        self.assertEqual(pp["phases"][0]["read_only"], True)
        self.assertEqual(pp["phases"][1]["roles"], ["executor"] * 3)
        self.assertEqual(pp["phases"][-1]["roles"], ["reviewer"])
        self.assertEqual([r for p in pp["phases"] for r in p["roles"]], dec.roles)
        self.assertEqual(dec.roles.index("researcher"), 0)
        self.assertLess(dec.roles.index("researcher"), dec.roles.index("executor"))
        self.assertLess(dec.roles.index("executor"), dec.roles.index("reviewer"))

    def test_strict_preflight_covers_every_expanded_call(self) -> None:
        policy = load_default_policy()
        policy["pricing"] = {
            "version": "2026-12-pp",
            "models": {m: {"input_per_1m_usd": 5.0, "output_per_1m_usd": 20.0} for m in MODELS},
        }
        task = _write_task(
            "refactor_large", 2, task_id="pp_strict", budget_mode="strict", task_budget_usd=0.20,
            max_input_tokens_per_call=10_000, max_output_tokens_per_call=2_000,
        )
        dec = route_task(task, policy, available_models=MODELS)
        # 2 executors + reviewer = 3 calls x 0.09 USD = 0.27 > 0.20 -> blocked on the 3rd call.
        self.assertEqual(dec.roles, ["executor", "executor", "reviewer"])
        self.assertFalse(dec.budget_plan["strict_preflight_allowed"])
        self.assertIn("strict budget exceeded", dec.budget_plan["strict_preflight_reason"])
        self.assertEqual(dec.execution_path, "blocked")
        self.assertFalse(dec.execution_allowed)
        self.assertEqual(dec.selected_models, [])
        self.assertEqual(dec.phase_plan["status"], "expanded")

        # Enough budget -> all 3 calls pass and the plan stays expanded.
        ok = _write_task(
            "refactor_large", 2, task_id="pp_strict_ok", budget_mode="strict", task_budget_usd=0.30,
            max_input_tokens_per_call=10_000, max_output_tokens_per_call=2_000,
        )
        dec_ok = route_task(ok, policy, available_models=MODELS)
        self.assertTrue(dec_ok.budget_plan["strict_preflight_allowed"])
        self.assertAlmostEqual(dec_ok.budget_plan["strict_preflight_estimated_total_usd"], 0.27)
        self.assertEqual(dec_ok.execution_path, "L3")

        # Strict + too few models for expanded roles -> blocked (never silently shrinks the plan).
        few = route_task(ok, policy, available_models=MODELS[:2])
        self.assertFalse(few.budget_plan["strict_preflight_allowed"])
        self.assertIn("selected 2 model(s) for 3 required role(s)", few.budget_plan["strict_preflight_reason"])

    def test_expansion_never_exceeds_max_calls_and_never_cuts_required_roles(self) -> None:
        policy = load_default_policy()
        # Baseline refactor_large = [executor, reviewer] (2 calls).
        # max_calls=3 -> room for exactly 1 added call -> 2 executors + reviewer.
        dec3 = route_task(_write_task("refactor_large", 3, task_id="pp_mc3", max_calls=3), policy, available_models=MODELS)
        self.assertEqual(dec3.roles, ["executor", "executor", "reviewer"])
        self.assertEqual(dec3.phase_plan["status"], "expanded")
        self.assertEqual(dec3.phase_plan["added_calls"], 1)
        self.assertEqual(dec3.phase_plan["limited_by"], "max_calls")
        self.assertLessEqual(len(dec3.roles), dec3.budget_plan["max_calls"])

        # max_calls=2 -> no room: baseline kept intact, reviewer not cut, no overflow warning.
        dec2 = route_task(_write_task("refactor_large", 3, task_id="pp_mc2", max_calls=2), policy, available_models=MODELS)
        self.assertEqual(dec2.roles, ["executor", "reviewer"])
        self.assertEqual(dec2.phase_plan["status"], "withheld")
        self.assertEqual(dec2.phase_plan["limited_by"], "max_calls")
        self.assertIn("max_calls=2", dec2.phase_plan["withheld_reason"])
        self.assertFalse(dec2.phase_plan["parallel"])
        self.assertFalse(any("exceed max_calls" in w for w in dec2.warnings))

        # Baseline itself over max_calls (pre-existing): kept, required roles intact, honest warning.
        dec1 = route_task(_write_task("refactor_large", 3, task_id="pp_mc1", max_calls=1), policy, available_models=MODELS)
        self.assertEqual(dec1.roles, ["executor", "reviewer"])
        self.assertEqual(dec1.phase_plan["status"], "withheld")
        self.assertTrue(any("exceed max_calls=1" in w for w in dec1.warnings))

        # complex_bugfix baseline = [reviewer]; with max_calls=1 the reviewer is never cut for an executor.
        dec_cb = route_task(_write_task("complex_bugfix", 3, task_id="pp_mc_cb", max_calls=1), policy, available_models=MODELS)
        self.assertEqual(dec_cb.roles, ["reviewer"])
        self.assertEqual(dec_cb.phase_plan["status"], "withheld")

        # Research split is capped the same way: baseline 1 + room 1 = 2 researchers under max_calls=2.
        dec_rs = route_task(
            TaskSpec(task_id="pp_mc_rs", task_class="research", risk_level="low", independent_subtasks=3,
                     non_overlapping_writes=True, max_calls=2),
            policy,
            available_models=MODELS,
        )
        self.assertEqual(dec_rs.roles, ["researcher", "researcher"])
        self.assertEqual(dec_rs.phase_plan["limited_by"], "max_calls")
        self.assertFalse(any("exceed max_calls" in w for w in dec_rs.warnings))

    def test_observe_mode_and_authorization_flags_unchanged(self) -> None:
        policy = load_default_policy()
        dec = route_task(_write_task("refactor_large", 3, task_id="pp_obs"), policy, available_models=MODELS)
        self.assertTrue(dec.advisory_only)
        self.assertTrue(any("system_mode=observe" in w for w in dec.warnings))
        self.assertFalse(dec.requires_authorization)

    def test_planning_is_deterministic(self) -> None:
        policy = load_default_policy()
        task = _write_task("refactor_large", 3, task_id="pp_det")
        a = route_task(task, policy, available_models=MODELS).to_dict()
        b = route_task(task, policy, available_models=MODELS).to_dict()
        self.assertEqual(a["roles"], b["roles"])
        self.assertEqual(a["phase_plan"], b["phase_plan"])
        self.assertEqual(a["selected_models"], b["selected_models"])

    def test_plan_parallel_phase_does_not_mutate_input_roles(self) -> None:
        from cost_aware_router.routing import build_phases, plan_parallel_phase

        base = ["executor", "reviewer"]
        roles, plan, warns = plan_parallel_phase(_write_task("refactor_large", 3), list(base), 3, {})
        self.assertEqual(base, ["executor", "reviewer"])
        self.assertEqual(roles, ["executor", "executor", "executor", "reviewer"])
        self.assertEqual(warns, [])
        self.assertTrue(plan["expanded"])
        self.assertEqual(plan["phases"], [])  # phase layout is applied by route_task

        # Explicit cap above concurrency is still bounded by max_concurrent.
        roles4, _, _ = plan_parallel_phase(_write_task("refactor_large", 3), list(base), 3, {"max_parallel_workers_per_task": 9})
        self.assertEqual(roles4, ["executor", "executor", "executor", "reviewer"])

        # build_phases: support -> work -> verification; oversized phases are chunked.
        flat, phases = build_phases(
            ["executor", "executor", "executor", "reviewer", "critic", "researcher"], 2, worker_role="executor"
        )
        self.assertEqual(flat, ["researcher", "executor", "executor", "executor", "reviewer", "critic"])
        self.assertEqual([(p["phase"], p["roles"], p["parallel"]) for p in phases], [
            ("support", ["researcher"], False),
            ("parallel_work", ["executor", "executor"], True),
            ("parallel_work", ["executor"], False),
            ("independent_verification", ["reviewer", "critic"], False),
        ])
        self.assertEqual([r for p in phases for r in p["roles"]], flat)
        self.assertTrue(all(p["count"] <= 2 for p in phases))

    def test_every_non_fast_path_roles_match_phase_order(self) -> None:
        """Flat roles and phase_plan are two views of one plan on every path."""
        policy = load_default_policy()
        off = load_default_policy()
        off["tunable"]["parallel_phase_planning_enabled"] = False
        cand = build_candidate_policy(policy, "v2_cap2", {"default_max_concurrent_subagents": 2}, "cap 2")
        cases = [
            (_write_task("refactor_large", 3), policy),
            (_write_task("refactor_large", 3, side_effect_level="read_only"), policy),
            (_write_task("complex_bugfix", 3, requires_external_research=True), policy),
            (_write_task("parallel_modules", 3, non_overlapping_writes=None), policy),
            (_write_task("parallel_modules", 3, existing_disagreement=True), cand),
            (_write_task("parallel_modules", 2), off),
            (_write_task("standard_bugfix", 3, risk_level="high", reversible=False, material_uncertainty=True), policy),
            (TaskSpec(task_id="pp_inv_rs", task_class="research", risk_level="low", independent_subtasks=3,
                      material_uncertainty=True), policy),
            (TaskSpec(task_id="pp_inv_ov", task_class="conflict_resolution", risk_level="high", reversible=False,
                      independent_subtasks=3), cand),
        ]
        for task, pol in cases:
            dec = route_task(task, pol, available_models=MODELS)
            pp = dec.phase_plan
            self.assertFalse(dec.fast_path)
            self.assertEqual([r for p in pp["phases"] for r in p["roles"]], dec.roles, task.task_id)
            self.assertEqual(pp["planned_role_count"], len(dec.roles), task.task_id)
            self.assertEqual(dec.budget_plan["planned_subagent_calls"], len(dec.roles), task.task_id)
            self.assertEqual(dec.budget_plan["sequential_phases"], len(pp["phases"]), task.task_id)
            self.assertEqual(sum(p["count"] for p in pp["phases"]), len(dec.roles), task.task_id)
            self.assertTrue(all(p["count"] == len(p["roles"]) for p in pp["phases"]), task.task_id)
            # Per-phase concurrency never exceeds the policy cap.
            cap = min(pol["tunable"]["default_max_concurrent_subagents"], pol["frozen_guardrails"]["max_concurrent_subagents_cap"])
            self.assertTrue(all(p["count"] <= cap for p in pp["phases"]), task.task_id)
            self.assertEqual(pp["parallel"], any(p["parallel"] for p in pp["phases"]), task.task_id)
            if pp["status"] == "expanded":
                self.assertTrue(pp["parallel"], task.task_id)
                self.assertGreaterEqual(pp["worker_count"], 2, task.task_id)
            # Verification roles required by the D-level are never dropped.
            expected_verification = {
                "D1": ["reviewer"], "D2": ["reviewer"], "D3": ["reviewer", "critic"],
            }.get(dec.deliberation_level, [])
            for role in expected_verification:
                self.assertIn(role, dec.roles, (task.task_id, role))

    def test_verification_roles_never_dropped_by_truncation(self) -> None:
        """Regression (review #1): no code path truncates roles to max_concurrent."""
        from cost_aware_router.routing import enforce_write_role_safety

        policy = load_default_policy()
        cand = build_candidate_policy(policy, "v2_cap1_v", {"default_max_concurrent_subagents": 1}, "cap 1")
        for cls in ("arch_decision", "high_impact_decision", "conflict_resolution"):
            task = _write_task(cls, 2, task_id=f"pp_v_{cls}", risk_level="high", reversible=False,
                               material_uncertainty=True, existing_disagreement=True)
            dec = route_task(task, cand, available_models=MODELS)
            self.assertGreaterEqual(len(dec.roles), 2, cls)
            self.assertIn("reviewer", dec.roles, cls)
            self.assertIn("critic", dec.roles, cls)
            self.assertEqual(len(dec.roles), dec.budget_plan["planned_subagent_calls"], cls)
        # The gate itself only ever removes executors.
        kept, info, _ = enforce_write_role_safety(
            TaskSpec(task_id="g", task_class="arch_decision", risk_level="high"), ["reviewer", "critic", "verifier"]
        )
        self.assertEqual(kept, ["reviewer", "critic", "verifier"])
        self.assertEqual(info["action"], "none")


class TestParallelPhasePolicy(unittest.TestCase):
    def test_default_policy_valid_and_enabled(self) -> None:
        policy = load_default_policy()
        self.assertTrue(policy["tunable"]["parallel_phase_planning_enabled"])
        self.assertEqual(policy["tunable"]["max_parallel_workers_per_task"], 3)
        self.assertEqual(validate_policy(policy), [])

    def test_invalid_knobs_rejected(self) -> None:
        policy = load_default_policy()
        for bad in (0, -1, 4, True, 1.5, "3"):
            cand = copy.deepcopy(policy)
            cand["tunable"]["max_parallel_workers_per_task"] = bad
            errors = validate_policy(cand)
            self.assertTrue(any("max_parallel_workers_per_task" in e for e in errors), repr(bad))
        for bad in (0, 1, "yes", None):
            cand = copy.deepcopy(policy)
            cand["tunable"]["parallel_phase_planning_enabled"] = bad
            errors = validate_policy(cand)
            self.assertTrue(any("parallel_phase_planning_enabled" in e for e in errors), repr(bad))

    def test_old_policy_missing_new_keys_remains_usable(self) -> None:
        policy = load_default_policy()
        del policy["tunable"]["parallel_phase_planning_enabled"]
        del policy["tunable"]["max_parallel_workers_per_task"]
        self.assertEqual(validate_policy(policy), [])
        dec = route_task(_write_task("refactor_large", 3, task_id="pp_legacy"), policy, available_models=MODELS)
        self.assertEqual(dec.roles, ["executor", "executor", "executor", "reviewer"])
        self.assertTrue(dec.phase_plan["enabled"])
        # SQLite-authoritative / snapshot policies are loaded through the same validator.
        self.assertEqual(policy["version"], "v1")

    def test_old_policy_can_adopt_new_knobs_via_candidate(self) -> None:
        policy = load_default_policy()
        del policy["tunable"]["parallel_phase_planning_enabled"]
        del policy["tunable"]["max_parallel_workers_per_task"]
        cand = build_candidate_policy(
            policy, "v2_adopt", {"parallel_phase_planning_enabled": False, "max_parallel_workers_per_task": 2}, "adopt"
        )
        self.assertFalse(cand["tunable"]["parallel_phase_planning_enabled"])
        self.assertEqual(cand["tunable"]["max_parallel_workers_per_task"], 2)
        self.assertEqual(validate_policy(cand), [])
        # Typos in other tunables are still rejected.
        with self.assertRaises(PolicyError):
            build_candidate_policy(policy, "v2_bad", {"max_parallel_workers_per_tasks": 2}, "typo")
        with self.assertRaises(PolicyError):
            build_candidate_policy(policy, "v2_bad2", {"not_a_knob": 1}, "unknown")

    def test_replay_reconstruction_preserves_undeclared_flag(self) -> None:
        # experiments.py rebuilds TaskSpec from stored snapshots; a missing key must stay
        # undeclared (None) instead of silently re-enabling parallel writes.
        import json as _json

        from cost_aware_router.experiments import _task_from_snapshot_or_row

        row = {
            "task_id": "r1", "task_class": "parallel_modules", "summary": "", "risk_level": "medium",
            "reversible": 1, "mode": "auto", "budget_mode": "controlled", "candidate_models_json": "[]",
        }

        def _rebuild(task_snapshot: Dict[str, object]):
            meta = _json.dumps({"decision_snapshot": {"task": dict(task_snapshot, task_id="r1", task_class="parallel_modules")}})
            task, _, _, _ = _task_from_snapshot_or_row(dict(row, metadata_json=meta), "historical_replay", None)
            return task

        self.assertIsNone(_rebuild({"independent_subtasks": 3, "side_effect_level": "reversible_write"}).non_overlapping_writes)
        self.assertIs(_rebuild({"non_overlapping_writes": True}).non_overlapping_writes, True)
        self.assertIs(_rebuild({"non_overlapping_writes": False}).non_overlapping_writes, False)
        self.assertIsNone(_rebuild({"non_overlapping_writes": None}).non_overlapping_writes)
        # Legacy rows without any snapshot fall back to metadata; missing there means undeclared too.
        task_legacy, _, _, is_legacy = _task_from_snapshot_or_row(dict(row, metadata_json="{}"), "historical_replay", None)
        self.assertTrue(is_legacy)
        self.assertIsNone(task_legacy.non_overlapping_writes)

    def test_candidate_policy_accepts_knobs(self) -> None:
        policy = load_default_policy()
        cand = build_candidate_policy(
            policy, "v2_pp", {"parallel_phase_planning_enabled": False, "max_parallel_workers_per_task": 2}, "tune pp"
        )
        self.assertFalse(cand["tunable"]["parallel_phase_planning_enabled"])
        # Unknown tunable keys are still rejected.
        with self.assertRaises(PolicyError):
            build_candidate_policy(policy, "v2_bad", {"max_parallel_workers_per_tasks": 2}, "typo")


if __name__ == "__main__":
    unittest.main()
