"""Focused tests for optional experience observation fields (duration, timeout, enums).

Only isolated temporary ledgers are used; no real ledger is touched.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from cost_aware_router.ledger import (
    EXPERIENCE_COMPLEXITY_LEVELS,
    EXPERIENCE_CONTEXT_BUCKETS,
    EXPERIENCE_DURATION_SOURCES,
    EXPERIENCE_ERROR_KINDS,
    EXPERIENCE_OBSERVATION_COLUMNS,
    EXPERIENCE_VERIFICATION_SOURCES,
    SCHEMA_VERSION,
    Ledger,
    provider_for_model_id,
)

EV_1 = "0123456789abcdef0123456789abcdef"
EV_2 = "ffffffffffffffffffffffffffffffff"
EV_3 = "00000000000000000000000000000000"
EV_4 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

FULL = {
    "duration_ms": 1234,
    "duration_source": "end_to_end",
    "timeout": False,
    "retry_count": 1,
    "complexity": "medium",
    "verification_source": "deterministic",
    "error_kind": None,
    "context_bucket": "large",
}


def _record(ledger: Ledger, event_id: str, model: str = "model-a", **overrides):
    """Record with the FULL observation by default; overrides replace fields (None clears)."""
    kwargs = dict(FULL)
    kwargs.update(overrides)
    return ledger.record_experience(
        event_id=event_id,
        task_class="simple_edit",
        role="executor",
        model_id=model,
        verification="pass",
        **kwargs,
    )


class TestObservationValidation(unittest.TestCase):
    def test_full_observation_round_trips_through_list_experiences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                self.assertTrue(_record(ledger, EV_1))
                rows = ledger.list_experiences()
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["event_id"], EV_1)
                self.assertEqual(row["task_class"], "simple_edit")
                self.assertEqual(row["role"], "executor")
                self.assertEqual(row["model_id"], "model-a")
                self.assertEqual(row["verification"], "pass")
                self.assertTrue(row["created_at"])
                self.assertEqual(row["provider"], "unknown")
                for col in EXPERIENCE_OBSERVATION_COLUMNS:
                    self.assertEqual(row[col], FULL[col], col)
                self.assertIs(row["timeout"], False)

    def test_duration_ms_must_be_positive_int(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for bad in (0, -1, 1.5, "100", True):
                    with self.assertRaises(ValueError, msg=repr(bad)):
                        _record(ledger, EV_1, duration_ms=bad)
                self.assertEqual(ledger.list_experiences(), [])

    def test_duration_ms_and_source_must_be_paired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                with self.assertRaises(ValueError):
                    _record(ledger, EV_1, duration_source=None)
                with self.assertRaises(ValueError):
                    _record(ledger, EV_1, duration_ms=None)
                self.assertEqual(ledger.list_experiences(), [])

    def test_duration_source_enum_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                with self.assertRaises(ValueError):
                    _record(ledger, EV_1, duration_source="stopwatch")
                for src in EXPERIENCE_DURATION_SOURCES:
                    self.assertEqual(src in ("end_to_end", "host", "manual"), True)
                self.assertEqual(ledger.list_experiences(), [])

    def test_timeout_must_be_strict_bool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for bad in (1, 0, "true", "yes"):
                    with self.assertRaises(ValueError, msg=repr(bad)):
                        _record(ledger, EV_1, timeout=bad)
                self.assertEqual(ledger.list_experiences(), [])

    def test_retry_count_must_be_non_negative_int(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for bad in (-1, 2.0, "3", True):
                    with self.assertRaises(ValueError, msg=repr(bad)):
                        _record(ledger, EV_1, retry_count=bad)
                self.assertTrue(_record(ledger, EV_1, retry_count=0))
                self.assertEqual(ledger.list_experiences()[0]["retry_count"], 0)

    def test_enum_fields_reject_unknown_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for field, bad in (
                    ("complexity", "extreme"),
                    ("verification_source", "gut_feeling"),
                    ("error_kind", "crashed"),
                    ("context_bucket", "medium-large"),
                ):
                    with self.assertRaises(ValueError, msg=field):
                        _record(ledger, EV_1, **{field: bad})
                self.assertEqual(ledger.list_experiences(), [])

    def test_error_kind_timeout_requires_timeout_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                with self.assertRaises(ValueError):
                    _record(ledger, EV_1, error_kind="timeout", timeout=False)
                with self.assertRaises(ValueError):
                    _record(ledger, EV_1, error_kind="timeout", timeout=None)
                self.assertTrue(_record(ledger, EV_1, error_kind="timeout", timeout=True))
                row = ledger.list_experiences()[0]
                self.assertIs(row["timeout"], True)
                self.assertEqual(row["error_kind"], "timeout")

    def test_timeout_true_without_error_kind_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                self.assertTrue(_record(ledger, EV_1, timeout=True, error_kind=None))
                row = ledger.list_experiences()[0]
                self.assertIs(row["timeout"], True)
                self.assertIsNone(row["error_kind"])

    def test_validation_failure_has_no_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                # duration_ms without a source is rejected before any write happens.
                with self.assertRaises(ValueError):
                    ledger.record_experience(
                        EV_1, "simple_edit", "executor", "model-a", "pass", duration_ms=10
                    )
                self.assertEqual(ledger.list_experiences(), [])
                self.assertEqual(ledger.summarize_experiences()["total"], 0)
                self.assertEqual(ledger.list_audit_events(100), [])


class TestObservationIdempotency(unittest.TestCase):
    def test_exact_retry_is_idempotent_and_preserves_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                self.assertTrue(_record(ledger, EV_1))
                before = ledger.list_experiences()
                self.assertFalse(_record(ledger, EV_1))
                self.assertEqual(ledger.list_experiences(), before)
                self.assertEqual(ledger.summarize_experiences()["total"], 1)

    def test_legacy_retry_without_observation_fields_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                self.assertTrue(_record(ledger, EV_1))
                # A caller predating these fields retries with only the original dimensions.
                self.assertFalse(
                    ledger.record_experience(
                        EV_1, "simple_edit", "executor", "model-a", "pass"
                    )
                )
                row = ledger.list_experiences()[0]
                for col in EXPERIENCE_OBSERVATION_COLUMNS:
                    self.assertEqual(row[col], FULL[col], col)

    def test_conflicting_observation_field_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                self.assertTrue(_record(ledger, EV_1, error_kind="provider_error"))
                for field, other in (
                    ("duration_ms", 9999),
                    ("duration_source", "host"),
                    ("timeout", True),
                    ("retry_count", 5),
                    ("complexity", "high"),
                    ("verification_source", "human"),
                    ("error_kind", "rate_limit"),
                    ("context_bucket", "small"),
                ):
                    if field == "timeout":
                        # error_kind is provider_error here, so timeout=True is a plain conflict.
                        with self.assertRaises(ValueError, msg=field):
                            _record(ledger, EV_1, timeout=True)
                        continue
                    with self.assertRaises(ValueError, msg=field):
                        _record(ledger, EV_1, **{field: other})
                row = ledger.list_experiences()[0]
                expected = dict(FULL, error_kind="provider_error")
                for col in EXPERIENCE_OBSERVATION_COLUMNS:
                    self.assertEqual(row[col], expected[col], col)

    def test_partial_retry_fills_only_missing_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                self.assertTrue(
                    ledger.record_experience(
                        EV_1, "simple_edit", "executor", "model-a", "pass",
                        duration_ms=500, duration_source="host",
                    )
                )
                # Same event later reports a retry count; compatible, so the retry is accepted
                # and only the previously-unknown field is filled in.
                self.assertFalse(
                    _record(
                        ledger, EV_1,
                        duration_ms=500, duration_source="host",
                        timeout=None, complexity=None, verification_source=None,
                        context_bucket=None, retry_count=2,
                    )
                )
                row = ledger.list_experiences()[0]
                self.assertEqual(row["duration_ms"], 500)
                self.assertEqual(row["duration_source"], "host")
                self.assertEqual(row["retry_count"], 2)
                self.assertIsNone(row["complexity"])
                self.assertIsNone(row["timeout"])


class TestListAndSummary(unittest.TestCase):
    def test_list_experiences_orders_by_created_at_then_event_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                _record(ledger, EV_2, model="p/claude-1", duration_ms=None, duration_source=None)
                _record(ledger, EV_1, model="glm-5.4")
                _record(ledger, EV_3, model="gpt-5", timeout=True, error_kind="timeout")
                rows = ledger.list_experiences()
                # created_at has microsecond precision, so rows come back in insertion order.
                self.assertEqual([r["event_id"] for r in rows], [EV_2, EV_1, EV_3])
                self.assertEqual([r["provider"] for r in rows], ["p", "unknown", "unknown"])
                self.assertIs(rows[0]["duration_ms"], None)
                self.assertIs(rows[2]["timeout"], True)

    def test_by_model_timing_reports_duration_and_timeout_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                _record(ledger, EV_1, model="model-a", duration_ms=1000, duration_source="host", timeout=False, retry_count=0)
                _record(ledger, EV_2, model="model-a", duration_ms=3000, duration_source="host", timeout=True, error_kind="timeout", retry_count=2)
                _record(ledger, EV_3, model="model-b", duration_ms=None, duration_source=None, timeout=False, retry_count=None)
                _record(ledger, EV_4, model="model-b", duration_ms=None, duration_source=None, timeout=False, retry_count=None)
                summary = ledger.summarize_experiences()
                timing = {t["model_id"]: t for t in summary["by_model_timing"]}
                self.assertEqual(set(timing), {"model-a", "model-b"})

                a = timing["model-a"]
                self.assertEqual(a["count"], 2)
                self.assertEqual(a["timed_count"], 2)
                self.assertEqual(a["timeout_count"], 1)
                self.assertEqual(a["duration_ms"], {"avg": 2000.0, "min": 1000, "max": 3000})
                self.assertEqual(a["retry_count_total"], 2)

                b = timing["model-b"]
                self.assertEqual(b["count"], 2)
                self.assertEqual(b["timed_count"], 0)
                self.assertEqual(b["timeout_count"], 0)
                self.assertIsNone(b["duration_ms"])
                self.assertEqual(b["retry_count_total"], 0)

                # Existing aggregate keys keep their exact shape.
                self.assertEqual(summary["by_model"], [
                    {"value": "model-a", "count": 2}, {"value": "model-b", "count": 2},
                ])

    def test_empty_summary_includes_timing_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                summary = ledger.summarize_experiences()
                self.assertEqual(summary, Ledger.empty_experience_summary())
                self.assertEqual(summary["by_model_timing"], [])

    def test_provider_derived_from_model_id_only(self) -> None:
        cases = {
            "nonelinear/glm-5.4": "nonelinear",
            "非线/minimax-m4": "非线",
            "p/claude-1": "p",
            "glm-5.4": "unknown",
            "gpt-5": "unknown",
            "unknown": "unknown",
            "mystery-model": "unknown",
        }
        for model_id, provider in cases.items():
            self.assertEqual(provider_for_model_id(model_id), provider, model_id)
        # provider is never stored: the side table has no such column.
        self.assertNotIn("provider", EXPERIENCE_OBSERVATION_COLUMNS)


class TestSchemaIsolation(unittest.TestCase):
    def test_side_table_keeps_experiences_shape_and_user_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                _record(ledger, EV_1)
                exp_cols = [
                    r["name"] for r in ledger._conn.execute("PRAGMA table_info(experiences)")
                ]
                self.assertEqual(
                    exp_cols,
                    ["event_id", "task_class", "role", "model_id", "verification", "created_at"],
                )
                self.assertEqual(
                    ledger._conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
                )
                info = ledger.inspect_schema_compatibility()
                self.assertTrue(info["schema_compatible"])
                self.assertEqual(info["schema_status"], "compatible")
                self.assertEqual(info["tables"]["experiences"]["row_count"], 1)

    def test_record_without_observation_fields_writes_no_side_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                self.assertTrue(
                    ledger.record_experience(EV_1, "simple_edit", "executor", "model-a", "pass")
                )
                self.assertEqual(
                    ledger._conn.execute(
                        "SELECT COUNT(*) FROM experience_observations"
                    ).fetchone()[0],
                    0,
                )
                row = ledger.list_experiences()[0]
                for col in EXPERIENCE_OBSERVATION_COLUMNS:
                    self.assertIsNone(row[col], col)
                self.assertEqual(ledger.summarize_experiences()["by_model_timing"], [{
                    "model_id": "model-a",
                    "provider": "unknown",
                    "count": 1,
                    "timed_count": 0,
                    "timeout_count": 0,
                    "duration_ms": None,
                    "retry_count_total": 0,
                }])

    def test_old_read_only_ledger_without_side_table_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite3"
            with Ledger(db) as ledger:
                ledger.record_experience(EV_1, "simple_edit", "executor", "model-a", "pass")
            # Simulate a ledger written by an older binary: no side table at all.
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TABLE experience_observations")
                conn.commit()
            finally:
                conn.close()

            with Ledger(db, read_only=True) as ledger:
                self.assertFalse(ledger._experience_observations_table_exists())
                rows = ledger.list_experiences()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["event_id"], EV_1)
                self.assertTrue(rows[0]["created_at"])
                for col in EXPERIENCE_OBSERVATION_COLUMNS:
                    self.assertIsNone(rows[0][col], col)
                summary = ledger.summarize_experiences()
                self.assertEqual(summary["total"], 1)
                self.assertEqual(summary["by_model"], [{"value": "model-a", "count": 1}])
                self.assertEqual(summary["by_model_timing"], [])

            # Reopening for write re-creates the side table lazily without touching the old row.
            with Ledger(db) as ledger:
                self.assertTrue(ledger._experience_observations_table_exists())
                rows = ledger.list_experiences()
                self.assertEqual(len(rows), 1)
                self.assertIsNone(rows[0]["duration_ms"])
                self.assertEqual(
                    ledger._conn.execute(
                        "SELECT COUNT(*) FROM experience_observations"
                    ).fetchone()[0],
                    0,
                )

    def test_read_only_handle_cannot_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite3"
            with Ledger(db) as ledger:
                ledger.record_experience(EV_1, "simple_edit", "executor", "model-a", "pass")
            with Ledger(db, read_only=True) as ledger:
                with self.assertRaises(sqlite3.OperationalError):
                    _record(ledger, EV_2)

    def test_delivery_error_kinds_summary_and_legacy_ro_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite3"
            with Ledger(db) as ledger:
                ledger.record_experience(EV_1, "complex_bugfix", "reviewer", "非线/gemini-4-neon", "pass")
                ledger.record_experience(
                    EV_2,
                    "complex_bugfix",
                    "reviewer",
                    "非线/gemini-4-neon",
                    "fail",
                    error_kind="empty_output",
                )
                ledger.record_experience(
                    "cccccccccccccccccccccccccccccccc",
                    "complex_bugfix",
                    "reviewer",
                    "非线/gemini-4-neon",
                    "fail",
                    error_kind="invalid_output",
                )
                # Conflict on existing error_kind must raise ValueError
                with self.assertRaises(ValueError):
                    ledger.record_experience(
                        EV_2,
                        "complex_bugfix",
                        "reviewer",
                        "非线/gemini-4-neon",
                        "fail",
                        error_kind="timeout",
                    )
                summary = ledger.summarize_experiences()
                self.assertEqual(
                    summary["by_model_delivery"],
                    [
                        {
                            "model_id": "非线/gemini-4-neon",
                            "provider": "非线",
                            "count": 3,
                            "observation_count": 2,
                            "observation_coverage": 0.6667,
                            "empty_output_count": 1,
                            "invalid_output_count": 1,
                            "delivery_issue_count": 2,
                            "delivery_issue_rate": 1.0,
                            "delivery_issue_rate_all": 0.6667,
                        }
                    ],
                )

            # Drop side table and verify read-only summary reports empty by_model_delivery cleanly
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TABLE experience_observations")
                conn.commit()
            finally:
                conn.close()
            with Ledger(db, read_only=True) as ledger:
                self.assertEqual(ledger.summarize_experiences()["by_model_delivery"], [])


if __name__ == "__main__":
    unittest.main()
