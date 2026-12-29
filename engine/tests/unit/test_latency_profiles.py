from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from cost_aware_router.capabilities import build_capability_profiles


_BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _at(minute: int) -> str:
    return (_BASE + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")


def _call(
    model_id: str,
    minute: int,
    latency_ms: Optional[float] = 100,
    error_kind: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "call_id": f"{model_id}:{minute}",
        "model_id": model_id,
        "created_at": _at(minute),
        "latency_ms": latency_ms,
        "error_kind": error_kind,
        "protocol_valid": None,
        "cost_usd": None,
        "cost_is_estimated": 0,
        "model_version": None,
    }


def _observation(
    model_id: str,
    minute: int,
    duration_ms: Optional[float] = 1000,
    *,
    task_class: str = "coding",
    role: str = "executor",
    duration_source: Optional[str] = "end_to_end",
    timeout: bool = False,
    retry_count: int = 0,
    complexity: str = "medium",
    error_kind: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "event_id": f"{model_id}:{task_class}:{role}:{minute}",
        "model_id": model_id,
        "task_class": task_class,
        "role": role,
        "created_at": _at(minute),
        "duration_ms": duration_ms,
        "duration_source": duration_source,
        "timeout": timeout,
        "retry_count": retry_count,
        "complexity": complexity,
        "error_kind": error_kind,
        "verification": "fail",
    }


class StubLedger:
    def __init__(
        self,
        calls: Optional[List[Dict[str, Any]]] = None,
        attributions: Optional[List[Dict[str, Any]]] = None,
        experiences: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.calls = calls or []
        self.attributions = attributions or []
        self.experiences = experiences
        self.experience_reads = 0

    def list_calls(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        assert limit is None
        return list(self.calls)

    def list_attributions(self) -> List[Dict[str, Any]]:
        return list(self.attributions)

    def list_experiences(self) -> List[Dict[str, Any]]:
        self.experience_reads += 1
        if self.experiences is None:
            raise AssertionError("list_experiences must not be read by default")
        return list(self.experiences)


class TestLatencyProfiles(unittest.TestCase):
    def test_default_preserves_legacy_shape_and_never_reads_observations(self) -> None:
        ledger = StubLedger(calls=[_call("vendor/model", 0)])
        profile = build_capability_profiles(ledger)["vendor/model"]

        self.assertEqual(ledger.experience_reads, 0)
        self.assertNotIn("latency", profile)
        self.assertNotIn("latency_by_task_role", profile)
        self.assertEqual(profile["avg_latency_ms"], 100.0)

    def test_latency_statistics_and_insufficient_call_estimate(self) -> None:
        calls = [_call("vendor/model", index, value) for index, value in enumerate((100, 200, 300, 400, 500))]
        profiles = build_capability_profiles(
            StubLedger(calls=calls, experiences=[]),
            include_observations=True,
            reference_now=_BASE + timedelta(minutes=5),
        )
        latency = profiles["vendor/model"]["latency"]

        self.assertEqual(latency["scope"], "call")
        self.assertEqual(latency["samples"], 5)
        self.assertEqual(latency["health"], "healthy")
        self.assertEqual(latency["p50_ms"], 300.0)
        self.assertEqual(latency["p95_ms"], 480.0)
        self.assertEqual(latency["cvar90_ms"], 500.0)
        self.assertEqual(latency["ewma_ms"], 322.69)
        self.assertEqual(latency["effective_ms"], 322.69)
        self.assertEqual(latency["task"]["health"], "unknown")

        one_call = build_capability_profiles(
            StubLedger(calls=[_call("vendor/model", 0)], experiences=[]),
            include_observations=True,
            reference_now=_BASE,
        )["vendor/model"]["latency"]
        self.assertIsNone(one_call["effective_ms"])
        self.assertEqual(one_call["health"], "unknown")
        self.assertEqual(one_call["p50_ms"], 100.0)

    def test_task_and_call_durations_stay_separate_and_models_are_isolated(self) -> None:
        model = "vendor/model"
        canary = "vendor/model:canary"
        calls = [_call(model, index, 100) for index in range(5)]
        calls += [_call(canary, index, 200) for index in range(5)]
        sources = ("end_to_end", "host", "manual", "end_to_end", "host")
        observations = [
            _observation(model, index, 1000 + index * 100, duration_source=sources[index])
            for index in range(5)
        ]
        observations += [_observation(canary, index, 9000) for index in range(5)]
        attributions = [{
            "id": 1,
            "model_id": model,
            "created_at": _at(0),
            "verification_type": "deterministic",
            "contribution": "initial_correct",
            "task_class": "coding",
            "role": "executor",
        }]

        baseline = build_capability_profiles(
            StubLedger(calls=calls, attributions=attributions),
            reference_now=_BASE + timedelta(minutes=5),
        )
        enabled = build_capability_profiles(
            StubLedger(calls=calls, attributions=attributions, experiences=observations),
            include_observations=True,
            reference_now=_BASE + timedelta(minutes=5),
        )

        quality_fields = (
            "calibration_status",
            "verified_attribution_samples",
            "weighted_success_rate",
            "bayesian_mean",
            "drift_detected",
            "by_role",
            "by_task_class",
            "by_task_class_and_role",
        )
        for field in quality_fields:
            self.assertEqual(enabled[model][field], baseline[model][field], field)

        call_latency = enabled[model]["latency"]
        task_latency = enabled[model]["latency_by_task_role"]["coding::executor"]
        self.assertEqual(call_latency["p50_ms"], 100.0)
        self.assertEqual(call_latency["samples"], 5)
        self.assertEqual(task_latency["scope"], "task")
        self.assertEqual(task_latency["p50_ms"], 1200.0)
        self.assertEqual(task_latency["samples"], 5)
        self.assertNotEqual(task_latency["effective_ms"], call_latency["effective_ms"])
        self.assertEqual(task_latency["duration_sources"], {"end_to_end": 2, "host": 2, "manual": 1})
        self.assertEqual(
            enabled[canary]["latency_by_task_role"]["coding::executor"]["p50_ms"],
            9000.0,
        )

    def test_sparse_pair_shrinks_toward_task_parent(self) -> None:
        model = "vendor/model"
        observations = [
            _observation(model, index, 1000, task_class="research", role="reviewer")
            for index in range(5)
        ]
        observations.append(_observation(model, 5, 5000, task_class="coding", role="executor"))
        profile = build_capability_profiles(
            StubLedger(experiences=observations),
            include_observations=True,
            reference_now=_BASE + timedelta(minutes=6),
        )[model]

        pair = profile["latency_by_task_role"]["coding::executor"]
        self.assertEqual(pair["samples"], 1)
        self.assertEqual(pair["health"], "unknown")
        self.assertEqual(pair["parent_effective_ms"], 2200.0)
        self.assertEqual(pair["local_weight"], 0.166667)
        self.assertGreater(pair["effective_ms"], 1000.0)
        self.assertLess(pair["effective_ms"], 5000.0)
        self.assertEqual(pair["estimation"], "parent_shrinkage")
        self.assertIsNone(profile["latency"]["effective_ms"])
        self.assertEqual(profile["latency"]["task"]["effective_ms"], 2200.0)

    def test_single_slow_is_tolerated_then_streak_opens_cools_and_recovers(self) -> None:
        model = "vendor/model"
        calls = [_call(model, index, 100) for index in range(5)] + [_call(model, 5, 1000)]

        def build(now_minute: int) -> Dict[str, Any]:
            return build_capability_profiles(
                StubLedger(calls=calls, experiences=[]),
                include_observations=True,
                reference_now=_BASE + timedelta(minutes=now_minute),
            )[model]["latency"]

        self.assertEqual(build(5)["health"], "healthy")
        self.assertEqual(build(5)["consecutive_slow"], 1)

        calls.append(_call(model, 6, 1000))
        self.assertEqual(build(6)["health"], "degraded")

        calls.append(_call(model, 7, 1000))
        self.assertEqual(build(7)["health"], "open")
        self.assertEqual(build(11)["health"], "open")
        half_open = build(12)
        self.assertEqual(half_open["health"], "half_open")
        self.assertEqual(half_open["half_open_successes"], 0)

        calls.append(_call(model, 12, 100))
        self.assertEqual(build(12)["health"], "half_open")
        self.assertEqual(build(12)["half_open_successes"], 1)

        calls.append(_call(model, 13, 100))
        recovered = build(13)
        self.assertEqual(recovered["health"], "healthy")
        self.assertEqual(recovered["consecutive_slow"], 0)

    def test_explicit_task_timeout_opens_without_duration_then_recovers(self) -> None:
        model = "vendor/model"
        observations = [_observation(model, index, 1000) for index in range(5)]
        observations.append(
            _observation(
                model,
                5,
                None,
                duration_source=None,
                timeout=True,
                error_kind="timeout",
            )
        )

        def build(now_minute: int) -> Dict[str, Any]:
            return build_capability_profiles(
                StubLedger(experiences=observations),
                include_observations=True,
                reference_now=_BASE + timedelta(minutes=now_minute),
            )[model]

        opened = build(5)
        pair = opened["latency_by_task_role"]["coding::executor"]
        self.assertEqual(pair["health"], "open")
        self.assertEqual(pair["samples"], 5)
        self.assertEqual(pair["timeout_count"], 1)
        self.assertEqual(opened["latency"]["task"]["health"], "open")
        self.assertEqual(opened["verified_attribution_samples"], 0)
        self.assertEqual(opened["calibration_status"], "unknown")
        self.assertEqual(build(10)["latency_by_task_role"]["coding::executor"]["health"], "half_open")

        observations.append(_observation(model, 10, 1000))
        self.assertEqual(build(10)["latency_by_task_role"]["coding::executor"]["health"], "half_open")
        observations.append(_observation(model, 11, 1000))
        recovered = build(11)["latency_by_task_role"]["coding::executor"]
        self.assertEqual(recovered["health"], "healthy")
        self.assertEqual(recovered["half_open_successes"], 2)


if __name__ == "__main__":
    unittest.main()
