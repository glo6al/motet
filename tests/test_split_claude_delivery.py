"""Real split Claude peer claims, receipts and generation/body transactions.

The finite directory supplies prepared discovery facts only. SharedBridge.send,
preflight, authorization, attempt persistence, lifecycle, progress and receipts
are real. No provider, HTTP server, subprocess or background worker is started.
Payload deletion is an explicitly prepared retention state: mixed retention's
selection/order is qualified by 5b3, not by these receipt regressions.
"""
from contextlib import closing, contextmanager
import json
import inspect
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

import test_worker_wake_ordered_regions as worker
import test_peer_ordered_regions as peers
from duplum import claude_delivery, peer_bridge, peer_lifecycle, peer_progress
from duplum.owner_records import OwnerOperations
from duplum.host import RequestStorageError


def uid():
    return str(uuid.uuid4())


@contextmanager
def peer_fixture():
    with worker.worker_fixture(True, enrollment=True) as f:
        f.agent = next(iter(f.enrolled_agents))
        with f.h, f.d:
            entry = f.store.mods.active_entry(f.agent)
            initialized = peer_bridge.initialize_service(f.db,
                {'providers': ['claude'], 'history_days': 'all'})
            f.credential = peer_bridge.service_credential(f.db, initialized['credential_id'])
        transcript = f.root / (f.agent[2:] + '.jsonl')
        transcript.write_text(json.dumps(dict(type='custom-title', customTitle='Fictional plugin chat',
            sessionId=f.agent[2:], cwd=str(f.root))) + '\n', encoding='utf-8')
        identity = transcript.stat()
        f.target = dict(agent_id=f.agent, native_id=f.agent[2:], provider='claude',
            name='Fictional plugin chat', project=str(f.root),
            project_id=peer_bridge.digest(str(f.root).encode('utf-8')),
            project_label='Fictional project', identity_revision=peer_bridge.digest(f.agent.encode('utf-8')),
            capability='reachable', reason='', supported_transport='claude_mod',
            identity=dict(path=str(transcript), inode=identity.st_ino, device=identity.st_dev,
                          mod_enrollment=entry['id']))
        directory = peers.Directory(f.target)
        with patch.object(f.store.shared, 'directory', directory):
            yield f


def send(f, question='Report the fictional peer result.'):
    ident = uid()
    public = f.store.shared.send(f.credential, f.agent, f.target['identity_revision'],
                                question, ident, 'Fictional requester')
    found = f.db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                         (ident,)).fetchone()
    if found is None:
        raise AssertionError('The real shared send did not create its admission.')
    return SimpleNamespace(public=public, ident=found[0], client_id=ident)


def poll(f, *, accept=True):
    with f.h, f.d:
        entry = f.store.mods.active_entry(f.agent)
    data = dict(native_id=f.agent[2:], generation=f.registration['generation'],
                project=str(f.root), accept=accept)
    if entry['grant_id']:
        data['client_id'] = entry['client_id']
    return f.store.mods.poll_call(data, f.registration['token'], f.enrolled_agents)


def event(f, claim, kind, **extras):
    with f.h, f.d:
        entry = f.store.mods.active_entry(f.agent)
    data = dict(generation=f.registration['generation'], native_id=f.agent[2:],
                request_id=claim['request_id'], attempt_id=claim['attempt_id'], kind=kind)
    if entry['grant_id']:
        data['client_id'] = entry['client_id']
    data.update(extras)
    return f.store.mods.call('event', data, f.registration['token'], f.enrolled_agents)


def complete(f, claim, outcome='unusable', *, event_id=None):
    answer = 'WATCH_REPLY ' + claim['request_id'] + '\nA fictional retained answer.' if outcome == 'answered' else ''
    return event(f, claim, 'completed', turn_id='fictional-turn', outcome=outcome,
                 answer=answer, event_id=event_id or uid(), occurred_at=123456)


def committed(f, sql, parameters=()):
    filename = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
    with closing(sqlite3.connect(filename, timeout=.05)) as observer:
        return observer.execute(sql, parameters).fetchall()


def host_state(f):
    return tuple(f.store.db.iterdump()), f.store.db.total_changes, f.store.db.in_transaction


def row(f, ident):
    found = f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()
    return None if found is None else json.loads(found[0])


class SplitClaudeDeliveryTests(unittest.TestCase):
    def idle(self, f):
        self.assertFalse(f.store.db.in_transaction, 'A Claude D operation left H in a transaction.')
        self.assertFalse(f.db.in_transaction, 'The Claude D owner did not settle its writer.')

    def assert_claim(self, f, request, claim):
        self.assertIsNotNone(claim)
        self.assertEqual(claim['request_id'], request.ident)
        self.assertEqual(claim['origin'], 'peer')
        self.assertEqual(claim['lifecycle_protocol'], 2)
        saved = row(f, request.ident)
        self.assertTrue(saved['launched'])
        self.assertEqual(saved['mod_attempt_id'], claim['attempt_id'])
        self.assertEqual(saved['state'], 'queued')
        self.assertEqual(committed(f, 'SELECT launched FROM shared_bridge_requests WHERE transport_id=?',
                                   (request.ident,)), [(f.now,)])
        disk = committed(f, 'SELECT data FROM requests WHERE id=?', (request.ident,))
        self.assertEqual(json.loads(disk[0][0]), saved)
        lifecycle = peer_lifecycle.get(f.db, request.ident)
        self.assertEqual(lifecycle['execution'], 'submitted')
        self.assertEqual(lifecycle['evidence']['mod_attempt_id'], claim['attempt_id'])
        self.assertIsNotNone(peer_progress.load(f.db, request.ident))
        self.assertIsNone(f.store.db.execute('SELECT id FROM requests WHERE id=?', (request.ident,)).fetchone())
        self.idle(f)

    def test_real_shared_send_and_authorization_commit_one_peer_claim_entirely_on_delivery(self):
        with peer_fixture() as f:
            before = host_state(f)
            request = send(f)
            old_calls = []
            lifecycle, progress = peer_lifecycle.reconcile, peer_progress.ensure
            def reconcile(*args, **kwargs):
                if inspect.currentframe().f_back.f_code is claude_delivery.ClaudeMod.put.__code__:
                    old_calls.append('lifecycle')
                return lifecycle(*args, **kwargs)
            def ensure(*args, **kwargs):
                if inspect.currentframe().f_back.f_code is claude_delivery.ClaudeMod.put.__code__:
                    old_calls.append('progress')
                return progress(*args, **kwargs)
            with patch.object(peer_lifecycle, 'reconcile', reconcile), patch.object(peer_progress, 'ensure', ensure):
                claim = poll(f)['claim']
            self.assert_claim(f, request, claim)
            self.assertEqual(old_calls, [], 'Split put duplicated the participant lifecycle or progress.')
            self.assertIsNone(poll(f)['claim'])
            duplicate = f.store.shared.send(f.credential, f.agent, f.target['identity_revision'],
                'Report the fictional peer result.', request.client_id, 'Fictional requester')
            self.assertTrue(duplicate['duplicate'])
            self.assertEqual(f.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone(), (1,))
            self.assertEqual(row(f, request.ident)['mod_attempt_id'], claim['attempt_id'])
            self.assertEqual(host_state(f), before)
            self.idle(f)

    def test_claim_never_hands_out_a_non_saved_participant_result(self):
        with peer_fixture() as f:
            request = worker.plugin_request(f)
            entry = f.store._split_requests
            original = entry.write_in
            before = tuple(f.db.iterdump())
            calls = []
            def interrupted_answer(value, **kwargs):
                result = original(value, **kwargs)
                self.assertEqual(result, 'saved')
                calls.append(value['request_id'])
                # A fault at the participant's result seam. The claim must
                # refuse and roll back, even after real body/revision writes.
                return 'pruned'
            with patch.object(entry, 'write_in', side_effect=interrupted_answer):
                with self.assertRaises(RequestStorageError):
                    request.claim()
            self.assertEqual(calls, [request.ident])
            self.assertEqual(tuple(f.db.iterdump()), before)
            self.assertFalse(row(f, request.ident)['launched'])
            self.idle(f)
            self.assertEqual(request.claim()['request_id'], request.ident)
            self.assertIsNone(request.claim())

    def test_late_attempt_insert_fault_rolls_back_authorization_lifecycle_and_progress_then_same_id_claims_once(self):
        with peer_fixture() as f:
            request = send(f)
            before = host_state(f)
            initial_lifecycle = peer_lifecycle.get(f.db, request.ident)
            with f.h, f.d, f.db:
                f.db.execute("CREATE TRIGGER fictional_claim_abort AFTER INSERT ON requests "
                    "WHEN NEW.id='" + request.ident + "' BEGIN "
                    "SELECT RAISE(ABORT,'Fictional claim persistence fault'); END")
            try:
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'Fictional claim persistence fault'):
                    poll(f)
                self.idle(f)
                self.assertEqual(committed(f, 'SELECT launched FROM shared_bridge_requests WHERE transport_id=?',
                                           (request.ident,)), [(None,)])
                self.assertFalse(row(f, request.ident)['launched'])
                self.assertNotIn('mod_attempt_id', row(f, request.ident))
                self.assertEqual(peer_lifecycle.get(f.db, request.ident), initial_lifecycle)
                self.assertEqual(host_state(f), before)
            finally:
                with f.h, f.d, f.db:
                    f.db.execute('DROP TRIGGER fictional_claim_abort')
            claim = poll(f)['claim']
            self.assert_claim(f, request, claim)
            self.assertIsNone(poll(f)['claim'])

    def test_unusable_completion_can_gain_one_usable_answer_and_replay_without_another_claim(self):
        with peer_fixture() as f:
            request = send(f)
            claim = poll(f)['claim']
            before = host_state(f)
            event(f, claim, 'started', turn_id='fictional-turn')
            complete(f, claim, 'unusable')
            retained = peer_lifecycle.get(f.db, request.ident)
            self.assertEqual((retained['execution'], retained['capture']), ('completed', 'unusable'))
            self.assertEqual(row(f, request.ident)['state'], 'unknown')
            event_id = uid()
            first = complete(f, claim, 'answered', event_id=event_id)
            ledger = f.db.execute('SELECT * FROM shared_bridge_requests').fetchall()
            count = f.db.execute('SELECT COUNT(*) FROM peer_execution_events WHERE request_id=?',
                                 (request.ident,)).fetchone()[0]
            second = complete(f, claim, 'answered', event_id=event_id)
            self.assertEqual(second, first)
            saved = row(f, request.ident)
            self.assertEqual((saved['state'], saved['reply']), ('answered', 'A fictional retained answer.'))
            retained = peer_lifecycle.get(f.db, request.ident)
            self.assertEqual((retained['execution'], retained['capture']), ('completed', 'captured'))
            self.assertEqual(f.db.execute('SELECT * FROM shared_bridge_requests').fetchall(), ledger)
            self.assertEqual(f.db.execute('SELECT COUNT(*) FROM peer_execution_events WHERE request_id=?',
                                         (request.ident,)).fetchone()[0], count)
            self.assertIsNone(poll(f)['claim'])
            self.assertEqual(host_state(f), before)
            self.idle(f)

    def test_pruned_peer_body_never_returns_when_late_usable_completion_or_its_replay_is_acknowledged(self):
        for prior in ('running', 'unusable'):
            with self.subTest(prior=prior), peer_fixture() as f:
                request = send(f)
                claim = poll(f)['claim']
                event(f, claim, 'started', turn_id='fictional-turn')
                if prior == 'unusable':
                    complete(f, claim, 'unusable')
                # Retention selection remains 5b3. This is the exact real
                # deletion writer's retained-body-absent input to the receipt.
                with f.h, f.d, f.db:
                    self.assertEqual(OwnerOperations(f.db).delete_request(request.ident).rowcount, 1)
                before = host_state(f)
                ledger = f.db.execute('SELECT * FROM shared_bridge_requests').fetchall()
                event_id = uid()
                first = complete(f, claim, 'answered', event_id=event_id)
                second = complete(f, claim, 'answered', event_id=event_id)
                self.assertEqual(first, second)
                self.assertIsNone(row(f, request.ident))
                self.assertEqual(committed(f, 'SELECT data FROM requests WHERE id=?', (request.ident,)), [])
                retained = peer_lifecycle.get(f.db, request.ident)
                self.assertEqual((retained['execution'], retained['capture']), ('completed', 'unusable'))
                self.assertNotIn('A fictional retained answer.', json.dumps(retained))
                self.assertEqual(f.db.execute('SELECT * FROM shared_bridge_requests').fetchall(), ledger)
                self.assertIsNone(poll(f)['claim'])
                followup = send(f, 'A distinct fictional follow-up after completion.')
                self.assertNotEqual(poll(f)['claim']['request_id'], request.ident)
                self.assertTrue(row(f, followup.ident)['launched'])
                self.assertEqual(host_state(f), before)
                self.idle(f)

    def replace_with_manual(self, f):
        code = f.store.mods.pair(f.agent, f.enrolled_agents, 19001)
        value = f.store.mods.call('enroll', dict(code=code['pair_code'], native_id=f.agent[2:],
            project=str(f.root)), agents=f.enrolled_agents)
        f.registration = value
        return value

    def producer(self, f, name):
        if name == 'lease-expiry':
            with patch.object(claude_delivery.time, 'time', return_value=f.now + claude_delivery.LEASE + 1):
                return f.store.mods.setup_status(f.enrolled_agents)
        if name == 'disconnect':
            with f.h, f.d:
                entry = f.store.mods.active_entry(f.agent)
            data = dict(generation=f.registration['generation'], native_id=f.agent[2:])
            if entry['grant_id']:
                data['client_id'] = entry['client_id']
            return f.store.mods.call('disconnect', data, f.registration['token'], f.enrolled_agents)
        if name == 'replacement':
            return self.replace_with_manual(f)
        if name == 'register-reconnect':
            value = f.store.mods.call('register', dict(native_id=f.agent[2:], project=str(f.root),
                client_id=f.claude_client, connection_seq=2, peer_protocol=1, lifecycle_protocol=2),
                f.claude_grant['grant'], f.enrolled_agents)
            f.registration = value
            return value
        if name == 'reconnect':
            value = f.store.mods.call('connect', dict(native_id=f.agent[2:], project=str(f.root)),
                f.registration['token'], f.enrolled_agents)
            f.registration = dict(value, token=f.registration['token'])
            return value
        raise AssertionError('Unknown generation producer: ' + name)

    def test_generation_producers_commit_uncertainty_with_their_enrollment_change(self):
        for name in ('lease-expiry', 'disconnect', 'replacement', 'reconnect', 'register-reconnect'):
            with self.subTest(producer=name), peer_fixture() as f:
                if name == 'reconnect':
                    self.replace_with_manual(f)
                request = worker.plugin_request(f)
                claim = poll(f)['claim']
                self.assertEqual(claim['request_id'], request.ident)
                with f.h, f.d:
                    old = f.store.mods.active_entry(f.agent)
                before = host_state(f)
                self.producer(f, name)
                self.assertEqual(row(f, request.ident)['state'], 'unknown')
                self.assertEqual(row(f, request.ident)['mod_attempt_id'], claim['attempt_id'])
                old_disk = committed(f, 'SELECT generation,active FROM claude_mod_enrollments WHERE id=?', (old['id'],))[0]
                if name == 'replacement':
                    self.assertEqual(old_disk[1], 0)
                    self.assertNotEqual(f.store.mods.active_entry(f.agent)['id'], old['id'])
                elif name in ('reconnect', 'register-reconnect'):
                    self.assertNotEqual(old_disk[0], old['generation'])
                else:
                    self.assertIsNone(old_disk[0])
                self.assertEqual(host_state(f), before)
                self.idle(f)

    def test_generation_change_fault_undoes_the_uncertain_body_for_every_producer(self):
        for name in ('lease-expiry', 'disconnect', 'replacement', 'reconnect', 'register-reconnect'):
            with self.subTest(producer=name), peer_fixture() as f:
                if name == 'reconnect':
                    self.replace_with_manual(f)
                request = worker.plugin_request(f)
                claim = poll(f)['claim']
                self.assertEqual(claim['request_id'], request.ident)
                old = f.store.mods.active_entry(f.agent)
                original_row = row(f, request.ident)
                before = host_state(f)
                with f.h, f.d, f.db:
                    f.db.execute("CREATE TRIGGER fictional_generation_abort BEFORE UPDATE ON claude_mod_enrollments "
                        "WHEN OLD.id='" + old['id'] + "' AND (NEW.generation IS NOT OLD.generation "
                        "OR NEW.active IS NOT OLD.active) BEGIN "
                        "SELECT RAISE(ABORT,'Fictional generation persistence fault'); END")
                try:
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'Fictional generation persistence fault'):
                        self.producer(f, name)
                    self.assertEqual(row(f, request.ident), original_row)
                    self.assertEqual(committed(f, 'SELECT generation,active FROM claude_mod_enrollments WHERE id=?',
                                               (old['id'],)), [(old['generation'], old['active'])])
                    self.assertEqual(host_state(f), before)
                    self.idle(f)
                finally:
                    with f.h, f.d, f.db:
                        f.db.execute('DROP TRIGGER fictional_generation_abort')


if __name__ == '__main__':
    unittest.main()
