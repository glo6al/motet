"""Claude delivery runs on its declared host without the application source."""
import json
from contextlib import nullcontext
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import claude_delivery as delivery, peer_bridge, peer_lifecycle, peer_progress


class Requests:
    mode = 'shared'

    def __init__(self, db, order):
        self.db, self.order = db, order

    def rows(self):
        return [json.loads(raw) for raw, in self.db.execute('SELECT data FROM requests')]

    def put(self, row):
        self.order.append('put')
        self.db.execute('INSERT OR REPLACE INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))


class Attachments:
    def __init__(self):
        self.value, self.checked = None, []

    def mount(self):
        return self.value

    def bind(self, value):
        self.value = value

    def busy(self, agent):
        self.checked.append(agent)
        return self.value is not None


class ClaudeDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.schema(self.db)
        peer_bridge.shared_schema(self.db)
        self.db.commit()
        self.order = []
        self.requests = Requests(self.db, self.order)
        self.attachments = Attachments()
        self.lock = threading.RLock()
        self.host = SimpleNamespace(db=self.db, lock=self.lock, requests=self.requests,
            attachments=self.attachments, worker_failed=False,
            owner_pin=SimpleNamespace(prepare=lambda row: True, check=lambda agent, revision: None),
            reservation=SimpleNamespace(reserved=lambda request_id: False, host_scope=nullcontext), _peer_progress_clock=None)
        self.service = delivery.ClaudeMod(self.host)

    def test_constructor_creates_exactly_its_seven_tables_on_the_declared_host(self):
        tables = {name for name, in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if name.startswith('claude_mod_')}
        self.assertEqual(tables, {'claude_mod_pairs', 'claude_mod_enrollments', 'claude_mod_decisions',
            'claude_mod_decision_counter', 'claude_mod_reservations', 'claude_mod_setup_codes', 'claude_mod_grants'})
        self.assertIs(self.service.store, self.host)
        self.assertIsNone(self.service.attachment_mount)
        self.assertFalse(self.db.in_transaction)

    def test_direct_put_keeps_lifecycle_storage_and_progress_in_the_callers_transaction(self):
        request_id, agent = str(uuid.uuid4()), 'c:' + str(uuid.uuid4())
        created = time.time() - 1
        row = dict(request_id=request_id, agent=agent, created=created, launched=True, state='queued',
            origin='peer', runtime='claude', transport=delivery.TRANSPORT, bridge_version=2,
            mod_enrollment=str(uuid.uuid4()), mod_attempt_id=str(uuid.uuid4()), mod_generation=str(uuid.uuid4()),
            lifecycle_protocol=2, mod_project='/fictional-project', target_project='/fictional-project',
            question='Fictional request.', reply='', error='')
        with self.db:
            self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                (str(uuid.uuid4()), agent, '{}', 'a' * 64, request_id, str(uuid.uuid4()),
                 created, created + .25, 'Fictional request.'))
        reconcile, ensure = delivery.peer_lifecycle.reconcile, delivery.peer_progress.ensure

        def checked_reconcile(*args, **kwargs):
            self.assertTrue(self.db.in_transaction)
            self.order.append('reconcile')
            return reconcile(*args, **kwargs)

        def checked_ensure(host, current):
            self.assertIs(host, self.host)
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.order, ['reconcile', 'put'])
            self.assertEqual(json.loads(self.db.execute('SELECT data FROM requests WHERE id=?',
                                                       (request_id,)).fetchone()[0]), current)
            self.order.append('ensure')
            return ensure(host, current)

        with patch.object(delivery.peer_lifecycle, 'reconcile', checked_reconcile), \
                patch.object(delivery.peer_progress, 'ensure', checked_ensure):
            with peer_bridge.transaction(self.db, self.lock):
                self.service.put(row)
                self.assertTrue(self.db.in_transaction, 'put must leave commit to its caller.')
        self.assertEqual(self.order, ['reconcile', 'put', 'ensure'])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.service.rows(), [row])
        self.assertIn('progress', peer_lifecycle.get(self.db, request_id)['evidence'])
        self.assertEqual(peer_progress.load(self.db, request_id)['version'], 1)

    def test_bridge_objects_and_the_opaque_attachment_mount_are_bound_explicitly(self):
        shared, peers, replies = object(), object(), object()
        self.service.bind_bridges(shared=shared, peers=peers, reply_delivery=replies)
        self.assertIs(self.service.shared, shared)
        self.assertIs(self.service.peers, peers)
        self.assertIs(self.service.reply_delivery, replies)
        for name in ('shared', 'peers', 'reply_delivery', '_save'):
            self.assertFalse(hasattr(self.host, name))
        mount = object()
        self.service.attachment_mount = mount
        self.assertIs(self.attachments.mount(), mount)
        self.assertIs(self.service.attachment_mount, mount)
        agent = 'c:' + str(uuid.uuid4())
        self.assertTrue(self.service.attachment_busy(agent))
        self.assertEqual(self.attachments.checked, [agent])


if __name__ == '__main__':
    unittest.main()
