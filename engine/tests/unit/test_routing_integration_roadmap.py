from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from cost_aware_router import routing, scheduler
from cost_aware_router.cli import main as cli_main
from cost_aware_router.intelligence import (
    LIVEBENCH_CATEGORY_DIMENSIONS,
    IntelligenceStore,
    SWE_BENCH_LEADERBOARDS_URL,
    parse_livebench_release,
)
from cost_aware_router.ledger import Ledger
from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import load_default_policy, validate_policy


def _run_cli(argv: List[str]) -> tuple[int, Dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(argv)
    text = buf.getvalue().strip()
    return rc, json.loads(text) if text else {}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _base_policy(
    system_mode: str = "observe",
    scheduler_mode: str = "off",
    models: Dict[str, Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    pol = load_default_policy()
    pol["system_mode"] = system_mode
    pol["tunable"]["scheduler_mode"] = scheduler_mode
    pol["tunable"]["exploration_rate"] = 0.0
    pol["pricing"] = {
        "version": "roadmap-test-v1",
        "currency": "USD",
        "models": dict(models or {}),
    }
    return pol


def _price(in_rate: float, out_rate: float) -> Dict[str, Any]:
    return {"input_per_1m_usd": float(in_rate), "output_per_1m_usd": float(out_rate)}


def _cal_prof(mean: float, lower: float | None = None) -> Dict[str, Any]:
    lo = float(lower) if lower is not None else max(0.05, float(mean) - 0.05)
    return {
        "calibration_status": "calibrated",
        "effective_sample_size": 40.0,
        "verified_attribution_samples": 40,
        "drift_detected": False,
        "protocol_violation_rate": 0.0,
        "latency": {"effective_ms": 1000.0, "health": "healthy", "samples": 10},
        "by_role": {"researcher": {"bayesian_mean": float(mean), "credible_lower": lo}},
        "by_task_class": {"research": {"bayesian_mean": float(mean), "credible_lower": lo}},
    }


class TestRoutingIntegrationRoadmap(unittest.TestCase):
    def _temp_ledger(self, tmp: str) -> Ledger:
        lg = Ledger(Path(tmp) / "ledger.sqlite3")
        lg.__enter__()
        self.addCleanup(lg.__exit__, None, None, None)
        return lg

    def test_d0_weights_tier_price_and_narrow_trim(self) -> None:
        pol = _base_policy(system_mode="observe", scheduler_mode="off")
        tun = pol["tunable"]
        low = TaskSpec(task_id="w1", task_class="research", risk_level="low", reversible=True, mode="auto")
        self.assertEqual(
            scheduler.role_mode_weights_for("reviewer", low, "D0", tun),
            tun["mode_weights"]["auto"],
        )
        self.assertEqual(
            routing._role_mode_weights("reviewer", low, "D0", tun),
            tun["mode_weights"]["auto"],
        )
        self.assertEqual(
            scheduler.role_mode_weights_for("reviewer", low, "D2", tun),
            tun["mode_weights"]["quality"],
        )
        self.assertFalse(scheduler.is_core_deliberation_role("reviewer", "D0", low))
        high = TaskSpec(task_id="w2", task_class="research", risk_level="high", reversible=True)
        self.assertTrue(scheduler.is_core_deliberation_role("reviewer", "D0", high))
        self.assertTrue(scheduler.is_core_deliberation_role("reviewer", "D2", low))
        self.assertNotEqual(
            scheduler.tier_preference_for_role("reviewer", "D0", low)[0],
            "flagship",
        )

        econ_pol = _base_policy(system_mode="observe", scheduler_mode="off")
        task = TaskSpec(task_id="price-flip", task_class="research", risk_level="low", reversible=True, mode="economy")
        a, b = "vendor/cheap-a", "vendor/expensive-b"
        profs = {a: _cal_prof(0.80), b: _cal_prof(0.81)}
        econ_pol["pricing"]["models"] = {a: _price(1.0, 2.0), b: _price(50.0, 100.0)}
        sel1, _, _, _, _, _ = routing._select_models_with_slots(
            roles=["researcher"], candidates=[a, b], profiles=profs, task=task, policy=econ_pol,
            rng_seed=3, deliberation_level="D0",
        )
        self.assertEqual(sel1, [a], "D0 economy researcher must pick cheaper model instead of quality-prior order")
        econ_pol["pricing"]["models"] = {a: _price(50.0, 100.0), b: _price(1.0, 2.0)}
        sel2, _, _, _, _, _ = routing._select_models_with_slots(
            roles=["researcher"], candidates=[a, b], profiles=profs, task=task, policy=econ_pol,
            rng_seed=3, deliberation_level="D0",
        )
        self.assertEqual(sel2, [b], "Swapping prices must flip D0 economy selection")

        cb_det = TaskSpec(task_id="cb-det", task_class="complex_bugfix", risk_level="low", reversible=True, deterministic_check_sufficient=True)
        dec_det = routing.route_task(cb_det, pol, available_models=["m1", "m2"])
        self.assertEqual(dec_det.roles, [])
        self.assertTrue(dec_det.phase_plan["d0_review_trim"]["applied"])
        self.assertEqual([r for p in dec_det.phase_plan["phases"] for r in p["roles"]], dec_det.roles)

        cb_nodet = TaskSpec(task_id="cb-nodet", task_class="complex_bugfix", risk_level="low", reversible=True, deterministic_check_sufficient=False)
        dec_nodet = routing.route_task(cb_nodet, pol, available_models=["m1", "m2"])
        self.assertEqual(dec_nodet.roles, ["reviewer"])
        self.assertFalse(dec_nodet.phase_plan["d0_review_trim"]["applied"])
        self.assertEqual([r for p in dec_nodet.phase_plan["phases"] for r in p["roles"]], dec_nodet.roles)

    def test_route_task_baseline_consumes_local_and_public_prior(self) -> None:
        pol = _base_policy(system_mode="observe", scheduler_mode="off", models={"m1": _price(1, 2), "m2": _price(1, 2)})
        task = TaskSpec(task_id="prior-local", task_class="research", risk_level="low", reversible=True, deterministic_check_sufficient=False)
        p_a = {m: _cal_prof(0.9 if m == "m1" else 0.4) for m in ("m1", "m2")}
        d1 = routing.route_task(task, pol, available_models=["m1", "m2"], capability_profiles=p_a)
        self.assertEqual(d1.selected_models, ["m1"])
        p_b = {m: _cal_prof(0.9 if m == "m2" else 0.4) for m in ("m1", "m2")}
        d2 = routing.route_task(task, pol, available_models=["m1", "m2"], capability_profiles=p_b)
        self.assertEqual(d2.selected_models, ["m2"])

        with tempfile.TemporaryDirectory() as tmp:
            lg = self._temp_ledger(tmp)
            store = lg.intelligence()
            for mid, score in (("m1", 96.0), ("m2", 35.0)):
                store.register_model(mid, discovered_from="manual", model_kind="local")
                store.import_benchmarks([
                    {
                        "model_id": mid, "source_name": "manual", "benchmark_name": "RoadmapBench",
                        "dimension": dim, "score": score, "score_scale": "0_100", "origin_id": f"rb-{mid}-{dim}",
                    }
                    for dim in ("overall", "reasoning")
                ])
            res_task = TaskSpec(task_id="prior-pub", task_class="research", risk_level="low", reversible=True, deterministic_check_sufficient=False)
            da = routing.route_task(res_task, pol, available_models=["m1", "m2"], ledger=lg, capability_profiles={}, rng_seed=5)
            self.assertEqual(da.selected_models[0], "m1", f"Baseline must use benchmark prior; got {da.selected_models}, warnings={da.warnings}")
            # Flip benchmark scores for a fresh pair of models so no local calls interfere.
            for mid, score in (("n1", 20.0), ("n2", 95.0)):
                store.register_model(mid, discovered_from="manual", model_kind="local")
                store.import_benchmarks([
                    {"model_id": mid, "source_name": "manual", "benchmark_name": "RoadmapBench",
                     "dimension": "reasoning", "score": score, "score_scale": "0_100", "origin_id": f"rb2-{mid}"}
                ])
            db = routing.route_task(res_task, pol, available_models=["n1", "n2"], ledger=lg, capability_profiles={}, rng_seed=5)
            self.assertEqual(db.selected_models[0], "n2", f"Baseline must flip with public prior; warnings={db.warnings}")

    def test_research_parallel_mentions_and_explicit_constraints(self) -> None:
        models = ["p/alpha-1", "q/beta-2", "r/gemini-x", "s/grok-y"]
        pol = _base_policy(
            system_mode="observe", scheduler_mode="off",
            models={m: _price(1 + i * 0.1, 2 + i * 0.1) for i, m in enumerate(models)},
        )
        task = TaskSpec(
            task_id="parallel-2", task_class="research", risk_level="low", reversible=True,
            deterministic_check_sufficient=False, independent_subtasks=2, mode="economy",
        )
        dec = routing.route_task(task, pol, available_models=models, rng_seed=9)
        self.assertEqual(dec.roles.count("researcher"), 2)
        self.assertEqual(len(dec.selected_models), 2)

        mentioned = TaskSpec(
            task_id="parallel-2", task_class="research", summary="Gemini 和 Grok 太贵了，不要用它们",
            risk_level="low", reversible=True, deterministic_check_sufficient=False,
            independent_subtasks=2, mode="economy",
        )
        dec_m = routing.route_task(mentioned, pol, available_models=models, rng_seed=9)
        self.assertEqual(dec_m.selected_models, dec.selected_models)
        self.assertEqual(dec_m.excluded_models, dec.excluded_models)
        self.assertEqual(dec_m.roles, dec.roles)

        constrained = TaskSpec(
            task_id="parallel-2c", task_class="research", risk_level="low", reversible=True,
            deterministic_check_sufficient=False, independent_subtasks=2, mode="economy",
            metadata={"model_constraints": {"exclude_models": [models[0]]}},
        )
        dec_c = routing.route_task(constrained, pol, available_models=models, rng_seed=9)
        self.assertNotIn(models[0], dec_c.selected_models)
        self.assertEqual(dec_c.excluded_models.get(models[0]), "explicit_model_constraint_excluded")

        conflict = TaskSpec(
            task_id="parallel-conflict", task_class="research", risk_level="low", reversible=True,
            deterministic_check_sufficient=False, independent_subtasks=1, mode="economy",
            metadata={"model_constraints": {
                "include_only_models": [models[0]],
                "pin_by_role": {"researcher": [models[1]]},
            }},
        )
        dec_conf = routing.route_task(conflict, pol, available_models=models, rng_seed=9)
        self.assertEqual(dec_conf.selected_models, [])
        self.assertEqual(dec_conf.decision_snapshot["role_assignments"], [["researcher", None]])

    def test_qualification_parity_across_entries(self) -> None:
        cands = ["local/ref-only", "local/priced", "local/no-price", "local/open", "local/denied", "local/cal-ok"]
        pol = _base_policy(
            system_mode="observe", scheduler_mode="shadow",
            models={"local/priced": _price(1, 2), "local/cal-ok": _price(10, 20)},
        )
        pol["tunable"]["role_denylist"] = {"local/denied": ["researcher"]}
        task = TaskSpec(
            task_id="qual-parity", task_class="research", risk_level="low", reversible=True,
            deterministic_check_sufficient=False, budget_mode="strict", task_budget_usd=5.0,
            max_input_tokens_per_call=10000, max_output_tokens_per_call=2000,
        )
        profs = {
            "local/ref-only": _cal_prof(0.9),
            "local/priced": _cal_prof(0.9),
            "local/no-price": _cal_prof(0.9),
            "local/open": {**_cal_prof(0.9), "latency": {"effective_ms": 1000, "health": "open", "samples": 5}},
            "local/denied": _cal_prof(0.9),
            "local/cal-ok": _cal_prof(0.9),
        }
        with tempfile.TemporaryDirectory() as tmp:
            lg = self._temp_ledger(tmp)
            store = lg.intelligence()
            store.register_model("local/ref-only", discovered_from="manual", model_kind="local")
            store.record_price_version(
                model_id="local/ref-only", track="reference", source_priority="P4", source_name="openrouter",
                input_per_1m_usd=1.0, output_per_1m_usd=2.0,
            )
            for mid in ("local/priced", "local/no-price", "local/open", "local/denied", "local/cal-ok"):
                store.register_model(mid, discovered_from="manual", model_kind="local")
            store.record_price_version(
                model_id="local/priced", track="channel", source_priority="P1", source_name="manual",
                input_per_1m_usd=1.0, output_per_1m_usd=2.0,
            )
            kind_map = store._model_kind_map()

            dec = routing.route_task(task, pol, available_models=cands, ledger=lg, capability_profiles=profs)
            self.assertEqual(dec.selected_models, ["local/priced"])
            self.assertEqual(dec.excluded_models.get("local/no-price"), "no_trusted_price_for_strict_budget")
            self.assertEqual(dec.excluded_models.get("local/open"), "health_open")
            self.assertEqual(dec.excluded_models.get("local/ref-only"), "no_trusted_price_for_strict_budget")

            plan_def = scheduler.plan_assignment(["researcher"], cands, profs, task, pol, rng_seed=1)
            plan_dl = scheduler.plan_assignment(
                ["researcher"], cands, profs, task, pol, rng_seed=1,
                kind_map=kind_map, deliberation_level="D0",
            )
            for plan in (plan_def, plan_dl):
                self.assertNotIn("local/open", plan["selected_models"])
                self.assertEqual(plan["excluded"].get("local/open"), "health_open")
                self.assertEqual(plan["excluded"].get("local/no-price"), "no_trusted_price_for_strict_budget")
            self.assertEqual(
                plan_dl["assignments"][0]["excluded_role_candidates"].get("local/denied"),
                "role_denied:researcher",
            )
            # Default direct caller still sees uncalibrated hard block on strict tasks (backward compat).
            high_strict = TaskSpec(
                task_id="qual-strict-high", task_class="research", risk_level="high", reversible=False,
                deterministic_check_sufficient=False, budget_mode="strict", task_budget_usd=5.0,
                max_input_tokens_per_call=10000, max_output_tokens_per_call=2000,
            )
            plan_uncal = scheduler.plan_assignment(
                ["researcher"], ["local/uncal"], {}, high_strict, _base_policy(models={"local/uncal": _price(1, 2)}), rng_seed=1,
            )
            self.assertEqual(plan_uncal["excluded"].get("local/uncal"), "uncalibrated_on_high_risk")
            self.assertIsNone(plan_uncal["selected_models"][0])

            rec = store.recommend_models(
                task_class="research", role="researcher", candidates=cands, policy=pol,
                available_models=cands, min_score=0.0, budget_mode="strict",
                risk_level="low", reversible=True, capability_profiles=profs,
            )
            self.assertEqual(rec["recommended"], "local/priced", f"rec={rec}")
            rec_excl = {e["model_id"]: e["reason"] for e in rec["excluded"]}
            self.assertEqual(rec_excl.get("local/open"), "health_open")
            self.assertEqual(rec_excl.get("local/no-price"), "no_trusted_price_for_strict_budget")
            self.assertEqual(rec_excl.get("local/denied"), "role_denylist:researcher")

    def test_coordination_batches_conflicts_and_determinism(self) -> None:
        pol = _base_policy(system_mode="observe", scheduler_mode="off")
        work_items = [
            {"id": "w1", "write_paths": ["src/a.py"], "shared_resources": ["build_dir"]},
            {"id": "w2", "read_paths": ["src/a.py"]},
            {"id": "w3", "write_paths": ["src/b.py"], "shared_resources": ["build_dir"]},
            {"id": "w4", "read_paths": ["docs/readme.md"]},
        ]
        task = TaskSpec(
            task_id="coord-1", task_class="research", risk_level="low", reversible=True,
            deterministic_check_sufficient=False, independent_subtasks=4,
            metadata={"work_items": work_items},
        )
        d1 = routing.route_task(task, pol, available_models=["a/m1", "b/m2", "c/m3"], rng_seed=7)
        d2 = routing.route_task(task, pol, available_models=["a/m1", "b/m2", "c/m3"], rng_seed=7)
        self.assertEqual(d1.to_dict(), d2.to_dict())
        coord = d1.phase_plan["coordination"]
        self.assertEqual(coord["mode"], "zed_sync_batches")
        self.assertFalse(coord["parallel_safe"])
        pairs = {frozenset(p) for p in coord["conflicts"]}
        self.assertIn(frozenset({"w1", "w2"}), pairs)
        self.assertIn(frozenset({"w1", "w3"}), pairs)
        self.assertNotIn(frozenset({"w1", "w4"}), pairs)
        self.assertNotIn(frozenset({"w3", "w4"}), pairs)
        b_of = coord["batch_of"]
        self.assertNotEqual(b_of["w1"], b_of["w2"])
        self.assertNotEqual(b_of["w1"], b_of["w3"])
        self.assertEqual(b_of["w1"], b_of["w4"])
        flat = [x for batch in coord["execution_batches"] for x in batch]
        self.assertEqual(sorted(flat), ["w1", "w2", "w3", "w4"])
        self.assertEqual(len(coord["execution_batches"]), max(b_of.values()) + 1)
        self.assertIn("session_id", coord["session_id_note"])
        self.assertEqual(coord["voi_economics"]["cost_basis"], "estimated_not_measured")
        for i, ph in enumerate(d1.phase_plan["phases"]):
            self.assertEqual(ph["phase_index"], i)
            self.assertEqual(ph["depends_on_phases"], list(range(i)))

        clean = TaskSpec(
            task_id="coord-clean", task_class="research", risk_level="low", reversible=True,
            deterministic_check_sufficient=False, independent_subtasks=2,
            metadata={"work_items": [{"id": "a", "read_paths": ["x"]}, {"id": "b", "read_paths": ["y"]}]},
        )
        dc = routing.route_task(clean, pol, available_models=["a/m1", "b/m2"], rng_seed=7)
        self.assertTrue(dc.phase_plan["coordination"]["parallel_safe"])
        self.assertEqual(dc.phase_plan["coordination"]["conflicts"], [])

    def test_cli_route_readonly_and_uninit(self) -> None:
        task_json = json.dumps({
            "task_id": "cli-ro-1", "task_class": "research", "risk_level": "low",
            "reversible": True, "deterministic_check_sufficient": False,
        })
        with tempfile.TemporaryDirectory() as tmp:
            uninit = str(Path(tmp) / "uninit")
            rc, out = _run_cli(["--data-dir", uninit, "route", "--input", task_json, "--models", "a/m1,b/m2"])
            self.assertEqual(rc, 0, out)
            self.assertIn("decision_snapshot", out)
            self.assertFalse((Path(uninit) / "ledger.sqlite3").exists())
            self.assertFalse((Path(uninit) / "policies" / "active.json").exists())

            rc_rec, _ = _run_cli(["--data-dir", uninit, "route", "--record", "--input", task_json, "--models", "a/m1,b/m2"])
            self.assertEqual(rc_rec, 2)
            self.assertFalse((Path(uninit) / "ledger.sqlite3").exists())
            rc_ap, _ = _run_cli([
                "--data-dir", uninit, "pricing", "approve", "--model", "a/m1", "--track", "channel", "--version", "1",
            ])
            self.assertEqual(rc_ap, 2)
            self.assertFalse((Path(uninit) / "ledger.sqlite3").exists())

            init_dir = Path(tmp) / "inited"
            rc_i, _ = _run_cli(["--data-dir", str(init_dir), "init"])
            self.assertEqual(rc_i, 0)
            db_path = init_dir / "ledger.sqlite3"
            before = _sha256(db_path)
            rc_p, out_p = _run_cli(["--data-dir", str(init_dir), "route", "--input", task_json, "--models", "a/m1,b/m2"])
            self.assertEqual(rc_p, 0, out_p)
            self.assertNotIn("scheduler", out_p.get("phase_plan", {}))
            self.assertNotIn("explanation", out_p)
            self.assertEqual(_sha256(db_path), before, "Plain route must not write to initialized DB")

            rc_e, out_e = _run_cli(["--data-dir", str(init_dir), "route", "--explain", "--input", task_json, "--models", "a/m1,b/m2"])
            self.assertEqual(rc_e, 0, out_e)
            self.assertIn("mode", out_e["phase_plan"]["scheduler"])
            self.assertIn("explanation", out_e)
            self.assertEqual(_sha256(db_path), before, "Explain route must not write to initialized DB")

            rc_c, out_c = _run_cli(["--data-dir", str(init_dir), "route", "--compact", "--input", task_json, "--models", "a/m1,b/m2"])
            self.assertEqual(rc_c, 0, out_c)
            expected_compact = {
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
                "coordination",
            }
            self.assertEqual(set(out_c.keys()), expected_compact)
            self.assertIn("mode", out_c["coordination"])
            self.assertNotIn("explanation", out_c)
            self.assertNotIn("phase_plan", out_c)
            self.assertNotIn("decision_snapshot", out_c)
            self.assertNotIn("voi_assessment", out_c)

    def test_dual_track_price_origin_approval_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lg = self._temp_ledger(tmp)
            s = lg.intelligence()

            def mk(mid: str) -> None:
                s.register_model(mid, discovered_from="manual", model_kind="local")

            # 1. channel (manual non-locked)
            mk("m/ch")
            s.record_price_version(model_id="m/ch", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=2, output_per_1m_usd=4)
            self.assertEqual(s.resolve_effective_price("m/ch")["price_origin"], "channel")

            # 2. channel_locked (manual locked)
            mk("m/lock")
            s.record_price_version(model_id="m/lock", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=2, output_per_1m_usd=4, is_locked=True)
            self.assertEqual(s.resolve_effective_price("m/lock", policy=_base_policy(models={"m/lock": _price(9, 9)}))["price_origin"], "channel_locked")

            # 3. policy (no channel record, policy pricing entry)
            mk("m/pol")
            self.assertEqual(s.resolve_effective_price("m/pol", policy=_base_policy(models={"m/pol": _price(3, 6)}))["price_origin"], "policy")

            # 4. policy_mirror (policy_active channel row + policy entry)
            mk("m/mirror")
            s.sync_policy_pricing(_base_policy(models={"m/mirror": _price(3, 6)}))
            self.assertEqual(s.resolve_effective_price("m/mirror", policy=_base_policy(models={"m/mirror": _price(3, 6)}))["price_origin"], "policy_mirror")

            # 5. reference
            mk("m/ref")
            s.record_price_version(model_id="m/ref", track="reference", source_priority="P4", source_name="openrouter", input_per_1m_usd=1, output_per_1m_usd=2)
            r_ref = s.resolve_effective_price("m/ref")
            self.assertEqual(r_ref["price_origin"], "reference")
            self.assertEqual(r_ref["effective_track"], "reference")

            # 6. unknown
            mk("m/unk")
            r_unk = s.resolve_effective_price("m/unk")
            self.assertEqual(r_unk["price_origin"], "unknown")
            self.assertTrue(r_unk["is_unknown"])

            # Policy mirror lock must NOT shadow a later confirmed channel price (or surface pending_review if locked).
            mk("m/upd")
            s.sync_policy_pricing(_base_policy(models={"m/upd": _price(10, 20)}))
            # Authoritative policy update first, then channel manual non-locked vs non-locked policy? Use explicit unlocked policy entry first:
            lg2_mid = "m/upd2"
            mk(lg2_mid)
            pol_old = _base_policy(models={lg2_mid: _price(10, 20)})
            # Insert unlocked policy mirror directly so channel price can supersede without lock conflict.
            s.record_price_version(model_id=lg2_mid, track="channel", source_priority="P2", source_name="policy_active", input_per_1m_usd=10, output_per_1m_usd=20, is_locked=False, policy_authoritative=True)
            r_pol = s.resolve_effective_price(lg2_mid, policy=pol_old)
            self.assertEqual(r_pol["price_origin"], "policy_mirror")
            self.assertEqual(r_pol["effective"]["input_per_1m_usd"], 10)
            s.record_price_version(model_id=lg2_mid, track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=4, output_per_1m_usd=8, is_locked=False)
            r_new = s.resolve_effective_price(lg2_mid, policy=pol_old)
            self.assertEqual(r_new["price_origin"], "channel")
            self.assertEqual(r_new["effective"]["input_per_1m_usd"], 4)
            from cost_aware_router.intelligence import merge_policy_only_pricing
            merged = merge_policy_only_pricing(pol_old, {lg2_mid: r_new})
            self.assertEqual(merged["pricing"]["version"], pol_old["pricing"]["version"])
            self.assertEqual(merged["pricing"]["models"][lg2_mid]["input_per_1m_usd"], 4)
            self.assertEqual(merged["pricing"]["models"][lg2_mid]["price_origin"], "channel")
            self.assertNotEqual(pol_old["pricing"]["models"][lg2_mid]["input_per_1m_usd"], 4)

            # Lock conflict -> pending_review + warning + status list; approve -> active with anomaly_flags retained.
            mk("m/lconf")
            s.record_price_version(model_id="m/lconf", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=2, output_per_1m_usd=4, is_locked=True)
            r_conf = s.record_price_version(model_id="m/lconf", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=3, output_per_1m_usd=6, is_locked=False)
            self.assertEqual(r_conf["action"], "pending_review")
            eff_lock = s.resolve_effective_price("m/lconf")
            self.assertEqual(eff_lock["price_origin"], "channel_locked")
            self.assertIn("newer_channel_price_pending_review", eff_lock["warnings"])
            st = s.intelligence_status()
            st_keys = {k for k in st if "pending_review" in k and isinstance(st[k], list)}
            self.assertTrue(st_keys, f"intelligence_status must expose pending review price items; keys={list(st.keys())}")
            pending_list = next(st[k] for k in st_keys if any(isinstance(x, dict) and x.get("model_id") == "m/lconf" for x in st[k]))
            self.assertTrue(any(x["version"] == r_conf["record"]["version"] for x in pending_list))

            # Quarantine via jump > 3x and approve via method + CLI.
            mk("m/jump")
            s.record_price_version(model_id="m/jump", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=1, output_per_1m_usd=2, is_locked=False)
            r_q = s.record_price_version(model_id="m/jump", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=10, output_per_1m_usd=20, is_locked=False)
            self.assertEqual(r_q["action"], "quarantined")
            qv = r_q["record"]["version"]
            with lg.transaction():
                ap = s.approve_price_version(model_id="m/jump", track="channel", version=qv)
            self.assertEqual(ap["action"], "activated")
            self.assertTrue(ap["record"]["anomaly_flags"])
            self.assertEqual(s.get_active_price("m/jump", "channel")["version"], qv)

            # Stale non-locked channel price must remain channel origin and be excluded from strict budget.
            mk("m/stale")
            s.record_price_version(model_id="m/stale", track="reference", source_priority="P4", source_name="openrouter", input_per_1m_usd=1, output_per_1m_usd=2)
            s.record_price_version(model_id="m/stale", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=1, output_per_1m_usd=2, ttl_hours=1)
            past = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
            lg._conn.execute("UPDATE model_price_versions SET expires_at = ? WHERE model_id = ? AND track = 'channel'", (past, "m/stale"))
            r_st = s.resolve_effective_price("m/stale")
            self.assertTrue(r_st["is_stale"])
            self.assertEqual(r_st["price_origin"], "channel")

            # CLI approve on initialized env.
            init_dir = Path(tmp) / "cli-price"
            self.assertEqual(_run_cli(["--data-dir", str(init_dir), "init"])[0], 0)
            with Ledger(init_dir / "ledger.sqlite3") as lg_c:
                st_c = lg_c.intelligence()
                st_c.record_price_version(model_id="m/clic", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=1, output_per_1m_usd=2, is_locked=True)
                rq = st_c.record_price_version(model_id="m/clic", track="channel", source_priority="P1", source_name="manual", input_per_1m_usd=1.5, output_per_1m_usd=3, is_locked=False)
                target_v = rq["record"]["version"]
            rc_ok, out_ok = _run_cli([
                "--data-dir", str(init_dir), "pricing", "approve",
                "--model", "m/clic", "--track", "channel", "--version", str(target_v),
            ])
            self.assertEqual(rc_ok, 0, out_ok)
            rc_bad, _ = _run_cli([
                "--data-dir", str(init_dir), "pricing", "approve",
                "--model", "m/clic", "--track", "channel", "--version", "999",
            ])
            self.assertEqual(rc_bad, 2)

    def test_alignment_funnel_rank_and_kind_map_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            init_dir = Path(tmp) / "data"
            self.assertEqual(_run_cli(["--data-dir", str(init_dir), "init"])[0], 0)
            db_path = init_dir / "ledger.sqlite3"
            pol = load_default_policy()
            pol["tunable"]["scheduler_mode"] = "off"

            def do_route(task_id: str, summary: str = "") -> Dict[str, Any]:
                tj = json.dumps({
                    "task_id": task_id, "task_class": "research", "risk_level": "low",
                    "reversible": True, "deterministic_check_sufficient": False, "summary": summary,
                })
                rc, out = _run_cli(["--data-dir", str(init_dir), "route", "--record", "--input", tj, "--models", "p/m1,p/m2"])
                self.assertEqual(rc, 0, out)
                return out

            out1 = do_route("t-align-1")
            self.assertIn("recommended_models", out1["decision_snapshot"])
            rec_m = out1["decision_snapshot"]["recommended_models"]
            self.assertTrue(rec_m)
            other_m = "p/other-model"

            with Ledger(db_path) as lg:
                lg.record_sample(
                    task={"task_id": "t-align-1", "task_class": "research", "risk_level": "low", "reversible": True},
                    attempts=[
                        {"call_id": "c-orch-1", "role": "orchestrator", "model_id": "p/main", "status": "completed"},
                        {"call_id": "c-sub-1", "role": "researcher", "model_id": other_m, "status": "completed", "deviation_reason": "user_explicit_switch"},
                    ],
                    outcome={"status": "partial", "verification_type": "deterministic", "summary": "switched model"},
                )
                lg.record_task(
                    task_id="t-align-1", task_class="research", risk_level="low", reversible=True,
                    mode="auto", budget_mode="controlled", max_calls=8, policy_version="v1", system_mode="observe",
                    metadata=None, candidate_models=None, excluded_models=None, selection_probabilities=None,
                )
                al = lg.summarize_recommendation_alignment("t-align-1")
            self.assertFalse(al["matched"])
            self.assertEqual(al["deviation_count"], 1)
            self.assertEqual(al["deviations"][0]["reason"], "user_explicit_switch")

            out2 = do_route("t-align-2")
            rec2 = out2["decision_snapshot"]["recommended_models"][0]
            with Ledger(db_path) as lg:
                lg.record_sample(
                    task={"task_id": "t-align-2", "task_class": "research", "risk_level": "low", "reversible": True},
                    attempts=[
                        {"call_id": "c-orch-2", "role": "orchestrator", "model_id": "p/main", "status": "completed"},
                        {"call_id": "c-sub-2", "role": "researcher", "model_id": rec2, "status": "completed"},
                    ],
                    outcome={"status": "pass", "verification_type": "deterministic", "summary": "matched"},
                )
                al2 = lg.summarize_recommendation_alignment("t-align-2")
            self.assertTrue(al2["matched"], al2)

            payload3 = {
                "task": {"task_id": "t-align-3", "task_class": "research", "risk_level": "low", "reversible": True},
                "attempts": [
                    {"call_id": "c-orch-3", "role": "orchestrator", "model_id": "p/main", "status": "completed"},
                    {"call_id": "c-sub-3", "role": "researcher", "model_id": rec2, "status": "completed"},
                ],
                "outcome": {"status": "pass", "verification_type": "deterministic"},
            }
            rc3, out3 = _run_cli(["--data-dir", str(init_dir), "sample", "record", "--input", json.dumps(payload3)])
            self.assertEqual(rc3, 0, out3)
            self.assertIn("recommendation_alignment", out3)
            self.assertIsInstance(out3["recommendation_alignment"], dict)

            # Synthetic task must be excluded from funnel.
            with Ledger(db_path) as lg:
                lg.record_sample(
                    task={"task_id": "t-synth-1", "task_class": "research", "risk_level": "low", "reversible": True, "sample_kind": "test"},
                    attempts=[{"call_id": "c-syn-1", "role": "researcher", "model_id": rec2, "status": "completed"}],
                    outcome={"status": "pass", "verification_type": "deterministic"},
                )
            before_sha = _sha256(db_path)
            rc_f, out_f = _run_cli(["--data-dir", str(init_dir), "models", "--funnel", "--models", rec2])
            self.assertEqual(rc_f, 0, out_f)
            self.assertGreaterEqual(out_f["synthetic_tasks_excluded"], 1)
            self.assertIn(rec2, out_f["models"])
            entry_f = out_f["models"][rec2]
            for k in ("candidate_count", "available_count", "excluded_count", "eligible_count", "recommended_count", "called_count", "verified_pass_count"):
                self.assertIn(k, entry_f)
            # Only t-align-2 (if rec2 matches), t-align-3, etc. have real calls; synthetic call not counted.
            with Ledger(db_path, read_only=True) as lg_ro:
                real_calls = lg_ro._conn.execute(
                    "SELECT COUNT(*) FROM calls c JOIN tasks t ON t.task_id = c.task_id "
                    "WHERE c.model_id = ? AND c.role != 'orchestrator' AND COALESCE(json_extract(t.metadata_json, '$.is_synthetic'), 0) != 1",
                    (rec2,),
                ).fetchone()[0]
            self.assertEqual(entry_f["called_count"], real_calls)
            self.assertEqual(_sha256(db_path), before_sha, "models --funnel must be read-only")

            for dd in (str(init_dir), str(Path(tmp) / "no-ledger")):
                rc_r, out_r = _run_cli(["--data-dir", dd, "models", "recommend", "--task-class", "research"])
                self.assertEqual(rc_r, 0, out_r)
                self.assertTrue(out_r["requires_live_models"])
                self.assertIsNone(out_r["recommended"])
                self.assertEqual(out_r["ranked"], [])

            # dispatchable flag in --rank
            with Ledger(db_path) as lg:
                st = lg.intelligence()
                st.register_model("ref/upstream", discovered_from="openrouter", model_kind="reference_only")
                st.register_model("loc/downstream", discovered_from="manual", model_kind="local")
            rc_k, out_k = _run_cli(["--data-dir", str(init_dir), "models", "--rank", "--models", "ref/upstream,loc/downstream"])
            self.assertEqual(rc_k, 0, out_k)
            rows_k = {r["model_id"]: r for r in out_k["models"]}
            self.assertFalse(rows_k["ref/upstream"]["dispatchable"])
            self.assertTrue(rows_k["loc/downstream"]["dispatchable"])

            # _model_kind_map called at most once per recommend_models / _build_model_rankings call.
            from cost_aware_router.cli import _build_model_rankings
            with Ledger(db_path) as lg:
                store = lg.intelligence()
                calls_n = [0]
                orig = IntelligenceStore._model_kind_map

                def counting(self_inner: IntelligenceStore) -> Dict[str, str]:
                    calls_n[0] += 1
                    return orig(self_inner)

                with mock.patch.object(IntelligenceStore, "_model_kind_map", new=counting):
                    store.recommend_models(
                        task_class="research", role="researcher",
                        candidates=["ref/upstream", "loc/downstream"], min_score=0.0,
                    )
                    self.assertLessEqual(calls_n[0], 1, f"recommend_models called _model_kind_map {calls_n[0]} times")
                    calls_n[0] = 0
                    _build_model_rankings(
                        profiles={}, health={}, pricing={}, available_models=["ref/upstream", "loc/downstream"],
                        ref_input_tokens=1000, ref_output_tokens=1000, intelligence_store=store,
                    )
                    self.assertLessEqual(calls_n[0], 1, f"_build_model_rankings called _model_kind_map {calls_n[0]} times")

            self.assertNotEqual(pol["version"], "")

    def test_cold_start_exploration_livebench_and_refresh_counts(self) -> None:
        m1, m2 = "a/model-one", "b/model-two"
        prices_close = {m1: _price(1.0, 2.0), m2: _price(1.05, 2.1)}
        task = TaskSpec(task_id="exp-1", task_class="research", risk_level="low", reversible=True, deterministic_check_sufficient=True)

        pol_obs = _base_policy(system_mode="observe", scheduler_mode="off", models=prices_close)
        pol_obs["tunable"]["exploration_rate"] = 1.0
        self.assertFalse(routing.route_task(task, pol_obs, available_models=[m1, m2], capability_profiles={}, rng_seed=11).is_exploration)

        pol_adp = _base_policy(system_mode="adaptive", scheduler_mode="off", models=prices_close)
        pol_adp["tunable"]["exploration_rate"] = 1.0
        pol_adp["tunable"]["cold_start_exploration_max_extra_usd"] = 1.0

        nodet = TaskSpec(task_id="exp-nd", task_class="research", risk_level="low", reversible=True, deterministic_check_sufficient=False)
        self.assertFalse(routing.route_task(nodet, pol_adp, available_models=[m1, m2], capability_profiles={}, rng_seed=11).is_exploration)

        pol_cap = _base_policy(system_mode="adaptive", scheduler_mode="off", models={m1: _price(1, 2), m2: _price(50, 100)})
        pol_cap["tunable"]["exploration_rate"] = 1.0
        pol_cap["tunable"]["cold_start_exploration_max_extra_usd"] = 0.001
        self.assertFalse(routing.route_task(task, pol_cap, available_models=[m1, m2], capability_profiles={}, rng_seed=11).is_exploration)

        e1 = routing.route_task(task, pol_adp, available_models=[m1, m2], capability_profiles={}, rng_seed=11)
        e2 = routing.route_task(task, pol_adp, available_models=[m1, m2], capability_profiles={}, rng_seed=11)
        self.assertTrue(e1.is_exploration, f"Expected bounded cold-start exploration; warnings={e1.warnings}")
        self.assertTrue(e1.selection_probabilities)
        self.assertTrue(set(e1.selection_probabilities).issubset({m1, m2}))
        self.assertTrue(all(0.0 < v <= 1.0 for v in e1.selection_probabilities.values()))
        self.assertEqual(e1.to_dict(), e2.to_dict())

        high_t = TaskSpec(task_id="exp-h", task_class="research", risk_level="high", reversible=True, deterministic_check_sufficient=True)
        self.assertFalse(routing.route_task(high_t, pol_adp, available_models=[m1, m2], capability_profiles={}, rng_seed=11).is_exploration)

        # LiveBench: Math -> reasoning; xhigh-effort exact token pair (no high-effort substring duplicate).
        self.assertEqual(LIVEBENCH_CATEGORY_DIMENSIONS.get("Math"), "reasoning")
        cats = {"Math": ["math_q1"], "Reasoning": ["r_q1"], "_overall_weights": {"Math": 0.5, "Reasoning": 0.5}}
        csv_text = (
            "model,math_q1,r_q1\n"
            "foo-1-2026-10-01-thinking-64k-xhigh-effort,80,60\n"
            "deepseek-v4.1-flash-1017,70,90\n"
        )
        rows = parse_livebench_release(cats, csv_text, release="2026-10-01", gen="v2")
        self.assertTrue(rows)
        r_first = rows[0]
        self.assertEqual(r_first["reasoning_config"], "thinking-xhigh-effort")
        self.assertEqual(r_first["token_budget"], "64k")
        r_overall = [r for r in rows if r["dimension"] == "overall" and r["model_label"] == "foo-1"][0]
        self.assertIn("not_exact_official_reproduction", r_overall["notes"])
        self.assertIn("overall", r_overall["notes"])

        # refresh_benchmarks counts (dry-run must not create tables on :memory: and keys are ints).
        with Ledger(":memory:") as mem_lg:
            st_m = mem_lg.intelligence()
            st_m.register_model("vendor/alpha-1", discovered_from="manual", model_kind="local")
            payload = {
                "leaderboards": [
                    {
                        "name": "Verified",
                        "results": [
                            {"model_display": "vendor/alpha-1", "name": "Agent + vendor/alpha-1", "agent": "AgentX", "resolved": 72.5, "date": "2026-11-01", "checked": True, "folder": "f1"},
                            {"name": "AgentY + unmatched-model-xyz", "resolved": 60.0, "date": "2026-11-02", "checked": False},
                        ],
                    }
                ]
            }

            def fetcher(url: str) -> Any:
                self.assertEqual(url, SWE_BENCH_LEADERBOARDS_URL)
                return payload

            summary = st_m.refresh_benchmarks(
                online=True, sources=("swe_bench",), dry_run=True, fetcher=fetcher, filter_to_known=False,
            )
            for k in ("matched_records_to_import", "unmatched_records_to_import", "total_records_to_import", "distinct_models_matched"):
                self.assertIn(k, summary)
                self.assertIsInstance(summary[k], int)
            self.assertGreaterEqual(summary["matched_records_to_import"], 1)
            self.assertGreaterEqual(summary["unmatched_records_to_import"], 1)
            self.assertEqual(summary["matched"], summary["matched_records_to_import"])
            self.assertEqual(summary["total_records_to_import"], summary["matched_records_to_import"] + summary["unmatched_records_to_import"])
            self.assertEqual(summary["distinct_models_matched"], 1)
            # register_model() already creates the benchmark table schema; dry_run must write 0 rows.
            bench_rows_after_dry = st_m._conn.execute("SELECT COUNT(*) FROM model_benchmark_records").fetchone()[0]
            self.assertEqual(bench_rows_after_dry, 0, "dry_run must not write benchmark records")

        pol_adp["tunable"]["exploration_rate"] = 0.3
        valid = validate_policy(pol_adp)
        self.assertEqual(valid, [], f"Policy with new tunable keys must validate: {valid}")
        bad_pol = _base_policy(system_mode="adaptive")
        bad_pol["tunable"]["cold_start_exploration_max_extra_usd"] = -1
        self.assertTrue(validate_policy(bad_pol))

    def test_cli_strict_budget_excludes_reference_only_price(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            db_path = data_dir / "ledger.sqlite3"
            rc_init, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc_init, 0)

            priced_model = "vendor/trusted-priced"
            ref_model = "vendor/ref-only"
            unpriced_model = "vendor/unpriced"
            pol = _base_policy(
                system_mode="observe",
                scheduler_mode="shadow",
                models={priced_model: _price(1.0, 2.0)},
            )
            with Ledger(db_path) as lg:
                lg.save_policy_version(pol["version"], None, "active", pol, "strict ref price test")
                st = lg.intelligence()
                st.register_model(ref_model, discovered_from="manual", model_kind="local")
                st.register_model(priced_model, discovered_from="manual", model_kind="local")
                st.register_model(unpriced_model, discovered_from="manual", model_kind="local")
                st.record_price_version(
                    model_id=ref_model,
                    track="reference",
                    source_priority="P4",
                    source_name="openrouter",
                    input_per_1m_usd=0.3,
                    output_per_1m_usd=1.2,
                )

            before_sha = _sha256(db_path)
            task_blocked = json.dumps({
                "task_id": "strict-ref-block",
                "task_class": "research",
                "risk_level": "low",
                "reversible": True,
                "budget_mode": "strict",
                "task_budget_usd": 1.0,
                "max_input_tokens_per_call": 16000,
                "max_output_tokens_per_call": 4000,
            })
            rc_b, out_b = _run_cli([
                "--data-dir", str(data_dir),
                "route",
                "--input", task_blocked,
                "--models", f"{ref_model},{unpriced_model}",
            ])
            self.assertEqual(rc_b, 2, out_b)
            self.assertFalse(out_b["execution_allowed"])
            self.assertEqual(out_b["selected_models"], [])
            self.assertEqual(out_b["excluded_models"].get(ref_model), "no_trusted_price_for_strict_budget")
            self.assertEqual(out_b["excluded_models"].get(unpriced_model), "no_trusted_price_for_strict_budget")
            self.assertEqual(out_b["intelligence_pricing_injected"].get(ref_model), "reference")

            task_mixed = json.dumps({
                "task_id": "strict-ref-mixed",
                "task_class": "research",
                "risk_level": "low",
                "reversible": True,
                "budget_mode": "strict",
                "task_budget_usd": 1.0,
                "max_input_tokens_per_call": 16000,
                "max_output_tokens_per_call": 4000,
            })
            rc_m, out_m = _run_cli([
                "--data-dir", str(data_dir),
                "route",
                "--input", task_mixed,
                "--models", f"{priced_model},{ref_model}",
            ])
            self.assertEqual(rc_m, 0, out_m)
            self.assertTrue(out_m["execution_allowed"])
            self.assertEqual(out_m["selected_models"], [priced_model])
            self.assertEqual(out_m["excluded_models"].get(ref_model), "no_trusted_price_for_strict_budget")
            self.assertEqual(out_m["intelligence_pricing_injected"].get(ref_model), "reference")
            self.assertEqual(_sha256(db_path), before_sha, "read-only route must not mutate ledger")

    def test_cli_route_validates_budget_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            db_path = data_dir / "ledger.sqlite3"
            rc_init, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc_init, 0)

            model_id = "vendor/priced-model"
            pol = _base_policy(
                system_mode="observe",
                scheduler_mode="shadow",
                models={model_id: _price(1.0, 2.0)},
            )
            with Ledger(db_path) as lg:
                lg.save_policy_version(pol["version"], None, "active", pol, "budget mode validation test")

            before_sha = _sha256(db_path)
            for invalid_mode in ("soft", 123, None):
                task_bad = json.dumps({
                    "task_id": "invalid-budget-mode",
                    "task_class": "research",
                    "risk_level": "low",
                    "reversible": True,
                    "budget_mode": invalid_mode,
                })
                rc, out = _run_cli([
                    "--data-dir", str(data_dir),
                    "route",
                    "--input", task_bad,
                    "--models", model_id,
                ])
                self.assertEqual(rc, 2, out)
                self.assertEqual(out.get("error"), "TaskInputError", out)
                msg = str(out.get("message", ""))
                self.assertIn("budget_mode", msg)
                for allowed in ("strict", "controlled", "observe"):
                    self.assertIn(allowed, msg)

            self.assertEqual(_sha256(db_path), before_sha, "rejected route must not mutate ledger")

            for valid_mode in ("observe", "controlled"):
                task_ok = json.dumps({
                    "task_id": f"valid-budget-{valid_mode}",
                    "task_class": "research",
                    "risk_level": "low",
                    "reversible": True,
                    "budget_mode": valid_mode,
                })
                rc, out = _run_cli([
                    "--data-dir", str(data_dir),
                    "route",
                    "--input", task_ok,
                    "--models", model_id,
                ])
                self.assertEqual(rc, 0, out)
                self.assertEqual((out.get("budget_plan") or {}).get("budget_mode"), valid_mode)
                self.assertEqual(out.get("selected_models"), [model_id])

    def test_p0_p1_p2_observability_and_compact_scheduler_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            db_path = data_dir / "ledger.sqlite3"
            rc_init, _ = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc_init, 0)

            m1 = "vendor/exec-a"
            m2 = "vendor/exec-b"
            pol = _base_policy(
                system_mode="assist",
                scheduler_mode="shadow",
                models={m1: _price(1.0, 2.0), m2: _price(2.0, 4.0)},
            )
            with Ledger(db_path) as lg:
                lg.save_policy_version(pol["version"], None, "active", pol, "observability test policy")
            (data_dir / "policies" / "active.json").write_text(json.dumps(pol, indent=2), encoding="utf-8")

            # P0-1: sample record WITHOUT prior `route --record` flags bypassed_route=True + warning.
            sample_bypass = json.dumps({
                "task": {
                    "task_id": "bypass-task-1",
                    "task_class": "parallel_modules",
                    "summary": "bypassed route test",
                    "risk_level": "medium",
                    "reversible": True,
                },
                "attempts": [
                    {
                        "call_id": "call-bypass-1",
                        "role": "executor",
                        "model_id": m1,
                        "status": "completed",
                        "verification_status": "verified_pass",
                        "quality_score": 1.0,
                    }
                ],
                "outcome": {"status": "pass", "verification_type": "deterministic", "final_quality_score": 1.0},
            })
            rc_s1, out_s1 = _run_cli(["--data-dir", str(data_dir), "sample", "record", "--input", sample_bypass])
            self.assertEqual(rc_s1, 0, out_s1)
            self.assertTrue(out_s1["bypassed_route"])
            self.assertTrue(out_s1.get("warnings"))
            self.assertIn("decision_snapshot", out_s1["warnings"][0])

            # Also insert a synthetic task without snapshot; it must NOT pollute funnel or recover counts.
            with Ledger(db_path) as lg:
                lg.record_sample(
                    task={
                        "task_id": "synth-task-1",
                        "task_class": "parallel_modules",
                        "summary": "synthetic",
                        "is_synthetic": True,
                    },
                    attempts=[
                        {
                            "call_id": "call-synth-1",
                            "role": "executor",
                            "model_id": m2,
                            "status": "completed",
                            "verification_status": "verified_pass",
                        }
                    ],
                    outcome={"status": "pass", "verification_type": "deterministic"},
                )

            # P0-2: models --funnel fallback surfaces historical real calls even without decision_snapshot.
            rc_f1, out_f1 = _run_cli([
                "--data-dir", str(data_dir),
                "models", "--funnel",
                "--task-class", "parallel_modules",
                "--role", "executor",
            ])
            self.assertEqual(rc_f1, 0, out_f1)
            self.assertEqual(out_f1["tasks_total"], 1)
            self.assertEqual(out_f1["tasks_with_snapshot"], 0)
            self.assertEqual(out_f1["tasks_without_snapshot"], 1)
            self.assertIn(m1, out_f1["models"])
            self.assertNotIn(m2, out_f1["models"])
            self.assertEqual(out_f1["models"][m1]["called_count"], 1)
            self.assertEqual(out_f1["models"][m1]["verified_pass_count"], 1)

            rc_f_filt, out_f_filt = _run_cli([
                "--data-dir", str(data_dir),
                "models", "--funnel",
                "--task-class", "parallel_modules",
                "--role", "executor",
                "--models", m2,
            ])
            self.assertEqual(rc_f_filt, 0, out_f_filt)
            self.assertNotIn(m1, out_f_filt["models"])

            # P0-1 (control): sample record WITH prior `route --record` sets bypassed_route=False and no warnings.
            routed_task = json.dumps({
                "task_id": "routed-task-1",
                "task_class": "research",
                "summary": "properly routed",
                "risk_level": "low",
                "reversible": True,
            })
            rc_r, out_r = _run_cli([
                "--data-dir", str(data_dir),
                "route", "--record", "--compact",
                "--input", routed_task,
                "--models", f"{m1},{m2}",
            ])
            self.assertEqual(rc_r, 0, out_r)
            self.assertEqual(out_r["scheduler_mode"], "shadow")

            sample_routed = json.dumps({
                "task": {
                    "task_id": "routed-task-1",
                    "task_class": "research",
                    "summary": "properly routed",
                    "risk_level": "low",
                    "reversible": True,
                },
                "attempts": [
                    {
                        "call_id": "call-routed-1",
                        "role": "researcher",
                        "model_id": m1,
                        "status": "completed",
                        "verification_status": "verified_pass",
                    }
                ],
                "outcome": {"status": "pass", "verification_type": "deterministic", "final_quality_score": 1.0},
            })
            rc_s2, out_s2 = _run_cli(["--data-dir", str(data_dir), "sample", "record", "--input", sample_routed])
            self.assertEqual(rc_s2, 0, out_s2)
            self.assertFalse(out_s2["bypassed_route"])
            self.assertEqual(out_s2["warnings"], [])

            # P1-3: car recover surfaces unclosed autonomy_decisions & real tasks missing snapshot without recovery_required=True.
            auto_in = json.dumps({
                "decision_id": "auto-unclosed-1",
                "task_id": "bypass-task-1",
                "decision_type": "technical_choice",
                "autonomy_level": "A2",
                "decision_source": "independent_review",
                "outcome": "unverified",
            })
            rc_a, out_a = _run_cli(["--data-dir", str(data_dir), "autonomy", "record", "--input", auto_in])
            self.assertEqual(rc_a, 0, out_a)

            rc_rec, out_rec = _run_cli(["--data-dir", str(data_dir), "recover"])
            self.assertEqual(rc_rec, 0, out_rec)
            self.assertFalse(out_rec["recovery_required"], out_rec)
            self.assertEqual(out_rec["unclosed_autonomy_decisions_count"], 1)
            self.assertEqual(out_rec["unclosed_autonomy_decisions"][0]["decision_id"], "auto-unclosed-1")
            self.assertEqual(out_rec["real_tasks_missing_snapshot_count"], 1)
            recs_joined = "\n".join(out_rec["recommendations"])
            self.assertIn("autonomy decision(s) remain unverified", recs_joined)
            self.assertIn("lack a persisted decision_snapshot", recs_joined)

            # P1-4: telemetry import --dry-run (uninitialized + initialized) and real import lag metrics.
            tel_log = Path(tmp) / "telemetry.log"
            tel_lines = [
                json.dumps({
                    "installation_id": "inst-1",
                    "metrics_id": "met-1",
                    "event_type": "Editor Event",
                    "event_properties": {"action": "ignored"},
                }),
                "not valid json line",
                json.dumps({
                    "installation_id": "inst-1",
                    "metrics_id": "met-1",
                    "event_type": "Agent Thread Completion",
                    "event_properties": {
                        "thread_id": "th-lag-1",
                        "prompt_id": "p-1",
                        "model": m1,
                        "model_provider": "vendor",
                    },
                }),
                json.dumps({
                    "installation_id": "inst-1",
                    "metrics_id": "met-1",
                    "event_type": "Agent Thread Completion Usage Updated",
                    "event_properties": {
                        "thread_id": "th-lag-1",
                        "prompt_id": "p-1",
                        "model": m1,
                        "input_tokens": 500,
                        "output_tokens": 120,
                    },
                }),
            ]
            tel_log.write_text("\n".join(tel_lines) + "\n", encoding="utf-8")

            fresh_dir = Path(tmp) / "fresh_no_db"
            rc_td0, out_td0 = _run_cli([
                "--data-dir", str(fresh_dir),
                "telemetry", "import", "--source", str(tel_log), "--dry-run",
            ])
            self.assertEqual(rc_td0, 0, out_td0)
            self.assertFalse((fresh_dir / "ledger.sqlite3").exists(), "dry-run must not create DB")
            lag0 = out_td0["telemetry_lag"]
            self.assertEqual(lag0["log_total_lines"], 4)
            self.assertEqual(lag0["log_events_parsed"], 2)
            self.assertEqual(lag0["log_ignored_events"], 1)
            self.assertEqual(lag0["log_malformed_lines"], 1)
            self.assertEqual(lag0["log_non_allowlisted_delta"], 2)
            self.assertEqual(lag0["ledger_total_events"], 0)
            self.assertEqual(lag0["log_vs_ledger_lines_delta"], 4)
            self.assertEqual(lag0["pending_import_events"], 2)
            self.assertTrue(any("pending import" in w for w in out_td0["warnings"]))

            rc_td1, out_td1 = _run_cli([
                "--data-dir", str(data_dir),
                "telemetry", "import", "--source", str(tel_log), "--dry-run",
            ])
            self.assertEqual(rc_td1, 0, out_td1)
            self.assertEqual(out_td1["telemetry_lag"]["pending_import_events"], 2)
            self.assertEqual(out_td1["telemetry_lag"]["ledger_total_events"], 0)

            rc_ti, out_ti = _run_cli([
                "--data-dir", str(data_dir),
                "telemetry", "import", "--source", str(tel_log),
            ])
            self.assertEqual(rc_ti, 0, out_ti)
            self.assertEqual(out_ti["telemetry_lag"]["pending_import_events"], 0)
            self.assertEqual(out_ti["telemetry_lag"]["ledger_total_events"], 2)
            self.assertEqual(out_ti["telemetry_lag"]["log_vs_ledger_lines_delta"], 2)
            self.assertFalse(any("pending import" in w for w in out_ti["warnings"]))
            self.assertTrue(any("malformed" in w for w in out_ti["warnings"]))
            self.assertFalse(any("delta=2" in w for w in out_ti["warnings"]))
            self.assertTrue(any("delta=2" in i for i in out_ti.get("info", [])))

            rc_td2, out_td2 = _run_cli([
                "--data-dir", str(data_dir),
                "telemetry", "import", "--source", str(tel_log), "--dry-run",
            ])
            self.assertEqual(rc_td2, 0, out_td2)
            self.assertEqual(out_td2["telemetry_lag"]["pending_import_events"], 0)
            self.assertEqual(out_td2["telemetry_lag"]["ledger_total_events"], 2)

            # P2-5: route --compact reports effective scheduler_mode (never None) across modes.
            mode_cases = [
                ("assist", "shadow", "shadow"),
                ("assist", "active", "active"),
                ("observe", "active", "shadow"),
                ("assist", "off", "off"),
            ]
            for idx, (sys_mode, cfg_sched, expected_sched) in enumerate(mode_cases):
                p_case = _base_policy(
                    system_mode=sys_mode,
                    scheduler_mode=cfg_sched,
                    models={m1: _price(1.0, 2.0)},
                )
                p_case["version"] = f"v-compact-sched-{idx}"
                with Ledger(db_path) as lg:
                    lg.save_policy_version(p_case["version"], None, "active", p_case, "compact sched test")
                t_case = json.dumps({
                    "task_id": f"compact-sched-{idx}",
                    "task_class": "research",
                    "risk_level": "low",
                    "reversible": True,
                })
                rc_c, out_c = _run_cli([
                    "--data-dir", str(data_dir),
                    "route", "--compact",
                    "--input", t_case,
                    "--models", m1,
                ])
                self.assertEqual(rc_c, 0, out_c)
                self.assertEqual(
                    out_c["scheduler_mode"],
                    expected_sched,
                    f"({sys_mode}, {cfg_sched}) -> {out_c}",
                )

    def test_append_only_route_snapshots_checkpoint_and_linkage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "car_data"
            rc, init_out = _run_cli(["--data-dir", str(data_dir), "init"])
            self.assertEqual(rc, 0, init_out)
            db_path = data_dir / "ledger.sqlite3"
            pol = _base_policy(
                system_mode="assist",
                scheduler_mode="shadow",
                models={
                    "vendor/a": _price(1.0, 2.0),
                    "vendor/b": _price(1.5, 3.0),
                },
            )
            (data_dir / "policies" / "active.json").write_text(json.dumps(pol, indent=2), encoding="utf-8")

            # #4: route accepts sample_kind / host_thread_id / provenance, still rejects unknown typo fields.
            bad_task = json.dumps({"task_id": "t-bad", "task_class": "research", "sample_knd": "real"})
            rc_bad, out_bad = _run_cli(["--data-dir", str(data_dir), "route", "--input", bad_task, "--models", "vendor/a"])
            self.assertEqual(rc_bad, 2, out_bad)
            self.assertIn("sample_knd", str(out_bad))

            # #1, #2, #3: two route --record --compact --explain calls keep BOTH snapshots and auto-open sample_pending.
            t1_p1 = json.dumps({
                "task_id": "t-multi-phase",
                "task_class": "research",
                "risk_level": "low",
                "reversible": True,
                "sample_kind": "real",
                "provenance": "car_sample_record",
                "host_thread_id": "th-multi-1",
            })
            rc1, out1 = _run_cli([
                "--data-dir", str(data_dir),
                "route", "--record", "--compact", "--explain",
                "--input", t1_p1,
                "--models", "vendor/a",
            ])
            self.assertEqual(rc1, 0, out1)
            rs1 = out1.get("route_snapshot_id")
            self.assertTrue(rs1)
            self.assertEqual(out1.get("pending_checkpoint_key"), "sample_pending:t-multi-phase")
            self.assertTrue(out1.get("pending_checkpoint_created"))
            self.assertIn("coordination", out1)
            self.assertIn("wait_policy", out1["coordination"])
            self.assertIn("explanation", out1)
            for item in out1["explanation"].get("assignments", []):
                self.assertNotIn("options_considered", item)

            rc2, out2 = _run_cli([
                "--data-dir", str(data_dir),
                "route", "--record", "--compact",
                "--input", t1_p1,
                "--models", "vendor/b",
            ])
            self.assertEqual(rc2, 0, out2)
            rs2 = out2.get("route_snapshot_id")
            self.assertTrue(rs2 and rs2 != rs1)
            self.assertFalse(out2.get("pending_checkpoint_created"))
            self.assertNotIn("explanation", out2)

            with Ledger(db_path) as lg:
                pending = lg.list_pending_samples()
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["task_id"], "t-multi-phase")
                self.assertEqual(pending[0]["host_thread_id"], "th-multi-1")
                ck = lg.get_checkpoint("sample_pending:t-multi-phase")
                self.assertEqual(ck["payload"]["route_snapshot_ids"], [rs1, rs2])
                row = lg._conn.execute(
                    "SELECT metadata_json FROM tasks WHERE task_id = 't-multi-phase'"
                ).fetchone()
                meta = json.loads(row["metadata_json"])
                self.assertEqual(len(meta["route_snapshots"]), 2)
                self.assertEqual([s["route_snapshot_id"] for s in meta["route_snapshots"]], [rs1, rs2])
                self.assertEqual(meta["decision_snapshot"]["route_snapshot_id"], rs2)

            # #5: sample record with route_snapshot_id links each call to its phase snapshot and closes pending checkpoint.
            sample_payload = json.dumps({
                "task": {
                    "task_id": "t-multi-phase",
                    "task_class": "research",
                    "risk_level": "low",
                    "reversible": True,
                    "sample_kind": "real",
                },
                "attempts": [
                    {"call_id": "mp-main", "role": "orchestrator", "model_id": "unknown", "status": "completed"},
                    {"call_id": "mp-c1", "role": "researcher", "model_id": "vendor/a", "status": "completed", "route_snapshot_id": rs1},
                    {"call_id": "mp-c2", "role": "researcher", "model_id": "vendor/b", "status": "completed", "route_snapshot_id": rs2},
                ],
                "outcome": {"status": "pass", "verification_type": "deterministic"},
            })
            rc_sr, out_sr = _run_cli([
                "--data-dir", str(data_dir),
                "sample", "record", "--expected-attempts", "3", "--input", sample_payload,
            ])
            self.assertEqual(rc_sr, 0, out_sr)
            self.assertFalse(out_sr["bypassed_route"])
            self.assertTrue(out_sr["pending_checkpoint_closed"])
            align = out_sr["recommendation_alignment"]
            self.assertEqual(align["route_snapshot_count"], 2)
            self.assertEqual(len(align["phase_alignments"]), 2)
            self.assertEqual(align["phase_alignments"][0]["route_snapshot_id"], rs1)
            self.assertEqual(align["phase_alignments"][0]["actual_models"], ["vendor/a"])
            self.assertEqual(align["phase_alignments"][1]["route_snapshot_id"], rs2)
            self.assertEqual(align["phase_alignments"][1]["actual_models"], ["vendor/b"])

            with Ledger(db_path) as lg:
                self.assertEqual(lg.list_pending_samples(), [])
                funnel = lg.build_model_funnel(model_ids=["vendor/a", "vendor/b"])
                self.assertEqual(funnel["models"]["vendor/a"]["available_count"], 1)
                self.assertEqual(funnel["models"]["vendor/b"]["available_count"], 1)

            # #8: clean telemetry log (ignored non-allowlisted only, 0 malformed, 0 pending, 0 unmatched) has NO warnings, only info.
            clean_log = Path(tmp) / "clean_telemetry.log"
            clean_lines = [
                json.dumps({
                    "installation_id": "inst-c",
                    "metrics_id": "met-c",
                    "event_type": "Editor Event",
                    "event_properties": {"action": "ignored"},
                }),
                json.dumps({
                    "installation_id": "inst-c",
                    "metrics_id": "met-c",
                    "event_type": "Agent Thread Completion",
                    "event_properties": {
                        "thread_id": "th-multi-1",
                        "prompt_id": "p-c1",
                        "model": "vendor/a",
                        "model_provider": "vendor",
                    },
                }),
            ]
            clean_log.write_text("\n".join(clean_lines) + "\n", encoding="utf-8")
            rc_ci, out_ci = _run_cli([
                "--data-dir", str(data_dir),
                "telemetry", "import", "--source", str(clean_log),
            ])
            self.assertEqual(rc_ci, 0, out_ci)
            self.assertEqual(out_ci["telemetry_lag"]["pending_import_events"], 0)
            self.assertEqual(out_ci["telemetry_lag"]["log_malformed_lines"], 0)
            self.assertEqual(out_ci["telemetry_lag"]["log_vs_ledger_lines_delta"], 1)
            self.assertEqual(out_ci["warnings"], [])
            self.assertTrue(any("delta=1" in i for i in out_ci.get("info", [])))


if __name__ == "__main__":
    unittest.main()
