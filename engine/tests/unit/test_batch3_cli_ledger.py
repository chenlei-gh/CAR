"""Focused regression tests for Batch 3 ledger and CLI hardening."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from cost_aware_router.cli import main as cli_main
from cost_aware_router.ledger import Ledger
from cost_aware_router.recovery import inspect_recovery_state


def _run_cli(data_dir: Path, *args: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(["--data-dir", str(data_dir), *args])
    return code, json.loads(buf.getvalue())


def _seed_task(ledger: Ledger, task_id: str) -> None:
    ledger.record_task(
        task_id=task_id,
        task_class="simple_edit",
        risk_level="low",
        reversible=True,
        mode="auto",
        budget_mode="controlled",
        max_calls=8,
        policy_version="v1",
        system_mode="observe",
    )


class TestLedgerHardening(unittest.TestCase):
    def test_writable_ledger_sets_synchronous_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                mode = ledger._conn.execute("PRAGMA synchronous;").fetchone()[0]
                self.assertEqual(mode, 2)

    def test_record_call_validates_fields_and_coerces_none_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                _seed_task(ledger, "t1")
                # None notes coerces cleanly to empty string.
                self.assertTrue(
                    ledger.record_call("c_ok", "t1", "executor", "edit", "m1", "completed", notes=None)  # type: ignore[arg-type]
                )

                bad_cases = [
                    dict(task_id=""),
                    dict(role="not_a_role"),
                    dict(phase="   "),
                    dict(model_id=""),
                    dict(status="ok"),
                    dict(selection_probability=-0.1),
                    dict(selection_probability=1.1),
                    dict(selection_probability=True),
                    dict(selection_probability=float("nan")),
                    dict(input_tokens=-1),
                    dict(output_tokens=True),
                    dict(reasoning_tokens=1.5),
                    dict(cached_tokens=-5),
                    dict(latency_ms=-10),
                    dict(is_exploration=1),
                    dict(cost_is_estimated="yes"),
                    dict(protocol_valid=1),
                ]
                for idx, overrides in enumerate(bad_cases):
                    kwargs = dict(
                        call_id=f"c_bad_{idx}",
                        task_id="t1",
                        role="executor",
                        phase="edit",
                        model_id="m1",
                        status="completed",
                    )
                    kwargs.update(overrides)
                    with self.subTest(overrides=overrides):
                        with self.assertRaises(ValueError):
                            ledger.record_call(**kwargs)  # type: ignore[arg-type]

    def test_list_held_reservations_classifies_all_five_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for tid in ("t_unlinked", "t_missing", "t_term", "t_prog", "t_held"):
                    _seed_task(ledger, tid)

                ledger.reserve_budget("r_unlinked", "t_unlinked", "m1", 0.01)
                ledger.reserve_budget("r_missing", "t_missing", "m1", 0.01, call_id="c_missing")
                ledger.reserve_budget("r_term", "t_term", "m1", 0.01, call_id="c_term")
                ledger.record_call("c_term", "t_term", "executor", "edit", "m1", "completed")
                ledger.reserve_budget("r_prog", "t_prog", "m1", 0.01, call_id="c_prog")
                ledger.record_call("c_prog", "t_prog", "executor", "edit", "m1", "unknown")
                ledger.reserve_budget("r_held", "t_held", "m1", 0.01, call_id="c_held")
                ledger.record_call("c_held", "t_held", "executor", "edit", "m1", "failed", error_kind="network_timeout")
                ledger.resolve_reservation("r_held", "timeout")

                rows = {r["reservation_id"]: r for r in ledger.list_held_reservations()}
                self.assertEqual(rows["r_unlinked"]["reservation_class"], "orphaned_unlinked")
                self.assertIsNone(rows["r_unlinked"]["call_state"])
                self.assertEqual(rows["r_missing"]["reservation_class"], "orphaned_missing_call")
                self.assertIsNone(rows["r_missing"]["call_state"])
                self.assertEqual(rows["r_term"]["reservation_class"], "orphaned_terminal_call")
                self.assertEqual(rows["r_term"]["call_state"], "completed")
                self.assertEqual(rows["r_prog"]["reservation_class"], "in_progress_linked")
                self.assertEqual(rows["r_prog"]["call_state"], "unknown")
                self.assertEqual(rows["r_held"]["reservation_class"], "held_pending")
                self.assertEqual(rows["r_held"]["call_state"], "failed")

                state = inspect_recovery_state(ledger)
                self.assertEqual(state["orphaned_count"], 3)
                self.assertEqual(state["in_progress_count"], 2)
                actions = {a["reservation_id"]: a for a in state["reservation_actions"]}
                self.assertIsNotNone(actions["r_unlinked"]["suggested_command"])
                self.assertIsNone(actions["r_missing"]["suggested_command"])
                self.assertEqual(actions["r_missing"]["suggested_action"], "verify_upstream_then_release_or_settle")
                self.assertIsNone(actions["r_term"]["suggested_command"])
                self.assertEqual(actions["r_term"]["suggested_action"], "reconcile_with_terminal_call")


class TestCliHardening(unittest.TestCase):
    def test_route_compact_returns_concise_keys_and_preserves_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            init_code, _ = _run_cli(data_dir, "init")
            self.assertEqual(init_code, 0)
            task_json = json.dumps({
                "task_id": "t_compact",
                "task_class": "simple_edit",
                "summary": "Tiny edit",
                "risk_level": "low",
                "reversible": True,
                "mode": "auto",
            })
            code, payload = _run_cli(
                data_dir, "route", "--input", task_json, "--models", "p/model-a", "--compact"
            )
            self.assertEqual(code, 0)
            expected_keys = {
                "task_id",
                "execution_path",
                "execution_allowed",
                "deliberation_level",
                "roles",
                "selected_models",
                "excluded_models",
                "warnings",
                "reason",
                "requires_authorization",
                "budget_mode",
                "scheduler_mode",
            }
            self.assertTrue(expected_keys.issubset(payload.keys()))
            self.assertNotIn("phase_plan", payload)
            self.assertNotIn("decision_snapshot", payload)
            self.assertNotIn("voi_assessment", payload)

    def test_route_rejects_unknown_task_class_with_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _run_cli(data_dir, "init")
            task_json = json.dumps({
                "task_id": "t_bad_cls",
                "task_class": "architecture",
                "summary": "Legacy class name",
            })
            code, payload = _run_cli(data_dir, "route", "--input", task_json, "--models", "p/model-a")
            self.assertEqual(code, 2, msg=payload)
            self.assertEqual(payload.get("error"), "TaskInputError")
            self.assertIn("arch_decision", payload.get("message", ""))

    def test_validate_deliberation_validate_subtasks_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _run_cli(data_dir, "init")

            valid_payload = {
                "subtasks": [
                    {"id": "s1", "goal": "Audit routing", "scope": "routing.py"},
                    {"id": "s2", "goal": "Audit ledger", "scope": "ledger.py"},
                ]
            }
            code_ok, out_ok = _run_cli(
                data_dir, "validate-deliberation", "--mode", "validate-subtasks", "--input", json.dumps(valid_payload)
            )
            self.assertEqual(code_ok, 0, msg=out_ok)
            self.assertTrue(out_ok["valid"])
            self.assertEqual(out_ok["errors"], [])

            code_list_ok, out_list_ok = _run_cli(
                data_dir,
                "validate-deliberation",
                "--mode",
                "validate-subtasks",
                "--input",
                json.dumps(valid_payload["subtasks"]),
            )
            self.assertEqual(code_list_ok, 0, msg=out_list_ok)
            self.assertTrue(out_list_ok["valid"])

            bad_payload = {
                "subtasks": [
                    {"id": "dup", "goal": "One", "scope": "a.py"},
                    {"id": "dup", "goal": "", "scope": "b.py"},
                ]
            }
            code_bad, out_bad = _run_cli(
                data_dir, "validate-deliberation", "--mode", "validate-subtasks", "--input", json.dumps(bad_payload)
            )
            self.assertEqual(code_bad, 2, msg=out_bad)
            self.assertFalse(out_bad["valid"])
            self.assertGreaterEqual(len(out_bad["errors"]), 2)

    def test_shadow_accepts_active_alias_and_policy_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _run_cli(data_dir, "init")
            task_json = json.dumps({
                "task_id": "t_shadow_ref",
                "task_class": "simple_edit",
                "summary": "Check active alias",
                "risk_level": "low",
                "reversible": True,
                "mode": "auto",
            })

            code_active, out_active = _run_cli(
                data_dir, "shadow", "--candidate", "active", "--input", task_json, "--models", "p/model-a"
            )
            self.assertEqual(code_active, 0, msg=out_active)
            self.assertFalse(out_active["differs"])
            self.assertEqual(out_active["baseline_version"], out_active["candidate_version"])

            policy_file = data_dir / "policies" / "active.json"
            code_file, out_file = _run_cli(
                data_dir, "shadow", "--candidate", str(policy_file), "--input", task_json, "--models", "p/model-a"
            )
            self.assertEqual(code_file, 0, msg=out_file)
            self.assertFalse(out_file["differs"])

            code_bad, out_bad = _run_cli(
                data_dir, "shadow", "--candidate", "no-such-version", "--input", task_json, "--models", "p/model-a"
            )
            self.assertNotEqual(code_bad, 0)
            self.assertEqual(out_bad.get("error"), "PolicyError")

    def test_record_call_rejects_invalid_payloads_with_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _run_cli(data_dir, "init")
            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                _seed_task(ledger, "t_cli")

            bad_payloads = [
                [],
                {"task_id": "t_cli", "role": "executor", "phase": "edit"},  # missing model_id
                {
                    "task_id": "t_cli",
                    "role": "executor",
                    "phase": "edit",
                    "model_id": "m1",
                    "unexpected_key": 1,
                },
                {
                    "task_id": "t_cli",
                    "role": "executor",
                    "phase": "edit",
                    "model_id": "m1",
                    "status": "ok",
                },
                {
                    "task_id": "t_cli",
                    "role": "wizard",
                    "phase": "edit",
                    "model_id": "m1",
                },
                {
                    "task_id": "t_cli",
                    "role": "executor",
                    "phase": "edit",
                    "model_id": "m1",
                    "input_tokens": -3,
                },
                {
                    "task_id": "t_cli",
                    "role": "executor",
                    "phase": "edit",
                    "model_id": "m1",
                    "attempt": True,
                },
            ]
            for payload in bad_payloads:
                with self.subTest(payload=payload):
                    code, out = _run_cli(data_dir, "record", "call", "--input", json.dumps(payload))
                    self.assertEqual(code, 2, msg=out)
                    self.assertEqual(out.get("error"), "TaskInputError")

    def test_budget_resolve_enforces_optional_task_and_call_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _run_cli(data_dir, "init")
            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                _seed_task(ledger, "t_own")
                ledger.reserve_budget("r_own", "t_own", "m1", 0.01, call_id="c_own")

            code_bad_task, out_bad_task = _run_cli(
                data_dir,
                "budget", "resolve",
                "--reservation-id", "r_own",
                "--status", "rejected_before_send",
                "--task-id", "wrong_task",
            )
            self.assertNotEqual(code_bad_task, 0)
            self.assertEqual(out_bad_task.get("error"), "BudgetError")

            code_bad_call, out_bad_call = _run_cli(
                data_dir,
                "budget", "resolve",
                "--reservation-id", "r_own",
                "--status", "rejected_before_send",
                "--call-id", "wrong_call",
            )
            self.assertNotEqual(code_bad_call, 0)
            self.assertEqual(out_bad_call.get("error"), "BudgetError")

            code_ok, out_ok = _run_cli(
                data_dir,
                "budget", "resolve",
                "--reservation-id", "r_own",
                "--status", "rejected_before_send",
                "--task-id", "t_own",
                "--call-id", "c_own",
            )
            self.assertEqual(code_ok, 0, msg=out_ok)
            self.assertEqual(out_ok.get("action"), "release_full_reservation")


if __name__ == "__main__":
    unittest.main()
