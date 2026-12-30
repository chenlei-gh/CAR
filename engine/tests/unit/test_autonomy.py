"""Unit and CLI integration tests for Autonomous Decision Gate (A0-A4)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from cost_aware_router.autonomy import (
    build_autonomy_stats,
    classify_autonomy_decision,
    decide_autonomy_for_task,
)
from cost_aware_router.cli import main as cli_main
from cost_aware_router.deliberation import decide_deliberation_level
from cost_aware_router.evolution import update_policy_autonomy_mode
from cost_aware_router.ledger import Ledger, SecretDetectedError
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import PolicyError, load_default_policy, validate_policy
from cost_aware_router.routing import _select_models_with_slots, route_task


def _run_cli(*argv: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli_main(list(argv))
    return code, json.loads(buf.getvalue())


class AutonomyDecisionTest(unittest.TestCase):
    def test_authorization_and_destructive_always_route_to_a4_without_models(self) -> None:
        for mode in ("conservative", "balanced", "autonomous"):
            d1 = classify_autonomy_decision(
                decision_type="technical_choice",
                risk_level="high",
                side_effect_level="destructive",
                autonomy_mode=mode,
                independent_subtasks=3,
            )
            self.assertEqual(d1.level, "A4")
            self.assertEqual(d1.deliberation_level, "D0")
            self.assertTrue(d1.requires_user_confirmation)
            self.assertTrue(d1.should_skip_model_escalation)
            self.assertFalse(d1.continue_non_blocked_work)
            self.assertEqual(d1.parallel_work_status, "pending_verification")
            self.assertEqual(d1.authorization_status, "missing")

            d1_verified_parallel = classify_autonomy_decision(
                decision_type="technical_choice",
                risk_level="high",
                side_effect_level="destructive",
                autonomy_mode=mode,
                independent_subtasks=3,
                subtasks_disjoint=True,
                unblocked_subtasks_authorized=True,
            )
            self.assertEqual(d1_verified_parallel.level, "A4")
            self.assertTrue(d1_verified_parallel.continue_non_blocked_work)
            self.assertEqual(d1_verified_parallel.parallel_work_status, "eligible")

            d2 = classify_autonomy_decision(
                decision_type="authorization",
                requires_authorization=True,
                has_authorization=False,
                autonomy_mode=mode,
            )
            self.assertEqual(d2.level, "A4")
            self.assertTrue(d2.should_skip_model_escalation)
            self.assertEqual(d2.authorization_status, "missing")

            # Fail-closed default: omitting has_authorization must still block at A4.
            d3 = classify_autonomy_decision(
                decision_type="technical_choice",
                requires_authorization=True,
                autonomy_mode=mode,
            )
            self.assertEqual(d3.level, "A4")
            self.assertTrue(d3.requires_user_confirmation)
            self.assertEqual(d3.authorization_status, "missing")

    def test_authorization_scope_verification_and_task_metadata(self) -> None:
        # Claiming has_authorization=True without verified scope must still stay A4.
        unverified = classify_autonomy_decision(
            decision_type="technical_choice",
            side_effect_level="external_write",
            has_authorization=True,
            authorization_scope_verified=False,
            autonomy_mode="autonomous",
        )
        self.assertEqual(unverified.level, "A4")
        self.assertEqual(unverified.authorization_status, "scope_unverified")

        # Verified scope allows proceeding to normal technical risk/uncertainty evaluation.
        verified_low = classify_autonomy_decision(
            decision_type="technical_choice",
            risk_level="low",
            reversible=True,
            side_effect_level="external_write",
            has_authorization=True,
            authorization_scope_verified=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(verified_low.level, "A1")
        self.assertFalse(verified_low.requires_user_confirmation)
        self.assertEqual(verified_low.authorization_status, "verified")

        verified_uncertain = classify_autonomy_decision(
            decision_type="technical_choice",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            side_effect_level="destructive",
            has_authorization=True,
            authorization_scope_verified=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(verified_uncertain.level, "A3")
        self.assertEqual(verified_uncertain.authorization_status, "verified")

        task_unauth = TaskSpec(
            task_id="t-ext-noauth",
            task_class="standard_bugfix",
            side_effect_level="external_write",
            metadata={"has_authorization": True},
        )
        self.assertEqual(decide_autonomy_for_task(task_unauth).level, "A4")

        task_verified = TaskSpec(
            task_id="t-ext-ok",
            task_class="standard_bugfix",
            risk_level="low",
            reversible=True,
            side_effect_level="external_write",
            metadata={"has_authorization": True, "authorization_scope_verified": True},
        )
        dec_ok = decide_autonomy_for_task(task_verified, {"autonomy_mode": "autonomous"})
        self.assertEqual(dec_ok.level, "A1")
        self.assertEqual(dec_ok.authorization_status, "verified")

        # Parallel work must stay blocked if disjointness or authorization is explicitly False.
        blocked_parallel = classify_autonomy_decision(
            decision_type="authorization",
            independent_subtasks=3,
            subtasks_disjoint=False,
            unblocked_subtasks_authorized=True,
        )
        self.assertFalse(blocked_parallel.continue_non_blocked_work)
        self.assertEqual(blocked_parallel.parallel_work_status, "blocked")

    def test_deterministic_check_always_routes_to_a0(self) -> None:
        d = classify_autonomy_decision(
            decision_type="technical_choice",
            risk_level="high",
            deterministic_check_sufficient=True,
            material_uncertainty=True,
            autonomy_mode="conservative",
        )
        self.assertEqual(d.level, "A0")
        self.assertEqual(d.deliberation_level, "D0")
        self.assertFalse(d.requires_user_confirmation)
        self.assertTrue(d.should_skip_model_escalation)

    def test_business_rule_and_missing_intent_go_straight_to_a4(self) -> None:
        biz = classify_autonomy_decision(
            decision_type="business_rule",
            risk_level="medium",
            has_business_doc_evidence=False,
            deterministic_check_sufficient=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(biz.level, "A4")
        self.assertTrue(biz.should_skip_model_escalation)

        amb = classify_autonomy_decision(
            decision_type="requirement_ambiguity",
            risk_level="low",
            has_project_convention=False,
            has_business_doc_evidence=False,
            deterministic_check_sufficient=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(amb.level, "A4")

        conv = classify_autonomy_decision(
            decision_type="requirement_ambiguity",
            risk_level="low",
            reversible=True,
            has_project_convention=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(conv.level, "A1")
        self.assertFalse(conv.requires_user_confirmation)

    def test_uncertainty_and_architecture_tradeoffs_route_to_a2_and_a3(self) -> None:
        rev = classify_autonomy_decision(
            decision_type="technical_choice",
            risk_level="medium",
            reversible=True,
            material_uncertainty=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(rev.level, "A2")
        self.assertEqual(rev.deliberation_level, "D1")
        self.assertEqual(rev.recommended_roles, ["reviewer"])
        self.assertFalse(rev.requires_user_confirmation)
        self.assertIn("Independent check", rev.prompt_template)

        arch = classify_autonomy_decision(
            decision_type="architecture_tradeoff",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            existing_disagreement=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(arch.level, "A3")
        self.assertEqual(arch.deliberation_level, "D3")
        self.assertEqual(arch.recommended_roles, ["reviewer", "critic"])
        self.assertFalse(arch.requires_user_confirmation)

        arch_cons = classify_autonomy_decision(
            decision_type="architecture_tradeoff",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            autonomy_mode="conservative",
        )
        self.assertEqual(arch_cons.level, "A3")
        self.assertTrue(arch_cons.requires_user_confirmation)

    def test_policy_validation_and_routing_snapshot(self) -> None:
        pol = load_default_policy()
        pol["tunable"]["autonomy_mode"] = "autonomous"
        self.assertEqual(validate_policy(pol), [])

        bad = load_default_policy()
        bad["tunable"]["autonomy_mode"] = "reckless"
        self.assertTrue(validate_policy(bad))

        task = TaskSpec(
            task_id="t-snap",
            task_class="arch_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
        )
        dec = route_task(task, pol, available_models=["p1/a", "p2/b"])
        self.assertEqual(dec.decision_snapshot["autonomy"]["level"], "A3")
        self.assertEqual(dec.decision_snapshot["autonomy"]["autonomy_mode"], "autonomous")

        auto = decide_autonomy_for_task(task, pol["tunable"], deliberation_level="D2")
        self.assertEqual(auto.deliberation_level, "D2")

    def test_deliberation_alignment_guardrails_and_slot_integrity(self) -> None:
        # arch_decision with high/irreversible/disagreement matches deliberation.py (D2, not D3).
        arch_task = TaskSpec(
            task_id="t-arch-dis",
            task_class="arch_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            existing_disagreement=True,
        )
        plan_arch = decide_deliberation_level(arch_task)
        auto_arch = decide_autonomy_for_task(arch_task, {"autonomy_mode": "autonomous"})
        self.assertEqual(plan_arch.level, "D2")
        self.assertEqual(auto_arch.deliberation_level, plan_arch.level)
        self.assertEqual(auto_arch.recommended_roles, plan_arch.roles)

        # high_impact_decision with high/irreversible/disagreement escalates to D3.
        hi_task = TaskSpec(
            task_id="t-hi-dis",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            existing_disagreement=True,
        )
        plan_hi = decide_deliberation_level(hi_task)
        auto_hi = decide_autonomy_for_task(hi_task, {"autonomy_mode": "autonomous"})
        self.assertEqual(plan_hi.level, "D3")
        self.assertEqual(auto_hi.deliberation_level, "D3")

        # conflict_resolution uses reviewer + verifier.
        conf_task = TaskSpec(
            task_id="t-conf",
            task_class="conflict_resolution",
            risk_level="medium",
            deterministic_check_sufficient=False,
        )
        plan_conf = decide_deliberation_level(conf_task)
        auto_conf = decide_autonomy_for_task(conf_task, {"autonomy_mode": "autonomous"})
        self.assertEqual(auto_conf.recommended_roles, plan_conf.roles)
        self.assertEqual(auto_conf.recommended_roles, ["reviewer", "verifier"])

        # Guardrail high_impact_irreversible_triggers_d2=False downgrades to D1/A2.
        no_d2 = decide_autonomy_for_task(
            TaskSpec(
                task_id="t-no-d2",
                task_class="standard_bugfix",
                risk_level="high",
                reversible=False,
                material_uncertainty=True,
            ),
            {"autonomy_mode": "autonomous"},
            frozen_guardrails={"high_impact_irreversible_triggers_d2": False},
        )
        self.assertEqual(no_d2.deliberation_level, "D1")
        self.assertEqual(no_d2.level, "A2")

        # Overriding deliberation_level updates level, roles, and reason (except A4).
        low_task = TaskSpec(task_id="t-ovr", task_class="standard_bugfix", risk_level="low", reversible=True)
        synced = decide_autonomy_for_task(
            low_task, {"autonomy_mode": "autonomous"}, deliberation_level="D2", deliberation_roles=["reviewer", "verifier"]
        )
        self.assertEqual(synced.level, "A3")
        self.assertEqual(synced.deliberation_level, "D2")
        self.assertEqual(synced.recommended_roles, ["reviewer", "verifier"])
        self.assertIn("D2", synced.reason)

        a4_task = TaskSpec(task_id="t-a4-keep", task_class="standard_bugfix", side_effect_level="destructive")
        kept = decide_autonomy_for_task(a4_task, {"autonomy_mode": "autonomous"}, deliberation_level="D3")
        self.assertEqual(kept.level, "A4")
        self.assertEqual(kept.deliberation_level, "D0")

        # Partial slot assignment must preserve role positions instead of shifting model to wrong role.
        pol = load_default_policy()
        pol["tunable"]["role_denylist"] = {"p1/only-verifier": ["reviewer"]}
        selected, slots, _excl, _probs, _exp, _warns = _select_models_with_slots(
            roles=["reviewer", "verifier"],
            candidates=["p1/only-verifier"],
            profiles={},
            task=conf_task,
            policy=pol,
            rng_seed=7,
            deliberation_level="D2",
        )
        self.assertEqual(selected, ["p1/only-verifier"])
        self.assertEqual(slots, [None, "p1/only-verifier"])

        routed = route_task(conf_task, pol, available_models=["p1/only-verifier"])
        self.assertEqual(routed.decision_snapshot["role_assignments"], [["reviewer", None], ["verifier", "p1/only-verifier"]])
        self.assertTrue(any("Incomplete role assignment" in w for w in routed.warnings))

    def test_route_gate_precedes_fast_path_and_model_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for cls in ("simple_qa", "standard_bugfix"):
                for meta in ({"requires_authorization": True}, {"decision_type": "business_rule"},
                             {"decision_type": "requirement_ambiguity"}):
                    task = TaskSpec(task_id="gate", task_class=cls, metadata=meta,
                                    deterministic_check_sufficient=True)
                    code, out = _run_cli("--data-dir", tmp, "route", "--models", "p/a,p/b",
                                         "--input", json.dumps(task.to_dict()))
                    self.assertEqual(code, 2, out)
                    self.assertEqual(out["execution_path"], "blocked")
                    self.assertFalse(out["execution_allowed"])
                    self.assertTrue(out["requires_authorization"])
                    self.assertEqual(out["selected_models"], [])
                    gate = out["decision_snapshot"]["autonomy"]
                    self.assertEqual(gate["level"], "A4")
                    self.assertEqual(gate["decision_type"], meta.get("decision_type", "factual_check"))

                    code_plan, out_plan = _run_cli(
                        "--data-dir", tmp, "plan-deliberation", "--input", json.dumps(task.to_dict())
                    )
                    self.assertEqual(code_plan, 2)
                    self.assertTrue(out_plan["blocked"])
                    self.assertEqual(out_plan["plan"]["level"], "D0")
                    self.assertEqual(out_plan["plan"]["roles"], [])

                    code_wf, out_wf = _run_cli(
                        "--data-dir", tmp, "workflow", "start", "--input", json.dumps(task.to_dict())
                    )
                    self.assertEqual(code_wf, 2)
                    self.assertEqual(out_wf["error"], "AutonomyGateBlocked")

                    code_dec, out_dec = _run_cli(
                        "--data-dir", tmp, "autonomy", "decide", "--input", json.dumps({
                            "task_class": cls, **meta,
                            "deterministic_check_sufficient": True,
                        })
                    )
                    self.assertEqual(code_dec, 2)
                    self.assertEqual(out_dec["level"], "A4")
                    self.assertFalse(out_dec["execution_allowed"])

    def test_autonomy_record_upsert_updates_interruption_and_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Ledger(Path(tmp) / "ledger.sqlite3") as ledger:
                ledger.record_autonomy_decision({
                    "decision_id": "upsert-1", "decision_type": "technical_choice",
                    "autonomy_level": "A2", "decision_source": "independent_review",
                    "user_interruption": True, "outcome": "unverified",
                    "model_ids": ["p/model-a"], "notes": "before review",
                })
                ledger.record_autonomy_decision({
                    "decision_id": "upsert-1", "decision_type": "technical_choice",
                    "autonomy_level": "A2", "decision_source": "independent_review",
                    "user_interruption": "false", "verification_type": "deterministic",
                    "outcome": "pass",
                })
                rows = ledger.list_autonomy_decisions()
                self.assertEqual(len(rows), 1)
                self.assertFalse(rows[0]["user_interruption"])
                self.assertEqual(rows[0]["outcome"], "pass")
                self.assertEqual(rows[0]["model_ids"], ["p/model-a"])

    def test_panel_completeness_and_d0(self) -> None:
        policy = load_default_policy()
        task = TaskSpec(task_id="arch", task_class="arch_decision", risk_level="low")
        direct = route_task(task, policy, available_models=["p/a"])
        self.assertEqual(direct.decision_snapshot["autonomy"]["deliberation_level"], "D0")
        self.assertEqual(direct.roles, [])
        self.assertTrue(direct.execution_allowed)
        task.risk_level = "medium"
        for models in ([], ["p/a"], ["p/a", "p/a"], ["p/a", "q/b"]):
            routed = route_task(task, policy, available_models=models)
            self.assertEqual(routed.deliberation_level, "D2")
            self.assertEqual(routed.execution_allowed, len(set(models)) == 2)
            self.assertFalse(routed.requires_authorization)
            if not routed.execution_allowed:
                self.assertEqual(routed.selected_models, [])
                self.assertEqual(routed.execution_path, "blocked")

    def test_ledger_evolution_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ledger.sqlite3"
            active_path = root / "policies" / "active.json"
            snaps_dir = root / "snapshots"
            base = load_default_policy()
            base["version"] = "v1-base"
            base["status"] = "active"
            with Ledger(db_path) as ledger:
                ledger.save_policy_version("v1-base", None, "active", base)
                ledger.log_audit("policy_activated", "info", "init", payload={"version": "v1-base"})

                updated = update_policy_autonomy_mode(
                    ledger,
                    autonomy_mode="autonomous",
                    new_version="v2-auto",
                    active_path=active_path,
                    snapshots_dir=snaps_dir,
                    description="enable autonomous mode",
                )
                self.assertEqual(updated["tunable"]["autonomy_mode"], "autonomous")
                auth = ledger.get_authoritative_policy()
                self.assertIsNotNone(auth)
                self.assertEqual(auth["version"], "v2-auto")
                self.assertEqual(auth["policy"]["tunable"]["autonomy_mode"], "autonomous")

                with self.assertRaises(PolicyError):
                    update_policy_autonomy_mode(
                        ledger,
                        autonomy_mode="invalid",
                        new_version="v3-bad",
                        active_path=active_path,
                        snapshots_dir=snaps_dir,
                    )

                ledger.record_autonomy_decision({
                    "decision_id": "d1",
                    "task_id": "t1",
                    "decision_type": "technical_choice",
                    "autonomy_level": "A2",
                    "deliberation_level": "D1",
                    "autonomy_mode": "autonomous",
                    "decision_source": "independent_review",
                    "verification_type": "deterministic",
                    "outcome": "pass",
                    "user_override": False,
                    "model_ids": ["p1/reviewer"],
                })
                ledger.record_autonomy_decision({
                    "decision_id": "d2",
                    "task_id": "t2",
                    "decision_type": "authorization",
                    "autonomy_level": "A4",
                    "deliberation_level": "D0",
                    "autonomy_mode": "autonomous",
                    "decision_source": "human_confirmation",
                    "verification_type": "human",
                    "outcome": "pass",
                    "user_interruption": True,
                })
                stats = ledger.summarize_autonomy_decisions()
                self.assertEqual(stats["total_decisions"], 2)
                self.assertEqual(stats["total_available"], 2)
                self.assertFalse(stats["truncated"])
                self.assertEqual(stats["rework_rate_basis"], "proxy_partial_or_fail_outcome")
                self.assertEqual(stats["by_level"]["A2"], 1)
                self.assertEqual(stats["by_level"]["A4"], 1)
                self.assertEqual(stats["user_interruption_rate"], 0.5)
                self.assertEqual(stats["autonomous_success_rate"], 1.0)
                self.assertEqual(stats["user_override_rate"], 0.0)
                self.assertEqual(stats["unauthorized_action_count"], 0)

                # Truncation reporting when limit < total_available.
                trunc_stats = ledger.summarize_autonomy_decisions(limit=1)
                self.assertEqual(trunc_stats["total_decisions"], 1)
                self.assertEqual(trunc_stats["total_available"], 2)
                self.assertEqual(trunc_stats["window_limit"], 1)
                self.assertTrue(trunc_stats["truncated"])

                # Strict boolean parsing rejects truthy string coercion for "false".
                rec_false = ledger.record_autonomy_decision({
                    "decision_id": "d-bool-false",
                    "decision_type": "technical_choice",
                    "autonomy_level": "A1",
                    "decision_source": "main_agent",
                    "reversible": "false",
                    "user_interruption": "false",
                    "requires_authorization": "0",
                    "unauthorized_action": "no",
                })
                self.assertFalse(rec_false["user_interruption"])
                self.assertFalse(rec_false["unauthorized_action"])
                stored = [r for r in ledger.list_autonomy_decisions(limit=10) if r["decision_id"] == "d-bool-false"][0]
                self.assertFalse(stored["reversible"])
                self.assertFalse(stored["requires_authorization"])

                with self.assertRaises(ValueError):
                    ledger.record_autonomy_decision({
                        "decision_id": "d-bool-bad",
                        "decision_type": "technical_choice",
                        "autonomy_level": "A1",
                        "decision_source": "main_agent",
                        "user_interruption": "maybe",
                    })

                # Secret detection covers decision_id, task_id, and model_ids (not just notes).
                fake_sk = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
                for bad_field in (
                    {"decision_id": fake_sk},
                    {"task_id": fake_sk},
                    {"model_ids": [fake_sk]},
                    {"notes": fake_sk},
                ):
                    payload = {
                        "decision_type": "technical_choice",
                        "autonomy_level": "A1",
                        "decision_source": "main_agent",
                    }
                    payload.update(bad_field)
                    with self.assertRaises(SecretDetectedError):
                        ledger.record_autonomy_decision(payload)

    def test_cli_autonomy_flow_and_uninitialized_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Uninitialized read-only commands must work without creating a ledger.
            code, empty_stats = _run_cli("--data-dir", tmp, "autonomy", "stats")
            self.assertEqual(code, 0)
            self.assertEqual(empty_stats["total_decisions"], 0)

            code, dec = _run_cli(
                "--data-dir", tmp, "autonomy", "decide",
                "--models", "p1/a,p2/b",
                "--input", json.dumps({
                    "decision_type": "architecture_tradeoff",
                    "risk_level": "high",
                    "reversible": False,
                    "material_uncertainty": True,
                    "autonomy_mode": "autonomous",
                }),
            )
            self.assertEqual(code, 0)
            self.assertEqual(dec["level"], "A3")
            self.assertTrue(dec["suggested_models"])

            code, err = _run_cli(
                "--data-dir", tmp, "autonomy", "record",
                "--input", json.dumps({
                    "decision_type": "technical_choice",
                    "autonomy_level": "A1",
                    "decision_source": "main_agent",
                }),
            )
            self.assertEqual(code, 2)
            self.assertEqual(err["error"], "LedgerNotInitialized")

            # After init, set-autonomy-mode + record + stats work end-to-end.
            code, _ = _run_cli("--data-dir", tmp, "init")
            self.assertEqual(code, 0)
            code, upd = _run_cli(
                "--data-dir", tmp, "policy", "set-autonomy-mode",
                "--version", "v2-auto-cli",
                "--mode", "autonomous",
            )
            self.assertEqual(code, 0)
            self.assertEqual(upd["autonomy_mode"], "autonomous")

            code, rec = _run_cli(
                "--data-dir", tmp, "autonomy", "record",
                "--input", json.dumps({
                    "decision_id": "cli-d1",
                    "decision_type": "technical_choice",
                    "autonomy_level": "A1",
                    "decision_source": "main_agent",
                    "verification_type": "deterministic",
                    "outcome": "pass",
                }),
            )
            self.assertEqual(code, 0)
            self.assertEqual(rec["decision_id"], "cli-d1")
            # Default autonomy_mode must inherit active policy ("autonomous"), not hardcoded "balanced".
            self.assertEqual(rec["autonomy_mode"], "autonomous")

            # CLI autonomy decide fails closed when requires_authorization=true without has_authorization.
            code, dec_auth = _run_cli(
                "--data-dir", tmp, "autonomy", "decide",
                "--input", json.dumps({"requires_authorization": True}),
            )
            self.assertEqual(code, 2)
            self.assertEqual(dec_auth["level"], "A4")
            self.assertTrue(dec_auth["requires_user_confirmation"])
            self.assertFalse(dec_auth["execution_allowed"])

            # CLI autonomy decide respects role_denylist partial assignment without shifting roles.
            code, _ = _run_cli(
                "--data-dir", tmp, "policy", "set-role-denylist",
                "--version", "v3-deny",
                "--denylist", json.dumps({"p1/only-verifier": ["reviewer"]}),
            )
            self.assertEqual(code, 0)
            # Partial panel must exit 2 with execution_allowed False.
            code, dec_partial = _run_cli(
                "--data-dir", tmp, "autonomy", "decide",
                "--models", "p1/only-verifier",
                "--input", json.dumps({
                    "task_class": "conflict_resolution",
                    "decision_type": "technical_choice",
                    "risk_level": "medium",
                    "existing_disagreement": True,
                }),
            )
            self.assertEqual(code, 2)
            self.assertEqual(dec_partial["recommended_roles"], ["reviewer", "verifier"])
            self.assertFalse(dec_partial["execution_allowed"])
            self.assertEqual(dec_partial["suggested_models"], [])
            self.assertEqual(dec_partial["proposed_models"], [["verifier", "p1/only-verifier"]])
            self.assertEqual(dec_partial["unassigned_roles"], ["reviewer"])

            code, stats = _run_cli("--data-dir", tmp, "autonomy", "stats")
            self.assertEqual(code, 0)
            self.assertEqual(stats["total_decisions"], 1)
            self.assertEqual(stats["autonomous_success_rate"], 1.0)

    def test_build_autonomy_stats_empty_and_unauthorized_counter(self) -> None:
        empty = build_autonomy_stats([])
        self.assertEqual(empty["total_decisions"], 0)
        self.assertIsNone(empty["autonomous_success_rate"])
        flagged = build_autonomy_stats([
            {"autonomy_level": "A1", "unauthorized_action": True, "outcome": "fail", "verification_type": "human"}
        ])
        self.assertEqual(flagged["unauthorized_action_count"], 1)
        self.assertEqual(flagged["autonomous_success_rate"], 0.0)
        self.assertEqual(flagged["rework_rate"], 1.0)


    def test_production_scope_gate_blocks_broad_or_self_attested_approval(self) -> None:
        # Production marker must trigger auth gate even if mislabeled reversible_write / read_only.
        for side in ("read_only", "reversible_write"):
            d = classify_autonomy_decision(
                side_effect_level=side,
                risk_level="low",
                target_environment="production",
                has_authorization=False,
            )
            self.assertEqual(d.level, "A4")
            self.assertEqual(d.authorization_status, "missing")
            self.assertTrue(d.requires_user_confirmation)
            self.assertEqual(d.recommended_roles, [])

        # Production action kinds trigger gate and derive required_scope if omitted.
        d_kind = classify_autonomy_decision(
            side_effect_level="reversible_write",
            action_kinds=["git_push", "db_migration"],
            has_authorization=True,
            authorization_scope_verified=True,
            authorized_scope=["git_push"],
        )
        self.assertEqual(d_kind.level, "A4")
        self.assertEqual(d_kind.authorization_status, "scope_unverified")
        self.assertIn("db_migration", d_kind.reason)

        # Broad instruction ("更新部署") with self-attested scope_verified=True cannot extend to db_migration.
        d_broad = classify_autonomy_decision(
            side_effect_level="reversible_write",
            target_environment="prod",
            production_impact=True,
            required_scope=["git_push", "db_migration", "service_restart"],
            authorized_scope=["git_push"],
            has_authorization=True,
            authorization_scope_verified=True,
            autonomy_mode="autonomous",
        )
        self.assertEqual(d_broad.level, "A4")
        self.assertEqual(d_broad.authorization_status, "scope_unverified")
        self.assertIn("db_migration", d_broad.reason)

        # Exact item-level scope coverage allows passing the P0 auth gate.
        d_exact = classify_autonomy_decision(
            side_effect_level="external_write",
            risk_level="low",
            reversible=True,
            target_environment="production",
            required_scope=["git_push", "db_migration", "service_restart"],
            authorized_scope=["git_push", "db_migration", "service_restart", "skill_sync"],
            has_authorization=True,
            authorization_scope_verified=True,
            autonomy_mode="autonomous",
        )
        self.assertNotEqual(d_exact.level, "A4")
        self.assertEqual(d_exact.authorization_status, "verified")

        # Missing authorized_scope is fail-closed when required_scope is non-empty.
        d_no_auth_scope = classify_autonomy_decision(
            target_environment="production",
            required_scope=["db_migration"],
            has_authorization=True,
            authorization_scope_verified=True,
        )
        self.assertEqual(d_no_auth_scope.level, "A4")
        self.assertEqual(d_no_auth_scope.authorization_status, "scope_unverified")

        # String "false" must not enable production_impact or bypass strict booleans.
        d_false_str = classify_autonomy_decision(
            side_effect_level="read_only",
            risk_level="low",
            production_impact="false",
            has_authorization="false",
            autonomy_mode="autonomous",
        )
        self.assertNotEqual(d_false_str.level, "A4")

        # Non-production required_scope mismatch still fails closed when authorization gate applies.
        d_nonprod_scope = classify_autonomy_decision(
            side_effect_level="external_write",
            has_authorization=True,
            authorization_scope_verified=True,
            required_scope=["repo_a_push"],
            authorized_scope=["repo_b_push"],
        )
        self.assertEqual(d_nonprod_scope.level, "A4")
        self.assertEqual(d_nonprod_scope.authorization_status, "scope_unverified")

    def test_production_scope_gate_propagates_through_task_metadata_and_cli(self) -> None:
        task = TaskSpec(
            task_id="prod-scope-gate",
            task_class="standard_bugfix",
            risk_level="low",
            reversible=True,
            side_effect_level="reversible_write",
            metadata={
                "target_environment": "production",
                "action_kinds": ["db_migration", "service_restart"],
                "has_authorization": True,
                "authorization_scope_verified": True,
                "authorized_scope": ["git_push"],
            },
        )
        self.assertEqual(decide_autonomy_for_task(task).level, "A4")

        with tempfile.TemporaryDirectory() as tmp:
            task_payload = json.dumps({
                "task_id": "prod-scope-cli",
                "task_class": "standard_bugfix",
                "risk_level": "low",
                "reversible": True,
                "side_effect_level": "reversible_write",
                "metadata": task.metadata,
            })
            for argv in (
                ["--data-dir", tmp, "route", "--input", task_payload],
                ["--data-dir", tmp, "plan-deliberation", "--input", task_payload],
                ["--data-dir", tmp, "workflow", "start", "--input", task_payload],
            ):
                code, out = _run_cli(*argv)
                self.assertEqual(code, 2, msg=f"argv={argv[:3]} out={out}")

            code, out = _run_cli(
                "--data-dir", tmp, "autonomy", "decide",
                "--input", json.dumps({
                    "side_effect_level": "reversible_write",
                    "target_environment": "production",
                    "required_scope": ["git_push", "db_migration"],
                    "authorized_scope": ["git_push"],
                    "has_authorization": True,
                    "authorization_scope_verified": True,
                }),
            )
            self.assertEqual(code, 2)
            self.assertFalse(out["execution_allowed"])
            self.assertEqual(out["authorization_status"], "scope_unverified")


if __name__ == "__main__":
    unittest.main()
