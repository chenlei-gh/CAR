import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cost_aware_router.budget import BudgetError
from cost_aware_router.experiments import ExperimentRunner
from cost_aware_router.ledger import Ledger
from cost_aware_router.recovery import inspect_recovery_state


class SettlementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'ledger.sqlite3'
        with Ledger(self.db) as ledger:
            ExperimentRunner(ledger).create_run('r', 'test', [
                {'case_id': case, 'max_cost_usd': 0.05} for case in ('a', 'b')
            ], ['A'], 0.10)

    def test_unicode_and_audit_failure_preserve_overrun(self):
        with Ledger(self.db) as ledger, patch.object(ledger, 'log_audit', side_effect=RuntimeError('offline')):
            ExperimentRunner(ledger).resume_run('r', lambda *_: {
                'cost_usd': 0.12, 'task_id': chr(0xd800), 'extra': chr(0xd800),
            })
        with Ledger(self.db) as ledger:
            item, pending = ledger.list_experiment_items('r')
            self.assertEqual(item['status'], 'cost_overrun')
            self.assertIsNone(item['task_id'])
            self.assertEqual(item['result']['_persistence'], 'degraded')
            self.assertIn('audit_missing', item['error_message'])
            self.assertEqual(pending['status'], 'pending')
            self.assertEqual(ledger.get_experiment_run('r')['spent_usd'], 0.12)
            self.assertTrue(ledger.experiment_balance_matches('r'))
            self.assertTrue(inspect_recovery_state(ledger)['recovery_required'])
            ExperimentRunner(ledger).resume_run('r', lambda *_: self.fail('unexpected execution'))

    def test_failed_settlement_halts_until_reconciliation(self):
        with Ledger(self.db) as ledger:
            ledger._conn.execute("CREATE TEMP TRIGGER reject_charge BEFORE UPDATE OF cost_usd "
                                 "ON experiment_items BEGIN SELECT RAISE(ABORT, 'charge rejected'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'charge rejected'):
                ExperimentRunner(ledger).resume_run('r', lambda *_: {'cost_usd': 0.03})
        with Ledger(self.db) as ledger:
            state = inspect_recovery_state(ledger)
            self.assertTrue(state['recovery_required'])
            self.assertEqual(state['experiment_attention_items'][0]['status'], 'cost_unreconciled')
            self.assertEqual(state['experiment_balance_mismatch_run_ids'], [])
            ledger.reconcile_experiment_item('r', 'a', 'A', outcome='still_unknown')
            self.assertEqual(ledger.try_claim_experiment_item('r', 'b', 'A', 0.05)[0], 'halted_settlement')
            self.assertEqual(ExperimentRunner(ledger).resume_run('r', lambda *_: self.fail())['spent_usd'], 0.05)
            with patch.object(ledger, 'log_audit', side_effect=RuntimeError('offline')):
                ledger.reconcile_experiment_item('r', 'a', 'A', outcome='completed', actual_cost_usd=0.03)
            result = ExperimentRunner(ledger).resume_run('r', lambda *_: {'cost_usd': 0.01})
            self.assertEqual(result['spent_usd'], 0.04)
            self.assertEqual(result['status'], 'completed')

    def test_mismatch_denies_claim(self):
        with Ledger(self.db) as ledger:
            ledger._conn.execute('UPDATE experiment_runs SET spent_usd=0.01')
            self.assertEqual(inspect_recovery_state(ledger)['experiment_balance_mismatch_run_ids'], ['r'])
            with self.assertRaises(BudgetError):
                ledger.try_claim_experiment_item('r', 'a', 'A', 0.05)

    def test_invalid_flags_do_not_count_as_success(self):
        with Ledger(self.db) as ledger:
            result = ExperimentRunner(ledger).resume_run('r', lambda p, _: {
                'cost_usd': 0.01, 'success': 'false' if p['case_id'] == 'a' else True,
                'protocol_violation': 'false' if p['case_id'] == 'a' else {}, 'extra': float('nan'),
            })
            a, b = ledger.list_experiment_items('r')
            self.assertEqual((a['success'], a['protocol_violation']), (0, 0))
            self.assertIsNone(b['success'])
            self.assertEqual(b['protocol_violation'], -1)
            self.assertEqual(a['result']['_persistence'], 'degraded')
            self.assertEqual(result['summary']['groups']['A']['success_rate'], 0)
            self.assertEqual(result['spent_usd'], 0.02)

    def test_result_column_rejected_without_losing_charge(self):
        with Ledger(self.db) as ledger:
            ledger._conn.execute("CREATE TEMP TRIGGER reject_result BEFORE UPDATE OF result_json "
                                 "ON experiment_items BEGIN SELECT RAISE(ABORT, 'no result'); END")
            result = ExperimentRunner(ledger).resume_run('r', lambda *_: {'cost_usd': 0.12, 'success': True})
            self.assertEqual(result['spent_usd'], 0.12)
            self.assertEqual(result['status'], 'budget_violation')
            item = ledger.list_experiment_items('r')[0]
            self.assertIn('observation_missing', item['error_message'])
            self.assertIsNone(item['success'])
