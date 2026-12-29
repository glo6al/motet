"""Named common writes borrow their caller's transaction and raw values."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stderr
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, patch

from duplum import alone, delivery_records, joint_records, namespace, peer_bridge, peer_lifecycle, peer_progress


class WriteCases(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.db.commit()
        self.reads = delivery_records.DeliveryRecords(self.db, threading.RLock())

    def test_named_writes_keep_exact_statements_bindings_and_cursor_results(self):
        cursor, calls = object(), []
        class Connection:
            def execute(self, sql, parameters):
                calls.append((sql, parameters))
                return cursor
            def commit(self):
                calls.append(('commit',))
            def rollback(self):
                calls.append(('rollback',))
        view = delivery_records.DeliveryRecords(Connection(), object())
        ident, payload = b'opaque-id', b'opaque-body'
        self.assertIs(view.replace_request(ident, payload), cursor)
        self.assertEqual(calls, [('INSERT OR REPLACE INTO requests VALUES (?,?)', (ident, payload))])
        calls.clear()
        self.assertIs(view.replace_changed_request(ident, payload), cursor)
        self.assertEqual(calls, [('''INSERT OR REPLACE INTO requests SELECT ?,?
                    WHERE NOT EXISTS (SELECT 1 FROM requests WHERE id=? AND data=?)''',
                                 (ident, payload, ident, payload))])
        calls.clear()
        values = (b'new-evidence', b'transport', b'agent', 100.25, b'execution', b'capture', b'previous')
        self.assertIs(view.replace_progress_evidence(*values), cursor)
        self.assertEqual(calls, [('''UPDATE peer_execution SET evidence=? WHERE request_id=? AND agent=?
                           AND created=? AND execution=? AND capture=? AND evidence=?''', values)])

    def test_plain_and_conditional_replacements_preserve_raw_bytes_and_rowcounts(self):
        first, second = ' {"fictional":"snowman \u2603"} \n', b'raw-body\x00'
        initial = self.reads.replace_request('id', first)
        self.assertEqual(initial.rowcount, 1)
        self.assertEqual(self.db.execute('SELECT data FROM requests WHERE id=?', ('id',)).fetchone(), (first,))
        same = self.reads.replace_changed_request('id', first)
        self.assertEqual(same.rowcount, 0)
        changed = self.reads.replace_changed_request('id', second)
        self.assertEqual(changed.rowcount, 1)
        self.assertEqual(self.db.execute('SELECT data FROM requests WHERE id=?', ('id',)).fetchone(), (second,))
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertIsNone(self.db.execute('SELECT 1 FROM requests WHERE id=?', ('id',)).fetchone())

    def test_progress_replacement_matches_each_original_field_and_keeps_the_raw_update(self):
        old = '{ "binding": "fictional" } '
        self.db.execute('INSERT INTO peer_execution VALUES (?,?,?,?,?,?)',
                        ('id', 'agent', 100.25, 'running', 'pending', old))
        self.db.commit()
        original = ['new raw evidence', 'id', 'agent', 100.25, 'running', 'pending', old]
        for index, value in ((1, 'other-id'), (2, 'other-agent'), (3, 101.25),
                             (4, 'completed'), (5, 'captured'), (6, 'other evidence')):
            altered = list(original)
            altered[index] = value
            with self.subTest(field=index):
                self.assertEqual(self.reads.replace_progress_evidence(*altered).rowcount, 0)
                self.assertEqual(self.db.execute('SELECT evidence FROM peer_execution WHERE request_id=?', ('id',)).fetchone(), (old,))
        self.assertEqual(self.reads.replace_progress_evidence(*original).rowcount, 1)
        self.assertEqual(self.db.execute('SELECT evidence FROM peer_execution WHERE request_id=?', ('id',)).fetchone(), (original[0],))
        self.db.rollback()
        self.assertEqual(self.db.execute('SELECT evidence FROM peer_execution WHERE request_id=?', ('id',)).fetchone(), (old,))

    def test_all_named_writes_leave_commit_and_rollback_to_the_caller(self):
        self.db.execute('INSERT INTO peer_execution VALUES (?,?,?,?,?,?)',
                        ('life', 'agent', 100, 'running', 'pending', 'old'))
        self.db.commit()
        self.db.execute('BEGIN')
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            self.reads.replace_request('plain', 'one')
            self.reads.replace_changed_request('conditional', 'two')
            self.reads.replace_progress_evidence('new', 'life', 'agent', 100, 'running', 'pending', 'old')
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(len(statements), 3)
        self.assertFalse(any(sql.split()[0].upper() in ('BEGIN', 'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'RELEASE') for sql in statements))
        self.db.rollback()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))
        self.assertEqual(self.db.execute('SELECT evidence FROM peer_execution').fetchone(), ('old',))

    def test_database_errors_keep_their_original_type_and_instance(self):
        error = sqlite3.OperationalError('Fictional unavailable write.')
        class Connection:
            def execute(self, *args):
                raise error
        view = delivery_records.DeliveryRecords(Connection(), object())
        for call in (lambda: view.replace_request('id', 'raw'),
                     lambda: view.replace_changed_request('id', 'raw'),
                     lambda: view.replace_progress_evidence('new', 'id', 'agent', 100, 'running', 'pending', 'old')):
            with self.subTest(call=call), self.assertRaises(sqlite3.OperationalError) as caught:
                call()
            self.assertIs(caught.exception, error)

    def test_joint_reserved_is_exactly_one_live_callback_without_sql_or_coercion(self):
        calls, marker, ident = [], object(), object()
        def check(value):
            calls.append(value)
            return marker
        reader = joint_records.JointRecords(object())
        self.assertIs(reader.reserved(ident, check), marker)
        self.assertEqual(calls, [ident])
        error = RuntimeError('Fictional host check unavailable.')
        def unavailable(value):
            self.assertIs(value, ident)
            raise error
        with self.assertRaises(RuntimeError) as caught:
            reader.reserved(ident, unavailable)
        self.assertIs(caught.exception, error)

    def test_joint_membership_batch_failure_keeps_error_and_caller_transaction_owner(self):
        self.db.execute(namespace.FOREIGN_SQL)
        self.db.commit()
        ids = tuple('fictional-' + str(number) for number in range(65))
        db = self.db
        for fail_at in (1, 2):
            calls, batches = [], []
            error = sqlite3.OperationalError('Fictional batch read unavailable.')
            class Connection:
                def execute(self, sql, parameters=()):
                    calls.append(sql)
                    if sql.startswith('WITH wanted'):
                        batches.append(sql)
                        if len(batches) == fail_at:
                            raise error
                    return db.execute(sql, parameters)
                def commit(self):
                    calls.append('COMMIT')
                def rollback(self):
                    calls.append('ROLLBACK')
            with self.subTest(batch=fail_at):
                before = db.total_changes
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    joint_records.JointRecords(Connection()).namespace_membership(ids)
                self.assertIs(caught.exception, error)
                self.assertEqual(len(batches), fail_at)
                self.assertTrue(calls[0].startswith('SELECT name FROM main.sqlite_master'))
                self.assertFalse(any(sql in ('COMMIT', 'ROLLBACK') for sql in calls))
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.total_changes, before)

    def test_progress_writer_routes_its_optimistic_update_and_keeps_rowcount_check(self):
        ident, agent = str(uuid.uuid4()), 'x:' + str(uuid.uuid4())
        row = dict(request_id=ident, agent=agent, created=100, origin='peer', bridge_version=2,
                   runtime='codex', launched=True, state='queued', error='', reply='')
        self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                        (str(uuid.uuid4()), agent, '{}', 'hash', ident, 'credential', 100, 101, 'preview'))
        peer_lifecycle.reconcile(self.db, row)
        self.db.commit()
        original, seen = delivery_records.DeliveryRecords.replace_progress_evidence, []
        def write(view, *values):
            self.assertIs(view.db, self.db)
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(values[1:6], (ident, agent, 100.0, 'submitted', 'pending'))
            self.assertEqual(json.loads(values[0])['progress']['version'], 1)
            seen.append(values)
            return original(view, *values)
        with self.db, patch.object(delivery_records.DeliveryRecords, 'replace_progress_evidence', write):
            self.db.execute('BEGIN')
            peer_progress.migrate(self.db, ident)
        self.assertEqual(len(seen), 1)
        self.assertIn('progress', peer_lifecycle.get(self.db, ident)['evidence'])
        with self.db:
            self.db.execute('UPDATE peer_execution SET evidence=? WHERE request_id=?', ('{"launched":true}', ident))
        with self.assertRaises(peer_progress.ProgressError), self.db, patch.object(
                delivery_records.DeliveryRecords, 'replace_progress_evidence', return_value=SimpleNamespace(rowcount=0)):
            self.db.execute('BEGIN')
            peer_progress.migrate(self.db, ident)
        self.assertNotIn('progress', peer_lifecycle.get(self.db, ident)['evidence'])

    def test_proof_store_common_save_uses_named_upsert_in_its_existing_transaction(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            sessions = root / 'sessions'
            sessions.mkdir()
            state = root / 'state'
            alone.initialize(str(state))
            with alone.AloneStore(str(state), str(sessions)) as store:
                row = dict(request_id=str(uuid.uuid4()), agent='x:' + str(uuid.uuid4()), created=100,
                           state='failed', launched=False, question='Fictional question.', reply='', error='')
                original, seen = delivery_records.DeliveryRecords.replace_request, []
                def write(view, ident, payload):
                    self.assertIs(view.db, store.db)
                    self.assertTrue(store.lock._is_owned())
                    self.assertTrue(store.db.in_transaction)
                    self.assertEqual((ident, payload), (row['request_id'], json.dumps(row)))
                    seen.append(ident)
                    return original(view, ident, payload)
                with peer_bridge.transaction(store.db, store.lock), patch.object(
                        delivery_records.DeliveryRecords, 'replace_request', write):
                    store._write_request(row)
                self.assertEqual(seen, [row['request_id']])
                self.assertEqual(store.db.execute('SELECT data FROM requests WHERE id=?', (row['request_id'],)).fetchone(),
                                 (json.dumps(row),))


class DiagnosticCases(unittest.TestCase):
    def failed_check(self):
        def unavailable(ident):
            raise RuntimeError('Fictional hidden error text.')
        store = SimpleNamespace(db=SimpleNamespace(in_transaction=False), lock=threading.RLock(),
                                reservation=SimpleNamespace(reserved=unavailable, host_scope=nullcontext))
        row = dict(origin='peer', bridge_version=2, request_id='fictional-hidden-id')
        return peer_progress.ensure(store, row)

    def test_unavailable_diagnostic_is_fixed_and_contains_only_a_bounded_count(self):
        output = io.StringIO()
        with patch.object(peer_progress, '_unavailable_count', 0):
            with redirect_stderr(output):
                self.assertFalse(self.failed_check())
            self.assertEqual(peer_progress.unavailable_count(), 1)
            self.assertEqual(output.getvalue(), peer_progress.UNAVAILABLE_LINE % 1 + '\n')
            self.assertEqual(output.getvalue(), 'Peer progress namespace check unavailable; count=1.\n')
            self.assertNotIn('fictional-hidden-id', output.getvalue())
            self.assertNotIn('hidden error', output.getvalue())

    def test_counter_saturates_and_reading_it_does_not_advance_it(self):
        limit = peer_progress.UNAVAILABLE_COUNT_LIMIT
        self.assertEqual(limit, (1 << 63) - 1)
        output = io.StringIO()
        with patch.object(peer_progress, '_unavailable_count', limit - 1), redirect_stderr(output):
            self.assertEqual(peer_progress.unavailable_count(), limit - 1)
            self.assertFalse(self.failed_check())
            self.assertEqual(peer_progress.unavailable_count(), limit)
            self.assertFalse(self.failed_check())
            self.assertEqual(peer_progress.unavailable_count(), limit)
            self.assertEqual(output.getvalue(), '')

    def test_only_power_of_two_counts_write_and_every_failure_advances_the_count(self):
        output = io.StringIO()
        with patch.object(peer_progress, '_unavailable_count', 0), redirect_stderr(output):
            for count in range(1, 66):
                self.assertFalse(self.failed_check())
                self.assertEqual(peer_progress.unavailable_count(), count)
        self.assertEqual(output.getvalue().splitlines(),
                         [peer_progress.UNAVAILABLE_LINE % count for count in (1, 2, 4, 8, 16, 32, 64)])

    def test_all_counter_doublings_and_the_saturated_tail_have_at_most_64_lines(self):
        output = io.StringIO()
        expected = []
        with redirect_stderr(output):
            for exponent in range(63):
                count = 1 << exponent
                with patch.object(peer_progress, '_unavailable_count', count - 1):
                    self.assertFalse(self.failed_check())
                    self.assertEqual(peer_progress.unavailable_count(), count)
                expected.append(peer_progress.UNAVAILABLE_LINE % count)
            with patch.object(peer_progress, '_unavailable_count', peer_progress.UNAVAILABLE_COUNT_LIMIT):
                for _ in range(3):
                    self.assertFalse(self.failed_check())
                    self.assertEqual(peer_progress.unavailable_count(), peer_progress.UNAVAILABLE_COUNT_LIMIT)
        self.assertEqual(output.getvalue().splitlines(), expected)
        self.assertLessEqual(len(expected), 64)

    def test_reserved_is_not_an_unavailable_check_and_does_not_write_or_advance(self):
        output = io.StringIO()
        store = SimpleNamespace(db=SimpleNamespace(in_transaction=False), lock=threading.RLock(),
                                reservation=SimpleNamespace(reserved=lambda ident: True, host_scope=nullcontext))
        row = dict(origin='peer', bridge_version=2, request_id='fictional-reserved-id')
        with patch.object(peer_progress, '_unavailable_count', 0), redirect_stderr(output):
            self.assertFalse(peer_progress.ensure(store, row))
            self.assertEqual(peer_progress.unavailable_count(), 0)
        self.assertEqual(output.getvalue(), '')

    def test_counter_update_holds_the_counter_lock(self):
        owner = self
        class Count(int):
            def __add__(self, value):
                owner.assertTrue(peer_progress._unavailable_count_lock.locked())
                return int(self) + value
        with patch.object(peer_progress, '_unavailable_count', Count(0)), redirect_stderr(io.StringIO()):
            self.assertFalse(self.failed_check())
            self.assertEqual(peer_progress.unavailable_count(), 1)

    def test_counter_getter_borrows_the_same_counter_lock(self):
        calls = []
        class Lock:
            def __enter__(self):
                calls.append('enter')
            def __exit__(self, *args):
                calls.append('exit')
        with patch.object(peer_progress, '_unavailable_count_lock', Lock()), \
                patch.object(peer_progress, '_unavailable_count', 7):
            self.assertEqual(peer_progress.unavailable_count(), 7)
        self.assertEqual(calls, ['enter', 'exit'])

    def test_concurrent_failures_share_a_process_counter_without_state_rows(self):
        barrier = threading.Barrier(8)
        def fail():
            barrier.wait(10)
            return [self.failed_check() for _ in range(4)]
        write = Mock()
        with patch.object(peer_progress, '_unavailable_count', 0), \
                patch.object(peer_progress.sys, 'stderr', SimpleNamespace(write=write)):
            with ThreadPoolExecutor(max_workers=8) as pool:
                answers = list(pool.map(lambda ignored: fail(), range(8)))
            self.assertEqual(answers, [[False] * 4] * 8)
            self.assertEqual(peer_progress.unavailable_count(), 32)
            self.assertEqual(write.call_count, 6)
            self.assertEqual(sorted(int(call.args[0].split('count=')[1].split('.')[0])
                                    for call in write.call_args_list), [1, 2, 4, 8, 16, 32])

    def test_output_failure_does_not_replace_the_existing_false_outcome(self):
        with patch.object(peer_progress, '_unavailable_count', 0), \
                patch.object(peer_progress.sys, 'stderr', SimpleNamespace(
                    write=Mock(side_effect=OSError('Fictional closed log sink.')))):
            try:
                outcome = self.failed_check()
            except Exception:
                self.fail('Diagnostic sink changed the progress outcome.')
            self.assertFalse(outcome)
            self.assertEqual(peer_progress.unavailable_count(), 1)


if __name__ == '__main__':
    unittest.main()
