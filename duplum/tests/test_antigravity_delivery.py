"""The delivery adapter runs against only its declared storage service."""
from contextlib import contextmanager
import json
import os
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import antigravity_delivery as delivery, antigravity_messages_install as installer, peer_bridge
from duplum.host import RequestStorageError


class Requests:
    def __init__(self, db, lock, proof):
        self.db, self.lock, self.proof = db, lock, proof
        self.mode = 'shared'
        self.writer_states, self.saves = [], []
        self.fail_save = False

    def rows(self):
        return [json.loads(raw) for raw, in self.db.execute('SELECT data FROM requests')]

    def save(self, row, commit=True, ordinary_proof=None):
        self.saves.append((dict(row), commit, ordinary_proof, self.db.in_transaction))
        if self.fail_save:
            raise RequestStorageError('Fictional temporary storage refusal.')
        self.db.execute('INSERT OR REPLACE INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))
        if commit:
            self.db.commit()

    @contextmanager
    def writer(self):
        with peer_bridge.transaction(self.db, self.lock):
            self.writer_states.append((self.db.in_transaction, self.lock._is_owned()))
            yield self.proof


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        self.lock = threading.RLock()
        self.proof = SimpleNamespace(eligible=True)
        self.requests = Requests(self.db, self.lock, self.proof)
        self.host = SimpleNamespace(db=self.db, lock=self.lock, requests=self.requests)
        config = patch.object(installer, 'configuration', return_value=None)
        config.start()
        self.addCleanup(config.stop)

    def service(self):
        return delivery.Messages(self.host, os.path.abspath('fictional-provider'))

    def claim(self):
        service = self.service()
        request_id = str(uuid.uuid4())
        row = dict(request_id=request_id, transport=delivery.TRANSPORT, state='queued',
                   launched=True, reply='', error='')
        self.db.execute('INSERT INTO requests VALUES (?,?)', (request_id, json.dumps(row)))
        self.db.execute('INSERT INTO antigravity_message_claims VALUES (?,?,NULL)', (request_id, 'a' * 64))
        self.db.commit()
        return service, request_id, row

    def test_constructor_creates_its_schema_inside_the_declared_writer_and_uses_the_same_proof(self):
        service = self.service()
        self.assertIs(service.store, self.host)
        self.assertEqual(self.requests.writer_states, [(True, True)])
        self.assertFalse(self.proof.eligible)
        self.assertEqual(self.db.execute("SELECT sql FROM main.sqlite_master WHERE name=?", (delivery.TABLE,)).fetchone(),
                         (delivery.SCHEMA,))
        self.assertFalse(self.db.in_transaction)
        self.proof.eligible = True
        self.service()
        self.assertTrue(self.proof.eligible)
        self.assertEqual(self.requests.writer_states, [(True, True), (True, True)])

    def test_shadow_schema_refusal_rolls_back_the_declared_writer(self):
        self.db.execute('CREATE TEMP TABLE antigravity_message_claims (id TEXT)')
        with self.assertRaisesRegex(ValueError, 'Antigravity claim storage is unavailable'):
            self.service()
        self.assertFalse(self.db.in_transaction)
        self.assertIsNone(self.db.execute("SELECT 1 FROM main.sqlite_master WHERE name=?", (delivery.TABLE,)).fetchone())
        self.assertTrue(self.proof.eligible)

    def test_report_saves_the_claim_and_row_through_requests_and_replays_without_another_save(self):
        service, request_id, _ = self.claim()
        service.report(request_id, 'a' * 64, 'failed')
        row, commit, proof, active = self.requests.saves[-1]
        self.assertEqual(row['state'], 'failed')
        self.assertFalse(commit)
        self.assertIs(proof, self.proof)
        self.assertTrue(active)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.db.execute('SELECT result FROM antigravity_message_claims').fetchone(), ('failed',))
        self.assertEqual(self.requests.rows()[0]['state'], 'failed')
        service.report(request_id, 'a' * 64, 'failed')
        self.assertEqual(len(self.requests.saves), 1)
        with self.assertRaises(peer_bridge.PeerError) as refusal:
            service.report(request_id, 'a' * 64, 'accepted')
        self.assertEqual(refusal.exception.status, 409)
        self.assertEqual(len(self.requests.saves), 1)

    def test_storage_refusal_rolls_back_the_report_and_the_same_claim_can_retry(self):
        service, request_id, original = self.claim()
        self.requests.fail_save = True
        with self.assertRaises(RequestStorageError):
            service.report(request_id, 'a' * 64, 'failed')
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.requests.rows(), [original])
        self.assertEqual(self.db.execute('SELECT result FROM antigravity_message_claims').fetchone(), (None,))
        self.requests.fail_save = False
        service.report(request_id, 'a' * 64, 'failed')
        self.assertEqual(self.db.execute('SELECT result FROM antigravity_message_claims').fetchone(), ('failed',))
        self.assertEqual(self.requests.rows()[0]['state'], 'failed')


if __name__ == '__main__':
    unittest.main()
