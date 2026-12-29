from __future__ import annotations

import unittest

from cost_aware_router.deliberation import (
    STATE_D0_SKIP,
    STATE_INIT,
    STATE_PHASE1,
    STATE_PHASE2,
    STATE_PHASE3,
    STATE_PHASE4,
    STATE_SYNTHESIS,
    STATE_TOOL_VERIFY,
    DeliberationStateMachine,
    ProtocolError,
    anonymize_proposals,
    arbitrate_evidence,
    decide_deliberation_level,
    deduplicate_evidence,
    evaluate_action_convergence,
    evaluate_consensus_change,
    validate_phase1_response,
    validate_phase3_response,
)
from cost_aware_router.models import EvidenceItem, TaskSpec


class TestDeliberationProtocol(unittest.TestCase):
    def test_state_machine_blocks_illegal_jump_and_extra_round_without_evidence(self) -> None:
        sm = DeliberationStateMachine(max_cross_exam_rounds=1, max_extra_rounds=1)
        with self.assertRaises(ProtocolError):
            sm.transition(STATE_PHASE3, "skip blind analysis")

        sm.transition(STATE_PHASE1, "start blind panel")
        sm.transition(STATE_PHASE2, "diff")
        sm.transition(STATE_PHASE3, "cross exam round 1")

        with self.assertRaises(ProtocolError):
            sm.transition(STATE_PHASE3, "repeat without evidence", has_new_evidence=False)

        sm.transition(STATE_PHASE3, "new counter-example", has_new_evidence=True)
        with self.assertRaises(ProtocolError):
            sm.transition(STATE_PHASE3, "over round cap", has_new_evidence=True)

        sm.transition(STATE_PHASE4, "arbitrate")
        sm.transition(STATE_SYNTHESIS, "done")
        self.assertEqual(sm.state, STATE_SYNTHESIS)

    def test_state_machine_allows_d0_and_tool_verify(self) -> None:
        sm = DeliberationStateMachine()
        sm.transition(STATE_D0_SKIP, "fast path")
        sm.transition(STATE_SYNTHESIS, "done")
        self.assertEqual(sm.state, STATE_SYNTHESIS)

        sm2 = DeliberationStateMachine()
        sm2.transition(STATE_TOOL_VERIFY, "factual check")
        sm2.transition(STATE_SYNTHESIS, "settled")
        self.assertEqual(sm2.state, STATE_SYNTHESIS)

    def test_d0_fix_high_impact_irreversible_without_disagreement_triggers_d2(self) -> None:
        task = TaskSpec(
            task_id="mig1",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            deterministic_check_sufficient=False,
            existing_disagreement=False,
        )
        plan = decide_deliberation_level(task)
        self.assertEqual(plan.level, "D2")
        self.assertEqual(plan.roles, ["reviewer", "critic"])

    def test_same_origin_dedup_protects_minority_p1_counter_example(self) -> None:
        items = [
            EvidenceItem("e1", "P3", "supports A", "docX", "origin:docX", "support", "m1", False),
            EvidenceItem("e2", "P6", "supports A", "blog citing docX", "origin:docX", "support", "m2", False),
            EvidenceItem("e3", "P6", "supports A", "docX copy", "ORIGIN:DOCX", "support", "m3", False),
            EvidenceItem("e4", "P1", "repro test fails A", "pytest output", "test:repro_1", "refute", "m4", True),
        ]
        dedup = deduplicate_evidence(items)
        self.assertEqual(dedup["raw_count"], 4)
        self.assertEqual(dedup["unique_origin_count"], 2)
        self.assertEqual(dedup["duplicates_collapsed"], 2)
        self.assertEqual(len(dedup["protected_minority_counter_examples"]), 1)

        verdict = arbitrate_evidence(items)
        self.assertEqual(verdict["outcome"], "refuted_by_verified_evidence")
        self.assertEqual(verdict["deciding_priority"], "P1")

    def test_action_convergence_short_circuits_strategic_disagreement(self) -> None:
        proposals = [
            {
                "recommended_option": "microservices",
                "minimal_first_step": "Define module boundaries and measure real traffic",
                "first_step_safe_and_reversible": True,
            },
            {
                "recommended_option": "modular monolith",
                "minimal_first_step": "define module boundaries and measure real traffic",
                "first_step_safe_and_reversible": True,
            },
        ]
        res = evaluate_action_convergence(proposals)
        self.assertTrue(res.action_converged)
        self.assertEqual(res.verdict, "accepted")
        self.assertEqual(res.basis, "action_convergence_deferred_strategic_dissent")
        self.assertEqual(len(res.preserved_dissent), 2)

    def test_consensus_rule_accepts_independent_convergence_rejects_sycophancy(self) -> None:
        self.assertEqual(
            evaluate_consensus_change("optA", "optA", "unchanged", "", independent_pass=True),
            "accepted_independent_convergence",
        )
        self.assertEqual(
            evaluate_consensus_change("optA", "optB", "new_evidence", "test:run_42"),
            "accepted_evidenced_revision",
        )
        self.assertEqual(
            evaluate_consensus_change("optA", "optB", "unchanged", ""),
            "rejected_unsupported_concession",
        )
        self.assertEqual(
            evaluate_consensus_change("optA", "optB", "sycophancy", ""),
            "rejected_unsupported_concession",
        )

    def test_anonymize_strips_model_identity_price_and_votes(self) -> None:
        anon = anonymize_proposals([
            {"model_id": "expensive-x", "price": 1.2, "votes": 3, "recommended_option": "A"},
            {"model": "cheap-y", "cost_usd": 0.01, "ranking": 2, "recommended_option": "B"},
        ])
        self.assertEqual(anon[0]["label"], "Proposal A")
        self.assertEqual(anon[1]["label"], "Proposal B")
        for row in anon:
            for forbidden in ("model", "model_id", "price", "cost_usd", "votes", "ranking"):
                self.assertNotIn(forbidden, row)

    def test_phase1_and_phase3_validation_layers(self) -> None:
        bad_p1 = {"recommended_option": "A"}
        rep1 = validate_phase1_response(bad_p1)
        self.assertFalse(rep1.valid_structural)
        self.assertFalse(rep1.valid_citation)

        good_p1 = {
            "recommended_option": "A",
            "evidence": [{"priority": "P2", "claim": "exists", "source": "a.py:1", "origin_id": "file:a.py"}],
            "assumptions": ["python 3.9"],
            "biggest_risk": "slow startup",
            "falsification_condition": "benchmark > 2s",
            "minimal_first_step": "run unit test",
        }
        self.assertTrue(validate_phase1_response(good_p1).overall_pass)

        # Position changed with unverified citation -> citation failure
        bad_p3 = {
            "objection_holds": True,
            "flawed_or_missing_assumption": "missed edge case",
            "position_changed": True,
            "change_basis": "new_evidence",
            "basis_reference": "origin:made_up",
            "revised_recommendation": "B",
        }
        rep3_bad = validate_phase3_response(bad_p3, known_origin_ids={"file:a.py"})
        self.assertTrue(rep3_bad.valid_structural)
        self.assertFalse(rep3_bad.valid_citation)

        # Structurally valid logic_error_found with sycophantic wording -> honest semantic flag
        suspicious_p3 = {
            "objection_holds": True,
            "flawed_or_missing_assumption": "assumed single writer",
            "position_changed": True,
            "change_basis": "logic_error_found",
            "basis_reference": "good point, I agree",
            "revised_recommendation": "B",
        }
        rep3_flag = validate_phase3_response(suspicious_p3)
        self.assertTrue(rep3_flag.overall_pass)
        self.assertTrue(rep3_flag.semantic_review_flag)
        self.assertEqual(rep3_flag.layer_status["semantic"], "needs_review")

    def test_phase3_rejects_string_boolean_bypass_and_unchanged_mismatch(self) -> None:
        string_bool_p3 = {
            "objection_holds": "false",
            "flawed_or_missing_assumption": "none",
            "position_changed": "true",
            "change_basis": "unchanged",
            "basis_reference": "",
            "revised_recommendation": "A",
        }
        rep_str = validate_phase3_response(string_bool_p3)
        self.assertFalse(rep_str.overall_pass)
        self.assertFalse(rep_str.valid_structural)

        mismatch_p3 = {
            "objection_holds": False,
            "flawed_or_missing_assumption": "none",
            "position_changed": False,
            "change_basis": "new_evidence",
            "basis_reference": "file:a.py",
            "revised_recommendation": "A",
        }
        rep_mis = validate_phase3_response(mismatch_p3, known_origin_ids={"file:a.py"})
        self.assertFalse(rep_mis.overall_pass)
        self.assertFalse(rep_mis.valid_structural)

        empty_rev_p3 = {
            "objection_holds": False,
            "flawed_or_missing_assumption": "none",
            "position_changed": False,
            "change_basis": "unchanged",
            "basis_reference": "",
            "revised_recommendation": "   ",
        }
        self.assertFalse(validate_phase3_response(empty_rev_p3).overall_pass)

    def test_action_convergence_fail_closed_and_tunable_short_circuit(self) -> None:
        # Missing explicit first_step_safe_and_reversible -> fail closed (must NOT short-circuit).
        unsafe_by_omission = [
            {"recommended_option": "A", "minimal_first_step": "run benchmark"},
            {"recommended_option": "B", "minimal_first_step": "run benchmark"},
        ]
        res_omit = evaluate_action_convergence(unsafe_by_omission)
        self.assertFalse(res_omit.action_converged)

        # Partial proposals missing minimal_first_step -> must NOT short-circuit.
        partial = [
            {
                "recommended_option": "A",
                "minimal_first_step": "run benchmark",
                "first_step_safe_and_reversible": True,
            },
            {
                "recommended_option": "B",
                "minimal_first_step": "",
                "first_step_safe_and_reversible": True,
            },
        ]
        self.assertFalse(evaluate_action_convergence(partial).action_converged)

        # Valid safe reversible convergence, disabled by tunable allow_short_circuit=False.
        valid_both = [
            {
                "recommended_option": "A",
                "minimal_first_step": "run benchmark",
                "first_step_safe_and_reversible": True,
            },
            {
                "recommended_option": "B",
                "minimal_first_step": "run benchmark",
                "first_step_safe_and_reversible": True,
            },
        ]
        res_disabled = evaluate_action_convergence(valid_both, allow_short_circuit=False)
        self.assertFalse(res_disabled.action_converged)
        self.assertEqual(res_disabled.verdict, "needs_verification")

    def test_frozen_guardrails_clamp_deliberation_round_caps(self) -> None:
        task = TaskSpec(
            task_id="cap1",
            task_class="high_impact_decision",
            risk_level="high",
            reversible=False,
            material_uncertainty=True,
            existing_disagreement=True,
        )
        plan = decide_deliberation_level(
            task,
            tunable={"max_cross_exam_rounds": 99, "max_extra_rounds": 99},
            frozen_guardrails={"max_cross_exam_rounds_cap": 1, "max_extra_rounds_cap": 1},
        )
        self.assertEqual(plan.level, "D3")
        self.assertEqual(plan.max_cross_exam_rounds, 1)
        self.assertEqual(plan.max_extra_rounds, 1)


if __name__ == "__main__":
    unittest.main()
