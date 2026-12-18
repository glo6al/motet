#!/usr/bin/env python3
"""Real owner HTTP and durable gateway tests; fake model/bridge, no native sends."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from attachments_owner_runtime import OwnerAttachmentRuntime, bind_owner_runtime
from attachments_owner_transport import LedgerError
import officer_messaging as messaging
import server


@unittest.skipIf(os.name == 'nt', 'Codex relays need Codex messaging, which needs the Mac app')
class OwnerActionsTests(unittest.TestCase):
    def setUp(self):
        # Codex live controls exist only with the Mac app; these tests mock its bridge, so they run as a Mac.
        mac = patch.object(sys, 'platform', 'darwin')
        mac.start()
        self.addCleanup(mac.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        legacy_host = patch.multiple(server, HOME=str(self.base), CLAUDE_MANAGED=None,
                                     CLAUDE_MANAGED_ENABLED=False, CLAUDE_MANAGED_FAILED=False,
                                     HISTORY=None, ENGINE_CHOICE=None, OFFICER_USAGE=None)
        legacy_host.start()
        self.addCleanup(legacy_host.stop)
        self.sessions = self.base / 'sessions'; self.sessions.mkdir()
        self.aid = 'x:' + str(uuid.uuid4()); self.cid = 'c:' + str(uuid.uuid4())
        self.turn = str(uuid.uuid4())
        path = self.sessions / ('rollout-' + self.aid[2:] + '.jsonl')
        records = [{'type':'session_meta','payload':{'id':self.aid[2:],'cwd':self.tmp.name}},
                   {'type':'event_msg','payload':{'type':'task_started','turn_id':self.turn}}]
        path.write_text(''.join(json.dumps(r)+'\n' for r in records))
        self.store = messaging.MessagingStore(str(self.base/'state'), str(self.sessions))
        self.store.available = True
        self.previous = server.MESSAGING, server.KEY, server.PORT, dict(server.AGENTS), list(server.OFFICER_ASKS)
        self.officer_key = server.OFFICER_KEY
        self.scripted, self.model_steps = {}, {}
        self.ask_defaults = server.officer_ask.__defaults__
        server.officer_ask.__defaults__ = (self.model,) + self.ask_defaults[1:]
        server.OFFICER_KEY = 'fixture-enabled'
        server.MESSAGING, server.KEY = self.store, 'fixture-owner-key'
        server.AGENTS.clear(); server.AGENTS.update({self.aid:{'runtime':'Codex','name':'Atlas'}, self.cid:{'runtime':'Claude','name':'Mira'}})
        server.OFFICER_ASKS.clear()
        self.httpd = server.Server(('127.0.0.1',0),server.H)
        server.PORT = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever,daemon=True); self.thread.start()

    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close(); self.thread.join()
        server.OFFICER_KEY = self.officer_key
        server.officer_ask.__defaults__ = self.ask_defaults
        server.MESSAGING, server.KEY, server.PORT = self.previous[:3]
        server.AGENTS.clear(); server.AGENTS.update(self.previous[3]); server.OFFICER_ASKS[:] = self.previous[4]
        self.store.close(); self.tmp.cleanup()

    def request(self, method, path, body=None, **headers):
        if path == '/ask' and body is not None:
            self.model_steps[body['turns'][-1]['content']] = 0
        h = {'X-Live-Room-Key':server.KEY}; h.update(headers)
        c = http.client.HTTPConnection('127.0.0.1',server.PORT,timeout=3)
        c.request(method,path,body=json.dumps(body) if body is not None else None,headers=h)
        response = c.getresponse(); raw = response.read(); status = response.status; cache = response.getheader('Cache-Control'); c.close()
        try: data = json.loads(raw)
        except ValueError: data = raw.decode()
        return status,data,cache

    def payload(self, agent=None):
        return dict(agent=agent or self.aid,question='Report progress',request_id=str(uuid.uuid4()))

    def freeze(self, decision):
        rid = str(uuid.uuid4()); text = 'Explicit owner fixture request ' + rid
        if decision['kind'] == 'relay':
            tool, arguments = 'relay_question', dict(agent=decision['agent'], question=decision['question'])
        else:
            tool = 'steer_agent' if decision['action'] == 'steer' else 'interrupt_agent'
            arguments = dict(agent=decision['agent'])
            if tool == 'steer_agent':
                arguments['instruction'] = decision['instruction']
        self.scripted[text] = dict(type='tool_use', id='fixture-' + rid, name=tool, input=arguments)
        return {'turns':[{'role':'user','content':text}], 'request_id':rid}

    def model(self, body, **kwargs):
        text = next((item['content'] for item in body['messages']
                     if item['role'] == 'user' and isinstance(item['content'], str)
                     and item['content'] in self.scripted), None)
        self.assertIsNotNone(text, 'Every full-loop request needs an explicit fictional tool script')
        step = self.model_steps.get(text, 0); self.model_steps[text] = step + 1
        self.assertLess(step, 2, 'No extra model step may contact a real provider')
        return (dict(stop_reason='tool_use', content=[self.scripted[text]]) if step == 0 else
                dict(stop_reason='end_turn', content=[dict(type='text', text='The owner action and status are shown.')])), ''

    def test_capability_auth_bounds_schema_and_no_native_reads(self):
        path = '/agent-capabilities?agent='+self.aid
        for headers in ({'X-Live-Room-Key':'wrong'},{'Origin':'https://evil.invalid'},{'Host':'evil.invalid'}):
            self.assertEqual(self.request('GET',path,**headers)[0],403)
        for query in ('','agent=bad','agent='+self.aid+'&agent='+self.aid,'agent='+self.aid+'&available=true','agent=%zz','agent='+'x'*300):
            self.assertEqual(self.request('GET','/agent-capabilities?'+query)[0],400)
        with patch('codex_desktop_control.execute',side_effect=AssertionError('native control')), patch.object(messaging.claude_channel,'discover',side_effect=AssertionError('discovery')):
            status,out,cache = self.request('GET',path)
            self.assertEqual((status,cache),(200,'no-store'))
            self.assertEqual(set(out),{'agent','actions'})
            self.assertTrue(out['actions']['queue']['available'])
            self.assertEqual([out['actions'][a]['mode'] for a in ('queue','steer','interrupt','promote_queued')],['queue','new_instruction','interrupt','queued_promotion'])
            self.assertFalse(out['actions']['promote_queued']['available'])
            self.assertFalse(self.request('GET','/agent-capabilities?agent='+self.cid)[1]['actions']['queue']['available'])
        self.assertEqual(self.store._rows(),[])

    def test_direct_auth_forged_capabilities_and_wrong_target(self):
        p = self.payload()
        for headers in ({'X-Live-Room-Key':'wrong'},{'Origin':'https://evil.invalid'},{'Host':'evil.invalid'}):
            self.assertEqual(self.request('POST','/agent-message',p,**headers)[0],403)
        self.assertEqual(self.request('POST','/agent-message',dict(p,capabilities={'queue':True}))[0],400)
        self.assertEqual(self.request('POST','/agent-message',dict(p,agent='x:'+str(uuid.uuid4())))[0],404)
        self.assertEqual(self.store._rows(),[])

    def test_direct_capacity_refusal_is_distinct_from_a_lost_commit_response(self):
        with patch.object(OwnerAttachmentRuntime, 'start'):
            runtime = bind_owner_runtime(self.store, allow_install=True)
        payload = self.payload()
        with patch.object(runtime.ledger.directory, 'rebuild_step', side_effect=LedgerError('Fictional unreadable directory.')) as rebuild:
            status, body, _ = self.request('POST', '/agent-message', payload)
        rebuild.assert_called_once()
        self.assertEqual(status, 503)
        self.assertEqual(body['delivery'], 'not_submitted')
        self.assertEqual(body['error'], 'Motet could not check the message queue for Atlas, so nothing was sent.')
        self.assertEqual(self.store._rows(), [])

        runtime.checkpoint()
        with patch.object(self.store, '_history_outcome', side_effect=OSError('Fictional lost commit response.')):
            status, body, _ = self.request('POST', '/agent-message', payload)
        self.assertEqual(status, 503)
        self.assertNotIn('not_submitted', body)
        self.assertEqual([row['request_id'] for row in self.store._rows()], [payload['request_id']])
        status, body, _ = self.request('POST', '/agent-message', payload)
        self.assertEqual(status, 200)
        self.assertEqual(body['request_id'], payload['request_id'])
        self.assertEqual(len(self.store._rows()), 1)

    def test_direct_and_officer_claude_fail_before_discover_or_request_write(self):
        body = self.freeze({'kind':'relay','agent':self.cid,'question':'Report progress'})
        with patch.object(messaging.claude_channel,'discover',side_effect=AssertionError('discovery')), patch.object(self.store,'_save',side_effect=AssertionError('request write')):
            status,out,_ = self.request('POST','/agent-message',self.payload(self.cid))
            self.assertEqual(status, 503)
            self.assertEqual(out['error'], 'Claude needs to be set up once in Motet, so nothing was sent.')
            self.assertEqual(out['delivery'], 'not_submitted')
            status,out,_ = self.request('POST','/ask',body)
            self.assertEqual(status, 200)
            self.assertEqual(out['error'], 'Claude needs to be set up once in Motet, so nothing was sent.')
            self.assertEqual(out['delivery'], 'not_submitted')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM controls').fetchone()[0], 0)
        self.assertEqual(self.store._rows(),[])

    def test_actual_interpreter_claude_gate_and_no_control_fallback(self):
        steps = []
        def model(*args,**kwargs):
            steps.append(True)
            return (dict(stop_reason='tool_use', content=[dict(type='tool_use', id='fictional-claude-gate',
                name='relay_question', input=dict(agent='Mira', question='Report progress'))]) if len(steps) == 1 else
                dict(stop_reason='end_turn', content=[dict(type='text', text='The connection needs setup.')])), ''
        old = server.officer_ask.__defaults__
        server.officer_ask.__defaults__ = (model,)+old[1:]
        try:
            out = self.request('POST','/ask',{'turns':[{'role':'user','content':'Ask Mira for progress'}],'request_id':str(uuid.uuid4())})[1]
            self.assertEqual(out['error'], 'Claude needs to be set up once in Motet, so nothing was sent.')
        finally: server.officer_ask.__defaults__ = old
        self.assertEqual(self.store._rows(),[])

    def test_claude_availability_has_no_submission_outcome(self):
        path = '/agent-capabilities?agent=' + self.cid
        setup = self.request('GET', path)[1]
        self.assertEqual(setup['actions']['queue']['reason'],
                         'Set up Claude once in Motet to connect eligible local chats.')
        with self.store.lock, self.store.db:
            self.store.db.execute('INSERT INTO claude_mod_grants (id,token_hash,created,active) VALUES (?,?,?,1)',
                                  (str(uuid.uuid4()), 'a' * 64, 1))
        authorized = self.request('GET', path)[1]
        self.assertTrue(authorized['claude_setup']['authorized'])
        self.assertEqual(authorized['actions']['queue']['reason'],
                         "Motet couldn't verify the selected chat's connection.")
        status, refusal, _ = self.request('POST', '/agent-message', self.payload(self.cid))
        self.assertEqual(status, 503)
        self.assertEqual(refusal['delivery'], 'not_submitted')
        self.assertEqual(refusal['error'], "Motet couldn't verify the selected chat's connection, so nothing was sent.")
        self.assertEqual(self.store._rows(), [])

    def test_all_three_owner_paths_reach_gateway_with_real_ledgers(self):
        with patch.object(self.store,'owner_action',wraps=self.store.owner_action) as gateway, patch('codex_desktop_control.execute',return_value={'state':'acknowledged'}) as bridge:
            self.assertEqual(self.request('POST','/agent-message',self.payload())[0],200)
            body = self.freeze({'kind':'relay','agent':self.aid,'question':'Another explicit request'})
            self.assertIn('messages',self.request('POST','/ask',body)[1])
            body = self.freeze({'kind':'control','action':'steer','agent':self.aid,'instruction':'Focus on tests'})
            out = self.request('POST','/ask',body)[1]
            self.assertEqual(out['controls'][0]['state'],'acknowledged')
            self.assertEqual([c.args[0] for c in gateway.call_args_list],['queue','queue','steer'])
            self.assertEqual(bridge.call_count,1)
        self.assertEqual(len(self.store._rows()),2)

    def test_duplicate_before_target_transport_gate_and_conflict(self):
        p = self.payload(); first = self.request('POST','/agent-message',p)
        server.AGENTS.clear(); self.store.available=False
        self.assertEqual(self.request('POST','/agent-message',p),first)
        self.assertEqual(self.request('POST','/agent-message',dict(p,question='Changed'))[0],409)
        self.assertEqual(self.request('POST','/agent-message',dict(p,agent=self.cid))[0],409)
        self.assertEqual(len(self.store._rows()),1)

    def test_legacy_claude_duplicate_and_origin_conflict(self):
        p = self.payload(self.cid)
        row = dict(p,name='Mira',state='unknown',reply='',error='',created=1,launched=True,runtime='claude')
        self.store._save(row); server.AGENTS.clear()
        with patch.object(messaging.claude_channel,'discover',side_effect=AssertionError('discovery')), patch.object(self.store,'owner_capabilities',side_effect=AssertionError('preview on legacy replay')), patch.object(self.store,'_metadata',side_effect=AssertionError('metadata on legacy replay')):
            self.assertEqual(self.request('POST','/agent-message',p)[1]['state'],'unknown')
            row['origin']='peer'; self.store._save(row)
            self.assertEqual(self.request('POST','/agent-message',p)[0],409)

    def test_controls_unknown_no_fallback_and_replay_after_target_leaves(self):
        body = self.freeze({'kind':'control','action':'interrupt','agent':self.aid,'instruction':''})
        with patch('codex_desktop_control.execute',return_value={'state':'unknown'}) as bridge:
            first = self.request('POST','/ask',body)
            self.assertEqual(first[1]['controls'][0]['state'],'unknown')
            server.AGENTS.clear()
            replay = self.request('POST','/ask',body)
            self.assertEqual((replay[0], replay[2]), (first[0], first[2]))
            self.assertEqual(replay[1]['controls'], first[1]['controls'])
            self.assertEqual(bridge.call_count,1)
        self.assertEqual(self.store._rows(),[])

    def test_preview_does_not_authorize_changed_dispatch(self):
        self.assertTrue(self.request('GET','/agent-capabilities?agent='+self.aid)[1]['actions']['queue']['available'])
        self.store.available=False
        self.assertEqual(self.request('POST','/agent-message',self.payload())[0],503)
        self.assertEqual(self.store._rows(),[])

    def test_concurrent_duplicate_http_creates_one_record(self):
        payload = self.payload()
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.request('POST','/agent-message',payload),range(12)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(results[0][0],200)
        self.assertEqual(len(self.store._rows()),1)

    def test_missing_observed_and_child_capabilities_are_not_authority(self):
        missing = 'x:' + str(uuid.uuid4())
        self.assertFalse(self.request('GET','/agent-capabilities?agent='+missing)[1]['actions']['queue']['available'])
        server.AGENTS[self.aid]['observed'] = True
        actions = self.request('GET','/agent-capabilities?agent='+self.aid)[1]['actions']
        self.assertFalse(actions['queue']['available']); self.assertFalse(actions['steer']['supported'])
        server.AGENTS[self.aid].pop('observed'); server.AGENTS[self.aid]['sub'] = True
        self.assertFalse(self.request('GET','/agent-capabilities?agent='+self.aid)[1]['actions']['interrupt']['supported'])

    def test_transcript_eligibility_missing_ambiguous_and_metadata(self):
        path = next(self.sessions.iterdir()); original = path.read_bytes()
        def unavailable():
            status, out, _ = self.request('GET','/agent-capabilities?agent='+self.aid)
            self.assertEqual(status,200)
            self.assertFalse(out['actions']['queue']['available'])
            self.assertTrue(out['actions']['queue']['reason'])
            self.assertNotIn(self.tmp.name,json.dumps(out))
        path.unlink(); unavailable(); path.write_bytes(original)
        second = self.sessions / ('duplicate-'+self.aid[2:]+'.jsonl')
        second.write_bytes(original); unavailable(); second.unlink()
        for extra in ({'id':str(uuid.uuid4())},{'source':'exec'},{'originator':'codex_exec'},{'thread_source':'guardian_review'}):
            meta = {'id':self.aid[2:],**extra}
            path.write_text(json.dumps({'type':'session_meta','payload':meta})+'\n')
            unavailable()
        path.write_bytes(original)
        self.assertTrue(self.request('GET','/agent-capabilities?agent='+self.aid)[1]['actions']['queue']['available'])
        path.write_text(json.dumps({'type':'session_meta','payload':{'id':str(uuid.uuid4())}})+'\n')
        self.assertNotEqual(self.request('POST','/agent-message',self.payload())[0],200)
        self.assertEqual(self.store._rows(),[])

    def test_symlink_and_fifo_capabilities_fail_without_hanging(self):
        path = next(self.sessions.iterdir()); original = path.read_bytes()
        target = self.base / 'ordinary.jsonl'; target.write_bytes(original)
        path.unlink(); path.symlink_to(target)
        self.assertFalse(self.request('GET','/agent-capabilities?agent='+self.aid)[1]['actions']['queue']['available'])
        path.unlink(); os.mkfifo(path)
        # Separate process deadline makes a blocking open a deterministic regression,
        # without leaving the test server/thread or suite hung on the FIFO.
        code = """import sys
from officer_messaging import MessagingStore
store = MessagingStore(sys.argv[1], sys.argv[2])
store.available = True
try:
    result = store.owner_capabilities(sys.argv[3], {sys.argv[3]: {'runtime':'Codex','name':'Fixture'}})
    assert result['actions']['queue']['available'] is False
finally:
    store.close()
"""
        env = dict(os.environ, PYTHONPATH=str(Path(server.__file__).parent))
        result = subprocess.run([sys.executable,'-c',code,str(self.base/'fifo-state'),str(self.sessions),self.aid],env=env,capture_output=True,text=True,timeout=3)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_duplicates_do_not_reinspect_transcripts_or_capabilities(self):
        payload = self.payload(); expected = self.request('POST','/agent-message',payload)
        with patch.object(self.store,'owner_capabilities',side_effect=AssertionError('preview on replay')), patch.object(self.store,'_metadata',side_effect=AssertionError('metadata on replay')):
            self.assertEqual(self.request('POST','/agent-message',payload),expected)

    def test_promotion_is_rejected_without_write(self):
        with self.assertRaises(messaging.MessagingError):
            self.store.owner_action('promote_queued',self.aid,'',str(uuid.uuid4()),server.AGENTS)
        self.assertEqual(self.store._rows(),[])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM controls').fetchone()[0],0)


@unittest.skipIf(os.name == 'nt', 'Codex relays need Codex messaging, which needs the Mac app')
class GuardedRelayTests(unittest.TestCase):
    # Share the real HTTP fixture, without duplicating the unrelated test methods.
    setUp = OwnerActionsTests.setUp
    tearDown = OwnerActionsTests.tearDown
    request = OwnerActionsTests.request
    payload = OwnerActionsTests.payload
    freeze = OwnerActionsTests.freeze
    model = OwnerActionsTests.model

    def bind(self):
        with patch.object(OwnerAttachmentRuntime, 'start'):
            return bind_owner_runtime(self.store, allow_install=True)

    def test_relay_known_refusal_keeps_recipient_and_no_submission(self):
        runtime = self.bind()
        body = self.freeze({'kind': 'relay', 'agent': self.aid, 'question': 'Report progress'})
        with patch.object(runtime.ledger.directory, 'rebuild_step', side_effect=LedgerError('Fictional unreadable directory.')) as rebuild:
            status, result, _ = self.request('POST', '/ask', body)
        rebuild.assert_called_once()
        self.assertEqual(status, 200)
        self.assertEqual(result['delivery'], 'not_submitted')
        self.assertEqual(result['agent'], self.aid)
        self.assertEqual(result['request_id'], body['request_id'])
        self.assertEqual(result['error'], 'Motet could not check the message queue for Atlas, so nothing was sent.')
        self.assertEqual(self.store._rows(), [])
        self.assertEqual(self.store.claim_ask(body['request_id'], body['turns'][0]['content'])['kind'], 'relay')

    def test_relay_lost_post_insert_response_does_not_claim_nothing_sent(self):
        self.bind()
        body = self.freeze({'kind': 'relay', 'agent': self.aid, 'question': 'Report progress'})
        with patch.object(self.store, '_history_outcome', side_effect=OSError('Fictional lost commit response.')):
            status, result, _ = self.request('POST', '/ask', body)
        self.assertEqual(status, 200)
        self.assertNotIn('delivery', result)
        self.assertNotIn('Nothing was sent', result['error'])
        self.assertIn('could not be confirmed', result['error'])
        self.assertEqual(len(self.store._rows()), 1)
        status, replay, _ = self.request('POST', '/ask', body)
        self.assertEqual(status, 200)
        self.assertEqual(replay['messages'][0]['request_id'], body['request_id'])
        self.assertEqual(len(self.store._rows()), 1)


if __name__ == '__main__': unittest.main()
