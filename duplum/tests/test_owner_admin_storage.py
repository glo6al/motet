"""Owner administration borrows the exact connection and keeps both commit owners."""
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from duplum import owner_api, peer_bridge, peer_lifecycle
from duplum.delivery_records import DeliveryRecords
from duplum.owner_admin_records import OwnerAdminOperations


OPAQUE = b'opaque\x00value'
COUNTS = ('shared_bridge_requests', 'peer_requests')
ANCHORS = (('peer_execution', 'request_id', 'request_id'),
           ('peer_requests', 'transport_id', 'transport_id'),
           ('shared_bridge_requests', 'client_id', 'transport_id'))
SQL = {'held_candidates': 'WITH native AS (\n'
                    '        SELECT 2 AS version, r.rowid AS row_number, r.client_id AS identifier, '
                    'r.transport_id AS transport,\n'
                    '               r.target AS agent, r.created, r.launched, r.target_snapshot AS '
                    'shared_snapshot, NULL AS legacy_label\n'
                    '        FROM shared_bridge_requests AS r\n'
                    '        WHERE NOT EXISTS (SELECT 1 FROM peer_inbox_requests AS i WHERE '
                    'i.request_id=r.client_id)\n'
                    '        UNION ALL\n'
                    '        SELECT 1, r.rowid, r.transport_id, r.transport_id,\n'
                    "               CASE p.runtime WHEN 'codex' THEN 'x:'||p.session WHEN 'claude' THEN "
                    "'c:'||p.session END,\n"
                    '               r.created, r.launched, NULL, p.label\n'
                    '        FROM peer_requests AS r LEFT JOIN peer_principals AS p ON p.id=r.target\n'
                    '        UNION ALL\n'
                    '        SELECT 0, e.rowid, e.request_id, e.request_id, e.agent, e.created, NULL, NULL, '
                    'NULL\n'
                    '        FROM peer_execution AS e\n'
                    "        WHERE e.execution NOT IN ('completed','dropped','retired')\n"
                    '          AND NOT EXISTS (SELECT 1 FROM shared_bridge_requests AS r WHERE '
                    'r.transport_id=e.request_id)\n'
                    '          AND NOT EXISTS (SELECT 1 FROM peer_requests AS r WHERE '
                    'r.transport_id=e.request_id)\n'
                    '          AND NOT EXISTS (SELECT 1 FROM peer_inbox_requests AS i WHERE '
                    'i.request_id=e.request_id)\n'
                    '        ), candidates AS (\n'
                    "        SELECT a.*, CASE WHEN typeof(a.created) IN ('integer','real') AND a.created > 0 "
                    'AND a.created <= ?\n'
                    '                        THEN a.created ELSE 0 END AS sort_time\n'
                    '        FROM native AS a LEFT JOIN peer_execution AS e ON e.request_id=a.transport\n'
                    '        WHERE (a.version=0 OR a.launched IS NOT NULL OR e.execution IN '
                    "('uncertain','submitted','running'))\n"
                    "          AND NOT CASE WHEN e.execution IN ('completed','dropped','retired') AND "
                    'e.agent=a.agent\n'
                    '                           AND e.created=a.created AND json_valid(e.evidence)\n'
                    "                       THEN json_type(e.evidence)='object' ELSE 0 END\n"
                    '        ) SELECT '
                    'version,row_number,identifier,transport,agent,created,launched,shared_snapshot,legacy_label\n'
                    '          FROM candidates WHERE (sort_time,version,row_number) < (?,?,?)\n'
                    '          ORDER BY sort_time DESC,version DESC,row_number DESC',
 'legacy_label': 'SELECT p.label FROM peer_requests AS r LEFT JOIN peer_principals AS p\n'
                 '                                       ON p.id=r.target WHERE r.transport_id=?',
 'release_candidates': 'SELECT request_id,execution,evidence FROM peer_execution WHERE execution IN '
                       "('submitted','running','uncertain') ORDER BY created",
 'shared_admission': 'SELECT transport_id,target,created,launched,target_snapshot\n'
                     '                        FROM shared_bridge_requests WHERE client_id=?',
 'target_snapshot': 'SELECT target_snapshot FROM shared_bridge_requests WHERE transport_id=?',
 'update_release_evidence': 'UPDATE peer_execution SET evidence=? WHERE request_id=?'}

WAITING = "SELECT request_id,created FROM peer_execution WHERE execution IN ('submitted','uncertain') AND agent GLOB 'x:*'"


def cases():
    yield 'shared_admission', (OPAQUE,), (SQL['shared_admission'], (OPAQUE,))
    for table in COUNTS:
        yield 'transport_count', (table, OPAQUE), ('SELECT COUNT(*) FROM ' + table + ' WHERE transport_id=?', (OPAQUE,))
    for table, key, transport in ANCHORS:
        yield 'held_anchor', (table, key, transport, OPAQUE), ('SELECT ' + key + ',' + transport + ',created FROM ' + table + ' WHERE rowid=?', (OPAQUE,))
    yield 'held_candidates', (OPAQUE, (3, 2, 1)), (SQL['held_candidates'], (OPAQUE, 3, 2, 1))
    for name in ('target_snapshot', 'legacy_label'):
        yield name, (OPAQUE,), (SQL[name], (OPAQUE,))
    yield 'waiting_candidates', (False, ()), (WAITING + ' ORDER BY created,request_id', ())
    yield 'waiting_candidates', (True, (OPAQUE, OPAQUE, OPAQUE)), (WAITING + ' AND (created>? OR created=? AND request_id>?) ORDER BY created,request_id', (OPAQUE, OPAQUE, OPAQUE))
    yield 'release_candidates', (), (SQL['release_candidates'],)
    yield 'update_release_evidence', (OPAQUE, 'id'), (SQL['update_release_evidence'], (OPAQUE, 'id'))


def invoke(function):
    try:
        return function(), None
    except BaseException as error:
        return None, error


def require_basic_json(db):
    try:
        result = db.execute("SELECT json_valid('{}'),json_type('{}')").fetchone()
    except sqlite3.OperationalError as error:
        if str(error) in ('no such function: json_valid', 'no such function: json_type'):
            raise unittest.SkipTest('SQLite json_valid/json_type functions are unavailable.') from None
        raise
    if type(result) is not tuple or result != (1, 'object') or type(result[0]) is not int:
        raise AssertionError('SQLite basic JSON functions returned unexpected results.')


class BasicJSONProbeTests(unittest.TestCase):
    def test_probe_skips_only_explicit_missing_functions_and_propagates_other_failures(self):
        class Cursor:
            def __init__(self, result):
                self.result = result
            def fetchone(self):
                return self.result
        class Database:
            def __init__(self, error=None, result=(1, 'object')):
                self.error, self.result = error, result
            def execute(self, sql):
                if self.error is not None:
                    raise self.error
                return Cursor(self.result)
        self.assertEqual(invoke(lambda: require_basic_json(Database())), (None, None))
        for name in ('json_valid', 'json_type'):
            with self.subTest(function=name):
                _, error = invoke(lambda: require_basic_json(Database(sqlite3.OperationalError('no such function: ' + name))))
                self.assertIsInstance(error, unittest.SkipTest)
        for failure in (sqlite3.OperationalError('database is locked'), sqlite3.OperationalError('no such function: other'),
                        sqlite3.ProgrammingError('closed database')):
            with self.subTest(error=str(failure)):
                _, error = invoke(lambda: require_basic_json(Database(failure)))
                self.assertIs(error, failure)
        for result in (None, (0, 'object'), (1, 'array'), (True, 'object')):
            with self.subTest(result=result):
                _, error = invoke(lambda: require_basic_json(Database(result=result)))
                self.assertIsInstance(error, AssertionError)


class OwnerAdminPrimitiveTests(unittest.TestCase):
    def test_every_fixed_choice_keeps_the_exact_statement_bindings_and_raw_cursor(self):
        calls, cursor = [], object()
        class Database:
            def execute(self, *args):
                calls.append(args)
                return cursor
        value = OwnerAdminOperations(Database())
        self.assertEqual(set(value._TRANSPORT_COUNT_SQL), set(COUNTS))
        self.assertEqual(set(value._HELD_ANCHOR_SQL), set(ANCHORS))
        self.assertEqual(set(value._WAITING_SQL), {False, True})
        for name, arguments, expected in cases():
            with self.subTest(operation=name, arguments=arguments):
                calls.clear()
                result, error = invoke(lambda: getattr(value, name)(*arguments))
                self.assertIsNone(error)
                self.assertIs(result, cursor)
                self.assertEqual(calls, [expected])

    def test_each_operation_forwards_the_original_database_exception(self):
        failure = sqlite3.OperationalError('Fictional owner administration failure.')
        class Database:
            def execute(self, *args):
                raise failure
        value = OwnerAdminOperations(Database())
        for name, arguments, _ in cases():
            with self.subTest(operation=name):
                _, error = invoke(lambda: getattr(value, name)(*arguments))
                self.assertIs(error, failure)

    def test_unsupported_identifier_sources_are_refused_before_any_sql(self):
        calls = []
        class Database:
            def execute(self, *args):
                calls.append(args)
                return object()
        class Text(str):
            pass
        value = OwnerAdminOperations(Database())
        bad = [('transport_count', (name, OPAQUE)) for name in (None, 1, [], Text('peer_requests'), 'requests', 'peer_requests UNION ALL SELECT data FROM requests')]
        bad += [('held_anchor', (table, key, transport, OPAQUE)) for table, key, transport in
                (('peer_execution', 'request_id', 'data'), ('requests', 'id', 'id'),
                 ('peer_execution', '0 UNION ALL SELECT data FROM requests WHERE id', 'request_id'),
                 (Text('peer_execution'), 'request_id', 'request_id'), ('peer_execution', None, 'request_id'))]
        for name, arguments in bad:
            with self.subTest(operation=name, arguments=arguments):
                calls.clear()
                _, error = invoke(lambda: getattr(value, name)(*arguments))
                self.assertIsInstance(error, ValueError)
                self.assertEqual(calls, [])

    def test_constructor_keeps_only_the_exact_supplied_connection(self):
        marker = object()
        value = OwnerAdminOperations(marker)
        self.assertIs(value.db, marker)
        self.assertFalse(hasattr(value, 'lock'))


def uid(number):
    return '00000000-0000-4000-8000-' + format(number, '012x')


class OwnerAdminReadRouteTests(unittest.TestCase):
    def setUp(self):
        from duplum import peer_inbox
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        peer_inbox.schema(self.db)
        self.records = DeliveryRecords._borrowed(self.db)
        self.shared_tid, self.client_id, self.target = uid(2), '7c85a3d2-6b49-4a18-9e57-13f046a2cb80', 'x:' + uid(10)
        self.legacy_tid, self.orphan_tid = uid(16), uid(17)
        self.snapshot = dict(agent_id=self.target, provider='codex', identity_revision='1' * 64,
                             project_id='2' * 64, name='Shared fixture')
        self.records.shared_insert_admission(self.client_id, self.target, json.dumps(self.snapshot),
                                             '3' * 64, self.shared_tid, uid(3), 10.5, 'Preview')
        self.records.shared_set_launched(11.5, self.shared_tid)
        self.records.peer_insert_principal(uid(13), 'Legacy fixture', 'claude', uid(12), '/fictional',
                                            'declared', '{}', '4' * 64, 1, 1, 1.5)
        self.records.peer_insert_admission(uid(14), uid(15), uid(13), '5' * 64, self.legacy_tid, 20.5)
        self.records.peer_set_launched(21.5, self.legacy_tid)
        self.evidence = dict(launched=True, progress=dict(accepted_at=12.5, started_at=None, ended_at=None))
        for tid, agent, created, execution, evidence in (
                (self.shared_tid, self.target, 10.5, 'submitted', self.evidence),
                (self.legacy_tid, 'c:' + uid(12), 20.5, 'uncertain', {'launched': True}),
                (self.orphan_tid, self.target, 30.5, 'uncertain', {'launched': True})):
            values = (tid, agent, created, execution, 'pending', json.dumps(evidence))
            self.records.execution_replace(values + values)
        self.db.commit()
        self.store = SimpleNamespace(db=self.db, lock=threading.RLock(),
            reservation=SimpleNamespace(payload=lambda ident: ('clear', None), host_scope=nullcontext))

    def test_other_six_reader_wrappers_use_real_rows_and_keep_their_public_shapes(self):
        with self.store.lock:
            tid, meta, revision = owner_api._shared_admission(self.db, self.client_id)
            self.assertEqual((tid, meta, revision),
                             (self.shared_tid, (self.target, 10.5, 11.5, 2), '1' * 64))
            selected = owner_api._selection(self.store, 'request_id', self.client_id)
            self.assertEqual((selected[0], selected[1], selected[3], selected[4]),
                             (self.shared_tid, meta, None, revision))
            anchors = ((0, 'peer_execution', self.orphan_tid, self.orphan_tid, 30.5),
                       (1, 'peer_requests', self.legacy_tid, self.legacy_tid, 20.5),
                       (2, 'shared_bridge_requests', self.client_id, self.shared_tid, 10.5))
            for version, table, identifier, transport, created in anchors:
                with self.subTest(version=version):
                    rowid = next(row[0] for row in self.db.execute('SELECT rowid,' +
                        ('request_id' if version == 0 else 'transport_id') + ' FROM ' + table)
                        if row[1] == transport)
                    cursor = str(version) + ':' + str(rowid) + ':' + owner_api._held_id(version, identifier, transport)
                    self.assertEqual(owner_api._held_cursor(self.db, cursor), (created, version, rowid))
            waiting, more = owner_api._waiting(self.store, 1000)
            self.assertEqual([(row['transport_id'], row['name'], row['can_open']) for row in waiting],
                             [(self.shared_tid, 'Shared fixture', False)])
            self.assertIsNone(more)
            self.assertEqual([row[0] for row in owner_api._release_candidates(self.db)],
                             [self.shared_tid, self.legacy_tid, self.orphan_tid])
            for tid in (self.shared_tid, self.legacy_tid):
                self.records.execution_retire(json.dumps({'automatic_release': {'decided_at': 1000.0,
                                                                              'reason': 'fixture'}}), tid)
            self.db.commit()
            released = owner_api._released_items(self.db, 1000)
            self.assertEqual({item['name'] for item in released}, {'Shared fixture', 'Legacy fixture'})
            self.assertTrue(all(item['released_at'] == 1000 and item['waited'] is False for item in released))
        self.assertFalse(self.db.in_transaction)

    def test_held_candidates_with_basic_json_keep_the_same_real_records(self):
        require_basic_json(self.db)
        with self.store.lock:
            candidates = owner_api._held_candidates(self.db, (owner_api.MAX_TIME + 1, 2, 0)).fetchall()
        self.assertEqual({(row[0], row[2]) for row in candidates},
                         {(0, self.orphan_tid), (1, self.legacy_tid), (2, self.client_id)})


class TrackedLock:
    def __init__(self):
        self.lock = threading.RLock()
        self.depth = 0
    def acquire(self):
        self.lock.acquire()
        self.depth += 1
    def release(self):
        self.depth -= 1
        self.lock.release()
    def __enter__(self):
        self.acquire()
        return self
    def __exit__(self, *args):
        self.release()


class OwnerAdminCommitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        path = Path(temp.name) / 'records.sqlite3'
        cls.db = sqlite3.connect(str(path))
        cls.addClassCleanup(cls.db.close)
        cls.other = sqlite3.connect(str(path), isolation_level=None)
        cls.addClassCleanup(cls.other.close)
        peer_bridge.shared_schema(cls.db)
        cls.db.commit()

    def test_both_real_writer_paths_keep_the_original_lock_and_commit_or_undo_together(self):
        db, other = self.db, self.other
        for operation in ('enable', 'release'):
            for fail in (False, True):
                with self.subTest(operation=operation, fail=fail):
                    db.rollback()
                    db.execute('DELETE FROM peer_execution')
                    db.execute('DELETE FROM shared_bridge_service')
                    records = DeliveryRecords._borrowed(db)
                    if operation == 'enable':
                        records.shared_insert_service('a' * 64, json.dumps({'providers': ['codex']}), 1.0)
                        read = lambda: other.execute('SELECT policy FROM shared_bridge_service').fetchone()[0]
                    else:
                        values = (uid(31), 'x:' + uid(32), 10.5, 'submitted', 'pending', json.dumps({'launched': True}))
                        records.execution_replace(values + values)
                        read = lambda: other.execute('SELECT evidence FROM peer_execution WHERE request_id=?', (uid(31),)).fetchone()[0]
                    db.commit()
                    before = read()
                    lock = TrackedLock()
                    failure = sqlite3.OperationalError('Fictional commit failure.')
                    class Probe:
                        commits = rollbacks = 0
                        before_commit = None
                        write_depths = []
                        def __getattr__(self, name):
                            return getattr(db, name)
                        def execute(self, sql, *args):
                            cursor = db.execute(sql, *args)
                            if sql.startswith('UPDATE peer_execution SET evidence=') or sql.startswith('UPDATE shared_bridge_service SET policy='):
                                self.write_depths.append(lock.depth)
                                self.visible_during_write = read()
                            return cursor
                        def commit(self):
                            self.commits += 1
                            self.before_commit = read()
                            if fail:
                                raise failure
                            return db.commit()
                        def rollback(self):
                            self.rollbacks += 1
                            return db.rollback()
                    probe = Probe()
                    store = SimpleNamespace(db=probe, lock=lock,
                                            reservation=SimpleNamespace(host_scope=nullcontext))
                    if operation == 'enable':
                        @contextmanager
                        def writer(value):
                            with peer_bridge.transaction(value.db, value.lock):
                                yield
                        shared = SimpleNamespace(directory=object())
                        _, error = invoke(lambda: owner_api.enable_antigravity(store, shared, writer))
                        self.assertIs(error, failure if fail else None)
                        self.assertIsNone(shared.directory)
                    else:
                        result, error = invoke(lambda: owner_api.release_due(store, owner_api.ReleaseClock(), 1000))
                        self.assertIsNone(error)
                        self.assertEqual(result, [])
                    self.assertEqual((probe.commits, probe.rollbacks), (1, 1 if fail else 0))
                    self.assertEqual(probe.write_depths, [1])
                    self.assertEqual(probe.visible_during_write, before)
                    self.assertEqual(probe.before_commit, before)
                    self.assertEqual(lock.depth, 0)
                    after = read()
                    if fail:
                        self.assertEqual(after, before)
                    elif operation == 'enable':
                        self.assertEqual(json.loads(after), {'providers': ['codex', 'antigravity']})
                    else:
                        self.assertIsNotNone(peer_lifecycle.release_clock(json.loads(after)))
                    self.assertFalse(db.in_transaction)


if __name__ == '__main__':
    unittest.main()
