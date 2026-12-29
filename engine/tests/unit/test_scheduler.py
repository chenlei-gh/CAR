from __future__ import annotations

import json
import unittest

from cost_aware_router.capabilities import infer_model_family
from cost_aware_router.models import TaskSpec
from cost_aware_router.scheduler import plan_assignment


def make_profile(
    *,
    status: str = "calibrated",
    samples: float = 30.0,
    mean: float = 0.8,
    lower: float = 0.7,
    pair: dict | None = None,
    latency_by_task_role: dict | None = None,
    latency: dict | None = None,
    avg_latency_ms: float | None = None,
    avg_cost_usd: float | None = 0.1,
    violation: float | None = 0.0,
    drift: bool = False,
) -> dict:
    return {
        "calibration_status": status,
        "verified_attribution_samples": samples,
        "effective_sample_size": samples,
        "weighted_success_rate": mean,
        "bayesian_mean": mean,
        "credible_lower": lower,
        "protocol_violation_rate": violation,
        "avg_cost_usd": avg_cost_usd,
        "avg_latency_ms": avg_latency_ms,
        "drift_detected": drift,
        "by_role": {},
        "by_task_class": {},
        "by_task_class_and_role": pair or {},
        "latency_by_task_role": latency_by_task_role or {},
        "latency": latency or {},
    }


def pair_entry(pos: int, neg: int, mean: float, lower: float | None = None, ess: float | None = None) -> dict:
    return {
        "positive": pos,
        "negative": neg,
        "bayesian_mean": mean,
        "credible_lower": lower if lower is not None else max(0.0, mean - 0.05),
        "credible_upper": min(1.0, mean + 0.05),
        "effective_sample_size": ess if ess is not None else float(pos + neg),
    }


def make_policy(*, system_mode: str = "observe", tunable: dict | None = None, guardrails: dict | None = None) -> dict:
    pol = {
        "version": "test-v1",
        "system_mode": system_mode,
        "frozen_guardrails": {
            "forbid_unverified_model_exploration_on_high_risk": True,
        },
        "tunable": {
            "exploration_rate": 0.0,
            "mode_weights": {
                "auto": {"cost": 0.35, "latency": 0.15, "violation": 0.5},
            },
            "min_samples_for_model_preference": 5,
            "slo_seconds": {"standard_bugfix": 30},
            "thompson_enabled": False,
        },
    }
    if guardrails:
        pol["frozen_guardrails"].update(guardrails)
    if tunable:
        pol["tunable"].update(tunable)
    return pol


def make_task(
    *,
    task_id: str = "task-1",
    task_class: str = "standard_bugfix",
    risk_level: str = "low",
    reversible: bool = True,
    mode: str = "auto",
    metadata: dict | None = None,
) -> TaskSpec:
    return TaskSpec(
        task_id=task_id,
        task_class=task_class,
        risk_level=risk_level,
        reversible=reversible,
        mode=mode,
        metadata=metadata or {},
    )


class TestSchedulerQualityAndColdStart(unittest.TestCase):
    def test_quality_stratifies_by_task_class_and_role_and_shrinks_small_samples(self) -> None:
        candidates = ["strong-model", "weak-model", "tiny-model"]
        profiles = {
            "strong-model": make_profile(
                samples=22,
                mean=0.75,
                pair={"standard_bugfix::reviewer": pair_entry(17, 5, 0.80)},
            ),
            "weak-model": make_profile(
                samples=22,
                mean=0.6,
                pair={"standard_bugfix::reviewer": pair_entry(12, 10, 0.60)},
            ),
            "tiny-model": make_profile(
                samples=1,
                mean=0.5,
                pair={"standard_bugfix::reviewer": pair_entry(1, 0, 0.95, ess=1.0)},
            ),
        }
        result = plan_assignment(
            ["reviewer"],
            candidates,
            profiles,
            make_task(),
            make_policy(),
            rng_seed=7,
        )
        self.assertEqual(result["selected_models"], ["strong-model"])
        asg = result["assignments"][0]
        self.assertEqual(asg["quality"]["source_level"], "task_class_role")
        # tiny-model raw 0.95 with 1 sample shrinks to (1*0.95 + 4*0.5)/5 = 0.59
        tiny_opt = next(o for o in asg["options_considered"] if o["model_id"] == "tiny-model")
        self.assertAlmostEqual(tiny_opt["quality_shrunk"], 0.59, places=4)
        self.assertAlmostEqual(
            asg["options_considered"][0]["quality_shrunk"],
            (22 * 0.80 + 4 * 0.5) / 26,
            places=3,
        )

    def test_cold_start_is_reproducible_and_independent_of_candidate_or_profile_order(self) -> None:
        policy = make_policy()
        task = make_task(task_id="cold-start-task")
        r1 = plan_assignment(["executor"], ["b-model", "a-model", "c-model"], {}, task, policy)
        r2 = plan_assignment(["executor"], ["c-model", "a-model", "b-model"], {}, task, policy)
        r3 = plan_assignment(["executor"], ["a-model", "b-model", "c-model"], {}, task, policy, rng_seed=r1["seed"])
        self.assertEqual(r1["selected_models"], r2["selected_models"])
        self.assertEqual(r1["selected_models"], r3["selected_models"])
        self.assertEqual(r1["assignments"][0]["quality"]["source_level"], "prior")
        self.assertEqual(r1["assignments"][0]["quality"]["shrunk_score"], 0.5)
        self.assertEqual(r1["selected_models"][0], r3["selected_models"][0])
        self.assertTrue(any("cold-start" in w or "Insufficient verified historical samples" in w for w in r1["warnings"]))
        # Different task_id changes the deterministic seed (not the dictionary order).
        other = plan_assignment(["executor"], ["b-model", "a-model", "c-model"], {}, make_task(task_id="other-task"), policy)
        self.assertNotEqual(other["seed"], r1["seed"])


class TestSchedulerLatencyAndHealth(unittest.TestCase):
    def test_latency_resolution_chain_and_conservative_unknown_fallback(self) -> None:
        candidates = ["m-pair", "m-task", "m-latency", "m-avg", "m-unknown"]
        profiles = {
            "m-pair": make_profile(
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 1000, "samples": 12, "health": "healthy"}},
                latency={"task": {"effective_ms": 1500, "samples": 6, "health": "healthy"},
                         "effective_ms": 9000, "samples": 99, "health": "healthy"},
                avg_latency_ms=8000,
            ),
            "m-task": make_profile(
                latency={"task": {"effective_ms": 1500, "samples": 6, "health": "healthy"},
                         "effective_ms": 9000, "samples": 8, "health": "healthy"},
                avg_latency_ms=8000,
            ),
            "m-latency": make_profile(
                latency={"effective_ms": 2000, "samples": 8, "health": "healthy"},
                avg_latency_ms=8000,
            ),
            "m-avg": make_profile(avg_latency_ms=3000),
            "m-unknown": make_profile(avg_latency_ms=None),
        }
        result = plan_assignment(["executor"], candidates, profiles, make_task(), make_policy(), rng_seed=1)
        asg = result["assignments"][0]
        by_model = {o["model_id"]: o for o in asg["options_considered"]}
        self.assertEqual(by_model["m-pair"]["latency_ms"], 1000)
        self.assertEqual(by_model["m-pair"]["latency_source"], "latency_by_task_role")
        self.assertEqual(by_model["m-pair"]["latency_health"], "healthy")
        self.assertEqual(by_model["m-task"]["latency_ms"], 1500)
        self.assertEqual(by_model["m-task"]["latency_source"], "latency_task")
        self.assertEqual(by_model["m-latency"]["latency_ms"], 2000)
        self.assertEqual(by_model["m-latency"]["latency_source"], "latency")
        self.assertEqual(by_model["m-avg"]["latency_ms"], 3000)
        self.assertEqual(by_model["m-avg"]["latency_source"], "avg_latency_ms")
        # Unknown latency is imputed conservatively with a non-zero max of known values.
        self.assertEqual(by_model["m-unknown"]["latency_source"], "unknown_fallback")
        self.assertEqual(by_model["m-unknown"]["latency_ms"], 3000)
        self.assertTrue(any("Unknown latency" in w for w in result["warnings"]))

    def test_call_level_open_is_not_masked_by_local_unknown_or_healthy(self) -> None:
        candidates = ["masked-open", "pair-unknown-calls-healthy"]
        profiles = {
            "masked-open": make_profile(
                pair={"standard_bugfix::executor": pair_entry(19, 1, 0.95)},
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 800, "samples": 10, "health": "unknown"}},
                latency={"task": {"effective_ms": 900, "samples": 10, "health": "healthy"},
                         "effective_ms": 1000, "samples": 10, "health": "open"},
            ),
            "pair-unknown-calls-healthy": make_profile(
                pair={"standard_bugfix::executor": pair_entry(15, 5, 0.75)},
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 800, "samples": 10, "health": "unknown"}},
                latency={"effective_ms": 1000, "samples": 10, "health": "healthy"},
            ),
        }
        result = plan_assignment(["executor"], candidates, profiles, make_task(), make_policy(), rng_seed=2)
        # Call-level open wins over local unknown/healthy: excluded.
        self.assertEqual(result["excluded"], {"masked-open": "health_open"})
        self.assertEqual(result["selected_models"], ["pair-unknown-calls-healthy"])
        # Local unknown is upgraded by call-level healthy (not masked either way).
        self.assertEqual(result["assignments"][0]["latency"]["health"], "healthy")

    def test_health_open_excludes_and_half_open_is_downweighted(self) -> None:
        candidates = ["open-model", "healthy-model"]
        profiles = {
            "open-model": make_profile(
                pair={"standard_bugfix::executor": pair_entry(19, 1, 0.95)},
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 500, "samples": 10, "health": "open"}},
            ),
            "healthy-model": make_profile(pair={"standard_bugfix::executor": pair_entry(15, 5, 0.75)}),
        }
        result = plan_assignment(["executor"], candidates, profiles, make_task(), make_policy(), rng_seed=2)
        self.assertEqual(result["selected_models"], ["healthy-model"])
        self.assertEqual(result["excluded"], {"open-model": "health_open"})

        # half_open factor 0.6 vs healthy 1.0: equal raw quality -> healthy wins.
        candidates2 = ["half-open-model", "healthy-model"]
        profiles2 = {
            "half-open-model": make_profile(
                pair={"standard_bugfix::executor": pair_entry(19, 1, 0.80)},
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 500, "samples": 10, "health": "half_open"}},
            ),
            "healthy-model": make_profile(
                pair={"standard_bugfix::executor": pair_entry(19, 1, 0.80)},
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 500, "samples": 10, "health": "healthy"}},
            ),
        }
        result2 = plan_assignment(["executor"], candidates2, profiles2, make_task(), make_policy(), rng_seed=2)
        self.assertEqual(result2["selected_models"], ["healthy-model"])
        opts = {o["model_id"]: o for o in result2["assignments"][0]["options_considered"]}
        self.assertAlmostEqual(
            opts["half-open-model"]["quality_effective"],
            opts["healthy-model"]["quality_effective"] * 0.6,
            places=4,
        )

    def test_role_specific_open_excludes_only_for_that_role(self) -> None:
        candidates = ["mixed-model", "fallback-model"]
        profiles = {
            "mixed-model": make_profile(
                pair={
                    "standard_bugfix::executor": pair_entry(19, 1, 0.9),
                    "standard_bugfix::reviewer": pair_entry(19, 1, 0.9),
                },
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 500, "samples": 5, "health": "open"}},
                latency={"effective_ms": 1000, "samples": 5, "health": "healthy"},
            ),
            "fallback-model": make_profile(
                pair={
                    "standard_bugfix::executor": pair_entry(10, 10, 0.5),
                    "standard_bugfix::reviewer": pair_entry(10, 10, 0.5),
                },
                latency={"effective_ms": 1000, "samples": 5, "health": "healthy"},
            ),
        }
        result = plan_assignment(["executor", "reviewer"], candidates, profiles, make_task(), make_policy(), rng_seed=3)
        # Not globally excluded: mixed-model is still eligible for reviewer.
        self.assertNotIn("mixed-model", result["excluded"])
        executor_asg, reviewer_asg = result["assignments"]
        self.assertEqual(executor_asg["selected_model"], "fallback-model")
        self.assertEqual(executor_asg["excluded_role_candidates"], {"mixed-model": "health_open"})
        self.assertEqual(reviewer_asg["selected_model"], "mixed-model")

    def test_all_open_is_hard_excluded_without_fallback(self) -> None:
        candidates = ["open-only"]
        profiles = {
            "open-only": make_profile(
                latency_by_task_role={"standard_bugfix::executor": {"effective_ms": 500, "samples": 5, "health": "open"}},
            ),
        }
        result = plan_assignment(["executor"], candidates, profiles, make_task(), make_policy(), rng_seed=4)
        self.assertEqual(result["selected_models"], [None])
        self.assertEqual(result["excluded"], {"open-only": "health_open"})
        self.assertEqual(result["assignments"][0]["status"], "unassigned_all_excluded_risk_gate")
        self.assertTrue(any("left unassigned" in w for w in result["warnings"]))
        json.dumps(result)


class TestSchedulerRiskAndExploration(unittest.TestCase):
    def test_high_risk_and_irreversible_forbid_uncalibrated_drifted_and_exploration(self) -> None:
        candidates = ["calibrated-good", "uncalibrated-x", "drifted-y"]
        profiles = {
            "calibrated-good": make_profile(samples=30, mean=0.8),
            "uncalibrated-x": make_profile(status="insufficient_data", samples=2, mean=0.95),
            "drifted-y": make_profile(samples=30, mean=0.99, drift=True),
        }
        policy = make_policy(
            system_mode="adaptive",
            tunable={"thompson_enabled": True, "exploration_rate": 1.0},
        )
        for task, ctx in (
            (make_task(risk_level="high", reversible=True), "high_risk"),
            (make_task(risk_level="low", reversible=False), "irreversible"),
        ):
            result = plan_assignment(["executor"], candidates, profiles, task, policy, rng_seed=5)
            self.assertEqual(result["selected_models"], ["calibrated-good"])
            self.assertFalse(result["is_exploration"])
            self.assertEqual(result["excluded"]["uncalibrated-x"], f"uncalibrated_on_{ctx}")
            self.assertEqual(result["excluded"]["drifted-y"], f"drift_detected_on_{ctx}")
            self.assertFalse(result["exploration"]["triggered"])

    def test_strict_task_never_falls_back_to_uncalibrated_or_drifted(self) -> None:
        candidates = ["uncalibrated-u", "drifted-d"]
        profiles = {
            "uncalibrated-u": make_profile(status="insufficient_data", samples=1, mean=0.95),
            "drifted-d": make_profile(samples=30, mean=0.99, drift=True),
        }
        result = plan_assignment(
            ["executor"], candidates, profiles, make_task(risk_level="high"), make_policy(), rng_seed=1,
        )
        self.assertEqual(result["selected_models"], [None])
        self.assertEqual(result["assignments"][0]["status"], "unassigned_all_excluded_risk_gate")
        self.assertEqual(set(result["excluded"]), {"uncalibrated-u", "drifted-d"})
        self.assertTrue(any("left unassigned" in w for w in result["warnings"]))
        json.dumps(result)

    def test_thompson_exploration_is_strictly_gated(self) -> None:
        candidates = ["m-a", "m-b"]
        profiles = {
            "m-a": make_profile(samples=20, mean=0.85, pair={"standard_bugfix::executor": pair_entry(16, 4, 0.85)}),
            "m-b": make_profile(samples=20, mean=0.7, pair={"standard_bugfix::executor": pair_entry(12, 8, 0.70)}),
        }
        base_tunable = {"exploration_rate": 1.0}
        cases = [
            ("adaptive", {"thompson_enabled": False}, "low", True, False, False),
            ("observe", {"thompson_enabled": True}, "low", True, False, False),
            ("assist", {"thompson_enabled": True}, "low", True, False, False),
            ("adaptive", {"thompson_enabled": True}, "low", False, True, False),
            ("adaptive", {"thompson_enabled": True}, "high", True, True, False),
            ("adaptive", {"thompson_enabled": True}, "low", True, True, True),
        ]
        for mode, extra, risk, reversible, thompson_on, expected in cases:
            tunable = dict(base_tunable)
            tunable.update(extra)
            policy = make_policy(system_mode=mode, tunable=tunable)
            task = make_task(risk_level=risk, reversible=reversible, task_id="explore-task")
            result = plan_assignment(["executor"], candidates, profiles, task, policy, rng_seed=11)
            self.assertEqual(result["is_exploration"], expected, msg=f"{mode} {extra} {risk} {reversible}")
            self.assertEqual(result["exploration"]["triggered"], expected)
            if expected:
                self.assertEqual(result["assignments"][0]["quality"]["sampling"], "thompson")
                self.assertIsNotNone(result["assignments"][0]["quality"]["thompson_sample"])
                again = plan_assignment(["executor"], candidates, profiles, task, policy, rng_seed=11)
                self.assertEqual(result, again)
                self.assertTrue(any("Thompson sampling" in w for w in result["warnings"]))
            else:
                self.assertEqual(result["assignments"][0]["quality"]["sampling"], "greedy")

    def test_default_thompson_disabled_and_exploration_rate_zero_never_explore(self) -> None:
        candidates = ["m-a", "m-b"]
        profiles = {
            "m-a": make_profile(samples=20, mean=0.85),
            "m-b": make_profile(samples=20, mean=0.7),
        }
        policy = make_policy(system_mode="adaptive", tunable={"exploration_rate": 1.0})
        result = plan_assignment(["executor"], candidates, profiles, make_task(), policy, rng_seed=1)
        self.assertFalse(result["is_exploration"])
        self.assertFalse(result["thompson_enabled"])

        policy2 = make_policy(
            system_mode="adaptive",
            tunable={"thompson_enabled": True, "exploration_rate": 0.0},
        )
        result2 = plan_assignment(["executor"], candidates, profiles, make_task(), policy2, rng_seed=1)
        self.assertFalse(result2["is_exploration"])
        self.assertTrue(result2["exploration"]["gate_eligible"])
        self.assertIsNone(result2["exploration"]["draw"])


class TestSchedulerSLOAndParallelism(unittest.TestCase):
    def _latency_profiles(self) -> dict:
        return {
            "solo-model": make_profile(
                pair={
                    "standard_bugfix::executor": pair_entry(16, 4, 0.8),
                    "standard_bugfix::reviewer": pair_entry(16, 4, 0.8),
                },
                latency={"effective_ms": 6000, "samples": 10, "health": "healthy"},
                avg_cost_usd=0.1,
            ),
        }

    def test_serial_sums_latency_parallel_uses_makespan_and_convex_slo_penalty(self) -> None:
        task = make_task(metadata={})
        serial = plan_assignment(
            ["executor", "reviewer"], ["solo-model"], self._latency_profiles(), task,
            make_policy(tunable={"slo_seconds": {"standard_bugfix": 10}}), rng_seed=6,
        )
        self.assertEqual(serial["slo"]["task_latency_ms"], 12000)
        self.assertAlmostEqual(serial["slo"]["slo_ratio"], 1.2, places=4)
        # r + 2*max(0, r-1)^2 with r=1.2 -> 1.2 + 2*0.04 = 1.28
        self.assertAlmostEqual(serial["slo"]["slo_penalty"], 1.28, places=4)
        self.assertEqual(serial["stages"][0]["latency_mode"], "single")
        self.assertFalse(serial["assignments"][0]["parallel_stage"])

        parallel_task = make_task(metadata={"parallel_groups": [[0, 1]]})
        parallel = plan_assignment(
            ["executor", "reviewer"], ["solo-model"], self._latency_profiles(), parallel_task,
            make_policy(tunable={"slo_seconds": {"standard_bugfix": 10}}), rng_seed=6,
        )
        self.assertEqual(parallel["slo"]["task_latency_ms"], 6000)
        self.assertAlmostEqual(parallel["slo"]["slo_ratio"], 0.6, places=4)
        self.assertAlmostEqual(parallel["slo"]["slo_penalty"], 0.6, places=4)
        self.assertEqual(parallel["stages"][0]["latency_mode"], "makespan")
        self.assertTrue(parallel["stages"][0]["parallel"])
        self.assertTrue(parallel["assignments"][0]["parallel_stage"])
        self.assertTrue(parallel["assignments"][1]["parallel_stage"])
        # Less SLO penalty on the same role terms => strictly higher objective.
        self.assertGreater(parallel["objective"], serial["objective"])
        # Above SLO the quadratic tail kicks in: f(2r) > 2*f(r) for r > 1.
        self.assertGreater(serial["slo"]["slo_penalty"], 2.0 * parallel["slo"]["slo_penalty"])

    def test_parallel_groups_accept_role_names_and_default_slo_is_90_seconds(self) -> None:
        task = make_task(task_class="simple_qa", metadata={"parallel_groups": [["researcher", "executor"]]})
        profiles = {
            "solo-model": make_profile(
                latency={"effective_ms": 1000, "samples": 5, "health": "healthy"},
            ),
        }
        result = plan_assignment(["researcher", "executor"], ["solo-model"], profiles, task, make_policy(), rng_seed=1)
        self.assertEqual(result["slo"]["slo_seconds"], 90.0)
        self.assertEqual(result["slo"]["task_latency_ms"], 1000)
        self.assertEqual(result["stages"][0]["roles"], ["researcher", "executor"])
        self.assertAlmostEqual(result["slo"]["slo_penalty"], 1.0 / 90.0, places=6)

    def test_default_covers_ten_candidates_by_three_parallel_beyond_top3(self) -> None:
        candidates = [f"m{i}" for i in range(10)]
        profiles = {}
        for i, m in enumerate(candidates):
            if i < 3:
                q, lat = 0.95 - 0.01 * i, 40000.0
            elif i == 3:
                q, lat = 0.92, 1000.0
            else:
                q, lat = 0.5, 1000.0
            profiles[m] = make_profile(
                mean=q, samples=30,
                latency={"effective_ms": lat, "samples": 5, "health": "healthy"},
                avg_cost_usd=0.1,
            )
        task = make_task(metadata={"parallel_groups": [[0, 1, 2]]})
        result = plan_assignment(["executor", "executor", "executor"], candidates, profiles, task, make_policy(), rng_seed=8)
        # Full 10x3 enumeration by default: the global optimum (m3, not top-3) wins.
        self.assertEqual(result["selected_models"], ["m3", "m3", "m3"])
        self.assertFalse(any("truncated" in w or "bounded enumeration cap" in w for w in result["warnings"]))

    def test_parallel_enumeration_is_bounded_and_large_groups_fall_back_to_greedy(self) -> None:
        profiles = {}
        for i, m in enumerate(["m1", "m2", "m3", "m4"]):
            profiles[m] = make_profile(
                mean=0.5 + 0.1 * i,
                latency={"effective_ms": 1000.0 * (i + 1), "samples": 5, "health": "healthy"},
                avg_cost_usd=0.1 * (i + 1),
            )
        policy = make_policy(
            tunable={
                "scheduler_max_parallel_combinations": 2,
                "scheduler_max_parallel_candidates_per_role": 3,
            }
        )
        task3 = make_task(metadata={"parallel_groups": [[0, 1, 2]]})
        result3 = plan_assignment(["executor", "executor", "executor"], ["m1", "m2", "m3", "m4"], profiles, task3, policy, rng_seed=8)
        self.assertEqual(len(result3["selected_models"]), 3)
        self.assertTrue(any("bounded enumeration cap" in w for w in result3["warnings"]))
        self.assertEqual(result3["stages"][0]["latency_mode"], "makespan")

        # 4 roles in one parallel group exceeds the 3-role exhaustive enumeration limit: greedy fallback.
        task4 = make_task(metadata={"parallel_groups": [[0, 1, 2, 3]]})
        result4 = plan_assignment(
            ["executor", "executor", "executor", "executor"], ["m1", "m2", "m3", "m4"], profiles, task4,
            make_policy(), rng_seed=8,
        )
        self.assertEqual(len(result4["selected_models"]), 4)
        self.assertFalse(any("bounded enumeration cap" in w for w in result4["warnings"]))
        self.assertEqual(result4["stages"][0]["latency_mode"], "makespan")
        again4 = plan_assignment(
            ["executor", "executor", "executor", "executor"], ["m1", "m2", "m3", "m4"], profiles, task4,
            make_policy(), rng_seed=8,
        )
        self.assertEqual(result4, again4)

    def test_family_diversity_is_only_a_secondary_preference(self) -> None:
        # Equal evidence cold start: distinct families break the tie.
        result = plan_assignment(
            ["executor", "reviewer"], ["claude-a", "claude-b", "gpt-a"], {}, make_task(), make_policy(), rng_seed=9,
        )
        families = [infer_model_family(m) for m in result["selected_models"]]
        self.assertEqual(len(set(families)), 2)
        self.assertTrue(any("family" in w for w in result["warnings"]) or len(set(families)) == 2)

        # Clearly better quality from one family still wins over family diversity;
        # the same model may serve multiple roles (no distinct-model constraint).
        profiles = {
            "claude-a": make_profile(mean=0.9),
            "claude-b": make_profile(mean=0.88),
            "gpt-a": make_profile(mean=0.55),
        }
        result2 = plan_assignment(
            ["executor", "reviewer"], ["claude-a", "claude-b", "gpt-a"], profiles, make_task(), make_policy(), rng_seed=9,
        )
        self.assertEqual(result2["selected_models"], ["claude-a", "claude-a"])
        self.assertTrue(all(infer_model_family(m) == "claude" for m in result2["selected_models"]))
        self.assertTrue(any("family" in w for w in result2["warnings"]))


class TestSchedulerCascadeAndShapes(unittest.TestCase):
    def _cascade_profiles(self) -> dict:
        return {
            "cheap-model": make_profile(
                samples=30,
                mean=0.7,
                pair={
                    "standard_bugfix::executor": pair_entry(21, 9, 0.70),
                    "standard_bugfix::reviewer": pair_entry(21, 9, 0.70),
                },
                avg_cost_usd=0.05,
                latency={"effective_ms": 1000, "samples": 10, "health": "healthy"},
            ),
            "strong-model": make_profile(
                samples=40,
                mean=0.9,
                pair={
                    "standard_bugfix::executor": pair_entry(36, 4, 0.90),
                    "standard_bugfix::reviewer": pair_entry(36, 4, 0.90),
                },
                avg_cost_usd=0.4,
                latency={"effective_ms": 1200, "samples": 10, "health": "healthy"},
            ),
        }

    def test_cascade_plan_is_advisory_and_accounts_for_verification_and_escalation_cost(self) -> None:
        result = plan_assignment(
            ["executor", "reviewer"], ["cheap-model", "strong-model"], self._cascade_profiles(),
            make_task(), make_policy(system_mode="adaptive"), rng_seed=10,
        )
        self.assertEqual(result["selected_models"], ["cheap-model", "cheap-model"])
        cascade = result["cascade_plan"]
        self.assertEqual(cascade["status"], "available")
        self.assertTrue(cascade["advisory_only"])
        self.assertFalse(cascade["executed"])
        self.assertEqual(cascade["primary_model"], "cheap-model")
        self.assertEqual(cascade["escalation_model"], "strong-model")
        self.assertEqual(cascade["verification_role"], "reviewer")
        self.assertEqual(cascade["verification_model"], "cheap-model")
        self.assertAlmostEqual(cascade["verification_cost_usd"], 0.05, places=4)
        self.assertAlmostEqual(cascade["escalation_cost_usd"], 0.4, places=4)
        expected = 0.05 + (1.0 - cascade["primary_expected_success"]) * (0.05 + 0.4)
        self.assertAlmostEqual(cascade["expected_total_cost_usd"], expected, places=3)
        self.assertIn("cost_effective_vs_direct", cascade)

    def test_cascade_withheld_when_not_allowed_or_evidence_insufficient(self) -> None:
        observe = plan_assignment(
            ["executor", "reviewer"], ["cheap-model", "strong-model"], self._cascade_profiles(),
            make_task(), make_policy(system_mode="observe"), rng_seed=10,
        )
        self.assertEqual(observe["cascade_plan"]["status"], "withheld")
        self.assertIn("system_mode", observe["cascade_plan"]["reason"])

        high = plan_assignment(
            ["executor", "reviewer"], ["cheap-model", "strong-model"], self._cascade_profiles(),
            make_task(risk_level="high"), make_policy(system_mode="adaptive"), rng_seed=10,
        )
        self.assertEqual(high["cascade_plan"]["status"], "withheld")
        self.assertIn("high-risk", high["cascade_plan"]["reason"])

        disabled = plan_assignment(
            ["executor", "reviewer"], ["cheap-model", "strong-model"], self._cascade_profiles(),
            make_task(), make_policy(system_mode="adaptive", tunable={"cascade_enabled": False}), rng_seed=10,
        )
        self.assertEqual(disabled["cascade_plan"]["status"], "withheld")
        self.assertIn("cascade_enabled", disabled["cascade_plan"]["reason"])

        sparse_profiles = {
            "cheap-model": make_profile(
                samples=2,
                mean=0.7,
                pair={"standard_bugfix::executor": pair_entry(2, 0, 0.8, ess=2.0)},
                avg_cost_usd=0.05,
                latency={"effective_ms": 1000, "samples": 10, "health": "healthy"},
            ),
            "strong-model": make_profile(
                samples=40,
                mean=0.9,
                pair={"standard_bugfix::executor": pair_entry(36, 4, 0.9)},
                avg_cost_usd=0.4,
                latency={"effective_ms": 1200, "samples": 10, "health": "healthy"},
            ),
        }
        sparse = plan_assignment(
            ["executor"], ["cheap-model", "strong-model"], sparse_profiles,
            make_task(), make_policy(system_mode="adaptive"), rng_seed=10,
        )
        self.assertEqual(sparse["cascade_plan"]["status"], "withheld")
        self.assertIn("insufficient evidence", sparse["cascade_plan"]["reason"])

        # Missing credible latency for primary -> withheld.
        no_latency = {
            "cheap-model": make_profile(
                samples=30, mean=0.7,
                pair={"standard_bugfix::executor": pair_entry(21, 9, 0.70),
                      "standard_bugfix::reviewer": pair_entry(21, 9, 0.70)},
                avg_cost_usd=0.05,
            ),
            "strong-model": self._cascade_profiles()["strong-model"],
        }
        res_no_lat = plan_assignment(
            ["executor", "reviewer"], ["cheap-model", "strong-model"], no_latency,
            make_task(), make_policy(system_mode="adaptive"), rng_seed=10,
        )
        self.assertEqual(res_no_lat["cascade_plan"]["status"], "withheld")
        self.assertIn("credible cost or latency", res_no_lat["cascade_plan"]["reason"])

        # Missing credible cost (unknown avg_cost_usd) -> withheld.
        no_cost = {
            "cheap-model": make_profile(
                samples=30, mean=0.7,
                pair={"standard_bugfix::executor": pair_entry(21, 9, 0.70),
                      "standard_bugfix::reviewer": pair_entry(21, 9, 0.70)},
                avg_cost_usd=None,
                latency={"effective_ms": 1000, "samples": 10, "health": "healthy"},
            ),
            # Slow enough that the uncalibrated-cost primary still wins selection.
            "strong-model": make_profile(
                samples=40,
                mean=0.9,
                pair={"standard_bugfix::executor": pair_entry(36, 4, 0.9),
                      "standard_bugfix::reviewer": pair_entry(36, 4, 0.9)},
                avg_cost_usd=0.4,
                latency={"effective_ms": 120000, "samples": 10, "health": "healthy"},
            ),
        }
        res_no_cost = plan_assignment(
            ["executor", "reviewer"], ["cheap-model", "strong-model"], no_cost,
            make_task(), make_policy(system_mode="adaptive"), rng_seed=10,
        )
        self.assertEqual(res_no_cost["cascade_plan"]["status"], "withheld")
        self.assertIn("credible cost or latency", res_no_cost["cascade_plan"]["reason"])

        # Verification cost makes the cascade more expensive than direct escalation -> withheld.
        expensive_profiles = {
            "cheap-model": make_profile(
                samples=30, mean=0.7,
                pair={"standard_bugfix::executor": pair_entry(21, 9, 0.70),
                      "standard_bugfix::reviewer": pair_entry(21, 9, 0.10)},
                avg_cost_usd=0.05,
                latency={"effective_ms": 1000, "samples": 10, "health": "healthy"},
            ),
            "strong-model": make_profile(
                samples=40, mean=0.9,
                pair={"standard_bugfix::executor": pair_entry(36, 4, 0.72),
                      "standard_bugfix::reviewer": pair_entry(36, 4, 0.20)},
                avg_cost_usd=2.0,
                latency={"effective_ms": 1200, "samples": 10, "health": "healthy"},
            ),
            "verify-expensive": make_profile(
                samples=40, mean=0.9,
                pair={"standard_bugfix::executor": pair_entry(36, 4, 0.30),
                      "standard_bugfix::reviewer": pair_entry(36, 4, 0.99)},
                avg_cost_usd=10.0,
                latency={"effective_ms": 1000, "samples": 10, "health": "healthy"},
            ),
        }
        res_expensive = plan_assignment(
            ["executor", "reviewer"], ["cheap-model", "strong-model", "verify-expensive"], expensive_profiles,
            make_task(), make_policy(system_mode="adaptive"), rng_seed=10,
        )
        self.assertEqual(res_expensive["cascade_plan"]["status"], "withheld")
        self.assertIn("not cheaper than direct escalation", res_expensive["cascade_plan"]["reason"])

    def test_empty_inputs_and_task_dict_and_json_serializability(self) -> None:
        policy = make_policy()
        no_roles = plan_assignment([], ["m"], {"m": make_profile()}, make_task(), policy)
        self.assertEqual(no_roles["selected_models"], [])
        self.assertEqual(no_roles["assignments"], [])
        self.assertEqual(no_roles["cascade_plan"]["status"], "not_applicable")
        json.dumps(no_roles)

        no_candidates = plan_assignment(["executor"], [], {}, make_task(), policy)
        self.assertEqual(no_candidates["selected_models"], [])
        self.assertIsNone(no_candidates["assignments"][0]["selected_model"])
        self.assertEqual(no_candidates["assignments"][0]["status"], "unassigned_no_candidates")
        self.assertTrue(any("No candidate models" in w for w in no_candidates["warnings"]))
        json.dumps(no_candidates)

        task_dict = {
            "task_id": "dict-task",
            "task_class": "standard_bugfix",
            "risk_level": "low",
            "reversible": True,
            "mode": "auto",
            "metadata": {},
        }
        full = plan_assignment(
            ["executor", "reviewer"],
            ["cheap-model", "strong-model"],
            self._cascade_profiles(),
            task_dict,
            make_policy(system_mode="adaptive", tunable={"slo_seconds": {"standard_bugfix": 45}}),
            rng_seed=12,
        )
        self.assertEqual(full["slo"]["slo_seconds"], 45.0)
        self.assertEqual(len(full["selected_models"]), 2)
        for key in ("selected_models", "excluded", "warnings", "is_exploration", "assignments", "cascade_plan"):
            self.assertIn(key, full)
        dumped = json.dumps(full)
        self.assertEqual(json.loads(dumped)["selected_models"], full["selected_models"])

    def test_unknown_cost_uses_conservative_nonzero_fallback_with_warning(self) -> None:
        candidates = ["cheap-known", "unknown-cost"]
        profiles = {
            "cheap-known": make_profile(mean=0.7, avg_cost_usd=0.02),
            "unknown-cost": make_profile(mean=0.7, avg_cost_usd=None),
        }
        result = plan_assignment(["executor"], candidates, profiles, make_task(), make_policy(), rng_seed=13)
        opts = {o["model_id"]: o for o in result["assignments"][0]["options_considered"]}
        self.assertAlmostEqual(opts["unknown-cost"]["cost_usd"], 0.02, places=4)
        self.assertTrue(any("Unknown average cost" in w for w in result["warnings"]))
        # Cost is normalized: known 0.02 -> 0.0, fallback 0.02 -> 0.0 (both equal); ordering tie-broken deterministically.
        self.assertEqual(opts["unknown-cost"]["cost_normalized"], 0.0)


if __name__ == "__main__":
    unittest.main()
