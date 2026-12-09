"""Fictional database fixtures: earlier readiness causes win over a missing lease."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch
import test_claude_peer_backend as fixtures
import claude_mod
import chat_directory
import peer_bridge
import server


class ReadinessRefusalTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ClaudePeerBackendTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.setup_global()
        self.target = self.f.target()

    def send(self):
        return self.f.store.shared.send(self.f.credential,self.target['agent_id'],
                                       self.target['identity_revision'],'Fictional request.',fixtures.uid())

    def test_earlier_causes_win_over_missing_lease_on_owner_peer_and_snapshot(self):
        store=self.f.store;mods=store.mods
        with store.lock:
            entry=mods.get(self.f.registration['enrollment_id'])
        for cause in ('owner_disconnected','receiving_off','receipt_only','older_plugin','room_mismatch','worker_failed','lease_absent'):
            with self.subTest(cause=cause), ExitStack() as stack:
                with store.lock,store.db:
                    store.db.execute('UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0,receipt_only=?,peer_protocol=? WHERE id=?',
                                     (int(cause=='receipt_only'),0 if cause=='older_plugin' else 1,entry['id']))
                    store.db.execute('UPDATE claude_mod_grants SET peer_receive=? WHERE id=?',(int(cause!='receiving_off'),entry['grant_id']))
                    mods._store_decision(self.f.aid,1,cause=='owner_disconnected',1 if cause=='owner_disconnected' else 0)
                stack.enter_context(patch.object(store,'worker_failed',cause=='worker_failed'))
                stack.enter_context(patch.object(mods,'room_veto',return_value=cause=='room_mismatch'))
                owner_ready,_,owner_reason=mods.capability(self.f.aid)
                peer_ready,_,peer_reason=mods.peer_capability(self.f.aid,None)
                self.assertFalse(owner_ready);self.assertFalse(peer_ready)
                expected_owner='lease_absent' if cause in ('receiving_off','older_plugin') else cause
                self.assertEqual(owner_reason,claude_mod.readiness_refusal(expected_owner))
                self.assertEqual(peer_reason,claude_mod.readiness_refusal(cause))
                facts=server.shared_directory_snapshot(store)[self.f.aid]
                self.assertEqual(facts['readiness_cause'],cause)
                with self.assertRaises(peer_bridge.PeerError) as refusal:self.send()
                expected_name=self.target['name'] if cause=='lease_absent' else None
                self.assertEqual(str(refusal.exception),claude_mod.readiness_refusal(cause,expected_name))
                self.assertEqual(store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0],0)

    def test_owner_route_does_not_require_peer_receiving_or_new_peer_protocol(self):
        store=self.f.store
        with store.lock,store.db:
            store.db.execute('UPDATE claude_mod_grants SET peer_receive=0')
            store.db.execute('UPDATE claude_mod_enrollments SET peer_protocol=0')
        self.assertTrue(store.mods.capability(self.f.aid)[0])
        self.assertFalse(store.mods.peer_capability(self.f.aid,None)[0])
        with self.assertRaises(peer_bridge.PeerError) as refusal:self.send()
        self.assertIn('agent receiving turned off',str(refusal.exception))

    def test_related_links_do_not_veto_top_level_chats_but_recorded_parents_still_do(self):
        baseline = dict(self.f.agents[self.f.aid])
        parent = 'c:' + fixtures.uid()
        cases = (
            ('related', dict(parent=parent, soft=True, how='related'), True),
            ('inferred', dict(parent=parent, soft=True, how='inferred'), True),
            ('recorded', dict(parent=parent, how='related'), False),
            ('explicitly recorded', dict(parent=parent, soft=False, how='related'), False),
            ('related sub-run', dict(parent=parent, soft=True, how='related', sub=True), False),
            ('inferred observed chat', dict(parent=parent, soft=True, how='inferred', observed=True), False),
            ('reported', dict(parent=parent, how='reported'), True),
            ('launched in desktop', dict(parent=parent, via='launched by it in Claude Desktop'), True),
            ('reported sub-run', dict(parent=parent, how='reported', sub=True), False),
        )
        for label, flags, expected in cases:
            with self.subTest(link=label):
                item = dict(baseline, **flags)
                server.AGENTS[self.f.aid] = item
                self.assertEqual(self.f.store.mods.room_veto(self.f.aid, self.f.project), not expected)
                for readiness in (self.f.store.mods.capability, self.f.store.mods.peer_capability):
                    ready, _, reason = readiness(self.f.aid, item)
                    self.assertEqual(ready, expected)
                    self.assertEqual(reason, '' if expected else claude_mod.readiness_refusal('room_mismatch'))
                snapshot = server.shared_directory_snapshot(self.f.store)[self.f.aid]
                self.assertEqual(snapshot['readiness_cause'], '' if expected else 'room_mismatch')

    def test_pending_pin_is_not_swallowed_and_persistent_pin_cause_is_preserved(self):
        with self.f.store.lock,self.f.store.db:
            self.f.store.db.execute('UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0')
        for message in (chat_directory.DISCOVERY_PENDING, 'The selected chat identity is ambiguous, so nothing was sent.'):
            with patch.object(self.f.directory,'resolve',side_effect=chat_directory.DirectoryError(409,message)):
                with self.assertRaises(peer_bridge.PeerError) as refused:self.send()
            self.assertEqual(str(refused.exception),message)
        self.assertEqual(self.f.store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0],0)

    def test_verified_project_mismatch_is_not_described_as_missing_lease(self):
        target=self.f.directory.resolve(self.target['agent_id'],self.target['identity_revision'])
        snapshot=server.shared_directory_snapshot(self.f.store)
        snapshot[self.f.aid].update(capability='unavailable',readiness_cause='lease_absent',project=self.f.project+'/other')
        with patch.object(self.f.directory,'_live',return_value=snapshot):
            with self.assertRaises(chat_directory.DirectoryError) as refused:
                self.f.directory.resolve(target['agent_id'],target['identity_revision'])
        self.assertIn('project does not match',str(refused.exception))
        self.assertNotIn('retry the same selection',str(refused.exception))

    def test_new_owner_disconnect_during_pin_read_wins_over_absent_lease(self):
        store = self.f.store
        with store.lock, store.db:
            store.db.execute('UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0')
        resolve = self.f.directory.resolve

        def disconnect_after_read(*args, **kwargs):
            target = resolve(*args, **kwargs)
            with store.lock, store.db:
                store.mods.decide(self.f.aid, True)
            return target

        with patch.object(self.f.directory, 'resolve', side_effect=disconnect_after_read):
            with self.assertRaisesRegex(peer_bridge.PeerError, 'was disconnected by its owner'):
                self.send()
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0], 0)

    def test_live_lease_arriving_during_pin_read_can_send(self):
        store = self.f.store
        with store.lock, store.db:
            store.db.execute('UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0')
        resolve = self.f.directory.resolve

        def reconnect_after_read(*args, **kwargs):
            target = resolve(*args, **kwargs)
            if kwargs.get('require_reachable') is False:
                status, response, _ = self.f.register_global(self.f.grant, peer_protocol=1)
                self.assertEqual(status, 200, response)
            return target

        with patch.object(self.f.directory, 'resolve', side_effect=reconnect_after_read):
            self.assertEqual(self.send()['state'], 'sending')


class SignedSendRefusalTests(unittest.TestCase):
    def test_unexpected_authenticated_send_failure_is_signed_indeterminate_not_refusal(self):
        import io,json,time
        from email.message import Message
        from types import SimpleNamespace
        from unittest.mock import Mock
        raw=json.dumps({'method':'send_message','params':{}}).encode()
        credential={'id':'fictional','secret':'a'*64};nonce='b'*64;port=45678
        for failure,status in ((RuntimeError('fictional lost outcome'),503),
                               (peer_bridge.PeerError(409,'Nothing was sent.'),409)):
            with self.subTest(status=status):
                headers=Message()
                for key,value in {'Host':'127.0.0.1:'+str(port),'Content-Length':str(len(raw)),
                    'X-Watch-Bridge':'fictional','X-Watch-Time':'1','X-Watch-Nonce':nonce,
                    'X-Watch-Run':'fictional-run','X-Watch-Signature':'fictional'}.items():headers[key]=value
                replies=[]
                handler=SimpleNamespace(connection=Mock(),path='/bridge/v2/rpc',headers=headers,
                    server=SimpleNamespace(server_address=('127.0.0.1',port)),rfile=io.BytesIO(raw),
                    bridge_challenge_at=time.monotonic(),bridge_challenge_credential='fictional',
                    send=lambda *args:replies.append(args))
                bridge=SimpleNamespace(run_id='fictional-run',authenticate=Mock(return_value=(credential,nonce)),
                                       rpc=Mock(side_effect=failure))
                peer_bridge.handle_shared_http(handler,bridge)
                code,body,_,extra=replies[0]
                self.assertEqual(code,status)
                self.assertEqual(dict(extra)['X-Watch-Signature'],peer_bridge.mac(credential['secret'],
                    'watch-bridge-response-v2',port,bridge.run_id,nonce,status,peer_bridge.digest(body)))
                if status==503:self.assertIn('could not be confirmed',json.loads(body)['error'])
                else:self.assertEqual(json.loads(body)['error'],'Nothing was sent.')


if __name__=='__main__':unittest.main()
