"""Unit tests for strict TaskSpec input validation in CLI."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cost_aware_router.cli import (
    TaskInputError,
    _TASK_ALLOWED_FIELDS,
    _task_from_dict,
)
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec


class TestCliTaskValidation(unittest.TestCase):
    def _run_cli(self, data_dir: str, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)
        return subprocess.run(
            [sys.executable, "-m", "cost_aware_router.cli", "--data-dir", data_dir, *args],
            text=True,
            capture_output=True,
            timeout=20,
            env=env,
        )

    def test_allowlist_matches_taskspec_fields(self) -> None:
        self.assertEqual(
            _TASK_ALLOWED_FIELDS,
            frozenset(f.name for f in dataclasses.fields(TaskSpec)),
        )

    def test_rejects_misnamed_aliases_and_unknown_keys(self) -> None:
        with self.assertRaises(TaskInputError) as ctx:
            _task_from_dict(
                {
                    "task_type": "high_impact_decision",
                    "impact": "high",
                    "disagreement_present": True,
                }
            )
        self.assertIsInstance(ctx.exception, ValueError)
        msg = str(ctx.exception)
        for expected in (
            "task_type -> task_class",
            "impact -> risk_level",
            "disagreement_present -> existing_disagreement",
            "metadata",
        ):
            self.assertIn(expected, msg)

        with self.assertRaises(TaskInputError) as ctx_benign:
            _task_from_dict({"task_id": "t1", "notes": "extra"})
        self.assertIn("notes", str(ctx_benign.exception))

        with self.assertRaises(TaskInputError) as ctx_typo:
            _task_from_dict({"task_id": "t1", "risk_levle": "high"})
        self.assertIn("did you mean risk_level?", str(ctx_typo.exception))

    def test_rejects_non_dict_and_bad_metadata(self) -> None:
        for bad in ([], None, "text", 42):
            with self.assertRaises(TaskInputError):
                _task_from_dict(bad)  # type: ignore[arg-type]
        with self.assertRaises(TaskInputError):
            _task_from_dict({"task_id": "t1", "metadata": ["not", "dict"]})

    def test_full_21_field_taskspec_parses_unchanged(self) -> None:
        full = dataclasses.asdict(
            TaskSpec(
                task_id="t-full",
                task_class="high_impact_decision",
                summary="full contract check",
                risk_level="high",
                reversible=False,
                mode="quality",
                material_uncertainty=True,
                deterministic_check_sufficient=False,
                existing_disagreement=True,
                user_requested_deliberation=False,
                independent_subtasks=2,
                non_overlapping_writes=True,
                side_effect_level="read_only",
                budget_mode="controlled",
                task_budget_usd=1.5,
                max_calls=6,
                max_input_tokens_per_call=8000,
                max_output_tokens_per_call=2000,
                max_reasoning_tokens_per_call=1000,
                requires_external_research=False,
                metadata={"caller_tag": "ok"},
            )
        )
        self.assertEqual(len(full), 21)
        parsed = _task_from_dict(full)
        self.assertEqual(dataclasses.asdict(parsed), full)

    def test_cli_exits_2_on_unknown_fields_and_non_dict(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            init_res = self._run_cli(d, "init")
            self.assertEqual(init_res.returncode, 0, init_res.stderr)

            bad_json = json.dumps(
                {"task_type": "bugfix", "impact": "high", "disagreement_present": True}
            )
            for cmd in (
                ("route", "--input", bad_json),
                ("plan-deliberation", "--input", bad_json),
                ("workflow", "start", "--input", bad_json),
                ("route", "--input", "[]"),
            ):
                res = self._run_cli(d, *cmd)
                self.assertEqual(res.returncode, 2, f"{cmd}: {res.stdout} {res.stderr}")
                payload = json.loads(res.stdout)
                self.assertEqual(payload.get("error"), "TaskInputError")

    def test_skill_minimal_sample_record_example_succeeds(self) -> None:
        sample = {
            "task": {"task_id": "t1", "task_class": "standard_bugfix", "risk_level": "low"},
            "attempts": [
                {
                    "call_id": "c1",
                    "role": "executor",
                    "model_id": "nonelinear/glm-5.4",
                    "status": "completed",
                }
            ],
            "outcome": {"status": "pass", "verification_type": "deterministic"},
            "attributions": [
                {
                    "role": "executor",
                    "model_id": "nonelinear/glm-5.4",
                    "contribution": "initial_correct",
                    "evidence_ref": "pytest:pass",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "ledger.sqlite3"
            ledger = Ledger(db)
            ledger.init_schema()
            try:
                res = ledger.record_sample(
                    task=sample["task"],
                    attempts=sample["attempts"],
                    outcome=sample["outcome"],
                    attributions=sample["attributions"],
                )
            finally:
                ledger.close()
        self.assertEqual(res["calls_inserted"], 1)
        self.assertEqual(res["attributions_inserted"], 1)


if __name__ == "__main__":
    unittest.main()
