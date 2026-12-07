"""Queue-admission fences using real throwaway SQLite commits and fake transports."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import claude_managed as managed
import officer_messaging as messaging


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / 'ledger.sqlite3')
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.addCleanup(self.db.close)
        self.db.executescript('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT); '
                             'CREATE TABLE controls(id TEXT PRIMARY KEY,data TEXT); '
                             'CREATE TABLE request_fulfillments(request_id TEXT PRIMARY KEY,control_request_id TEXT); '
                             'CREATE TABLE runs(id TEXT PRIMARY KEY,data TEXT); '
                             'CREATE TABLE messages(id TEXT PRIMARY KEY,run TEXT,source TEXT,digest TEXT,data TEXT); '
                             'CREATE TABLE operations(id TEXT PRIMARY KEY,data TEXT);')
        self.agent = 'x:' + str(uuid.uuid4())
        self.agents = {self.agent: dict(runtime='Codex', name='Sample')}
        self.ident = str(uuid.uuid4())
        self.gate = threading.RLock()
        self.active = False
        self.events = []
        self.store = object.__new__(messaging.MessagingStore)
        self.store.lock = threading.RLock()
        self.store.db = self.db
        self.store.managed = None
        self.store._attachment_guard = None
        self.store._native_owner_runtime = None
        self.store._reject_attachment_reservation = lambda ident: None
        self.store._reject_expired_control = lambda ident: None
        self.store._refuse_continued = lambda agent: None
        self.store._rows = lambda: [json.loads(raw) for raw, in self.db.execute('SELECT data FROM requests')]
        self.store._prune = lambda rows, now, **kwargs: rows
        self.store.owner_capabilities = lambda *args, **kwargs: {'actions': {'queue': {'available': True}}}
        self.store._queue_row = lambda agent, agents, ident, question, name, now, *args: dict(
            request_id=ident, agent=agent, question=question, name=name, created=now,
            state='sending', author='motet', reply='', error='')
        self.store._write_request = self.write_request
        self.store._history_outcome = lambda row: self.events.append(('history', self.active))

    def write_request(self, row, proof, **kwargs):
        self.events.append(('write', self.active))
        self.db.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))

    def count(self, table):
        with closing(sqlite3.connect(self.path)) as reader:
            return reader.execute('SELECT count(*) FROM ' + table).fetchone()[0]

    def test_count_closes_independent_readers_on_success_and_query_failure(self):
        connect = sqlite3.connect
        readers = []
        def retained_reader(*args, **kwargs):
            reader = connect(*args, **kwargs)
            readers.append(reader)  # Keep a reference: collection must not close it for the test.
            self.addCleanup(reader.close)  # Keep even a failing close regression cleanup-safe.
            return reader
        for table in ('requests', 'missing_table'):
            with self.subTest(table=table):
                with patch.object(sqlite3, 'connect', side_effect=retained_reader):
                    if table == 'requests':
                        self.assertEqual(self.count(table), 0)
                    else:
                        with self.assertRaises(sqlite3.OperationalError):
                            self.count(table)
                with self.assertRaises(sqlite3.ProgrammingError):
                    readers[-1].execute('SELECT 1')

    def admission(self, table='requests', *, refuse=False, expected=1):
        @contextmanager
        def enter():
            with self.gate:
                self.active = True
                self.events.append(('enter', self.count(table)))
                attempts = []
                def competing_erasure():
                    got = self.gate.acquire(blocking=False)
                    attempts.append(got)
                    if got:
                        self.gate.release()
                worker = threading.Thread(target=competing_erasure)
                worker.start()
                worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(attempts, [False], 'A competing erasure cannot enter the admission gate')
                try:
                    if refuse:
                        raise messaging.MessageNotSubmitted(409, 'The earlier conversation changed.')
                    yield
                finally:
                    self.events.append(('exit', self.count(table)))
                    self.assertEqual(self.count(table), expected,
                                     'The durable commit (or refusal) precedes gate release')
                    self.active = False
        return enter

    def send(self, admission):
        return self.store.owner_action('queue', self.agent, 'Motet: Check the sample.',
                                       self.ident, self.agents, admission=admission)

    def test_ordinary_commit_stays_inside_gate_and_replay_does_not_readmit(self):
        self.send(self.admission())
        self.assertIn(('write', True), self.events)
        self.assertIn(('history', False), self.events)
        events = list(self.events)
        self.send(lambda: self.fail('A durable replay must bypass new admission'))
        self.assertEqual(self.events, events)
        self.assertEqual(self.count('requests'), 1)

    def test_refusal_rolls_back_and_same_id_retry_is_admitted_again(self):
        with self.assertRaises(messaging.MessageNotSubmitted):
            self.send(self.admission(refuse=True, expected=0))
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.count('requests'), 0)
        self.send(self.admission())
        self.assertEqual(self.count('requests'), 1)

    def test_write_failure_rolls_back_before_a_later_retry_can_commit(self):
        original = self.store._write_request
        def fail_after_insert(*args, **kwargs):
            original(*args, **kwargs)
            raise sqlite3.OperationalError('fictional write failure')
        self.store._write_request = fail_after_insert
        with self.assertRaises(sqlite3.OperationalError):
            self.send(self.admission(expected=0))
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.count('requests'), 0)
        self.store._write_request = original
        self.send(self.admission())

    def test_native_writer_commit_and_guarded_commit_both_precede_gate_exit(self):
        for mode in ('native', 'guarded'):
            with self.subTest(mode=mode):
                self.db.execute('DELETE FROM requests')
                self.db.commit()
                self.ident = str(uuid.uuid4())
                @contextmanager
                def writer():
                    self.assertFalse(self.active, 'Acquire writer before the history gate')
                    self.db.execute('BEGIN IMMEDIATE')
                    try:
                        yield None
                        self.assertTrue(self.active, 'Commit must happen before gate exit')
                        self.db.commit()
                    except BaseException:
                        self.db.rollback()
                        raise
                if mode == 'native':
                    class Ledger:
                        ordinary_writer = staticmethod(writer)
                    class Runtime:
                        ledger = Ledger()
                    self.store._native_owner_runtime = Runtime()
                    self.store._attachment_guard = None
                else:
                    @contextmanager
                    def capacity(now):
                        with writer():
                            yield (0, 0, 0), None
                    class Guard:
                        admission = staticmethod(capacity)
                    self.store._native_owner_runtime = None
                    self.store._attachment_guard = Guard()
                self.send(self.admission())
                self.assertEqual(self.count('requests'), 1)

    def manager(self):
        manager = object.__new__(managed.ManagedClaude)
        run_id, native = str(uuid.uuid4()), str(uuid.uuid4())
        folder = dict(id='sample', revision='sample', label='Sample', path=self.temp.name, device=0, inode=0)
        run = dict(runId=run_id, nativeId=native, incarnation=str(uuid.uuid4()),
                   nativeReceipt=True, state='ready', folder=folder)
        self.db.execute('INSERT INTO runs VALUES (?,?)', (run_id, json.dumps(run)))
        self.db.commit()
        @contextmanager
        def registry(*args, **kwargs):
            self.assertFalse(self.active, 'Acquire managed registry before the history gate')
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self.db
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
        manager._registry = registry
        manager._active = lambda: None
        manager._row = lambda db, ident: json.loads(db.execute('SELECT data FROM runs WHERE id=?', (ident,)).fetchone()[0])
        manager._stop_record = lambda *args: None
        manager.ownership = lambda ident: dict(runId=run_id, admitted=True)
        manager.owns_agent = lambda agent: agent == 'c:' + native
        manager.verify_existing = lambda *args: object()
        manager.status = lambda ident: dict(state='ready', identityVerified=True)
        def lookup(ident):
            found = self.db.execute('SELECT run,data FROM messages WHERE id=?', (ident,)).fetchone()
            return dict(json.loads(found[1]), runId=found[0]) if found else None
        manager.lookup_message = lookup
        def request(*args):
            self.assertFalse(self.active, 'Provider I/O must happen after gate release')
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.count('messages'), 1, 'Provider sees only a committed message')
            self.events.append(('provider', False))
        manager._request = request
        return manager, 'c:' + native

    def test_managed_owner_gateway_commits_before_provider_and_replays_without_admission(self):
        manager, agent = self.manager()
        self.store.managed = manager
        with patch.object(managed, 'validate_folder'):
            self.store.owner_action('queue', agent, 'Motet: Check the sample.', self.ident, {},
                                    admission=self.admission('messages'))
            self.assertEqual(self.events[-1], ('provider', False))
            before = list(self.events)
            self.store.owner_action('queue', agent, 'Motet: Check the sample.', self.ident, {},
                                    admission=lambda: self.fail('Managed replay must not readmit'))
        self.assertEqual(self.events, before)

    def test_managed_refusal_rolls_back_without_provider_and_retry_readmits(self):
        manager, agent = self.manager()
        self.store.managed = manager
        with patch.object(managed, 'validate_folder'):
            with self.assertRaises(messaging.MessageNotSubmitted):
                self.store.owner_action('queue', agent, 'Motet: Check the sample.', self.ident, {},
                                        admission=self.admission('messages', refuse=True, expected=0))
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.count('messages'), 0)
            self.assertNotIn(('provider', False), self.events)
            self.store.owner_action('queue', agent, 'Motet: Check the sample.', self.ident, {},
                                    admission=self.admission('messages'))


if __name__ == '__main__':
    unittest.main()
