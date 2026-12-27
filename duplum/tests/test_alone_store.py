"""Private standalone storage tests use only disposable folders and Python children."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

from duplum import alone, private_storage
from duplum.host import HOST_CALLS, HOST_MEMBERS


TABLES = {'requests', 'peer_principals', 'peer_requests', 'peer_nonces', 'shared_bridge_service',
          'shared_bridge_credentials', 'shared_bridge_requests', 'shared_bridge_nonces', 'peer_reply_admissions',
          'peer_execution', 'peer_execution_events', 'peer_inbox_requests', 'peer_inbox_payloads'}
HOST = {'db', 'lock', 'state_dir', 'sessions_dir', 'stop', 'available', 'worker_failed', 'reservation',
        '_peer_progress_clock', '_metadata', 'owner_pin', 'attachments', 'requests', 'steered_turns', 'held_acceptance', 'release_eligible'}


class AloneStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / 'state'
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.store = None
        self.addCleanup(self.close)

    def close(self):
        if self.store is not None:
            self.store.close()
            self.store = None

    def initialize(self):
        alone.initialize(str(self.state))

    def open(self):
        self.store = alone.AloneStore(str(self.state), str(self.sessions))
        return self.store

    def marker(self):
        return self.state / alone.ORIGIN_FILE

    def write_marker(self, value):
        raw = json.dumps(value).encode('utf-8')
        fd = private_storage.open_private_rw(str(self.marker()), False)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, raw)
        finally:
            os.close(fd)

    def test_initialize_absent_or_empty_private_folder_and_reopen_same_origin(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                self.state = self.root / ('state-' + str(empty))
                if empty:
                    private_storage.make_private_folder(str(self.state))
                self.initialize()
                marker = self.marker().read_bytes()
                self.open()
                origin = self.store.db.execute('PRAGMA application_id').fetchone()[0]
                self.assertEqual(json.loads(marker), {'version': 1, 'origin': origin})
                self.assertGreater(origin, 0)
                self.assertLess(origin, 2 ** 31)
                self.close()
                self.open()
                self.assertEqual(self.marker().read_bytes(), marker)
                self.assertEqual(self.store.db.execute('PRAGMA application_id').fetchone()[0], origin)
                self.close()

    def test_initialize_nonempty_or_unmarked_folder_never_adopts_its_files(self):
        private_storage.make_private_folder(str(self.state))
        original = self.state / 'unrelated.txt'
        original.write_bytes(b'Fictional unrelated file.')
        with self.assertRaises(alone.AloneError):
            self.initialize()
        self.assertEqual(original.read_bytes(), b'Fictional unrelated file.')
        self.assertEqual(list(self.state.iterdir()), [original])
        with self.assertRaises(OSError):
            self.open()

    def test_offline_setup_init_preserves_origin_before_first_store_open(self):
        from duplum.cli import watch_peer
        self.initialize()
        marker = self.marker().read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            watch_peer.main(['--state-dir', str(self.state), '--port', '12345', 'init',
                             '--providers', 'codex', '--allow-project', str(self.root)])
        self.assertIn('credential_file', json.loads(output.getvalue()))
        self.assertEqual(self.marker().read_bytes(), marker)
        store = self.open()
        self.assertEqual(store.db.execute('PRAGMA application_id').fetchone()[0], json.loads(marker)['origin'])

    def test_host_projection_and_shared_connection_have_exact_contract(self):
        self.initialize()
        store = self.open()
        self.assertEqual(HOST_MEMBERS | HOST_CALLS, HOST)
        self.assertEqual(len(HOST), 16)
        for name in HOST:
            self.assertTrue(hasattr(store.host, name), name)
        for name in set(dir(store)) - HOST:
            if not name.startswith('__'):
                with self.assertRaises(AttributeError, msg=name):
                    getattr(store.host, name)
        self.assertIs(store.host.db, store.db)
        self.assertIs(store.host.lock, store.lock)
        self.assertIs(type(store.host.available), bool)
        with self.assertRaises(AttributeError):
            store.host.antigravity
        with self.assertRaises(alone.AloneError):
            store.host.requests.rows()
        with self.assertRaises(alone.AloneError):
            store.host.requests.save({})
        with self.assertRaises(alone.AloneError), store.host.requests.writer():
            self.fail('The Codex-only proof cannot open another delivery writer.')
        self.assertIsNone(store.host._peer_progress_clock)
        self.assertEqual(tuple(store.host.steered_turns()), ())
        self.assertIsNone(store.host.held_acceptance('fictional-request'))
        self.assertFalse(store.host.release_eligible('fictional-request'))
        with self.assertRaises(AttributeError):
            store.host.mods
        self.assertIsNone(store.host.attachments.mount())
        self.assertTrue(store.host.attachments.busy('fictional-chat'))
        with self.assertRaises(alone.AloneError):
            store.host.owner_pin.prepare({})
        with self.assertRaises(alone.AloneError):
            store.host.requests.put({})
        with ThreadPoolExecutor(max_workers=1) as pool:
            def read():
                with store.lock:
                    return store.db.execute('SELECT name FROM sqlite_master WHERE type="table"').fetchall()
            self.assertEqual({row[0] for row in pool.submit(read).result(timeout=5)}, TABLES)
        self.assertEqual(store.db.execute('PRAGMA secure_delete').fetchone()[0], 1)

    def test_reservation_returns_one_raw_snapshot_and_refuses_owner_slots(self):
        self.initialize()
        store = self.open()
        identity, raw = str(uuid.uuid4()), '{"state":"queued","fictional":true}'
        with store.db:
            store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, raw))
        self.assertIs(store.host.reservation.reserved(identity), False)
        reads = []
        store.db.set_trace_callback(lambda sql: reads.append((sql, store.lock._is_owned())))
        try:
            self.assertEqual(store.host.reservation.payload(identity), ('clear', (raw,)))
            self.assertEqual(store.host.reservation.payload(str(uuid.uuid4())), ('clear', None))
        finally:
            store.db.set_trace_callback(None)
        self.assertEqual(len(reads), 2)
        self.assertTrue(all(sql.startswith('SELECT') and held for sql, held in reads))
        with self.assertRaises(alone.AloneError):
            with store.host.reservation.owner_slots(1800000000.):
                self.fail('Standalone storage cannot admit owner rows')

    def test_missing_wrong_and_malformed_marker_refuse_without_database_changes(self):
        self.initialize()
        database = self.state / alone.DATABASE
        before = database.read_bytes()
        marker = json.loads(self.marker().read_text(encoding='utf-8'))
        for value in ({'version': 1, 'origin': marker['origin'] % (2 ** 31 - 1) + 1}, {'version': 2, 'origin': marker['origin']}, {}):
            with self.subTest(marker=value):
                self.write_marker(value)
                with self.assertRaises(alone.AloneError):
                    self.open()
                self.assertEqual(database.read_bytes(), before)
        self.marker().unlink()
        with self.assertRaises(OSError):
            self.open()
        self.assertEqual(database.read_bytes(), before)

    @unittest.skipUnless(os.name == 'posix', 'POSIX mode-bit refusal; Windows uses private ACLs')
    def test_nonprivate_marker_is_refused_without_database_changes(self):
        self.initialize()
        before = (self.state / alone.DATABASE).read_bytes()
        self.marker().chmod(0o644)
        with self.assertRaises(OSError):
            self.open()
        self.assertEqual((self.state / alone.DATABASE).read_bytes(), before)

    @unittest.skipUnless(os.name == 'posix', 'POSIX mode-bit refusal; Windows uses private ACLs')
    def test_initialization_refuses_nonprivate_empty_folder_before_creating_files(self):
        self.state.mkdir(mode=0o755)
        with self.assertRaises(OSError):
            self.initialize()
        self.assertEqual(list(self.state.iterdir()), [])

    def test_copied_database_with_different_origin_is_not_adopted(self):
        self.initialize()
        copied = (self.state / alone.DATABASE).read_bytes()
        origin = json.loads(self.marker().read_text(encoding='utf-8'))['origin']
        self.state = self.root / 'other-state'
        self.initialize()
        self.write_marker({'version': 1, 'origin': origin % (2 ** 31 - 1) + 1})
        fd = private_storage.open_private_rw(str(self.state / alone.DATABASE), False)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, copied)
        finally:
            os.close(fd)
        with self.assertRaises(alone.AloneError):
            self.open()
        self.assertEqual((self.state / alone.DATABASE).read_bytes(), copied)

    def test_host_only_tables_are_refused_before_migration(self):
        self.initialize()
        path = self.state / alone.DATABASE
        with sqlite3.connect(str(path)) as db:
            db.execute('CREATE TABLE asks(id TEXT PRIMARY KEY,decision TEXT)')
        # Explicit close also makes the fixture safe on Windows.
        db.close()
        before = path.read_bytes()
        with self.assertRaises(alone.AloneError):
            self.open()
        self.assertEqual(path.read_bytes(), before)

    def test_existing_owner_or_non_codex_v2_payload_is_refused_before_writes(self):
        for number, changes in enumerate(({'origin': 'owner'}, {'runtime': 'claude'}, {'bridge_version': 1}, {})):
            with self.subTest(changes=changes):
                self.state = self.root / ('unsupported-' + str(number))
                self.initialize()
                store = self.open()
                identity = str(uuid.uuid4())
                row = dict(request_id=identity, agent='x:' + str(uuid.uuid4()), origin='peer', runtime='codex',
                    bridge_version=2, state='queued', created=1800000000., launched=True, reply='', error='')
                raw = json.dumps(dict(row, **changes)) if changes else '{}'
                with store.db:
                    store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, raw))
                self.close()
                path = self.state / alone.DATABASE
                before = path.read_bytes()
                with self.assertRaises(alone.AloneError):
                    self.open()
                self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(os.name == 'posix', 'Portable link creation requires POSIX')
    def test_canonical_folder_and_linked_sqlite_companions_are_refused_before_writes(self):
        self.initialize()
        link = self.root / 'state-link'
        empty = self.root / 'empty'
        private_storage.make_private_folder(str(empty))
        link.symlink_to(empty, target_is_directory=True)
        with self.assertRaises(alone.AloneError):
            alone.initialize(str(link))
        self.assertEqual(list(empty.iterdir()), [])
        link.unlink()
        link.symlink_to(self.state, target_is_directory=True)
        with self.assertRaises(alone.AloneError):
            alone.AloneStore(str(link), str(self.sessions))
        for suffix in ('-journal', '-wal', '-shm'):
            outside = self.root / ('outside' + suffix)
            outside.write_bytes(b'Fictional outside bytes.')
            companion = self.state / (alone.DATABASE + suffix)
            companion.symlink_to(outside)
            before = (self.state / alone.DATABASE).read_bytes()
            try:
                with self.assertRaises(alone.AloneError):
                    self.open()
                self.assertEqual(outside.read_bytes(), b'Fictional outside bytes.')
                self.assertEqual((self.state / alone.DATABASE).read_bytes(), before)
            finally:
                companion.unlink()

    def test_lifetime_lock_blocks_second_process_and_releases_on_close(self):
        self.initialize()
        self.open()
        with self.assertRaises(OSError):
            alone.AloneStore(str(self.state), str(self.sessions))
        code = '''import sys
sys.path.insert(0,sys.argv[1])
from duplum.alone import AloneStore, AloneError
try:
    store=AloneStore(sys.argv[2],sys.argv[3])
except OSError:
    print('refused')
else:
    store.close()
    print('opened')
'''
        command = [sys.executable, '-I', '-c', code, str(Path(__file__).resolve().parents[1] / 'src'),
                   str(self.state), str(self.sessions)]
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual((result.returncode, result.stdout.strip(), result.stderr), (0, 'refused', ''))
        self.close()
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual((result.returncode, result.stdout.strip(), result.stderr), (0, 'opened', ''))

    def test_restart_classifies_own_rows_without_resending_or_changing_launch_markers(self):
        self.initialize()
        store = self.open()
        rows = []
        for launched, state in ((False, 'sending'), (True, 'sending'), (True, 'queued'), (True, 'answered')):
            identity = str(uuid.uuid4())
            row = dict(request_id=identity, agent='x:' + str(uuid.uuid4()), origin='peer', runtime='codex',
                       state=state, launched=launched, created=1800000000., question='Fictional request.',
                       reply='', error='', bridge_version=2)
            if state == 'answered':
                row['bound_turn'] = 'fictional-bound-turn'
            rows.append(row)
            store.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                (str(uuid.uuid4()), row['agent'], '{}', 'f' * 64, identity, str(uuid.uuid4()),
                 row['created'], row['created'] + 1 if launched else None, 'Fictional preview.'))
            store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, json.dumps(row)))
        store.db.commit()
        launch_markers = store.db.execute('SELECT transport_id,launched FROM shared_bridge_requests ORDER BY transport_id').fetchall()
        self.close()
        with patch('duplum.codex_delivery.subprocess.Popen', side_effect=AssertionError('Reopen cannot launch a provider')):
            store = self.open()
        saved = {identity: json.loads(raw) for identity, raw in store.db.execute('SELECT id,data FROM requests')}
        self.assertEqual(len(saved), 4)
        self.assertEqual(saved[rows[0]['request_id']]['state'], 'failed')
        self.assertIn('Nothing was sent', saved[rows[0]['request_id']]['error'])
        self.assertEqual(saved[rows[1]['request_id']]['state'], 'unknown')
        self.assertIn('not resend', saved[rows[1]['request_id']]['error'])
        self.assertEqual(saved[rows[2]['request_id']]['state'], 'queued')
        self.assertEqual(saved[rows[3]['request_id']]['state'], 'answered')
        self.assertEqual([saved[row['request_id']]['launched'] for row in rows], [row['launched'] for row in rows])
        self.assertEqual(store.db.execute('SELECT transport_id,launched FROM shared_bridge_requests ORDER BY transport_id').fetchall(), launch_markers)
        self.close()
        store = self.open()
        self.assertEqual({identity: json.loads(raw) for identity, raw in store.db.execute('SELECT id,data FROM requests')}, saved)


if __name__ == '__main__':
    unittest.main()
