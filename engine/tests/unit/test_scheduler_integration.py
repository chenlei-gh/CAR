from pathlib import Path
import json
import tempfile
import unittest

from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import load_default_policy, validate_policy
from cost_aware_router.routing import route_task
from cost_aware_router.scheduler import plan_assignment
from .test_experience import _init, _run_cli


class SchedulerIntegration(unittest.TestCase):
    def test_observations_shadow_and_read_only_inspection(self):
        with tempfile.TemporaryDirectory() as tmp:
            def run(*args):
                code, out = _run_cli('--data-dir', tmp, *args)
                self.assertEqual(code, 0, out)
                return out

            self.assertEqual(run('models'), {'models': {}})
            _init(tmp)
            for i in range(5):
                run('experience', 'add', '--event-id', f'{i:032x}', '--model', 'p/a',
                    '--task-class', 'research', '--role', 'researcher', '--verification', 'pass',
                    '--duration-ms', '10000', '--duration-source', 'host', '--retry-count', '0')
            self.assertEqual(run('models', '--health')['models']['p/a']['effective_task_ms'], 10000)
            profile = run('models', '--performance')['models']['p/a']
            self.assertEqual(profile['verified_attribution_samples'], 0)
            task = TaskSpec('compare', 'research', independent_subtasks=2)
            args = ('route', '--models', 'p/a,p/b', '--input', json.dumps(task.to_dict()), '--explain')
            prior = run(*args)
            run('experience', 'add', '--event-id', 'f' * 32, '--model', 'p/a',
                '--task-class', 'research', '--role', 'researcher', '--verification', 'fail', '--timeout')
            after = run(*args)
            plan = after['explanation']
            self.assertEqual(plan['mode'], 'shadow')
            self.assertEqual(prior['selected_models'], after['selected_models'])
            self.assertIn('p/a', plan['excluded'])
            self.assertNotIn('p/a', plan['selected_models'])
            self.assertTrue(any(stage['parallel'] for stage in plan['stages']))

    def test_tail_risk_outlasts_short_term_ewma(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            for i in range(20):
                code, out = _run_cli('--data-dir', tmp, 'experience', 'add', '--event-id', f'{i:032x}',
                                     '--model', 'p/a', '--task-class', 'research', '--role', 'researcher',
                                     '--verification', 'pass', '--duration-source', 'host',
                                     '--duration-ms', '100000' if i in (1, 4) else '10000')
                self.assertEqual(code, 0, out)
            _, out = _run_cli('--data-dir', tmp, 'models', '--performance')
            stats = out['models']['p/a']['latency_by_task_role']['research::researcher']
            self.assertGreater(stats['effective_ms'], stats['ewma_ms'])

    def test_active_block_and_strict_preflight(self):
        policy = load_default_policy()
        policy['system_mode'] = 'assist'
        policy['tunable']['scheduler_mode'] = 'active'
        task = TaskSpec('block', 'research', independent_subtasks=2)
        for candidates in ([], ['m']):
            decision = route_task(task, policy, candidates, capability_profiles={'m': {'latency': {'health': 'open'}}})
            self.assertFalse(decision.execution_allowed)
            self.assertEqual(decision.selected_models, [])
        task.budget_mode = 'strict'
        decision = route_task(task, policy, ['a', 'b'])
        self.assertFalse(decision.execution_allowed)
        self.assertFalse(decision.budget_plan['strict_preflight_allowed'])

    def test_invalid_scheduler_policy(self):
        for key, val in [('scheduler_mode', 'enable'), ('thompson_enabled', 'false'),
                         ('slo_seconds', {'research': True}), ('slo_seconds', {'research': -1})]:
            policy = load_default_policy()
            policy['tunable'][key] = val
            self.assertTrue(validate_policy(policy))

    def test_models_health_surfaces_delivery_without_tripping_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            for idx, (verif, err) in enumerate([
                ('pass', None),
                ('fail', 'empty_output'),
                ('fail', 'invalid_output'),
            ]):
                args = [
                    '--data-dir', tmp, 'experience', 'add',
                    '--event-id', f'{idx + 1:032x}',
                    '--model', '非线/gemini-4-neon',
                    '--task-class', 'complex_bugfix',
                    '--role', 'reviewer',
                    '--verification', verif,
                ]
                if err:
                    args += ['--error-kind', err]
                code, out = _run_cli(*args)
                self.assertEqual(code, 0, out)

            code, health = _run_cli('--data-dir', tmp, 'models', '--health')
            self.assertEqual(code, 0, health)
            entry = health['models']['非线/gemini-4-neon']
            self.assertEqual(entry['calibration'], 'unknown')
            self.assertNotEqual(entry['task_health'], 'open')
            self.assertEqual(
                entry['delivery'],
                {
                    'count': 3,
                    'observation_count': 2,
                    'observation_coverage': 0.6667,
                    'empty_output_count': 1,
                    'invalid_output_count': 1,
                    'delivery_issue_count': 2,
                    'delivery_issue_rate': 1.0,
                    'delivery_issue_rate_all': 0.6667,
                },
            )

    def test_scheduler_cold_start_pricing_prior_and_cascade_guard(self):
        policy = load_default_policy()
        policy['pricing'] = {
            'version': 'local-v1',
            'currency': 'USD',
            'models': {
                'p/cheap': {'input_per_1m_usd': 0.25, 'output_per_1m_usd': 1.0},
                'p/expensive': {'input_per_1m_usd': 8.0, 'output_per_1m_usd': 40.0},
            },
        }
        task = TaskSpec('price-prior', 'research', mode='economy')
        plan = plan_assignment(
            roles=['researcher'],
            candidates=['p/expensive', 'p/cheap'],
            profiles={},
            task=task,
            policy=policy,
            rng_seed=7,
        )
        self.assertEqual(plan['selected_models'], ['p/cheap'])
        assign = plan['assignments'][0]
        self.assertEqual(assign['cost']['source'], 'pricing_prior')
        self.assertFalse(assign['cost']['unknown_imputed'])
        by_model = {o['model_id']: o for o in assign['options_considered']}
        self.assertEqual(by_model['p/cheap']['cost_source'], 'pricing_prior')
        self.assertLess(by_model['p/cheap']['cost_usd'], by_model['p/expensive']['cost_usd'])

        # Empirical avg_cost_usd always overrides pricing_prior
        plan_emp = plan_assignment(
            roles=['researcher'],
            candidates=['p/expensive', 'p/cheap'],
            profiles={'p/cheap': {'avg_cost_usd': 0.12}},
            task=task,
            policy=policy,
            rng_seed=7,
        )
        by_emp = {o['model_id']: o for o in plan_emp['assignments'][0]['options_considered']}
        self.assertEqual(by_emp['p/cheap']['cost_source'], 'avg_cost_usd')
        self.assertEqual(by_emp['p/cheap']['cost_usd'], 0.12)
        self.assertEqual(by_emp['p/expensive']['cost_source'], 'pricing_prior')

        # Cascade plan must withhold when models only have pricing_prior (no empirical avg_cost_usd)
        policy['system_mode'] = 'assist'
        calibrated_only_prior = {
            'p/cheap': {
                'calibration_status': 'calibrated',
                'effective_sample_size': 30,
                'bayesian_mean': 0.75,
                'weighted_success_rate': 0.75,
                'latency': {'health': 'healthy', 'task': {'health': 'healthy', 'effective_ms': 10000.0, 'samples': 25}},
            },
            'p/expensive': {
                'calibration_status': 'calibrated',
                'effective_sample_size': 30,
                'bayesian_mean': 0.95,
                'weighted_success_rate': 0.95,
                'latency': {'health': 'healthy', 'task': {'health': 'healthy', 'effective_ms': 20000.0, 'samples': 25}},
            },
        }
        plan_cas = plan_assignment(
            roles=['researcher'],
            candidates=['p/expensive', 'p/cheap'],
            profiles=calibrated_only_prior,
            task=TaskSpec('cascade-guard', 'research', mode='economy'),
            policy=policy,
            rng_seed=7,
        )
        self.assertEqual(plan_cas['cascade_plan']['status'], 'withheld')

    def test_policy_set_pricing_versioned_merge_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            pricing_payload = {
                'version': '2026-12-30-cny-fx7',
                'currency': 'USD',
                'fx_rate_cny_per_usd': 7.0,
                'source': 'operator_rate_card',
                'models': {
                    '非线/deepseek-v4.1-flash-1214': {'input_per_1m_usd': 0.285714, 'output_per_1m_usd': 1.142857},
                    'nonelinear/gpt-6.3-astra': {'input_per_1m_usd': 8.0, 'output_per_1m_usd': 40.0},
                },
            }
            # Must refuse on uninitialized directory without bootstrapping ledger.sqlite3
            code, err = _run_cli(
                '--data-dir', tmp, 'policy', 'set-pricing',
                '--version', 'v2-pricing',
                '--pricing', json.dumps(pricing_payload),
            )
            self.assertEqual(code, 2, err)
            self.assertFalse((Path(tmp) / 'ledger.sqlite3').exists())

            _init(tmp)
            code, before_pol = _run_cli('--data-dir', tmp, 'policy', 'show')
            self.assertEqual(code, 0, before_pol)

            # Invalid pricing rejected
            bad_code, _ = _run_cli(
                '--data-dir', tmp, 'policy', 'set-pricing',
                '--version', 'v2-bad',
                '--pricing', json.dumps({'version': 'unset', 'models': {}}),
            )
            self.assertNotEqual(bad_code, 0)

            # Valid update succeeds and preserves guardrails/tunable/system_mode verbatim
            code, res = _run_cli(
                '--data-dir', tmp, 'policy', 'set-pricing',
                '--version', 'v2-pricing',
                '--pricing', json.dumps(pricing_payload),
                '--description', 'Import operator rates',
            )
            self.assertEqual(code, 0, res)
            self.assertEqual(res['version'], 'v2-pricing')
            self.assertEqual(res['model_count'], 2)

            code, after_pol = _run_cli('--data-dir', tmp, 'policy', 'show')
            self.assertEqual(code, 0, after_pol)
            self.assertEqual(after_pol['policy']['frozen_guardrails'], before_pol['policy']['frozen_guardrails'])
            self.assertEqual(after_pol['policy']['tunable'], before_pol['policy']['tunable'])
            self.assertEqual(after_pol['policy']['system_mode'], before_pol['policy']['system_mode'])

            # Recover confirms SQLite and active.json stay consistent
            code, rec = _run_cli('--data-dir', tmp, 'recover')
            self.assertEqual(code, 0, rec)
            self.assertEqual(rec['policy_consistency'], 'consistent')
            self.assertEqual(rec['active_policy_version'], 'v2-pricing')

            # Route --explain now differentiates model cost via pricing_prior
            task = TaskSpec('rt-price', 'research', mode='economy')
            code, routed = _run_cli(
                '--data-dir', tmp, 'route',
                '--models', 'nonelinear/gpt-6.3-astra,非线/deepseek-v4.1-flash-1214',
                '--input', json.dumps(task.to_dict()),
                '--explain',
            )
            self.assertEqual(code, 0, routed)
            self.assertEqual(routed['explanation']['selected_models'], ['非线/deepseek-v4.1-flash-1214'])
            self.assertEqual(routed['explanation']['assignments'][0]['cost']['source'], 'pricing_prior')

            # --merge adds another model while retaining existing ones
            code, merged = _run_cli(
                '--data-dir', tmp, 'policy', 'set-pricing',
                '--version', 'v3-pricing-merge',
                '--merge',
                '--pricing', json.dumps({
                    'version': '2026-12-30-cny-fx7-r2',
                    'models': {'nonelinear/glm-5.4': {'input_per_1m_usd': 1.142857, 'output_per_1m_usd': 4.0}},
                }),
            )
            self.assertEqual(code, 0, merged)
            self.assertEqual(merged['model_count'], 3)

            # Rollback back to v1 works cleanly thanks to archived parent snapshot
            code, rb = _run_cli(
                '--data-dir', tmp, 'policy', 'rollback',
                '--to-version', 'v1',
                '--reason', 'verify rollback',
            )
            self.assertEqual(code, 0, rb)
            self.assertEqual(rb['active_version'], 'v1')

            # Subsequent set-pricing after a rollback audit event must advance authoritative version cleanly
            code, post_rb = _run_cli(
                '--data-dir', tmp, 'policy', 'set-pricing',
                '--version', 'v4-pricing-post-rb',
                '--pricing', json.dumps(pricing_payload),
            )
            self.assertEqual(code, 0, post_rb)
            code, rec2 = _run_cli('--data-dir', tmp, 'recover')
            self.assertEqual(code, 0, rec2)
            self.assertEqual(rec2['policy_consistency'], 'consistent')
            self.assertEqual(rec2['active_policy_version'], 'v4-pricing-post-rb')

    def test_plain_route_skips_shadow_scheduler_and_active_stays_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp)
            task_json = json.dumps({'task_id': 'lite-1', 'task_class': 'complex_bugfix', 'risk_level': 'medium'})
            code, plain = _run_cli('--data-dir', tmp, 'route', '--input', task_json, '--models', 'p/a,p/b')
            self.assertEqual(code, 0, plain)
            self.assertNotIn('scheduler', plain['phase_plan'])
            self.assertNotIn('explanation', plain)

            code, explained = _run_cli('--data-dir', tmp, 'route', '--input', task_json, '--models', 'p/a,p/b', '--explain')
            self.assertEqual(code, 0, explained)
            self.assertIn('scheduler', explained['phase_plan'])
            self.assertEqual(explained['explanation']['mode'], 'shadow')

        policy = load_default_policy()
        policy['system_mode'] = 'assist'
        policy['tunable']['scheduler_mode'] = 'active'
        task = TaskSpec('active-guard', 'research', independent_subtasks=2)
        decision = route_task(
            task,
            policy,
            ['m'],
            capability_profiles={'m': {'latency': {'health': 'open'}}},
            include_scheduler=False,
        )
        self.assertFalse(decision.execution_allowed)
        self.assertEqual(decision.selected_models, [])
