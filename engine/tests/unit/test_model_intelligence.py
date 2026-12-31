from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from cost_aware_router.cli import main as cli_main
from cost_aware_router.intelligence import (
    IntelligenceStore,
    LIVEBENCH_BASE_URL,
    SWE_BENCH_LEADERBOARDS_URL,
    bayesian_shrinkage_fusion,
    compute_cost_breakdown,
    detect_model_drift,
    diff_price_entries,
    estimate_expected_total_cost,
    fetch_json_url,
    normalize_benchmark_score,
    parse_litellm_pricing,
    parse_livebench_release,
    parse_openrouter_models,
    parse_provider_pricing,
    parse_swe_bench_leaderboards,
    suggest_upstream_candidates,
)
from cost_aware_router.ledger import Ledger
from cost_aware_router.policy import load_default_policy


def _run_cli(argv: List[str]) -> tuple[int, Dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(argv)
    text = buf.getvalue().strip()
    return rc, json.loads(text) if text else {}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_temp_env(tmpdir: str) -> Path:
    data_dir = Path(tmpdir) / "car-data"
    rc, out = _run_cli(["--data-dir", str(data_dir), "init"])
    assert rc == 0, f"init failed: {out}"
    return data_dir


def _sample_policy() -> Dict[str, Any]:
    policy = load_default_policy()
    policy["pricing"] = {
        "version": "test-cny-fx7",
        "currency": "USD",
        "fx_rate_cny_per_usd": 7.0,
        "updated_at": "2026-12-30T00:00:00Z",
        "models": {
            "nonelinear/glm-5.4": {
                "input_per_1m_usd": 1.0,
                "output_per_1m_usd": 2.0,
                "cache_read_per_1m_usd": 0.2,
                "raw_currency": "CNY",
                "raw_input_per_1m": 7.0,
                "raw_output_per_1m": 14.0,
            },
            "nonelinear/claude-fable-5.2": {
                "input_per_1m_usd": 3.0,
                "output_per_1m_usd": 15.0,
            },
        },
    }
    policy.setdefault("tunable", {})["role_denylist"] = {
        "nonelinear/claude-fable-5.2": ["executor"],
    }
    return policy


class TestParsersAndCost(unittest.TestCase):
    def test_fetch_json_url_rejects_non_https(self) -> None:
        with self.assertRaises(ValueError):
            fetch_json_url("http://example.com/pricing.json")
        with self.assertRaises(ValueError):
            fetch_json_url("file:///etc/passwd")

    def test_parse_openrouter_skips_dynamic_sentinel_and_preserves_zero(self) -> None:
        payload = {
            "data": [
                {
                    "id": "openrouter/auto",
                    "pricing": {"prompt": "-1", "completion": "-1"},
                },
                {
                    "id": "meta/free-model",
                    "pricing": {"prompt": "0", "completion": "0"},
                    "context_length": 128000,
                },
                {
                    "id": "anthropic/claude-test",
                    "pricing": {
                        "prompt": "0.000003",
                        "completion": "0.000015",
                        "input_cache_read": "0.0000003",
                        "internal_reasoning": "0.000015",
                    },
                    "context_length": 200000,
                },
            ]
        }
        recs = parse_openrouter_models(payload)
        by_id = {r["model_id"]: r for r in recs}
        self.assertNotIn("openrouter/auto", by_id)
        self.assertIn("meta/free-model", by_id)
        self.assertEqual(by_id["meta/free-model"]["input_per_1m_usd"], 0.0)
        self.assertEqual(by_id["meta/free-model"]["output_per_1m_usd"], 0.0)
        self.assertEqual(by_id["anthropic/claude-test"]["input_per_1m_usd"], 3.0)
        self.assertEqual(by_id["anthropic/claude-test"]["output_per_1m_usd"], 15.0)
        self.assertEqual(by_id["anthropic/claude-test"]["cache_read_per_1m_usd"], 0.3)
        self.assertEqual(by_id["anthropic/claude-test"]["reasoning_per_1m_usd"], 15.0)
        self.assertEqual(by_id["anthropic/claude-test"]["track"], "reference")
        self.assertEqual(by_id["anthropic/claude-test"]["source_priority"], "P4")

    def test_parse_litellm_pricing_with_above_200k_tiers(self) -> None:
        payload = {
            "sample_spec": {"input_cost_per_token": 0.0},
            "claude-sonnet-test": {
                "input_cost_per_token": 3e-6,
                "output_cost_per_token": 15e-6,
                "cache_read_input_token_cost": 3e-7,
                "cache_creation_input_token_cost": 3.75e-6,
                "input_cost_per_token_above_200k_tokens": 6e-6,
                "output_cost_per_token_above_200k_tokens": 22.5e-6,
                "cache_read_input_token_cost_above_200k_tokens": 6e-7,
                "litellm_provider": "anthropic",
                "max_input_tokens": 1000000,
            },
        }
        recs = parse_litellm_pricing(payload)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual(r["model_id"], "claude-sonnet-test")
        self.assertEqual(r["input_per_1m_usd"], 3.0)
        self.assertEqual(r["output_per_1m_usd"], 15.0)
        self.assertEqual(len(r["long_context_tiers"]), 1)
        tier = r["long_context_tiers"][0]
        self.assertEqual(tier["threshold_tokens"], 200_000)
        self.assertEqual(tier["input_per_1m_usd"], 6.0)
        self.assertEqual(tier["output_per_1m_usd"], 22.5)
        self.assertEqual(tier["cache_read_per_1m_usd"], 0.6)

    def test_parse_provider_pricing_dict_and_list(self) -> None:
        d_payload = {
            "models": {
                "nonelinear/glm-5.4": {
                    "input_per_1m_usd": 1.1,
                    "output_per_1m_usd": 2.2,
                    "currency": "CNY",
                    "raw_currency": "CNY",
                }
            }
        }
        recs_d = parse_provider_pricing(d_payload, source_name="my_relay")
        self.assertEqual(len(recs_d), 1)
        self.assertEqual(recs_d[0]["track"], "channel")
        self.assertEqual(recs_d[0]["source_priority"], "P1")
        self.assertEqual(recs_d[0]["raw_payload"]["raw_currency"], "CNY")

        l_payload = [{"id": "custom/m1", "input_per_1m_usd": 0.5, "output_per_1m_usd": 1.0}]
        recs_l = parse_provider_pricing(l_payload, source_name="my_relay")
        self.assertEqual(len(recs_l), 1)
        self.assertEqual(recs_l[0]["model_id"], "custom/m1")

    def test_compute_cost_breakdown_tiers_and_unknown_rates(self) -> None:
        self.assertFalse(compute_cost_breakdown(None, input_tokens=1000, output_tokens=500)["cost_available"])
        self.assertIsNone(compute_cost_breakdown(None, input_tokens=1000, output_tokens=500)["total_cost_usd"])

        entry = {
            "input_per_1m_usd": 3.0,
            "output_per_1m_usd": 15.0,
            "long_context_tiers": [
                {
                    "threshold_tokens": 200_000,
                    "input_per_1m_usd": 6.0,
                    "output_per_1m_usd": 22.5,
                }
            ],
        }
        base = compute_cost_breakdown(entry, input_tokens=100_000, output_tokens=10_000)
        self.assertTrue(base["cost_available"])
        self.assertAlmostEqual(base["total_cost_usd"], 0.3 + 0.15, places=6)

        hi = compute_cost_breakdown(entry, input_tokens=250_000, output_tokens=10_000)
        self.assertTrue(hi["cost_available"])
        self.assertEqual(hi["tier_applied"], 200_000)
        self.assertAlmostEqual(hi["total_cost_usd"], 1.5 + 0.225, places=6)

        # Missing cache rate must never be treated as zero when cache tokens are present.
        missing = compute_cost_breakdown(entry, input_tokens=1000, cache_read_tokens=500)
        self.assertFalse(missing["cost_available"])
        self.assertIn("cache_read_per_1m_usd", missing["missing_rates"])

    def test_diff_price_entries(self) -> None:
        diff = diff_price_entries(
            {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0},
            {"input_per_1m_usd": 1.5, "output_per_1m_usd": 2.0},
        )
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["changes"]["input_per_1m_usd"]["delta_usd_per_1m"], 0.5)
        self.assertEqual(diff["changes"]["input_per_1m_usd"]["pct_change"], 50.0)
        self.assertNotIn("output_per_1m_usd", diff["changes"])


class TestIntelligenceStoreP0P1P2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir(parents=True)
        self.db_path = self.data_dir / "ledger.sqlite3"
        self.ledger = Ledger(self.db_path)
        self.store = self.ledger.intelligence()
        self.store.ensure_tables()

    def tearDown(self) -> None:
        self.ledger.close()
        self.tmp.cleanup()

    def test_discover_models_canonical_only_and_unpriced(self) -> None:
        self.ledger.import_telemetry_events([
            {
                "event_key": "evt-1",
                "source": "zed_log",
                "event_type": "turn",
                "thread_id": "t-1",
                "model": "openai/kimi-k3.1-pro",
                "canonical_model_id": "非线/kimi-k3.2-flash",
                "session_anchor": "sess-1",
                "line_no": 1,
                "imported_at": "2026-12-30T10:00:01Z",
            }
        ])
        policy = _sample_policy()
        res = self.store.discover_models(policy=policy)
        self.assertIn("非线/kimi-k3.2-flash", res["newly_discovered"])
        self.assertNotIn("openai/kimi-k3.1-pro", res["newly_discovered"])
        self.assertIn("非线/kimi-k3.2-flash", res["unpriced_models"])
        self.assertNotIn("nonelinear/glm-5.4", res["unpriced_models"])

    def test_sync_policy_pricing_locks_and_preserves_raw_currency(self) -> None:
        policy = _sample_policy()
        res = self.store.sync_policy_pricing(policy)
        self.assertEqual(res["synced"], 2)
        self.assertEqual(res["activated"], 2)
        p = self.store.get_active_price("nonelinear/glm-5.4", "channel")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertTrue(p["is_locked"])
        self.assertEqual(p["source_priority"], "P2")
        self.assertEqual(p["fx_rate_cny_per_usd"], 7.0)
        self.assertEqual(p["raw_payload"]["raw_currency"], "CNY")

        # Duplicate sync is unchanged.
        res2 = self.store.sync_policy_pricing(policy)
        self.assertEqual(res2["unchanged"], 2)
        self.assertEqual(res2["activated"], 0)

    def test_record_price_version_guards_and_rollback(self) -> None:
        m = "test/model-a"
        base = self.store.record_price_version(
            model_id=m,
            track="channel",
            source_priority="P2",
            source_name="manual",
            input_per_1m_usd=1.0,
            output_per_1m_usd=2.0,
            is_locked=False,
        )
        self.assertEqual(base["action"], "activated")

        # >3x jump quarantined
        hi = self.store.record_price_version(
            model_id=m, track="channel", source_priority="P2", source_name="api",
            input_per_1m_usd=4.0, output_per_1m_usd=2.0,
        )
        self.assertEqual(hi["action"], "quarantined")
        self.assertIn("jump_high:input_per_1m_usd", hi["anomaly_flags"])

        # <0.2x jump quarantined
        lo = self.store.record_price_version(
            model_id=m, track="channel", source_priority="P2", source_name="api",
            input_per_1m_usd=0.1, output_per_1m_usd=2.0,
        )
        self.assertEqual(lo["action"], "quarantined")
        self.assertIn("jump_low:input_per_1m_usd", lo["anomaly_flags"])

        # Sudden zero quarantined
        zero = self.store.record_price_version(
            model_id=m, track="channel", source_priority="P2", source_name="api",
            input_per_1m_usd=0.0, output_per_1m_usd=2.0,
        )
        self.assertEqual(zero["action"], "quarantined")
        self.assertIn("sudden_zero:input_per_1m_usd", zero["anomaly_flags"])

        # Lower-priority >5% conflict -> pending_review
        conflict = self.store.record_price_version(
            model_id=m, track="channel", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=1.2, output_per_1m_usd=2.0,
        )
        self.assertEqual(conflict["action"], "pending_review")
        self.assertIn("source_conflict", conflict["anomaly_flags"])

        # Active price unchanged after quarantined/pending writes
        self.assertEqual(self.store.get_active_price(m, "channel")["input_per_1m_usd"], 1.0)

        # Duplicate skipped
        dup = self.store.record_price_version(
            model_id=m, track="channel", source_priority="P2", source_name="manual",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0,
        )
        self.assertEqual(dup["action"], "unchanged")

        # Valid update activates new version, then rollback appends v_new (never overwrites)
        upd = self.store.record_price_version(
            model_id=m, track="channel", source_priority="P1", source_name="provider_api",
            input_per_1m_usd=1.5, output_per_1m_usd=2.5, is_locked=True,
        )
        self.assertEqual(upd["action"], "activated")

        # Unlocked overwrite against locked price -> pending_review/locked_conflict
        locked_blk = self.store.record_price_version(
            model_id=m, track="channel", source_priority="P1", source_name="provider_api",
            input_per_1m_usd=1.6, output_per_1m_usd=2.5, is_locked=False,
        )
        self.assertEqual(locked_blk["action"], "pending_review")
        self.assertIn("locked_conflict", locked_blk["anomaly_flags"])

        v1 = base["record"]["version"]
        rb = self.store.rollback_price_version(model_id=m, track="channel", target_version=v1)
        self.assertEqual(rb["action"], "activated")
        self.assertGreater(rb["record"]["version"], upd["record"]["version"])
        self.assertEqual(rb["record"]["input_per_1m_usd"], 1.0)

        # Reference track diff against channel
        self.store.record_price_version(
            model_id=m, track="reference", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=2.0, output_per_1m_usd=4.0,
        )
        d = self.store.diff_prices(model_id=m, track=None)
        self.assertEqual(d["mode"], "channel_vs_reference")
        self.assertTrue(d["has_changes"])
        d_ver = self.store.diff_prices(model_id=m, track="channel")
        self.assertEqual(d_ver["mode"], "version_diff")
        self.assertTrue(d_ver["has_changes"])

    def test_refresh_pricing_dry_run_does_not_write(self) -> None:
        fresh_db = self.data_dir / "dry.sqlite3"
        with Ledger(fresh_db, read_only=False) as ro_init:
            pass
        before = _sha256(fresh_db)
        with Ledger(fresh_db, read_only=True) as ro_ledger:
            res = ro_ledger.intelligence().refresh_pricing(
                policy=_sample_policy(),
                sources=("openrouter",),
                online=True,
                dry_run=True,
                fetcher=lambda url: {"data": [{"id": "nonelinear/glm-5.4", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}]},
            )
        after = _sha256(fresh_db)
        self.assertEqual(before, after)
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["sources"]["openrouter"]["matched"], 1)

    def test_benchmarks_dedup_harness_isolation_normalization_staleness(self) -> None:
        self.assertAlmostEqual(normalize_benchmark_score(0.75, "0_1"), 75.0)
        self.assertAlmostEqual(normalize_benchmark_score(82.5, "0_100"), 82.5)
        self.assertIsNotNone(normalize_benchmark_score(1350.0, "elo"))
        self.assertIsNone(normalize_benchmark_score(120.0, "tok_per_sec"))
        self.assertIsNone(normalize_benchmark_score(450.0, "ms"))

        old_date = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat().replace("+00:00", "Z")
        fresh_date = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        imp1 = self.store.import_benchmarks([
            {
                "model_id": "m/a",
                "source_name": "artificial_analysis",
                "benchmark_name": "SWE-bench Verified",
                "benchmark_version": "v1",
                "dimension": "coding",
                "score": 60.0,
                "score_scale": "0_100",
                "agent_harness": "openhands",
                "origin_id": "swe-ma-v1",
                "credibility_weight": 0.6,
                "measured_at": fresh_date,
            },
            {
                "model_id": "m/a",
                "source_name": "swe_bench",
                "benchmark_name": "SWE-bench Verified",
                "benchmark_version": "v1",
                "dimension": "coding",
                "score": 62.0,
                "score_scale": "0_100",
                "agent_harness": "openhands",
                "origin_id": "swe-ma-v1",
                "credibility_weight": 0.9,
                "measured_at": fresh_date,
            },
            {
                "model_id": "m/b",
                "source_name": "terminal_bench",
                "benchmark_name": "Terminal-Bench",
                "benchmark_version": "v1",
                "dimension": "coding",
                "score": 70.0,
                "score_scale": "0_100",
                "agent_harness": "mini-swe-agent",
                "origin_id": "tb-mb-v1",
                "measured_at": old_date,
            },
        ])
        self.assertEqual(imp1["superseded_lower_weight"], 1)
        self.assertEqual(imp1["inserted"] - imp1["superseded_lower_weight"], 2)

        # Duplicate lower-weight import skipped
        imp2 = self.store.import_benchmarks([
            {
                "model_id": "m/a",
                "source_name": "artificial_analysis",
                "benchmark_name": "SWE-bench Verified",
                "benchmark_version": "v1",
                "dimension": "coding",
                "score": 55.0,
                "score_scale": "0_100",
                "agent_harness": "openhands",
                "origin_id": "swe-ma-v1",
                "credibility_weight": 0.5,
                "measured_at": fresh_date,
            }
        ])
        self.assertEqual(imp2["skipped_duplicate"], 1)

        cmp_all = self.store.compare_benchmarks(dimension="coding")
        self.assertTrue(cmp_all["harness_warning"])
        self.assertEqual(cmp_all["harnesses_seen"], ["mini-swe-agent", "openhands"])

        cmp_iso = self.store.compare_benchmarks(dimension="coding", harness="openhands")
        self.assertFalse(cmp_iso["harness_warning"])
        self.assertEqual(len(cmp_iso["rankings"]), 1)
        self.assertEqual(cmp_iso["rankings"][0]["weighted_score"], 62.0)

        stale = self.store.benchmark_staleness(stale_days=30)
        self.assertEqual(stale["stale_count"], 1)
        self.assertEqual(stale["stale_sources"], ["terminal_bench"])

    def test_bayesian_fusion_expected_cost_drift_and_recommend(self) -> None:
        # Smooth monotonic blend across n=0, 3, 15, 50, 150
        weights = [
            bayesian_shrinkage_fusion(prior_score=60.0, local_success_rate=0.9, local_effective_n=n, prior_strength=15.0)["local_weight"]
            for n in (0, 3, 15, 50, 150)
        ]
        self.assertEqual(weights[0], 0.0)
        self.assertTrue(all(weights[i] < weights[i + 1] for i in range(len(weights) - 1)))
        self.assertAlmostEqual(weights[2], 0.5, places=4)

        # Cheap unreliable model has HIGHER expected total cost than pricier reliable model
        cheap_bad = estimate_expected_total_cost(single_call_cost_usd=0.05, first_pass_success_prob=0.25)
        pricey_good = estimate_expected_total_cost(single_call_cost_usd=0.10, first_pass_success_prob=0.90)
        self.assertGreater(cheap_bad["expected_total_cost_usd"], pricey_good["expected_total_cost_usd"])
        self.assertFalse(estimate_expected_total_cost(single_call_cost_usd=None, first_pass_success_prob=0.8)["cost_available"])

        # Drift detection
        no_drift = detect_model_drift([True] * 20, window_size=10, drop_threshold=0.25)
        self.assertFalse(no_drift["drift_detected"])
        drift = detect_model_drift([True] * 10 + [True, False, False, False, False, False, False, False, True, False], window_size=10, drop_threshold=0.25)
        self.assertTrue(drift["drift_detected"])

        # Synthetic samples must be excluded from local verified outcomes in build_model_profile
        self.store.record_price_version(
            model_id="cheap/m", track="channel", source_priority="P2", source_name="manual",
            input_per_1m_usd=0.5, output_per_1m_usd=1.0,
        )
        self.store.record_price_version(
            model_id="nonelinear/claude-fable-5.2", track="channel", source_priority="P2", source_name="manual",
            input_per_1m_usd=3.0, output_per_1m_usd=15.0,
        )
        self.store.record_price_version(
            model_id="good/m", track="channel", source_priority="P2", source_name="manual",
            input_per_1m_usd=2.0, output_per_1m_usd=4.0,
        )
        self.store.import_benchmarks([
            {"model_id": "cheap/m", "source_name": "swe_bench", "benchmark_name": "SWE", "dimension": "coding", "score": 30.0, "score_scale": "0_100"},
            {"model_id": "good/m", "source_name": "swe_bench", "benchmark_name": "SWE", "dimension": "coding", "score": 85.0, "score_scale": "0_100"},
            {"model_id": "nonelinear/claude-fable-5.2", "source_name": "swe_bench", "benchmark_name": "SWE", "dimension": "coding", "score": 92.0, "score_scale": "0_100"},
        ])
        self.ledger.record_sample(
            task={"task_id": "syn-1", "task_class": "simple_edit", "summary": "test sample", "risk_level": "low", "reversible": True, "sample_kind": "test"},
            attempts=[{"call_id": "c-syn", "model_id": "cheap/m", "role": "executor", "phase": "execute", "status": "completed", "sample_kind": "test"}],
            outcome={"status": "pass", "verification_type": "deterministic"},
            attributions=[{"participant_id": "c-syn", "model_id": "cheap/m", "role": "executor", "contribution": "initial_correct"}],
            policy_version="v-test",
            system_mode="active",
        )
        prof = self.store.build_model_profile("cheap/m", task_class="simple_edit", role="executor")
        self.assertEqual(prof["local_verified"]["effective_n"], 0)

        rec = self.store.recommend_models(
            task_class="simple_edit",
            role="executor",
            candidates=["cheap/m", "good/m", "nonelinear/claude-fable-5.2"],
            policy=_sample_policy(),
            min_score=60.0,
        )
        self.assertEqual(rec["recommended"], "good/m")
        excluded_map = {e["model_id"]: e["reason"] for e in rec["excluded"]}
        self.assertIn("nonelinear/claude-fable-5.2", excluded_map)
        self.assertIn("cheap/m", excluded_map)

    def test_reconcile_telemetry_multi_turn_warning(self) -> None:
        self.ledger.record_task(
            task_id="t-mt", task_class="simple_edit", summary="multi turn", risk_level="low", reversible=True,
            mode="normal", budget_mode="normal", task_budget_usd=1.0, max_calls=5,
            execution_path="direct", deliberation_level="D0", policy_version="v-test", system_mode="active",
        )
        self.ledger.record_call(
            call_id="call-mt", task_id="t-mt", model_id="nonelinear/glm-5.4", role="executor", phase="execute",
            input_tokens=None, output_tokens=None, latency_ms=None, status="completed",
        )
        self.ledger.import_telemetry_events([
            {
                "event_key": "mt-1", "source": "zed_log", "event_type": "Agent Turn Completed", "thread_id": "th-mt",
                "model": "nonelinear/glm-5.4", "canonical_model_id": "nonelinear/glm-5.4", "turn_time_ms": 500,
                "session_anchor": "sess-mt", "line_no": 1, "imported_at": "2026-12-30T01:00:00Z",
            },
            {
                "event_key": "mt-2", "source": "zed_log", "event_type": "Agent Turn Completed", "thread_id": "th-mt",
                "model": "nonelinear/glm-5.4", "canonical_model_id": "nonelinear/glm-5.4", "turn_time_ms": 600,
                "session_anchor": "sess-mt", "line_no": 2, "imported_at": "2026-12-30T01:01:00Z",
            },
            {
                "event_key": "mt-3", "source": "zed_log", "event_type": "completion", "thread_id": "th-mt",
                "model": "nonelinear/glm-5.4", "canonical_model_id": "nonelinear/glm-5.4",
                "input_tokens": 1000, "output_tokens": 200, "turn_time_ms": 500,
                "session_anchor": "sess-mt", "line_no": 3, "imported_at": "2026-12-30T01:00:05Z",
            },
        ])
        res = self.ledger.reconcile_telemetry(
            links=[{"thread_id": "th-mt", "task_id": "t-mt", "call_id": "call-mt"}],
            enrich_null_fields=True,
        )
        self.assertEqual(len(res["multi_turn_warnings"]), 1)
        self.assertEqual(res["multi_turn_warnings"][0]["thread_id"], "th-mt")
        self.assertEqual(res["multi_turn_warnings"][0]["note"], "thread_aggregate_filled_into_single_call")

    def test_suggest_upstream_candidates_scoring_and_precision(self) -> None:
        upstream = [
            {"model_id": "nonelinear/deepseek-v4.1-flash-1214", "source_name": "litellm", "input_per_1m_usd": 0.1, "output_per_1m_usd": 0.2},
            {"model_id": "deepseek/deepseek-v4.1-flash-1214", "source_name": "openrouter", "input_per_1m_usd": 0.12, "output_per_1m_usd": 0.25},
            {"model_id": "deepseek/deepseek-v4.1-flash", "source_name": "openrouter", "input_per_1m_usd": 0.11, "output_per_1m_usd": 0.22},
            {"model_id": "deepseek/deepseek-v4.1-flash-thinking", "source_name": "openrouter", "input_per_1m_usd": 0.2, "output_per_1m_usd": 0.4},
            {"model_id": "deepseek/deepseek-v4.1-chat", "source_name": "openrouter", "input_per_1m_usd": 0.3, "output_per_1m_usd": 0.6},
            {"model_id": "deepseek/deepseek-v4.1-chat-preview", "source_name": "openrouter", "input_per_1m_usd": 0.35, "output_per_1m_usd": 0.65},
            {"model_id": "openai/gpt-5.4", "source_name": "openrouter", "input_per_1m_usd": 2.0, "output_per_1m_usd": 8.0},
            {"model_id": "openai/gpt-40", "source_name": "openrouter", "input_per_1m_usd": 5.0, "output_per_1m_usd": 15.0},
        ]
        cands = suggest_upstream_candidates("nonelinear/deepseek-v4.1-flash-1214", upstream, limit=10)
        by_id = {c["model_id"]: (c["score"], c["match_reason"]) for c in cands}
        self.assertEqual(by_id["nonelinear/deepseek-v4.1-flash-1214"], (100, "exact"))
        self.assertEqual(by_id["deepseek/deepseek-v4.1-flash-1214"], (95, "bare_name_exact"))
        self.assertEqual(by_id["deepseek/deepseek-v4.1-flash"], (85, "date_stripped_exact"))
        self.assertEqual(by_id["deepseek/deepseek-v4.1-flash-thinking"], (70, "family_prefix"))
        self.assertEqual(by_id["deepseek/deepseek-v4.1-chat"], (50, "token_overlap"))
        # Jaccard = 2/5 = 0.4 < 0.5 must be excluded.
        self.assertNotIn("deepseek/deepseek-v4.1-chat-preview", by_id)
        # Verify descending score order and limit truncation.
        scores = [c["score"] for c in cands]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(len(suggest_upstream_candidates("nonelinear/deepseek-v4.1-flash-1214", upstream, limit=2)), 2)

        # Unrelated models must not false-match.
        self.assertEqual(suggest_upstream_candidates("nonelinear/glm-5.4", upstream), [])
        self.assertEqual(suggest_upstream_candidates("openai/gpt-4", upstream), [])

    def test_explicit_mapping_diff_and_read_only_preview(self) -> None:
        # Secret in notes must be rejected.
        with self.assertRaises(ValueError):
            self.store.set_model_mapping(
                "非线/minimax-m4",
                upstream_model="minimax/minimax-m4",
                notes="sk-1234567890abcdefghijklmnop",
            )

        # Record local channel price and upstream reference price.
        self.store.record_price_version(
            model_id="非线/minimax-m4", track="channel", source_priority="P1", source_name="manual",
            input_per_1m_usd=1.0, output_per_1m_usd=4.0, is_locked=True,
        )
        self.store.record_price_version(
            model_id="minimax/minimax-m4", track="reference", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=0.8, output_per_1m_usd=3.2,
        )
        # Before mapping: diff_prices(track=None) has no reference price.
        diff_before = self.store.diff_prices(model_id="非线/minimax-m4")
        self.assertIsNone(diff_before.get("reference_model_id"))
        self.assertEqual(diff_before["changes"]["input_per_1m_usd"]["old"], None)

        # Explicit human-confirmed mapping enables cross-track resolution & diff.
        m1 = self.store.set_model_mapping(
            "非线/minimax-m4",
            upstream_model="minimax/minimax-m4",
            canonical_alias="minimax-m4",
            notes="confirmed by user",
        )
        self.assertEqual(m1["upstream_model"], "minimax/minimax-m4")
        self.assertEqual(m1["canonical_alias"], "minimax-m4")

        eff = self.store.resolve_effective_price("非线/minimax-m4")
        self.assertEqual(eff["effective_track"], "channel")
        self.assertEqual(eff["reference"]["model_id"], "minimax/minimax-m4")

        diff_after = self.store.diff_prices(model_id="非线/minimax-m4")
        self.assertEqual(diff_after["reference_model_id"], "minimax/minimax-m4")
        self.assertAlmostEqual(diff_after["changes"]["input_per_1m_usd"]["old"], 0.8)
        self.assertAlmostEqual(diff_after["changes"]["input_per_1m_usd"]["new"], 1.0)

        # None preserves existing field; empty string clears it.
        m2 = self.store.set_model_mapping("非线/minimax-m4", canonical_alias="")
        self.assertEqual(m2["upstream_model"], "minimax/minimax-m4")
        self.assertIsNone(m2["canonical_alias"])

        # Preview must be strictly read-only and never mutate the DB.
        db_file = self.db_path
        before_sha = _sha256(db_file)
        offline_prev = self.store.preview_upstream_candidates(online=False)
        self.assertTrue(offline_prev["advisory_only"])
        self.assertIn("offline_mode", offline_prev["note"])

        def _fake_fetch(url: str) -> Any:
            if "openrouter" in url:
                return {"data": [{"id": "minimax/minimax-m4", "pricing": {"prompt": "0.0000008", "completion": "0.0000032"}}]}
            return {"minimax/minimax-m4-fast": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}}

        online_prev = self.store.preview_upstream_candidates(
            models=["非线/minimax-m4", "非线/unmapped-x"],
            online=True,
            fetcher=_fake_fetch,
            limit_per_model=3,
        )
        self.assertTrue(online_prev["advisory_only"])
        by_m = {item["model_id"]: item for item in online_prev["models"]}
        self.assertEqual(by_m["非线/minimax-m4"]["upstream_model"], "minimax/minimax-m4")
        self.assertEqual(by_m["非线/minimax-m4"]["candidates"][0]["match_reason"], "bare_name_exact")
        self.assertEqual(by_m["非线/unmapped-x"]["candidates"], [])
        self.assertEqual(_sha256(db_file), before_sha)


class TestModelIntelligenceCLI(unittest.TestCase):
    def test_uninitialized_read_only_and_dry_run_never_create_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "fresh"
            db = data_dir / "ledger.sqlite3"

            for argv in (
                ["intelligence", "status"],
                ["intelligence", "candidates"],
                ["intelligence", "refresh", "--dry-run"],
                ["pricing", "refresh", "--dry-run"],
                ["pricing", "history"],
                ["pricing", "diff", "--model", "nonelinear/glm-5.4"],
                ["pricing", "estimate", "--model", "nonelinear/glm-5.4", "--input-tokens", "10000", "--output-tokens", "2000"],
                ["benchmarks", "compare", "--dimension", "coding"],
                ["benchmarks", "refresh"],
                ["models", "profile", "--model", "nonelinear/glm-5.4"],
                ["models", "recommend", "--task-class", "simple_edit"],
                ["models", "--rank", "--models", "a/m1,b/m2"],
            ):
                rc, out = _run_cli(["--data-dir", str(data_dir), *argv])
                self.assertEqual(rc, 0, f"{argv} failed: {out}")
                self.assertFalse(db.exists(), f"{argv} unexpectedly created ledger DB")

            # Write commands must fail with exit code 2 on uninitialized ledger.
            for argv in (
                ["intelligence", "discover"],
                ["intelligence", "map", "--model", "x/y", "--upstream-model", "openai/y"],
                ["intelligence", "refresh"],
                ["pricing", "set", "--model", "x/y", "--track", "channel", "--input", '{"input_per_1m_usd":1,"output_per_1m_usd":2}'],
                ["pricing", "refresh"],
                ["pricing", "rollback", "--model", "x/y", "--track", "channel", "--version", "1"],
                ["benchmarks", "import", "--input", "[]"],
            ):
                rc, out = _run_cli(["--data-dir", str(data_dir), *argv])
                self.assertEqual(rc, 2, f"{argv} expected rc=2, got {rc}: {out}")
                self.assertFalse(db.exists(), f"{argv} unexpectedly created ledger DB")

    def test_cli_end_to_end_write_and_read_on_initialized_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = _init_temp_env(tmp)
            rc, disc = _run_cli(["--data-dir", str(data_dir), "intelligence", "discover"])
            self.assertEqual(rc, 0, disc)
            self.assertIn("total_seen", disc)

            # map without any field fails with exit code 2.
            rc, bad_map = _run_cli(["--data-dir", str(data_dir), "intelligence", "map", "--model", "cli/test-model"])
            self.assertEqual(rc, 2, bad_map)

            rc, mset = _run_cli([
                "--data-dir", str(data_dir),
                "intelligence", "map", "--model", "cli/test-model",
                "--upstream-model", "vendor/test-model",
                "--canonical-alias", "test-model",
                "--notes", "manual confirm",
            ])
            self.assertEqual(rc, 0, mset)
            self.assertEqual(mset["upstream_model"], "vendor/test-model")
            self.assertEqual(mset["canonical_alias"], "test-model")

            rc, cands = _run_cli([
                "--data-dir", str(data_dir),
                "intelligence", "candidates", "--model", "cli/test-model",
            ])
            self.assertEqual(rc, 0, cands)
            self.assertTrue(cands["advisory_only"])
            self.assertEqual(cands["models"][0]["upstream_model"], "vendor/test-model")

            rc, mclr = _run_cli([
                "--data-dir", str(data_dir),
                "intelligence", "map", "--model", "cli/test-model",
                "--canonical-alias", "",
            ])
            self.assertEqual(rc, 0, mclr)
            self.assertEqual(mclr["upstream_model"], "vendor/test-model")
            self.assertIsNone(mclr["canonical_alias"])

            rc, pset = _run_cli([
                "--data-dir", str(data_dir),
                "pricing", "set", "--model", "cli/test-model",
                "--track", "channel", "--priority", "P1", "--source", "manual", "--lock",
                "--input", json.dumps({"input_per_1m_usd": 1.25, "output_per_1m_usd": 5.0}),
            ])
            self.assertEqual(rc, 0, pset)
            self.assertEqual(pset["action"], "activated")

            rc, est = _run_cli([
                "--data-dir", str(data_dir),
                "pricing", "estimate", "--model", "cli/test-model",
                "--input-tokens", "1000000", "--output-tokens", "100000",
            ])
            self.assertEqual(rc, 0, est)
            self.assertAlmostEqual(est["total_cost_usd"], 1.75, places=6)

            rc, bimp = _run_cli([
                "--data-dir", str(data_dir),
                "benchmarks", "import",
                "--input", json.dumps([
                    {
                        "model_id": "cli/test-model",
                        "source_name": "swe_bench",
                        "benchmark_name": "SWE-bench Verified",
                        "dimension": "coding",
                        "score": 78.0,
                        "score_scale": "0_100",
                    }
                ]),
            ])
            self.assertEqual(rc, 0, bimp)
            self.assertEqual(bimp["inserted"], 1)

            rc, prof = _run_cli(["--data-dir", str(data_dir), "models", "profile", "--model", "cli/test-model", "--task-class", "simple_edit"])
            self.assertEqual(rc, 0, prof)
            self.assertTrue(prof["ledger_exists"])

            rc, rank = _run_cli(["--data-dir", str(data_dir), "models", "--rank", "--models", "cli/test-model"])
            self.assertEqual(rc, 0, rank)
            self.assertIn("rankings", rank)


class TestModelIntelligenceFixesAndClosure(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir(parents=True)
        self.db_path = self.data_dir / "ledger.sqlite3"
        self.ledger = Ledger(self.db_path)
        self.addCleanup(self.ledger.close)
        self.store = self.ledger.intelligence()
        self.store.ensure_tables()

    def test_01_reference_only_isolated_and_available_models_boundary(self) -> None:
        self.store.record_price_version(
            model_id="local/a", track="channel", source_priority="P2", source_name="policy_active",
            input_per_1m_usd=2.0, output_per_1m_usd=4.0,
        )
        self.store.set_model_mapping("local/a", upstream_model="vendor/a")
        self.store.record_price_version(
            model_id="vendor/a", track="reference", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0,
        )
        # Simulate upstream mapping stored on a record that was originally discovered from openrouter:
        # it must survive subsequent ensure_tables() calls without being downgraded.
        self.store.register_model("vendor/mapped", discovered_from="openrouter")
        self.store.set_model_mapping("vendor/mapped", upstream_model="vendor/up")
        self.store.register_model("vendor/mapped")  # discovered_from default manual keeps local
        with self.ledger.transaction():
            self.ledger._conn.execute(
                "UPDATE model_registry SET discovered_from = 'openrouter', model_kind = 'local' WHERE model_id = 'vendor/mapped'"
            )
        IntelligenceStore(self.ledger._conn).ensure_tables()
        kind_mapped = self.store.list_models()
        mapped_kind = {m["model_id"]: m["model_kind"] for m in kind_mapped}["vendor/mapped"]
        self.assertEqual(mapped_kind, "local")

        self.assertEqual({m["model_id"]: m["model_kind"] for m in self.store.list_models()}["vendor/a"], "reference_only")

        # Benchmark-only upstream model also becomes reference_only.
        self.store.import_benchmarks([
            {
                "model_id": "bench-only/model-x", "source_name": "livebench",
                "benchmark_name": "LiveBench", "dimension": "overall",
                "score": 88.0, "score_scale": "0_100", "origin_id": "lb-x-1",
            }
        ])

        rec_default = self.store.recommend_models(task_class="simple_edit", policy=_sample_policy())
        rec_ids = {r["model_id"] for r in rec_default["ranked"]}
        self.assertNotIn("vendor/a", rec_ids)
        self.assertNotIn("bench-only/model-x", rec_ids)

        rec_explicit = self.store.recommend_models(
            task_class="simple_edit",
            candidates=["local/a", "vendor/a", "bench-only/model-x"],
            policy=_sample_policy(),
        )
        self.assertEqual({r["model_id"] for r in rec_explicit["ranked"]}, {"local/a"})
        reasons = {e["model_id"]: e["reason"] for e in rec_explicit["excluded"]}
        self.assertEqual(reasons["vendor/a"], "reference_only_not_local")

        rec_avail = self.store.recommend_models(
            task_class="simple_edit",
            candidates=["local/a"],
            available_models=["nonelinear/other"],
            policy=_sample_policy(),
        )
        self.assertEqual(rec_avail["ranked"], [])
        self.assertEqual(rec_avail["excluded"][0]["reason"], "not_in_available_models")

        # Manual mapping made to a record whose discovered_from stays openrouter must NOT be
        # downgraded by a fresh IntelligenceStore.ensure_tables().
        self.store.record_price_version(
            model_id="vendor/promoted", track="reference", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0,
        )
        # Directly set upstream_model (emulating human promotion without changing discovered_from):
        with self.ledger.transaction():
            self.ledger._conn.execute(
                "UPDATE model_registry SET model_kind = 'local', upstream_model = 'vendor/promoted-up' "
                "WHERE model_id = 'vendor/promoted'"
            )
        IntelligenceStore(self.ledger._conn).ensure_tables()
        kinds = {m["model_id"]: m["model_kind"] for m in self.store.list_models()}
        self.assertEqual(kinds["vendor/promoted"], "local")

    def test_02_explicit_min_score_excludes_unknown_score(self) -> None:
        self.store.record_price_version(
            model_id="local/unknown-score", track="channel", source_priority="P2", source_name="policy_active",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0,
        )
        pol = _sample_policy()
        rec_strict = self.store.recommend_models(
            task_class="simple_edit", candidates=["local/unknown-score"], min_score=99.0, policy=pol,
        )
        self.assertEqual(rec_strict["ranked"], [])
        self.assertEqual(rec_strict["recommended"], None)
        self.assertEqual(rec_strict["excluded"][0]["reason"], "unknown_score_below_min_score")

        rec_implicit = self.store.recommend_models(
            task_class="simple_edit", candidates=["local/unknown-score"], policy=pol,
        )
        self.assertEqual(len(rec_implicit["ranked"]), 1)
        self.assertEqual(rec_implicit["ranked"][0]["capability_gate_status"], "unknown_score_allowed_implicit_gate")

    def test_03_locked_price_change_quarantined_except_policy_authoritative(self) -> None:
        r1 = self.store.record_price_version(
            model_id="locked/m", track="channel", source_priority="P2", source_name="policy_active",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0, is_locked=True,
        )
        self.assertEqual(r1["action"], "activated")
        r2 = self.store.record_price_version(
            model_id="locked/m", track="channel", source_priority="P1", source_name="manual",
            input_per_1m_usd=1.02, output_per_1m_usd=2.04, is_locked=True,
        )
        self.assertEqual(r2["action"], "pending_review")
        self.assertIn("locked_conflict", r2["anomaly_flags"])
        self.assertEqual(self.store.get_active_price("locked/m", "channel")["input_per_1m_usd"], 1.0)

        pol = {"pricing": {"version": "v2", "models": {"locked/m": {"input_per_1m_usd": 1.1, "output_per_1m_usd": 2.2}}}}
        sync_res = self.store.sync_policy_pricing(pol)
        self.assertEqual(sync_res["activated"], 1)
        self.assertEqual(self.store.get_active_price("locked/m", "channel")["input_per_1m_usd"], 1.1)

        rb = self.store.rollback_price_version(model_id="locked/m", track="channel", target_version=1)
        self.assertEqual(rb["action"], "activated")
        self.assertEqual(self.store.get_active_price("locked/m", "channel")["input_per_1m_usd"], 1.0)

    def test_04_local_stats_deduplicate_task_cost_without_call_join_amplification(self) -> None:
        for task_id, cost_pair, status, fp, rw, meta in (
            ("t-real-1", (0.1, 0.1), "pass", True, False, {}),
            ("t-synth-1", (0.5, 0.5), "pass", True, False, {"sample_kind": "test"}),
        ):
            self.ledger.record_task(
                task_id=task_id, task_class="simple_edit", risk_level="low", reversible=True,
                mode="auto", budget_mode="soft", max_calls=5, policy_version="v1",
                system_mode="active", metadata=meta,
            )
            for idx, c in enumerate(cost_pair):
                self.ledger.record_call(
                    call_id=f"{task_id}-c{idx}", task_id=task_id, role="executor", phase="execute",
                    model_id="m/multi-call", status="completed", cost_usd=c,
                )
            self.ledger.record_outcome(
                task_id, status=status, verification_type="deterministic",
                first_pass_success=fp, rework_required=rw,
            )
        stats = self.store._local_verified_stats("m/multi-call")
        self.assertEqual(stats["effective_n"], 1)
        self.assertEqual(stats["pass_count"], 1)
        self.assertAlmostEqual(stats["total_known_cost_usd"], 0.2, places=6)
        self.assertAlmostEqual(stats["avg_task_cost_usd"], 0.2, places=6)
        self.assertEqual(stats["first_pass_rate"], 1.0)
        self.assertEqual(stats["rework_rate"], 0.0)

    def test_05_benchmark_prior_does_not_mix_harnesses(self) -> None:
        records = []
        for harness, score in (("h1", 20.0), ("h2", 90.0)):
            records.append({
                "model_id": "m/harnessed", "source_name": "manual",
                "benchmark_name": f"Bench-{harness}", "dimension": "coding",
                "score": score, "score_scale": "0_100", "agent_harness": harness,
                "origin_id": f"o-{harness}",
            })
        # Put two records into h2 so h2 dominates by total weight deterministically.
        records.append({
            "model_id": "m/harnessed", "source_name": "manual",
            "benchmark_name": "Bench-h2-extra", "dimension": "coding",
            "score": 90.0, "score_scale": "0_100", "agent_harness": "h2",
            "origin_id": "o-h2-b",
        })
        # Note: different benchmark_name also separates compatibility groups; give h2 two entries
        # under the same benchmark_name so it is one group of weight 2 vs h1 weight 1.
        records[2]["benchmark_name"] = "Bench-h2"
        records[0]["benchmark_name"] = "SameBench"
        records[1]["benchmark_name"] = "SameBench"
        records[2]["benchmark_name"] = "SameBench"
        self.store.import_benchmarks(records)

        prior = self.store._benchmark_prior_for_model("m/harnessed")
        self.assertEqual(prior["prior_score"], 90.0)
        self.assertTrue(prior["harness_warning"])
        self.assertEqual(prior["excluded_incompatible_records"], 1)
        self.assertEqual(prior["harnesses_seen"], ["h1", "h2"])

        prior_h1 = self.store._benchmark_prior_for_model("m/harnessed", harness="h1")
        self.assertEqual(prior_h1["prior_score"], 20.0)

    def test_06_filter_to_known_with_empty_known_set_matches_nothing(self) -> None:
        or_payload = {"data": [{"id": "anything/model", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}]}
        for dry in (True, False):
            res = self.store.refresh_pricing(
                policy=None, sources=("openrouter",), online=True, dry_run=dry,
                filter_to_known=True, fetcher=lambda _url: or_payload,
            )
            self.assertEqual(res["sources"]["openrouter"]["matched"], 0)
            self.assertEqual(res["sources"]["openrouter"].get("activated", 0), 0)
        self.assertIsNone(self.store.get_active_price("anything/model", "reference"))

    def test_07_expired_same_price_reverified_not_unchanged(self) -> None:
        kwargs = dict(
            model_id="ttl/m", track="reference", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0, ttl_hours=1,
        )
        self.store.record_price_version(**kwargs)
        unexpired = self.store.record_price_version(**kwargs)
        self.assertEqual(unexpired["action"], "unchanged")

        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        with self.ledger.transaction():
            self.ledger._conn.execute(
                "UPDATE model_price_versions SET expires_at = ? WHERE model_id = 'ttl/m' AND status = 'active'",
                (past,),
            )
        rev = self.store.record_price_version(**kwargs)
        self.assertEqual(rev["action"], "reverified")
        self.assertEqual(rev["record"]["version"], 2)
        exp_dt = datetime.fromisoformat(rev["record"]["expires_at"].replace("Z", "+00:00"))
        self.assertGreater(exp_dt, datetime.now(timezone.utc))
        hist = self.store.list_price_history(model_id="ttl/m", track="reference")
        by_v = {h["version"]: h for h in hist}
        self.assertEqual(by_v[1]["status"], "superseded")

    def test_08_bare_reference_key_consistent_dry_and_write_and_fallback(self) -> None:
        self.store.register_model("local/abc")
        or_payload = {
            "data": [
                {"id": "abc", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
                {"id": "other-vendor/abc", "pricing": {"prompt": "0.000009", "completion": "0.000009"}},
            ]
        }
        dry = self.store.refresh_pricing(
            policy=None, sources=("openrouter",), online=True, dry_run=True,
            fetcher=lambda _url: or_payload,
        )
        write = self.store.refresh_pricing(
            policy=None, sources=("openrouter",), online=True, dry_run=False,
            fetcher=lambda _url: or_payload,
        )
        self.assertEqual(dry["sources"]["openrouter"]["matched"], 1)
        self.assertEqual(write["sources"]["openrouter"]["matched"], 1)
        self.assertEqual(write["sources"]["openrouter"]["activated"], 1)

        eff = self.store.resolve_effective_price("local/abc")
        self.assertEqual(eff["effective_track"], "reference")
        self.assertIsNone(eff["channel"])
        self.assertTrue(any(w.startswith("bare_name_reference_fallback:abc") for w in eff["warnings"]))

    def test_09_diff_long_context_tiers_order_insensitive(self) -> None:
        base = {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}
        t_a = [{"threshold_tokens": 200000, "input_per_1m_usd": 2.0}, {"threshold_tokens": 500000, "input_per_1m_usd": 3.0}]
        t_a_reordered = list(reversed(t_a))
        t_b = [{"threshold_tokens": 200000, "input_per_1m_usd": 4.0}, {"threshold_tokens": 500000, "input_per_1m_usd": 3.0}]
        same = diff_price_entries({**base, "long_context_tiers": t_a}, {**base, "long_context_tiers": t_a_reordered})
        self.assertFalse(same["has_changes"])
        diff = diff_price_entries({**base, "long_context_tiers": t_a}, {**base, "long_context_tiers": t_b})
        self.assertTrue(diff["has_changes"])
        self.assertIn("long_context_tiers", diff["changes"])

    def test_10_unpriced_vs_missing_channel_and_drift_window_guard(self) -> None:
        self.store.register_model("ref-only/m")
        self.store.record_price_version(
            model_id="ref-only/m", track="reference", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0,
        )
        self.store.register_model("no-price/m")
        # discover_models iterates locally-discovered sources; intelligence_status covers all registered.
        st = self.store.intelligence_status()
        self.assertNotIn("ref-only/m", st["unpriced_models"])
        self.assertIn("ref-only/m", st["missing_channel_price_models"])
        self.assertIn("no-price/m", st["unpriced_models"])
        self.assertIsInstance(st["channel_priced_models"], int)
        with self.assertRaises(ValueError):
            detect_model_drift([True] * 10, window_size=0)

    def test_online_benchmark_parsers_and_matching(self) -> None:
        swe_payload = {
            "leaderboards": [
                {
                    "name": "Verified",
                    "results": [
                        {"model_display": "vendor/alpha-1", "name": "Agent + vendor/alpha-1", "agent": "AgentX", "resolved": 72.5, "date": "2026-11-01", "checked": True, "folder": "f1"},
                        {"name": "AgentY + ambiguous-slug", "resolved": 60.0, "date": "2026-11-02", "checked": False},
                    ],
                }
            ]
        }
        swe = parse_swe_bench_leaderboards(swe_payload)
        self.assertEqual(len(swe), 2)
        self.assertEqual(swe[0]["model_label"], "vendor/alpha-1")
        self.assertEqual(swe[0]["dimension"], "bugfix")
        self.assertEqual(swe[0]["credibility_weight"], 1.0)
        self.assertEqual(swe[1]["credibility_weight"], 0.8)
        self.assertLessEqual(len(swe[0]["origin_id"]), 120)

        cats = {"Reasoning": ["math_t1"], "Mathematics": ["math_t2"], "Coding": ["code_t1"]}
        csv_text = (
            "model,math_t1,math_t2,code_t1\n"
            "alpha-1-2026-10-01-thinking-32k,80,90,70\n"
        )
        lb = parse_livebench_release(cats, csv_text, release="2026-10-01")
        dims = {r["dimension"]: r for r in lb}
        self.assertEqual(dims["reasoning"]["score"], 85.0)
        self.assertEqual(dims["coding"]["score"], 70.0)
        self.assertAlmostEqual(dims["overall"]["score"], 77.5, places=4)
        self.assertEqual(dims["reasoning"]["reasoning_config"], "thinking")
        self.assertEqual(dims["reasoning"]["token_budget"], "32k")
        self.assertEqual(dims["reasoning"]["model_label"], "alpha-1")

        # Matching scenarios: local/alpha-1 unique match; vendor/ambiguous-slug ambiguous between two locals.
        self.store.register_model("vendor/alpha-1")
        self.store.register_model("chan-a/ambiguous-slug")
        self.store.register_model("chan-b/ambiguous-slug")

        def fake_fetch(url: str):
            if url == SWE_BENCH_LEADERBOARDS_URL:
                return swe_payload
            if url.endswith(".json"):
                return cats
            raise AssertionError(f"unexpected fetch url: {url}")

        def fake_text_fetch(url: str) -> str:
            if url.endswith(".csv"):
                return csv_text
            if url.endswith(".json"):
                return json.dumps(cats)
            raise AssertionError(f"unexpected text fetch url: {url}")

        db_before = _sha256(self.db_path)
        preview = self.store.refresh_benchmarks(
            online=True, sources=("swe_bench", "livebench"), dry_run=True,
            release="2026-10-01", fetcher=fake_fetch, text_fetcher=fake_text_fetch,
        )
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["skipped_ambiguous"], 1)
        self.assertEqual(_sha256(self.db_path), db_before)

        write = self.store.refresh_benchmarks(
            online=True, sources=("swe_bench", "livebench"), dry_run=False,
            release="2026-10-01", fetcher=fake_fetch, text_fetcher=fake_text_fetch,
        )
        self.assertGreater(write["inserted"], 0)
        with self.ledger._conn as conn:
            bound_ids = {r[0] for r in conn.execute("SELECT DISTINCT model_id FROM model_benchmark_records").fetchall()}
        self.assertIn("vendor/alpha-1", bound_ids)
        self.assertNotIn("ambiguous-slug", bound_ids)
        self.assertNotIn("chan-a/ambiguous-slug", bound_ids)
        self.assertNotIn("chan-b/ambiguous-slug", bound_ids)

        # Even --all-models must never import ambiguous labels.
        self.store.refresh_benchmarks(
            online=True, sources=("swe_bench",), dry_run=False,
            filter_to_known=False, fetcher=fake_fetch, text_fetcher=fake_text_fetch,
        )
        with self.ledger._conn as conn:
            all_ids = {r[0] for r in conn.execute("SELECT DISTINCT model_id FROM model_benchmark_records").fetchall()}
        self.assertNotIn("ambiguous-slug", all_ids)

        # Uninitialized :memory: dry_run must not create any tables.
        import sqlite3
        with sqlite3.connect(":memory:") as mem_conn:
            mem_conn.row_factory = sqlite3.Row
            mstore = IntelligenceStore(mem_conn)
            res_mem = mstore.refresh_benchmarks(
                online=True, sources=("swe_bench",), dry_run=True,
                fetcher=fake_fetch, text_fetcher=fake_text_fetch,
            )
            self.assertTrue(res_mem["dry_run"])
            tables = mem_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            self.assertEqual(tables, [])

    def test_if_stale_skips_network_when_fresh_and_fetches_when_expired(self) -> None:
        self.store.record_price_version(
            model_id="fresh/ref", track="reference", source_priority="P4", source_name="openrouter",
            input_per_1m_usd=1.0, output_per_1m_usd=2.0, ttl_hours=24,
        )
        calls: List[str] = []

        def counting_fetch(url: str):
            calls.append(url)
            return {"data": []}

        fresh = self.store.refresh_pricing(
            online=True, dry_run=True, if_stale=True, sources=("openrouter",), fetcher=counting_fetch,
        )
        self.assertTrue(fresh["skipped"])
        self.assertEqual(fresh["reason"], "prices_fresh")
        self.assertEqual(calls, [])

        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        with self.ledger.transaction():
            self.ledger._conn.execute("UPDATE model_price_versions SET expires_at = ?", (past,))
        stale = self.store.refresh_pricing(
            online=True, dry_run=True, if_stale=True, sources=("openrouter",), fetcher=counting_fetch,
        )
        self.assertFalse(stale["skipped"])
        self.assertEqual(len(calls), 1)

    def test_legacy_schema_without_model_kind_read_only_and_migrate(self) -> None:
        legacy_db = self.data_dir / "legacy.sqlite3"
        import sqlite3
        with sqlite3.connect(legacy_db) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(
                """
                CREATE TABLE model_registry (
                    model_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL DEFAULT 'unknown',
                    upstream_model TEXT,
                    canonical_alias TEXT,
                    status TEXT NOT NULL DEFAULT 'discovered',
                    discovered_from TEXT NOT NULL DEFAULT 'manual',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT ''
                )
                """
            )
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "INSERT INTO model_registry (model_id, provider, status, discovered_from, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("legacy/local", "legacy", "active", "manual", now, now),
            )
            conn.execute(
                "INSERT INTO model_registry (model_id, provider, status, discovered_from, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("vendor/up-only", "vendor", "discovered", "openrouter", now, now),
            )

        with Ledger(legacy_db, read_only=True) as ro:
            st = ro.intelligence().intelligence_status()
            self.assertEqual(st["registered_models"], 2)
            rec = ro.intelligence().recommend_models(task_class="simple_edit", policy=_sample_policy())
            self.assertIsInstance(rec["ranked"], list)
            prof = ro.intelligence().build_model_profile("legacy/local")
            self.assertEqual(prof["model_id"], "legacy/local")

        before = _sha256(legacy_db)
        with Ledger(legacy_db, read_only=True) as ro:
            ro.intelligence().intelligence_status()
        self.assertEqual(_sha256(legacy_db), before)

        with Ledger(legacy_db, read_only=False) as rw:
            st2 = rw.intelligence().intelligence_status()
            self.assertEqual(st2["local_models"], 1)
            self.assertEqual(st2["reference_only_models"], 1)

    def test_cli_benchmarks_online_dry_run_route_injection_and_rank_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            uninit_dir = Path(tmp) / "uninit"
            # Non-dry-run online write on uninitialized ledger -> rc=2, no DB created.
            rc, out = _run_cli(["--data-dir", str(uninit_dir), "benchmarks", "refresh", "--online"])
            self.assertEqual(rc, 2, out)
            self.assertFalse((uninit_dir / "ledger.sqlite3").exists())

            # Initialized ledger flow.
            data_dir = _init_temp_env(tmp)
            db_file = data_dir / "ledger.sqlite3"
            with Ledger(db_file) as ledger:
                ledger.intelligence().record_price_version(
                    model_id="ref-only-routed", track="reference", source_priority="P4",
                    source_name="openrouter", input_per_1m_usd=0.5, output_per_1m_usd=1.5,
                )
            task = {
                "task_id": "route-intel-check", "task_class": "standard_bugfix",
                "summary": "Check model intelligence route price injection",
                "risk_level": "medium", "reversible": True, "mode": "balanced",
            }
            rc, route_out = _run_cli([
                "--data-dir", str(data_dir), "route", "--input", json.dumps(task),
                "--models", "nonelinear/glm-5.4,ref-only-routed",
            ])
            self.assertEqual(rc, 0, route_out)
            self.assertEqual(route_out.get("intelligence_pricing_injected"), {"ref-only-routed": "reference"})
            self.assertTrue(any("Model intelligence pricing" in w for w in route_out["warnings"]))

            # --compact preserves its existing top-level key set and carries warning text.
            rc, compact_out = _run_cli([
                "--data-dir", str(data_dir), "route", "--input", json.dumps(task),
                "--models", "nonelinear/glm-5.4,ref-only-routed", "--compact",
            ])
            self.assertEqual(rc, 0, compact_out)
            self.assertNotIn("intelligence_pricing_injected", compact_out)
            self.assertNotIn("phase_plan", compact_out)

            rc, rank_out = _run_cli([
                "--data-dir", str(data_dir), "models", "--rank", "--models", "ref-only-routed",
            ])
            self.assertEqual(rc, 0, rank_out)
            by_mid = {r["model_id"]: r for r in rank_out["models"]}
            self.assertIn("model_intelligence", by_mid["ref-only-routed"])
            self.assertEqual(by_mid["ref-only-routed"]["model_intelligence"]["effective_price_track"], "reference")
            self.assertIn("price", rank_out["rankings"])

            rc, rec_out = _run_cli([
                "--data-dir", str(data_dir), "models", "recommend", "--task-class", "simple_edit",
                "--models", "ref-only-routed",
            ])
            self.assertEqual(rc, 0, rec_out)
            self.assertEqual(rec_out["ranked"], [])
            self.assertEqual(rec_out["excluded"][0]["reason"], "reference_only_not_local")

    def test_livebench_v2_v1_autodiscovery_weights_and_version_isolation(self) -> None:
        for mid in ("nonelinear/deepseek-v4.1-flash-1214", "nonelinear/kimi-k3.2-flash"):
            self.store.register_model(mid, discovered_from="policy_pricing")

        v2_cats = {
            "Long Agentic": ["la_t1"],
            "IF": ["if_t1"],
            "Coding": ["code_t1"],
            "_overall_weights": {"Long Agentic": 2.0, "IF": 1.0, "Coding": 1.5},
        }
        v2_csv = (
            "model,la_t1,if_t1,code_t1\n"
            "kimi-k3.2-flash,90,60,80\n"
            "deepseek-v4.1-flash-1017,50,50,50\n"
            "claude-opus-4-5-2025-11-25-thinking-64k-xhigh-effort,70,80,90\n"
        )
        v1_cats = {"Reasoning": ["r1"], "IF": ["i1"]}
        v1_csv = "model,r1,i1\nkimi-k3.2-flash-thinking-high,70,90\n"

        html = '<html><script src="./static/js/main.abc123.js"></script></html>'
        js_text = 'const Yt=["20261014","20261216"]; const V1=["2025-11-25","2026-06-25"];'
        urls_text = {
            f"{LIVEBENCH_BASE_URL}/": html,
            f"{LIVEBENCH_BASE_URL}/static/js/main.abc123.js": js_text,
        }
        v2_cat_url = f"{LIVEBENCH_BASE_URL}/data/20261216/categories.json"
        v2_csv_url = f"{LIVEBENCH_BASE_URL}/data/20261216/table.csv"
        v1_cat_url = f"{LIVEBENCH_BASE_URL}/v1/categories_2026_06_25.json"
        v1_csv_url = f"{LIVEBENCH_BASE_URL}/v1/table_2026_06_25.csv"
        urls_text.update({
            v2_cat_url: json.dumps(v2_cats),
            v2_csv_url: v2_csv,
            v1_cat_url: json.dumps(v1_cats),
            v1_csv_url: v1_csv,
        })

        def text_fetch(url: str) -> str:
            if url in urls_text:
                return urls_text[url]
            raise RuntimeError(f"404 {url}")

        def json_fetch(url: str):
            return json.loads(text_fetch(url))

        recs_v2 = parse_livebench_release(v2_cats, v2_csv, release="2026-12-16", gen="v2")
        dims_v2 = {r["dimension"]: r for r in recs_v2 if r["model_label"] == "kimi-k3.2-flash"}
        # (90*2.0 + 60*1.0 + 80*1.5) / 4.5 = 360 / 4.5 = 80.0
        self.assertEqual(dims_v2["overall"]["score"], 80.0)
        self.assertEqual(dims_v2["tool_use"]["score"], 90.0)
        self.assertEqual(dims_v2["instruction_following"]["score"], 60.0)

        labels_parsed = {r["model_label"] for r in recs_v2}
        self.assertIn("deepseek-v4.1-flash-1017", labels_parsed)
        self.assertIn("claude-opus-4-5", labels_parsed)

        db_before = _sha256(self.db_path)
        res = self.store.refresh_benchmarks(
            online=True, sources=("livebench",), dry_run=True,
            fetcher=json_fetch, text_fetcher=text_fetch,
        )
        self.assertEqual(_sha256(self.db_path), db_before)
        self.assertNotIn("error", res["sources"]["livebench"], res)
        gens = res["sources"]["livebench"]["generations"]
        self.assertEqual(gens["v2"]["release"], "2026-12-16")
        self.assertEqual(gens["v1"]["release"], "2026-06-25")
        self.assertEqual(res["release"], "2026-12-16")
        self.assertIn("unmatched_samples", res)
        unmatched_labels = {s["label"] for s in res["unmatched_samples"]}
        self.assertIn("deepseek-v4.1-flash-1017", unmatched_labels)

        write_res = self.store.refresh_benchmarks(
            online=True, sources=("livebench",), dry_run=False,
            fetcher=json_fetch, text_fetcher=text_fetch,
        )
        self.assertGreater(write_res["inserted"], 0)
        with self.ledger._conn as conn:
            versions = {
                r[0] for r in conn.execute(
                    "SELECT DISTINCT benchmark_version FROM model_benchmark_records WHERE model_id = ?",
                    ("nonelinear/kimi-k3.2-flash",),
                ).fetchall()
            }
            bound_deepseek = conn.execute(
                "SELECT COUNT(*) FROM model_benchmark_records WHERE model_id LIKE '%deepseek-v4.1-flash-1214%'"
            ).fetchone()[0]
            origins = [
                r[0] for r in conn.execute(
                    "SELECT origin_id FROM model_benchmark_records WHERE benchmark_version IN ('2026-12-16', '2026-06-25')"
                ).fetchall()
            ]
        self.assertEqual(versions, {"2026-12-16", "2026-06-25"})
        self.assertEqual(bound_deepseek, 0)
        self.assertTrue(any("|v1|" in o for o in origins) and any("|v2|" in o for o in origins))

        # Explicit release normalization for compact YYYYMMDD and missing release error.
        self.assertEqual(
            self.store._discover_livebench_releases(text_fetch, explicit_release="20260625"),
            {"v1": "2026-06-25"},
        )
        self.assertEqual(
            self.store._discover_livebench_releases(text_fetch, explicit_release="20261216"),
            {"v2": "2026-12-16"},
        )
        with self.assertRaises(ValueError):
            self.store._discover_livebench_releases(text_fetch, explicit_release="2020-01-01")

    def test_model_kind_backfill_preserves_manual_mapping_and_reclassifies_pure_upstream(self) -> None:
        # Pure upstream reference entry defaulting to local (pre-migration state).
        self.store.record_price_version(
            model_id="vendor/pure-up", track="reference", source_priority="P4",
            source_name="openrouter", input_per_1m_usd=1.0, output_per_1m_usd=2.0,
        )
        # Upstream-discovered entry that later got human mapping via set_model_mapping.
        self.store.record_price_version(
            model_id="custom/local-alias", track="reference", source_priority="P4",
            source_name="litellm", input_per_1m_usd=1.0, output_per_1m_usd=2.0,
        )
        self.store.set_model_mapping("custom/local-alias", upstream_model="vendor/pure-up")

        # Simulate legacy rows where model_kind was left at default 'local' while
        # discovered_from stayed an upstream source and mapping columns were NULL.
        with self.ledger.transaction():
            self.ledger._conn.execute(
                "UPDATE model_registry SET discovered_from = 'openrouter', model_kind = 'local' "
                "WHERE model_id IN ('vendor/pure-up', 'custom/local-alias')"
            )
            # custom/local-alias keeps its upstream_model so it must NOT become reference_only.
            # Also create a mapped row with NULL upstream_model but channel price.
            self.ledger._conn.execute(
                "INSERT INTO model_registry (model_id, provider, status, discovered_from, model_kind, first_seen_at, last_seen_at) "
                "VALUES ('chan/priced', 'chan', 'active', 'openrouter', 'local', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z') "
                "ON CONFLICT(model_id) DO UPDATE SET discovered_from='openrouter', model_kind='local'"
            )
        self.store.record_price_version(
            model_id="chan/priced", track="channel", source_priority="P2",
            source_name="policy_active", input_per_1m_usd=3.0, output_per_1m_usd=6.0,
        )

        IntelligenceStore(self.ledger._conn).ensure_tables()
        kinds = {r["model_id"]: r["model_kind"] for r in self.store.list_models()}
        self.assertEqual(kinds["vendor/pure-up"], "reference_only")
        self.assertEqual(kinds["custom/local-alias"], "local")
        self.assertEqual(kinds["chan/priced"], "local")

        # Backfill is idempotent on the second run.
        self.assertEqual(self.store.backfill_model_kinds(), 0)

        # Simulate legacy default-'local' rows on disk: read_only Ledger must report
        # effective kinds via pure SELECT without touching the DB file.
        with self.ledger.transaction():
            self.ledger._conn.execute(
                "UPDATE model_registry SET model_kind = 'local' WHERE model_id = 'vendor/pure-up'"
            )
        db_before = _sha256(self.db_path)
        with Ledger(self.db_path, read_only=True) as ro:
            rst = ro.intelligence().intelligence_status()
            self.assertEqual(rst["reference_only_models"], 1)
            self.assertIn("vendor/pure-up", {m for m in rst["missing_channel_price_models"]})
            rrec = ro.intelligence().recommend_models(task_class="simple_edit", policy=_sample_policy())
            self.assertNotIn("vendor/pure-up", {r["model_id"] for r in rrec["ranked"]})
        self.assertEqual(_sha256(self.db_path), db_before)


if __name__ == "__main__":
    unittest.main()
