"""Fictional private reports; no providers, repositories or owner working files."""
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_fix_store as faults
import private_storage


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name)) / 'fictional-private-state'
        private_storage.make_private_folder(str(self.root))
        self.path = self.root / 'faults.sqlite3'
        self.tick = 10
        self.store = faults.Store(self.path, code_folder='fictional-code', clock=lambda: self.tick)
        self.addCleanup(lambda: self.store.close())

    def fault(self, name='main', line=7):
        return {'exception': 'ValueError', 'frames': [{'file': 'src/example.py', 'function': name, 'line': line}],
                'outside_frames': True, 'label': 'POST /ask', 'fingerprint': 'ignored-untrusted-value'}

    def add(self, name='main', version='0.1'):
        return self.store.record_fault(self.fault(name), version=version)

    def owner(self, answer='fictional-answer'):
        return self.store.admit_owner(answer, {'what': 'A fictional fault.', 'steps': 'Open the fictional box.',
                                             'area': 'Message box'}, version='0.1')

    def test_private_persistent_structured_report(self):
        fault = self.fault()
        fault['message'] = 'Do not retain arbitrary exception text.'
        report = self.store.record_fault(fault, version='0.1')
        self.assertRegex(report['id'], r'^[0-9a-f]{8}$')
        self.assertEqual(report['kind'], 'F1')
        self.assertEqual(report['count'], 1)
        self.assertNotIn('Do not retain', json.dumps(report))
        self.assertNotIn('ignored-untrusted-value', json.dumps(report))
        fault['frames'].clear()
        self.store.close()
        self.store = faults.Store(self.path, code_folder='fictional-code')
        self.assertEqual(self.store.get(report['id']), report)
        private_storage.check_private(self.path, single_link=True)
        report['evidence'].clear()
        self.assertTrue(self.store.get(report['id'])['evidence'])

    def test_repeat_ignores_line_number_and_keeps_newest_three_occurrences(self):
        report = self.add()
        for line in range(10, 14):
            self.tick += 1
            repeated = self.store.record_fault(self.fault(line=line), version='0.1')
        self.assertEqual(repeated['id'], report['id'])
        self.assertEqual(repeated['count'], 5)
        self.assertEqual(repeated['first_seen'], 10)
        self.assertEqual(repeated['last_seen'], 14)
        self.assertEqual([e['frames'][0]['line'] for e in repeated['evidence']['occurrences']], [11, 12, 13])
        self.assertNotEqual(self.add('other')['id'], report['id'])

    def test_five_reports_and_overflow_oldest_count(self):
        first = self.add('first')
        for n in range(4):
            self.tick += 1
            self.add('routine' + str(n))
        self.assertIsNone(self.add('sixth'))
        self.assertEqual(len(self.store.list_reports()), 5)
        self.assertEqual(self.store.get(first['id'])['other_faults_since'], 1)
        self.assertIsNone(self.add('sixth'))
        self.assertEqual(self.store.get(first['id'])['other_faults_since'], 1)
        self.assertEqual(self.add('first')['count'], 2)
        self.assertEqual(self.store.get(first['id'])['other_faults_since'], 1)

    def test_overflow_dedup_survives_restart_and_is_version_bound(self):
        first = self.add('first')
        for n in range(4):
            self.tick += 1
            self.add('routine' + str(n))
        self.assertIsNone(self.add('overflow'))
        self.store.close()
        self.store = faults.Store(self.path, code_folder='fictional-code')
        self.assertIsNone(self.add('overflow'))
        self.assertEqual(self.store.get(first['id'])['other_faults_since'], 1)
        self.assertIsNone(self.add('overflow', version='0.2'))
        self.assertEqual(self.store.get(first['id'])['other_faults_since'], 2)
        self.store.dismiss(first['id'], 'fictional-dismiss', version='0.1')
        self.assertIsNotNone(self.add('overflow'))

    def test_owner_admission_replay_and_capacity_are_durable(self):
        result = self.owner()
        changed = self.store.admit_owner('fictional-answer', {'what': 'Different.', 'steps': 'Different.', 'area': 'Different.'}, version='0.1')
        self.assertEqual(changed, result)
        self.assertEqual(self.store.get(result['report']['id'])['count'], 1)
        for n in range(4):
            self.add('routine' + str(n))
        overflow = self.owner('overflow-answer')
        self.assertEqual(overflow['status'], 'capacity')
        before = self.store.list_reports()[0]['other_faults_since']
        self.assertEqual(self.owner('overflow-answer'), overflow)
        self.assertEqual(self.store.list_reports()[0]['other_faults_since'], before)
        self.store.close()
        self.store = faults.Store(self.path, code_folder='fictional-code')
        self.assertEqual(self.store.admission('fictional-answer'), result)

    def test_disabled_gate_hides_cards_and_refuses_new_fix_without_deleting(self):
        report = self.add()
        self.store.code_folder = None
        self.assertEqual(self.store.list_reports(), [])
        self.assertIsNone(self.store.get(report['id']))
        self.assertIsNone(self.add('hidden'))
        self.assertEqual(self.owner()['status'], 'disabled')
        self.assertIsNone(self.store.admission('fictional-answer'))
        with self.assertRaises(faults.StoreError):
            self.store.reserve(report['id'], 'fictional-start')
        self.store.code_folder = lambda: 'fictional-code'
        self.assertEqual(len(self.store.list_reports()), 1)
        self.assertEqual(self.owner()['status'], 'admitted')

    def test_disabled_gate_never_returns_saved_owner_admission(self):
        result = self.owner()
        self.store.code_folder = None
        self.assertIsNone(self.store.admission('fictional-answer'))
        self.assertEqual(self.owner(), {'status': 'disabled', 'report': None})
        self.store.code_folder = 'fictional-code'
        self.assertEqual(self.owner(), result)

    def test_stop_fences_late_receipt_and_operations_are_action_bound(self):
        report = self.add()
        self.store.reserve(report['id'], 'fictional-start')
        with self.assertRaises(faults.StoreError):
            self.store.dismiss(report['id'], 'fictional-start', version='0.1')
        self.store.stop(report['id'], 'fictional-stop')
        self.assertEqual(self.store.settle('fictional-start', 'fixing')['status'], 'cancelled')
        self.assertEqual(self.store.get(report['id'])['state'], 'stopped')
        self.assertEqual(self.store.list_reports()[0]['id'], report['id'])

    def test_dismiss_quiets_only_that_version(self):
        report = self.add()
        out = self.store.dismiss(report['id'], 'fictional-dismiss', version='0.1')
        self.assertEqual(self.store.dismiss(report['id'], 'fictional-dismiss', version='0.1'), out)
        self.assertIsNone(self.add())
        self.assertEqual(self.store.list_reports(), [])
        self.assertIsNotNone(self.add(version='0.2'))

    def set_report_state(self, report_id, state):
        # Seed each state independently so the action tests cover the complete
        # table without granting the action under test a preceding transition.
        with self.store._transaction():
            self.store.db.execute('UPDATE reports SET state=? WHERE id=?', (state, report_id))

    def test_stop_state_matrix_preserves_completed_or_dismissed_reports(self):
        allowed = {'starting', 'fixing', 'reviewing', 'ready', 'message_unknown'}
        unchanged = {'merged', 'dismissed', 'stopped'}
        refused = {'open', 'merging', 'merge_unknown'}
        self.assertEqual(allowed | unchanged | refused, set(faults.STATES))
        for current in sorted(faults.STATES):
            with self.subTest(current=current):
                report = self.add('stop-' + current)
                self.set_report_state(report['id'], current)
                before = self.store._get(report['id'])
                op_id = 'stop-' + current
                if current in refused:
                    with self.assertRaises(faults.StoreError):
                        self.store.stop(report['id'], op_id)
                    self.assertIsNone(self.store.outcome(op_id))
                    self.assertEqual(self.store._get(report['id']), before)
                else:
                    result = self.store.stop(report['id'], op_id)
                    expected = 'stopped' if current in allowed else current
                    self.assertEqual(result['status'], expected)
                    self.assertEqual(self.store._get(report['id'])['state'], expected)
                    self.assertEqual(self.store.stop(report['id'], op_id), result)
                    if current in unchanged:
                        self.assertEqual(self.store._get(report['id']), before)
                # Keep this matrix independent of the five-card limit.
                self.set_report_state(report['id'], 'dismissed')

    def test_stop_after_merged_settlement_keeps_merged_and_cannot_reopen(self):
        report = self.add()
        self.store.reserve(report['id'], 'fictional-start')
        self.store.settle('fictional-start', 'ready')
        self.store.reserve(report['id'], 'fictional-merge', state='merging', expected_state='ready')
        merged = self.store.settle('fictional-merge', 'merged', fix={'S': 'fictional-commit'})
        before = self.store.get(report['id'])
        result = self.store.stop(report['id'], 'fictional-chat-ended')
        self.assertEqual(result['status'], 'merged')
        self.assertEqual(self.store.get(report['id']), before)
        self.assertEqual(self.store.settle('fictional-merge', 'stopped'), merged)
        self.assertEqual(self.store.get(report['id'])['state'], 'merged')
        self.store.dismiss(report['id'], 'fictional-dismiss', version='0.1')
        result = self.store.stop(report['id'], 'fictional-late-stop')
        self.assertEqual(result['status'], 'dismissed')
        self.assertEqual(self.store.list_reports(), [])
        self.assertEqual(self.store.get(report['id'])['state'], 'dismissed')

    def test_dismiss_state_matrix_refuses_only_the_running_push(self):
        for current in sorted(faults.STATES):
            with self.subTest(current=current):
                report = self.add('dismiss-' + current)
                self.set_report_state(report['id'], current)
                before = self.store._get(report['id'])
                op_id = 'dismiss-' + current
                if current == 'merging':
                    with self.assertRaises(faults.StoreError):
                        self.store.dismiss(report['id'], op_id, version='0.1')
                    self.assertEqual(self.store._get(report['id']), before)
                    self.assertIsNone(self.store.outcome(op_id))
                else:
                    result = self.store.dismiss(report['id'], op_id, version='0.1')
                    self.assertEqual(result['status'], 'dismissed')
                    self.assertEqual(self.store._get(report['id'])['state'], 'dismissed')
                    self.assertEqual(self.store.dismiss(report['id'], op_id, version='0.2'), result)
                    if current == 'dismissed':
                        self.assertEqual(self.store._get(report['id']), before)
                self.set_report_state(report['id'], 'dismissed')

    def test_dismiss_old_card_quiets_the_running_version_until_the_next_version(self):
        report = self.add(version='0.1')
        self.store.dismiss(report['id'], 'fictional-dismiss', version='0.2')
        self.assertIsNone(self.add(version='0.2'))
        self.assertEqual(self.store.list_reports(), [])
        self.assertIsNotNone(self.add(version='0.3'))

    def test_dismiss_requires_valid_running_version_before_any_mutation(self):
        report = self.add()
        with self.assertRaises(TypeError):
            self.store.dismiss(report['id'], 'fictional-missing-version')
        for version in ('', None, 'invalid\nversion'):
            with self.subTest(version=version), self.assertRaises(faults.StoreError):
                self.store.dismiss(report['id'], 'fictional-invalid-version', version=version)
        self.assertEqual(self.store.get(report['id']), report)
        self.assertIsNone(self.store.outcome('fictional-missing-version'))
        self.assertIsNone(self.store.outcome('fictional-invalid-version'))

    def test_dismiss_replay_and_already_dismissed_noop_do_not_quiet_a_later_version(self):
        report = self.add(version='0.1')
        result = self.store.dismiss(report['id'], 'fictional-dismiss', version='0.2')
        self.assertEqual(self.store.dismiss(report['id'], 'fictional-dismiss', version='0.3'), result)
        later = self.store.dismiss(report['id'], 'fictional-new-dismiss', version='0.3')
        self.assertEqual(later['status'], 'dismissed')
        self.assertIsNotNone(self.add(version='0.3'))

    def test_collision_retries_and_never_reuses_old_identifier(self):
        with patch.object(faults.secrets, 'token_hex', side_effect=['12345678', '12345678', 'abcdef01']):
            first = self.add()
            second = self.add('other')
        self.assertEqual((first['id'], second['id']), ('12345678', 'abcdef01'))

    def test_reservation_replay_single_active_and_late_settle_fence(self):
        report = self.add()
        other = self.add('other')
        reservation = self.store.reserve(report['id'], 'fictional-start', fix={'U': 'fictional-bound-origin'})
        self.assertEqual(self.store.reserve(report['id'], 'fictional-start'), reservation)
        with self.assertRaises(faults.StoreError):
            self.store.reserve(other['id'], 'fictional-other-start')
        self.store.code_folder = None
        settled = self.store.settle('fictional-start', 'fixing', fix={'run_id': 'fictional-run'})
        self.assertEqual(settled['fix']['U'], 'fictional-bound-origin')
        self.store.code_folder = 'fictional-code'
        next_op = self.store.reserve(report['id'], 'fictional-review', state='reviewing', expected_state='fixing')
        self.store.dismiss(report['id'], 'fictional-dismiss', version='0.1')
        self.assertEqual(self.store.settle('fictional-review', 'ready')['status'], 'cancelled')
        self.assertEqual(self.store.get(report['id'])['state'], 'dismissed')
        self.assertEqual(next_op['status'], 'reserved')
        self.assertEqual(self.store.settle('fictional-start', 'fixing'), settled)

    def test_dismiss_refuses_only_merging_and_stale_state_refuses(self):
        report = self.add()
        with self.assertRaises(faults.StoreError):
            self.store.reserve(report['id'], 'fictional-wrong-state', expected_state='ready')
        self.store.reserve(report['id'], 'fictional-start')
        self.store.settle('fictional-start', 'ready')
        self.store.reserve(report['id'], 'fictional-merge', state='merging', expected_state='ready')
        with self.assertRaises(faults.StoreError):
            self.store.dismiss(report['id'], 'fictional-dismiss', version='0.1')
        self.store.settle('fictional-merge', 'merge_unknown')
        self.store.dismiss(report['id'], 'fictional-dismiss', version='0.1')

    def test_failed_transaction_rolls_back_admission_and_can_retry(self):
        original = self.store._get
        with patch.object(self.store, '_get', side_effect=RuntimeError('fictional failure')):
            with self.assertRaises(RuntimeError):
                self.owner()
        self.assertEqual(self.store.list_reports(), [])
        self.assertIsNone(self.store.admission('fictional-answer'))
        self.assertEqual(self.owner()['status'], 'admitted')

    def test_two_connections_admit_one_owner_report(self):
        other = faults.Store(self.path, code_folder='fictional-code')
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)
        results, errors = [], []
        def admit(store):
            try:
                barrier.wait(timeout=5)
                results.append(store.admit_owner('same-answer', {'what': 'Fictional fault.', 'steps': 'Fictional steps.', 'area': 'Box'}, version='0.1'))
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=admit, args=(store,)) for store in (self.store, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive(), 'Report transaction did not finish')
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.store.list_reports()), 1)

    def test_untrusted_label_or_path_never_enters_store(self):
        fault = self.fault()
        fault['label'] = 'GET /private-sentinel'
        with self.assertRaises(faults.StoreError):
            self.store.record_fault(fault, version='0.1')
        fault = self.fault()
        fault['frames'][0]['file'] = '/fictional/private-path.py'
        with self.assertRaises(faults.StoreError):
            self.store.record_fault(fault, version='0.1')
        self.assertEqual(self.store.list_reports(), [])

    def test_duplum_frame_is_saved_and_escape_paths_are_refused(self):
        fault = self.fault()
        fault['frames'][0]['file'] = 'duplum/src/duplum/continued_chats.py'
        report = self.store.record_fault(fault, version='0.1')
        self.assertEqual(report['evidence']['occurrences'][0]['frames'], fault['frames'])
        for path in ('duplum/private.py', 'duplum/src-neighbor/private.py',
                     'duplum/src/../private.py', '/duplum/src/private.py'):
            with self.subTest(path=path):
                fault['frames'][0]['file'] = path
                with self.assertRaises(faults.StoreError):
                    self.store.record_fault(fault, version='0.1')

    def test_route_templates_never_echo_identifiers_or_query(self):
        self.assertEqual(faults.route_label('GET', '/api/new-chat/attempts/sentinel-private-id?key=secret'),
                         'GET /api/new-chat/attempts/<id>')
        self.assertEqual(faults.route_label('GET', '/api/new-chat/folders/sentinel-project-slug'), 'GET other')
        self.assertEqual(faults.route_label('POST', '/officer/self/proposal'), 'POST /officer/self/proposal')
        self.assertEqual(faults.route_label('GET', '/unrecognized-sentinel'), 'GET other')
        self.assertTrue(faults.valid_label(faults.BACKGROUND_LABEL))
        self.assertFalse(faults.valid_label('background sentinel-thread'))


if __name__ == '__main__':
    unittest.main()
