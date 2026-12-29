"""Unit tests for configurable model_tiers capability gating and role-specific routing."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import (
    build_candidate_policy,
    load_default_policy,
    validate_model_tiers,
    validate_policy,
)
from cost_aware_router.routing import _role_mode_weights, route_task


class TestModelTiersRouting(unittest.TestCase):
    def _policy_with_tiers(self, system_mode: str = "assist") -> dict:
        pol = copy.deepcopy(load_default_policy())
        pol["system_mode"] = system_mode
        pol["tunable"]["scheduler_mode"] = "off"
        pol["tunable"]["model_tiers"] = {
            "flagship": ["prov/gpt-flagship", "prov/claude-flagship"],
            "balanced": ["prov/glm-balanced"],
            "fast": ["prov/deepseek-fast"],
        }
        return pol

    def test_policy_model_tiers_validation_and_backward_compat(self) -> None:
        base = copy.deepcopy(load_default_policy())
        self.assertEqual(validate_policy(base), [])

        legacy = copy.deepcopy(base)
        legacy["tunable"].pop("model_tiers", None)
        self.assertEqual(validate_policy(legacy), [])

        cand = build_candidate_policy(
            legacy,
            new_version="v-cand-tiers",
            tunable_updates={"model_tiers": {"flagship": ["m1"], "balanced": [], "fast": ["m2"]}},
            description="add tiers to legacy policy",
        )
        self.assertEqual(cand["tunable"]["model_tiers"]["flagship"], ["m1"])

        self.assertTrue(validate_model_tiers("not-a-dict"))
        self.assertTrue(validate_model_tiers({"ultra": ["m1"]}))
        self.assertTrue(validate_model_tiers({"flagship": "m1"}))
        self.assertTrue(validate_model_tiers({"flagship": [""]}))
        self.assertTrue(validate_model_tiers({"flagship": ["m1"], "fast": ["m1"]}))

    def test_d2_cold_start_selects_distinct_family_flagships(self) -> None:
        pol = self._policy_with_tiers(system_mode="observe")
        task = TaskSpec(
            task_id="d2-tier",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        candidates = [
            "prov/deepseek-fast",
            "prov/glm-balanced",
            "prov/claude-flagship",
            "prov/gpt-flagship",
        ]
        dec = route_task(task, pol, available_models=candidates)
        self.assertEqual(dec.deliberation_level, "D2")
        self.assertEqual(set(dec.selected_models), {"prov/gpt-flagship", "prov/claude-flagship"})
        self.assertTrue(any("model_tiers priors" in w for w in dec.warnings))

    def test_researcher_prefers_fast_tier_over_flagship(self) -> None:
        pol = self._policy_with_tiers(system_mode="observe")
        task = TaskSpec(
            task_id="res-tier",
            task_class="research",
            risk_level="low",
            reversible=True,
            requires_external_research=True,
        )
        candidates = ["prov/gpt-flagship", "prov/glm-balanced", "prov/deepseek-fast"]
        dec = route_task(task, pol, available_models=candidates)
        self.assertEqual(dec.roles, ["researcher"])
        self.assertEqual(dec.selected_models, ["prov/deepseek-fast"])

    def test_d2_without_model_tiers_warns_transparently(self) -> None:
        pol = copy.deepcopy(load_default_policy())
        pol["tunable"]["scheduler_mode"] = "off"
        task = TaskSpec(
            task_id="d2-no-tiers",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        dec = route_task(task, pol, available_models=["prov/a-model", "prov/b-model"])
        self.assertEqual(dec.deliberation_level, "D2")
        self.assertTrue(
            any("does NOT enforce a high-capability threshold" in w for w in dec.warnings),
            dec.warnings,
        )

    def test_d2_downgrade_emits_explicit_warning_when_flagships_insufficient(self) -> None:
        pol = self._policy_with_tiers(system_mode="observe")
        pol["tunable"]["model_tiers"]["flagship"] = ["prov/gpt-flagship"]
        task = TaskSpec(
            task_id="d2-downgrade",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        dec = route_task(
            task,
            pol,
            available_models=["prov/gpt-flagship", "prov/glm-balanced", "prov/deepseek-fast"],
        )
        self.assertEqual(dec.selected_models, ["prov/gpt-flagship", "prov/glm-balanced"])
        self.assertTrue(
            any("downgraded" in w and "required=flagship" in w and "prov/glm-balanced" in w for w in dec.warnings),
            dec.warnings,
        )

    def test_role_specific_scoring_and_calibration_demotion(self) -> None:
        pol = self._policy_with_tiers(system_mode="assist")
        task = TaskSpec(
            task_id="d2-cal",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        # prov/claude-flagship has poor calibrated reviewer score (<0.5);
        # prov/deepseek-fast has great calibrated score, while prov/gpt-flagship is uncalibrated.
        profiles = {
            "prov/claude-flagship": {
                "calibration_status": "calibrated",
                "effective_sample_size": 25.0,
                "protocol_violation_rate": 0.1,
                "avg_cost_usd": 0.2,
                "avg_latency_ms": 2000,
                "by_role": {
                    "reviewer": {"bayesian_mean": 0.35, "credible_lower": 0.30},
                    "critic": {"bayesian_mean": 0.35, "credible_lower": 0.30},
                },
            },
            "prov/deepseek-fast": {
                "calibration_status": "calibrated",
                "effective_sample_size": 25.0,
                "protocol_violation_rate": 0.0,
                "avg_cost_usd": 0.01,
                "avg_latency_ms": 500,
                "by_role": {
                    "reviewer": {"bayesian_mean": 0.90, "credible_lower": 0.85},
                    "critic": {"bayesian_mean": 0.90, "credible_lower": 0.85},
                },
            },
            "prov/glm-balanced": {
                "calibration_status": "calibrated",
                "effective_sample_size": 25.0,
                "protocol_violation_rate": 0.0,
                "avg_cost_usd": 0.05,
                "avg_latency_ms": 1000,
                "by_role": {
                    "reviewer": {"bayesian_mean": 0.82, "credible_lower": 0.78},
                    "critic": {"bayesian_mean": 0.82, "credible_lower": 0.78},
                },
            },
            "prov/gpt-flagship": {
                "calibration_status": "insufficient_data",
            },
        }
        dec = route_task(
            task,
            pol,
            available_models=list(profiles.keys()),
            capability_profiles=profiles,
        )
        # Uncalibrated flagship keeps its capability gate above fast; poorly calibrated flagship is demoted.
        self.assertEqual(dec.selected_models[0], "prov/gpt-flagship")
        self.assertEqual(dec.selected_models[1], "prov/glm-balanced")
        self.assertNotIn("prov/claude-flagship", dec.selected_models)
        self.assertTrue(any("downgraded" in w for w in dec.warnings), dec.warnings)
        self.assertTrue(any("initial prior" in w for w in dec.warnings), dec.warnings)

    def test_auto_mode_uses_quality_weights_for_d2_d3(self) -> None:
        pol = self._policy_with_tiers()
        task = TaskSpec(task_id="q-w", task_class="high_impact_decision", mode="auto")
        w = _role_mode_weights("reviewer", task, "D2", pol["tunable"])
        self.assertEqual(w, pol["tunable"]["mode_weights"]["quality"])
        w_exec = _role_mode_weights("executor", task, "D0", pol["tunable"])
        self.assertEqual(w_exec, pol["tunable"]["mode_weights"]["auto"])

    def test_reviewer_and_critic_are_scored_independently(self) -> None:
        pol = copy.deepcopy(load_default_policy())
        pol["system_mode"] = "assist"
        pol["tunable"]["scheduler_mode"] = "off"
        task = TaskSpec(
            task_id="indep-roles",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        # m_rev excels as reviewer but fails as critic; m_crit excels as critic but fails as reviewer.
        # If both seats reused roles[0] (reviewer), m_crit would lose to m_mid on the critic seat.
        profiles = {
            "prov/gpt-a": {
                "calibration_status": "calibrated",
                "effective_sample_size": 30.0,
                "protocol_violation_rate": 0.0,
                "avg_cost_usd": 0.05,
                "avg_latency_ms": 1000,
                "by_role": {
                    "reviewer": {"bayesian_mean": 0.95, "credible_lower": 0.90},
                    "critic": {"bayesian_mean": 0.25, "credible_lower": 0.20},
                },
            },
            "prov/claude-b": {
                "calibration_status": "calibrated",
                "effective_sample_size": 30.0,
                "protocol_violation_rate": 0.0,
                "avg_cost_usd": 0.05,
                "avg_latency_ms": 1000,
                "by_role": {
                    "reviewer": {"bayesian_mean": 0.25, "credible_lower": 0.20},
                    "critic": {"bayesian_mean": 0.95, "credible_lower": 0.90},
                },
            },
            "prov/glm-c": {
                "calibration_status": "calibrated",
                "effective_sample_size": 30.0,
                "protocol_violation_rate": 0.0,
                "avg_cost_usd": 0.05,
                "avg_latency_ms": 1000,
                "by_role": {
                    "reviewer": {"bayesian_mean": 0.60, "credible_lower": 0.55},
                    "critic": {"bayesian_mean": 0.60, "credible_lower": 0.55},
                },
            },
        }
        dec = route_task(task, pol, available_models=list(profiles.keys()), capability_profiles=profiles)
        self.assertEqual(dec.roles, ["reviewer", "critic"])
        self.assertEqual(dec.selected_models, ["prov/gpt-a", "prov/claude-b"])


if __name__ == "__main__":
    unittest.main()
