"""The proof driver exercises real private storage and fictional native transcripts."""
from contextlib import closing, redirect_stderr
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

from duplum import alone, peer_bridge, peer_progress, private_storage
from duplum.alone_driver import Driver
from duplum.codex_readiness import PinnedDirectory
from duplum.peer_bridge import PeerRetry


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / 'fictional-project'
        self.project.mkdir()
        self.native = self.root / 'native'
        self.sessions = self.native / 'sessions'
        self.claude = self.root / 'other-provider'
        for folder in (self.native, self.sessions, self.claude):
            private_storage.make_private_folder(str(folder))
        self.now = time.time()
        self.pinned = str(uuid.uuid4())
        self.titles = {}
        self.failed = False
        self.codex = SimpleNamespace(available=True, app_running=lambda: True)
        self.write_chat(self.pinned, 'Atlas')

    def private_bytes(self, path, data):
        fd = private_storage.open_private_rw(str(path), True)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, data)
        finally:
            os.close(fd)

    def write_chat(self, ident, title):
        path = self.sessions / ('rollout-' + ident + '.jsonl')
        payload = dict(id=ident, cwd=str(self.project), source='vscode', originator='Codex Desktop')
        self.private_bytes(path, (json.dumps(dict(type='session_meta', payload=payload)) + '\n').encode('utf-8'))
        os.utime(path, (self.now, self.now))
        self.titles[ident] = title
        self.private_bytes(self.native / 'session_index.jsonl', ''.join(
            json.dumps(dict(id=key, thread_name=value)) + '\n' for key, value in self.titles.items()).encode('utf-8'))

    def _new_directory(self):
        return PinnedDirectory(str(self.native), str(self.claude), chat='x:' + self.pinned,
                               project=str(self.project), codex=self.codex,
                               worker_failed=lambda: self.failed or self.store.worker_failed, now=lambda: self.now,
                               cache_seconds=0, max_scan_seconds=1)

    def complete(self, directory):
        for _ in range(100):
            directory.refresh(force=True)
            if directory.status()['complete']:
                return
        self.fail('The fictional native directory did not complete: ' + repr(directory.status()))

    def entries(self, directory):
        result = directory.list_agents(provider='codex')
        self.assertIsNone(result['next_cursor'])
        return {entry['agent_id']: entry for entry in result['agents']}

    def service(self):
        state = self.root / ('state-' + str(uuid.uuid4()))
        alone.initialize(str(state))
        store = alone.AloneStore(str(state), str(self.sessions))
        self.addCleanup(store.close)
        self.store = store
        store.codex.available = True
        store.codex.app_running = lambda: True
        self.codex = store.codex
        directory = self._new_directory()
        store.shared.directory = directory
        self.complete(directory)
        credential = peer_bridge.initialize_service(store.db, dict(providers=['codex'], history_days='all',
                                                                   project_allow=[str(self.project)]))
        return store, directory, dict(id=credential['credential_id'], secret=credential['secret'])

    def fixture(self):
        self.store, self.directory, self.credential = self.service()
        self.log = self.root / 'queue.jsonl'
        self.cli = self.root / 'queue-fixture'
        program = ('#!' + sys.executable + '\n'
                   'import json,sys\n'
                   'with open(' + repr(str(self.log)) + ', "a", encoding="utf-8") as output:\n'
                   ' output.write(json.dumps(sys.argv[1:]) + "\\n")\n')
        self.private_bytes(self.cli, program.encode('utf-8'))
        if os.name != 'nt':
            self.cli.chmod(0o700)
        self.driver = Driver(self.store, str(self.cli))
        entry = self.entries(self.directory)['x:' + self.pinned]
        self.client = str(uuid.uuid4())
        self.store.shared.send(self.credential, entry['agent_id'], entry['identity_revision'],
                               'Fictional question.', self.client)
        return self.row()

    def row(self):
        return json.loads(self.store.db.execute('SELECT data FROM requests').fetchone()[0])

    def append(self, kind, **payload):
        path = self.sessions / ('rollout-' + self.pinned + '.jsonl')
        with path.open('ab') as output:
            output.write((json.dumps(dict(type=kind, payload=payload)) + '\n').encode('utf-8'))

    def launches(self):
        return [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()] if self.log.exists() else []

    def assert_outside_writer(self):
        self.assertFalse(self.store.lock._is_owned())
        self.assertFalse(self.store.db.in_transaction)

    def bind(self, row, *, mixed=False):
        turn = 'fictional-turn'
        self.append('event_msg', type='task_started', turn_id=turn)
        self.append('response_item', type='message', role='user', turn_id=turn,
                    content=[dict(type='input_text', text=row['envelope'])])
        if mixed:
            self.append('response_item', type='message', role='user', turn_id=turn,
                        content=[dict(type='input_text', text='Unrelated fictional input.')])
        return turn

    @unittest.skipIf(os.name == 'nt', 'The executable queue fixture is a POSIX script.')
    def test_real_queue_launches_once_to_exact_pin_after_both_durable_markers(self):
        expected = self.fixture()
        real_popen = subprocess.Popen
        calls = []

        def launch(argv, **kwargs):
            self.assert_outside_writer()
            with closing(sqlite3.connect(str(Path(self.store.state_dir) / alone.DATABASE))) as check:
                saved = json.loads(check.execute('SELECT data FROM requests').fetchone()[0])
                launched = check.execute('SELECT launched FROM shared_bridge_requests').fetchone()[0]
            self.assertTrue(saved['launched'])
            self.assertIsNotNone(launched)
            calls.append(argv)
            return real_popen(argv, **kwargs)

        authorize = self.store.shared.authorize

        def checked_authorize(row):
            self.assert_outside_writer()
            return authorize(row)

        poll = self.store.codex._poll

        def checked_poll(*args, **kwargs):
            self.assert_outside_writer()
            return poll(*args, **kwargs)

        with patch.object(self.store.shared, 'authorize', side_effect=checked_authorize), \
                patch('duplum.codex_delivery.subprocess.Popen', side_effect=launch), \
                patch.object(self.store.codex, '_poll', side_effect=checked_poll):
            self.driver.tick()
            self.driver.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.launches(), [['queue', '--thread', self.pinned, '--message', expected['envelope']]])
        self.assertEqual(self.row()['state'], 'queued')
        self.assertTrue(self.row()['launched'])

    @unittest.skipIf(os.name == 'nt', 'The executable queue fixture is a POSIX script.')
    def test_bound_marker_answer_is_published_and_same_request_does_not_launch_again(self):
        self.fixture()
        self.driver.tick()
        row = self.row()
        turn = self.bind(row)
        self.driver.tick()
        self.assertEqual(self.row()['bound_turn'], turn)
        self.append('event_msg', type='task_complete', turn_id=turn,
                    last_agent_message='WATCH_REPLY ' + row['request_id'] + '\nFictional answer.')
        self.driver.tick()
        self.assertEqual((self.row()['state'], self.row()['reply']), ('answered', 'Fictional answer.'))
        progress = peer_progress.load(self.store.db, row['request_id'])
        for field in ('accepted_at', 'started_at', 'last_checked_at', 'ended_at'):
            self.assertIsNotNone(progress[field], field)
        self.assertLessEqual(progress['accepted_at'], progress['started_at'])
        self.assertLessEqual(progress['started_at'], progress['ended_at'])
        entry = self.entries(self.directory)['x:' + self.pinned]
        result = self.store.shared.send(self.credential, entry['agent_id'], entry['identity_revision'],
                                        'Fictional question.', self.client)
        self.assertTrue(result['duplicate'])
        self.driver.tick()
        self.assertEqual(len(self.launches()), 1)

    @unittest.skipIf(os.name == 'nt', 'The executable queue fixture is a POSIX script.')
    def test_mixed_input_withholds_the_exact_bound_answer(self):
        self.fixture()
        self.driver.tick()
        row = self.row()
        turn = self.bind(row, mixed=True)
        self.append('event_msg', type='task_complete', turn_id=turn,
                    last_agent_message='WATCH_REPLY ' + row['request_id'] + '\nFictional private answer.')
        self.driver.tick()
        current = self.row()
        self.assertEqual(current['bound_turn'], turn)
        self.assertEqual((current['state'], current['reply']), ('unknown', ''))
        self.assertTrue(current['tracking_stopped'])
        self.assertIn('withheld', current['error'])
        self.assertNotIn('Fictional private answer.', json.dumps(current))
        self.assertEqual(len(self.launches()), 1)

    @unittest.skipIf(os.name == 'nt', 'Codex dispatch is unsupported on Windows.')
    def test_transient_authorization_rolls_back_and_retries_before_launch(self):
        initial = self.fixture()
        authorize = self.store.shared.authorize

        def partial_authorize(row):
            row['launched'] = True
            self.store.db.execute('UPDATE shared_bridge_requests SET launched=123')
            raise sqlite3.OperationalError('Fictional transient write conflict.')

        with patch.object(self.store.shared, 'authorize', side_effect=partial_authorize), \
                patch.object(self.store.codex, '_queue_codex') as queue:
            self.driver.tick()
            queue.assert_not_called()
        self.assertEqual(self.row(), initial)
        self.assertIsNone(self.store.db.execute('SELECT launched FROM shared_bridge_requests').fetchone()[0])
        with patch.object(self.store.shared, 'authorize', wraps=authorize), \
                patch.object(self.store.codex, '_queue_codex', return_value=('queued', '')) as queue:
            self.driver.tick()
            self.driver.tick()
        self.assertEqual(queue.call_count, 1)
        self.assertTrue(self.row()['launched'])

    @unittest.skipIf(os.name == 'nt', 'Codex dispatch is unsupported on Windows.')
    def test_partial_native_tail_refusal_remains_retryable_without_launch_markers(self):
        initial = self.fixture()
        with patch.object(self.store.shared, 'authorize', side_effect=PeerRetry(409, 'Fictional partial tail.')), \
                patch.object(self.store.codex, '_queue_codex') as queue:
            self.driver.tick()
        queue.assert_not_called()
        self.assertEqual(self.row(), initial)
        self.assertIsNone(self.store.db.execute('SELECT launched FROM shared_bridge_requests').fetchone()[0])

    @unittest.skipIf(os.name == 'nt', 'The executable queue fixture is a POSIX script.')
    def test_postlaunch_write_failure_and_restart_never_launches_again(self):
        self.fixture()
        saved_write = self.store._write_request

        def fail_postlaunch(row, *args, **kwargs):
            if row.get('state') == 'queued':
                raise sqlite3.OperationalError('Fictional final write conflict.')
            return saved_write(row, *args, **kwargs)

        with patch.object(self.store, '_write_request', side_effect=fail_postlaunch):
            self.driver.tick()
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.row()['state'], 'sending')
        self.assertTrue(self.row()['launched'])
        state = self.store.state_dir
        self.store.close()
        self.store = alone.AloneStore(state, str(self.sessions))
        self.addCleanup(self.store.close)
        self.store.codex.available = True
        self.store.codex.app_running = lambda: True
        self.codex = self.store.codex
        self.directory = self._new_directory()
        self.store.shared.directory = self.directory
        self.driver = Driver(self.store, str(self.cli))
        self.driver.tick()
        self.assertEqual(self.row()['state'], 'unknown')
        self.assertEqual(len(self.launches()), 1)

    @unittest.skipIf(os.name == 'nt', 'The executable queue fixture is a POSIX script.')
    def test_postlaunch_write_failure_in_the_same_process_never_launches_again(self):
        self.fixture()
        saved_write = self.store._write_request

        def fail_postlaunch(row, *args, **kwargs):
            if row.get('state') == 'queued':
                raise sqlite3.OperationalError('Fictional final write conflict.')
            return saved_write(row, *args, **kwargs)

        with patch.object(self.store, '_write_request', side_effect=fail_postlaunch):
            self.driver.tick()
        self.assertEqual(self.row()['state'], 'sending')
        self.assertTrue(self.row()['launched'])
        self.driver.tick()
        self.assertEqual(self.row()['state'], 'unknown')
        self.assertEqual(len(self.launches()), 1)

    def test_current_row_gate_compares_the_exact_durable_row_and_rejects_missing_rows(self):
        selected = self.fixture()
        self.assertTrue(self.driver._current(selected))
        changed = dict(selected, question='Superseding fictional question.')
        with self.store.db:
            self.store.db.execute('UPDATE requests SET data=?', (json.dumps(changed),))
        self.assertFalse(self.driver._current(selected))
        with self.store.db:
            self.store.db.execute('DELETE FROM requests')
        self.assertFalse(self.driver._current(selected))

    @unittest.skipIf(os.name == 'nt', 'Codex dispatch is unsupported on Windows.')
    def test_first_current_row_check_prevents_authorization_of_a_stale_selection(self):
        self.fixture()
        load = self.store._rows
        loads = []

        def select_then_change():
            rows = load()
            if not loads:
                changed = dict(rows[0], question='Superseding fictional question.')
                with self.store.db:
                    self.store.db.execute('UPDATE requests SET data=?', (json.dumps(changed),))
            loads.append(True)
            return rows

        with patch.object(self.store, '_rows', side_effect=select_then_change), \
                patch.object(self.store.shared, 'authorize') as authorize, \
                patch.object(self.store.codex, '_queue_codex') as queue:
            self.driver.tick()
        authorize.assert_not_called()
        queue.assert_not_called()
        self.assertEqual(self.row()['question'], 'Superseding fictional question.')

    @unittest.skipIf(os.name == 'nt', 'Codex dispatch is unsupported on Windows.')
    def test_second_current_row_check_prevents_launch_after_authorization_race(self):
        self.fixture()
        authorize = self.store.shared.authorize

        def authorize_then_change(row):
            result = authorize(row)
            changed = dict(row, question='Superseding fictional question.')
            with self.store.db:
                self.store.db.execute('UPDATE requests SET data=?', (json.dumps(changed),))
            return result

        with patch.object(self.store.shared, 'authorize', side_effect=authorize_then_change), \
                patch.object(self.store.codex, '_queue_codex') as queue:
            self.driver.tick()
        queue.assert_not_called()
        self.assertTrue(self.row()['launched'])
        self.assertEqual(self.row()['question'], 'Superseding fictional question.')

    @unittest.skipIf(os.name == 'nt', 'Codex dispatch is unsupported on Windows.')
    def test_whole_batch_reconciliation_uses_a_locked_fresh_durable_reload(self):
        self.fixture()
        load = self.store._rows
        reconcile = self.store.peers.reconcile
        loads = []
        seen = []

        def durable_reload():
            self.assertTrue(self.store.lock._is_owned())
            if loads:
                current = self.row()
                current['durable_batch_note'] = 'Fictional durable update.'
                self.store.db.execute('UPDATE requests SET data=?', (json.dumps(current),))
            loads.append(True)
            return load()

        def checked_reconcile(rows):
            self.assertTrue(self.store.lock._is_owned())
            self.assertGreaterEqual(len(loads), 2)
            self.assertEqual(rows[0]['durable_batch_note'], 'Fictional durable update.')
            seen.append(True)
            return reconcile(rows)

        with patch.object(self.store, '_rows', side_effect=durable_reload), \
                patch.object(self.store.peers, 'reconcile', side_effect=checked_reconcile), \
                patch.object(self.store.codex, '_queue_codex', return_value=('queued', '')):
            self.driver.tick()
        self.assertEqual(seen, [True])
        self.assertEqual(self.row()['durable_batch_note'], 'Fictional durable update.')

    def test_windows_driver_leaves_rows_unchanged_and_never_launches(self):
        initial = self.fixture()
        with patch('duplum.alone_driver.private_storage.WIN', True), \
                patch.object(self.store.codex, '_queue_codex') as queue, \
                patch.object(self.store.shared, 'authorize') as authorize:
            self.driver.tick()
        queue.assert_not_called()
        authorize.assert_not_called()
        self.assertEqual(self.row(), initial)

    @unittest.skipIf(os.name == 'nt', 'The executable queue fixture is a POSIX script.')
    def test_stop_during_authorization_finishes_exactly_one_authorized_launch(self):
        self.fixture()
        authorize = self.store.shared.authorize

        def authorize_then_stop(row):
            result = authorize(row)
            self.store.stop.set()
            return result

        with patch.object(self.store.shared, 'authorize', side_effect=authorize_then_stop):
            self.driver.tick()
            self.driver.tick()
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.row()['state'], 'queued')
        self.assertTrue(self.row()['launched'])

    def test_only_one_driver_loop_can_start_for_each_store(self):
        self.store, _, _ = self.service()
        first, second = Driver(self.store), Driver(self.store)
        entered, release = threading.Event(), threading.Event()
        errors = []

        def tick():
            entered.set()
            if not release.wait(30):
                raise TimeoutError('Fictional driver was not released.')

        def run():
            try:
                first.run()
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=run)

        def finish():
            self.store.stop.set()
            release.set()
            thread.join(30)

        self.addCleanup(finish)
        with patch.object(first, 'tick', side_effect=tick), \
                patch.object(second, 'tick', side_effect=self.store.stop.set) as second_tick:
            thread.start()
            self.assertTrue(entered.wait(30))
            with self.assertRaisesRegex(RuntimeError, 'already started'):
                second.run()
            second_tick.assert_not_called()
            self.assertFalse(self.store.worker_failed)
            finish()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        with self.assertRaisesRegex(RuntimeError, 'already started'):
            first.run()

    def test_fatal_worker_failure_closes_transport_readiness(self):
        self.fixture()
        self.store.available = True
        output = io.StringIO()
        with redirect_stderr(output), patch.object(self.driver, 'tick', side_effect=ValueError('Fictional worker failure.')):
            self.driver.run()
        self.assertTrue(self.store.worker_failed)
        self.assertFalse(self.store.available)
        self.assertEqual(output.getvalue(), 'Duplum delivery worker stopped; new sends are refused.\n')
        self.assertEqual(self.entries(self.directory)['x:' + self.pinned]['capability'], 'unavailable')

    def test_worker_failure_refuses_a_new_send_but_keeps_duplicate_replay(self):
        self.fixture()
        entry = self.entries(self.directory)['x:' + self.pinned]
        self.store.worker_failed = True
        with self.assertRaisesRegex(peer_bridge.PeerError, 'The Duplum delivery worker stopped') as refused:
            self.store.shared.send(self.credential, entry['agent_id'], entry['identity_revision'],
                                   'Another fictional question.', str(uuid.uuid4()))
        self.assertEqual(refused.exception.status, 503)
        result = self.store.shared.send(self.credential, entry['agent_id'], entry['identity_revision'],
                                        'Fictional question.', self.client)
        self.assertTrue(result['duplicate'])
        self.assertEqual(len(self.store._rows()), 1)


if __name__ == '__main__':
    unittest.main()
