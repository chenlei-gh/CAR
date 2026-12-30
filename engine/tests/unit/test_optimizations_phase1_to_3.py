import io
import json
import math
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Tuple

from cost_aware_router.budget import BudgetError
from cost_aware_router.capabilities import build_capability_profiles, lookup_calibrated_score
from cost_aware_router.cli import main as cli_main
from cost_aware_router.decision import evaluate_collaboration_voi
from cost_aware_router.deliberation import (
    classify_disagreement,
    lock_initial_proposals,
    verify_initial_proposals_lock,
)
from cost_aware_router.evaluation import compare_experiment_groups, compute_metrics
from cost_aware_router.evolution import (
    activate_policy,
    gate_policy_from_ledger,
    gate_policy_promotion,
    propose_policy_candidate,
)
from cost_aware_router.experiments import (
    ConfirmedNotStartedError,
    ExperimentRunner,
    run_fault_injection_suite,
    run_offline_replay,
)
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import PolicyError, build_candidate_policy, load_default_policy
from cost_aware_router.routing import route_task
from cost_aware_router.statistics import beta_posterior, ewma_and_cusum_drift


def _run_cli(args: List[str]) -> Tuple[int, Dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(args)
    return rc, json.loads(buf.getvalue())


def _record_verified_task(
    ledger: Ledger,
    task_id: str,
    model_id: str,
    *,
    success: bool,
    cost_usd: Any = 0.05,
    cost_is_estimated: bool = False,
    task_class: str = "high_impact_decision",
    role: str = "reviewer",
    policy_version: str = "1.0.0",
    experiment_group: Any = None,
    protocol_violation: bool = False,
    negative_flip: Any = False,
    latency_ms: int = 800,
) -> None:
    ledger.record_task(
        task_id=task_id,
        task_class=task_class,
        summary=f"task {task_id}",
        risk_level="high",
        reversible=False,
        mode="auto",
        budget_mode="controlled",
        task_budget_usd=1.0,
        max_calls=4,
        execution_path="multi_model_deliberation",
        deliberation_level="D2",
        policy_version=policy_version,
        system_mode="assist",
        candidate_models=[model_id],
    )
    ledger.record_call(
        call_id=f"call_{task_id}",
        idempotency_key=f"idk_{task_id}",
        task_id=task_id,
        role=role,
        phase="phase1",
        model_id=model_id,
        status="completed",
        cost_usd=cost_usd,
        cost_is_estimated=cost_is_estimated,
        latency_ms=latency_ms,
        protocol_valid=not protocol_violation,
    )
    ledger.record_outcome(
        task_id=task_id,
        status="pass" if success else "fail",
        verification_type="deterministic",
        first_pass_success=success,
        negative_flip=negative_flip,
        protocol_violation=protocol_violation,
        experiment_group=experiment_group,
    )
    ledger.record_attribution(
        task_id=task_id,
        participant_id=f"p_{task_id}",
        role=role,
        model_id=model_id,
        contribution="initial_correct" if success else "initial_flawed",
    )


class TestOptimizationsPhase1To3(unittest.TestCase):
    # ------------------------------------------------------------------
    # Phase 1: Reliability, concurrency, fixed-point, strict blocking, fail-closed gate
    # ------------------------------------------------------------------

    def test_fixed_point_budget_boundary_0_1_plus_0_2_equals_0_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_task(
                    task_id="fp_task",
                    task_class="simple_edit",
                    summary="IEEE 754 boundary check",
                    risk_level="low",
                    reversible=True,
                    mode="auto",
                    budget_mode="strict",
                    task_budget_usd=0.3,
                    max_calls=4,
                    execution_path="fast_path",
                    deliberation_level="D0",
                    policy_version="1.0.0",
                    system_mode="observe",
                )
                ledger.reserve_budget("r1", "fp_task", "p/m1", 0.1)
                dec = ledger.reserve_budget("r2", "fp_task", "p/m1", 0.2)
                self.assertTrue(dec.allowed)
                snap = ledger.get_budget_snapshot("fp_task")
                self.assertEqual(snap.reserved_cost_usd, 0.3)
                self.assertEqual(snap.remaining_budget_usd, 0.0)
                with self.assertRaises(BudgetError):
                    ledger.reserve_budget("r3", "fp_task", "p/m1", 0.000001)

    def test_concurrent_budget_reservation_race_zero_overcommit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "race.sqlite3"
            with Ledger(db_path) as setup:
                setup.record_task(
                    task_id="race_task",
                    task_class="complex_bugfix",
                    summary="race test",
                    risk_level="medium",
                    reversible=True,
                    mode="auto",
                    budget_mode="strict",
                    task_budget_usd=0.10,
                    max_calls=4,
                    execution_path="single_specialist",
                    deliberation_level="D1",
                    policy_version="1.0.0",
                    system_mode="observe",
                )

            barrier = threading.Barrier(4)
            results: List[str] = []
            lock = threading.Lock()

            def worker(idx: int) -> None:
                with Ledger(db_path) as conn:
                    barrier.wait()
                    try:
                        conn.reserve_budget(f"res_{idx}", "race_task", "p/m1", 0.06)
                        outcome = "ok"
                    except BudgetError:
                        outcome = "blocked"
                    with lock:
                        results.append(outcome)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(results.count("ok"), 1)
            self.assertEqual(results.count("blocked"), 3)
            with Ledger(db_path) as check:
                snap = check.get_budget_snapshot("race_task")
                self.assertEqual(snap.reserved_cost_usd, 0.06)
                self.assertEqual(snap.remaining_budget_usd, 0.04)

    def test_under_reservation_pricing_bypass_blocked_in_ledger_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            rc_init, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc_init, 0)

            active_path = data_dir / "policies" / "active.json"
            pol = json.loads(active_path.read_text(encoding="utf-8"))
            pol["pricing"] = {
                "version": "test-v1",
                "models": {"p/exp": {"input_per_1m_usd": 10.0, "output_per_1m_usd": 30.0}},
            }
            active_path.write_text(json.dumps(pol, indent=2), encoding="utf-8")
            from cost_aware_router.ledger import Ledger as _Ledger
            with _Ledger(data_dir / "ledger.sqlite3") as _l:
                _l.save_policy_version(pol["version"], None, "active", pol, pol.get("description", ""))

            # Worst-case cost for 10k in + 2k out = $0.16
            task_payload = json.dumps({
                "task_id": "t_under",
                "task_class": "simple_edit",
                "budget_mode": "strict",
                "task_budget_usd": 1.0,
                "max_input_tokens_per_call": 10000,
                "max_output_tokens_per_call": 2000,
            })
            rc_route, _ = _run_cli([
                "--data-dir", str(data_dir), "route", "--input", task_payload, "--models", "p/exp", "--record"
            ])
            self.assertEqual(rc_route, 0)

            # Under-reserving $0.01 with --bind-pricing must be blocked (exit code 2).
            rc_low, out_low = _run_cli([
                "--data-dir", str(data_dir),
                "budget", "reserve",
                "--task-id", "t_under",
                "--model", "p/exp",
                "--reserved-usd", "0.01",
                "--max-input-tokens", "10000",
                "--max-output-tokens", "2000",
                "--bind-pricing",
            ])
            self.assertEqual(rc_low, 2)
            self.assertFalse(out_low["allowed"])
            self.assertIn("under-reservation blocked", out_low["message"])
            self.assertIn("pricing upper bound", out_low["message"])

            # Reserving >= $0.16 succeeds.
            rc_ok, out_ok = _run_cli([
                "--data-dir", str(data_dir),
                "budget", "reserve",
                "--task-id", "t_under",
                "--model", "p/exp",
                "--reserved-usd", "0.16",
                "--max-input-tokens", "10000",
                "--max-output-tokens", "2000",
                "--bind-pricing",
            ])
            self.assertEqual(rc_ok, 0)
            self.assertTrue(out_ok["decision"]["allowed"])

    def test_reconcile_call_ownership_check_and_atomicity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                for tid in ("t1", "t2"):
                    ledger.record_task(
                        task_id=tid,
                        task_class="simple_edit",
                        summary=tid,
                        risk_level="low",
                        reversible=True,
                        mode="auto",
                        budget_mode="strict",
                        task_budget_usd=1.0,
                        max_calls=4,
                        execution_path="fast_path",
                        deliberation_level="D0",
                        policy_version="1.0.0",
                        system_mode="observe",
                    )
                ledger.reserve_budget("res_t1", "t1", "p/m1", 0.2, call_id="call_t1")
                ledger.record_call(
                    call_id="call_t2",
                    idempotency_key="idk_t2",
                    task_id="t2",
                    role="executor",
                    phase="execution",
                    model_id="p/m1",
                    status="completed",
                    cost_usd=None,
                )
                with self.assertRaises(BudgetError):
                    ledger.reconcile_call(
                        call_id="call_t2",
                        cost_usd=0.05,
                        reservation_id="res_t1",
                        reservation_status="released",
                    )
                # Transaction must have rolled back call_t2's cost update too.
                row = ledger._conn.execute("SELECT cost_usd FROM calls WHERE call_id = 'call_t2'").fetchone()
                self.assertIsNone(row["cost_usd"])
                res_row = ledger._conn.execute(
                    "SELECT status FROM budget_reservations WHERE reservation_id = 'res_t1'"
                ).fetchone()
                self.assertEqual(res_row["status"], "in_flight")

    def test_strict_route_preflight_blocks_execution_and_cli_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            active_path = data_dir / "policies" / "active.json"
            pol = json.loads(active_path.read_text(encoding="utf-8"))
            pol["pricing"] = {
                "version": "test-v1",
                "models": {
                    "p/claude-a": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 20.0},
                    "p/qwen-b": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 20.0},
                },
            }
            active_path.write_text(json.dumps(pol, indent=2), encoding="utf-8")

            # Two D2 calls = $0.18 > $0.12 budget -> must return blocked + exit code 2.
            task_json = json.dumps({
                "task_id": "strict_block_cli",
                "task_class": "high_impact_decision",
                "risk_level": "high",
                "reversible": False,
                "material_uncertainty": True,
                "budget_mode": "strict",
                "task_budget_usd": 0.12,
                "max_input_tokens_per_call": 10000,
                "max_output_tokens_per_call": 2000,
            })
            rc, out = _run_cli([
                "--data-dir", str(data_dir),
                "route",
                "--input", task_json,
                "--models", "p/claude-a,p/qwen-b",
            ])
            self.assertEqual(rc, 2)
            self.assertEqual(out["execution_path"], "blocked")
            self.assertFalse(out["execution_allowed"])
            self.assertTrue(out["requires_authorization"])
            self.assertEqual(out["selected_models"], [])
            self.assertEqual(set(out["proposed_models"]), {"p/claude-a", "p/qwen-b"})

    def test_estimated_vs_actual_cost_separation_in_snapshot_and_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                _record_verified_task(ledger, "t_est", "p/m1", success=True, cost_usd=0.04, cost_is_estimated=True)
                _record_verified_task(ledger, "t_act", "p/m1", success=True, cost_usd=0.06, cost_is_estimated=False)

                snap_est = ledger.get_budget_snapshot("t_est")
                self.assertEqual(snap_est.settled_cost_usd, 0.04)
                self.assertEqual(snap_est.estimated_cost_usd, 0.04)
                self.assertEqual(snap_est.estimated_cost_calls, 1)
                self.assertEqual(snap_est.actual_settled_cost_usd, 0.0)

                metrics = compute_metrics(ledger)
                self.assertEqual(metrics["estimated_cost_calls"], 1)
                self.assertAlmostEqual(metrics["estimated_cost_ratio"], 0.5)
                self.assertAlmostEqual(metrics["verification_coverage"], 1.0)

    def test_cli_strict_boolean_parsing_rejects_string_false_trap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])

            # "reversible": "false", "material_uncertainty": "true" must NOT fall into bool("false")==True trap!
            rc_ok, out_ok = _run_cli([
                "--data-dir", str(data_dir),
                "plan-deliberation",
                "--input", json.dumps({
                    "task_id": "bool_check",
                    "task_class": "high_impact_decision",
                    "risk_level": "high",
                    "reversible": "false",
                    "material_uncertainty": "true",
                }),
            ])
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["plan"]["level"], "D2")

            # Invalid boolean string must raise ValueError (exit code 1).
            rc_bad, out_bad = _run_cli([
                "--data-dir", str(data_dir),
                "plan-deliberation",
                "--input", json.dumps({"task_id": "bad_bool", "reversible": "maybe"}),
            ])
            self.assertEqual(rc_bad, 1)
            self.assertEqual(out_bad["error"], "ValueError")

    def test_gate_fail_closed_and_activation_cooldown(self) -> None:
        base = load_default_policy()
        cand = build_candidate_policy(base, "v2", {"default_max_retries_per_subtask": 2}, description="test")
        valid_base = {
            "trusted_verification_only": True,
            "verification_types_included": ["deterministic"],
            "verified_tasks": 20,
            "task_success_rate": 0.80,
            "negative_flip_rate": 0.05,
            "protocol_violation_rate": 0.0,
            "cost_per_successful_task_usd": 0.20,
            "unknown_cost_ratio": 0.0,
        }

        # 1. Missing protocol_violation_rate rejected.
        missing_viol = dict(valid_base)
        del missing_viol["protocol_violation_rate"]
        ok, reasons = gate_policy_promotion(base, cand, valid_base, missing_viol, min_heldout_samples=10)
        self.assertFalse(ok)
        self.assertTrue(any("protocol_violation_rate" in r for r in reasons))

        # 2. NaN / bool values rejected.
        nan_cand = dict(valid_base, task_success_rate=math.nan, cost_per_successful_task_usd=0.10)
        ok_nan, reasons_nan = gate_policy_promotion(base, cand, valid_base, nan_cand, min_heldout_samples=10)
        self.assertFalse(ok_nan)
        self.assertTrue(any("finite number" in r for r in reasons_nan))

        # 3. High unknown_cost_ratio rejected even if cost looks lower.
        unk_cand = dict(valid_base, unknown_cost_ratio=0.35, cost_per_successful_task_usd=0.05)
        ok_unk, reasons_unk = gate_policy_promotion(base, cand, valid_base, unk_cand, min_heldout_samples=10)
        self.assertFalse(ok_unk)
        self.assertTrue(any("unknown_cost_ratio" in r for r in reasons_unk))

        # 4. Tiny improvement below noise deadband rejected.
        tiny_cand = dict(valid_base, task_success_rate=0.801, cost_per_successful_task_usd=0.199)
        ok_tiny, reasons_tiny = gate_policy_promotion(base, cand, valid_base, tiny_cand, min_heldout_samples=10)
        self.assertFalse(ok_tiny)
        self.assertTrue(any("no measurable improvement" in r for r in reasons_tiny))

        # 5. Ledger version binding mismatch + cooldown check.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active_path = root / "active.json"
            snaps_dir = root / "snaps"
            with Ledger(root / "ledger.sqlite3") as ledger:
                base_ver = str(base["version"])
                ledger.save_policy_version(base_ver, None, "active", base, "base")
                propose_policy_candidate(
                    base, "v2", {"default_max_retries_per_subtask": 2}, "cand v2", ledger=ledger
                )
                # Record group B under wrong policy version (baseline instead of "v2") -> must fail version binding!
                for i in range(10):
                    _record_verified_task(
                        ledger, f"b_{i}", "p/m1", success=(i < 8), cost_usd=0.20,
                        policy_version=base_ver, experiment_group="A"
                    )
                    _record_verified_task(
                        ledger, f"c_wrong_{i}", "p/m1", success=True, cost_usd=0.10,
                        policy_version=base_ver, experiment_group="B"
                    )
                ok_bind, reasons_bind, _, _ = gate_policy_from_ledger(
                    ledger, base, "v2", baseline_group="A", candidate_group="B", min_heldout_samples=10
                )
                self.assertFalse(ok_bind)
                self.assertTrue(any("do not match candidate policy version" in r for r in reasons_bind))

                # Record group C under true policy version "v2" with enough evidence to pass non-inferiority -> gate approves!
                for i in range(40):
                    _record_verified_task(
                        ledger, f"a40_{i}", "p/m1", success=(i < 32), cost_usd=0.20,
                        policy_version=base_ver, experiment_group="A40"
                    )
                    _record_verified_task(
                        ledger, f"c_ok_{i}", "p/m1", success=True, cost_usd=0.10,
                        policy_version="v2", experiment_group="C"
                    )
                ok_good, reasons_good, _, _ = gate_policy_from_ledger(
                    ledger, base, "v2", baseline_group="A40", candidate_group="C", min_heldout_samples=10
                )
                self.assertTrue(ok_good, reasons_good)

                # First activation succeeds.
                activate_policy(ledger, "v2", active_path, snaps_dir, cooldown_hours=24.0)
                # Immediate second candidate activation within cooldown must be blocked unless forced.
                cand_v3 = propose_policy_candidate(
                    cand, "v3", {"default_max_retries_per_subtask": 1}, "cand v3", ledger=ledger
                )
                # Small-sample cost-only improvement (n=20, 0.80 vs 0.80) must be rejected by non-inferiority gate.
                ok_v3_small, reasons_v3_small = gate_policy_promotion(
                    cand,
                    cand_v3,
                    valid_base,
                    dict(valid_base, cost_per_successful_task_usd=0.14),
                    min_heldout_samples=10,
                    ledger=ledger,
                )
                self.assertFalse(ok_v3_small)
                self.assertTrue(any("non-inferiority" in r for r in reasons_v3_small))
                ok_v3, reasons_v3 = gate_policy_promotion(
                    cand,
                    cand_v3,
                    dict(valid_base, verified_tasks=40, task_success_rate=0.80),
                    dict(valid_base, verified_tasks=40, task_success_rate=1.0, cost_per_successful_task_usd=0.14),
                    min_heldout_samples=10,
                    ledger=ledger,
                )
                self.assertTrue(ok_v3, reasons_v3)
                with self.assertRaises(PolicyError):
                    activate_policy(ledger, "v3", active_path, snaps_dir, cooldown_hours=24.0)
                activated_v3 = activate_policy(
                    ledger, "v3", active_path, snaps_dir, cooldown_hours=24.0, force_cooldown_override=True
                )
                self.assertEqual(activated_v3["version"], "v3")

    # ------------------------------------------------------------------
    # Phase 2: Bayesian Beta lower bound, hierarchical shrinkage, VOI A-E, Delphi lock & taxonomy
    # ------------------------------------------------------------------

    def test_bayesian_beta_lower_bound_and_hierarchical_capabilities_and_cusum(self) -> None:
        # 3/3 small sample must have a strictly lower credible lower bound than 94/100.
        small = beta_posterior(3, 3)
        large = beta_posterior(94, 100)
        self.assertLess(small["credible_lower"], large["credible_lower"])

        # EWMA + CUSUM detects sustained downward shift.
        series = [1.0] * 12 + [0.0] * 10
        drift = ewma_and_cusum_drift(series, target_mean=0.95, threshold_h=2.0)
        self.assertTrue(drift["drift_detected"])

        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                # Model A: 3/3 (100% raw, tiny sample), unknown cost
                for i in range(3):
                    _record_verified_task(
                        ledger, f"ma_{i}", "p/model-small", success=True, cost_usd=None,
                        task_class="high_impact_decision", role="reviewer",
                    )
                # Model B: 22/24 (~91.7% raw, large sample), known low cost
                for i in range(24):
                    _record_verified_task(
                        ledger, f"mb_{i}", "p/model-proven", success=(i < 22), cost_usd=0.05,
                        task_class="high_impact_decision", role="reviewer",
                    )
                profiles = build_capability_profiles(ledger, min_samples=20)
                self.assertIn("p/model-proven", profiles)
                self.assertIn("p/model-small", profiles)
                self.assertLess(
                    profiles["p/model-small"]["credible_lower"],
                    profiles["p/model-proven"]["credible_lower"],
                )
                self.assertEqual(profiles["p/model-small"]["unknown_cost_ratio"], 1.0)
                self.assertIsNotNone(profiles["p/model-proven"]["cost_cvar95_usd"])
                self.assertIn("high_impact_decision::reviewer", profiles["p/model-proven"]["by_task_class_and_role"])

                # On a high-risk irreversible task in adaptive mode, proven model ranks first.
                pol = load_default_policy()
                pol["system_mode"] = "adaptive"
                task = TaskSpec(
                    task_id="rank_check",
                    task_class="high_impact_decision",
                    risk_level="high",
                    reversible=False,
                    material_uncertainty=True,
                )
                dec = route_task(task, pol, available_models=["p/model-small", "p/model-proven"], ledger=ledger)
                self.assertEqual(dec.selected_models[0], "p/model-proven")

                score = lookup_calibrated_score(
                    profiles["p/model-proven"],
                    task_class="high_impact_decision",
                    role="reviewer",
                    conservative=True,
                )
                self.assertIsNotNone(score)
                self.assertGreater(score, 0.7)

    def test_voi_collaboration_assessment_respects_safety_guardrail(self) -> None:
        cheap_task = TaskSpec(
            task_id="voi_low",
            task_class="simple_edit",
            risk_level="low",
            reversible=True,
            deterministic_check_sufficient=True,
        )
        voi_low = evaluate_collaboration_voi(cheap_task)
        self.assertIn(voi_low["recommended_scheme"], ("A", "B"))
        self.assertFalse(voi_low["override_by_safety_guardrail"])
        self.assertIn("no fabricated dollar loss", voi_low["cost_model_note"])

        high_task = TaskSpec(
            task_id="voi_high",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
        )
        voi_high = evaluate_collaboration_voi(high_task)
        self.assertIn(voi_high["recommended_scheme"], ("D", "E"))
        self.assertTrue(voi_high["override_by_safety_guardrail"])

    def test_delphi_proposal_lock_and_disagreement_taxonomy_and_cli(self) -> None:
        proposals_factual = [
            {
                "participant_id": "A",
                "recommended_option": "Keep index",
                "minimal_first_step": "Run EXPLAIN",
                "first_step_safe_and_reversible": True,
                "assumptions": ["Table has 1M rows"],
                "evidence": [{"priority": "P1", "claim": "Index scan used", "source": "sql", "origin_id": "q1", "stance": "support"}],
            },
            {
                "participant_id": "B",
                "recommended_option": "Drop index",
                "minimal_first_step": "Drop index directly",
                "first_step_safe_and_reversible": False,
                "assumptions": ["Table has 1M rows"],
                "evidence": [{"priority": "P1", "claim": "Index scan used", "source": "sql", "origin_id": "q1", "stance": "refute"}],
            },
        ]
        lock_rec = lock_initial_proposals(proposals_factual)
        ok_clean, errs_clean = verify_initial_proposals_lock(lock_rec, proposals_factual)
        self.assertTrue(ok_clean)
        self.assertEqual(errs_clean, [])

        tampered = [dict(proposals_factual[0], recommended_option="Silent rewrite"), proposals_factual[1]]
        ok_tamp, errs_tamp = verify_initial_proposals_lock(lock_rec, tampered)
        self.assertFalse(ok_tamp)
        self.assertTrue(errs_tamp)

        cls_factual = classify_disagreement(proposals_factual)
        self.assertEqual(cls_factual["disagreement_type"], "factual")

        proposals_goal = [
            {
                "participant_id": "A",
                "recommended_option": "Ship fast with minimal guardrails",
                "minimal_first_step": "Skip migration dry-run",
                "first_step_safe_and_reversible": False,
                "assumptions": ["Speed priority over zero-downtime SLA"],
                "risk_preference": "aggressive_speed",
            },
            {
                "participant_id": "B",
                "recommended_option": "Delay launch for zero-downtime migration",
                "minimal_first_step": "Build dual-write adapter",
                "first_step_safe_and_reversible": False,
                "assumptions": ["Zero-downtime risk tolerance"],
                "risk_preference": "conservative_safety",
            },
        ]
        cls_goal = classify_disagreement(proposals_goal)
        self.assertEqual(cls_goal["disagreement_type"], "goal_or_risk_preference")

        # Verify CLI modes: lock-proposals, verify-lock, classify-disagreement
        rc_lock, out_lock = _run_cli([
            "validate-deliberation", "--mode", "lock-proposals", "--input", json.dumps(proposals_factual)
        ])
        self.assertEqual(rc_lock, 0)
        self.assertEqual(out_lock["proposal_count"], 2)

        rc_ver, out_ver = _run_cli([
            "validate-deliberation",
            "--mode", "verify-lock",
            "--input", json.dumps({"lock_record": out_lock, "proposals": tampered}),
        ])
        self.assertEqual(rc_ver, 2)
        self.assertFalse(out_ver["valid"])

        rc_cls, out_cls = _run_cli([
            "validate-deliberation", "--mode", "classify-disagreement", "--input", json.dumps(proposals_factual)
        ])
        self.assertEqual(rc_cls, 0)
        self.assertEqual(out_cls["disagreement_type"], "factual")

    # ------------------------------------------------------------------
    # Phase 3: Offline replay, fault injection, resumable A-F experiment runner
    # ------------------------------------------------------------------

    def test_offline_replay_and_cli_replay_zero_paid_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                base = load_default_policy()
                cand = propose_policy_candidate(
                    base,
                    "v2",
                    {"default_max_calls_per_task": 2, "action_convergence_skips_cross_exam": False},
                    "stricter call cap",
                    ledger=ledger,
                )
                for i in range(4):
                    _record_verified_task(ledger, f"hist_{i}", "p/m1", success=True, cost_usd=0.05)

                calls_before = ledger._conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
                rep = run_offline_replay(ledger, base, cand, available_models=["p/m1", "p/m2"])
                calls_after = ledger._conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
                self.assertEqual(calls_before, calls_after)
                self.assertEqual(rep["tasks_replayed"], 4)
                self.assertEqual(rep["paid_calls_made"], 0)

            rc, out = _run_cli([
                "--data-dir", str(data_dir),
                "replay",
                "--baseline", "active",
                "--candidate", "v2",
                "--models", "p/m1,p/m2",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(out["tasks_replayed"], 4)
            self.assertEqual(out["paid_calls_made"], 0)

    def test_fault_injection_suite_all_pass_and_cli(self) -> None:
        report = run_fault_injection_suite()
        self.assertTrue(report["all_passed"], report)
        self.assertEqual(report["passed_count"], 6)

        rc, out = _run_cli(["fault-test"])
        self.assertEqual(rc, 0)
        self.assertTrue(out["all_passed"])

    def test_experiment_runner_resumable_budget_cap_and_cli_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _run_cli(["--data-dir", str(data_dir), "init"])
            cases = [{"case_id": f"c{i}", "summary": f"case {i}", "max_cost_usd": 0.05} for i in range(1, 5)]

            # 1. Create via CLI
            rc_c, out_c = _run_cli([
                "--data-dir", str(data_dir),
                "experiment", "create",
                "--run-id", "exp_demo",
                "--name", "ablation A vs E",
                "--groups", "A,E",
                "--budget-usd", "0.25",
                "--cases", json.dumps(cases),
            ])
            self.assertEqual(rc_c, 0)
            self.assertEqual(out_c["run"]["run_id"], "exp_demo")

            # 2. Simulate first partial run that fails item #3 once, then resume to complete until budget cap hits.
            attempts: Dict[str, int] = {}

            def flaky_executor(payload: Dict[str, Any], group: str) -> Dict[str, Any]:
                key = f"{payload['case_id']}:{group}"
                attempts[key] = attempts.get(key, 0) + 1
                if key == "c2:A" and attempts[key] == 1:
                    raise ConfirmedNotStartedError("simulated pre-flight failure")
                return {
                    "success": group == "E" or payload["case_id"] == "c1",
                    "cost_usd": 0.05,
                    "latency_ms": 500,
                    "protocol_violation": False,
                }

            with Ledger(data_dir / "ledger.sqlite3") as ledger:
                runner = ExperimentRunner(ledger)
                res1 = runner.resume_run("exp_demo", flaky_executor, max_retries=0)
                # Total budget is $0.25, each completed item costs $0.05 -> max 5 completed items; 1 failed, rest budget-skipped.
                self.assertLessEqual(res1["spent_usd"], 0.25)
                completed_before = len(ledger.list_experiment_items("exp_demo", status="completed"))
                self.assertEqual(completed_before, 5)
                self.assertEqual(res1["status"], "budget_exhausted")

                # Resume again with max_retries=1 must NOT re-run already completed items or exceed budget.
                calls_before_resume = sum(attempts.values())
                res2 = runner.resume_run("exp_demo", flaky_executor, max_retries=1)
                self.assertEqual(len(ledger.list_experiment_items("exp_demo", status="completed")), completed_before)
                self.assertEqual(sum(attempts.values()), calls_before_resume)
                self.assertLessEqual(res2["spent_usd"], 0.25)

                # Also verify compare_experiment_groups supports E and F groups.
                _record_verified_task(ledger, "grp_a1", "p/m1", success=True, cost_usd=0.10, experiment_group="A")
                _record_verified_task(ledger, "grp_e1", "p/m1", success=True, cost_usd=0.08, experiment_group="E")
                cmp_groups = compare_experiment_groups(ledger)
                self.assertIn("E", cmp_groups["groups"])
                self.assertIn("E_vs_A", cmp_groups["deltas"])

            # 3. Inspect list / status / summary via CLI
            rc_l, out_l = _run_cli(["--data-dir", str(data_dir), "experiment", "list"])
            self.assertEqual(rc_l, 0)
            self.assertEqual(len(out_l["runs"]), 1)

            rc_st, out_st = _run_cli(["--data-dir", str(data_dir), "experiment", "status", "--run-id", "exp_demo"])
            self.assertEqual(rc_st, 0)
            self.assertEqual(len(out_st["items"]), 8)

            rc_sum, out_sum = _run_cli(["--data-dir", str(data_dir), "experiment", "summary", "--run-id", "exp_demo"])
            self.assertEqual(rc_sum, 0)
            self.assertIn("groups", out_sum)


if __name__ == "__main__":
    unittest.main()
