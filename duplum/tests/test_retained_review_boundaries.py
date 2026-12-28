"""Exact historical limits and revocation boundaries remain observable."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import peer_bridge as bridge, peer_lifecycle as lifecycle
from duplum import peer_reply_delivery as replies


class RetainedBoundaryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = str(Path(folder.name) / 'records.sqlite3')
        self.db = sqlite3.connect(path)
        self.addCleanup(self.db.close)
        bridge.shared_schema(self.db)
        self.db.commit()
        self.host = SimpleNamespace(db=self.db, lock=threading.RLock())
        self.manager = replies.ReplyDelivery(self.host)
        self.observer = sqlite3.connect(path)
        self.addCleanup(self.observer.close)
        self.now = 1_700_000_000.25

    def seed_notice(self):
        # These notices and credentials are historical; their creation is retired.
        ident = str(uuid.uuid4())
        key = dict(id=ident, secret='a' * 64, providers=['codex'], created=self.now)
        row = dict(request_id=str(uuid.uuid4()), notice_id=str(uuid.uuid4()),
                   hook_id=ident, state='pending', error='')
        with self.db:
            self.db.execute('INSERT INTO peer_reply_hook_credentials VALUES (?,?,1,?,?)',
                            (ident, key['secret'], json.dumps(key['providers']), self.now))
            self.db.execute('INSERT INTO peer_reply_deliveries VALUES (?,?,?,?,?,?,0)',
                            (row['request_id'], row['notice_id'], 'pending', self.now,
                             self.now, json.dumps(row)))
        return key, row

    def test_reconcile_refuses_when_history_is_exactly_full(self):
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        agent = 'x:' + str(uuid.uuid4())
        with self.db:
            self.db.execute('INSERT INTO peer_execution VALUES (?,?,?,?,?,?)',
                            (first, agent, self.now, 'reserved', 'pending', '{}'))
        row = dict(request_id=second, agent=agent, state='unknown')
        meta = (agent, self.now, None, 1)
        with patch.object(lifecycle, 'MAX_RESERVATIONS', 1):
            with self.assertRaisesRegex(ValueError, '^Peer execution history is full; owner maintenance is required\\.$'):
                lifecycle.reconcile(self.db, row, meta)
        self.assertIsNone(lifecycle.get(self.db, second))
        with patch.object(lifecycle, 'MAX_RESERVATIONS', 2):
            lifecycle.reconcile(self.db, row, meta)
        self.assertIsNotNone(lifecycle.get(self.db, second))

    def test_authenticate_refuses_at_exactly_4096_unexpired_one_time_values(self):
        key, _ = self.seed_notice()
        raw, nonce, at, port = b'{}', 'f' * 64, str(int(self.now)), 1234
        with self.db:
            self.db.executemany('INSERT INTO peer_reply_nonces VALUES (?,?,?)',
                                ((key['id'], format(n, '064x'), self.now) for n in range(4096)))
        signature = bridge.mac(key['secret'], 'watch-peer-reply-request-v1', port,
                               'POST', '/peer-reply/v1/receipt', at, nonce,
                               self.manager.run_id, bridge.digest(raw))
        headers = {'X-Watch-Reply': key['id'], 'X-Watch-Time': at,
                   'X-Watch-Nonce': nonce, 'X-Watch-Run': self.manager.run_id,
                   'X-Watch-Signature': signature}
        with patch.object(replies.time, 'time', return_value=self.now), \
                patch.object(self.manager, 'credential', return_value=key):
            with self.assertRaises(bridge.PeerError) as caught:
                self.manager.authenticate(headers, raw, key['id'], port)
            self.assertEqual((caught.exception.status, str(caught.exception)),
                             (429, 'Reply-hook authentication limit reached.'))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_reply_nonces').fetchone(), (4096,))
            with self.db:
                self.db.execute('DELETE FROM peer_reply_nonces WHERE nonce=?', (format(0, '064x'),))
            self.assertEqual(self.manager.authenticate(headers, raw, key['id'], port), (key, nonce))

    def test_offline_revoke_changes_only_the_selected_credentials_pending_notice(self):
        selected, selected_row = self.seed_notice()
        other, other_row = self.seed_notice()
        def offline(state, action):
            with bridge.transaction(self.db, self.host.lock):
                result, undo = action('fictional-directory', self.db)
                self.assertIsNone(undo)
            return result
        with patch.object(replies, '_offline', offline):
            self.assertEqual(replies.revoke_offline('fictional-state', selected['id']), {'revoked': True})
        self.assertEqual(self.manager.get(selected_row['request_id'])['state'], 'failed')
        self.assertEqual(self.manager.get(other_row['request_id']), other_row)
        self.assertEqual(dict(self.observer.execute('SELECT id,active FROM peer_reply_hook_credentials')),
                         {selected['id']: 0, other['id']: 1})

    def test_revoke_commits_success_and_rolls_back_failure_as_seen_by_another_connection(self):
        key, row = self.seed_notice()
        original = self.manager._revoke
        failure = sqlite3.OperationalError('Fictional revocation failure.')
        def fail_after_changes():
            original()
            raise failure
        with patch.object(self.manager, '_revoke', fail_after_changes):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.manager.revoke()
        self.assertIs(caught.exception, failure)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.observer.execute('SELECT active FROM peer_reply_hook_credentials WHERE id=?',
                                              (key['id'],)).fetchone(), (1,))
        self.assertEqual(self.manager.get(row['request_id']), row)
        self.assertEqual(self.manager.revoke(), {'revoked': True})
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.observer.execute('SELECT active FROM peer_reply_hook_credentials WHERE id=?',
                                              (key['id'],)).fetchone(), (0,))
        self.assertEqual(self.observer.execute('SELECT state FROM peer_reply_deliveries WHERE request_id=?',
                                              (row['request_id'],)).fetchone(), ('failed',))


if __name__ == '__main__':
    unittest.main()
