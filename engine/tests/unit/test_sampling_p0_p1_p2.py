"""Unit and CLI tests for P0 pending lifecycle, P1 provenance/isolation, and P2 Zed telemetry."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from cost_aware_router.cli import main as cli_main
from cost_aware_router.ledger import Ledger
from cost_aware_router.recovery import inspect_recovery_state
from cost_aware_router.telemetry import parse_zed_telemetry_log, summarize_telemetry_rows


def _run_cli(*args: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(list(args))
    return code, json.loads(buf.getvalue())


class TestP0PendingLifecycle(unittest.TestCase):
    def test_begin_pending_recover_and_close_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = ("--data-dir", tmp)
            # Read-only pending on uninitialized dir must not create DB
            rc, out = _run_cli(*base, "sample", "pending")
            self.assertEqual(rc, 0)
            self.assertFalse(out["ledger_exists"])
            self.assertFalse((Path(tmp) / "ledger.sqlite3").exists())

            # Begin on uninitialized dir must fail with exit 2 and not create DB
            rc, _ = _run_cli(
                *base,
                "sample",
                "begin",
                "--input",
                json.dumps({"task": {"task_id": "t-p0", "task_class": "standard_bugfix"}}),
            )
            self.assertEqual(rc, 2)
            self.assertFalse((Path(tmp) / "ledger.sqlite3").exists())

            self.assertEqual(_run_cli(*base, "init")[0], 0)

            # Begin task with expected_attempts=2 and autonomy decision ID
            rc, beg = _run_cli(
                *base,
                "sample",
                "begin",
                "--input",
                json.dumps({
                    "task": {"task_id": "t-p0", "task_class": "standard_bugfix", "host_thread_id": "thr-1"},
                    "expected_attempts": 2,
                    "known_attempt_ids": ["m1"],
                    "autonomy_decision_ids": ["dec-1"],
                }),
            )
            self.assertEqual(rc, 0)
            self.assertTrue(beg["created"])

            # Idempotent update preserves started_at and merges attempt IDs
            rc, beg2 = _run_cli(
                *base,
                "sample",
                "begin",
                "--input",
                json.dumps({
                    "task": {"task_id": "t-p0", "task_class": "standard_bugfix"},
                    "known_attempt_ids": ["c1"],
                }),
            )
            self.assertEqual(rc, 0)
            self.assertFalse(beg2["created"])
            self.assertEqual(beg2["known_attempt_ids"], ["c1", "m1"])
            self.assertEqual(beg2["started_at"], beg["started_at"])

            # Pending lists missing autonomy decision
            rc, pend = _run_cli(*base, "sample", "pending", "--stale-seconds", "0")
            self.assertEqual(rc, 0)
            self.assertEqual(pend["pending_count"], 1)
            self.assertEqual(pend["stale_count"], 1)
            self.assertEqual(pend["pending"][0]["missing_autonomy_decisions"], ["dec-1"])

            # Backdate checkpoint to verify recover flags stale pending samples
            db = Path(tmp) / "ledger.sqlite3"
            with Ledger(db) as ledger:
                ck = ledger.get_checkpoint("sample_pending:t-p0")
                payload = dict(ck["payload"])
                payload["started_at"] = "2020-01-01T00:00:00Z"
                ledger.save_checkpoint("sample_pending:t-p0", "t-p0", "pending", payload)
                rec = inspect_recovery_state(ledger)
                self.assertTrue(rec["recovery_required"])
                self.assertEqual(rec["stale_pending_sample_count"], 1)

            # Partial incremental record must NOT close checkpoint when expected_attempts=2
            rc, partial = _run_cli(
                *base,
                "sample",
                "record",
                "--input",
                json.dumps({
                    "task": {"task_id": "t-p0", "task_class": "standard_bugfix"},
                    "attempts": [{"call_id": "m1", "role": "orchestrator", "model_id": "p/a", "status": "completed"}],
                    "outcome": {"status": "partial", "verification_type": "none"},
                }),
            )
            self.assertEqual(rc, 0)
            self.assertFalse(partial["pending_checkpoint_closed"])
            self.assertEqual(partial["missing_autonomy_decisions"], ["dec-1"])

            # --require-autonomy-resolved blocks when decision is missing/unverified
            final_payload = json.dumps({
                "task": {"task_id": "t-p0", "task_class": "standard_bugfix", "host_thread_id": "thr-1"},
                "attempts": [
                    {"call_id": "m1", "role": "orchestrator", "model_id": "p/a", "status": "completed"},
                    {"call_id": "c1", "role": "executor", "model_id": "p/b", "status": "completed"},
                ],
                "outcome": {"status": "pass", "verification_type": "deterministic"},
                "attributions": [
                    {"role": "executor", "model_id": "p/b", "contribution": "initial_correct", "evidence_ref": "pytest:pass"}
                ],
            })
            rc, err = _run_cli(
                *base,
                "sample",
                "record",
                "--expected-attempts",
                "2",
                "--require-autonomy-resolved",
                "--input",
                final_payload,
            )
            self.assertEqual(rc, 2)
            self.assertIn("dec-1", err["message"])
            # Transaction rolled back: c1 must NOT have been inserted
            self.assertEqual(_run_cli(*base, "sample", "pending")[1]["pending"][0]["recorded_calls_count"], 1)

            # Resolve autonomy decision dec-1
            rc, _ = _run_cli(
                *base,
                "autonomy",
                "record",
                "--input",
                json.dumps({
                    "decision_id": "dec-1",
                    "task_id": "t-p0",
                    "decision_type": "technical_choice",
                    "autonomy_level": "A1",
                    "deliberation_level": "D0",
                    "autonomy_mode": "balanced",
                    "risk_level": "low",
                    "reversible": True,
                    "user_interruption": False,
                    "decision_source": "main_agent",
                    "verification_type": "deterministic",
                    "outcome": "pass",
                }),
            )
            self.assertEqual(rc, 0)

            # Now final record succeeds and closes pending checkpoint
            rc, done = _run_cli(
                *base,
                "sample",
                "record",
                "--expected-attempts",
                "2",
                "--require-autonomy-resolved",
                "--input",
                final_payload,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(done["pending_checkpoint_closed"])
            self.assertEqual(done["missing_autonomy_decisions"], [])
            self.assertEqual(_run_cli(*base, "sample", "pending")[1]["pending_count"], 0)
            # Recovery no longer flags stale pending samples
            rc, rec_out = _run_cli(*base, "recover")
            self.assertEqual(rc, 0)
            self.assertEqual(rec_out["stale_pending_sample_count"], 0)


class TestP1ProvenanceAndIsolation(unittest.TestCase):
    def test_synthetic_exclusion_credibility_and_prefix_hints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = ("--data-dir", tmp)
            self.assertEqual(_run_cli(*base, "init")[0], 0)

            # Real verified task
            rc, _ = _run_cli(
                *base,
                "sample",
                "record",
                "--expected-attempts",
                "1",
                "--input",
                json.dumps({
                    "task": {"task_id": "real-1", "task_class": "standard_bugfix", "sample_kind": "real"},
                    "attempts": [{"call_id": "rm1", "role": "orchestrator", "model_id": "p/a", "status": "completed"}],
                    "outcome": {"status": "pass", "verification_type": "deterministic"},
                    "attributions": [
                        {"role": "orchestrator", "model_id": "p/a", "contribution": "initial_correct", "evidence_ref": "ok:1"}
                    ],
                }),
            )
            self.assertEqual(rc, 0)

            # Benchmark synthetic task (with tokens — must NOT inflate real_coverage!)
            rc, _ = _run_cli(
                *base,
                "sample",
                "record",
                "--expected-attempts",
                "1",
                "--input",
                json.dumps({
                    "task": {"task_id": "bench-1", "task_class": "standard_bugfix", "sample_kind": "benchmark"},
                    "attempts": [{
                        "call_id": "bm1",
                        "role": "orchestrator",
                        "model_id": "p/b",
                        "status": "completed",
                        "input_tokens": 500,
                        "output_tokens": 100,
                    }],
                    "outcome": {"status": "pass", "verification_type": "deterministic"},
                }),
            )
            self.assertEqual(rc, 0)

            # Historical-style batch prefix rows marked unknown (must stay unknown, only hint!)
            for i in range(1, 6):
                rc, _ = _run_cli(
                    *base,
                    "sample",
                    "record",
                    "--input",
                    json.dumps({
                        "task": {"task_id": f"mb-{i:02d}", "task_class": "standard_bugfix", "sample_kind": "unknown"},
                        "attempts": [{"call_id": f"mc-{i}", "role": "executor", "model_id": "p/c", "status": "completed"}],
                        "outcome": {"status": "pass", "verification_type": "model_only"},
                    }),
                )
                self.assertEqual(rc, 0)

            h = _run_cli(*base, "sampling", "health")[1]["collection"]
            self.assertEqual(h["by_sample_kind"]["real"], 1)
            self.assertEqual(h["by_sample_kind"]["benchmark"], 1)
            self.assertEqual(h["by_sample_kind"]["unknown"], 5)
            self.assertEqual(h["synthetic_calls_excluded"], 1)
            self.assertEqual(h["real_calls_total"], 6)
            self.assertEqual(h["by_credibility_tier"]["verified_task_record"], 1)
            self.assertEqual(h["by_credibility_tier"]["synthetic_excluded"], 1)
            self.assertEqual(h["by_credibility_tier"]["unverified_task_record"], 5)
            # Synthetic task had tokens; real rows did not -> real_coverage must be 0.0!
            self.assertEqual(h["real_coverage"]["input_tokens"], 0.0)
            self.assertEqual(h["batch_prefix_hints"], [
                {"prefix": "mb", "task_count": 5, "note": "heuristic_review_hint_not_classified"}
            ])
            self.assertIn("tasks_missing_orchestrator", h["anomalies"])
            self.assertIn("zero_cost_coverage", h["anomalies"])
            self.assertIn("zero_latency_coverage", h["anomalies"])

    def test_collection_health_cost_dict_without_estimated_flag(self) -> None:
        h = Ledger.collection_health(
            [{
                "task_id": "t1",
                "call_id": "c1",
                "role": "orchestrator",
                "model_id": "p/a",
                "status": "completed",
                "idempotency_key": "sample:t1:c1",
                "created_at": "2026-12-30T00:00:00Z",
                "input_tokens": 10,
                "output_tokens": 5,
                "latency_ms": 100,
                "cost_usd": 0.01,
            }],
            1,
        )
        self.assertEqual(h["field_counts"]["non_estimated_cost_usd"], 1)
        self.assertEqual(h["estimated_cost_count"], 0)


class TestP2ZedTelemetry(unittest.TestCase):
    def _write_fake_telemetry_log(self, path: Path) -> None:
        events = [
            {"type": "Flexible", "event_type": "App Opened", "milliseconds_since_first_event": 0, "event_properties": {"event_source": "zed"}},
            # Completion 1 with streaming 0 placeholder + intermediate + final usage (must deduplicate to 100/20/50/0!)
            {"type": "Flexible", "event_type": "Agent Thread Completion", "milliseconds_since_first_event": 10, "event_properties": {
                "thread_id": "thr-main", "parent_thread_id": None, "prompt_id": "p1",
                "model": "anthropic/kimi-k3.2-flash", "model_provider": "nonelinear", "attempt": 0,
                "secret_prompt_text": "sk-1234567890123456789012345",
            }},
            {"type": "Flexible", "event_type": "Agent Thread Completion Usage Updated", "milliseconds_since_first_event": 5000, "event_properties": {
                "thread_id": "thr-main", "parent_thread_id": None, "prompt_id": "p1",
                "model": "anthropic/kimi-k3.2-flash", "model_provider": "nonelinear",
                "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            }},
            {"type": "Flexible", "event_type": "Agent Thread Completion Usage Updated", "milliseconds_since_first_event": 1200, "event_properties": {
                "thread_id": "thr-main", "parent_thread_id": None, "prompt_id": "p1",
                "model": "anthropic/kimi-k3.2-flash", "model_provider": "nonelinear",
                "input_tokens": 60, "output_tokens": 10, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 0,
            }},
            {"type": "Flexible", "event_type": "Agent Thread Completion Usage Updated", "milliseconds_since_first_event": 400, "event_properties": {
                "thread_id": "thr-main", "parent_thread_id": None, "prompt_id": "p1",
                "model": "anthropic/kimi-k3.2-flash", "model_provider": "nonelinear",
                "input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50, "cache_creation_input_tokens": 0,
            }},
            # Completion 2 on same prompt_id (tool loop turn)
            {"type": "Flexible", "event_type": "Agent Thread Completion", "milliseconds_since_first_event": 450, "event_properties": {
                "thread_id": "thr-main", "parent_thread_id": None, "prompt_id": "p1",
                "model": "anthropic/kimi-k3.2-flash", "model_provider": "nonelinear", "attempt": 0,
            }},
            {"type": "Flexible", "event_type": "Agent Thread Completion Usage Updated", "milliseconds_since_first_event": 900, "event_properties": {
                "thread_id": "thr-main", "parent_thread_id": None, "prompt_id": "p1",
                "model": "anthropic/kimi-k3.2-flash", "model_provider": "nonelinear",
                "input_tokens": 30, "output_tokens": 15, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5,
            }},
            # Subagent hierarchy + Turn completed with real turn_time_ms
            {"type": "Flexible", "event_type": "Subagent Started", "milliseconds_since_first_event": 950, "event_properties": {
                "session": "thr-main", "subagent_session": "thr-sub-1", "depth": 1, "is_resumed": False,
            }},
            {"type": "Flexible", "event_type": "Agent Turn Completed", "milliseconds_since_first_event": 1000, "event_properties": {
                "session": "thr-sub-1", "parent_session_id": "thr-main",
                "model": "nonelinear/glm-5.4", "status": "success", "turn_time_ms": 4200,
            }},
            {"type": "Flexible", "event_type": "Subagent Completed", "milliseconds_since_first_event": 1001, "event_properties": {
                "subagent_session": "thr-sub-1", "status": "completed",
            }},
            # Malformed line must be counted, not crash
            "not valid json",
        ]
        lines = [e if isinstance(e, str) else json.dumps(e) for e in events]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_parse_dedupe_import_reconcile_and_enrich(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tlog = Path(tmp) / "telemetry.log"
            self._write_fake_telemetry_log(tlog)

            # Dry run works without DB creation
            base = ("--data-dir", tmp)
            rc, dry = _run_cli(*base, "telemetry", "import", "--source", str(tlog), "--dry-run")
            self.assertEqual(rc, 0)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["events_parsed"], 9)
            self.assertEqual(dry["ignored_events"], 1)
            self.assertEqual(dry["malformed_lines"], 1)
            self.assertFalse((Path(tmp) / "ledger.sqlite3").exists())
            s = dry["summary"]
            self.assertEqual(s["token_totals"], {
                "input_tokens": 130,
                "output_tokens": 35,
                "cache_read_tokens": 150,
                "cache_creation_tokens": 5,
            })
            self.assertFalse(s["cost_available"])
            self.assertFalse(s["per_completion_latency_available"])
            self.assertTrue(s["turn_time_ms_available"])
            # Ensure unknown secret field was strictly dropped
            parsed = parse_zed_telemetry_log(tlog)
            self.assertNotIn("sk-", json.dumps(parsed["events"]))

            # Non-dry-run refuses uninitialized ledger
            rc, _ = _run_cli(*base, "telemetry", "import", "--source", str(tlog))
            self.assertEqual(rc, 2)
            self.assertFalse((Path(tmp) / "ledger.sqlite3").exists())

            # Status on uninitialized ledger is read-only and empty
            rc, st = _run_cli(*base, "telemetry", "status")
            self.assertEqual(rc, 0)
            self.assertFalse(st["table_exists"])

            self.assertEqual(_run_cli(*base, "init")[0], 0)

            # First import inserts 9, second import skips all 9 (idempotent)
            rc, imp1 = _run_cli(*base, "telemetry", "import", "--source", str(tlog))
            self.assertEqual(rc, 0)
            self.assertEqual((imp1["inserted"], imp1["skipped_duplicate"]), (9, 0))
            rc, imp2 = _run_cli(*base, "telemetry", "import", "--source", str(tlog))
            self.assertEqual(rc, 0)
            self.assertEqual((imp2["inserted"], imp2["skipped_duplicate"]), (0, 9))

            # Record a CAR task linked only to thr-main (leave thr-sub-1 unmatched first)
            rc, _ = _run_cli(
                *base,
                "sample",
                "record",
                "--expected-attempts",
                "2",
                "--input",
                json.dumps({
                    "task": {"task_id": "task-z", "task_class": "standard_bugfix", "host_thread_id": "thr-main"},
                    "attempts": [
                        {"call_id": "zm1", "role": "orchestrator", "model_id": "p/main", "status": "completed", "input_tokens": 999},
                        {"call_id": "zc1", "role": "executor", "model_id": "nonelinear/glm-5.4", "status": "completed"},
                    ],
                    "outcome": {"status": "pass", "verification_type": "deterministic"},
                }),
            )
            self.assertEqual(rc, 0)

            # Health detects unmatched host subagent thread thr-sub-1
            h = _run_cli(*base, "sampling", "health")[1]["collection"]
            self.assertEqual(h["host_calls_verified"], 1)
            self.assertIn("unmatched_host_threads", h["anomalies"])
            self.assertEqual(h["telemetry"]["unmatched_threads_count"], 1)

            # Reconcile + enrich NULL fields only (must NOT overwrite zm1.input_tokens=999!)
            rc, rec = _run_cli(
                *base,
                "telemetry",
                "reconcile",
                "--link",
                "thr-main:task-z:zm1",
                "--link",
                "thr-sub-1:task-z:zc1",
                "--enrich",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(rec["calls_enriched"], 2)
            self.assertEqual(rec["summary"]["unmatched_threads_count"], 0)
            self.assertEqual(rec["summary"]["thread_coverage"], 1.0)
            self.assertEqual(rec["summary"]["subagent_coverage"], 1.0)

            with Ledger(Path(tmp) / "ledger.sqlite3", read_only=True) as ledger:
                zm1 = dict(ledger._conn.execute("SELECT input_tokens, output_tokens, cached_tokens, cost_usd, latency_ms FROM calls WHERE call_id='zm1'").fetchone())
                zc1 = dict(ledger._conn.execute("SELECT input_tokens, output_tokens, cached_tokens, cost_usd, latency_ms, notes FROM calls WHERE call_id='zc1'").fetchone())
            # zm1 kept existing input_tokens=999, filled NULL output/cached, kept cost_usd=None & latency_ms=None
            self.assertEqual(zm1, {"input_tokens": 999, "output_tokens": 35, "cached_tokens": 150, "cost_usd": None, "latency_ms": None})
            # zc1 got real turn_time_ms=4200 with duration_source=host, kept cost_usd=None
            self.assertEqual(zc1["latency_ms"], 4200)
            self.assertIsNone(zc1["cost_usd"])
            self.assertIn("duration_source=host", zc1["notes"])


if __name__ == "__main__":
    unittest.main()
