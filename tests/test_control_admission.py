"""Control reservation admission with real temporary commits and fake native execution."""
import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import test_messaging_admission as admission_fixtures


class ControlAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.f = admission_fixtures.AdmissionTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.store = self.f.store
        self.store._controls = lambda: [json.loads(raw) for raw, in self.f.db.execute('SELECT data FROM controls')]
        self.store._history_outcome = lambda *args: self.f.events.append(('history', self.f.active))
        self.store._control_target = Mock(return_value=('fictional-turn', 'fictional-project',
            dict(path='fictional-transcript', inode=2, device=1, size=3, mtime_ns=4)))
        self.store._metadata = Mock(return_value=SimpleNamespace(st_ino=2, st_dev=1, st_size=3, st_mtime_ns=4))

    def lock_available_elsewhere(self):
        values = []
        def probe():
            got = self.store.lock.acquire(blocking=False)
            values.append(got)
            if got:
                self.store.lock.release()
        worker = threading.Thread(target=probe)
        worker.start(); worker.join(5)
        self.assertFalse(worker.is_alive())
        return values

    def invoke(self, admission=None, *, action='steer', execute=None):
        native = execute or Mock(return_value={'state': 'acknowledged' if action == 'steer' else 'no_op'})
        with patch.object(messaging.sys, 'platform', 'darwin'), \
                patch('codex_desktop_control.execute', native):
            result = self.store.owner_action(action, self.f.agent,
                'Check the fictional parser.' if action == 'steer' else '', self.f.ident,
                self.f.agents, author='motet', admission=admission)
        return result, native

    def test_admission_refusal_leaves_no_control_or_native_execution(self):
        for action in ('steer', 'interrupt'):
            with self.subTest(action=action):
                native = Mock(side_effect=AssertionError('Refused control executed'))
                with self.assertRaises(messaging.MessageNotSubmitted):
                    self.invoke(self.f.admission('controls', refuse=True, expected=0), action=action, execute=native)
                self.assertEqual(self.f.count('controls'), 0)
                self.assertFalse(self.f.db.in_transaction)
                native.assert_not_called()

    def test_commit_precedes_gate_exit_and_native_execution_runs_outside_locks(self):
        def execute(*args, **kwargs):
            self.assertFalse(self.f.active)
            self.assertFalse(self.f.db.in_transaction)
            self.assertEqual(self.f.count('controls'), 1)
            self.assertEqual(self.lock_available_elsewhere(), [True])
            return {'state': 'acknowledged'}
        admission = self.f.admission('controls')
        def held():
            self.assertEqual(self.lock_available_elsewhere(), [False])
            return admission()
        result, _ = self.invoke(held, execute=execute)
        self.assertEqual(result['state'], 'acknowledged')
        self.assertEqual(self.f.events[0:2], [('enter', 0), ('exit', 1)])

    def test_receipt_replay_bypasses_admission_and_native_execution(self):
        first, _ = self.invoke(self.f.admission('controls'))
        self.store._control_target.side_effect = AssertionError('Replay resolved a newer turn')
        native = Mock(side_effect=AssertionError('Replay executed'))
        second, _ = self.invoke(lambda: self.fail('Replay entered admission'), execute=native)
        self.assertEqual(second, first)
        self.assertEqual(self.f.count('controls'), 1)
        native.assert_not_called()

    def test_insert_failure_rolls_back_before_gate_exit_and_can_be_admitted_later(self):
        self.f.db.execute("CREATE TRIGGER fail_control BEFORE INSERT ON controls BEGIN SELECT RAISE(ABORT, 'fictional insert failure'); END")
        self.f.db.commit()
        native = Mock(side_effect=AssertionError('Failed reservation executed'))
        with self.assertRaises(sqlite3.IntegrityError):
            self.invoke(self.f.admission('controls', expected=0), execute=native)
        self.assertFalse(self.f.db.in_transaction)
        self.assertEqual(self.f.events[0:2], [('enter', 0), ('exit', 0)])
        native.assert_not_called()
        self.f.db.execute('DROP TRIGGER fail_control'); self.f.db.commit()
        result, native = self.invoke(self.f.admission('controls'))
        self.assertEqual(result['state'], 'acknowledged')
        native.assert_called_once()

    def test_frozen_preflight_failure_also_requires_admission_and_is_replayable(self):
        self.store._control_target.side_effect = messaging.MessagingError(409, 'Fictional active turn unavailable.')
        native = Mock(side_effect=AssertionError('Failed preflight executed'))
        with self.assertRaises(messaging.MessageNotSubmitted):
            self.invoke(self.f.admission('controls', refuse=True, expected=0), execute=native)
        self.assertEqual(self.f.count('controls'), 0)
        result, _ = self.invoke(self.f.admission('controls'), execute=native)
        self.assertEqual((result['state'], result['error']), ('failed', 'Fictional active turn unavailable.'))
        replay, _ = self.invoke(lambda: self.fail('Failed receipt was readmitted'), execute=native)
        self.assertEqual(replay, result)
        self.assertEqual(self.f.count('controls'), 1)
        native.assert_not_called()

    def test_no_admission_keeps_the_existing_direct_control_path(self):
        result, native = self.invoke()
        self.assertEqual(result['state'], 'acknowledged')
        native.assert_called_once()
        self.assertFalse(any(event[0] == 'enter' for event in self.f.events))


if __name__ == '__main__':
    unittest.main()
