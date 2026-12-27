"""The owner Open freezes authority without adding a lease or changing its lock."""
from contextlib import contextmanager
import sqlite3
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import peer_admin as admin
import peer_bridge
import test_codex_waiting as waiting


@contextmanager
def fixture():
    case = waiting.WaitingTests
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(case.__unittest_skip_why__)
    test = case('runTest')
    test.setUp()
    try:
        test.queued()
        [item] = test.waiting()
        yield test, {'item_id': item['item_id']}
    finally:
        test.tearDown()
        test.doCleanups()


class PreparationTests(unittest.TestCase):
    def refused(self, call):
        try:
            call()
        except Exception as error:
            self.assertIsInstance(error, peer_bridge.PeerError)
            self.assertEqual(error.status, 409)
        else:
            self.fail('An unavailable preparation must be refused.')

    def test_record_refuses_a_preparation_it_did_not_issue(self):
        with fixture() as (f, data), f.store.lock:
            before = f.store.db.total_changes
            self.refused(lambda: admin.record_opened(f.store, object()))
            self.assertEqual(f.store.db.total_changes, before)

    def test_record_refuses_an_already_used_preparation(self):
        with fixture() as (f, data), f.store.lock:
            prepared = admin.prepare_open(f.store, data, admin._caught_up)
            admin.record_opened(f.store, prepared)
            before = f.store.db.total_changes
            self.refused(lambda: admin.record_opened(f.store, prepared))
            self.assertEqual(f.store.db.total_changes, before)

    def test_preparation_freezes_the_item_and_native_pin(self):
        with fixture() as (f, data), f.store.lock:
            prepared = admin.prepare_open(f.store, data, admin._caught_up)
            with self.assertRaises(TypeError):
                prepared.item['row']['path'] = 'different-log'
            with self.assertRaises(AttributeError):
                prepared.pin = ()
            row = dict(prepared.item['row'])
            row['path'] = 'different-log'
            self.assertNotEqual(row['path'], prepared.item['row']['path'])
            observed = []
            def verify(store, current, name):
                observed.append(current['path'])
                current['path'] = 'different-log'
            self.assertIsNone(admin.verify_open(f.store, prepared, verify))
            self.assertEqual(observed, [prepared.item['row']['path']])
            self.assertNotEqual(prepared.item['row']['path'], 'different-log')

    def test_preparation_cannot_be_recorded_by_another_store(self):
        with fixture() as (f, data), f.store.lock:
            prepared = admin.prepare_open(f.store, data, admin._caught_up)
            self.refused(lambda: admin.record_opened(SimpleNamespace(db=f.store.db), prepared))

    def test_a_fabricated_copy_has_no_record_authority(self):
        with fixture() as (f, data), f.store.lock:
            prepared = admin.prepare_open(f.store, data, admin._caught_up)
            forged = type(prepared)(prepared.item, prepared.pin)
            self.refused(lambda: admin.record_opened(f.store, forged))

    def test_altered_binding_refuses_before_the_final_verifier(self):
        with fixture() as (f, data), f.store.lock:
            prepared = admin.prepare_open(f.store, data, admin._caught_up)
            object.__setattr__(prepared, 'pin', ())
            with patch.object(admin, '_caught_up') as verify:
                self.refused(lambda: admin.verify_open(f.store, prepared, verify))
            verify.assert_not_called()

    def test_altered_item_refuses_before_the_final_verifier(self):
        with fixture() as (f, data), f.store.lock:
            prepared = admin.prepare_open(f.store, data, admin._caught_up)
            object.__setattr__(prepared, 'item', dict(prepared.item))
            with patch.object(admin, '_caught_up') as verify:
                self.refused(lambda: admin.verify_open(f.store, prepared, verify))
            verify.assert_not_called()

    def test_nested_frozen_collections_and_the_verifier_copy_are_independent(self):
        original = {'events': [{'name': 'fictional event'}]}
        frozen = admin._freeze(original)
        with self.assertRaises(TypeError):
            frozen['events'][0]['name'] = 'changed'
        with self.assertRaises(AttributeError):
            frozen['events'].append({})
        original['events'][0]['name'] = 'changed'
        self.assertEqual(frozen['events'][0]['name'], 'fictional event')
        copy = admin._thaw(frozen)
        self.assertIsInstance(copy, dict)
        self.assertIsInstance(copy['events'], list)
        self.assertIsInstance(copy['events'][0], dict)
        copy['events'][0]['name'] = 'changed again'
        self.assertEqual(frozen['events'][0]['name'], 'fictional event')

    def test_a_failed_journal_does_not_restore_used_authority(self):
        with fixture() as (f, data), f.store.lock:
            prepared = admin.prepare_open(f.store, data, admin._caught_up)
            with patch.object(admin.lifecycle, 'record_event', side_effect=sqlite3.OperationalError('fixture failure')):
                with self.assertRaises(sqlite3.OperationalError):
                    admin.record_opened(f.store, prepared)
            self.refused(lambda: admin.record_opened(f.store, prepared))

    def test_click_keeps_the_lock_and_live_verifier_around_the_app_check(self):
        with fixture() as (f, data):
            order = []
            original = admin._caught_up
            def verify(store, row, name):
                self.assertTrue(store.lock._is_owned())
                order.append('verify')
                return original(store, row, name)
            def running():
                self.assertTrue(f.store.lock._is_owned())
                order.append('running')
                return True
            def launch(uri):
                self.assertTrue(f.store.lock._is_owned())
                order.append('launch')
                self.assertEqual(uri, 'codex://threads/' + f.cedar['native_id'])
            f.store.codex_app_running, f.store.codex_open = running, launch
            record = admin.record_opened
            def recorded(store, prepared):
                self.assertTrue(store.lock._is_owned())
                order.append('record')
                return record(store, prepared)
            with patch.object(admin, '_caught_up', side_effect=verify), \
                    patch.object(admin, 'record_opened', side_effect=recorded):
                self.assertEqual(admin.open_waiting(f.store, data), {'status': 'opened', 'message': ''})
            self.assertEqual(order, ['verify', 'running', 'verify', 'launch', 'record'])


if __name__ == '__main__':
    unittest.main()
