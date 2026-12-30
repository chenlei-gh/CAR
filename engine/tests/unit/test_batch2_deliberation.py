from __future__ import annotations

import unittest

from cost_aware_router.decision import evaluate_collaboration_voi
from cost_aware_router.deliberation import (
    classify_disagreement,
    validate_subtasks_proposal,
)
from cost_aware_router.models import TaskSpec


class TestBatch2Deliberation(unittest.TestCase):
    def test_collaboration_schemes_align_with_deliberation_levels(self) -> None:
        cases = [
            (
                "A",
                TaskSpec(task_id="a", task_class="standard_bugfix"),
                "A",
                "D0",
            ),
            (
                "B",
                TaskSpec(
                    task_id="b",
                    task_class="simple_edit",
                    deterministic_check_sufficient=True,
                ),
                "B",
                "D0",
            ),
            (
                "C",
                TaskSpec(
                    task_id="c",
                    task_class="standard_bugfix",
                    risk_level="medium",
                ),
                "C",
                "D1",
            ),
            (
                "D2",
                TaskSpec(
                    task_id="d2",
                    task_class="high_impact_decision",
                    material_uncertainty=True,
                ),
                "D",
                "D2",
            ),
            (
                "D3",
                TaskSpec(
                    task_id="d3",
                    task_class="high_impact_decision",
                    existing_disagreement=True,
                ),
                "D",
                "D3",
            ),
            (
                "E2",
                TaskSpec(
                    task_id="e2",
                    task_class="standard_bugfix",
                    side_effect_level="destructive",
                ),
                "E",
                "D2",
            ),
            (
                "E3",
                TaskSpec(
                    task_id="e3",
                    task_class="high_impact_decision",
                    existing_disagreement=True,
                    side_effect_level="destructive",
                ),
                "E",
                "D3",
            ),
        ]

        for name, task, expected_scheme, expected_level in cases:
            with self.subTest(case=name):
                result = evaluate_collaboration_voi(task)
                self.assertEqual(result["recommended_scheme"], expected_scheme)
                self.assertEqual(result["aligned_deliberation_level"], expected_level)
                self.assertIn("Scheme A/B", result["alignment_note"])
                self.assertIn("Scheme E", result["alignment_note"])
                self.assertIn("explicit human approval", result["alignment_note"])

    def test_factual_conflict_precedes_keyword_markers(self) -> None:
        proposals = [
            {
                "recommended_option": "Keep the index",
                "minimal_first_step": "Run EXPLAIN",
                "first_step_safe_and_reversible": True,
                "biggest_risk": "risk tolerance",
                "evidence": [{"origin_id": "query-plan", "stance": "support"}],
            },
            {
                "recommended_option": "Drop the index",
                "minimal_first_step": "Measure write amplification",
                "first_step_safe_and_reversible": True,
                "biggest_risk": "business priority",
                "evidence": [{"origin_id": "query-plan", "stance": "refute"}],
            },
        ]

        result = classify_disagreement(proposals)

        self.assertEqual(result["disagreement_type"], "factual")
        self.assertEqual(result["classification_source"], "evidence_conflict")
        self.assertTrue(result["requires_tool_verification"])
        self.assertFalse(result["needs_semantic_review"])

    def test_action_convergence_precedes_keyword_markers(self) -> None:
        proposals = [
            {
                "recommended_option": "Microservices",
                "minimal_first_step": "Measure current module boundaries",
                "first_step_safe_and_reversible": True,
                "biggest_risk": "risk preference",
            },
            {
                "recommended_option": "Modular monolith",
                "minimal_first_step": "measure current module boundaries",
                "first_step_safe_and_reversible": True,
                "biggest_risk": "cost vs speed",
            },
        ]

        result = classify_disagreement(proposals)

        self.assertEqual(result["disagreement_type"], "fake_disagreement")
        self.assertEqual(result["classification_source"], "action_convergence")
        self.assertFalse(result["escalate_to_user"])
        self.assertFalse(result["needs_semantic_review"])

    def test_explicit_ai_hints_take_priority_over_other_classifiers(self) -> None:
        cases = {
            "factual": "factual",
            "assumption": "assumption",
            "design_tradeoff": "design_tradeoff",
            "goal_or_risk_preference": "goal_or_risk_preference",
            "preference": "goal_or_risk_preference",
            "fake_disagreement": "fake_disagreement",
        }

        for hint, expected_type in cases.items():
            with self.subTest(hint=hint):
                proposals = [
                    {
                        "recommended_option": "Option A",
                        "disagreement_hint": hint,
                        "minimal_first_step": "Inspect locally",
                        "first_step_safe_and_reversible": True,
                        "biggest_risk": "risk tolerance",
                        "evidence": [{"origin_id": "shared", "stance": "support"}],
                    },
                    {
                        "recommended_option": "Option B",
                        "minimal_first_step": "inspect locally",
                        "first_step_safe_and_reversible": True,
                        "biggest_risk": "business priority",
                        "evidence": [{"origin_id": "shared", "stance": "oppose"}],
                    },
                ]

                result = classify_disagreement(proposals)

                self.assertEqual(result["disagreement_type"], expected_type)
                self.assertEqual(result["classification_source"], "explicit_ai_hint")
                self.assertFalse(result["needs_semantic_review"])

    def test_keyword_match_requires_semantic_review(self) -> None:
        proposals = [
            {
                "recommended_option": "Ship now",
                "minimal_first_step": "Prepare a release candidate",
                "first_step_safe_and_reversible": True,
                "biggest_risk": "risk tolerance differs",
            },
            {
                "recommended_option": "Delay launch",
                "minimal_first_step": "Run a migration rehearsal",
                "first_step_safe_and_reversible": True,
            },
        ]

        result = classify_disagreement(proposals)

        self.assertEqual(result["disagreement_type"], "goal_or_risk_preference")
        self.assertEqual(result["classification_source"], "keyword_marker_heuristic")
        self.assertTrue(result["needs_semantic_review"])
        reasons = " ".join(result["reasons"]).lower()
        self.assertIn("heuristic", reasons)
        self.assertIn("semantic review", reasons)

    def test_assumption_and_default_classification_sources(self) -> None:
        base = [
            {
                "recommended_option": "Option A",
                "minimal_first_step": "Step A",
                "first_step_safe_and_reversible": True,
                "assumptions": ["premise one", "premise two"],
            },
            {
                "recommended_option": "Option B",
                "minimal_first_step": "Step B",
                "first_step_safe_and_reversible": True,
                "assumptions": ["different premise", "another premise"],
            },
        ]
        assumption_result = classify_disagreement(base)
        self.assertEqual(assumption_result["disagreement_type"], "assumption")
        self.assertEqual(assumption_result["classification_source"], "assumption_overlap")
        self.assertFalse(assumption_result["needs_semantic_review"])

        base[1]["assumptions"] = list(base[0]["assumptions"])
        default_result = classify_disagreement(base)
        self.assertEqual(default_result["disagreement_type"], "design_tradeoff")
        self.assertEqual(default_result["classification_source"], "default_tradeoff")
        self.assertFalse(default_result["needs_semantic_review"])

    def test_validate_subtasks_proposal_accepts_lightweight_valid_schema(self) -> None:
        subtasks = [
            {"id": "research", "goal": "Inspect routing", "scope": "engine/src"},
            {"goal": "Implement the change", "scope": "engine/tests"},
        ]

        self.assertEqual(validate_subtasks_proposal(subtasks), [])

    def test_validate_subtasks_proposal_rejects_invalid_containers_and_entries(self) -> None:
        for candidate in (None, {}, "subtasks", []):
            with self.subTest(candidate=candidate):
                self.assertTrue(validate_subtasks_proposal(candidate))

        errors = validate_subtasks_proposal(
            [
                "not a dict",
                {"id": "empty-goal", "goal": " ", "scope": "engine/src"},
                {"id": "missing-scope", "goal": "Implement"},
                {"id": " ", "goal": "Review", "scope": "engine/tests"},
            ]
        )
        joined = " ".join(errors)
        self.assertIn("subtasks[0] must be a dict", joined)
        self.assertIn("subtasks[1].goal", joined)
        self.assertIn("subtasks[2].scope", joined)
        self.assertIn("subtasks[3].id", joined)

    def test_validate_subtasks_proposal_rejects_duplicate_ids(self) -> None:
        errors = validate_subtasks_proposal(
            [
                {"id": "same", "goal": "First", "scope": "one"},
                {"id": " same ", "goal": "Second", "scope": "two"},
            ]
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("duplicates 'same'", errors[0])


if __name__ == "__main__":
    unittest.main()
