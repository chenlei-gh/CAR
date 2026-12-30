"""Unit and CLI tests for the sampling pipeline, identity resolution, rankings, and pricing guards."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cost_aware_router.capabilities import build_capability_profiles
from cost_aware_router.cli import main as cli_main
from cost_aware_router.evolution import update_policy_pricing
from cost_aware_router.ledger import Ledger, resolve_model_identity
from cost_aware_router.policy import PolicyError, load_default_policy, save_policy_file, validate_pricing


def _run_cli(*args: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(list(args))
    return code, json.loads(buf.getvalue())


class TestCollection(unittest.TestCase):
    def test_final_sample_and_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = ("--data-dir", tmp)
            def health():
                return _run_cli(*base, "sampling", "health")[1]["collection"]

            self.assertEqual(health()["warnings"], ["no_records"])
            self.assertFalse((Path(tmp) / "ledger.sqlite3").exists())
            self.assertEqual(_run_cli(*base, "init")[0], 0)
            main = dict(call_id="m", role="orchestrator", model_id="p/a", status="completed", input_tokens=0)
            retry = dict(call_id="r", role="executor", model_id="p/b", status="failed", cost_usd=1, cost_is_estimated=True)
            def record(rows, n=2, outcome=True):
                data = dict(task=dict(task_id="t", task_class="standard_bugfix"), attempts=rows)
                if outcome:
                    data["outcome"] = dict(status="pass", verification_type="deterministic")
                return _run_cli(*base, "sample", "record", "--expected-attempts", str(n), "--input", json.dumps(data))

            self.assertEqual(record([retry], 1)[0], 2)
            self.assertEqual(record([main])[0], 2)
            self.assertEqual(record([main, dict(retry, call_id="m")])[0], 2)
            self.assertEqual(record([main, retry], outcome=False)[0], 2)
            self.assertEqual(health()["by_role"], {})
            self.assertEqual(record([main, retry])[1]["calls_inserted"], 2)
            self.assertEqual(record([main, retry])[1]["calls_skipped_duplicate"], 2)
            h = health()
            self.assertEqual((h["last_24h"], h["last_7d"], h["tasks_without_orchestrator"]), (2, 2, 0))
            self.assertEqual(h["by_status"], {"completed": 1, "failed": 1})
            self.assertEqual(h["coverage"]["input_tokens"], 0.5)
            self.assertEqual(h["coverage"]["non_estimated_cost_usd"], 0)
            self.assertEqual(h["estimated_cost_count"], 1)

    def test_stale_and_invalid_times(self):
        rows = [dict(task_id="a", role="executor", status="completed", idempotency_key="x", created_at=t,
                     input_tokens=None, output_tokens=None, latency_ms=None, cost_usd=None)
                for t in ("2000-01-01T00:00:00Z", "invalid", "2999-01-01T00:00:00Z")]
        h = Ledger.collection_health(rows, 1)
        self.assertEqual(h["warnings"], ["no_recent_records_24h"])
        self.assertEqual((h["last_7d"], h["invalid_or_future_timestamps"], h["tasks_without_orchestrator"]), (0, 2, 1))


class TestPricingAndPathGuards(unittest.TestCase):
    def test_validate_pricing_rejects_null_required_rates(self) -> None:
        bad = {
            "version": "v-null",
            "models": {
                "p/a": {"input_per_1m_usd": None, "output_per_1m_usd": 1.0},
                "p/b": {"input_per_1m_usd": 1.0, "output_per_1m_usd": None},
            },
        }
        errs = validate_pricing(bad, require_configured=True)
        self.assertTrue(any("input_per_1m_usd" in e for e in errs))
        self.assertTrue(any("output_per_1m_usd" in e for e in errs))

    def test_update_policy_pricing_rejects_path_traversal_and_missing_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "ledger.sqlite3"
            active = root / "policies" / "active.json"
            snaps = root / "snapshots"
            pol = load_default_policy()
            save_policy_file(pol, active)

            # Empty ledger (no authoritative policy) must NOT silently fall back to active.json
            with Ledger(db) as ledger:
                with self.assertRaises(PolicyError):
                    update_policy_pricing(
                        ledger,
                        pricing={
                            "version": "2026-12-30",
                            "models": {"p/a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
                        },
                        new_version="v2-pricing",
                        active_path=active,
                        snapshots_dir=snaps,
                    )

            # Initialize authoritative policy properly, then reject traversal version names
            code, _ = _run_cli("--data-dir", str(root), "init")
            self.assertEqual(code, 0)
            with Ledger(db) as ledger:
                for bad_ver in ("../escape", "sub/dir", "a\\b", ".hidden"):
                    with self.assertRaises(PolicyError):
                        update_policy_pricing(
                            ledger,
                            pricing={
                                "version": "2026-12-30",
                                "models": {"p/a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
                            },
                            new_version=bad_ver,
                            active_path=active,
                            snapshots_dir=snaps,
                        )


class TestIdentityAndDeliveryDenominator(unittest.TestCase):
    def test_resolve_model_identity_handles_exact_unique_ambiguous_unmapped(self) -> None:
        inv = [
            "nonelinear/gpt-6.3-astra",
            "nonelinear/glm-5.4",
            "other/glm-5.4",
            "非线/deepseek-v4.1-flash-1214",
        ]
        self.assertEqual(resolve_model_identity("nonelinear/gpt-6.3-astra", inv)["match_status"], "exact")
        unique = resolve_model_identity("gpt-6.3-astra", inv)
        self.assertEqual(unique["match_status"], "unique_alias")
        self.assertEqual(unique["canonical_id"], "nonelinear/gpt-6.3-astra")
        self.assertEqual(unique["provider"], "nonelinear")

        ambig = resolve_model_identity("glm-5.4", inv)
        self.assertEqual(ambig["match_status"], "ambiguous")
        self.assertIsNone(ambig["canonical_id"])
        self.assertEqual(len(ambig["candidates"]), 2)

        unmapped = resolve_model_identity("unknown-model", inv)
        self.assertEqual(unmapped["match_status"], "unmapped")
        self.assertIsNone(unmapped["canonical_id"])

    def test_delivery_issue_rate_uses_observed_denominator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, _ = _run_cli("--data-dir", str(root), "init")
            self.assertEqual(code, 0)
            with Ledger(root / "ledger.sqlite3") as ledger:
                # 3 unobserved legacy passes + 1 observed empty_output + 1 observed clean pass
                for i in range(3):
                    ledger.record_experience(
                        event_id=f"{i:032x}",
                        task_class="simple_edit",
                        role="executor",
                        model_id="p/a",
                        verification="pass",
                    )
                ledger.record_experience(
                    event_id=f"{10:032x}",
                    task_class="simple_edit",
                    role="executor",
                    model_id="p/a",
                    verification="fail",
                    error_kind="empty_output",
                )
                ledger.record_experience(
                    event_id=f"{11:032x}",
                    task_class="simple_edit",
                    role="executor",
                    model_id="p/a",
                    verification="pass",
                    duration_ms=1500,
                    duration_source="host",
                )
                # Model with zero observations
                ledger.record_experience(
                    event_id=f"{20:032x}",
                    task_class="simple_edit",
                    role="executor",
                    model_id="p/unobs",
                    verification="pass",
                )
                summary = {row["model_id"]: row for row in ledger.summarize_experiences()["by_model_delivery"]}
                self.assertEqual(summary["p/a"]["count"], 5)
                self.assertEqual(summary["p/a"]["observation_count"], 2)
                self.assertAlmostEqual(summary["p/a"]["observation_coverage"], 0.4)
                self.assertAlmostEqual(summary["p/a"]["delivery_issue_rate"], 0.5)
                self.assertAlmostEqual(summary["p/a"]["delivery_issue_rate_all"], 0.2)
                self.assertIsNone(summary["p/unobs"]["delivery_issue_rate"])
                self.assertEqual(summary["p/unobs"]["observation_coverage"], 0.0)


class TestSampleRecordHealthAndRankings(unittest.TestCase):
    def test_sample_record_preserves_failures_gates_attribution_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Refuses to write before init
            code, err = _run_cli(
                "--data-dir", str(root),
                "sample", "record",
                "--input", json.dumps({"task": {"task_id": "t0", "task_class": "standard_bugfix"}}),
            )
            self.assertEqual(code, 2)
            self.assertEqual(err["error"], "LedgerNotInitialized")

            code, _ = _run_cli("--data-dir", str(root), "init")
            self.assertEqual(code, 0)

            payload = {
                "task": {
                    "task_id": "task-1",
                    "task_class": "standard_bugfix",
                    "summary": "Fix retry handling",
                    "candidate_models": ["p/a", "p/b"],
                },
                "attempts": [
                    {
                        "call_id": "c1",
                        "role": "executor",
                        "phase": "execution",
                        "model_id": "p/a",
                        "status": "failed",
                        "error_kind": "empty_output",
                        "started_at": "2026-12-30T10:00:00Z",
                        "ended_at": "2026-12-30T10:00:05.500Z",
                        "duration_source": "end_to_end",
                    },
                    {
                        "call_id": "c2",
                        "role": "executor",
                        "phase": "execution",
                        "model_id": "p/b",
                        "status": "completed",
                        "latency_ms": 3200,
                        "duration_source": "host",
                    },
                ],
                "outcome": {
                    "status": "pass",
                    "verification_type": "deterministic",
                    "first_pass_success": False,
                    "rework_required": True,
                    "summary": "Unit tests passed after retry",
                },
                "attributions": [
                    {
                        "role": "executor",
                        "model_id": "p/a",
                        "contribution": "initial_flawed",
                        "evidence_ref": "pytest:empty_output",
                    },
                    {
                        "role": "executor",
                        "model_id": "p/b",
                        "contribution": "fixed_defect",
                        "evidence_ref": "unittest:ok",
                    },
                    {
                        # Missing evidence_ref -> must be skipped
                        "role": "reviewer",
                        "model_id": "p/b",
                        "contribution": "caught_defect",
                    },
                    {
                        # Unknown model -> must be skipped
                        "role": "orchestrator",
                        "model_id": "unknown",
                        "contribution": "valid_arbitration",
                        "evidence_ref": "check:1",
                    },
                ],
            }

            code, res = _run_cli("--data-dir", str(root), "sample", "record", "--input", json.dumps(payload))
            self.assertEqual(code, 0)
            self.assertEqual(res["calls_inserted"], 2)
            self.assertEqual(res["attributions_inserted"], 2)
            self.assertEqual(len(res["attributions_skipped_reasons"]), 2)
            reasons = {r["reason"] for r in res["attributions_skipped_reasons"]}
            self.assertEqual(reasons, {"missing_evidence_ref", "unknown_model"})

            # Idempotent replay
            code, res2 = _run_cli("--data-dir", str(root), "sample", "record", "--input", json.dumps(payload))
            self.assertEqual(code, 0)
            self.assertEqual(res2["calls_inserted"], 0)
            self.assertEqual(res2["calls_skipped_duplicate"], 2)
            self.assertEqual(res2["attributions_inserted"], 0)
            self.assertEqual(res2["attributions_skipped_duplicate"], 2)

            # Untrusted verification skips formal attribution
            payload_untrusted = {
                "task": {"task_id": "task-2", "task_class": "research"},
                "attempts": [{"call_id": "c3", "role": "researcher", "model_id": "p/a", "status": "completed"}],
                "outcome": {"status": "pass", "verification_type": "model_only"},
                "attributions": [
                    {"role": "researcher", "model_id": "p/a", "contribution": "initial_correct", "evidence_ref": "self:ok"}
                ],
            }
            code, res3 = _run_cli("--data-dir", str(root), "sample", "record", "--input", json.dumps(payload_untrusted))
            self.assertEqual(code, 0)
            self.assertEqual(res3["attributions_inserted"], 0)
            self.assertEqual(res3["attributions_skipped_reasons"][0]["reason"], "untrusted_verification")

            # Batch shared latency is rejected
            bad_batch = {
                "task": {"task_id": "task-3", "task_class": "research"},
                "attempts": [
                    {
                        "call_id": "c4",
                        "role": "researcher",
                        "model_id": "p/a",
                        "status": "completed",
                        "latency_ms": 10000,
                        "duration_source": "end_to_end",
                        "is_batch_shared": True,
                    }
                ],
            }
            code, err_batch = _run_cli("--data-dir", str(root), "sample", "record", "--input", json.dumps(bad_batch))
            self.assertEqual(code, 2)
            self.assertIn("shared batch latency", err_batch["message"])

            # Verify capabilities sees trusted attributions & exact derived latency
            with Ledger(root / "ledger.sqlite3", read_only=True) as ledger:
                profiles = build_capability_profiles(ledger, min_samples=1, include_observations=True)
                self.assertEqual(profiles["p/a"]["verified_attribution_samples"], 1)
                self.assertEqual(profiles["p/a"]["avg_latency_ms"], 5500.0)
                self.assertEqual(profiles["p/b"]["verified_attribution_samples"], 1)
                self.assertGreater(profiles["p/b"]["bayesian_mean"], profiles["p/a"]["bayesian_mean"])

            # Health diagnostic covers both formal and unattributed tasks
            code, health = _run_cli(
                "--data-dir", str(root),
                "sampling", "health",
                "--models", "p/a,p/b,p/c",
            )
            self.assertEqual(code, 0)
            self.assertEqual(health["available_models_count"], 3)
            self.assertEqual(health["covered_models_count"], 2)
            self.assertEqual(health["uncovered_models"], ["p/c"])
            self.assertEqual(health["calls"]["total"], 3)
            self.assertEqual(health["calls"]["timed_count"], 2)
            self.assertEqual(health["calls"]["empty_output_count"], 1)
            self.assertEqual(health["attributions"]["trusted_count"], 2)
            self.assertEqual(health["unattributed_reasons"]["untrusted_verification"], 1)

            # Set pricing then verify --rank shows ALL 3 models without hiding p/c
            pricing = {
                "version": "test-pricing",
                "currency": "USD",
                "models": {
                    "p/a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0},
                    "p/b": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 10.0},
                    "p/c": {"input_per_1m_usd": 2.0, "output_per_1m_usd": 4.0},
                },
            }
            code, _ = _run_cli(
                "--data-dir", str(root),
                "policy", "set-pricing",
                "--version", "v2-test",
                "--pricing", json.dumps(pricing),
            )
            self.assertEqual(code, 0)

            code, rank = _run_cli(
                "--data-dir", str(root),
                "models", "--rank",
                "--models", "p/a,p/b,p/c",
            )
            self.assertEqual(code, 0)
            self.assertEqual(rank["total_models"], 3)
            self.assertEqual(len(rank["rankings"]["price"]), 3)
            self.assertEqual(rank["rankings"]["price"][0]["model_id"], "p/a")
            pc_quality = [r for r in rank["rankings"]["quality"] if r["model_id"] == "p/c"][0]
            self.assertEqual(pc_quality["status"], "insufficient_data")
            self.assertIsNone(pc_quality["value"])
            # Both p/a (cheaper, lower quality) and p/b (costlier, higher quality) are Pareto-optimal
            self.assertEqual(rank["pareto_price_quality"], ["p/a", "p/b"])

    def test_models_without_health_skips_summarize_experiences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, _ = _run_cli("--data-dir", str(root), "init")
            self.assertEqual(code, 0)
            with mock.patch.object(Ledger, "summarize_experiences", side_effect=AssertionError("should not be called")):
                code, out = _run_cli("--data-dir", str(root), "models")
                self.assertEqual(code, 0)
                self.assertIn("models", out)

    def test_review_regressions_replay_budget_enrichment_and_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, _ = _run_cli("--data-dir", str(root), "init")
            self.assertEqual(code, 0)

            with Ledger(root / "ledger.sqlite3") as ledger:
                # H1: seed task with budget/excluded/selection/exploration metadata
                ledger.record_task(
                    task_id="t-h1",
                    task_class="standard_bugfix",
                    risk_level="medium",
                    reversible=True,
                    mode="balanced",
                    budget_mode="strict",
                    max_calls=5,
                    policy_version="v1",
                    system_mode="observe",
                    summary="original summary",
                    task_budget_usd=1.25,
                    excluded_models={"p/x": "policy"},
                    selection_probabilities={"p/a": 0.7, "p/b": 0.3},
                    is_exploration=True,
                    metadata={"owner": "ops"},
                )
                # Replay via record_sample must preserve existing budget/excluded/selection/exploration/metadata
                ledger.record_sample(
                    task={
                        "task_id": "t-h1",
                        "task_class": "standard_bugfix",
                        "summary": "should not overwrite",
                        "metadata": {"extra": 1},
                    },
                    attempts=[
                        {
                            "call_id": "ch1",
                            "role": "executor",
                            "model_id": "p/a",
                            "status": "completed",
                            "cost_usd": None,
                        }
                    ],
                )
                t_row = ledger._conn.execute(
                    "SELECT task_budget_usd, excluded_models_json, selection_probabilities_json, "
                    "is_exploration, summary, metadata_json FROM tasks WHERE task_id = 't-h1'"
                ).fetchone()
                self.assertEqual(t_row["task_budget_usd"], 1.25)
                self.assertEqual(json.loads(t_row["excluded_models_json"]), {"p/x": "policy"})
                self.assertEqual(json.loads(t_row["selection_probabilities_json"]), {"p/a": 0.7, "p/b": 0.3})
                self.assertEqual(t_row["is_exploration"], 1)
                self.assertEqual(t_row["summary"], "original summary")
                meta = json.loads(t_row["metadata_json"])
                self.assertEqual(meta["owner"], "ops")
                self.assertEqual(meta["extra"], 1)

                # H1 conflict on task_class raises ValueError
                with self.assertRaises(ValueError):
                    ledger.record_sample(task={"task_id": "t-h1", "task_class": "research"})

                # H2: 'ok' is rejected; 'completed' without cost counts as unknown_calls in budget snapshot
                with self.assertRaises(ValueError):
                    ledger.record_sample(
                        task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                        attempts=[{"call_id": "c-bad", "role": "executor", "model_id": "p/a", "status": "ok"}],
                    )
                snap = ledger.get_budget_snapshot("t-h1")
                self.assertEqual(snap.unknown_cost_calls, 1)

                # M2: replay with missing latency enriches existing NULL latency_ms
                res_enr = ledger.record_sample(
                    task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                    attempts=[
                        {
                            "call_id": "ch1",
                            "role": "executor",
                            "model_id": "p/a",
                            "status": "completed",
                            "latency_ms": 2400,
                            "duration_source": "end_to_end",
                        }
                    ],
                )
                self.assertEqual(res_enr["calls_enriched"], 1)
                c_row = ledger._conn.execute("SELECT latency_ms, notes FROM calls WHERE call_id = 'ch1'").fetchone()
                self.assertEqual(c_row["latency_ms"], 2400)
                self.assertIn("duration_source=end_to_end", c_row["notes"])

                # M1: conflicting cost_usd / tokens / protocol_valid rejected on replay
                with self.assertRaises(ValueError):
                    ledger.record_sample(
                        task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                        attempts=[
                            {
                                "call_id": "ch1",
                                "role": "executor",
                                "model_id": "p/a",
                                "status": "completed",
                                "cost_usd": 0.5,
                            }
                        ],
                    )

                # L3: conflicting call_id and idempotency_key pointing to two rows
                ledger.record_sample(
                    task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                    attempts=[
                        {"call_id": "ch2", "idempotency_key": "k-ch2", "role": "executor", "model_id": "p/b", "status": "completed"}
                    ],
                )
                with self.assertRaises(ValueError):
                    ledger.record_sample(
                        task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                        attempts=[
                            {"call_id": "ch1", "idempotency_key": "k-ch2", "role": "executor", "model_id": "p/a", "status": "completed"}
                        ],
                    )

                # L2: latency_ms contradicting started_at/ended_at (>1000ms diff) rejected
                with self.assertRaises(ValueError):
                    ledger.record_sample(
                        task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                        attempts=[
                            {
                                "call_id": "ch-lat-mismatch",
                                "role": "executor",
                                "model_id": "p/a",
                                "status": "completed",
                                "latency_ms": 500,
                                "started_at": "2026-12-30T10:00:00Z",
                                "ended_at": "2026-12-30T10:00:10Z",
                                "duration_source": "end_to_end",
                            }
                        ],
                    )

                # L1: non-bool string in outcome optional boolean field rejected
                with self.assertRaises(ValueError):
                    ledger.record_sample(
                        task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                        outcome={"status": "pass", "verification_type": "deterministic", "first_pass_success": "no"},
                    )

                # M4: record trusted outcome then reject downgrade to untrusted
                ledger.record_sample(
                    task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                    outcome={"status": "pass", "verification_type": "deterministic", "first_pass_success": True},
                    attributions=[
                        {"role": "executor", "model_id": "p/a", "contribution": "initial_correct", "evidence_ref": "test:1"}
                    ],
                )
                with self.assertRaises(ValueError):
                    ledger.record_sample(
                        task={"task_id": "t-h1", "task_class": "standard_bugfix"},
                        outcome={"status": "pass", "verification_type": "none"},
                    )

                # M3: direct attribution missing evidence_ref or unknown model_id is untrusted in health
                ledger.record_attribution(
                    task_id="t-h1",
                    participant_id="reviewer:p/b",
                    role="reviewer",
                    model_id="p/b",
                    contribution="caught_defect",
                    evidence_ref=None,
                )
                ledger.record_attribution(
                    task_id="t-h1",
                    participant_id="orchestrator:unknown",
                    role="orchestrator",
                    model_id="unknown",
                    contribution="valid_arbitration",
                    evidence_ref="ref:1",
                )
                # L6: alias vs unmapped separation
                ledger.record_sample(
                    task={"task_id": "t-alias", "task_class": "research"},
                    attempts=[{"call_id": "c-alias", "role": "researcher", "model_id": "a", "status": "completed"}],
                )
                ledger.record_sample(
                    task={"task_id": "t-unmapped", "task_class": "research"},
                    attempts=[{"call_id": "c-unmap", "role": "researcher", "model_id": "ghost/nope", "status": "completed"}],
                )
                health = ledger.summarize_sampling_health(available_models=["p/a", "p/b"])
                self.assertEqual(health["attributions"]["trusted_count"], 1)
                self.assertEqual(health["attributions"]["untrusted_count"], 2)
                self.assertEqual([x["raw_id"] for x in health["alias_matches"]], ["a"])
                self.assertEqual([x["raw_id"] for x in health["unmapped_models"]], ["ghost/nope", "unknown"])

            # L9: old active policy row is marked 'superseded' after set-pricing
            pricing = {
                "version": "p-v2",
                "currency": "USD",
                "models": {"p/a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
            }
            code, _ = _run_cli(
                "--data-dir", str(root),
                "policy", "set-pricing",
                "--version", "v2-supersede",
                "--pricing", json.dumps(pricing),
            )
            self.assertEqual(code, 0)
            with Ledger(root / "ledger.sqlite3", read_only=True) as ledger:
                active_rows = ledger._conn.execute(
                    "SELECT version FROM policy_versions WHERE status = 'active'"
                ).fetchall()
                self.assertEqual([r["version"] for r in active_rows], ["v2-supersede"])
                old_row = ledger.get_policy_version("v1")
                self.assertEqual(old_row["status"], "superseded")

    def test_ranking_stability_includes_legacy_timeouts_and_skips_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, _ = _run_cli("--data-dir", str(root), "init")
            self.assertEqual(code, 0)
            # Legacy experience row with BOTH timeout=1 and error_kind='timeout' -> count as 1 issue, not 2
            code, _ = _run_cli(
                "--data-dir", str(root),
                "experience", "add",
                "--event-id", "0123456789abcdef0123456789abcdef",
                "--model", "p/a",
                "--task-class", "research",
                "--role", "researcher",
                "--verification", "fail",
                "--timeout",
                "--error-kind", "timeout",
            )
            self.assertEqual(code, 0)
            # Formal call: 1 skipped (excluded from stability denominator) + 1 completed
            payload = {
                "task": {"task_id": "t-stab", "task_class": "research"},
                "attempts": [
                    {"call_id": "cs1", "role": "researcher", "model_id": "p/a", "status": "skipped"},
                    {"call_id": "cs2", "role": "researcher", "model_id": "p/a", "status": "completed"},
                ],
            }
            code, _ = _run_cli("--data-dir", str(root), "sample", "record", "--input", json.dumps(payload))
            self.assertEqual(code, 0)

            code, rank = _run_cli("--data-dir", str(root), "models", "--rank", "--models", "p/a")
            self.assertEqual(code, 0)
            entry = rank["models"][0]
            # 1 observed formal call + 1 observed legacy row = 2 observed, 1 timeout issue -> 0.5
            self.assertEqual(entry["stability"]["observed_count"], 2)
            self.assertEqual(entry["stability"]["issue_count"], 1)
            self.assertEqual(entry["stability"]["timeout_count"], 1)
            self.assertAlmostEqual(entry["stability"]["issue_rate"], 0.5)


if __name__ == "__main__":
    unittest.main()
