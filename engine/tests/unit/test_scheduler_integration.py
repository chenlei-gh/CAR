import json
import tempfile
import unittest

from cost_aware_router.models import TaskSpec
from cost_aware_router.policy import load_default_policy, validate_policy
from cost_aware_router.routing import route_task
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
