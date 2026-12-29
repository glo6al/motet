"""The bridge reads only the agreed live host members."""
import copy
import json
import pickle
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
        self.assertIs(self.store.shared.antigravity, self.store.antigravity)
        self.assertIs(self.store.antigravity.shared, self.store.shared)
        self.assertIs(self.store.antigravity.store, self.host)
        self.assertIs(self.store.mods.store, self.host)
        self.assertIs(self.store.shared.mods, self.store.mods)
        self.assertIs(self.store.mods.shared, self.store.shared)
        self.assertIs(self.store.mods.peers, self.store.peers)
        self.assertIs(self.store.mods.reply_delivery, self.store.reply_delivery)
        with self.assertRaises(AttributeError):
            self.host.peers
        self.assertIs(self.store.shared.inbox.store, self.host)
        self.assertIs(self.store.reply_delivery.store, self.host)

    def test_codex_capabilities_are_owned_and_forwarded_live(self):
        self.assertIs(self.store.peers.codex, self.store.codex)
        self.assertIs(self.store.shared.codex, self.store.codex)
        for value in (None, False, True):
            self.store.codex_available = value
            self.assertIs(self.store.codex.available, value)
            self.store.codex.available = value
            self.assertIs(self.store.codex_available, value)
        callback = lambda: True
        self.store.codex_app_running = callback
        self.assertIs(self.store.codex.app_running, callback)
        self.assertIs(self.store.codex_app_running, callback)
        self.assertFalse(hasattr(self.host, 'codex_available'))
        self.assertFalse(hasattr(self.host, 'codex_app_running'))

    def test_codex_forwarding_attributes_keep_patch_and_delete_semantics(self):
        for name in ('codex_available', 'codex_app_running'):
            with self.subTest(name=name):
                original = getattr(self.store, name)
                replacement = object()
                with patch.object(self.store, name, replacement):
                    self.assertIs(getattr(self.store, name), replacement)
                self.assertIs(getattr(self.store, name), original)
                delattr(self.store, name)
                self.assertFalse(hasattr(self.store, name))
                setattr(self.store, name, original)
                self.assertIs(getattr(self.store, name), original)

    def test_assignment_is_refused_even_for_an_allowed_name(self):
        for name in ('available', 'db', 'unlisted'):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(self.host, name, None)

    def test_absent_adapter_assignment_does_not_attempt_a_binding(self):
        adapter = self.store.antigravity
        self.store.antigravity = None
        self.assertIsNone(self.store.antigravity)
        self.store.antigravity = adapter
        self.assertIs(self.store.shared.antigravity, adapter)
        self.assertIs(adapter.shared, self.store.shared)

    def test_live_values_and_replaced_callbacks_are_not_cached(self):
        for name in ('available', 'worker_failed'):
            setattr(self.store, name, False)
            self.assertIs(getattr(self.host, name), False)
            setattr(self.store, name, True)
            self.assertIs(getattr(self.host, name), True)
        for name in ('_peer_progress_clock',):
            callback = lambda *args: 'fictional'
            with self.subTest(name=name), patch.object(self.store, name, callback, create=True):
                self.assertIs(getattr(self.host, name), callback)
                self.assertEqual(getattr(self.host, name)('ignored'), 'fictional')

    def test_optional_absence_and_late_services_stay_live(self):
        raw = SimpleNamespace()
        host = messaging.BridgeHost(raw)
        for name in ('_peer_progress_clock', 'state_dir', 'requests'):
            with self.subTest(name=name):
                self.assertFalse(hasattr(host, name))
                self.assertIsNone(getattr(host, name, None))
                value = object()
                setattr(raw, name, value)
                self.assertIs(getattr(host, name), value)
                delattr(raw, name)
                self.assertFalse(hasattr(host, name))

    def test_complete_contract_has_exactly_fourteen_names(self):
        self.assertEqual(len(HOST_MEMBERS | HOST_CALLS), 14)
        self.assertNotIn('peers', HOST_MEMBERS)
        self.assertNotIn('peers', SERVICE_MEMBERS)
        self.assertNotIn('antigravity', HOST_MEMBERS)
        self.assertNotIn('antigravity', SERVICE_MEMBERS)
        self.assertNotIn('mods', HOST_MEMBERS)
        self.assertEqual(SERVICE_MEMBERS['requests'], {'rows', 'save', 'put', 'writer', 'mode', 'write_in'})
        self.assertEqual(SERVICE_MEMBERS['owner_pin'], {'prepare', 'check'})
        self.assertEqual(SERVICE_MEMBERS['attachments'], {'mount', 'bind', 'current', 'busy', 'event', 'poll'})
        self.assertEqual(HOST_CALLS, {'steered_turns'})
        self.assertEqual(SERVICE_MEMBERS['reservation'], {'reserved', 'payload', 'owner_slots', 'reserve', 'lookup', 'host_scope'})
        for name in ('_attachment_reserved', '_peer_payload', 'codex_available', 'codex_app_running'):
            self.assertFalse(hasattr(self.host, name))

    def codex_target(self):
        return dict(provider='codex', native_id='11111111-1111-4111-8111-111111111111',
                    project='fictional-project', identity={'fictional': True})

    def test_supplied_sibling_is_called_by_real_codex_preflight(self):
        self.store.available = self.store.codex_available = True
        self.store.worker_failed = False
        sibling = self.store.peers
        shared = peer_bridge.SharedBridge(self.host, peers=sibling, codex=self.store.codex)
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
        shared = peer_bridge.SharedBridge(self.host, codex=self.store.codex)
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
        rows = [('ordinary', {'action': 'steer', 'agent': 'fictional-first', 'expected_turn_id': 'first-turn', 'text': 'fictional first'}),
                ('protected', {'action': 'steer', 'agent': 'fictional-second', 'expected_turn_id': 'second-turn', 'text': 'fictional second'})]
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
                self.assertEqual(list(self.host.steered_turns()), [('fictional-first', 'first-turn'), ('fictional-second', 'second-turn')])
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
            self.host.steered_turns()

    def put_controls(self, *values):
        with self.store.lock, self.store.db:
            self.store.db.execute('DELETE FROM controls')
            self.store.db.executemany('INSERT INTO controls VALUES (?,?)',
                                     [(str(index), json.dumps(value)) for index, value in enumerate(values)])

    def peer_candidate(self, agent='fictional-agent', turn='bound-turn'):
        return dict(origin='peer', runtime='codex', agent=agent, state='quarantined', bound_turn=turn,
                    complete_offset=100, candidate_reply='Fictional answer.', created=0, quarantined_at=0)

    def test_malformed_json_is_decoded_eagerly_even_without_a_candidate(self):
        with self.store.lock, self.store.db:
            self.store.db.execute('INSERT INTO controls VALUES (?,?)', ('malformed', '{'))
        with self.store.lock:
            with self.assertRaises(json.JSONDecodeError):
                self.host.steered_turns()
            with self.assertRaises(json.JSONDecodeError):
                self.store.peers.reconcile([])

    def test_non_object_json_is_not_inspected_without_an_eligible_candidate(self):
        for control in (None, [], 3, 'Fictional scalar', True):
            with self.subTest(control=control):
                self.put_controls(control)
                with self.store.lock:
                    self.host.steered_turns()
                    self.store.peers.reconcile([])
                    self.store.peers.reconcile([dict(origin='owner', runtime='codex', state='quarantined')])

    def test_matching_steer_before_a_damaged_record_short_circuits(self):
        self.put_controls(dict(action='steer', agent='fictional-agent', expected_turn_id='bound-turn'), None)
        peer = self.peer_candidate()
        with self.store.lock:
            self.store.peers.reconcile([peer])
        self.assertEqual((peer['state'], peer['reply']), ('unknown', ''))
        self.assertIn('included other input', peer['error'])

    def test_damaged_record_before_matching_steer_raises_at_the_candidate(self):
        self.put_controls(None, dict(action='steer', agent='fictional-agent', expected_turn_id='bound-turn'))
        with self.store.lock:
            self.host.steered_turns()
            peer = self.peer_candidate()
            with self.assertRaises(AttributeError):
                self.store.peers.reconcile([peer])
        self.assertEqual(peer['state'], 'quarantined')
        self.assertEqual(peer['candidate_reply'], 'Fictional answer.')

    def test_missing_and_false_turn_ids_keep_the_existing_equality(self):
        for label, control, turn, remove_bound, expected in (
                ('both missing', dict(action='steer', agent='fictional-agent'), None, True, 'unknown'),
                ('both null', dict(action='steer', agent='fictional-agent', expected_turn_id=None), None, False, 'unknown'),
                ('both empty', dict(action='steer', agent='fictional-agent', expected_turn_id=''), '', False, 'unknown'),
                ('both false', dict(action='steer', agent='fictional-agent', expected_turn_id=False), False, False, 'unknown'),
                ('missing differs from empty', dict(action='steer', agent='fictional-agent'), '', False, 'answered')):
            with self.subTest(case=label):
                self.put_controls(control)
                peer = self.peer_candidate(turn=turn)
                if remove_bound:
                    peer.pop('bound_turn')
                with self.store.lock:
                    self.store.peers.reconcile([peer])
                self.assertEqual(peer['state'], expected)
                self.assertEqual(peer['reply'], 'Fictional answer.' if expected == 'answered' else '')

    def test_steer_on_the_bound_turn_withholds_the_real_candidate(self):
        self.put_controls(dict(action='steer', agent='fictional-agent', expected_turn_id='bound-turn'))
        peer = self.peer_candidate()
        with self.store.lock:
            self.store.peers.reconcile([peer])
        self.assertEqual((peer['state'], peer['reply']), ('unknown', ''))
        self.assertIn('included other input', peer['error'])

    def test_steer_on_another_turn_does_not_withhold_the_real_candidate(self):
        self.put_controls(dict(action='steer', agent='fictional-agent', expected_turn_id='other-turn'))
        peer = self.peer_candidate()
        with self.store.lock:
            self.store.peers.reconcile([peer])
        self.assertEqual((peer['state'], peer['reply']), ('answered', 'Fictional answer.'))

    def test_the_projection_yields_only_pairs_without_instruction_text(self):
        instruction = 'Fictional private steering instruction.'
        self.put_controls(dict(action='steer', agent='fictional-agent', expected_turn_id='bound-turn', text=instruction),
                          dict(action='stop', agent='fictional-agent', expected_turn_id='other-turn', text='Fictional stop text.'))
        with self.store.lock:
            projection = self.host.steered_turns()
            pairs = list(projection)
            self.assertEqual(pairs, [('fictional-agent', 'bound-turn')])
            self.assertEqual(list(projection), pairs)
        self.assertNotIn(instruction, json.dumps(pairs))
        self.assertTrue(all(isinstance(pair, tuple) and len(pair) == 2 for pair in pairs))

    def test_projection_has_no_instruction_text_through_slots_copy_pickle_or_repr(self):
        instructions = ('Fictional private steering instruction.', 'Fictional private stop instruction.')
        self.put_controls(dict(action='steer', agent='fictional-agent', expected_turn_id='bound-turn',
                               text=instructions[0], extra={'nested': instructions[0]}),
                          dict(action='stop', agent='fictional-agent', expected_turn_id='other-turn',
                               text=instructions[1], question=instructions[1]))
        with self.store.lock:
            projection = self.host.steered_turns()
        serialized = pickle.dumps(projection)
        representations = [('projection', projection), ('copy', copy.copy(projection)),
                           ('pickle round trip', pickle.loads(serialized))]

        def graph(value, seen):
            if id(value) in seen:
                return
            seen.add(id(value))
            if isinstance(value, (str, bytes, int, float, bool)) or value is None:
                yield value
            elif isinstance(value, dict):
                for key, item in value.items():
                    yield from graph(key, seen)
                    yield from graph(item, seen)
            elif isinstance(value, (list, tuple, set, frozenset)):
                for item in value:
                    yield from graph(item, seen)
            else:
                if hasattr(value, '__dict__'):
                    yield from graph(vars(value), seen)
                for cls in type(value).__mro__:
                    slots = vars(cls).get('__slots__', ())
                    for slot in (slots,) if isinstance(slots, str) else slots:
                        if slot.startswith('__') and not slot.endswith('__'):
                            slot = '_' + cls.__name__.lstrip('_') + slot
                        if hasattr(value, slot):
                            yield from graph(getattr(value, slot), seen)

        for label, value in representations:
            with self.subTest(route=label):
                reachable = repr(list(graph(value, set())))
                for instruction in instructions:
                    self.assertNotIn(instruction, reachable)
                    self.assertNotIn(instruction, repr(value))
                self.assertEqual(list(value), [('fictional-agent', 'bound-turn')])
        for instruction in instructions:
            self.assertNotIn(instruction.encode('utf-8'), serialized)

    def test_steer_for_another_chat_on_the_same_turn_does_not_withhold(self):
        self.put_controls(dict(action='steer', agent='fictional-other-chat', expected_turn_id='bound-turn'))
        peer = self.peer_candidate()
        with self.store.lock:
            self.store.peers.reconcile([peer])
        self.assertEqual((peer['state'], peer['reply']), ('answered', 'Fictional answer.'))

    def test_projection_reiterates_for_multiple_peer_candidates(self):
        self.put_controls(dict(action='steer', agent='fictional-first', expected_turn_id='bound-turn'),
                          dict(action='steer', agent='fictional-second', expected_turn_id='bound-turn'))
        second = self.peer_candidate(agent='fictional-second')
        first = self.peer_candidate(agent='fictional-first')
        with self.store.lock:
            self.store.peers.reconcile([second, first])
        self.assertEqual([(peer['state'], peer['reply']) for peer in (second, first)], [('unknown', ''), ('unknown', '')])

    def test_active_entry_keeps_the_same_statement_and_never_maintains(self):
        agent = 'c:11111111-1111-4111-8111-111111111111'
        calls = []
        self.store.db.set_trace_callback(lambda sql: calls.append((sql, self.store.lock._is_owned())))
        try:
            with self.store.lock, self.store.db, patch.object(self.store.mods, 'maintain', side_effect=AssertionError('unexpected maintenance')):
                self.assertIsNone(self.store.shared.mods.active_entry(agent))
                self.store.db.execute('INSERT INTO claude_mod_enrollments (id,token_hash,agent,project,generation,last_seen,active) VALUES (?,?,?,?,?,?,?)',
                                      ('entry', 'fictional-token-hash', agent, 'fictional-project', None, 0, 1))
                expected = self.store.mods.get('entry')
                self.assertEqual(self.store.shared.mods.active_entry(agent), expected)
                self.store.db.execute('UPDATE claude_mod_enrollments SET active=0 WHERE id=?', ('entry',))
                self.assertIsNone(self.store.shared.mods.active_entry(agent))
        finally:
            self.store.db.set_trace_callback(None)
        reads = [(sql, held) for sql, held in calls if sql.startswith('SELECT id FROM claude_mod_enrollments WHERE agent=')]
        self.assertEqual(len(reads), 3)
        self.assertTrue(all(held for _, held in reads))

    def test_bridge_admin_calls_keep_the_original_store_lock_transaction_and_live_patch(self):
        for name, expected in [('held_acceptance', 42), ('release_eligible', True)]:
            def callback(store, request_id):
                self.assertIs(store, self.host)
                self.assertIs(store.db, self.store.db)
                self.assertEqual(request_id, 'fictional-id')
                self.assertTrue(store.lock._is_owned())
                self.assertTrue(store.db.in_transaction)
                return expected
            with self.subTest(name=name), peer_bridge.transaction(self.store.db, self.store.lock):
                self.assertFalse(hasattr(self.host, name))
                with patch.object(peer_admin, name, side_effect=callback) as called:
                    self.assertEqual(getattr(self.store.shared, '_' + name)('fictional-id'), expected)
                    called.assert_called_once_with(self.host, 'fictional-id')
                with patch.object(peer_admin, name, return_value='replacement'):
                    self.assertEqual(getattr(self.store.shared, '_' + name)('fictional-id'), 'replacement')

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
