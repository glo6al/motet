"""Three owner boundaries use one disposable in-memory ledger."""
from contextlib import nullcontext
import json
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import owner_api, owner_protocol, peer_bridge, peer_lifecycle
from duplum.delivery_records import DeliveryRecords


def prepared(number, *, created):
    return dict(request_id=str(uuid.UUID(int=number)), agent='x:' + str(uuid.UUID(int=999)),
                name='Fictional chat', question='Fictional question ' + str(number), author='owner',
                envelope='Fictional envelope ' + str(number), created=created, state='sending',
                launched=False, reply='', error='', runtime='codex', path='/fictional/native.jsonl',
                device=1, inode=2, cursor=0)


class OwnerBoundaryRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = sqlite3.connect(':memory:')
        cls.addClassCleanup(cls.db.close)
        peer_bridge.shared_schema(cls.db)
        owner_protocol.initialize(cls.db)
        cls.lock = threading.RLock()

    def setUp(self):
        self.db.rollback()
        for table in ('requests', 'shared_bridge_requests', 'peer_execution', 'peer_execution_events',
                      'owner_changes', 'owner_record_identity', 'owner_refusals', 'owner_admissions'):
            self.db.execute('DELETE FROM ' + table)
        self.db.execute("DELETE FROM sqlite_sequence WHERE name='owner_changes'")
        self.db.commit()
        self.bridge = owner_protocol.BridgeAdmissions(self.db, self.lock)

    def test_release_scan_does_not_select_a_future_deadline_even_if_the_clock_advances(self):
        transport, public, credential, native = (str(uuid.UUID(int=n)) for n in (1, 2, 3, 4))
        agent, created, launched, observed = 'x:' + native, 1000.0, 1001.0, 1010.0
        snapshot = dict(agent_id=agent, provider='codex', project_id='a' * 64, identity_revision='b' * 64)
        records = DeliveryRecords(self.db, self.lock)
        records.shared_insert_admission(public, agent, json.dumps(snapshot), 'c' * 64,
                                         transport, credential, created, 'Fictional preview.')
        records.shared_set_launched(launched, transport)
        row = dict(request_id=transport, agent=agent, created=created, launched=True,
                   origin='peer', bridge_version=2, runtime='codex', state='unknown',
                   bound_turn='fictional-turn', reply='', candidate_reply='', final='')
        records.replace_request(transport, json.dumps(row))
        with patch.object(peer_lifecycle.time, 'time', return_value=observed):
            peer_lifecycle.reconcile(self.db, row)
        self.db.commit()
        before = peer_lifecycle.get(self.db, transport)
        deadline = peer_lifecycle.release_due(before['evidence'])
        self.assertEqual(deadline, observed + peer_lifecycle.RELEASE_WAIT)
        self.assertEqual(before['execution'], 'uncertain')

        def payload(ident):
            return 'clear', self.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()

        store = SimpleNamespace(db=self.db, lock=self.lock, reservation=SimpleNamespace(payload=payload, host_scope=nullcontext))
        # A scan uses its supplied time. The later transaction can observe a
        # newer wall clock, so its separate deadline check cannot hide a bad scan.
        with patch.object(peer_lifecycle.time, 'time', return_value=deadline):
            self.assertEqual(owner_api.release_due(store, owner_api.ReleaseClock(), deadline - 1), [])
            self.assertEqual(peer_lifecycle.get(self.db, transport), before)
            self.assertEqual(owner_api.release_due(store, owner_api.ReleaseClock(), deadline), [transport])
        retired = peer_lifecycle.get(self.db, transport)
        self.assertEqual(retired['execution'], 'retired')
        self.assertEqual(retired['evidence']['automatic_release']['deadline'], deadline)
        self.assertFalse(self.db.in_transaction)

    def test_recent_minute_excludes_records_exactly_sixty_seconds_old(self):
        now, boundary = 1000.0, 940.0
        for number in range(1, 11):
            identity = owner_protocol.Identity(prepared(number, created=boundary))
            self.assertEqual(self.bridge.admit(identity, now=boundary)['outcome'], 'accepted')
            self.bridge.save(identity.id, identity.digest,
                             dict(identity.row, state='answered', launched=True, reply='Fictional answer.'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM requests').fetchone(), (10,))
        identity = owner_protocol.Identity(prepared(100, created=now))
        receipt = self.bridge.admit(identity, now=now)
        self.assertEqual(receipt['outcome'], 'accepted')
        self.assertEqual(self.bridge.lookup(identity.id, identity.digest), receipt)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM requests').fetchone(), (11,))
        self.assertFalse(self.db.in_transaction)

    def test_empty_change_sequence_has_zero_head_and_no_gap_at_cursor_zero(self):
        self.assertIsNone(self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone())
        self.assertEqual(self.bridge.changes(0), dict(changes=[], cursor=0, gap=False))
        self.assertFalse(self.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
