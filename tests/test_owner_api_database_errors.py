"""Transient bridge read failures use real disposable SQLite connections."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import officer_wake
import peer_admin
import test_officer_wake as wake_fixture
import test_peer_admin as admin_fixture


@contextmanager
def fixture(case):
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(case.__unittest_skip_why__)
    current = case(methodName='runTest')
    current.setUp()
    try:
        yield current
    finally:
        try:
            current.tearDown()
        finally:
            current.doCleanups()


class DatabaseReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)

    def test_missing_bridge_tables_roll_back_and_retry_without_stopping_the_worker(self):
        for missing in ('peer_principals', 'peer_requests', 'shared_bridge_requests', 'metadata_read'):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                sessions = root / 'sessions'
                sessions.mkdir()
                store = messaging.MessagingStore(str(root / 'state'), str(sessions))
                try:
                    store.submit('x:' + str(uuid.uuid4()), 'Fictional unsent note.', str(uuid.uuid4()), {},
                                 failure={'reason': 'Fictional unavailable target.'})
                    with store.db:
                        store.db.execute('CREATE TABLE retry_probe (attempt INTEGER)')
                        if missing != 'metadata_read':
                            store.db.execute('DROP TABLE ' + missing)
                    attempts = []
                    original = store.tick

                    def tick():
                        attempts.append(len(attempts))
                        store.db.execute('INSERT INTO retry_probe VALUES (?)', (attempts[-1],))
                        try:
                            original()
                        finally:
                            if len(attempts) == 2:
                                store.stop.set()

                    def metadata(*args, **kwargs):
                        raise sqlite3.OperationalError('no such table: fictional_metadata')

                    from contextlib import nullcontext
                    import peer_bridge
                    injection = (patch.object(peer_bridge, 'transport_metadata', side_effect=metadata)
                                 if missing == 'metadata_read' else nullcontext())
                    store.available = True
                    with injection, patch.object(store, 'tick', side_effect=tick), \
                            patch.object(store.stop, 'wait', return_value=False):
                        store._run()
                    self.assertEqual(attempts, [0, 1])
                    self.assertFalse(store.worker_failed)
                    self.assertTrue(store.available)
                    self.assertFalse(store.db.in_transaction)
                    self.assertEqual(store.db.execute('SELECT COUNT(*) FROM retry_probe').fetchone(), (0,))
                finally:
                    store.close()

    def test_real_exclusive_peer_read_lock_does_not_stop_the_worker_or_its_next_tick(self):
        path = self.store.db.execute('PRAGMA database_list').fetchone()[2]
        other = sqlite3.connect(path, isolation_level=None, timeout=0.1)
        self.addCleanup(other.close)
        state = dict(armed=False, locked=False, taken=False, callback_errors=[])
        returned = []
        invocations = []
        original = self.store.tick

        def trace(sql):
            if state['armed'] and not state['taken'] and (
                    'SELECT transport_id FROM peer_requests LIMIT 0' in sql
                    or "sqlite_master WHERE type='table'" in sql):
                try:
                    other.execute('BEGIN EXCLUSIVE')
                except sqlite3.Error as error:
                    state['callback_errors'].append(type(error).__name__)
                else:
                    state.update(locked=True, taken=True)

        def tick():
            number = len(invocations)
            invocations.append(number)
            state['armed'] = number == 0
            try:
                original()
                returned.append(number)
            finally:
                state['armed'] = False
                if state['locked']:
                    other.execute('ROLLBACK')
                    state['locked'] = False
                if number >= 1:
                    self.store.stop.set()

        self.store.available = True
        self.store.db.set_trace_callback(trace)
        try:
            # Only the loop bound and delay are replaced. Both ticks, their SQL,
            # the competing lock and the worker's error handling are production.
            with patch.object(self.store, 'tick', side_effect=tick), \
                    patch.object(self.store.stop, 'wait', return_value=False):
                self.store._run()
        finally:
            self.store.db.set_trace_callback(None)
            if state['locked']:
                other.execute('ROLLBACK')
        self.assertTrue(state['taken'], 'The second connection really acquired the exclusive lock.')
        self.assertEqual(state['callback_errors'], [])
        self.assertFalse(self.store.worker_failed)
        self.assertTrue(self.store.available)
        self.assertEqual(returned, [0, 1])
        self.assertFalse(self.store.db.in_transaction)

    def test_held_http_keeps_the_base_503_when_the_actual_payload_read_is_locked(self):
        with fixture(admin_fixture.HTTPTests) as current:
            status, normal = current.http('/bridge-admin/v1/held', '{}')
            self.assertEqual(status, 200)
            self.assertEqual(normal['items'][0]['group'], 'held')
            path = current.store.db.execute('PRAGMA database_list').fetchone()[2]
            other = sqlite3.connect(path, isolation_level=None, timeout=0.1, check_same_thread=False)
            original = current.store._peer_payload
            taken = []

            def payload(identity):
                if taken:
                    return original(identity)
                # Schedule the real competing connection immediately before
                # the actual protected read; no read or exception is fabricated.
                other.execute('BEGIN EXCLUSIVE')
                taken.append(identity)
                try:
                    return original(identity)
                finally:
                    other.execute('ROLLBACK')

            try:
                with patch.object(current.store, '_peer_payload', side_effect=payload):
                    status, body = current.http('/bridge-admin/v1/held', '{}')
            finally:
                if other.in_transaction:
                    other.rollback()
                other.close()
            self.assertEqual(taken, [current.tid])
            self.assertEqual((status, body), (503, {'error': 'Owner bridge administration is unavailable.'}))
            self.assertEqual(current.http('/bridge-admin/v1/held', '{}')[0], 200)

    def test_held_http_missing_payload_table_is_unavailable_not_an_unmatched_hold(self):
        with fixture(admin_fixture.HTTPTests) as current:
            self.assertEqual(current.http('/bridge-admin/v1/held', '{}')[0], 200)
            with current.store.db:
                current.store.db.execute('DROP TABLE requests')
            self.assertEqual(current.http('/bridge-admin/v1/held', '{}'),
                             (503, {'error': 'Owner bridge administration is unavailable.'}))

    def test_waiting_items_own_missing_query_raises_instead_of_returning_no_items(self):
        with self.store.db:
            self.store.db.execute('DROP TABLE peer_execution')
        with self.assertRaises(peer_admin.ReadUnavailable):
            peer_admin.waiting_items(self.store, 1000)

    def test_the_idle_opener_does_not_open_when_the_waiting_query_itself_is_unavailable(self):
        with fixture(wake_fixture.WakeTests) as current:
            current.f.queued()
            officer_wake.initialize(current.store)
            with current.store.db:
                current.store.db.execute('DROP TABLE peer_execution')
            with self.assertRaises(peer_admin.ReadUnavailable):
                peer_admin.waiting_items(current.store, current.f.now)
            with self.assertRaises(peer_admin.ReadUnavailable):
                officer_wake.tick(current.store)
            self.assertEqual(current.opened, [])
            self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM motet_codex_opens').fetchone(), (0,))


if __name__ == '__main__':
    unittest.main()
