"""Unit tests for configurable model_tiers capability gating and role-specific routing."""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cost_aware_router.cli import main as cli_main
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import (
    build_candidate_policy,
    load_default_policy,
    validate_model_tiers,
    validate_policy,
)
from cost_aware_router.routing import _role_mode_weights, route_task


def _run_cli(*argv: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli_main(list(argv))
    raw = buf.getvalue().strip()
    return code, (json.loads(raw) if raw else {})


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

    def test_policy_set_tiers_updates_only_tiers_and_supports_rollback(self) -> None:
        tiers = {
            "flagship": ["prov/gpt-flagship", " prov/claude-flagship "],
            "balanced": ["prov/glm-balanced"],
            "fast": ["prov/deepseek-fast"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            # Uninitialized ledger must be rejected with exit 2 and must not bootstrap DB.
            code, err = _run_cli(
                "--data-dir", tmp,
                "policy", "set-tiers",
                "--version", "v2-uninit",
                "--tiers", json.dumps(tiers),
            )
            self.assertEqual(code, 2, err)
            self.assertFalse((Path(tmp) / "ledger.sqlite3").exists())

            init_code, _ = _run_cli("--data-dir", tmp, "init")
            self.assertEqual(init_code, 0)

            # Seed an audit-backed policy_pricing_updated event first (mirrors prod state)
            # so regressions in Ledger.get_authoritative_policy() event filtering are caught.
            pricing_code, pricing_res = _run_cli(
                "--data-dir", tmp,
                "policy", "set-pricing",
                "--version", "v1-pricing",
                "--pricing", json.dumps({
                    "version": "p-test",
                    "models": {"prov/gpt-flagship": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
                }),
            )
            self.assertEqual(pricing_code, 0, pricing_res)

            db_path = Path(tmp) / "ledger.sqlite3"
            with Ledger(db_path) as ledger:
                before = ledger.get_authoritative_policy()["policy"]
                before_version = before["version"]

            # Invalid tiers payloads must be rejected without mutating active policy.
            for bad_payload in (
                {"ultra": ["m1"]},
                {"flagship": ["m1"], "fast": ["m1"]},
                {"flagship": [""]},
                ["not-a-dict"],
            ):
                bad_code, _ = _run_cli(
                    "--data-dir", tmp,
                    "policy", "set-tiers",
                    "--version", "v2-bad",
                    "--tiers", json.dumps(bad_payload),
                )
                self.assertNotEqual(bad_code, 0, bad_payload)

            # Path-traversal version must be rejected.
            trav_code, _ = _run_cli(
                "--data-dir", tmp,
                "policy", "set-tiers",
                "--version", "../escape",
                "--tiers", json.dumps(tiers),
            )
            self.assertNotEqual(trav_code, 0)

            # Valid update creates active policy preserving guardrails, pricing, system_mode, and other tunable keys.
            ok_code, res = _run_cli(
                "--data-dir", tmp,
                "policy", "set-tiers",
                "--version", "v2-tiers",
                "--tiers", json.dumps(tiers),
                "--description", "set v0 model tiers",
            )
            self.assertEqual(ok_code, 0, res)
            self.assertEqual(res["status"], "active")
            self.assertEqual(res["version"], "v2-tiers")
            self.assertEqual(res["parent_version"], before_version)
            self.assertEqual(res["tier_counts"], {"flagship": 2, "balanced": 1, "fast": 1})

            # Duplicate version must be rejected.
            dup_code, _ = _run_cli(
                "--data-dir", tmp,
                "policy", "set-tiers",
                "--version", "v2-tiers",
                "--tiers", json.dumps(tiers),
            )
            self.assertNotEqual(dup_code, 0)

            with Ledger(db_path) as ledger:
                after = ledger.get_authoritative_policy()["policy"]
                prev_row = ledger.get_policy_version(before_version)
                audit_events = [a["event_type"] for a in ledger.list_audit_events(limit=20)]

            self.assertEqual(prev_row["status"], "superseded")
            self.assertEqual(after["frozen_guardrails"], before["frozen_guardrails"])
            self.assertEqual(after["pricing"], before["pricing"])
            self.assertEqual(after["system_mode"], before["system_mode"])
            for k, v in before["tunable"].items():
                if k != "model_tiers":
                    self.assertEqual(after["tunable"][k], v)
            self.assertEqual(
                after["tunable"]["model_tiers"]["flagship"],
                ["prov/gpt-flagship", "prov/claude-flagship"],
            )
            self.assertIn("policy_model_tiers_updated", audit_events)
            self.assertNotIn("active_policy_drift_overwritten", audit_events)

            rec_after_code, rec_after = _run_cli("--data-dir", tmp, "recover")
            self.assertEqual(rec_after_code, 0, rec_after)
            self.assertEqual(rec_after["policy_consistency"], "consistent")
            self.assertEqual(rec_after["active_policy_version"], "v2-tiers")

            # Rollback restores previous active policy cleanly.
            rb_code, rb = _run_cli(
                "--data-dir", tmp,
                "policy", "rollback",
                "--to-version", before_version,
                "--reason", "test rollback",
            )
            self.assertEqual(rb_code, 0, rb)
            self.assertEqual(rb["active_version"], before_version)

            rec_code, rec = _run_cli("--data-dir", tmp, "recover")
            self.assertEqual(rec_code, 0, rec)
            self.assertEqual(rec["policy_consistency"], "consistent")
            self.assertEqual(rec["active_policy_version"], before_version)

    def test_cold_start_tie_break_is_order_invariant_and_honest_probs(self) -> None:
        pol = copy.deepcopy(load_default_policy())
        pol["system_mode"] = "observe"
        pol["tunable"]["scheduler_mode"] = "off"
        task = TaskSpec(
            task_id="tie-break-order-check",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        cands_a = ["p/claude-a", "p/gpt-b", "p/gemini-c", "p/qwen-d"]
        cands_b = list(reversed(cands_a))
        cands_c = ["p/gemini-c", "p/qwen-d", "p/claude-a", "p/gpt-b"]
        dec_a = route_task(task, pol, available_models=cands_a, rng_seed=42)
        dec_b = route_task(task, pol, available_models=cands_b, rng_seed=42)
        dec_c = route_task(task, pol, available_models=cands_c, rng_seed=42)
        self.assertEqual(dec_a.selected_models, dec_b.selected_models)
        self.assertEqual(dec_a.selected_models, dec_c.selected_models)
        # Deterministic selection must not emit fabricated proxy probabilities.
        self.assertFalse(dec_a.is_exploration)
        self.assertEqual(dec_a.selection_probabilities, {})
        self.assertTrue(any("Missing measured latency coverage" in w for w in dec_a.warnings), dec_a.warnings)

    def test_unified_open_health_and_strict_drift_exclusion_no_fallback(self) -> None:
        from cost_aware_router.scheduler import plan_assignment

        pol = self._policy_with_tiers(system_mode="assist")
        task = TaskSpec(
            task_id="strict-irrev",
            task_class="refactor",
            risk_level="medium",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        profiles = {
            "prov/gpt-flagship": {
                "calibration_status": "calibrated",
                "effective_sample_size": 25.0,
                "drift_detected": True,
                "latency": {"effective_ms": 1000, "health": "healthy", "samples": 10},
                "by_role": {"reviewer": {"bayesian_mean": 0.9, "credible_lower": 0.8}},
            },
            "prov/claude-flagship": {
                "calibration_status": "calibrated",
                "effective_sample_size": 25.0,
                "drift_detected": False,
                "latency": {"effective_ms": 1500, "health": "open", "samples": 10},
                "by_role": {"reviewer": {"bayesian_mean": 0.9, "credible_lower": 0.8}},
            },
        }
        cands = list(profiles.keys())
        dec = route_task(task, pol, available_models=cands, capability_profiles=profiles)
        plan = plan_assignment(dec.roles, cands, profiles, task, pol, rng_seed=0)
        # Both routing.py and scheduler.py must hard-exclude drifted (on irreversible strict task)
        # and open-health models without falling back to them.
        self.assertEqual(dec.selected_models, [])
        self.assertFalse(dec.execution_allowed)
        self.assertEqual(dec.execution_path, "blocked")
        self.assertEqual(dec.excluded_models.get("prov/gpt-flagship"), "drift_detected_on_irreversible")
        self.assertEqual(dec.excluded_models.get("prov/claude-flagship"), "health_open")
        self.assertTrue(any("no fallback" in w for w in dec.warnings), dec.warnings)
        self.assertEqual(plan["excluded"].get("prov/gpt-flagship"), "drift_detected_on_irreversible")
        self.assertEqual(plan["excluded"].get("prov/claude-flagship"), "health_open")
        self.assertTrue(all(m is None for m in plan["selected_models"]))

    def test_pricing_prior_and_strict_uncalibrated_warning_in_routing(self) -> None:
        pol = self._policy_with_tiers(system_mode="assist")
        pol["tunable"]["scheduler_mode"] = "shadow"
        pol["pricing"] = {
            "version": "test-pricing",
            "models": {
                "prov/gpt-flagship": {"input_per_1m_usd": 10.0, "output_per_1m_usd": 50.0},
                "prov/claude-flagship": {"input_per_1m_usd": 8.0, "output_per_1m_usd": 40.0},
            },
        }
        task = TaskSpec(
            task_id="prior-warn",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
        )
        dec = route_task(
            task,
            pol,
            available_models=["prov/gpt-flagship", "prov/claude-flagship"],
            capability_profiles={},
        )
        self.assertEqual(dec.selection_probabilities, {})
        self.assertTrue(any("pricing_prior" in w and "NOT billed cost" in w for w in dec.warnings), dec.warnings)
        self.assertTrue(any("Missing measured latency coverage" in w for w in dec.warnings), dec.warnings)
        self.assertTrue(
            any("scheduler_mode='active' blocks uncalibrated" in w for w in dec.warnings),
            dec.warnings,
        )


if __name__ == "__main__":
    unittest.main()
