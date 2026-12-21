"""Owner policy stays private while the existing fake transports keep their contracts."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sys
import sqlite3
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import peer_bridge
from duplum import owner_admission
import test_attachments_owner_guards as guarded_fixture
import test_antigravity_messages as antigravity_fixture
import test_claude_peer_backend as claude_fixture
import test_officer_messaging as codex_fixture
import test_peer_bridge as peer_fixture
import test_peer_inbox as inbox_fixture
import test_shared_bridge as shared_fixture


def uid():
    return str(uuid.uuid4())


@contextmanager
def fixture(case):
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(getattr(case, '__unittest_skip_why__', ''))
    instance = case(methodName='runTest')
    instance.setUp()
    try:
        yield instance
    finally:
        try:
            instance.tearDown()
        finally:
            instance.doCleanups()


def expected_envelope(identity, text):
    # Frozen owner wording, independent of the serializer under test.
    return ('WATCH_REQUEST ' + identity + "\nThe owner asks through Motet, in the owner's own words:\n" + text +
            '\nReply in your final answer with WATCH_REPLY ' + identity + ' on its own line, followed by your answer. '
            "This message relays the owner's request. Preserve its scope and authorization: "
            'an explicit work instruction authorizes that work under your existing permissions; '
            'a status question asks only for information. Do not infer additional tasks or permissions. '
            'For a progress question, inspect your own current state.')


def expected_public(identity, agent, name, question, created, *, state='sending', reply=''):
    return dict(request_id=identity, agent=agent, name=name, question=question,
                state=state, reply=reply, error='', created=created, author='owner')


class OwnerAdmissionRouteTests(unittest.TestCase):
    def test_pruning_finishes_before_either_reservation_opens(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded), fixture(guarded_fixture.MessagingGuardTests) as f:
                if guarded:
                    f.installed()
                calls = []
                prune, slots = f.store._prune, messaging._Reservation.owner_slots
                def pruned(*args, **kwargs):
                    result = prune(*args, **kwargs)
                    calls.append('pruned')
                    return result
                @contextmanager
                def reserved(reservation, now):
                    self.assertEqual(calls, ['pruned'])
                    calls.append('reserved')
                    with slots(reservation, now) as proof:
                        yield proof
                with patch.object(f.store, '_prune', side_effect=pruned), patch.object(messaging._Reservation, 'owner_slots', reserved):
                    f.new_message()
                self.assertEqual(calls, ['pruned', 'reserved'])

    def test_history_runs_once_after_commit_and_hook_release_and_never_on_refusal(self):
        from test_attachments_owner_transport import FaultConnection
        for guarded in (False, True):
            for outcome in ('commit', 'refusal', 'commit_failure'):
                connect = sqlite3.connect
                def connection(*args, **kwargs):
                    kwargs.setdefault('factory', FaultConnection)
                    return connect(*args, **kwargs)
                with self.subTest(guarded=guarded, outcome=outcome), patch.object(sqlite3, 'connect', side_effect=connection), fixture(guarded_fixture.MessagingGuardTests) as f:
                    if guarded:
                        f.installed()
                    identity = uid()
                    observed, invocations, open_hook = [], [], [False]
                    def observer(row, kind):
                        invocations.append(row['request_id'])
                        with closing(sqlite3.connect(f.path)) as other:
                            durable = other.execute('SELECT count(*) FROM requests WHERE id=?', (identity,)).fetchone()[0]
                        observed.append((row['request_id'], kind, f.store.db.in_transaction, open_hook[0], durable))
                    f.store.history_observer = observer
                    @contextmanager
                    def hook():
                        open_hook[0] = True
                        try:
                            if outcome == 'refusal':
                                raise messaging.MessageNotSubmitted(409, 'Fictional admission refusal.')
                            if outcome == 'commit_failure':
                                f.store.db.commit_fault = 'before'
                            yield
                        finally:
                            open_hook[0] = False
                    try:
                        if outcome == 'commit':
                            f.store.submit(f.agent, 'A fictional instruction.', identity, f.agents, admission=hook)
                            self.assertEqual(observed, [(identity, 'message', False, False, 1)])
                            self.assertEqual(invocations, [identity])
                            f.store.submit(f.agent, 'A fictional instruction.', identity, f.agents, admission=hook)
                            self.assertEqual(len(observed), 1)
                            self.assertEqual(invocations, [identity])
                        else:
                            with self.assertRaises((messaging.MessageNotSubmitted, sqlite3.OperationalError)):
                                f.store.submit(f.agent, 'A fictional instruction.', identity, f.agents, admission=hook)
                            self.assertEqual(observed, [])
                            self.assertEqual(invocations, [])
                    finally:
                        f.store.db.commit_fault = ''

    def test_plain_slots_then_queue_preparation_then_hook_remain_in_that_order(self):
        with fixture(guarded_fixture.MessagingGuardTests) as f:
            def hook():
                self.fail('Queue preparation must precede the owner hook')
            with patch.object(f.store, '_queue_row', side_effect=messaging.MessagingError(409, 'Fictional queue preparation refusal.')) as prepare:
                with patch.object(messaging, 'MAX_PENDING', 0):
                    with self.assertRaises(messaging.MessagingError) as caught:
                        f.store.submit(f.agent, 'A fictional instruction.', uid(), f.agents, admission=hook)
                self.assertEqual(caught.exception.status, 429)
                prepare.assert_not_called()
                with self.assertRaises(messaging.MessagingError) as caught:
                    f.store.submit(f.agent, 'A fictional instruction.', uid(), f.agents, admission=hook)
                self.assertEqual((caught.exception.status, str(caught.exception)), (409, 'Fictional queue preparation refusal.'))
            self.assertEqual(f.store._rows(), [])

    def test_plain_storage_errors_from_an_owner_hook_keep_their_existing_type(self):
        for kind in (guarded_fixture.guards.OwnerGuardError, guarded_fixture.guards.OwnerCapacityUnavailable):
            with self.subTest(kind=kind.__name__), fixture(guarded_fixture.MessagingGuardTests) as f:
                error = kind('Fictional owner hook refusal.')
                def refuse():
                    raise error
                with self.assertRaises(kind) as caught:
                    f.store.submit(f.agent, 'A fictional instruction.', uid(), f.agents, admission=refuse)
                self.assertIs(caught.exception, error)
                self.assertEqual(f.store._rows(), [])

    def test_shared_rpc_owner_looking_methods_and_fields_cannot_write_owner_rows(self):
        with fixture(shared_fixture.SharedTests) as f:
            args = dict(agent_id=f.a['agent_id'], identity_revision=f.a['identity_revision'],
                        text='A fictional agent request.', request_id=uid())
            requests = [dict(method=method, params={}) for method in ('owner_action', 'submit', 'owner_admission')]
            requests.extend(dict(method='send_message', params=dict(args, **{key: 'owner'}))
                            for key in ('origin', 'author', 'sender_class'))
            with patch.object(owner_admission, 'admit', side_effect=AssertionError('An agent cannot enter owner admission')):
                for request in requests:
                    with self.subTest(request=request), self.assertRaises(peer_bridge.PeerError):
                        f.bridge.rpc(f.credential['credential_id'], request)
            self.assertEqual(f.store.db.execute('SELECT * FROM requests').fetchall(), [])

    def test_legacy_peer_rpc_with_shared_mode_off_cannot_write_owner_rows(self):
        with fixture(peer_fixture.PeerTests) as f:
            self.assertFalse(peer_bridge.shared_enabled(f.store.db))
            args = dict(peer_id=f.b['id'], text='A fictional agent request.', request_id=uid())
            requests = [dict(method=method, params={}) for method in ('owner_action', 'submit', 'owner_admission')]
            requests.extend(dict(method='send_message', params=dict(args, **{key: 'owner'}))
                            for key in ('origin', 'author', 'sender_class'))
            with patch.object(owner_admission, 'admit', side_effect=AssertionError('An agent cannot enter owner admission')):
                for request in requests:
                    with self.subTest(request=request), self.assertRaises(peer_bridge.PeerError):
                        f.bridge.rpc(f.a['id'], request)
            self.assertEqual(f.store.db.execute('SELECT * FROM requests').fetchall(), [])

    @unittest.skipUnless(os.name == 'posix', 'Existing private inbox fixture is POSIX')
    def test_inbox_dispatch_owner_looking_fields_stay_in_the_agent_inbox(self):
        with fixture(inbox_fixture.InboxTests) as f:
            args = f.send_args(text='A fictional agent request.')
            with patch.object(owner_admission, 'admit', side_effect=AssertionError('An inbox cannot enter owner admission')):
                for key in ('origin', 'author', 'sender_class'):
                    with self.subTest(field=key):
                        status, _ = f.rpc('send_inbox_message', dict(args, **{key: 'owner'}))
                        self.assertEqual(status, 400)
                status, _ = f.rpc('send_inbox_message', dict(args, declared_sender='owner'))
                self.assertEqual(status, 200)
            self.assertEqual(f.store.db.execute('SELECT * FROM requests').fetchall(), [])
            self.assertEqual(f.store.db.execute('SELECT count(*) FROM peer_inbox_requests').fetchone(), (1,))

    def test_owner_send_is_absent_from_agent_list_and_read_methods(self):
        with fixture(shared_fixture.SharedTests) as f:
            identity = uid()
            agent = f.a['agent_id']
            result = f.store.owner_action('queue', agent, 'A fictional private owner instruction.', identity,
                                         {agent: dict(runtime='Codex', name='Orchard')}, author='owner')
            self.assertEqual(result['request_id'], identity)
            self.assertEqual(f.bridge.rpc(f.credential['credential_id'], dict(method='list_requests', params={})),
                             {'requests': [], 'next_cursor': None})
            with self.assertRaises(peer_bridge.PeerError) as caught:
                f.bridge.rpc(f.credential['credential_id'], dict(method='get_reply', params={'request_id': identity}))
            self.assertEqual(caught.exception.status, 404)
            self.assertIsNone(f.store.db.execute('SELECT 1 FROM shared_bridge_requests WHERE client_id=?', (identity,)).fetchone())

    @unittest.skipIf(os.name == 'nt', 'Existing Codex transcript fixture uses POSIX identity checks')
    def test_codex_owner_row_envelope_public_result_and_capture_keep_the_base_contract(self):
        with fixture(codex_fixture.MessagingTests) as f:
            f.store.cli = str(Path(f.temp.name) / 'fictional-codex')
            f.question = 'Report on the fictional orchard.'
            created = 1900000000.125
            with patch.object(messaging.time, 'time', return_value=created):
                result = f.store.owner_action('queue', f.agent, f.question, f.rid, f.agents, author='owner')
            expected = expected_public(f.rid, f.agent, 'Aster', f.question, created)
            self.assertEqual(result, expected)
            info = os.stat(f.path)
            envelope = expected_envelope(f.rid, f.question)
            self.assertEqual(f.store._rows()[0], dict(expected, launched=False, runtime='codex', path=os.path.realpath(f.path),
                inode=info.st_ino, device=info.st_dev, cursor=info.st_size, current_turn='', bound_turn='', final='', envelope=envelope))
            launch = f.tick()
            self.assertEqual(launch.call_args.args[0], [f.store.cli, 'queue', '--thread', f.ident, '--message', envelope])
            f.user(text=envelope)
            f.answer(text='WATCH_REPLY ' + f.rid + '\nThe fictional orchard passed.')
            f.tick()
            self.assertEqual(f.row(), expected_public(f.rid, f.agent, 'Aster', f.question, created,
                state='answered', reply='The fictional orchard passed.'))

    def test_claude_plugin_owner_row_envelope_public_result_and_capture_keep_the_base_contract(self):
        with fixture(claude_fixture.ClaudePeerBackendTests) as f:
            f.setup_global()
            question = 'Report on the fictional orchard.'
            payload, result = f.request(question)
            raw = next(row for row in f.store._rows() if row['request_id'] == payload['request_id'])
            envelope = expected_envelope(payload['request_id'], question)
            expected = expected_public(payload['request_id'], f.aid, 'Fictional', question, raw['created'])
            self.assertEqual(result, expected)
            self.assertEqual(raw, dict(expected, launched=False, runtime='claude', transport='claude_mod',
                mod_enrollment=f.registration['enrollment_id'], mod_project=f.project, envelope=envelope))
            status, polled = f.global_poll(f.body['client_id'])
            self.assertEqual(status, 200)
            claim = polled['claim']
            self.assertEqual((claim['request_id'], claim['envelope']), (payload['request_id'], envelope))
            self.assertEqual(f.event(claim, answer='WATCH_REPLY ' + payload['request_id'] + '\nThe fictional orchard passed.')[0], 200)
            self.assertEqual(f.store.snapshot()['requests'][0], expected_public(payload['request_id'], f.aid,
                'Fictional', question, raw['created'], state='answered', reply='The fictional orchard passed.'))

    def test_antigravity_owner_row_envelope_public_result_and_capture_keep_the_base_contract(self):
        with fixture(antigravity_fixture.AntigravityMessagesTests) as f:
            question = 'Report on the fictional orchard.'
            identity = f.queue(question)
            raw = f.row(identity)
            envelope = expected_envelope(identity, question)
            expected = expected_public(identity, f.target['agent_id'], f.target['name'], question, f.now)
            self.assertEqual(f.store._public_request(raw), expected)
            self.assertEqual(raw, dict(expected, launched=False, runtime='antigravity', transport='antigravity_messages',
                path=f.target['identity']['path'], device=f.target['identity']['device'], inode=f.target['identity']['inode'],
                ag_identity=f.target['identity'], directory_revision=f.target['identity_revision'],
                target_project=f.target['project'], envelope=envelope))
            claim = f.claim(identity)
            self.assertEqual(claim['envelope'], envelope)
            f.bound(claim)
            f.answer(identity, 'The fictional orchard passed.')
            f.service.tick()
            self.assertEqual(f.store._public_request(f.row(identity)), expected_public(identity, f.target['agent_id'],
                f.target['name'], question, f.now, state='answered', reply='The fictional orchard passed.'))

    @unittest.skipIf(os.name == 'nt', 'Existing Codex transcript fixture uses POSIX identity checks')
    def test_codex_owner_and_agent_queue_order_matches_the_base_in_both_orders(self):
        for owner_first in (True, False):
            with self.subTest(owner_first=owner_first), fixture(shared_fixture.SharedTests) as f:
                f.store.cli = str(Path(f.root) / 'fictional-codex')
                owner = uid()
                owner_agent = f.a['agent_id']
                def send_owner():
                    return f.store.owner_action('queue', owner_agent, 'A fictional owner instruction.', owner,
                        {owner_agent: dict(runtime='Codex', name='Orchard')}, author='owner')
                def send_peer():
                    return f.send(target=f.a, text='A fictional peer instruction.')
                with patch.object(messaging.time, 'time', return_value=1900000000):
                    first = send_owner() if owner_first else send_peer()
                with patch.object(messaging.time, 'time', return_value=1900000001):
                    second = send_peer() if owner_first else send_owner()
                rows = f.store._rows()
                ordered = sorted(rows, key=lambda row: row['created'])
                self.assertEqual([row.get('origin') == 'peer' for row in ordered], [not owner_first, owner_first])
                proc = Mock()
                proc.wait.return_value = 0
                with patch.object(messaging.subprocess, 'Popen', return_value=proc) as launch:
                    f.store.tick()
                self.assertEqual([call.args[0][-1] for call in launch.call_args_list],
                                 [row['envelope'] for row in ordered])
                self.assertEqual(len(launch.call_args_list), 2)

    def test_claude_owner_and_agent_claim_order_matches_the_base_in_both_orders(self):
        for owner_first in (True, False):
            with self.subTest(owner_first=owner_first), fixture(claude_fixture.ClaudePeerBackendTests) as f:
                f.setup_global()
                if owner_first:
                    owner, _ = f.request('A fictional owner instruction.')
                    peer = f.send('A fictional peer instruction.')
                else:
                    peer = f.send('A fictional peer instruction.')
                    owner, _ = f.request('A fictional owner instruction.')
                peer_row = f.peer_row(peer['request_id'])
                expected = [owner['request_id'], peer_row['request_id']] if owner_first else [peer_row['request_id'], owner['request_id']]
                claimed = []
                for identity in expected:
                    status, polled = f.global_poll(f.body['client_id'])
                    self.assertEqual(status, 200)
                    claim = polled['claim']
                    self.assertIsNotNone(claim)
                    claimed.append(claim['request_id'])
                    self.assertEqual(claim['request_id'], identity)
                    self.assertEqual(f.event(claim)[0], 200)
                self.assertEqual(claimed, expected)


if __name__ == '__main__':
    unittest.main()
