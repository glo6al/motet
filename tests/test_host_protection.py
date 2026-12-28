"""Real host policy over two fixture files; no production split is activated."""
from contextlib import closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import attachments_owner_guards as guards
import attachments_owner_marker as marker
import officer_messaging as messaging
from host_protection import HostProtection, UNAVAILABLE
from duplum.protection import PayloadRecords
from duplum.storage_views import StorageViews


def uid():
    return str(uuid.uuid4())


def put(db, ident, value, *, text_bytes=False):
    statement = ('INSERT OR REPLACE INTO requests VALUES (?,CAST(? AS TEXT))' if text_bytes
                 else 'INSERT OR REPLACE INTO requests VALUES (?,?)')
    db.execute(statement, (ident, value))


class RecordedLock:
    """Fixture lock with portable ownership and acquisition observations."""
    def __init__(self, name, events):
        self.name, self.events = name, events
        self.inner, self.depth = threading.RLock(), 0

    def __enter__(self):
        self.inner.acquire()
        self.depth += 1
        self.events.append(('enter', self.name))
        return self

    def __exit__(self, *exc):
        self.events.append(('exit', self.name))
        self.depth -= 1
        self.inner.release()
        return False


class HostProtectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(os.path.realpath(cls.temporary.name))
        cls.sessions = cls.root / 'sessions'
        cls.sessions.mkdir()
        cls.store = None
        cls.delivery = None
        try:
            cls.store = messaging.MessagingStore(str(cls.root / 'host'), str(cls.sessions))
            cls.delivery_path = cls.root / 'fixture-delivery.sqlite3'
            cls.delivery = sqlite3.connect(str(cls.delivery_path))
            # Nullable/untyped cells are deliberate damaged-layout fixtures.
            # They are never described as a qualified production layout.
            cls.delivery.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data)')
            cls.delivery.commit()
            cls.delivery_lock = threading.RLock()
        except BaseException:
            if cls.delivery is not None:
                cls.delivery.close()
            if cls.store is not None:
                cls.store.close()
            cls.temporary.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.delivery.close()
            cls.store.close()
        finally:
            cls.temporary.cleanup()

    def setUp(self):
        self.host = self.store.db
        self.original_backend = self.store._uninstalled_payload_state
        with self.store.lock, self.host:
            self.host.execute('DELETE FROM requests')
        with self.delivery_lock, self.delivery:
            self.delivery.execute('DELETE FROM requests')

    def tearDown(self):
        self.store._uninstalled_payload_state = self.original_backend
        self.host.set_trace_callback(None)
        self.delivery.set_trace_callback(None)
        if self.host.in_transaction:
            self.host.rollback()
        if self.delivery.in_transaction:
            self.delivery.rollback()
        with self.store.lock, self.host:
            self.host.execute('DELETE FROM requests')
        with self.delivery_lock, self.delivery:
            self.delivery.execute('DELETE FROM requests')

    def views(self):
        return StorageViews.split(self.host, self.store.lock, self.delivery, self.delivery_lock)

    @contextmanager
    def fallback(self):
        selected = self.store._uninstalled_payload_state
        with patch.object(guards, 'sqlite_marker_available', return_value=False):
            self.store._uninstalled_payload_state = guards.bind_uninstalled_payload_state(self.host)
        try:
            yield
        finally:
            self.store._uninstalled_payload_state = selected

    def compare_cells(self, *, lexical):
        cases = [
            ('clear', '{ "message": "Fictional", "order": 1 } ', False, 'clear'),
            ('marker', '{"attachment_owner_version":null}', False, 'conflict'),
            ('escaped-marker', r'{"\u0061ttachment_owner_version":null}', False, 'conflict'),
            ('duplicate-marker', r'{"attachment_owner_version":0,"\u0061ttachment_owner_version":null}', False, 'conflict'),
            ('nul-key', r'{"attachment_owner_version\u0000":null}', False, 'clear'),
            ('nested', '{"nested":{"attachment_owner_version":1}}', False, 'clear'),
            ('escaped-unicode', r'{"text":"\u00e9"}', False, 'clear'),
            ('unicode-text', '{"text":"é"}', False, 'uncertain'),
            ('marker-after-unicode', '{"text":"é","attachment_owner_version":1}', False,
             'uncertain' if lexical else 'conflict'),
            ('damaged-after-marker', '{"attachment_owner_version":null,"broken":', False,
             'conflict' if lexical else 'uncertain'),
            ('invalid-utf8-text', b'{"text":"\xff"}', True, 'uncertain'),
            ('nul-text', '{"text":"\x00"}', False, 'uncertain'),
            ('blob', b'{}', False, 'uncertain'),
            ('integer', 17, False, 'uncertain'),
            ('real', 1.25, False, 'uncertain'),
            ('empty', '', False, 'uncertain'),
            ('array', '[{}]', False, 'uncertain'),
            ('json-null', 'null', False, 'uncertain'),
            ('deep', '{"deep":' + '[' * 2500 + '0' + ']' * 2500 + '}', False, 'uncertain'),
        ]
        entries = [(uid(), *case) for case in cases]
        with self.store.lock, self.host:
            for ident, _, value, text_bytes, _ in entries:
                put(self.host, ident, value, text_bytes=text_bytes)
        expected = {}
        for ident, name, value, text_bytes, state in entries:
            with self.subTest(case=name, phase='shared', lexical=lexical):
                expected[ident] = self.store._peer_payload(ident)
                body = value.decode('utf-8') if text_bytes and state == 'clear' else value
                self.assertEqual(expected[ident], (state, (body,) if state == 'clear' else None))
        with self.store.lock, self.host:
            self.host.execute('DELETE FROM requests')
        with self.delivery_lock, self.delivery:
            for ident, _, value, text_bytes, _ in entries:
                put(self.delivery, ident, value, text_bytes=text_bytes)
        protection = HostProtection(self.store, self.views())
        before = self.host.total_changes, self.delivery.total_changes
        for ident, name, _, _, _ in entries:
            with self.subTest(case=name, phase='split', lexical=lexical):
                self.assertEqual(protection.point(ident), expected[ident])
        self.assertEqual(protection.point(uid()), ('clear', None))
        self.assertEqual((self.host.total_changes, self.delivery.total_changes), before)
        self.assertFalse(self.host.in_transaction)
        self.assertFalse(self.delivery.in_transaction)

    def test_sql_profile_matches_shared_on_original_representations(self):
        if not marker.sqlite_marker_available(self.host):
            self.skipTest('sqlite_marker_available is false; this case requires the SQL marker semantics.')
        self.store._uninstalled_payload_state = marker.sqlite_payload_state
        self.compare_cells(lexical=False)

    def test_fallback_profile_keeps_its_distinct_damaged_marker_semantics(self):
        with self.fallback():
            self.compare_cells(lexical=True)

    def test_present_sql_null_is_uncertain_and_not_an_absent_row(self):
        ident = uid()
        with self.delivery:
            put(self.delivery, ident, None)
        protection = HostProtection(self.store, self.views())
        self.assertEqual(protection.point(ident), ('uncertain', None))
        self.assertEqual(protection.point(uid()), ('clear', None))

    def test_real_unsent_body_stays_on_host_and_wrapper_is_not_delivery_only(self):
        ident, agent = uid(), 'x:' + uid()
        self.store.submit(agent, 'Fictional question.', ident, {}, author='motet',
                          failure={'reason': 'Fictional refusal.', 'name': 'Fictional chat'})
        raw = self.host.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0]
        expected = self.store._peer_payload(ident)
        self.assertEqual(expected, ('clear', (raw,)))
        views = self.views()
        self.assertEqual(HostProtection(self.store, views).point(ident), expected)
        self.assertIsNone(self.delivery.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone())
        with patch.object(type(self.store), '_storage_views', property(lambda instance: views)):
            original = self.store._peer_payload
            with patch.object(self.store, '_peer_payload', wraps=original) as called:
                self.assertEqual(self.store.bridge_host.reservation.payload(ident), expected)
                called.assert_called_once_with(ident)

    def test_split_wrapper_reads_delivery_body_through_the_live_outer_callback(self):
        ident, body = uid(), '{"delivery":"Fictional split wrapper body"}'
        with self.delivery:
            put(self.delivery, ident, body)
        self.assertIsNone(self.host.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone())
        views = self.views()
        with patch.object(type(self.store), '_storage_views', property(lambda instance: views)):
            original = self.store._peer_payload
            with patch.object(self.store, '_peer_payload', wraps=original) as called:
                self.assertEqual(self.store.bridge_host.reservation.payload(ident), ('clear', (body,)))
                called.assert_called_once_with(ident)
        self.assertIsNone(self.host.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone())

    def test_shared_mode_keeps_the_live_wrapper_without_a_captured_cell_read(self):
        ident = uid()
        expected = ('clear', ('Fictional live wrapper replacement.',))
        with patch.object(self.store, '_peer_payload', return_value=expected) as called, \
                patch.object(PayloadRecords, 'cell', side_effect=AssertionError('No split cell read.')):
            self.assertIs(HostProtection(self.store).point(ident), expected)
            called.assert_called_once_with(ident)

    def test_overlap_masks_both_bodies_and_bulk_refuses_without_precedence(self):
        ident = uid()
        with self.host:
            put(self.host, ident, '{"host":"Fictional kept body"}')
        with self.delivery:
            put(self.delivery, ident, '{"delivery":"Fictional delivery body"}')
        protection = HostProtection(self.store, self.views())
        self.assertEqual(protection.point(ident), ('conflict', None))
        with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE):
            protection.classified_rows(self.host)
        self.assertEqual(self.host.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone(),
                         ('{"host":"Fictional kept body"}',))
        self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone(),
                         ('{"delivery":"Fictional delivery body"}',))

    def test_host_alias_protection_is_kept_without_a_delivery_body(self):
        entries = [(uid(), '{"attachment_owner_version":null}', ('conflict', None)),
                   (uid(), '{', ('uncertain', None))]
        with self.host:
            for ident, raw, _ in entries:
                put(self.host, ident, raw)
        protection = HostProtection(self.store, self.views())
        for ident, _, expected in entries:
            with self.subTest(expected=expected):
                self.assertEqual(self.store._peer_payload(ident), expected)
                self.assertEqual(protection.point(ident), expected)

    def test_id_facts_preserve_positions_sqlite_matching_and_hide_bodies(self):
        raw = '{"private":"Fictional fact-only body"}'
        with self.host:
            for ident in ('1', '0', b'opaque\x00-key'):
                put(self.host, ident, raw)
        keys = (1, '1', False, '0', b'opaque\x00-key', None, 1)
        entered = []
        def once():
            entered.append('iteration')
            yield from keys
        facts = HostProtection(self.store, self.views()).classify_request_ids(once())
        self.assertEqual(entered, ['iteration'])
        self.assertEqual(tuple(item.position for item in facts), tuple(range(len(keys))))
        self.assertEqual(tuple(item.key for item in facts), keys)
        self.assertEqual(tuple(item.alias_present for item in facts), (True, True, True, True, True, False, True))
        self.assertTrue(all(item.verdict == marker.CLEAR for item in facts))
        self.assertNotIn(raw, repr(facts))
        self.assertTrue(all(type(item.retained_link) is bool and type(item.retained_outcome) is bool for item in facts))

    def test_point_keys_keep_sqlite_affinity_opaque_values_and_null_matching(self):
        entries = [('1', '{"number":1}'), ('0', '{"number":0}'),
                   (b'opaque\x00-key', '{"opaque":"Fictional body"}'),
                   (None, '{"null_key":"Never matched by equals"}')]
        keys = (1, '1', True, False, '0', 1.0, b'1', b'opaque\x00-key', None, 1)
        with self.host:
            for ident, body in entries:
                put(self.host, ident, body)
        expected = [self.store._peer_payload(key) for key in keys]
        self.assertEqual(expected[0], ('clear', ('{"number":1}',)))
        self.assertEqual(expected[3], ('clear', ('{"number":0}',)))
        self.assertEqual(expected[6], ('clear', None))
        self.assertEqual(expected[7], ('clear', ('{"opaque":"Fictional body"}',)))
        self.assertEqual(expected[8], ('clear', None))
        with self.host:
            self.host.execute('DELETE FROM requests')
        with self.delivery:
            for ident, body in entries:
                put(self.delivery, ident, body)
        protection = HostProtection(self.store, self.views())
        self.assertEqual([protection.point(key) for key in keys], expected)

    def test_split_bulk_keeps_shared_masked_triples_by_id_without_a_merge_order_claim(self):
        entries = [(uid(), '{"kept":"Fictional host body"}', False, 'host'),
                   (uid(), '{"attachment_owner_version":null}', False, 'host'),
                   (uid(), '{', False, 'host'),
                   (uid(), '{"delivery":"Fictional bridge body"}', False, 'delivery'),
                   (uid(), '{"attachment_owner_version":0}', False, 'delivery'),
                   (uid(), b'{"text":"\xff"}', True, 'delivery')]
        with self.host:
            for ident, body, text_bytes, _ in entries:
                put(self.host, ident, body, text_bytes=text_bytes)
        shared_rows = HostProtection(self.store).classified_rows(self.host).fetchall()
        expected = {ident: (body, verdict) for ident, body, verdict in shared_rows}
        self.assertEqual(len(expected), len(entries))
        with self.host:
            for ident, _, _, owner in entries:
                if owner == 'delivery':
                    self.host.execute('DELETE FROM requests WHERE id=?', (ident,))
        with self.delivery:
            for ident, body, text_bytes, owner in entries:
                if owner == 'delivery':
                    put(self.delivery, ident, body, text_bytes=text_bytes)
        rows = HostProtection(self.store, self.views()).classified_rows(self.host)
        actual = {row.ident: (row.body, row.verdict) for row in rows}
        self.assertEqual(actual, expected)
        self.assertTrue(all(body is None for body, verdict in actual.values() if verdict != marker.CLEAR))
        self.assertFalse(self.host.in_transaction)
        self.assertFalse(self.delivery.in_transaction)

    def test_unknown_backend_refuses_before_point_fact_or_bulk_sql(self):
        protection = HostProtection(self.store, self.views())
        for selected in (object(), lambda column: '0'):
            with self.subTest(selected_type=type(selected).__name__), \
                    patch.object(self.store, '_uninstalled_payload_state', selected):
                traces = []
                self.host.set_trace_callback(lambda sql: traces.append(('host', sql)))
                self.delivery.set_trace_callback(lambda sql: traces.append(('delivery', sql)))
                try:
                    for operation in (lambda: protection.point(uid()),
                                      lambda: protection.classify_request_ids((uid(),)),
                                      lambda: protection.classified_rows(self.host)):
                        with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE) as failure:
                            operation()
                        self.assertEqual(str(failure.exception), UNAVAILABLE)
                    self.assertEqual(traces, [])
                finally:
                    self.host.set_trace_callback(None)
                    self.delivery.set_trace_callback(None)

    def test_fact_only_reader_holds_host_lock_without_a_delivery_body_read(self):
        ident, body = uid(), '{"fact":"Fictional host body"}'
        with self.host:
            put(self.host, ident, body)
        events, traces = [], []
        host_lock = RecordedLock('host', events)
        with patch.object(self.store, 'lock', host_lock):
            protection = HostProtection(self.store, self.views())
            events.clear()
            self.host.set_trace_callback(lambda sql: traces.append(('host', sql, host_lock.depth)))
            self.delivery.set_trace_callback(lambda sql: traces.append(('delivery', sql, host_lock.depth)))
            try:
                facts = protection.classify_request_ids((ident,))
            finally:
                self.host.set_trace_callback(None)
                self.delivery.set_trace_callback(None)
            self.assertEqual(events, [('enter', 'host'), ('exit', 'host')])
            self.assertTrue(traces)
            self.assertTrue(all(role == 'host' and depth > 0 for role, _, depth in traces))
            self.assertEqual((facts[0].key, facts[0].alias_present, facts[0].verdict),
                             (ident, True, marker.CLEAR))
            self.assertNotIn(body, repr(facts))

    def test_split_read_orders_locks_and_reads_delivery_body_exactly_once(self):
        ident, raw = uid(), '{"message":"Fictional captured bytes"}'
        with self.delivery:
            put(self.delivery, ident, raw)
        events = []
        host_lock, delivery_lock = RecordedLock('host', events), RecordedLock('delivery', events)
        with patch.object(self.store, 'lock', host_lock):
            views = StorageViews.split(self.host, host_lock, self.delivery, delivery_lock)
            protection = HostProtection(self.store, views)
            events.clear()
            traces = []
            def observed(role):
                def trace(sql):
                    traces.append((role, sql, host_lock.depth, delivery_lock.depth))
                return trace
            self.host.set_trace_callback(observed('host'))
            self.delivery.set_trace_callback(observed('delivery'))
            before = self.host.total_changes, self.delivery.total_changes
            try:
                self.assertEqual(protection.point(ident), ('clear', (raw,)))
            finally:
                self.host.set_trace_callback(None)
                self.delivery.set_trace_callback(None)
            self.assertEqual(events, [('enter', 'host'), ('enter', 'delivery'),
                                      ('exit', 'delivery'), ('exit', 'host')])
            body_reads = [entry for entry in traces if entry[0] == 'delivery' and 'FROM main.requests' in entry[1]]
            self.assertEqual(len(body_reads), 1)
            self.assertTrue(all(h and d for _, _, h, d in traces))
            first_delivery = traces.index(body_reads[0])
            self.assertTrue(any(role == 'host' and 'FROM requests' in sql for role, sql, _, _ in traces[:first_delivery]))
            self.assertTrue(any(role == 'host' and 'captured' in sql for role, sql, _, _ in traces[first_delivery + 1:]))
            self.assertFalse(any(role == 'delivery' and 'captured' in sql for role, sql, _, _ in traces))
            self.assertEqual((self.host.total_changes, self.delivery.total_changes), before)
            self.assertFalse(self.host.in_transaction)
            self.assertFalse(self.delivery.in_transaction)
            events.clear()
            traces.clear()
            self.host.set_trace_callback(observed('host'))
            self.delivery.set_trace_callback(observed('delivery'))
            try:
                rows = protection.classified_rows(self.host)
            finally:
                self.host.set_trace_callback(None)
                self.delivery.set_trace_callback(None)
            self.assertEqual([(row.ident, row.body, row.verdict) for row in rows],
                             [(ident, raw, marker.CLEAR)])
            self.assertEqual(events, [('enter', 'host'), ('enter', 'delivery'),
                                      ('exit', 'delivery'), ('exit', 'host')])
            self.assertTrue(all(h and d for _, _, h, d in traces))
            body_reads = [entry for entry in traces if entry[0] == 'delivery' and 'FROM main.requests' in entry[1]]
            self.assertEqual(len(body_reads), 1)
            self.assertEqual((self.host.total_changes, self.delivery.total_changes), before)
            self.assertFalse(self.host.in_transaction)
            self.assertFalse(self.delivery.in_transaction)

    def test_bare_second_connection_race_classifies_captured_bytes_without_freshness_claim(self):
        # Adversarial SQLite fixture only: this is not a qualified client opener.
        ident, old = uid(), '{"message":"Fictional earlier body"}'
        changed = '{"attachment_owner_version":null}'
        original = PayloadRecords.cell
        with closing(sqlite3.connect(str(self.delivery_path), timeout=0)) as other:
            for schedule in ('before_body_read', 'after_body_read'):
                with self.subTest(schedule=schedule):
                    with self.delivery:
                        put(self.delivery, ident, old)
                    protection = HostProtection(self.store, self.views())
                    reads = []
                    def capture(view, key):
                        reads.append(key)
                        if schedule == 'before_body_read':
                            with other:
                                other.execute('UPDATE requests SET data=? WHERE id=?', (changed, ident))
                        cell = original(view, key)
                        if schedule == 'after_body_read':
                            with other:
                                other.execute('UPDATE requests SET data=? WHERE id=?', (changed, ident))
                        return cell
                    with patch.object(PayloadRecords, 'cell', capture):
                        answer = protection.point(ident)
                    self.assertEqual(reads, [ident])
                    self.assertEqual(answer, ('conflict', None) if schedule == 'before_body_read'
                                     else ('clear', (old,)))
                    self.assertEqual(other.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone(), (changed,))

    def test_missing_delivery_table_and_original_read_errors_never_become_absence(self):
        protection = HostProtection(self.store, self.views())
        with self.delivery:
            self.delivery.execute('ALTER TABLE requests RENAME TO fixture_removed_requests')
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'no such table'):
                protection.point(uid())
        finally:
            with self.delivery:
                self.delivery.execute('ALTER TABLE fixture_removed_requests RENAME TO requests')
        for error in (sqlite3.OperationalError('database is locked'), sqlite3.DatabaseError('Fictional damaged page.'),
                      sqlite3.ProgrammingError('Fictional closed connection.'), ValueError('Fictional read failure.')):
            with self.subTest(error=type(error).__name__), patch.object(PayloadRecords, 'cell', side_effect=error):
                with self.assertRaises(type(error)) as caught:
                    protection.point(uid())
                self.assertIs(caught.exception, error)
        failure = sqlite3.OperationalError('Fictional host read failure.')
        with patch.object(self.store, '_attachment_reservation_sql', side_effect=failure):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                protection.point(uid())
            self.assertIs(caught.exception, failure)
        ident = uid()
        with self.delivery:
            put(self.delivery, ident, '{"message":"Fictional scalar source"}')
        scalar_failure = sqlite3.DatabaseError('Fictional host scalar failure.')
        actual_host = self.host
        class ScalarFailureConnection:
            def execute(self, sql, *args):
                if sql.startswith('WITH captured(body)'):
                    raise scalar_failure
                return actual_host.execute(sql, *args)
            def __getattr__(self, name):
                return getattr(actual_host, name)
        proxy = ScalarFailureConnection()
        with patch.object(self.store, 'db', proxy):
            views = StorageViews.split(proxy, self.store.lock, self.delivery, self.delivery_lock)
            scalar = HostProtection(self.store, views)
            with self.assertRaises(sqlite3.DatabaseError) as caught:
                scalar.point(ident)
            self.assertIs(caught.exception, scalar_failure)
        self.assertFalse(self.host.in_transaction)
        self.assertFalse(self.delivery.in_transaction)

    def test_only_an_exact_explicit_views_value_can_bind_host_protection(self):
        valid = self.views()
        class DerivedViews(StorageViews):
            pass
        derived = DerivedViews(valid.mode, valid.host, valid.bridge)
        values = (object(),
                  SimpleNamespace(mode='split', host=valid.host, bridge=valid.bridge),
                  SimpleNamespace(mode='invalid', host=valid.host, bridge=valid.bridge),
                  derived)
        traces = []
        self.host.set_trace_callback(lambda sql: traces.append(('host', sql)))
        self.delivery.set_trace_callback(lambda sql: traces.append(('delivery', sql)))
        try:
            for value in values:
                with self.subTest(value_type=type(value).__name__):
                    with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE) as failure:
                        HostProtection(self.store, value)
                    self.assertEqual(str(failure.exception), UNAVAILABLE)
            self.assertEqual(traces, [])
        finally:
            self.host.set_trace_callback(None)
            self.delivery.set_trace_callback(None)

    def test_foreign_host_connection_is_not_the_store_binding(self):
        # Keep the correct H lock so this notices removal of the DB check alone.
        views = StorageViews.split(self.delivery, self.store.lock, self.host, self.delivery_lock)
        with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE) as failure:
            HostProtection(self.store, views)
        self.assertEqual(str(failure.exception), UNAVAILABLE)

    def test_point_and_bulk_leave_caller_transactions_and_pending_rows_untouched(self):
        # Deliberately unqualified caller contexts: prove read neutrality only,
        # not permission to overlap a production H writer with another writer.
        host_id, delivery_id = uid(), uid()
        host_body, delivery_body = '{"host":"Fictional pending row"}', '{"delivery":"Fictional pending row"}'
        protection = HostProtection(self.store, self.views())
        self.host.execute('BEGIN IMMEDIATE')
        put(self.host, host_id, host_body)
        self.delivery.execute('BEGIN IMMEDIATE')
        put(self.delivery, delivery_id, delivery_body)
        before = self.host.total_changes, self.delivery.total_changes
        traces = []
        self.host.set_trace_callback(lambda sql: traces.append(('host', sql)))
        self.delivery.set_trace_callback(lambda sql: traces.append(('delivery', sql)))
        try:
            for ident, body in ((host_id, host_body), (delivery_id, delivery_body)):
                self.assertEqual(protection.point(ident), ('clear', (body,)))
                self.assertTrue(self.host.in_transaction)
                self.assertTrue(self.delivery.in_transaction)
            rows = {row.ident: (row.body, row.verdict) for row in protection.classified_rows(self.host)}
            self.assertEqual(rows, {host_id: (host_body, marker.CLEAR),
                                    delivery_id: (delivery_body, marker.CLEAR)})
            self.assertTrue(self.host.in_transaction)
            self.assertTrue(self.delivery.in_transaction)
            self.assertEqual(self.host.execute('SELECT data FROM requests WHERE id=?', (host_id,)).fetchone(), (host_body,))
            self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (delivery_id,)).fetchone(), (delivery_body,))
            self.assertEqual((self.host.total_changes, self.delivery.total_changes), before)
            self.assertFalse(any(sql.lstrip().split(None, 1)[0].upper() in
                                 {'BEGIN', 'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'RELEASE', 'ATTACH', 'DETACH'}
                                 for _, sql in traces))
        finally:
            self.host.set_trace_callback(None)
            self.delivery.set_trace_callback(None)
            self.host.rollback()
            self.delivery.rollback()
        self.assertIsNone(self.host.execute('SELECT 1 FROM requests WHERE id=?', (host_id,)).fetchone())
        self.assertIsNone(self.delivery.execute('SELECT 1 FROM requests WHERE id=?', (delivery_id,)).fetchone())

    def test_bad_captured_cells_and_foreign_host_binding_refuse(self):
        protection = HostProtection(self.store, self.views())
        for bad in ((True, b'{}'), (9, b'{}'), (1, '{}'), (1,), [1, b'{}']):
            with self.subTest(cell=bad), patch.object(PayloadRecords, 'cell', return_value=bad):
                with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE):
                    protection.point(uid())
        other_lock = threading.RLock()
        views = StorageViews.split(self.host, other_lock, self.delivery, self.delivery_lock)
        with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE):
            HostProtection(self.store, views)

    def test_wrong_bulk_database_refuses_before_any_sql(self):
        # Empty D ensures deleting the binding check cannot accidentally fail
        # because of overlap or malformed fixture content instead.
        self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))
        protection = HostProtection(self.store)
        traces = []
        self.host.set_trace_callback(lambda sql: traces.append(('host', sql)))
        self.delivery.set_trace_callback(lambda sql: traces.append(('delivery', sql)))
        try:
            with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE) as failure:
                protection.classified_rows(self.delivery)
            self.assertEqual(str(failure.exception), UNAVAILABLE)
            self.assertEqual(traces, [])
        finally:
            self.host.set_trace_callback(None)
            self.delivery.set_trace_callback(None)

    def test_installed_guard_overrides_the_registered_uninstalled_fallback_profile(self):
        if not marker.sqlite_marker_available(self.host):
            self.skipTest('sqlite_marker_available is false; the installed guard requires SQL marker semantics.')
        guarded = messaging.MessagingStore(str(self.root / 'guarded-profile-host'), str(self.sessions))
        try:
            with patch.object(guards, 'sqlite_marker_available', return_value=False):
                guarded._uninstalled_payload_state = guards.bind_uninstalled_payload_state(guarded.db)
            # Restore the real capability probe before installing protection.
            with guarded.lock, guarded.db:
                guarded.db.execute('BEGIN IMMEDIATE')
                guarded._attachment_guard = guards.OwnerAttachmentGuard.install(guarded.db, guarded.lock)
            ident, body = uid(), '{"text":"é","attachment_owner_version":1}'
            self.assertEqual(marker.lexical_payload_state(body.encode('utf-8')), marker.UNCERTAIN)
            with self.delivery:
                put(self.delivery, ident, body)
            views = StorageViews.split(guarded.db, guarded.lock, self.delivery, self.delivery_lock)
            protection = HostProtection(guarded, views)
            self.assertEqual(protection.point(ident), ('conflict', None))
            facts = protection.classify_request_ids((ident,))
            self.assertEqual(facts[0].backend, 'sqlite')
        finally:
            guarded.close()

    def test_retained_link_and_outcome_presence_mask_without_decoding_their_records(self):
        if not marker.sqlite_marker_available(self.host):
            self.skipTest('sqlite_marker_available is false; the installed guard requires SQL marker semantics.')
        guarded = messaging.MessagingStore(str(self.root / 'guarded-host'), str(self.sessions))
        try:
            with guarded.lock, guarded.db:
                guarded.db.execute('BEGIN IMMEDIATE')
                guarded._attachment_guard = guards.OwnerAttachmentGuard.install(guarded.db, guarded.lock)
            pairs = [(uid(), guards.LINKS), (uid(), guards.OUTCOMES)]
            with guarded.lock, guarded.db:
                for ident, table in pairs:
                    guarded.db.execute('INSERT INTO ' + table + ' VALUES (?,zeroblob(4096))', (ident,))
            with self.delivery:
                for ident, _ in pairs:
                    put(self.delivery, ident, '{"message":"Fictional body stays masked"}')
            views = StorageViews.split(guarded.db, guarded.lock, self.delivery, self.delivery_lock)
            protection = HostProtection(guarded, views)
            facts = protection.classify_request_ids(ident for ident, _ in pairs)
            self.assertEqual([(f.retained_link, f.retained_outcome) for f in facts], [(True, False), (False, True)])
            for ident, _ in pairs:
                self.assertEqual(guarded._peer_payload(ident), ('conflict', None))
                self.assertEqual(protection.point(ident), ('conflict', None))
            rows = {row.ident: row for row in protection.classified_rows(guarded.db)}
            # Bulk preserves the old content-only projection. Quiet inspection
            # checks retained-ID cross-column conflicts separately.
            self.assertTrue(all(rows[ident].body == '{"message":"Fictional body stays masked"}'
                                and rows[ident].verdict == marker.CLEAR for ident, _ in pairs))
        finally:
            guarded.close()

    def test_equal_utf16_files_match_shared_and_mismatched_encoding_refuses(self):
        # Private main file is created through the host's own checked fixture path.
        state = self.root / 'utf16-host'
        messaging.private_state_folder(str(state))
        path = state / 'officer-messages.sqlite3'
        descriptor = messaging.private_state_file(str(path), True, messaging.DATABASE_REFUSED)
        os.close(descriptor)
        with closing(sqlite3.connect(str(path))) as seed:
            seed.execute("PRAGMA encoding='UTF-16le'")
            seed.execute('CREATE TABLE fixture_encoding(seed INTEGER)')
            seed.commit()
        alternate = messaging.MessagingStore(str(state), str(self.sessions))
        try:
            with closing(sqlite3.connect(str(self.root / 'utf16-delivery.sqlite3'))) as delivery:
                delivery.execute("PRAGMA encoding='UTF-16le'")
                delivery.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
                delivery.commit()
                ident, body = uid(), '{"message":"Fictional encoded body"}'
                with alternate.lock, alternate.db:
                    put(alternate.db, ident, body)
                expected = alternate._peer_payload(ident)
                with alternate.lock, alternate.db:
                    alternate.db.execute('DELETE FROM requests WHERE id=?', (ident,))
                with delivery:
                    put(delivery, ident, body)
                lock = threading.RLock()
                equal = StorageViews.split(alternate.db, alternate.lock, delivery, lock)
                self.assertEqual(HostProtection(alternate, equal).point(ident), expected)
                mismatch = StorageViews.split(self.host, self.store.lock, delivery, lock)
                with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE):
                    HostProtection(self.store, mismatch)
        finally:
            alternate.close()

    def late_utf16_creation(self, operation):
        for creator in ('bound', 'other'):
            with self.subTest(creator=creator):
                self.late_utf16_creation_by(operation, creator)

    def late_utf16_creation_by(self, operation, creator):
        # Bare SQLite connections are adversarial fixtures, not client openers.
        # A connection to an empty file initially reports UTF-8; its own writer
        # or another connection establishes UTF-16 after the operation is bound.
        ident = uid()
        encoded = b'{"m":"Fictional"} '
        body = encoded.decode('utf-16le')
        with self.host:
            put(self.host, ident, body)
        self.assertEqual(self.store._peer_payload(ident), ('uncertain', None))
        shared = HostProtection(self.store).classified_rows(self.host).fetchall()
        self.assertEqual(next(row for row in shared if row[0] == ident),
                         (ident, None, marker.UNCERTAIN))
        with self.host:
            self.host.execute('DELETE FROM requests WHERE id=?', (ident,))

        with tempfile.TemporaryDirectory(prefix='late-encoding-', dir=str(self.root)) as folder:
            path = Path(folder) / 'delivery.sqlite3'
            with closing(sqlite3.connect(str(path))) as delivery:
                views = StorageViews.split(self.host, self.store.lock,
                                           delivery, threading.RLock())
                protection = HostProtection(self.store, views)
                self.assertEqual(delivery.execute('PRAGMA encoding').fetchone(), ('UTF-8',))
                self.assertEqual(path.stat().st_size, 0)
                creator_connection = (nullcontext(delivery) if creator == 'bound'
                                      else closing(sqlite3.connect(str(path))))
                with creator_connection as other:
                    other.execute("PRAGMA encoding='UTF-16le'")
                    other.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
                    put(other, ident, body)
                    other.commit()
                    self.assertEqual(other.execute('PRAGMA encoding').fetchone(), ('UTF-16le',))
                    self.assertEqual(other.execute('SELECT CAST(data AS BLOB) FROM requests').fetchone(),
                                     (encoded,))
                    before = self.host.total_changes, delivery.total_changes, other.total_changes
                    self.assertFalse(self.host.in_transaction)
                    self.assertFalse(delivery.in_transaction)
                    self.assertFalse(other.in_transaction)
                    traces = []
                    self.host.set_trace_callback(lambda sql: traces.append(sql))
                    delivery.set_trace_callback(lambda sql: traces.append(sql))
                    try:
                        with self.assertRaisesRegex(guards.OwnerGuardError, UNAVAILABLE) as failure:
                            if operation == 'point':
                                protection.point(ident)
                            elif operation == 'bulk':
                                protection.classified_rows(self.host)
                            else:
                                # First wrapper call after the late creation;
                                # no previous point/bulk read refreshes its schema.
                                with patch.object(type(self.store), '_storage_views',
                                                  property(lambda instance: views)):
                                    self.store.bridge_host.reservation.payload(ident)
                        self.assertEqual(str(failure.exception), UNAVAILABLE)
                    finally:
                        self.host.set_trace_callback(None)
                        delivery.set_trace_callback(None)
                    self.assertEqual((self.host.total_changes, delivery.total_changes,
                                      other.total_changes), before)
                    self.assertFalse(self.host.in_transaction)
                    self.assertFalse(delivery.in_transaction)
                    self.assertFalse(other.in_transaction)
                    self.assertFalse(any(sql.lstrip().split(None, 1)[0].upper() in
                                         ('BEGIN', 'COMMIT', 'ROLLBACK', 'INSERT', 'UPDATE',
                                          'DELETE', 'REPLACE', 'CREATE', 'ALTER', 'DROP')
                                         for sql in traces))

    def test_late_utf16_creation_refuses_point_on_sql_profile(self):
        if not marker.sqlite_marker_available(self.host):
            self.skipTest('sqlite_marker_available is false; this case requires the SQL marker semantics.')
        self.store._uninstalled_payload_state = marker.sqlite_payload_state
        self.late_utf16_creation('point')

    def test_late_utf16_creation_refuses_point_on_registered_fallback(self):
        with self.fallback():
            self.late_utf16_creation('point')

    def test_late_utf16_creation_refuses_bulk_on_sql_profile(self):
        if not marker.sqlite_marker_available(self.host):
            self.skipTest('sqlite_marker_available is false; this case requires the SQL marker semantics.')
        self.store._uninstalled_payload_state = marker.sqlite_payload_state
        self.late_utf16_creation('bulk')

    def test_late_utf16_creation_refuses_bulk_on_registered_fallback(self):
        with self.fallback():
            self.late_utf16_creation('bulk')

    def test_live_wrapper_first_read_refuses_late_utf16_creation_on_sql_profile(self):
        if not marker.sqlite_marker_available(self.host):
            self.skipTest('sqlite_marker_available is false; this case requires the SQL marker semantics.')
        self.store._uninstalled_payload_state = marker.sqlite_payload_state
        self.late_utf16_creation('wrapper')

    def test_live_wrapper_first_read_refuses_late_utf16_creation_on_registered_fallback(self):
        with self.fallback():
            self.late_utf16_creation('wrapper')

    def test_bulk_encoding_refusal_closes_delivery_cursor_with_error_traceback_retained(self):
        for profile in ('sql', 'fallback'):
            with self.subTest(profile=profile):
                if profile == 'sql' and not marker.sqlite_marker_available(self.host):
                    self.skipTest('sqlite_marker_available is false; this case requires the SQL marker semantics.')
                backend = (self.fallback() if profile == 'fallback' else
                           patch.object(self.store, '_uninstalled_payload_state', marker.sqlite_payload_state))
                with backend:
                    for creator in ('bound', 'other'):
                        with self.subTest(creator=creator), \
                                tempfile.TemporaryDirectory(prefix='retained-error-', dir=str(self.root)) as folder:
                            path = Path(folder) / 'delivery.sqlite3'
                            with closing(sqlite3.connect(str(path))) as delivery:
                                protection = HostProtection(self.store, StorageViews.split(
                                    self.host, self.store.lock, delivery, threading.RLock()))
                                self.assertEqual(path.stat().st_size, 0)
                                creator_connection = (nullcontext(delivery) if creator == 'bound'
                                                      else closing(sqlite3.connect(str(path))))
                                with creator_connection as writer:
                                    writer.execute("PRAGMA encoding='UTF-16le'")
                                    writer.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
                                    ident, body = uid(), b'{"m":"Fictional"} '.decode('utf-16le')
                                    put(writer, ident, body)
                                    writer.commit()
                                before = self.host.total_changes, delivery.total_changes
                                retained = None
                                try:
                                    # assertRaises clears the caught traceback. Keep the actual
                                    # error alive, including the product frame's local cursor.
                                    try:
                                        protection.classified_rows(self.host)
                                    except guards.OwnerGuardError as error:
                                        retained = error
                                    self.assertIsNotNone(retained)
                                    self.assertEqual(str(retained), UNAVAILABLE)
                                    traceback = retained.__traceback__
                                    self.assertIsNotNone(traceback)
                                    self.assertFalse(self.host.in_transaction)
                                    self.assertFalse(delivery.in_transaction)
                                    with closing(sqlite3.connect(str(path), timeout=0)) as probe:
                                        probe_before = probe.total_changes
                                        try:
                                            probe.execute('BEGIN EXCLUSIVE')
                                        finally:
                                            if probe.in_transaction:
                                                probe.rollback()
                                        self.assertFalse(probe.in_transaction)
                                        self.assertEqual(probe.total_changes, probe_before)
                                        self.assertEqual(probe.execute('SELECT id,data FROM requests').fetchall(),
                                                         [(ident, body)])
                                    self.assertIs(retained.__traceback__, traceback)
                                    self.assertEqual((self.host.total_changes, delivery.total_changes), before)
                                    self.assertFalse(self.host.in_transaction)
                                    self.assertFalse(delivery.in_transaction)
                                finally:
                                    # Release test-retained frames only after the exclusive
                                    # probe has observed the still-live refusal traceback.
                                    if retained is not None:
                                        retained.__traceback__ = None
                                    retained = None
                                    traceback = None


if __name__ == '__main__':
    unittest.main()
