"""Real local owner routes; dormant admission persistence is not selected."""
from contextlib import ExitStack, contextmanager
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import officer_wake as wake
import peer_admin as admin
import peer_admin_host as host
import peer_bridge
import server
import test_officer_fulfillment as fulfillment
import test_officer_wake as idle
from duplum import owner_protocol


@contextmanager
def real_store():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(os.path.realpath(folder)); sessions = root / 'sessions'; sessions.mkdir()
        store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        try:
            yield store
        finally:
            store.close()


@contextmanager
def existing_fixture(case):
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(case.__unittest_skip_why__)
    current = case('runTest'); current.setUp()
    try:
        yield current
    finally:
        try:
            current.tearDown()
        finally:
            current.doCleanups()


@contextmanager
def actual_http(store):
    with ExitStack() as stack:
        stack.enter_context(patch.object(server, 'MESSAGING', store))
        stack.enter_context(patch.object(server, 'KEY', 'fictional-owner-key'))
        httpd = server.Server(('127.0.0.1', 0), server.H)
        stack.enter_context(patch.object(server, 'PORT', httpd.server_port))
        thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=.01), daemon=True)
        thread.start()
        try:
            yield httpd.server_port
        finally:
            httpd.shutdown(); httpd.server_close(); thread.join(3)
            if thread.is_alive():
                raise AssertionError('The fictional owner HTTP server did not stop.')


def post(port, operation, body='{}', headers=None):
    values = {'X-Live-Room-Key': 'fictional-owner-key', 'Content-Type': 'application/json'}
    values.update(headers or {})
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        connection.request('POST', '/bridge-admin/v1/' + operation, body, values)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


class OwnerClientRoutingTests(unittest.TestCase):
    def test_real_constructor_issues_one_endpoint_before_open_without_reading_connection(self):
        original, issued = messaging.BridgeHost, []
        class Unopened:
            @property
            def db(self):
                raise AssertionError('Endpoint construction read an unopened database.')
            @property
            def lock(self):
                raise AssertionError('Endpoint construction read an unopened lock.')
        self.assertIsInstance(original(Unopened()), original)
        def construct(store):
            self.assertNotIn('db', vars(store), 'Endpoint was first created after database setup.')
            endpoint = original(store); issued.append(endpoint); return endpoint
        with patch.object(messaging, 'BridgeHost', side_effect=construct), real_store() as store:
            self.assertEqual(len(issued), 1)
            for _ in range(3):
                self.assertIs(store.bridge_host, issued[0])
                self.assertIs(store.bridge_host.db, store.db)
                self.assertIs(store.bridge_host.lock, store.lock)
            for name in ('_consume', '_storage_views', 'codex_open', 'codex_app_running'):
                with self.subTest(name=name), self.assertRaises(AttributeError):
                    getattr(store.bridge_host, name)

    def test_facades_keep_endpoint_and_host_callbacks_distinct(self):
        with real_store() as store:
            data, calls = {'cursor': 'fictional'}, []
            for public, core in ((host.held, 'held_state'), (host.waiting, 'waiting_state')):
                with self.subTest(core=core):
                    def read(receiver, request):
                        calls.append((core, receiver, request)); return {'waiting': ['fictional-item']}
                    def publish(items, receiver):
                        calls.append(('public', receiver, items)); return ['fictional-public-item']
                    with patch.object(admin, core, side_effect=read), patch.object(admin, '_waiting_public', side_effect=publish):
                        self.assertEqual(public(store, data), {'waiting': ['fictional-public-item']})
                    self.assertIs(calls[-2][1], store.bridge_host)
                    self.assertIs(calls[-2][2], data)
                    self.assertIs(calls[-1][1], store)
            with patch.object(admin, 'release_due', return_value='fictional-release') as release:
                self.assertEqual(host.release_overdue(store, 123.), 'fictional-release')
            release.assert_called_once_with(store.bridge_host, store._owner_release_clock, 123.)

    def test_protected_record_is_passive_and_does_not_select_admission_records(self):
        with real_store() as store:
            identity = str(uuid.uuid4()); raw = json.dumps({'request_id': identity, 'origin': 'owner'})
            with store.db:
                store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, raw))
            expected, before = store.reservation.payload(identity), store.db.total_changes
            statements, receivers, original = [], [], admin.record
            def read(receiver, ident):
                receivers.append(receiver); return original(receiver, ident)
            store.db.set_trace_callback(statements.append)
            try:
                with patch.object(admin, 'record', side_effect=read), \
                        patch.object(owner_protocol.BridgeAdmissions, 'lookup', side_effect=AssertionError('Receipt lookup selected by a passive read.')), \
                        patch.object(owner_protocol.BridgeAdmissions, 'record', side_effect=AssertionError('Admission record selected by a passive read.')):
                    self.assertEqual(host.protected_record(store, identity), expected)
            finally:
                store.db.set_trace_callback(None)
            self.assertEqual(receivers, [store.bridge_host])
            self.assertEqual(store.db.total_changes, before); self.assertFalse(store.db.in_transaction)
            self.assertTrue(statements)
            self.assertTrue(all(sql.lstrip().upper().startswith(('SELECT', 'WITH')) for sql in statements))

    def test_row_enumeration_routes_metadata_and_keeps_protocol_schema_dormant(self):
        with real_store() as store:
            identity = str(uuid.uuid4()); row = {'request_id': identity, 'origin': 'owner'}
            with store.db:
                store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, json.dumps(row)))
            calls = []
            def metadata(receiver, identities):
                calls.append((receiver, tuple(identities))); return {}
            with patch.object(admin, 'peer_ids', side_effect=metadata):
                self.assertEqual(store._rows(), [row])
            self.assertEqual(calls, [(store.bridge_host, (identity,))])
            tables = {name for name, in store.db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            self.assertTrue(tables.isdisjoint({'owner_admissions', 'owner_refusals', 'owner_changes',
                                              'owner_record_identity', 'owner_historical_bindings',
                                              'owner_intents', 'owner_copies', 'owner_mirror_cursor',
                                              'owner_mirror_reports'}))

    def test_actual_http_dispatch_selects_endpoint_for_core_and_host_for_host_routes(self):
        operations = ('inspect', 'retire', 'held', 'waiting', 'open_waiting', 'dismiss_waiting')
        core = {'inspect', 'retire', 'dismiss_waiting'}
        with real_store() as store, actual_http(store) as port, ExitStack() as patches:
            calls = []
            for operation in operations:
                def callback(receiver, data, operation=operation):
                    calls.append((operation, receiver, data)); return {'operation': operation}
                patches.enter_context(patch.object(admin, operation, side_effect=callback))
            for operation in operations:
                with self.subTest(operation=operation):
                    self.assertEqual(post(port, operation.replace('_', '-'), '{"fictional":1}'),
                                     (200, {'operation': operation}))
                    self.assertEqual(calls[-1][0::2], (operation, {'fictional': 1}))
                    self.assertIs(calls[-1][1], store.bridge_host if operation in core else store)
            self.assertEqual(len(calls), len(operations))

    def test_actual_http_authentication_and_body_bounds_precede_dispatch(self):
        with real_store() as store, actual_http(store) as port, \
                patch.object(admin, 'inspect', return_value={}) as inspect:
            self.assertEqual(post(port, 'inspect', '{', {'X-Live-Room-Key': 'fictional-wrong-key',
                              'Content-Length': str(admin.MAX_BODY + 1)}),
                             (403, {'error': 'Owner authentication is required.'}))
            self.assertEqual(post(port, 'inspect', '{', {'Content-Length': str(admin.MAX_BODY + 1)})[0], 413)
            self.assertEqual(post(port, 'inspect', '{"x":1,"x":2}')[0], 400)
            self.assertEqual(post(port, 'inspect', '{}', {'Content-Type': 'text/plain'})[0], 400)
            inspect.assert_not_called()

    @unittest.skipIf(os.name == 'nt', 'Existing fulfillment fixture uses POSIX native files.')
    def test_real_fulfillment_launch_read_uses_endpoint_and_live_patch_route(self):
        with existing_fixture(fulfillment.FulfillmentTests) as current:
            current.source()
            calls, original = [], admin.launches
            def launches(receiver, agent, since):
                calls.append((receiver, agent, since)); return original(receiver, agent, since)
            with patch.object(admin, 'launches', side_effect=launches):
                current.interrupt()
            self.assertTrue(calls, 'The actual fulfillment did not reach its launch read.')
            self.assertTrue(all(receiver is current.store.bridge_host for receiver, _, _ in calls))
            self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (1,))

    @unittest.skipIf(os.name == 'nt', 'Existing wake fixture uses POSIX native files.')
    def test_real_step_away_host_writer_allows_protected_record_but_no_bridge_transaction_or_receipt(self):
        with existing_fixture(idle.WakeTests) as current:
            _, row, _ = current.f.queued(); current.f.now += 120
            records, waiting, journals = [], [], []
            read, wait, journal, transaction = admin.record, admin.waiting_items, wake.record, peer_bridge.transaction
            def protected(receiver, ident):
                records.append((receiver, current.store.db.in_transaction)); return read(receiver, ident)
            def waiting_read(receiver, *args, **kwargs):
                waiting.append(receiver); return wait(receiver, *args, **kwargs)
            def host_journal(receiver, *args, **kwargs):
                journals.append((receiver, current.store.db.in_transaction)); return journal(receiver, *args, **kwargs)
            @contextmanager
            def checked_transaction(db, *args, **kwargs):
                self.assertFalse(current.store.db.in_transaction,
                                 'A bridge transaction was opened inside the step-away H writer.')
                with transaction(db, *args, **kwargs) as result:
                    yield result
            with patch.object(admin, 'record', side_effect=protected), \
                    patch.object(admin, 'waiting_items', side_effect=waiting_read), \
                    patch.object(wake, 'record', side_effect=host_journal), \
                    patch.object(peer_bridge, 'transaction', checked_transaction), \
                    patch.object(owner_protocol.BridgeAdmissions, '_transaction', side_effect=AssertionError('Receipt transaction inside the wake.')), \
                    patch.object(owner_protocol.BridgeAdmissions, 'lookup', side_effect=AssertionError('Receipt lookup inside the wake.')), \
                    patch.object(owner_protocol.BridgeAdmissions, 'record', side_effect=AssertionError('Admission record inside the wake.')):
                wake.tick(current.store)
            self.assertTrue(waiting)
            self.assertTrue(all(receiver is current.store.bridge_host for receiver in waiting))
            self.assertTrue(records)
            self.assertTrue(all(receiver is current.store.bridge_host for receiver, _ in records))
            self.assertTrue(any(active for _, active in records), 'No protected record was read inside the H writer.')
            self.assertTrue(journals)
            self.assertTrue(all(receiver is current.store for receiver, _ in journals))
            self.assertTrue(any(active for _, active in journals), 'The H journal was not read inside its writer.')
            self.assertEqual(current.opened, ['codex://threads/' + row['agent'][2:]])
            self.assertEqual(wake.record(current.store, row['request_id'])['outcome'], 'opened')
            self.assertFalse(current.store.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
