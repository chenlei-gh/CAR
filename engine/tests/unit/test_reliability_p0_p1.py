from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cost_aware_router.budget import BudgetError
from cost_aware_router.cli import main as cli_main
from cost_aware_router.deliberation import (
    ProtocolError,
    evaluate_action_convergence,
    workflow_finalize,
    workflow_resolve,
    workflow_start,
    workflow_submit,
    workflow_verify,
)
from cost_aware_router.evolution import activate_policy, gate_policy_promotion, propose_policy_candidate
from cost_aware_router.experiments import ExperimentRunner, run_offline_replay
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import PolicyError, load_active_or_fallback, load_default_policy, save_policy_file
from cost_aware_router.routing import route_task
from cost_aware_router.statistics import paired_binary_comparison


def _run_cli(args: List[str]) -> tuple:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(args)
    raw = buf.getvalue().strip()
    return rc, (json.loads(raw) if raw else {})


def _make_phase1_proposal(pid: str, option: str = "Option A", first_step: str = "Read file") -> Dict[str, Any]:
    return {
        "participant_id": pid,
        "recommended_option": option,
        "evidence": [
            {
                "evidence_id": f"e_{pid}",
                "priority": "P1",
                "claim": "Verified observation",
                "source": "unit_test",
                "origin_id": f"orig_{pid}",
                "stance": "support",
                "verified": True,
            }
        ],
        "assumptions": ["Local repo state"],
        "biggest_risk": "Edge case regression",
        "falsification_condition": "Unit test fails",
        "minimal_first_step": first_step,
        "first_step_safe_and_reversible": True,
    }


class TestReliabilityP0P1(unittest.TestCase):
    def test_experiment_non_divisible_budget_atomic_and_no_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_indiv",
                    name="non-divisible 0.10 / 0.06",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.06},
                        {"case_id": "c2", "max_cost_usd": 0.06},
                    ],
                    groups=["A"],
                    budget_usd=0.10,
                )
                calls: List[str] = []

                def exec_ok(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    calls.append(f"{payload['case_id']}:{group}")
                    return {"success": True, "cost_usd": 0.06, "protocol_violation": False}

                res1 = runner.resume_run("exp_indiv", exec_ok)
                self.assertEqual(calls, ["c1:A"])
                self.assertEqual(res1["status"], "budget_exhausted")
                self.assertAlmostEqual(res1["spent_usd"], 0.06, places=6)
                self.assertEqual(len(ledger.list_experiment_items("exp_indiv", status="completed")), 1)
                self.assertEqual(len(ledger.list_experiment_items("exp_indiv", status="budget_blocked")), 1)

                res2 = runner.resume_run("exp_indiv", exec_ok)
                self.assertEqual(calls, ["c1:A"])
                self.assertEqual(res2["status"], "budget_exhausted")
                self.assertAlmostEqual(res2["spent_usd"], 0.06, places=6)
                self.assertEqual(res2["summary"]["groups"]["A"]["budget_blocked"], 1)

    def test_experiment_unknown_cost_upper_bound_and_missing_actual_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_unk",
                    name="unknown cost checks",
                    cases=[
                        {"case_id": "no_bound"},
                        {"case_id": "missing_actual", "max_cost_usd": 0.04},
                    ],
                    groups=["A"],
                    budget_usd=0.20,
                )
                called: List[str] = []

                def exec_missing_cost(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    called.append(payload["case_id"])
                    return {"success": True, "protocol_violation": False}

                res = runner.resume_run("exp_unk", exec_missing_cost)
                self.assertEqual(called, ["missing_actual"])
                self.assertEqual(len(ledger.list_experiment_items("exp_unk", status="cost_unknown")), 1)
                unrec = ledger.list_experiment_items("exp_unk", status="cost_unreconciled")
                self.assertEqual(len(unrec), 1)
                self.assertAlmostEqual(res["spent_usd"], 0.04, places=6)
                self.assertEqual(res["summary"]["groups"]["A"]["cost_unknown"], 1)
                self.assertEqual(res["summary"]["groups"]["A"]["cost_unreconciled"], 1)

    def test_experiment_actual_cost_overrun_flags_violation_and_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_over",
                    name="cost overrun",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.05},
                        {"case_id": "c2", "max_cost_usd": 0.05},
                    ],
                    groups=["A"],
                    budget_usd=0.50,
                )
                called: List[str] = []

                def exec_over(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    called.append(payload["case_id"])
                    return {"success": True, "cost_usd": 0.08, "protocol_violation": False}

                res = runner.resume_run("exp_over", exec_over)
                self.assertEqual(called, ["c1"])
                over_items = ledger.list_experiment_items("exp_over", status="cost_overrun")
                self.assertEqual(len(over_items), 1)
                self.assertTrue(over_items[0]["protocol_violation"])
                self.assertEqual(len(ledger.list_experiment_items("exp_over", status="pending")), 1)
                self.assertAlmostEqual(res["spent_usd"], 0.08, places=6)
                self.assertEqual(res["status"], "budget_violation")
                self.assertEqual(res["summary"]["groups"]["A"]["cost_overrun"], 1)

                # Re-running resume_run after a cost_overrun MUST stay halted and never run pending c2.
                res_again = runner.resume_run("exp_over", exec_over)
                self.assertEqual(called, ["c1"])
                self.assertEqual(res_again["status"], "budget_violation")
                self.assertEqual(len(ledger.list_experiment_items("exp_over", status="pending")), 1)
                self.assertAlmostEqual(res_again["spent_usd"], 0.08, places=6)

    def test_strict_mode_blocks_empty_and_insufficient_models(self) -> None:
        policy = load_default_policy()
        task_empty = TaskSpec(
            task_id="t_strict_empty",
            task_class="arch_decision",
            summary="Complex design",
            risk_level="high",
            reversible=False,
            mode="auto",
            material_uncertainty=True,
            budget_mode="strict",
            task_budget_usd=1.0,
        )
        dec_empty = route_task(task_empty, policy, available_models=[], ledger=None)
        self.assertFalse(dec_empty.execution_allowed)
        self.assertEqual(dec_empty.execution_path, "blocked")
        self.assertEqual(dec_empty.selected_models, [])

        # High-risk irreversible task requires multi-role deliberation; 1 model is insufficient in strict mode.
        dec_one = route_task(task_empty, policy, available_models=["anthropic/claude-sonnet-4-5"], ledger=None)
        self.assertFalse(dec_one.execution_allowed)
        self.assertEqual(dec_one.execution_path, "blocked")
        self.assertEqual(dec_one.selected_models, [])
        self.assertTrue(bool(dec_one.proposed_models))

    def test_non_inferiority_blocks_small_sample_cost_only_promotion(self) -> None:
        base = load_default_policy()
        cand = propose_policy_candidate(base, "v2_ni", {"default_max_retries_per_subtask": 2}, "test")
        base_ho = {
            "trusted_verification_only": True,
            "verification_types_included": ["deterministic"],
            "verified_tasks": 20,
            "task_success_rate": 0.80,
            "negative_flip_rate": 0.05,
            "protocol_violation_rate": 0.0,
            "cost_per_successful_task_usd": 0.20,
        }
        cand_ho = dict(base_ho, cost_per_successful_task_usd=0.14)
        ok, reasons = gate_policy_promotion(base, cand, base_ho, cand_ho, min_heldout_samples=10)
        self.assertFalse(ok)
        self.assertTrue(any("non-inferiority" in r for r in reasons))

    def test_activation_cooldown_survives_over_500_audit_events_and_rejects_bad_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active_path = root / "active.json"
            snaps = root / "snaps"
            base = load_default_policy()
            save_policy_file(base, active_path)

            with Ledger(root / "ledger.sqlite3") as ledger:
                ledger.save_policy_version(base["version"], None, "active", base, "base")
                cand2 = propose_policy_candidate(base, "v2_cd", {"default_max_retries_per_subtask": 2}, "v2", ledger=ledger)
                cand3 = propose_policy_candidate(base, "v3_cd", {"default_max_retries_per_subtask": 1}, "v3", ledger=ledger)
                base_ho = {
                    "trusted_verification_only": True,
                    "verification_types_included": ["deterministic"],
                    "verified_tasks": 40,
                    "task_success_rate": 0.80,
                    "negative_flip_rate": 0.05,
                    "protocol_violation_rate": 0.0,
                    "cost_per_successful_task_usd": 0.20,
                }
                cand_ho = dict(base_ho, task_success_rate=1.0, cost_per_successful_task_usd=0.14)
                ok2, r2 = gate_policy_promotion(base, cand2, base_ho, cand_ho, min_heldout_samples=10, ledger=ledger)
                self.assertTrue(ok2, r2)
                ok3, r3 = gate_policy_promotion(cand2, cand3, base_ho, cand_ho, min_heldout_samples=10, ledger=ledger)
                self.assertTrue(ok3, r3)

                activate_policy(ledger, "v2_cd", active_path, snaps, cooldown_hours=24.0)
                for i in range(520):
                    ledger.log_audit("heartbeat", "info", f"tick {i}")

                with self.assertRaises(PolicyError):
                    activate_policy(ledger, "v3_cd", active_path, snaps, cooldown_hours=24.0)

                # Corrupt latest policy_activated timestamp must raise PolicyError (not silently allow).
                ledger.log_audit("policy_activated", "info", "v2_cd", payload={"version": "v2_cd"})
                ledger._conn.execute(
                    "UPDATE audit_events SET created_at = ? WHERE event_type = 'policy_activated' AND id = (SELECT MAX(id) FROM audit_events WHERE event_type = 'policy_activated')",
                    ("not-a-timestamp",),
                )
                ledger._conn.commit()
                with self.assertRaises(PolicyError):
                    activate_policy(ledger, "v3_cd", active_path, snaps, cooldown_hours=24.0)

                # Missing/empty timestamp must also raise PolicyError.
                ledger._conn.execute(
                    "UPDATE audit_events SET created_at = ? WHERE event_type = 'policy_activated' AND id = (SELECT MAX(id) FROM audit_events WHERE event_type = 'policy_activated')",
                    ("",),
                )
                ledger._conn.commit()
                with self.assertRaises(PolicyError):
                    activate_policy(ledger, "v3_cd", active_path, snaps, cooldown_hours=24.0)

    def test_historical_snapshot_replay_not_biased_by_future_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            task_payload = {
                "task_id": "t_snap_1",
                "task_class": "standard_bugfix",
                "summary": "Snapshot replay task",
                "risk_level": "medium",
                "reversible": True,
                "mode": "auto",
                "budget_mode": "controlled",
                "task_budget_usd": 1.0,
            }
            rc, route_out = _run_cli([
                "--data-dir", str(data_dir),
                "route",
                "--input", json.dumps(task_payload),
                "--models", "p/cheap,p/strong",
                "--record",
            ])
            self.assertEqual(rc, 0)
            self.assertIn("decision_snapshot", route_out)

            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                # Insert legacy row without decision_snapshot.
                ledger.record_task(
                    task_id="t_legacy_1",
                    task_class="standard_bugfix",
                    risk_level="low",
                    reversible=True,
                    mode="auto",
                    budget_mode="controlled",
                    max_calls=4,
                    policy_version="v1",
                    system_mode="observe",
                    candidate_models=["p/cheap"],
                )
                # Mutate future capability profile strongly in favor of p/strong.
                for i in range(25):
                    tid = f"hist_fail_{i}"
                    ledger.record_task(
                        task_id=tid,
                        task_class="standard_bugfix",
                        risk_level="medium",
                        reversible=True,
                        mode="auto",
                        budget_mode="controlled",
                        max_calls=4,
                        policy_version="v1",
                        system_mode="observe",
                    )
                    ledger.record_call(
                        call_id=f"c_{tid}",
                        idempotency_key=f"ik_{tid}",
                        task_id=tid,
                        role="executor",
                        phase="exec",
                        model_id="p/cheap",
                        status="completed",
                        cost_usd=0.02,
                    )
                    ledger.record_outcome(tid, status="fail", verification_type="deterministic")

                base_pol = load_default_policy()
                cand_pol = dict(base_pol, system_mode="assist")
                hist_rep = run_offline_replay(
                    ledger, base_pol, cand_pol, replay_mode="historical_replay"
                )
                self.assertEqual(hist_rep["replay_mode"], "historical_replay")
                self.assertGreaterEqual(hist_rep["legacy_partial_count"], 1)
                snap_diff = [d for d in hist_rep["sample_diffs"] if d["task_id"] == "t_snap_1"]
                if snap_diff:
                    self.assertNotEqual(snap_diff[0].get("replay_fidelity"), "legacy_partial")

                legacy_diff = [d for d in hist_rep["sample_diffs"] if d["task_id"] == "t_legacy_1"]
                if legacy_diff:
                    self.assertEqual(legacy_diff[0].get("replay_fidelity"), "legacy_partial")

                curr_rep = run_offline_replay(
                    ledger, base_pol, cand_pol, replay_mode="current_policy_replay"
                )
                self.assertEqual(curr_rep["replay_mode"], "current_policy_replay")

    def test_workflow_cli_idempotent_start_illegal_jump_and_full_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            task = {
                "task_id": "wf_1",
                "task_class": "arch_decision",
                "summary": "Evaluate storage design",
                "risk_level": "high",
                "reversible": False,
                "material_uncertainty": True,
            }
            rc1, s1 = _run_cli(["--data-dir", str(data_dir), "workflow", "start", "--input", json.dumps(task)])
            self.assertEqual(rc1, 0)
            self.assertTrue(s1["created"])
            self.assertEqual(s1["enforcement_scope"], "cli_protocol_state_only")

            # Illegal jump directly from INIT to finalize must exit with code 2.
            rc_jump, out_jump = _run_cli([
                "--data-dir", str(data_dir), "workflow", "finalize", "--task-id", "wf_1", "--summary", "skip"
            ])
            self.assertEqual(rc_jump, 2)
            self.assertEqual(out_jump["error"], "ProtocolError")

            # Valid phase1 submission.
            p1_payload = {
                "proposals": [
                    _make_phase1_proposal("A", "SQLite WAL", "Add BEGIN IMMEDIATE"),
                    _make_phase1_proposal("B", "SQLite WAL", "Add BEGIN IMMEDIATE"),
                ]
            }
            rc_p1, out_p1 = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "submit",
                "--task-id", "wf_1",
                "--stage", "phase1",
                "--input", json.dumps(p1_payload),
            ])
            self.assertEqual(rc_p1, 0)
            self.assertEqual(out_p1["to_state"], "PHASE1_BLIND_PARALLEL")

            # Idempotent start MUST NOT reset state back to INIT.
            rc2, s2 = _run_cli(["--data-dir", str(data_dir), "workflow", "start", "--input", json.dumps(task)])
            self.assertEqual(rc2, 0)
            self.assertFalse(s2["created"])
            self.assertTrue(s2["idempotent"])
            self.assertEqual(s2["state"], "PHASE1_BLIND_PARALLEL")

            # Non-dict JSON payload must fail with ProtocolError (exit code 2), not silently default to {}.
            rc_bad_payload, out_bad_payload = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "submit", "--task-id", "wf_1", "--stage", "phase2", "--input", "[]"
            ])
            self.assertEqual(rc_bad_payload, 2)
            self.assertEqual(out_bad_payload["error"], "ProtocolError")

            # phase2 -> verify -> finalize -> resume
            rc_p2, out_p2 = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "submit", "--task-id", "wf_1", "--stage", "phase2", "--input", "{}"
            ])
            self.assertEqual(rc_p2, 0)
            self.assertEqual(out_p2["to_state"], "PHASE2_DIFF_AND_DEDUP")

            # Finalize before verify on non-D0 must be blocked with code 2.
            rc_unver, _ = _run_cli([
                "--data-dir", str(data_dir), "workflow", "finalize", "--task-id", "wf_1", "--summary", "done"
            ])
            self.assertEqual(rc_unver, 2)

            rc_ver, _ = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "verify",
                "--task-id", "wf_1",
                "--status", "pass",
                "--verification-type", "deterministic",
                "--summary", "tests passed",
            ])
            self.assertEqual(rc_ver, 0)

            rc_fin, out_fin = _run_cli([
                "--data-dir", str(data_dir), "workflow", "finalize", "--task-id", "wf_1", "--summary", "done"
            ])
            self.assertEqual(rc_fin, 0)
            self.assertEqual(out_fin["to_state"], "SYNTHESIS")

            rc_res, out_res = _run_cli([
                "--data-dir", str(data_dir), "workflow", "resume", "--task-id", "wf_1"
            ])
            self.assertEqual(rc_res, 0)
            self.assertEqual(out_res["state"], "SYNTHESIS")

    def test_offline_experiment_resume_cli_keeps_missing_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            cases = [
                {"case_id": "k1", "max_cost_usd": 0.05},
                {"case_id": "k2", "max_cost_usd": 0.05},
            ]
            rc_c, _ = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "create",
                "--run-id", "exp_cli_off",
                "--name", "offline resume",
                "--groups", "A",
                "--budget-usd", "0.20",
                "--cases", json.dumps(cases),
            ])
            self.assertEqual(rc_c, 0)

            partial_results = [
                {"case_id": "k1", "experiment_group": "A", "result": {"success": True, "cost_usd": 0.03}}
            ]
            rc_r1, out_r1 = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "resume",
                "--run-id", "exp_cli_off",
                "--results", json.dumps(partial_results),
            ])
            self.assertEqual(rc_r1, 0)
            self.assertAlmostEqual(out_r1["spent_usd"], 0.03, places=6)

            rc_st, out_st = _run_cli([
                "--data-dir", str(data_dir), "experiment", "status", "--run-id", "exp_cli_off"
            ])
            self.assertEqual(rc_st, 0)
            by_case = {it["case_id"]: it for it in out_st["items"]}
            self.assertEqual(by_case["k1"]["status"], "completed")
            self.assertEqual(by_case["k2"]["status"], "pending")
            self.assertEqual(by_case["k2"]["attempts"], 0)

            rest_results = {
                "k2:A": {"success": False, "cost_usd": 0.04}
            }
            rc_r2, out_r2 = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "resume",
                "--run-id", "exp_cli_off",
                "--results", json.dumps(rest_results),
            ])
            self.assertEqual(rc_r2, 0)
            self.assertEqual(out_r2["status"], "completed")
            self.assertAlmostEqual(out_r2["spent_usd"], 0.07, places=6)

    def test_workflow_phase1_lock_hash_persisted_and_phase2_rejects_empty_proposals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            task = {
                "task_id": "wf_lock_1",
                "task_class": "arch_decision",
                "summary": "Lock hash check",
                "risk_level": "high",
                "reversible": False,
                "material_uncertainty": True,
            }
            rc_s, _ = _run_cli(["--data-dir", str(data_dir), "workflow", "start", "--input", json.dumps(task)])
            self.assertEqual(rc_s, 0)

            p1_payload = {
                "proposals": [
                    _make_phase1_proposal("A", "Option A", "Step 1"),
                    _make_phase1_proposal("B", "Option A", "Step 1"),
                ]
            }
            rc_p1, out_p1 = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "submit",
                "--task-id", "wf_lock_1",
                "--stage", "phase1",
                "--input", json.dumps(p1_payload),
            ])
            self.assertEqual(rc_p1, 0)
            bundle_sha = out_p1["workflow"]["initial_lock"]["bundle_sha256"]
            self.assertTrue(bundle_sha)
            self.assertEqual(out_p1["workflow"]["submissions"]["phase1"]["lock_hash"], bundle_sha)
            self.assertEqual(out_p1["validation"]["lock_hash"], bundle_sha)

            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                rows = ledger._conn.execute(
                    "SELECT evidence_ref FROM deliberation_transitions WHERE task_id = ? AND to_state = ?",
                    ("wf_lock_1", "PHASE1_BLIND_PARALLEL"),
                ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0], bundle_sha)

            # Explicit empty proposals list must NOT bypass lock verification.
            rc_empty, out_empty = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "submit",
                "--task-id", "wf_lock_1",
                "--stage", "phase2",
                "--input", json.dumps({"proposals": []}),
            ])
            self.assertEqual(rc_empty, 2)
            self.assertEqual(out_empty["error"], "ProtocolError")

    def test_workflow_finalize_blocks_fail_and_unverified_verification_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            task = {
                "task_id": "wf_ver_gate",
                "task_class": "arch_decision",
                "summary": "Verify gate check",
                "risk_level": "high",
                "reversible": False,
                "material_uncertainty": True,
            }
            _run_cli(["--data-dir", str(data_dir), "workflow", "start", "--input", json.dumps(task)])
            _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "submit", "--task-id", "wf_ver_gate", "--stage", "phase1",
                "--input", json.dumps({"proposals": [_make_phase1_proposal("A"), _make_phase1_proposal("B")]}),
            ])
            _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "submit", "--task-id", "wf_ver_gate", "--stage", "phase2", "--input", "{}",
            ])

            for bad_status in ("fail", "unverified"):
                rc_v, _ = _run_cli([
                    "--data-dir", str(data_dir),
                    "workflow", "verify", "--task-id", "wf_ver_gate",
                    "--status", bad_status, "--verification-type", "deterministic",
                ])
                self.assertEqual(rc_v, 0)
                rc_f, out_f = _run_cli([
                    "--data-dir", str(data_dir),
                    "workflow", "finalize", "--task-id", "wf_ver_gate", "--summary", "should block",
                ])
                self.assertEqual(rc_f, 2)
                self.assertEqual(out_f["error"], "ProtocolError")

            # 'partial' is allowed to finalize with preserved caveats.
            rc_vp, _ = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "verify", "--task-id", "wf_ver_gate",
                "--status", "partial", "--verification-type", "manual",
            ])
            self.assertEqual(rc_vp, 0)
            rc_fp, out_fp = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "finalize", "--task-id", "wf_ver_gate", "--summary", "partial ok",
            ])
            self.assertEqual(rc_fp, 0)
            self.assertEqual(out_fp["to_state"], "SYNTHESIS")

    def test_workflow_transition_and_checkpoint_commit_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                task = TaskSpec(
                    task_id="wf_atomic_1",
                    task_class="arch_decision",
                    summary="Atomic workflow commit",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                s = workflow_start(ledger, task)
                self.assertEqual(s["workflow"]["revision"], 1)

                orig_save = ledger.save_checkpoint

                def boom_save(*args: Any, **kwargs: Any) -> None:
                    raise RuntimeError("simulated checkpoint write failure")

                ledger.save_checkpoint = boom_save  # type: ignore[method-assign]
                try:
                    with self.assertRaises(RuntimeError):
                        workflow_submit(
                            ledger,
                            "wf_atomic_1",
                            "phase1",
                            {"proposals": [_make_phase1_proposal("A"), _make_phase1_proposal("B")]},
                        )
                finally:
                    ledger.save_checkpoint = orig_save  # type: ignore[method-assign]

                # Both checkpoint and deliberation_transitions MUST remain unmutated.
                cp = ledger.get_checkpoint("workflow:wf_atomic_1")
                self.assertIsNotNone(cp)
                self.assertEqual(cp["payload"]["state"], "INIT")
                self.assertEqual(cp["payload"]["revision"], 1)
                tx_rows = ledger._conn.execute(
                    "SELECT COUNT(*) FROM deliberation_transitions WHERE task_id = ?",
                    ("wf_atomic_1",),
                ).fetchone()
                self.assertEqual(tx_rows[0], 0)

                # Normal submit -> phase2 -> verify -> finalize increments revision cleanly.
                sub1 = workflow_submit(
                    ledger,
                    "wf_atomic_1",
                    "phase1",
                    {"proposals": [_make_phase1_proposal("A"), _make_phase1_proposal("B")]},
                )
                self.assertEqual(sub1["workflow"]["revision"], 2)
                workflow_submit(ledger, "wf_atomic_1", "phase2", {})
                workflow_verify(ledger, "wf_atomic_1", "fail")
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_atomic_1", "blocked")

                # Inject failure on finalize as well.
                workflow_verify(ledger, "wf_atomic_1", "pass")
                ledger.save_checkpoint = boom_save  # type: ignore[method-assign]
                try:
                    with self.assertRaises(RuntimeError):
                        workflow_finalize(ledger, "wf_atomic_1", "should rollback")
                finally:
                    ledger.save_checkpoint = orig_save  # type: ignore[method-assign]
                syn_rows = ledger._conn.execute(
                    "SELECT COUNT(*) FROM deliberation_transitions WHERE task_id = ? AND to_state = ?",
                    ("wf_atomic_1", "SYNTHESIS"),
                ).fetchone()
                self.assertEqual(syn_rows[0], 0)
                self.assertEqual(ledger.get_checkpoint("workflow:wf_atomic_1")["payload"]["state"], "PHASE2_DIFF_AND_DEDUP")

    def test_experiment_unknown_exception_retains_reservation_until_reconciled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_exc_hold",
                    name="unknown exception retains reserve",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.05},
                        {"case_id": "c2", "max_cost_usd": 0.05},
                    ],
                    groups=["A"],
                    budget_usd=0.20,
                )
                calls: List[str] = []

                def exec_ambiguous(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    calls.append(payload["case_id"])
                    if payload["case_id"] == "c1":
                        raise RuntimeError("timeout after sending request")
                    return {"success": True, "cost_usd": 0.03, "protocol_violation": False}

                res1 = runner.resume_run("exp_exc_hold", exec_ambiguous, max_retries=2)
                self.assertEqual(calls, ["c1", "c2"])
                self.assertEqual(res1["status"], "needs_reconciliation")
                # c1 retains $0.05 reservation + c2 settles to $0.03 = $0.08.
                self.assertAlmostEqual(res1["spent_usd"], 0.08, places=6)
                self.assertEqual(len(ledger.list_experiment_items("exp_exc_hold", status="cost_unreconciled")), 1)
                self.assertEqual(len(ledger.list_experiment_items("exp_exc_hold", status="completed")), 1)
                self.assertEqual(res1["summary"]["groups"]["A"]["cost_unreconciled"], 1)

                # Subsequent resume_run must NOT re-run c1 or refund its reservation.
                res2 = runner.resume_run("exp_exc_hold", exec_ambiguous, max_retries=2)
                self.assertEqual(calls, ["c1", "c2"])
                self.assertEqual(res2["status"], "needs_reconciliation")
                self.assertAlmostEqual(res2["spent_usd"], 0.08, places=6)

    def test_experiment_atomic_claim_prevents_double_run_and_flags_crashed_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite3"
            with Ledger(db_path) as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_claim_race",
                    name="atomic claim race",
                    cases=[{"case_id": "c1", "max_cost_usd": 0.05}],
                    groups=["A"],
                    budget_usd=0.50,
                )

            outcomes: List[str] = []
            lock = threading.Lock()
            barrier = threading.Barrier(2)

            def racer() -> None:
                with Ledger(db_path) as l_conn:
                    barrier.wait()
                    out, _, _, _ = l_conn.try_claim_experiment_item(
                        run_id="exp_claim_race",
                        case_id="c1",
                        experiment_group="A",
                        reserve_usd=0.05,
                    )
                    with lock:
                        outcomes.append(out)

            t1 = threading.Thread(target=racer)
            t2 = threading.Thread(target=racer)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(sorted(outcomes), ["claimed", "skip"])

            with Ledger(db_path) as ledger:
                run = ledger.get_experiment_run("exp_claim_race")
                self.assertAlmostEqual(float(run["spent_usd"]), 0.05, places=6)
                items = ledger.list_experiment_items("exp_claim_race")
                self.assertEqual(items[0]["status"], "running")
                self.assertEqual(items[0]["attempts"], 1)

                # Resuming after a crash while status='running' must NOT re-execute or double-charge.
                called: List[str] = []

                def exec_never(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    called.append(payload["case_id"])
                    return {"success": True, "cost_usd": 0.05}

                res = ExperimentRunner(ledger).resume_run("exp_claim_race", exec_never)
                self.assertEqual(called, [])
                self.assertEqual(res["status"], "needs_reconciliation")
                self.assertAlmostEqual(res["spent_usd"], 0.05, places=6)
                self.assertEqual(res["summary"]["groups"]["A"]["running"], 1)

    def test_workflow_phase2_non_converged_blocks_direct_finalize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                task = TaskSpec(
                    task_id="wf_div_1",
                    task_class="arch_decision",
                    summary="Divergent proposals",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task)
                workflow_submit(
                    ledger,
                    "wf_div_1",
                    "phase1",
                    {
                        "proposals": [
                            _make_phase1_proposal("A", option="SQLite", first_step="Create local db"),
                            _make_phase1_proposal("B", option="PostgreSQL", first_step="Deploy pg cluster"),
                        ]
                    },
                )
                p2 = workflow_submit(ledger, "wf_div_1", "phase2", {})
                self.assertFalse(p2["validation"]["action_convergence"]["action_converged"])

                workflow_verify(ledger, "wf_div_1", "pass", verification_type="deterministic")
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_div_1", "premature finalize")

                # Empty / unstructured tool_verify payload must be rejected after non-converged phase2.
                with self.assertRaises(ProtocolError):
                    workflow_submit(ledger, "wf_div_1", "tool_verify", {"check": "bench"})

                # Unresolved tool_verify must still block direct finalize.
                workflow_submit(
                    ledger,
                    "wf_div_1",
                    "tool_verify",
                    {
                        "verification_method": "benchmark",
                        "evidence_ref": "bench/run_1.json",
                        "result": "unresolved",
                    },
                )
                workflow_verify(ledger, "wf_div_1", "pass", verification_type="deterministic")
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_div_1", "unresolved cannot finalize")

                # Resolving via tool_verify with selected_action and re-verifying allows finalize.
                task2 = TaskSpec(
                    task_id="wf_div_2",
                    task_class="arch_decision",
                    summary="Divergent proposals resolved",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task2)
                workflow_submit(
                    ledger,
                    "wf_div_2",
                    "phase1",
                    {
                        "proposals": [
                            _make_phase1_proposal("A", option="SQLite", first_step="Create local db"),
                            _make_phase1_proposal("B", option="PostgreSQL", first_step="Deploy pg cluster"),
                        ]
                    },
                )
                workflow_submit(ledger, "wf_div_2", "phase2", {})
                workflow_verify(ledger, "wf_div_2", "pass", verification_type="deterministic")
                tv = workflow_submit(
                    ledger,
                    "wf_div_2",
                    "tool_verify",
                    {
                        "verification_method": "benchmark",
                        "evidence_ref": "bench/run_2.json",
                        "result": "resolved",
                        "selected_action": "Create local db",
                    },
                )
                self.assertTrue(tv["validation"].get("previous_verification_invalidated"))
                workflow_verify(ledger, "wf_div_2", "pass", verification_type="deterministic")
                fin = workflow_finalize(ledger, "wf_div_2", "resolved after tool verify")
                self.assertEqual(fin["to_state"], "SYNTHESIS")

    def test_workflow_verification_invalidated_on_decision_change_and_terminal_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                task = TaskSpec(
                    task_id="wf_ver_bind",
                    task_class="arch_decision",
                    summary="Verification revision binding",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task)
                workflow_submit(
                    ledger,
                    "wf_ver_bind",
                    "phase1",
                    {"proposals": [_make_phase1_proposal("A"), _make_phase1_proposal("B")]},
                )
                workflow_submit(ledger, "wf_ver_bind", "phase2", {})
                v_old = workflow_verify(ledger, "wf_ver_bind", "pass", verification_type="deterministic")
                old_ver_record = dict(v_old["verification"])
                self.assertTrue(old_ver_record.get("decision_hash"))
                self.assertIsInstance(old_ver_record.get("verified_decision_revision"), int)

                # Decision change via tool_verify invalidates previous verification.
                sub_tv = workflow_submit(ledger, "wf_ver_bind", "tool_verify", {"evidence": "new benchmark"})
                self.assertIsNone(sub_tv["workflow"]["verification"])
                self.assertTrue(sub_tv["validation"].get("previous_verification_invalidated"))
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_ver_bind", "should fail without fresh verify")

                # Re-inserting stale verification record with old decision_hash must still fail finalize.
                cp = ledger.get_checkpoint("workflow:wf_ver_bind")
                tampered_doc = dict(cp["payload"])
                tampered_doc["verification"] = old_ver_record
                ledger.save_checkpoint("workflow:wf_ver_bind", "wf_ver_bind", tampered_doc["state"], tampered_doc)
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_ver_bind", "stale verify rejected")

                workflow_verify(ledger, "wf_ver_bind", "pass", verification_type="deterministic")
                workflow_finalize(ledger, "wf_ver_bind", "fresh verify accepted")

                # Terminal state must reject further verification mutations.
                with self.assertRaises(ProtocolError):
                    workflow_verify(ledger, "wf_ver_bind", "fail", verification_type="deterministic")

    def test_activate_policy_fails_closed_on_corrupt_active_file_and_rolls_back_on_write_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active_path = root / "active.json"
            snaps = root / "snaps"
            base = load_default_policy()
            save_policy_file(base, active_path)
            orig_active_text = active_path.read_text(encoding="utf-8")

            with Ledger(root / "ledger.sqlite3") as ledger:
                ledger.save_policy_version(base["version"], None, "active", base, "base")
                cand = propose_policy_candidate(base, "v2_atom", {"default_max_retries_per_subtask": 2}, "v2", ledger=ledger)
                base_ho = {
                    "trusted_verification_only": True,
                    "verification_types_included": ["deterministic"],
                    "verified_tasks": 40,
                    "task_success_rate": 0.80,
                    "negative_flip_rate": 0.05,
                    "protocol_violation_rate": 0.0,
                    "cost_per_successful_task_usd": 0.20,
                }
                cand_ho = dict(base_ho, task_success_rate=1.0, cost_per_successful_task_usd=0.14)
                ok, reasons = gate_policy_promotion(base, cand, base_ho, cand_ho, min_heldout_samples=10, ledger=ledger)
                self.assertTrue(ok, reasons)

                # 1. Corrupt active.json must fail closed (PolicyError), NOT silently overwrite.
                active_path.write_text("{corrupt json", encoding="utf-8")
                with self.assertRaises(PolicyError):
                    activate_policy(ledger, "v2_atom", active_path, snaps, cooldown_hours=0.0)
                self.assertEqual(ledger.get_policy_version("v2_atom")["status"], "validated")

                # 2. Failure while writing active.json must roll back SQLite version, audit event, and snapshot.
                active_path.write_text(orig_active_text, encoding="utf-8")
                from cost_aware_router import evolution as evo_mod

                real_save = evo_mod.save_policy_file

                def fail_on_active(policy: Dict[str, Any], path: Path) -> None:
                    if path == active_path:
                        raise OSError("disk full writing active.json")
                    real_save(policy, path)

                with mock.patch.object(evo_mod, "save_policy_file", side_effect=fail_on_active):
                    with self.assertRaises(OSError):
                        activate_policy(ledger, "v2_atom", active_path, snaps, cooldown_hours=0.0)

                self.assertEqual(ledger.get_policy_version("v2_atom")["status"], "validated")
                self.assertIsNone(ledger.latest_audit_event("policy_activated"))
                self.assertEqual(active_path.read_text(encoding="utf-8"), orig_active_text)
                self.assertFalse((snaps / "policy_v2_atom.json").exists())

    def test_experiment_settle_atomic_and_cli_reconcile_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            rc, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc, 0)

            db_path = data_dir / "ledger.sqlite3"
            with Ledger(db_path) as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_rec",
                    name="reconcile outcomes",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.05},
                        {"case_id": "c2", "max_cost_usd": 0.05},
                        {"case_id": "c3", "max_cost_usd": 0.05},
                        {"case_id": "c4", "max_cost_usd": 0.05},
                    ],
                    groups=["A"],
                    budget_usd=0.20,
                )
                for cid in ("c1", "c2", "c3", "c4"):
                    action, attempts, _, _ = ledger.try_claim_experiment_item("exp_rec", cid, "A", 0.05)
                    self.assertEqual(action, "claimed")
                    self.assertEqual(attempts, 1)

                # Wrong expected_attempts must be rejected without mutating spent_usd.
                with self.assertRaises(RuntimeError):
                    ledger.settle_experiment_item(
                        run_id="exp_rec",
                        case_id="c1",
                        experiment_group="A",
                        expected_attempts=99,
                        reserved_usd=0.05,
                        new_status="completed",
                        actual_cost_usd=0.03,
                        success=True,
                    )
                self.assertAlmostEqual(ledger.get_experiment_run("exp_rec")["spent_usd"], 0.20, places=6)

                # Settling a non-running item must be rejected.
                ledger.settle_experiment_item(
                    run_id="exp_rec",
                    case_id="c1",
                    experiment_group="A",
                    expected_attempts=1,
                    reserved_usd=0.05,
                    new_status="completed",
                    actual_cost_usd=0.03,
                    success=True,
                )
                with self.assertRaises(RuntimeError):
                    ledger.settle_experiment_item(
                        run_id="exp_rec",
                        case_id="c1",
                        experiment_group="A",
                        expected_attempts=1,
                        reserved_usd=0.05,
                        new_status="completed",
                        actual_cost_usd=0.02,
                        success=True,
                    )

                # resume_run must surface needs_reconciliation=True even when budget is exhausted.
                res_flags = runner.resume_run("exp_rec", lambda _p, _g: {"success": True, "cost_usd": 0.01})
                self.assertTrue(res_flags["needs_reconciliation"])

            # CLI reconcile: still_unknown keeps reservation.
            rc, out_unk = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "reconcile",
                "--run-id", "exp_rec", "--case-id", "c2", "--group", "A",
                "--outcome", "still_unknown",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(out_unk["new_status"], "cost_unreconciled")
            self.assertAlmostEqual(out_unk["spent_usd"], 0.18, places=6)

            # CLI reconcile: not_started releases reservation and returns item to pending.
            rc, out_ns = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "reconcile",
                "--run-id", "exp_rec", "--case-id", "c3", "--group", "A",
                "--outcome", "not_started",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(out_ns["new_status"], "pending")
            self.assertAlmostEqual(out_ns["spent_usd"], 0.13, places=6)

            # CLI reconcile: completed with actual > reserved marks cost_overrun.
            rc, out_ov = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "reconcile",
                "--run-id", "exp_rec", "--case-id", "c4", "--group", "A",
                "--outcome", "completed",
                "--actual-cost-usd", "0.08",
                "--success", "true",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(out_ov["new_status"], "cost_overrun")
            self.assertAlmostEqual(out_ov["spent_usd"], 0.16, places=6)

            # CLI reconcile: completed on still_unknown settles delta cleanly.
            rc, out_done = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "reconcile",
                "--run-id", "exp_rec", "--case-id", "c2", "--group", "A",
                "--outcome", "completed",
                "--actual-cost-usd", "0.02",
                "--success", "false",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(out_done["new_status"], "completed")
            self.assertAlmostEqual(out_done["spent_usd"], 0.13, places=6)

    def test_action_convergence_separates_strategic_and_first_step_safety(self) -> None:
        # Same strategy, different first steps -> strategic_converged=True, action_converged=False.
        p1 = _make_phase1_proposal("A", option="Use SQLite", first_step="Create schema v1")
        p2 = _make_phase1_proposal("B", option="Use SQLite", first_step="Drop legacy tables")
        ev_diff_step = evaluate_action_convergence([p1, p2])
        self.assertTrue(ev_diff_step.strategic_converged)
        self.assertFalse(ev_diff_step.action_converged)
        self.assertEqual(ev_diff_step.verdict, "needs_verification")

        # Same strategy and same first step, but safety flag false -> action_converged=False.
        p3 = _make_phase1_proposal("A", option="Use SQLite", first_step="Migrate DB")
        p4 = _make_phase1_proposal("B", option="Use SQLite", first_step="Migrate DB")
        p4["first_step_safe_and_reversible"] = False
        ev_unsafe = evaluate_action_convergence([p3, p4])
        self.assertTrue(ev_unsafe.strategic_converged)
        self.assertFalse(ev_unsafe.action_converged)
        self.assertEqual(ev_unsafe.verdict, "needs_verification")

        # Same strategy, same first step, both safe and reversible -> action_converged=True.
        p5 = _make_phase1_proposal("A", option="Use SQLite", first_step="Read schema")
        p6 = _make_phase1_proposal("B", option="Use SQLite", first_step="Read schema")
        ev_ok = evaluate_action_convergence([p5, p6])
        self.assertTrue(ev_ok.strategic_converged)
        self.assertTrue(ev_ok.action_converged)
        self.assertEqual(ev_ok.verdict, "accepted")

    def test_experiment_summary_cost_accounting_and_paired_mcnemar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                cases = [{"case_id": f"c{i}", "max_cost_usd": 0.05} for i in range(1, 5)]
                runner.create_run("exp_stat", "stat accounting", cases=cases, groups=["A", "B"], budget_usd=1.0)

                def _exec(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    cid = payload["case_id"]
                    if group == "A":
                        if cid == "c3":
                            return {"success": True, "cost_usd": None}  # unreconciled (retains 0.05)
                        if cid == "c4":
                            return {"success": True, "cost_usd": 0.07}  # overrun (violates)
                        return {"success": False, "cost_usd": 0.02}
                    return {"success": True, "cost_usd": 0.03}

                runner.resume_run("exp_stat", _exec)
                summary = runner.summarize_run("exp_stat")
                g_a = summary["groups"]["A"]
                self.assertEqual(g_a["completed"], 2)
                self.assertEqual(g_a["cost_unreconciled"], 1)
                self.assertEqual(g_a["cost_overrun"], 1)
                self.assertEqual(g_a["protocol_violations_all"], 1)
                self.assertAlmostEqual(g_a["all_known_actual_cost_usd"], 0.11, places=6)
                self.assertAlmostEqual(g_a["overrun_cost_usd"], 0.07, places=6)
                self.assertAlmostEqual(g_a["reserved_unreconciled_usd"], 0.05, places=6)
                self.assertIsNone(g_a["cost_per_completed_success_usd"])

                g_b = summary["groups"]["B"]
                self.assertAlmostEqual(g_b["cost_per_completed_success_usd"], 0.03, places=6)
                self.assertIn("paired_comparisons", summary)

        # Direct paired McNemar verification with exact symmetric binomial p-value.
        # Pair tuple order is (candidate_ok, baseline_ok).
        pairs = [(1, 0)] * 10 + [(1, 1)] * 5 + [(0, 0)] * 5
        cmp_res = paired_binary_comparison(pairs, margin=0.02, confidence=0.90)
        self.assertEqual(cmp_res["paired_cases"], 20)
        self.assertEqual(cmp_res["cand_only_wins"], 10)
        self.assertEqual(cmp_res["base_only_wins"], 0)
        self.assertAlmostEqual(cmp_res["mcnemar_exact_p"], round(2.0 / 1024.0, 6), places=6)
        self.assertTrue(cmp_res["non_inferior"])

    def test_activate_policy_concurrent_cooldown_serialized_and_natural_version_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ledger.sqlite3"
            active_path = root / "active.json"
            snaps = root / "snaps"
            base = load_default_policy()
            save_policy_file(base, active_path)

            with Ledger(db_path) as ledger:
                ledger.save_policy_version(base["version"], None, "active", base, "base")
                for ver in ("v2_race", "v3_race"):
                    cand = propose_policy_candidate(base, ver, {"default_max_retries_per_subtask": 2}, ver, ledger=ledger)
                    base_ho = {
                        "trusted_verification_only": True,
                        "verification_types_included": ["deterministic"],
                        "verified_tasks": 40,
                        "task_success_rate": 0.80,
                        "negative_flip_rate": 0.05,
                        "protocol_violation_rate": 0.0,
                        "cost_per_successful_task_usd": 0.20,
                    }
                    cand_ho = dict(base_ho, task_success_rate=1.0, cost_per_successful_task_usd=0.14)
                    ok, reasons = gate_policy_promotion(base, cand, base_ho, cand_ho, min_heldout_samples=10, ledger=ledger)
                    self.assertTrue(ok, reasons)

            barrier = threading.Barrier(2)
            results: List[str] = []
            lock = threading.Lock()

            def _worker(ver: str) -> None:
                with Ledger(db_path) as conn:
                    barrier.wait()
                    try:
                        activate_policy(conn, ver, active_path, snaps, cooldown_hours=24.0)
                        outcome = f"ok:{ver}"
                    except PolicyError as exc:
                        outcome = f"cooldown:{exc}"
                    with lock:
                        results.append(outcome)

            t1 = threading.Thread(target=_worker, args=("v2_race",))
            t2 = threading.Thread(target=_worker, args=("v3_race",))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            ok_count = sum(1 for r in results if r.startswith("ok:"))
            cd_count = sum(1 for r in results if r.startswith("cooldown:") and "cooldown" in r.lower())
            self.assertEqual(ok_count, 1, results)
            self.assertEqual(cd_count, 1, results)

            # Natural version ordering (v10 > v9) when mtimes match, and authoritative override.
            fb_snaps = root / "fb_snaps"
            p_v9 = load_default_policy()
            p_v9["version"] = "v9"
            p_v10 = load_default_policy()
            p_v10["version"] = "v10"
            f9 = fb_snaps / "policy_v9.json"
            f10 = fb_snaps / "policy_v10.json"
            save_policy_file(p_v9, f9)
            save_policy_file(p_v10, f10)
            os.utime(f9, (1700000000, 1700000000))
            os.utime(f10, (1700000000, 1700000000))

            missing_active = root / "missing_active.json"
            loaded_nat, warn_nat = load_active_or_fallback(missing_active, fb_snaps)
            self.assertEqual(loaded_nat["version"], "v10")
            self.assertIsNotNone(warn_nat)

            loaded_auth, warn_auth = load_active_or_fallback(missing_active, fb_snaps, authoritative_version="v9")
            self.assertEqual(loaded_auth["version"], "v9")
            self.assertIn("authoritative", warn_auth)

            # Existing active file disagreeing with authoritative version returns authoritative snapshot and warns.
            save_policy_file(p_v10, active_path)
            loaded_mis, warn_mis = load_active_or_fallback(active_path, fb_snaps, authoritative_version="v9")
            self.assertEqual(loaded_mis["version"], "v9")
            self.assertIn("mismatch", warn_mis)

            # Passing authoritative_policy enforces SQLite as single source of truth over uncommitted/corrupt/missing file.
            loaded_auth_pol, warn_auth_pol = load_active_or_fallback(
                active_path, fb_snaps, authoritative_version="v9", authoritative_policy=p_v9
            )
            self.assertEqual(loaded_auth_pol["version"], "v9")
            self.assertIn("mismatch", warn_auth_pol)

            active_path.write_text("{corrupt", encoding="utf-8")
            loaded_auth_corrupt, warn_auth_corrupt = load_active_or_fallback(
                active_path, fb_snaps, authoritative_version="v9", authoritative_policy=p_v9
            )
            self.assertEqual(loaded_auth_corrupt["version"], "v9")
            self.assertIsNotNone(warn_auth_corrupt)

            loaded_auth_missing, warn_auth_missing = load_active_or_fallback(
                missing_active, fb_snaps, authoritative_version="v9", authoritative_policy=p_v9
            )
            self.assertEqual(loaded_auth_missing["version"], "v9")
            self.assertIsNotNone(warn_auth_missing)

    def test_p0_1_reservation_binding_and_no_negative_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_bind",
                    name="reservation binding",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.05},
                        {"case_id": "c2", "max_cost_usd": 0.10},
                    ],
                    groups=["A"],
                    budget_usd=0.50,
                )
                seen_keys: List[List[str]] = []

                def _exec(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    seen_keys.append(sorted(payload.keys()))
                    return {"success": True, "cost_usd": 0.02}

                runner.resume_run("exp_bind", _exec)
                for keys in seen_keys:
                    self.assertNotIn("_active_reservation", keys)

                # Claim a new run item and verify wrong reserved_usd / attempt are rejected.
                runner.create_run(
                    run_id="exp_bind2",
                    name="reservation mismatch",
                    cases=[{"case_id": "c1", "max_cost_usd": 0.05}],
                    groups=["A"],
                    budget_usd=0.50,
                )
                action, attempts, _, _ = ledger.try_claim_experiment_item("exp_bind2", "c1", "A", 0.05)
                self.assertEqual(action, "claimed")
                self.assertEqual(attempts, 1)

                with self.assertRaises(BudgetError):
                    ledger.settle_experiment_item(
                        run_id="exp_bind2",
                        case_id="c1",
                        experiment_group="A",
                        expected_attempts=1,
                        reserved_usd=0.20,
                        new_status="completed",
                        actual_cost_usd=0.01,
                        success=True,
                    )
                with self.assertRaises(BudgetError):
                    ledger.reconcile_experiment_item(
                        run_id="exp_bind2",
                        case_id="c1",
                        experiment_group="A",
                        outcome="not_started",
                        reserved_usd=0.20,
                    )
                self.assertAlmostEqual(ledger.get_experiment_run("exp_bind2")["spent_usd"], 0.05, places=6)

                # Manually simulate an over-refunded/corrupted spent_usd so releasing would go negative.
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE experiment_runs SET spent_usd = ? WHERE run_id = ?",
                        (0.01, "exp_bind2"),
                    )
                with self.assertRaises(BudgetError):
                    ledger.adjust_experiment_spent("exp_bind2", -0.02)
                with self.assertRaises(BudgetError):
                    ledger.reconcile_experiment_item(
                        run_id="exp_bind2",
                        case_id="c1",
                        experiment_group="A",
                        outcome="not_started",
                    )
                # Transaction rollback preserved spent_usd=0.01 (never truncated to 0).
                self.assertAlmostEqual(ledger.get_experiment_run("exp_bind2")["spent_usd"], 0.01, places=6)

                # Restore spent_usd, reconcile completed, confirm _active_reservation cleared & double reconcile blocked.
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE experiment_runs SET spent_usd = ? WHERE run_id = ?",
                        (0.05, "exp_bind2"),
                    )
                rec = ledger.reconcile_experiment_item(
                    run_id="exp_bind2",
                    case_id="c1",
                    experiment_group="A",
                    outcome="completed",
                    actual_cost_usd=0.03,
                    success=True,
                )
                self.assertEqual(rec["new_status"], "completed")
                self.assertEqual(rec["run_status"], "completed")
                item_after = ledger.list_experiment_items("exp_bind2")[0]
                self.assertNotIn("_active_reservation", item_after.get("payload", {}))
                with self.assertRaises(RuntimeError):
                    ledger.reconcile_experiment_item(
                        run_id="exp_bind2",
                        case_id="c1",
                        experiment_group="A",
                        outcome="completed",
                        actual_cost_usd=0.03,
                        success=True,
                    )

    def test_p0_2_cli_fail_closed_when_authoritative_policy_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            rc, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc, 0)

            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE policy_versions SET policy_json = ? WHERE status = 'active'",
                        ("{corrupt-policy",),
                    )

            rc_route, out_route = _run_cli([
                "--data-dir", str(data_dir),
                "route",
                "--input", json.dumps({
                    "task_id": "t_fail",
                    "task_class": "general",
                    "summary": "should fail closed",
                    "risk_level": "low",
                    "reversible": True,
                }),
                "--models", "model-a",
            ])
            self.assertEqual(rc_route, 2)
            self.assertEqual(out_route["error"], "PolicyError")

            rc_recov, _ = _run_cli(["--data-dir", str(data_dir), "recover"])
            self.assertEqual(rc_recov, 0)

    def test_p0_3_and_p1_3_large_sample_mcnemar_and_small_sample_flags(self) -> None:
        large_onesided = paired_binary_comparison([(1, 0)] * 1024, margin=0.02, confidence=0.90)
        self.assertGreaterEqual(large_onesided["mcnemar_exact_p"], 0.0)
        self.assertLessEqual(large_onesided["mcnemar_exact_p"], 1.0)
        self.assertTrue(large_onesided["sample_sufficient"])
        self.assertTrue(large_onesided["statistically_superior"])
        self.assertFalse(large_onesided["promotion_eligible"])

        large_balanced = paired_binary_comparison(
            [(1, 0)] * 5000 + [(0, 1)] * 5000, margin=0.02, confidence=0.90
        )
        self.assertAlmostEqual(large_balanced["mcnemar_exact_p"], 1.0, places=6)
        self.assertFalse(large_balanced["statistically_superior"])

        small = paired_binary_comparison([(1, 0)] * 5, margin=0.02, confidence=0.90)
        self.assertLessEqual(small["upper_bound"], 1.0)
        self.assertGreaterEqual(small["lower_bound"], -1.0)
        self.assertTrue(small["observed_improvement"])
        self.assertFalse(small["sample_sufficient"])
        self.assertFalse(small["statistically_superior"])
        self.assertFalse(small["non_inferior"])
        self.assertFalse(small["promotion_eligible"])

    def test_p1_1_cross_stage_blocking_disagreement_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                task = TaskSpec(
                    task_id="wf_dis_cross",
                    task_class="arch_decision",
                    summary="Cross-stage disagreement check",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task)
                workflow_submit(
                    ledger,
                    "wf_dis_cross",
                    "phase1",
                    {
                        "proposals": [
                            _make_phase1_proposal("A", option="SQLite", first_step="Create local db"),
                            _make_phase1_proposal("B", option="PostgreSQL", first_step="Deploy pg cluster"),
                        ]
                    },
                )
                workflow_submit(ledger, "wf_dis_cross", "phase2", {})
                workflow_submit(
                    ledger,
                    "wf_dis_cross",
                    "tool_verify",
                    {
                        "verification_method": "benchmark",
                        "evidence_ref": "bench/unresolved.json",
                        "result": "unresolved",
                    },
                )
                # Advancing to phase3 without explicit disagreement_resolutions must NOT clear blocker.
                workflow_submit(
                    ledger,
                    "wf_dis_cross",
                    "phase3",
                    {
                        "proposals": [
                            {
                                "objection_holds": True,
                                "position_changed": False,
                                "revised_recommendation": "Keep SQLite for single-node engine",
                                "change_basis": "unchanged",
                                "basis_reference": "",
                                "flawed_or_missing_assumption": "",
                            }
                        ]
                    },
                )
                workflow_verify(ledger, "wf_dis_cross", "pass", verification_type="deterministic")
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_dis_cross", "blocked at phase3")

                # Advancing to phase4 without explicit disagreement_resolutions still blocked.
                workflow_submit(ledger, "wf_dis_cross", "phase4", {"decision": "defer"})
                workflow_verify(ledger, "wf_dis_cross", "pass", verification_type="deterministic")
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_dis_cross", "blocked at phase4")

                # Re-run a clean workflow resolving explicitly in phase4 with evidence_refs.
                task2 = TaskSpec(
                    task_id="wf_dis_resolved",
                    task_class="arch_decision",
                    summary="Cross-stage disagreement resolved in phase4",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task2)
                workflow_submit(
                    ledger,
                    "wf_dis_resolved",
                    "phase1",
                    {
                        "proposals": [
                            _make_phase1_proposal("A", option="SQLite", first_step="Create local db"),
                            _make_phase1_proposal("B", option="PostgreSQL", first_step="Deploy pg cluster"),
                        ]
                    },
                )
                workflow_submit(ledger, "wf_dis_resolved", "phase2", {})
                workflow_submit(
                    ledger,
                    "wf_dis_resolved",
                    "tool_verify",
                    {
                        "verification_method": "benchmark",
                        "evidence_ref": "bench/unresolved.json",
                        "result": "unresolved",
                    },
                )
                workflow_submit(
                    ledger,
                    "wf_dis_resolved",
                    "phase4",
                    {
                        "disagreement_resolutions": [
                            {
                                "disagreement_id": "D_action_convergence",
                                "resolution": "Adopt SQLite local ledger with WAL",
                                "evidence_refs": ["bench/final_report.json"],
                            }
                        ]
                    },
                )
                workflow_verify(ledger, "wf_dis_resolved", "pass", verification_type="deterministic")
                fin = workflow_finalize(ledger, "wf_dis_resolved", "resolved with evidence")
                self.assertEqual(fin["to_state"], "SYNTHESIS")

    def test_p1_4_reconcile_immediately_updates_experiment_run_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_sync",
                    name="status sync on reconcile",
                    cases=[{"case_id": "c1", "max_cost_usd": 0.05}],
                    groups=["A"],
                    budget_usd=0.20,
                )
                ledger.try_claim_experiment_item("exp_sync", "c1", "A", 0.05)
                rec = ledger.reconcile_experiment_item(
                    run_id="exp_sync",
                    case_id="c1",
                    experiment_group="A",
                    outcome="completed",
                    actual_cost_usd=0.04,
                    success=True,
                )
                self.assertEqual(rec["run_status"], "completed")
                self.assertEqual(ledger.get_experiment_run("exp_sync")["status"], "completed")

                runner.create_run(
                    run_id="exp_sync_ov",
                    name="overrun status sync on reconcile",
                    cases=[{"case_id": "c1", "max_cost_usd": 0.05}],
                    groups=["A"],
                    budget_usd=0.20,
                )
                ledger.try_claim_experiment_item("exp_sync_ov", "c1", "A", 0.05)
                rec_ov = ledger.reconcile_experiment_item(
                    run_id="exp_sync_ov",
                    case_id="c1",
                    experiment_group="A",
                    outcome="completed",
                    actual_cost_usd=0.09,
                    success=True,
                )
                self.assertEqual(rec_ov["run_status"], "budget_violation")
                self.assertEqual(ledger.get_experiment_run("exp_sync_ov")["status"], "budget_violation")

    def test_invariant_legacy_reconcile_isolation_corrupt_reservation_and_conservation(self) -> None:
        """P0 invariant: one item's reconciliation can never release another item's reservation."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                cases = [
                    {"case_id": "a", "max_cost_usd": 0.05},
                    {"case_id": "b", "max_cost_usd": 0.05},
                ]
                runner.create_run("exp_iso", "reservation isolation", cases=cases, groups=["A"], budget_usd=0.10)
                ledger.try_claim_experiment_item("exp_iso", "a", "A", 0.05)
                ledger.try_claim_experiment_item("exp_iso", "b", "A", 0.05)

                # Simulate legacy item 'a' lacking _active_reservation: caller passing 0.10 MUST be blocked.
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE experiment_items SET payload_json = ? WHERE run_id = ? AND case_id = ?",
                        (json.dumps(cases[0]), "exp_iso", "a"),
                    )
                with self.assertRaises(BudgetError):
                    ledger.reconcile_experiment_item(
                        run_id="exp_iso",
                        case_id="a",
                        experiment_group="A",
                        outcome="not_started",
                        reserved_usd=0.10,
                    )
                self.assertAlmostEqual(ledger.get_experiment_run("exp_iso")["spent_usd"], 0.10, places=6)

                # Legacy item without any persisted upper bound MUST refuse automatic release.
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE experiment_items SET payload_json = ? WHERE run_id = ? AND case_id = ?",
                        (json.dumps({"case_id": "a"}), "exp_iso", "a"),
                    )
                with self.assertRaises(BudgetError):
                    ledger.reconcile_experiment_item(
                        run_id="exp_iso",
                        case_id="a",
                        experiment_group="A",
                        outcome="not_started",
                        reserved_usd=0.05,
                    )

                # Present but corrupted _active_reservation MUST NOT fall back to legacy path.
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE experiment_items SET payload_json = ? WHERE run_id = ? AND case_id = ?",
                        (json.dumps({"case_id": "a", "max_cost_usd": 0.05, "_active_reservation": "corrupt"}), "exp_iso", "a"),
                    )
                with self.assertRaises(BudgetError):
                    ledger.reconcile_experiment_item(
                        run_id="exp_iso",
                        case_id="a",
                        experiment_group="A",
                        outcome="not_started",
                    )

                # Attempt mismatch in _active_reservation MUST fail closed.
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE experiment_items SET payload_json = ? WHERE run_id = ? AND case_id = ?",
                        (
                            json.dumps({
                                "case_id": "a",
                                "max_cost_usd": 0.05,
                                "_active_reservation": {"reserved_usd": 0.05, "attempt": 99},
                            }),
                            "exp_iso",
                            "a",
                        ),
                    )
                with self.assertRaises(BudgetError):
                    ledger.reconcile_experiment_item(
                        run_id="exp_iso",
                        case_id="a",
                        experiment_group="A",
                        outcome="not_started",
                    )

                # Restore valid legacy payload for 'a'; releasing 'a' leaves 'b's $0.05 intact.
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE experiment_items SET payload_json = ? WHERE run_id = ? AND case_id = ?",
                        (json.dumps(cases[0]), "exp_iso", "a"),
                    )
                rec = ledger.reconcile_experiment_item(
                    run_id="exp_iso",
                    case_id="a",
                    experiment_group="A",
                    outcome="not_started",
                )
                self.assertEqual(rec["reservation_source"], "legacy_payload_bound")
                self.assertAlmostEqual(rec["spent_usd"], 0.05, places=6)
                self.assertEqual(ledger.get_experiment_run("exp_iso")["spent_usd"], 0.05)

    def test_invariant_recover_surfaces_corrupt_authoritative_policy_and_divergent_copy(self) -> None:
        """P1-2 invariant: corrupted SQLite authoritative policy or divergent active.json must never report healthy."""
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            rc, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc, 0)

            # Divergent active.json copy must be flagged while SQLite authoritative remains healthy.
            active_path = data_dir / "policies" / "active.json"
            pol = json.loads(active_path.read_text(encoding="utf-8"))
            pol["version"] = "v99_uncommitted"
            active_path.write_text(json.dumps(pol), encoding="utf-8")

            rc_div, out_div = _run_cli(["--data-dir", str(data_dir), "recover"])
            self.assertEqual(rc_div, 0)
            self.assertEqual(out_div["authoritative_policy_status"], "healthy")
            self.assertEqual(out_div["active_copy_status"], "healthy")
            self.assertEqual(out_div["policy_consistency"], "divergent")
            self.assertTrue(out_div["recovery_required"])

            # Corrupt SQLite authoritative policy_json -> recover MUST report authoritative_corrupted & recovery_required.
            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                with ledger.transaction():
                    ledger._conn.execute(
                        "UPDATE policy_versions SET policy_json = ? WHERE status = 'active'",
                        ("{broken",),
                    )
            rc_bad, out_bad = _run_cli(["--data-dir", str(data_dir), "recover"])
            self.assertEqual(rc_bad, 0)
            self.assertTrue(out_bad["ledger_integrity_ok"])
            self.assertEqual(out_bad["authoritative_policy_status"], "corrupted")
            self.assertEqual(out_bad["policy_status"], "authoritative_corrupted")
            self.assertEqual(out_bad["policy_consistency"], "authoritative_corrupted")
            self.assertTrue(out_bad["recovery_required"])
            self.assertTrue(out_bad["authoritative_policy_error"])
            self.assertTrue(out_bad["recommendations"])

    def test_invariant_strict_disagreement_evidence_and_phase4_resolve_recovery(self) -> None:
        """P1-3 & P1-4 invariants: reject invalid/placeholder evidence, recover deadlocked PHASE4 via workflow resolve."""
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            db_path = data_dir / "ledger.sqlite3"
            with Ledger(db_path) as ledger:
                task = TaskSpec(
                    task_id="wf_p4_rec",
                    task_class="arch_decision",
                    summary="Phase 4 recovery with strict evidence validation",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task)
                workflow_submit(
                    ledger,
                    "wf_p4_rec",
                    "phase1",
                    {
                        "proposals": [
                            _make_phase1_proposal("A", option="SQLite", first_step="Create local db"),
                            _make_phase1_proposal("B", option="PostgreSQL", first_step="Deploy pg cluster"),
                        ]
                    },
                )
                workflow_submit(ledger, "wf_p4_rec", "phase2", {})
                workflow_submit(
                    ledger,
                    "wf_p4_rec",
                    "tool_verify",
                    {
                        "verification_method": "benchmark",
                        "evidence_ref": "bench/u1.json",
                        "result": "unresolved",
                    },
                )

                # Invalid types and placeholder values MUST be rejected in phase4 disagreement_resolutions.
                bad_payloads = [
                    [{"disagreement_id": "D_action_convergence", "resolution": True, "evidence_refs": ["bench/ok.json"]}],
                    [{"disagreement_id": "D_action_convergence", "resolution": "Pick SQLite", "evidence_refs": [None]}],
                    [{"disagreement_id": "D_action_convergence", "resolution": "none", "evidence_refs": ["bench/ok.json"]}],
                    [{"disagreement_id": "D_action_convergence", "resolution": "Pick SQLite", "evidence_refs": ["TBD"]}],
                    [{"disagreement_id": "D_action_convergence", "resolution": "Pick SQLite", "evidence_refs": [{"ref": "a"}]}],
                ]
                for bad in bad_payloads:
                    with self.assertRaises(ProtocolError):
                        workflow_submit(ledger, "wf_p4_rec", "phase4", {"disagreement_resolutions": bad})

                # Enter PHASE4 without resolving the blocking disagreement (previously a dead-end).
                workflow_submit(ledger, "wf_p4_rec", "phase4", {"decision": "pending_evidence"})
                workflow_verify(ledger, "wf_p4_rec", "pass", verification_type="deterministic")
                with self.assertRaises(ProtocolError):
                    workflow_finalize(ledger, "wf_p4_rec", "blocked before resolve")

            # Recover the SAME workflow via CLI `workflow resolve`.
            rc_res, out_res = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "resolve",
                "--task-id", "wf_p4_rec",
                "--disagreement-id", "D_action_convergence",
                "--resolution", "Adopt SQLite after concurrency benchmark passed",
                "--evidence-ref", "bench/final_p4.json",
                "--resolved-by", "tech_lead",
            ])
            self.assertEqual(rc_res, 0)
            self.assertEqual(out_res["resolved_disagreements"], ["D_action_convergence"])
            self.assertTrue(out_res["previous_verification_invalidated"])

            # Re-resolving an already resolved disagreement MUST fail (exit code 2).
            rc_dup, out_dup = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "resolve",
                "--task-id", "wf_p4_rec",
                "--disagreement-id", "D_action_convergence",
                "--resolution", "Duplicate overwrite",
                "--evidence-ref", "bench/dup.json",
            ])
            self.assertEqual(rc_dup, 2)
            self.assertEqual(out_dup["error"], "ProtocolError")

            # Prior verification was invalidated -> finalize MUST fail until re-verified.
            rc_fin_stale, _ = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "finalize", "--task-id", "wf_p4_rec", "--summary", "stale",
            ])
            self.assertEqual(rc_fin_stale, 2)

            # Re-verify and finalize succeeds on the SAME workflow.
            rc_v2, _ = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "verify", "--task-id", "wf_p4_rec",
                "--status", "pass", "--verification-type", "deterministic",
            ])
            self.assertEqual(rc_v2, 0)
            rc_fin_ok, out_fin_ok = _run_cli([
                "--data-dir", str(data_dir),
                "workflow", "finalize", "--task-id", "wf_p4_rec", "--summary", "recovered cleanly",
            ])
            self.assertEqual(rc_fin_ok, 0)
            self.assertEqual(out_fin_ok["to_state"], "SYNTHESIS")

            # Preference-type disagreement MUST require user_confirmation_ref.
            with Ledger(db_path) as ledger:
                pref_task = TaskSpec(
                    task_id="wf_pref",
                    task_class="arch_decision",
                    summary="Risk preference conflict",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, pref_task)
                p_a = _make_phase1_proposal("A", option="Fast rollout", first_step="Ship beta")
                p_a["disagreement_hint"] = "goal_or_risk_preference"
                p_b = _make_phase1_proposal("B", option="Slow rollout", first_step="Run 2-week shadow")
                workflow_submit(ledger, "wf_pref", "phase1", {"proposals": [p_a, p_b]})
                workflow_submit(ledger, "wf_pref", "phase2", {})
                with self.assertRaises(ProtocolError):
                    workflow_resolve(
                        ledger,
                        "wf_pref",
                        disagreement_id="D_action_convergence",
                        resolution="Agent chose fast rollout",
                        evidence_refs=["doc/notes.md"],
                        resolved_by="agent",
                    )
                ok_pref = workflow_resolve(
                    ledger,
                    "wf_pref",
                    disagreement_id="D_action_convergence",
                    resolution="User confirmed slow rollout",
                    evidence_refs=["doc/user_decision.md"],
                    resolved_by="user",
                    user_confirmation_ref="user_msg:2026-12-29#42",
                )
                self.assertEqual(ok_pref["resolved_disagreements"], ["D_action_convergence"])

    def test_invariant_experiment_finalize_snapshot_atomic_under_concurrent_reconcile(self) -> None:
        """P1-5 invariant: concurrent reconciliation during resume_run cannot be overwritten by stale status."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite3"
            with Ledger(db_path) as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_conc",
                    name="concurrent finalize",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.05},
                        {"case_id": "c2", "max_cost_usd": 0.05},
                    ],
                    groups=["A"],
                    budget_usd=0.20,
                )
                # Leave c1 in 'running' (e.g., from another worker).
                ledger.try_claim_experiment_item("exp_conc", "c1", "A", 0.05)

                # While resume_run executes c2, another connection reconciles c1 to completed.
                def _exec(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    with Ledger(db_path) as other_conn:
                        other_conn.reconcile_experiment_item(
                            run_id="exp_conc",
                            case_id="c1",
                            experiment_group="A",
                            outcome="completed",
                            actual_cost_usd=0.03,
                            success=True,
                        )
                    return {"success": True, "cost_usd": 0.04}

                res = runner.resume_run("exp_conc", _exec)
                self.assertEqual(res["status"], "completed")
                self.assertFalse(res["needs_reconciliation"])
                self.assertAlmostEqual(res["spent_usd"], 0.07, places=6)
                self.assertEqual(ledger.get_experiment_run("exp_conc")["status"], "completed")

    def test_invariant_financial_facts_survive_unserializable_result(self) -> None:
        """P0 invariant: known overrun must be booked even when auxiliary result data cannot be persisted."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_deg",
                    name="degraded persistence",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.05},
                        {"case_id": "c2", "max_cost_usd": 0.05},
                    ],
                    groups=["A"],
                    budget_usd=0.10,
                )
                calls: List[str] = []

                def exec_overrun_unserializable(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    calls.append(payload["case_id"])
                    # set is not JSON-serializable -> previously aborted settlement and lost the overrun.
                    return {"success": True, "cost_usd": 0.12, "extra": {1}}

                res = runner.resume_run("exp_deg", exec_overrun_unserializable)
                self.assertEqual(calls, ["c1"])
                self.assertEqual(res["status"], "budget_violation")
                self.assertAlmostEqual(res["spent_usd"], 0.12, places=6)

                items = {i["case_id"]: i for i in ledger.list_experiment_items("exp_deg")}
                self.assertEqual(items["c1"]["status"], "cost_overrun")
                self.assertAlmostEqual(float(items["c1"]["cost_usd"]), 0.12, places=6)
                self.assertEqual(items["c1"]["result"]["_persistence"], "degraded")
                self.assertEqual(items["c2"]["status"], "pending")

                # A later resume must not execute further paid work after a persisted overrun.
                later_calls: List[str] = []
                runner.resume_run(
                    "exp_deg",
                    lambda p, g: later_calls.append(p["case_id"]) or {"success": True, "cost_usd": 0.01},
                )
                self.assertEqual(later_calls, [])

    def test_invariant_secret_in_result_degrades_without_rollback(self) -> None:
        """P0 invariant: secret screening must not roll back cost settlement; unsafe content is discarded."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_sec",
                    name="secret degradation",
                    cases=[{"case_id": "c1", "max_cost_usd": 0.05}],
                    groups=["A"],
                    budget_usd=0.10,
                )
                leaked = "sk-1234567890abcdefghijklmnop"
                res = runner.resume_run(
                    "exp_sec",
                    lambda p, g: {"success": True, "cost_usd": 0.02, "debug": leaked},
                )
                self.assertEqual(res["status"], "completed")
                self.assertAlmostEqual(res["spent_usd"], 0.02, places=6)
                item = ledger.list_experiment_items("exp_sec")[0]
                self.assertEqual(item["status"], "completed")
                self.assertAlmostEqual(float(item["cost_usd"]), 0.02, places=6)
                self.assertEqual(item["result"]["_persistence"], "degraded")
                self.assertNotIn(leaked, json.dumps(item["result"]))
                self.assertNotIn(leaked, str(item["error_message"] or ""))

    def test_invariant_transient_budget_block_is_reevaluated(self) -> None:
        """P1 invariant: an item denied by concurrent in-flight spend must run once budget frees up."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_re",
                    name="transient block",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.06},
                        {"case_id": "c2", "max_cost_usd": 0.06},
                    ],
                    groups=["A"],
                    budget_usd=0.10,
                )
                self.assertEqual(ledger.try_claim_experiment_item("exp_re", "c1", "A", 0.06)[0], "claimed")
                self.assertEqual(ledger.try_claim_experiment_item("exp_re", "c2", "A", 0.06)[0], "budget_blocked")

                ledger.settle_experiment_item(
                    run_id="exp_re",
                    case_id="c1",
                    experiment_group="A",
                    reserved_usd=0.06,
                    expected_attempts=1,
                    new_status="completed",
                    actual_cost_usd=0.01,
                    success=True,
                )

                calls: List[str] = []
                res = runner.resume_run(
                    "exp_re",
                    lambda p, g: calls.append(p["case_id"]) or {"success": True, "cost_usd": 0.01},
                )
                self.assertEqual(calls, ["c2"])
                self.assertEqual(res["status"], "completed")
                self.assertAlmostEqual(res["spent_usd"], 0.02, places=6)

    def test_invariant_tool_verify_cannot_bypass_user_confirmation(self) -> None:
        """P0 invariant: no resolution entry point may settle a preference disagreement without user confirmation."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                task = TaskSpec(
                    task_id="wf_tv_pref",
                    task_class="arch_decision",
                    summary="Risk preference conflict via tool_verify",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task)
                p_a = _make_phase1_proposal("A", option="Fast rollout", first_step="Ship beta")
                p_a["disagreement_hint"] = "goal_or_risk_preference"
                p_b = _make_phase1_proposal("B", option="Slow rollout", first_step="Run 2-week shadow")
                workflow_submit(ledger, "wf_tv_pref", "phase1", {"proposals": [p_a, p_b]})
                workflow_submit(ledger, "wf_tv_pref", "phase2", {})

                with self.assertRaises(ProtocolError):
                    workflow_submit(
                        ledger,
                        "wf_tv_pref",
                        "tool_verify",
                        {
                            "verification_method": "review",
                            "evidence_ref": "notes.md",
                            "result": "resolved",
                            "selected_action": "Ship beta",
                        },
                    )

                # With explicit user confirmation the same entry point is allowed.
                workflow_submit(
                    ledger,
                    "wf_tv_pref",
                    "tool_verify",
                    {
                        "verification_method": "review",
                        "evidence_ref": "notes.md",
                        "result": "resolved",
                        "selected_action": "Run 2-week shadow",
                        "user_confirmation_ref": "user_msg:2026-12-29#7",
                    },
                )
                workflow_verify(ledger, "wf_tv_pref", "pass", verification_type="deterministic")
                fin = workflow_finalize(ledger, "wf_tv_pref", "user confirmed via tool_verify")
                self.assertEqual(fin["to_state"], "SYNTHESIS")

    def test_invariant_resolve_after_tool_verify_allows_finalize(self) -> None:
        """P1 invariant: a later explicit resolution must not be blocked by historical tool_verify results."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                task = TaskSpec(
                    task_id="wf_tv_hist",
                    task_class="arch_decision",
                    summary="Historical tool_verify must not override later resolution",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task)
                workflow_submit(
                    ledger,
                    "wf_tv_hist",
                    "phase1",
                    {
                        "proposals": [
                            _make_phase1_proposal("A", option="SQLite", first_step="Create local db"),
                            _make_phase1_proposal("B", option="PostgreSQL", first_step="Deploy pg cluster"),
                        ]
                    },
                )
                workflow_submit(ledger, "wf_tv_hist", "phase2", {})
                workflow_submit(
                    ledger,
                    "wf_tv_hist",
                    "tool_verify",
                    {
                        "verification_method": "benchmark",
                        "evidence_ref": "bench/u1.json",
                        "result": "requires_user_decision",
                    },
                )
                workflow_resolve(
                    ledger,
                    "wf_tv_hist",
                    disagreement_id="D_action_convergence",
                    resolution="User confirmed SQLite",
                    evidence_refs=["doc/user_decision.md"],
                    resolved_by="user",
                    user_confirmation_ref="user_msg:2026-12-29#9",
                )
                workflow_verify(ledger, "wf_tv_hist", "pass", verification_type="deterministic")
                fin = workflow_finalize(ledger, "wf_tv_hist", "resolved after user decision")
                self.assertEqual(fin["to_state"], "SYNTHESIS")

    def test_invariant_recover_reports_corrupt_policy_without_policy_load(self) -> None:
        """P1 invariant: recover must diagnose a schema-invalid authoritative policy instead of raising PolicyError."""
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            rc, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc, 0)

            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                with ledger.transaction():
                    # Valid JSON but structurally invalid policy -> load_active_or_fallback raises PolicyError.
                    ledger._conn.execute(
                        "UPDATE policy_versions SET policy_json = ? WHERE status = 'active'",
                        ("{}",),
                    )

            rc_rec, out_rec = _run_cli(["--data-dir", str(data_dir), "recover"])
            self.assertEqual(rc_rec, 0)
            self.assertEqual(out_rec["authoritative_policy_status"], "corrupted")
            self.assertEqual(out_rec["policy_consistency"], "authoritative_corrupted")
            self.assertTrue(out_rec["recovery_required"])
            self.assertEqual(out_rec["cli_authoritative_policy_status"], "corrupted")

            # Paid/normal commands must still fail closed on the same corrupted policy.
            rc_route, out_route = _run_cli([
                "--data-dir", str(data_dir),
                "route",
                "--input", json.dumps({
                    "task_id": "t_fail",
                    "task_class": "general",
                    "summary": "should fail closed",
                    "risk_level": "low",
                    "reversible": True,
                }),
                "--models", "model-a",
            ])
            self.assertEqual(rc_route, 2)
            self.assertEqual(out_route["error"], "PolicyError")

    def test_invariant_uninitialized_ledger_policy_is_not_treated_as_corruption(self) -> None:
        """P2 invariant: a ledger with no committed policy must be classified as missing, not corrupted."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite3"
            with Ledger(db_path) as ledger:
                self.assertIsNone(ledger.get_authoritative_policy())
                from cost_aware_router.recovery import inspect_recovery_state

                state = inspect_recovery_state(ledger)
                self.assertEqual(state["authoritative_policy_status"], "missing")
                self.assertFalse(state["recovery_required"])
    def test_invariant_bad_auxiliary_fields_never_rollback_overrun_settlement(self) -> None:
        """P0 invariant: non-financial auxiliary fields must degrade without losing booked spend."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                runner.create_run(
                    run_id="exp_aux",
                    name="auxiliary field degradation",
                    cases=[
                        {"case_id": "c1", "max_cost_usd": 0.05},
                        {"case_id": "c2", "max_cost_usd": 0.05},
                    ],
                    groups=["A"],
                    budget_usd=0.10,
                )
                cyclic: Dict[str, Any] = {}
                cyclic["self"] = cyclic
                calls: List[str] = []

                def exec_bad_aux(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                    calls.append(payload["case_id"])
                    return {
                        "success": True,
                        "cost_usd": 0.12,
                        "latency_ms": {"total": 50},
                        "task_id": ["not", "a", "string"],
                        "extra": cyclic,
                    }

                res = runner.resume_run("exp_aux", exec_bad_aux)
                self.assertEqual(calls, ["c1"])
                self.assertEqual(res["status"], "budget_violation")
                self.assertAlmostEqual(res["spent_usd"], 0.12, places=6)

                items = {i["case_id"]: i for i in ledger.list_experiment_items("exp_aux")}
                self.assertEqual(items["c1"]["status"], "cost_overrun")
                self.assertAlmostEqual(float(items["c1"]["cost_usd"]), 0.12, places=6)
                self.assertIsNone(items["c1"]["latency_ms"])
                self.assertIsNone(items["c1"]["task_id"])
                self.assertEqual(items["c1"]["result"]["_persistence"], "degraded")
                self.assertEqual(items["c2"]["status"], "pending")

                later_calls: List[str] = []
                runner.resume_run(
                    "exp_aux",
                    lambda p, g: later_calls.append(p["case_id"]) or {"success": True, "cost_usd": 0.01},
                )
                self.assertEqual(later_calls, [])

    def test_invariant_tool_verify_cannot_reopen_resolved_disagreement(self) -> None:
        """P1 invariant: tool_verify must not reopen a user-resolved disagreement or accept bool evidence."""
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                task = TaskSpec(
                    task_id="wf_tv_reopen",
                    task_class="arch_decision",
                    summary="Resolved disagreement must stay resolved",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                workflow_start(ledger, task)
                p_a = _make_phase1_proposal("A", option="Fast rollout", first_step="Ship beta")
                p_a["disagreement_hint"] = "goal_or_risk_preference"
                p_b = _make_phase1_proposal("B", option="Slow rollout", first_step="Run shadow")
                workflow_submit(ledger, "wf_tv_reopen", "phase1", {"proposals": [p_a, p_b]})
                workflow_submit(ledger, "wf_tv_reopen", "phase2", {})

                # Boolean evidence must be rejected before any state mutation.
                with self.assertRaises(ProtocolError):
                    workflow_submit(
                        ledger,
                        "wf_tv_reopen",
                        "tool_verify",
                        {
                            "verification_method": "review",
                            "evidence_ref": True,
                            "result": "unresolved",
                        },
                    )

                workflow_verify(ledger, "wf_tv_reopen", "pass", verification_type="deterministic")
                resolved = workflow_resolve(
                    ledger,
                    "wf_tv_reopen",
                    disagreement_id="D_action_convergence",
                    resolution="Run shadow",
                    evidence_refs=["doc/user_decision.md"],
                    resolved_by="user",
                    user_confirmation_ref="user_msg:2026-12-29#42",
                )
                self.assertTrue(resolved["previous_verification_invalidated"])
                with self.assertRaisesRegex(ProtocolError, "tool_verify cannot reopen.*D_action_convergence"):
                    workflow_submit(
                        ledger,
                        "wf_tv_reopen",
                        "tool_verify",
                        {
                            "verification_method": "review",
                            "evidence_ref": "notes.md",
                            "result": "unresolved",
                        },
                    )

                doc = ledger.get_checkpoint("workflow:wf_tv_reopen")["payload"]
                self.assertEqual(doc["state"], "PHASE2_DIFF_AND_DEDUP")
                self.assertIs(doc["submissions"]["phase2"]["action_convergence"]["action_converged"], False)
                ac = [d for d in doc["disagreements"] if d["disagreement_id"] == "D_action_convergence"][0]
                self.assertEqual(ac["status"], "resolved")
                self.assertEqual(ac["resolution"], "Run shadow")
                self.assertEqual(ac["user_confirmation_ref"], "user_msg:2026-12-29#42")
                self.assertNotEqual(ac.get("last_tool_verify_result"), "unresolved")

                with self.assertRaisesRegex(ProtocolError, "Verification record is required"):
                    workflow_finalize(ledger, "wf_tv_reopen")
                workflow_verify(ledger, "wf_tv_reopen", "pass", verification_type="deterministic")
                fin = workflow_finalize(ledger, "wf_tv_reopen", "resolved decision preserved")
                self.assertEqual(fin["to_state"], "SYNTHESIS")

    def test_invariant_recover_missing_ledger_has_no_creation_side_effect(self) -> None:
        """P1 invariant: recover must not create an empty ledger or report it healthy."""
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "fresh"
            rc, out = _run_cli(["--data-dir", str(data_dir), "recover"])
            self.assertEqual(rc, 0)
            self.assertEqual(out["data_dir"], str(data_dir))
            self.assertEqual(out["db_path"], str(data_dir / "ledger.sqlite3"))
            self.assertFalse((data_dir / "ledger.sqlite3").exists())
            self.assertFalse(data_dir.exists())
            self.assertTrue(out["ledger_missing"])
            self.assertFalse(out["ledger_integrity_ok"])
            self.assertTrue(out["recovery_required"])
            self.assertEqual(out["authoritative_policy_status"], "not_checked")


if __name__ == "__main__":
    unittest.main()
