from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from cost_aware_router.cli import main as cli_main
from cost_aware_router.ledger import (
    EXPERIENCE_OBSERVATION_COLUMNS,
    Ledger,
    SchemaIncompatibleError,
)

EV_A = "0123456789abcdef0123456789abcdef"
EV_B = "ffffffffffffffffffffffffffffffff"
EV_C = "00000000000000000000000000000000"


def _add(tmp: str, event_id: str, **overrides: str) -> tuple:
    args = {
        "task_class": "simple_edit",
        "role": "executor",
        "model": "model-a",
        "verification": "pass",
    }
    args.update(overrides)
    argv = [
        "--data-dir", tmp, "experience", "add", "--event-id", event_id,
        "--task-class", args["task_class"], "--role", args["role"],
        "--model", args["model"], "--verification", args["verification"],
    ]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(argv)
    return code, json.loads(buf.getvalue())


def _summary(tmp: str) -> tuple:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(["--data-dir", tmp, "experience", "summary"])
    return code, json.loads(buf.getvalue())


def _init(tmp: str) -> Path:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(["--data-dir", tmp, "init"])
    assert code == 0, buf.getvalue()
    return Path(json.loads(buf.getvalue())["db_path"])


def _run_cli(*argv: str) -> tuple:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(list(argv))
    return code, json.loads(buf.getvalue())


def _install_legacy_experiences_table(db: Path, rows: tuple = ()) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TABLE IF EXISTS experiences")
        conn.execute("DROP INDEX IF EXISTS idx_experiences_model")
        conn.execute(
            """
            CREATE TABLE experiences (
                experience_key TEXT PRIMARY KEY,
                task_class TEXT NOT NULL,
                role TEXT NOT NULL,
                model_id TEXT NOT NULL,
                verification TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        for row in rows:
            conn.execute(
                """
                INSERT INTO experiences (
                    experience_key, task_class, role, model_id, verification, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                row,
            )
        conn.commit()
    finally:
        conn.close()


class TestExperience(unittest.TestCase):
    def test_same_dimensions_different_events_accumulate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            self.assertEqual(_add(tmp, EV_A)[0], 0)
            self.assertEqual(_add(tmp, EV_B)[0], 0)
            code, summary = _summary(tmp)
            self.assertEqual(code, 0)
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["by_assignment"], [{
                "model_id": "model-a", "task_class": "simple_edit", "role": "executor",
                "verification": "pass", "count": 2,
            }])
            self.assertEqual(summary["by_model"], [{"value": "model-a", "count": 2}])
            self.assertEqual(summary["by_task_class"], [{"value": "simple_edit", "count": 2}])
            self.assertEqual(summary["by_role"], [{"value": "executor", "count": 2}])
            self.assertEqual(summary["by_verification"], [{"value": "pass", "count": 2}])

    def test_retry_reusing_event_id_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            code, first = _add(tmp, EV_A)
            self.assertEqual(code, 0)
            self.assertTrue(first["inserted"])
            code, retry = _add(tmp, EV_A)
            self.assertEqual(code, 0)
            self.assertFalse(retry["inserted"])
            self.assertEqual(retry["event_id"], EV_A)
            self.assertEqual(_summary(tmp)[1]["total"], 1)

    def test_same_event_id_with_different_dimensions_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            self.assertEqual(_add(tmp, EV_A, verification="pass")[0], 0)
            for override in (
                {"verification": "fail"},
                {"model": "model-b"},
                {"role": "reviewer"},
                {"task_class": "research"},
            ):
                code, out = _add(tmp, EV_A, **override)
                self.assertEqual(code, 2, override)
                self.assertEqual(out["error"], "ValueError")
                self.assertIn("Conflicting event_id", out["message"])
            self.assertEqual(_summary(tmp)[1]["total"], 1)
            self.assertEqual(_summary(tmp)[1]["by_verification"], [{"value": "pass", "count": 1}])

    def test_unicode_model_id_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            for event_id, model in (
                (EV_A, "非线/minimax-m4"),
                (EV_B, "通义千问-最新.2"),
                (EV_C, "模型:版本_1"),
            ):
                code, out = _add(tmp, event_id, model=model)
                self.assertEqual(code, 0, model)
                self.assertEqual(out["model_id"], model)
            summary = _summary(tmp)[1]
            self.assertEqual(summary["total"], 3)
            self.assertEqual(
                summary["by_model"],
                [
                    {"value": "模型:版本_1", "count": 1},
                    {"value": "通义千问-最新.2", "count": 1},
                    {"value": "非线/minimax-m4", "count": 1},
                ],
            )

    def test_model_id_rejects_whitespace_and_malformed_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            for index, bad_model in enumerate(
                ("my favorite model", "model a\tb", " model-a", "model-a ", "", "非 线", "x" * 129)
            ):
                code, out = _add(tmp, f"{index:032x}", model=bad_model)
                self.assertEqual(code, 2, repr(bad_model))
                self.assertEqual(out["error"], "ValueError")
            self.assertEqual(_summary(tmp)[1]["total"], 0)

            # A leading separator is rejected by the ledger validator; pass it with '=' so
            # argparse does not mistake it for an option flag.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli_main([
                    "--data-dir", tmp, "experience", "add", "--event-id", EV_A,
                    "--task-class", "simple_edit", "--role", "executor",
                    "--model=-leading", "--verification", "pass",
                ])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(buf.getvalue())["error"], "ValueError")
            self.assertEqual(_summary(tmp)[1]["total"], 0)

    def test_event_id_format_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            for bad_id in (
                EV_A.upper(),
                EV_A[:-1],
                EV_A + "0",
                "g" * 32,
                " " + EV_A[:-1],
                EV_A[:-1] + " ",
                "exp_" + EV_A[:-4],
            ):
                code, out = _add(tmp, bad_id)
                self.assertEqual(code, 2, repr(bad_id))
                self.assertEqual(out["error"], "ValueError")
                self.assertIn("event_id", out["message"])
            self.assertEqual(_summary(tmp)[1]["total"], 0)

            # --event-id is mandatory: argparse rejects its absence before any ledger access.
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                cli_main([
                    "--data-dir", tmp, "experience", "add",
                    "--task-class", "simple_edit", "--role", "executor", "--verification", "pass",
                ])
            self.assertEqual(ctx.exception.code, 2)

    def test_invalid_enums_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            for invalid in (
                ["--task-class", "not_a_class", "--role", "executor", "--verification", "pass"],
                ["--task-class", "simple_edit", "--role", "not_a_role", "--verification", "pass"],
                ["--task-class", "simple_edit", "--role", "executor", "--verification", "maybe"],
            ):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                    cli_main(["--data-dir", tmp, "experience", "add", "--event-id", EV_A, *invalid])
                self.assertEqual(ctx.exception.code, 2)
            self.assertEqual(_summary(tmp)[1]["total"], 0)

    def test_model_defaults_to_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli_main([
                    "--data-dir", tmp, "experience", "add", "--event-id", EV_A,
                    "--task-class", "research", "--role", "researcher", "--verification", "partial",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(buf.getvalue())["model_id"], "unknown")
            self.assertEqual(_summary(tmp)[1]["by_model"], [{"value": "unknown", "count": 1}])

    def test_uninitialized_ledger_refuses_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out = _add(tmp, EV_A)
            self.assertEqual(code, 2)
            self.assertEqual(out["error"], "LedgerNotInitialized")
            self.assertFalse(out["ledger_exists"])
            # Nothing may be bootstrapped: no database file and no sidecar directories.
            self.assertEqual(list(Path(tmp).iterdir()), [])

            # summary stays read-only and does not bootstrap a ledger either.
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli_main(["--data-dir", tmp, "experience", "summary"])
            self.assertEqual(code, 0)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_initialized_legacy_ledger_needs_no_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _init(tmp)
            with Ledger(db) as ledger:
                ledger._conn.execute("DROP TABLE experiences")
                ledger._conn.execute("DROP INDEX IF EXISTS idx_experiences_model")
            self.assertEqual(_summary(tmp)[1]["by_assignment"], [])
            with Ledger(db, read_only=True) as ledger:
                self.assertIsNone(ledger._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='experiences'"
                ).fetchone())
            code, out = _add(tmp, EV_A, model="非线/minimax-m4")
            self.assertEqual(code, 0)
            self.assertTrue(out["inserted"])
            with Ledger(db) as ledger:
                self.assertEqual(ledger.summarize_experiences()["total"], 1)
                self.assertEqual(ledger._conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(_summary(tmp)[1]["by_model"], [{"value": "非线/minimax-m4", "count": 1}])

    def test_no_side_effects_on_budget_tasks_or_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _init(tmp)
            with Ledger(db) as ledger:
                audit_before = len(ledger.list_audit_events(1000))
            for event_id in (EV_A, EV_B, EV_C):
                self.assertEqual(_add(tmp, event_id)[0], 0)
            self.assertEqual(_add(tmp, EV_A)[0], 0)  # retry
            _summary(tmp)
            with Ledger(db) as ledger:
                self.assertEqual(ledger.list_incomplete_tasks(), [])
                self.assertEqual(ledger.list_held_reservations(), [])
                self.assertEqual(ledger.list_calls(), [])
                self.assertEqual(ledger.list_tasks_with_outcomes(), [])
                self.assertEqual(len(ledger.list_audit_events(1000)), audit_before)
                ok, _ = ledger.health_check()
                self.assertTrue(ok)

    def test_recover_detects_legacy_experience_key_schema_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _init(tmp)
            _install_legacy_experiences_table(db)
            code, report = _run_cli("--data-dir", tmp, "recover")
            self.assertEqual(code, 0)
            self.assertTrue(report["ledger_integrity_ok"])
            self.assertFalse(report["schema_compatible"])
            self.assertEqual(report["schema_status"], "migration_required")
            self.assertTrue(report["recovery_required"])
            self.assertEqual(
                report["migrations_available"],
                ["experiences_experience_key_to_event_id"],
            )
            self.assertTrue(any("car migrate" in r for r in report["recommendations"]))

            # experience add must fail closed with SchemaIncompatibleError, not OperationalError
            add_code, add_out = _add(tmp, EV_A)
            self.assertEqual(add_code, 2)
            self.assertEqual(add_out["error"], "SchemaIncompatibleError")
            self.assertIn("car migrate", add_out["remediation"])

            # experience summary remains read-only and functional on legacy schema
            sum_code, sum_out = _summary(tmp)
            self.assertEqual(sum_code, 0)
            self.assertEqual(sum_out["total"], 0)

    def test_migrate_dry_run_and_atomic_backup_migration_with_rows_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _init(tmp)
            legacy_rows = (
                (EV_A, "refactor_large", "executor", "nonelinear/glm-5.4", "pass", "2026-01-01T00:00:00+00:00"),
                ("legacy-key-1", "research", "researcher", "非线/minimax-m4", "partial", "2026-01-02T00:00:00+00:00"),
            )
            _install_legacy_experiences_table(db, rows=legacy_rows)

            # Dry run reports plan without creating backups or mutating schema
            dry_code, dry_out = _run_cli("--data-dir", tmp, "migrate", "--dry-run")
            self.assertEqual(dry_code, 0)
            self.assertEqual(dry_out["status"], "migration_required")
            self.assertFalse(dry_out["migrated"])
            self.assertIsNone(dry_out["backup_path"])
            self.assertFalse((Path(tmp) / "backups").exists())

            # Real migration backs up and upgrades atomically
            mig_code, mig_out = _run_cli("--data-dir", tmp, "migrate")
            self.assertEqual(mig_code, 0)
            self.assertEqual(mig_out["status"], "migrated")
            self.assertTrue(mig_out["migrated"])
            self.assertEqual(mig_out["rows_migrated"], 2)
            self.assertEqual(mig_out["migrations_applied"], ["experiences_experience_key_to_event_id"])
            backup_path = Path(mig_out["backup_path"])
            self.assertTrue(backup_path.exists())

            # Recover is now clean and schema-compatible
            rec_code, rec_out = _run_cli("--data-dir", tmp, "recover")
            self.assertEqual(rec_code, 0)
            self.assertTrue(rec_out["schema_compatible"])
            self.assertEqual(rec_out["schema_status"], "compatible")
            self.assertFalse(rec_out["recovery_required"])

            # Migrated rows preserved; existing hex key kept; new writes succeed
            self.assertEqual(_summary(tmp)[1]["total"], 2)
            self.assertEqual(_add(tmp, EV_A, task_class="refactor_large", role="executor", model="nonelinear/glm-5.4", verification="pass")[1]["inserted"], False)
            self.assertEqual(_add(tmp, EV_B, task_class="parallel_modules", role="orchestrator", model="gemini-4-neon", verification="pass")[0], 0)
            self.assertEqual(_summary(tmp)[1]["total"], 3)

            # Re-running migrate is idempotent and creates no extra backup
            backups_before = sorted((Path(tmp) / "backups").iterdir())
            again_code, again_out = _run_cli("--data-dir", tmp, "migrate")
            self.assertEqual(again_code, 0)
            self.assertEqual(again_out["status"], "up_to_date")
            self.assertFalse(again_out["migrated"])
            self.assertIsNone(again_out["backup_path"])
            self.assertEqual(sorted((Path(tmp) / "backups").iterdir()), backups_before)

            # Rollback verification: restoring backup brings back exact pre-migration schema and rows
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(db) + suffix)
                if sidecar.exists():
                    sidecar.unlink()
            shutil.copyfile(backup_path, db)
            rb_code, rb_rec = _run_cli("--data-dir", tmp, "recover")
            self.assertEqual(rb_code, 0)
            self.assertEqual(rb_rec["schema_status"], "migration_required")
            self.assertEqual(_summary(tmp)[1]["total"], 2)

    def test_migrate_uninitialized_and_incompatible_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out = _run_cli("--data-dir", tmp, "migrate")
            self.assertEqual(code, 2)
            self.assertEqual(out["error"], "LedgerNotInitialized")
            self.assertEqual(list(Path(tmp).iterdir()), [])

        with tempfile.TemporaryDirectory() as tmp:
            db = _init(tmp)
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TABLE experiences")
                conn.execute("CREATE TABLE experiences (weird_id TEXT PRIMARY KEY)")
                conn.commit()
            finally:
                conn.close()

            rec_code, rec_out = _run_cli("--data-dir", tmp, "recover")
            self.assertEqual(rec_code, 0)
            self.assertEqual(rec_out["schema_status"], "incompatible")
            self.assertTrue(rec_out["recovery_required"])

            mig_code, mig_out = _run_cli("--data-dir", tmp, "migrate")
            self.assertEqual(mig_code, 2)
            self.assertEqual(mig_out["error"], "SchemaIncompatibleError")
            self.assertFalse((Path(tmp) / "backups").exists())

            with Ledger(db) as ledger:
                with self.assertRaises(SchemaIncompatibleError):
                    ledger.record_experience(EV_A, "simple_edit", "executor", "model-a", "pass")

    def test_cli_recorded_rows_are_listable_with_empty_observations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _init(tmp)
            self.assertEqual(_add(tmp, EV_A)[0], 0)
            with Ledger(db) as ledger:
                rows = ledger.list_experiences()
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["event_id"], EV_A)
                self.assertEqual(row["model_id"], "model-a")
                self.assertEqual(row["provider"], "unknown")
                self.assertTrue(row["created_at"])
                for col in EXPERIENCE_OBSERVATION_COLUMNS:
                    self.assertIsNone(row[col], col)
                # Legacy callers keep working: the observation table stays empty and the
                # CLI-facing summary keeps its original keys plus the new timing key.
                self.assertEqual(
                    ledger._conn.execute(
                        "SELECT COUNT(*) FROM experience_observations"
                    ).fetchone()[0],
                    0,
                )
                summary = ledger.summarize_experiences()
                self.assertEqual(summary["by_model"], [{"value": "model-a", "count": 1}])
                self.assertEqual(summary["by_model_timing"], [{
                    "model_id": "model-a",
                    "provider": "unknown",
                    "count": 1,
                    "timed_count": 0,
                    "timeout_count": 0,
                    "duration_ms": None,
                    "retry_count_total": 0,
                }])

    def test_migrated_ledger_accepts_observations_and_stays_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _init(tmp)
            _install_legacy_experiences_table(db, rows=(
                (EV_A, "simple_edit", "executor", "model-a", "pass", "2026-01-01T00:00:00+00:00"),
            ))
            mig_code, _ = _run_cli("--data-dir", tmp, "migrate")
            self.assertEqual(mig_code, 0)

            with Ledger(db) as ledger:
                # Migrated row carries no observation; a retry may fill one in.
                self.assertFalse(
                    ledger.record_experience(
                        EV_A, "simple_edit", "executor", "model-a", "pass",
                        duration_ms=250, duration_source="host", timeout=False, retry_count=0,
                        complexity="low", verification_source="deterministic",
                        error_kind=None, context_bucket="small",
                    )
                )
                row = ledger.list_experiences()[0]
                self.assertEqual(row["created_at"], "2026-01-01T00:00:00+00:00")
                self.assertEqual(row["duration_ms"], 250)
                self.assertEqual(row["context_bucket"], "small")
                self.assertIsNone(row["error_kind"])
                info = ledger.inspect_schema_compatibility()
                self.assertTrue(info["schema_compatible"])
                self.assertEqual(info["user_version"], 2)


if __name__ == "__main__":
    unittest.main()
