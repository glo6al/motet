"""Joint reads through real host storage retain existing routes and snapshots."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging
import test_officer_messaging as owner_fixture
import test_shared_bridge as peer_fixture
from duplum import delivery_records, joint_records, namespace, owner_protocol


def uid():
    return str(uuid.uuid4())


@contextmanager
def fixture(kind):
    if getattr(kind, '__unittest_skip__', False):
        raise unittest.SkipTest(kind.__unittest_skip_why__)
    value = kind(methodName='runTest')
    value.setUp()
    try:
        yield value
    finally:
        try:
            value.tearDown()
        finally:
            value.doCleanups()


class HostJointCases(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)

    def test_real_permanent_reservation_is_fact_only_without_a_retained_payload(self):
        ident = uid()
        current = namespace.Namespace(self.store.db, self.store.lock)
        self.assertTrue(current.reserve(ident))
        expected = {ident: {'class': 'attachment', 'tables': frozenset()}}
        self.assertEqual(current.delivery_membership((ident,)), expected)
        self.assertEqual(current.lookup((ident,)), expected)
        self.assertTrue(self.store._attachment_reserved(ident))
        self.assertEqual(self.store._peer_payload(ident), ('clear', None))

    def test_real_owner_send_is_host_overlap_not_delivery_admission(self):
        with fixture(owner_fixture.MessagingTests) as current:
            sent = current.submit()
            self.assertEqual(sent['request_id'], current.rid)
            facts = namespace.Namespace(current.store.db, current.store.lock)
            self.assertEqual(facts.delivery_membership((current.rid,)), {
                current.rid: {'class': None, 'tables': frozenset()}})
            self.assertEqual(facts.lookup((current.rid,)), {
                current.rid: {'class': None, 'tables': frozenset({'requests'})}})
            self.assertFalse(current.store._attachment_reserved(current.rid))
            self.assertEqual(current.store.delivery_record(current.rid)['origin'], 'owner')

    def test_real_peer_send_has_delivery_membership_and_keeps_joint_payload_membership(self):
        with fixture(peer_fixture.SharedTests) as current:
            sent = current.send()
            ident = current.row(sent['request_id'])['request_id']
            facts = namespace.Namespace(current.store.db, current.store.lock)
            delivery = facts.delivery_membership((ident,))[ident]
            self.assertIn('shared_bridge_requests', delivery['tables'])
            self.assertIn('peer_execution', delivery['tables'])
            self.assertNotIn('requests', delivery['tables'])
            self.assertIsNone(delivery['class'])
            self.assertEqual(facts.lookup((ident,))[ident]['tables'], delivery['tables'] | {'requests'})

    def test_real_dormant_owner_admission_is_counted_without_decoding_the_row(self):
        owner_protocol.initialize(self.store.db)
        ident, now = uid(), time.time()
        row = dict(request_id=ident, agent='x:' + uid(), question='Fictional question.', author='owner',
                   envelope='Fictional envelope.', created=now, state='sending', launched=False,
                   reply='', error='', runtime='codex')
        identity = owner_protocol.Identity(row)
        bridge = owner_protocol.BridgeAdmissions(self.store.db, self.store.lock)
        self.assertEqual(bridge.admit(identity, now=now)['outcome'], 'accepted')
        facts = namespace.Namespace(self.store.db, self.store.lock)
        expected = {'class': None, 'tables': frozenset({'owner_admissions'})}
        self.assertEqual(facts.delivery_membership((ident,))[ident], expected)
        self.assertEqual(facts.lookup((ident,))[ident]['tables'], expected['tables'] | {'requests'})
        bridge.prune(ident, identity.digest)
        self.assertEqual(facts.delivery_membership((ident,))[ident], expected)

    def test_delivery_membership_never_calls_a_host_safeguard_or_reads_payload(self):
        ident = uid()
        with self.store.lock, self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (ident, 'not JSON'))
        with patch.object(self.store, '_attachment_reservation_sql', side_effect=AssertionError('No host classification.')), \
                patch.object(self.store, '_attachment_reserved', side_effect=AssertionError('No host safeguard.')), \
                patch.object(joint_records.JointRecords, 'namespace_membership', side_effect=AssertionError('No mixed view.')):
            self.assertEqual(namespace.Namespace(self.store.db, self.store.lock).delivery_membership((ident,)),
                             {ident: {'class': None, 'tables': frozenset()}})

    def test_existing_payload_route_uses_one_named_joint_read_and_preserves_mapping(self):
        ident = uid()
        original = self.store._attachment_reservation_sql
        calls = []
        def classify(column):
            calls.append(column)
            return original(column)
        for raw, expected in (((0, 'raw-body'), ('clear', ('raw-body',))),
                              ((0, None), ('clear', None)),
                              ((1, 'must stay hidden'), ('conflict', None)),
                              ((2, 'must stay hidden'), ('uncertain', None))):
            seen = []
            def read(view, selected, state_sql, *, clear=0):
                self.assertTrue(self.store.lock._is_owned())
                self.assertIs(view.db, self.store.db)
                self.assertEqual(selected, ident)
                self.assertEqual(state_sql, original('candidate.id'))
                self.assertEqual(clear, messaging.CLEAR)
                seen.append(selected)
                return raw
            with self.subTest(raw=raw), patch.object(self.store, '_attachment_reservation_sql', classify), \
                    patch.object(joint_records.JointRecords, 'protected_payload', read), \
                    patch.object(self.store, '_attachment_reservation', side_effect=AssertionError('No separate snapshot.')):
                self.assertEqual(self.store.bridge_host.reservation.payload(ident), expected)
            self.assertEqual(seen, [ident])
        self.assertEqual(calls, ['candidate.id'] * 4)

    def test_real_payload_statement_keeps_classification_and_raw_body_in_one_read(self):
        ident, body = uid(), '{ "request_id": "fictional", "state": "answered" } '
        with self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (ident, body))
        trace = []
        self.store.db.set_trace_callback(lambda sql: trace.append((sql, self.store.lock._is_owned())))
        try:
            self.assertEqual(self.store._peer_payload(ident), ('clear', (body,)))
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(len(trace), 1)
        self.assertTrue(trace[0][0].startswith('WITH selected AS ('))
        self.assertIn('SELECT data FROM requests WHERE requests.id=selected.id', trace[0][0])
        self.assertTrue(trace[0][1])
        self.assertFalse(self.store.db.in_transaction)
        with self.store.db:
            self.store.db.execute('UPDATE requests SET data=? WHERE id=?', ('{', ident))
        self.assertEqual(self.store._peer_payload(ident), ('uncertain', None))

    def test_unavailable_named_reads_propagate_instead_of_reporting_no_membership(self):
        error = sqlite3.OperationalError('Fictional read unavailable.')
        cases = ((delivery_records.DeliveryRecords, 'delivery_membership',
                  lambda: namespace.Namespace(self.store.db, self.store.lock).delivery_membership(('id',))),
                 (joint_records.JointRecords, 'namespace_membership',
                  lambda: namespace.Namespace(self.store.db, self.store.lock).lookup(('id',))),
                 (joint_records.JointRecords, 'protected_payload',
                  lambda: self.store._peer_payload('id')))
        for kind, method, call in cases:
            with self.subTest(method=method), patch.object(kind, method, side_effect=error):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    call()
                self.assertIs(caught.exception, error)
                self.assertFalse(self.store.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
