"""Late native changes veto Open on the existing click and idle paths."""
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_wake as wake
import peer_admin as admin
import test_codex_waiting as click_fixture
import test_officer_wake as idle_fixture


@contextmanager
def fixture(case):
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(case.__unittest_skip_why__)
    current = case('runTest')
    current.setUp()
    try:
        yield current
    finally:
        try:
            current.tearDown()
        finally:
            current.doCleanups()


def change_native(current, row, kind):
    if kind == 'archive':
        with sqlite3.connect(Path(current.sessions).parent / 'state_5.sqlite') as db:
            db.execute('UPDATE threads SET archived=1 WHERE id=?', (row['agent'][2:],))
    else:
        event = 'turn_aborted' if kind == 'stop' else 'task_started'
        current.append(row['path'], 'event_msg', {'type': event, 'turn_id': 'fictional-late-turn'})


@unittest.skipIf(os.name == 'nt', 'Native Open fixtures use POSIX identity checks.')
class OpenOrderTests(unittest.TestCase):
    def test_click_rechecks_after_the_app_check_and_vetoes_late_native_changes(self):
        for change in ('stop', 'archive', 'start'):
            with self.subTest(change=change), fixture(click_fixture.WaitingTests) as current:
                _, row, _ = current.queued()
                [item] = current.waiting()
                changed = []

                def running():
                    change_native(current, row, change)
                    changed.append(True)
                    return True

                current.store.codex_app_running = running
                result = admin.open_waiting(current.store, {'item_id': item['item_id']})
                self.assertEqual(changed, [True])
                self.assertEqual(result['status'], 'not_opened')
                self.assertEqual(current.opened, [])
                self.assertEqual(current.store.db.execute(
                    "SELECT COUNT(*) FROM peer_execution_events WHERE request_id=? AND kind='owner_opened'",
                    (row['request_id'],)).fetchone(), (0,))

    def test_idle_keeps_its_shared_verifier_and_vetoes_changes_after_reservation(self):
        for change in ('input', 'stop', 'archive', 'start'):
            with self.subTest(change=change), fixture(idle_fixture.WakeTests) as current:
                row = current.owner()
                running = Mock(return_value=True)
                current.store.codex_app_running = running

                def altered():
                    if change == 'input':
                        current.idle.return_value = 0
                    else:
                        change_native(current.f, row, change)

                with current.after_reservation(row['request_id'], altered):
                    wake.tick(current.store)
                # The shared quiet verifier already checks the app at the base;
                # the host idle path adds no separate check around that verifier.
                self.assertEqual(running.call_count, 1 if change in ('input', 'archive') else 2)
                self.assertEqual(current.opened, [])
                self.assertEqual(wake.record(current.store, row['request_id'])['outcome'], 'attempted')

    def test_an_unavailable_waiting_read_does_not_open_a_peer_chat(self):
        with fixture(idle_fixture.WakeTests) as current:
            _, row, _ = current.f.queued()
            current.f.now += 120
            with patch.object(admin, 'waiting_items',
                              side_effect=admin.ReadUnavailable('Fictional waiting read unavailable.')):
                with self.assertRaises(admin.ReadUnavailable):
                    wake.tick(current.store)
            self.assertEqual(current.opened, [])
            self.assertIsNone(wake.record(current.store, row['request_id']))


if __name__ == '__main__':
    unittest.main()
