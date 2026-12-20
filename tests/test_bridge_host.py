"""The bridge reads only the agreed live host members."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import peer_admin
import peer_bridge
from duplum.host import HOST_MEMBERS, HOST_CALLS, SERVICE_MEMBERS


class BridgeHostTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(os.path.realpath(temporary.name))
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)
        self.host = self.store.bridge_host

    def test_real_store_has_only_the_agreed_members_through_host(self):
        allowed = HOST_MEMBERS | HOST_CALLS
        for name in set(dir(self.store)) - allowed:
            if not name.startswith('__'):
                with self.subTest(name=name):
                    self.assertFalse(hasattr(self.host, name))
        self.assertIs(self.host.db, self.store.db)
        self.assertIs(self.host.lock, self.store.lock)
        self.assertIs(self.store.peers.store, self.host)
        self.assertIs(self.store.shared.store, self.host)
        self.assertIs(self.store.shared.peers, self.store.peers)
        with self.assertRaises(AttributeError):
            self.host.peers
        self.assertIs(self.store.shared.inbox.store, self.host)
        self.assertIs(self.store.reply_delivery.store, self.host)

    def test_assignment_is_refused_even_for_an_allowed_name(self):
        for name in ('available', 'db', 'unlisted'):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(self.host, name, None)

    def test_live_values_and_replaced_callbacks_are_not_cached(self):
        for name in ('available', 'worker_failed'):
            setattr(self.store, name, False)
            self.assertIs(getattr(self.host, name), False)
            setattr(self.store, name, True)
            self.assertIs(getattr(self.host, name), True)
        for name in ('codex_app_running', '_peer_progress_clock', '_peer_payload'):
            callback = lambda *args: 'fictional'
            with self.subTest(name=name), patch.object(self.store, name, callback, create=True):
                self.assertIs(getattr(self.host, name), callback)
                self.assertEqual(getattr(self.host, name)('ignored'), 'fictional')

    def test_optional_absence_and_late_services_stay_live(self):
        raw = SimpleNamespace()
        host = messaging.BridgeHost(raw)
        for name in ('codex_app_running', '_peer_progress_clock', 'state_dir', 'antigravity'):
            with self.subTest(name=name):
                self.assertFalse(hasattr(host, name))
                self.assertIsNone(getattr(host, name, None))
                value = object()
                setattr(raw, name, value)
                self.assertIs(getattr(host, name), value)
                delattr(raw, name)
                self.assertFalse(hasattr(host, name))

    def test_complete_contract_has_exactly_eighteen_names(self):
        self.assertEqual(len(HOST_MEMBERS | HOST_CALLS), 18)
        self.assertNotIn('peers', HOST_MEMBERS)
        self.assertNotIn('peers', SERVICE_MEMBERS)
        self.assertEqual(HOST_CALLS, {'owner_controls', 'held_acceptance', 'release_eligible'})

    def codex_target(self):
        return dict(provider='codex', native_id='11111111-1111-4111-8111-111111111111',
                    project='fictional-project', identity={'fictional': True})

    def test_supplied_sibling_is_called_by_real_codex_preflight(self):
        self.store.available = self.store.codex_available = True
        self.store.worker_failed = False
        sibling = self.store.peers
        shared = peer_bridge.SharedBridge(self.host, peers=sibling)
        target = self.codex_target()
        result = {'runtime': 'codex', 'fictional': 'transport'}
        with patch.object(sibling, '_preflight', return_value=result) as preflight:
            self.assertIs(shared._preflight(target), result)
        self.assertIs(shared.peers, sibling)
        preflight.assert_called_once_with(dict(runtime='codex', session=target['native_id'],
                                               project=target['project'], identity=target['identity']))

    def test_missing_sibling_codex_preflight_has_the_defined_refusal(self):
        self.store.available = self.store.codex_available = True
        self.store.worker_failed = False
        shared = peer_bridge.SharedBridge(self.host)
        self.assertIsNone(shared.peers)
        before = list(self.store.db.iterdump())
        changes = self.store.db.total_changes
        self.assertFalse(self.store.db.in_transaction)
        with self.assertRaises(peer_bridge.PeerError) as raised:
            shared._preflight(self.codex_target())
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(str(raised.exception), 'The selected chat transport is unavailable.')
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertEqual(list(self.store.db.iterdump()), before)
        self.assertFalse(self.store.db.in_transaction)
        acquired = []
        def try_lock():
            available = self.store.lock.acquire(blocking=False)
            acquired.append(available)
            if available:
                self.store.lock.release()
        worker = threading.Thread(target=try_lock, daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(acquired, [True])

    def test_list_only_bridge_without_a_sibling_still_uses_the_directory(self):
        credential = peer_bridge.initialize_service(self.store.db, {'providers': ['codex', 'claude'], 'history_days': 'all'})
        directory = Mock(spec=['list_agents'])
        listing = {'agents': [], 'next_cursor': None}
        directory.list_agents.return_value = listing
        shared = peer_bridge.SharedBridge(self.host, directory)
        self.assertIsNone(shared.peers)
        self.assertIs(shared.rpc(credential['credential_id'], {'method': 'list_agents', 'params': {}}), listing)
        directory.list_agents.assert_called_once_with()

    def test_controls_keep_reserved_rows_and_decoding_without_a_commit(self):
        rows = [('ordinary', {'action': 'steer', 'text': 'fictional first'}),
                ('protected', {'action': 'steer', 'text': 'fictional second'})]
        with self.store.lock, self.store.db:
            self.store.db.executemany('INSERT INTO controls VALUES (?,?)',
                                     [(key, json.dumps(value)) for key, value in rows])
        observations = []
        self.store.db.set_trace_callback(lambda sql: observations.append(
            (sql, self.store.lock._is_owned(), self.store.db.in_transaction)))
        try:
            with self.store.lock:
                self.store.db.execute('BEGIN IMMEDIATE')
                with patch.object(self.store, '_unreserved', return_value="id != 'protected'"):
                    self.assertEqual(self.store._controls(), [rows[0][1]])
                before = self.store.db.total_changes
                self.assertEqual(self.host.owner_controls(), [value for _, value in rows])
                self.assertEqual(self.store.db.total_changes, before)
                self.assertTrue(self.store.db.in_transaction)
                self.store.db.rollback()
        finally:
            self.store.db.set_trace_callback(None)
        exact = [item for item in observations if item[0] == 'SELECT data FROM controls']
        self.assertEqual(exact, [('SELECT data FROM controls', True, True)])
        with self.store.lock, self.store.db:
            self.store.db.execute('INSERT INTO controls VALUES (?,?)', ('damaged', '{'))
        with self.store.lock, self.assertRaises(json.JSONDecodeError):
            self.host.owner_controls()

    def test_active_entry_keeps_the_same_statement_and_never_maintains(self):
        agent = 'c:11111111-1111-4111-8111-111111111111'
        calls = []
        self.store.db.set_trace_callback(lambda sql: calls.append((sql, self.store.lock._is_owned())))
        try:
            with self.store.lock, self.store.db, patch.object(self.store.mods, 'maintain', side_effect=AssertionError('unexpected maintenance')):
                self.assertIsNone(self.host.mods.active_entry(agent))
                self.store.db.execute('INSERT INTO claude_mod_enrollments (id,token_hash,agent,project,generation,last_seen,active) VALUES (?,?,?,?,?,?,?)',
                                      ('entry', 'fictional-token-hash', agent, 'fictional-project', None, 0, 1))
                expected = self.store.mods.get('entry')
                self.assertEqual(self.host.mods.active_entry(agent), expected)
                self.store.db.execute('UPDATE claude_mod_enrollments SET active=0 WHERE id=?', ('entry',))
                self.assertIsNone(self.host.mods.active_entry(agent))
        finally:
            self.store.db.set_trace_callback(None)
        reads = [(sql, held) for sql, held in calls if sql.startswith('SELECT id FROM claude_mod_enrollments WHERE agent=')]
        self.assertEqual(len(reads), 3)
        self.assertTrue(all(held for _, held in reads))

    def test_admin_callbacks_keep_the_original_store_lock_transaction_and_live_patch(self):
        for name, expected in [('held_acceptance', 42), ('release_eligible', True)]:
            def callback(store, request_id):
                self.assertIs(store, self.store)
                self.assertEqual(request_id, 'fictional-id')
                self.assertTrue(store.lock._is_owned())
                self.assertTrue(store.db.in_transaction)
                return expected
            with self.subTest(name=name), peer_bridge.transaction(self.store.db, self.store.lock):
                with patch.object(peer_admin, name, side_effect=callback) as called:
                    self.assertEqual(getattr(self.host, name)('fictional-id'), expected)
                    called.assert_called_once_with(self.store, 'fictional-id')
                with patch.object(peer_admin, name, return_value='replacement'):
                    self.assertEqual(getattr(self.host, name)('fictional-id'), 'replacement')

    def test_capacity_calls_keep_the_same_short_circuit_order(self):
        calls = []
        with peer_bridge.transaction(self.store.db, self.store.lock):
            with patch.object(peer_admin, 'held_acceptance', side_effect=lambda *args: calls.append('held') or 42), \
                    patch.object(peer_admin, 'release_eligible', side_effect=lambda *args: calls.append('release') or True):
                self.store.shared._recipient_capacity('fictional-id', 'c:11111111-1111-4111-8111-111111111111', 'uncertain')
                self.assertEqual(calls, ['held'])
            calls.clear()
            with patch.object(peer_admin, 'held_acceptance', side_effect=lambda *args: calls.append('held')), \
                    patch.object(peer_admin, 'release_eligible', side_effect=lambda *args: calls.append('release') or True):
                self.store.shared._recipient_capacity('fictional-id', 'c:11111111-1111-4111-8111-111111111111', 'uncertain')
                self.assertEqual(calls, ['held', 'release'])


if __name__ == '__main__':
    unittest.main()
