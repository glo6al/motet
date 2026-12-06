"""Fictional server publication, selection races and lost-response recovery."""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import engines
import motet_self_history as history
import officer_self
import officer_self_control as control
import officer_self_staging as staging
from officer_self_store import Store
import server
import test_motet_self as fixtures
import test_officer_capabilities as evidence_fixtures


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.WriterTests(methodName='runTest')
        self.case.setUp(); self.addCleanup(self.case.doCleanups)
        self.case.install()
        self.store = Store(self.case.live / 'fictional-self-changes.sqlite3'); self.addCleanup(self.store.close)
        self.service = control.Service(officer_self.load(str(self.case.home), str(self.case.release)), self.store,
                                       home=str(self.case.home), release_root=str(self.case.release))
        self.gate = control.PublicationGate()
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(server, SELF_SERVICE=self.service, SELF_GATE=self.gate,
             SELF_SNAPSHOT=self.service.snapshot, HOME=str(self.case.home), ENGINES=None,
             OFFICER_ROUTING_REVISION=0, OFFICER_ASKS=[], OFFICER_KEY='fictional-key', HISTORY=None))

    def staged(self, *, request_id=None, file='SOUL.md', sentence='I am curious.'):
        capture = server.officer_answer_capture(request_id or str(uuid.uuid4()))
        text = capture.snapshot.texts[file] + "\n## Motet's own notes\n- " + sentence + '\n'
        capture.stage.stage(file, text, 'A fictional reason.', [], current_snapshot=self.service.snapshot)
        return capture

    def result(self, capture):
        return {'text': 'A fictional source-checked answer.', 'receipt': {'fictional': 'receipt'},
                'request_id': capture.stage.request_id, '_self_capture': capture}

    def verified(self, receipt, text):
        return {'valid': True, 'status': 'supported', 'warnings': [],
                'answer': {'text': text, 'receipt': receipt}, 'identity': 'fictional-boot'}

    def publish(self, capture):
        with patch.object(server, 'officer_publication', side_effect=self.verified):
            return server.officer_publish_answer(self.result(capture))

    def card(self, file='RULES.md', text='An owner-approved fictional rule.\n'):
        return self.store.admit([{'file': file, 'text': text, 'reason': 'A fictional proposal.', 'conflicts': []}], self.service.snapshot)[0]

    def test_mixed_answer_is_one_generation_and_two_owner_cards(self):
        capture = self.staged(file='VOCABULARY.md', sentence='Keep my answers short.')
        base = capture.snapshot
        capture.stage.stage('RULES.md', base.texts['RULES.md'] + 'An additional rule.\n', 'A new rule.', [], current_snapshot=base)
        capture.stage.stage('SOUL.md', base.texts['SOUL.md'] + "\n## Motet's own notes\n- I am calm.\n", 'A declared clash.',
                            [{'file': 'RULES.md', 'quote': 'Fictional rules.', 'why': 'A fictional clash.'}], current_snapshot=base)
        result = self.publish(capture)
        self.assertEqual(result['self_change']['generation'], 2)
        self.assertEqual(result['self_change']['files'], ['VOCABULARY.md'])
        self.assertEqual(len(result['self_proposals']), 2)
        self.assertEqual({row['file'] for row in self.store.active_cards()}, {'RULES.md', 'SOUL.md'})
        self.assertEqual(self.service.snapshot.texts['RULES.md'], base.texts['RULES.md'])
        self.assertEqual((self.case.root / 'VOCABULARY.md').read_bytes(), base.texts['VOCABULARY.md'].encode())
        self.assertFalse(self.gate.in_flight)
        self.assertNotIn('_self_capture', result)

    def test_confirmed_change_offers_undo_until_its_affected_file_moves(self):
        first = self.publish(self.staged())['self_change']
        record = self.store.unseen()[0]
        self.assertIs(first['undo_available'], True)
        self.assertIs(self.service.describe(record)['undo_available'], True)
        self.assertIs(self.service.describe(dict(record, durable=False))['undo_available'], False)

        self.publish(self.staged(file='VOCABULARY.md', sentence='Keep my answers short.'))
        self.assertIs(self.service.describe(record)['undo_available'], True,
                      'A later unrelated file change must not remove this Undo')
        card = self.card(file='SOUL.md', text='A later owner-approved fictional self description.\n')
        server.officer_owner_self_action('apply', {'id': card['id'], 'sha256': card['sha256'],
                                                 'op_id': str(uuid.uuid4())})
        self.assertIs(self.service.describe(record)['undo_available'], False)

    def test_undo_is_withheld_when_an_external_checkpoint_outpaces_the_running_pin(self):
        self.publish(self.staged())
        record = self.store.unseen()[0]
        self.assertIs(self.service.describe(record)['undo_available'], True)
        pinned = self.service.snapshot
        other_store = Store(self.case.live / 'fictional-self-changes.sqlite3')
        self.addCleanup(other_store.close)
        other = control.Service(officer_self.load(str(self.case.home), str(self.case.release)), other_store,
                                home=str(self.case.home), release_root=str(self.case.release))
        card = other_store.admit([{'file': 'RULES.md', 'text': 'A later unrelated fictional rule.\n',
                                   'reason': 'A fictional proposal.', 'conflicts': []}], other.snapshot)[0]
        other.apply(card['id'], card['sha256'], str(uuid.uuid4()))
        self.assertEqual(other.snapshot.running_generation, pinned.running_generation + 1)
        self.assertIs(self.service.snapshot, pinned)
        self.assertEqual(other.snapshot.texts['SOUL.md'], pinned.texts['SOUL.md'])
        self.assertIs(self.service.describe(record)['undo_available'], False)
        status = self.service.status()
        self.assertIs(next(row for row in status['unseen'] if row['generation'] == record['generation'])[
            'undo_available'], False)

    def test_changed_selection_discards_before_any_self_publication(self):
        for change in ('routing', 'engine'):
            with self.subTest(change=change):
                capture = self.staged()
                if change == 'routing':
                    server.OFFICER_ROUTING_REVISION += 1
                else:
                    server.ENGINES = SimpleNamespace(generation=1, lock=threading.RLock())
                result = self.publish(capture)
                self.assertIn('model choice changed', result['error'])
                self.assertEqual(self.service.snapshot.running_generation, 1)
                self.assertFalse((self.case.root / '.history/changes/g2.json').exists())
                server.ENGINES = None

    def test_receipt_refusal_never_begins_the_gate_or_commits(self):
        capture = self.staged()
        with patch.object(server, 'officer_publication', return_value={'answer': None, 'status': 'unsupported', 'warnings': []}), \
                patch.object(self.gate, 'begin', side_effect=AssertionError('No writer after a refused receipt')):
            result = server.officer_publish_answer(self.result(capture))
        self.assertNotIn('receipt', result)
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.assertEqual(self.store.unseen(), [])

    def test_writer_runs_without_engine_or_officer_locks_and_always_ends_gate(self):
        manager = SimpleNamespace(lock=threading.RLock(), generation=0)
        server.ENGINES = manager
        capture = self.staged()
        original = self.service.publish
        def write(stage):
            acquired = []
            def other_thread():
                first = manager.lock.acquire(timeout=1)
                second = server.OFFICER_LOCK.acquire(timeout=1)
                acquired.extend((first, second))
                if second: server.OFFICER_LOCK.release()
                if first: manager.lock.release()
            thread = threading.Thread(target=other_thread, daemon=True); thread.start(); thread.join(3)
            self.assertFalse(thread.is_alive(), 'A selection lock was held across writer I/O')
            self.assertEqual(acquired, [True, True])
            self.assertTrue(self.gate.in_flight)
            return original(stage)
        with patch.object(self.service, 'publish', side_effect=write):
            self.assertEqual(self.publish(capture)['self_change']['generation'], 2)
        self.assertFalse(self.gate.in_flight)
        with patch.object(self.service, 'publish', side_effect=OSError('Fictional writer failure')):
            self.assertIn('self_notice', self.publish(self.staged(file='VOCABULARY.md', sentence='Keep my replies short.')))
        self.assertFalse(self.gate.in_flight)

    def test_capture_pairs_prompt_and_stage_under_one_service_lock(self):
        original = self.service.stage
        observed = []
        def capture_stage(request_id):
            def attempt():
                acquired = self.service.lock.acquire(blocking=False)
                observed.append(acquired)
                if acquired: self.service.lock.release()
            thread = threading.Thread(target=attempt); thread.start(); thread.join(2)
            self.assertFalse(thread.is_alive())
            return original(request_id)
        with patch.object(self.service, 'stage', side_effect=capture_stage):
            capture = server.officer_answer_capture(str(uuid.uuid4()))
        self.assertEqual(observed, [False], 'Apply could interleave prompt and writable-base capture')
        self.assertIs(capture.stage._snapshot, capture.snapshot)

    def test_old_answer_base_cannot_write_after_owner_apply(self):
        capture = self.staged()
        card = self.card()
        server.officer_owner_self_action('apply', {'id': card['id'], 'sha256': card['sha256'], 'op_id': str(uuid.uuid4())})
        result = self.publish(capture)
        self.assertIn('self_notice', result)
        self.assertEqual(self.service.snapshot.running_generation, 2)
        self.assertNotIn("Motet's own notes", self.service.snapshot.texts['SOUL.md'])

    def test_lost_response_is_unseen_after_restart_and_replay_does_not_republish(self):
        capture = self.staged(); first = self.publish(capture)
        generation = first['self_change']['generation']
        snapshot = officer_self.load(str(self.case.home), str(self.case.release))
        other = Store(self.case.live / 'fictional-self-changes.sqlite3'); self.addCleanup(other.close)
        restarted = control.Service(snapshot, other, home=str(self.case.home), release_root=str(self.case.release))
        self.assertEqual(restarted.status()['unseen'][0]['generation'], generation)
        self.assertEqual(restarted.result_for_request(capture.stage.request_id)['generation'], generation)
        self.assertEqual(restarted.runtime.snapshot.running_generation, generation)
        self.assertTrue(other.seen(generation)); self.assertEqual(restarted.status()['unseen'], [])

    def test_c_marker_survives_lost_database_settlement_and_next_request_recovers_pin(self):
        capture = self.staged()
        settle = self.store.settle
        def fail(records, snapshot=None):
            if records: raise OSError('Fictional database failure after durable c')
            return settle(records, snapshot)
        with patch.object(self.store, 'settle', side_effect=fail):
            result = self.publish(capture)
        self.assertIn('self_notice', result)
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.service.recover()
        self.assertEqual(self.service.snapshot.running_generation, 2)
        self.assertEqual(self.service.result_for_request(capture.stage.request_id)['generation'], 2)
        self.assertFalse(self.gate.in_flight)

    def test_apply_replay_under_writer_locks_precedes_a_missing_card_lookup(self):
        card, op = self.card(), str(uuid.uuid4())
        self.service.apply(card['id'], card['sha256'], op)
        with patch.object(self.service, 'replay', return_value=None), \
                patch.object(self.store, 'get', side_effect=AssertionError('Replay must precede card lookup')):
            result = self.service.apply('fictional-missing', '0' * 64, op)
        self.assertEqual(result['generation'], 2)
        self.assertTrue(result['replay'])

    def test_op_id_replays_first_outcome_across_dismiss_and_apply(self):
        card, op = self.card(), str(uuid.uuid4())
        first = server.officer_owner_self_action('dismiss', {'id':card['id'],'sha256':card['sha256'],'op_id':op})
        replay = server.officer_owner_self_action('apply', {'id':'missing','sha256':'0'*64,'op_id':op})
        self.assertEqual(replay, first)
        self.assertEqual(self.service.snapshot.running_generation, 1)

    def test_history_never_serializes_a_staged_object_or_replays_it_as_permission(self):
        out = self.result(self.staged())
        saved = server.history_private(out)
        self.assertNotIn('_self_capture', saved)
        json.dumps(saved)
        self.assertEqual(self.service.snapshot.running_generation, 1)

    def test_card_only_answer_retry_without_deck_log_replays_without_model_or_new_cards(self):
        request_id=str(uuid.uuid4())
        stage=staging.Stage(self.service.snapshot,request_id)
        stage.stage('RULES.md','A proposed owner rule.\n','A fictional proposal.',[],current_snapshot=self.service.snapshot)
        first=self.service.publish(stage)
        self.assertEqual(len(first['self_proposals']),1)
        self.assertEqual(self.service.publish(stage)['self_proposals'][0]['id'],first['self_proposals'][0]['id'])
        with patch.object(server,'_officer_ask_live',side_effect=AssertionError('Replay cannot call the model')):
            replay=server.officer_ask([{'role':'user','content':'A fictional self question.'}],request_id=request_id)
        self.assertTrue(replay['duplicate'])
        self.assertEqual(replay['self_proposals'][0]['id'],first['self_proposals'][0]['id'])
        self.assertEqual(len(self.store.active_cards()),1)
        self.assertEqual(self.service.snapshot.running_generation,1)

    def test_mixed_answer_retry_replays_change_and_original_cards_without_new_generation(self):
        capture=self.staged()
        capture.stage.stage('RULES.md','A proposed owner rule.\n','A fictional proposal.',[],current_snapshot=self.service.snapshot)
        first=self.publish(capture)
        with patch.object(server,'_officer_ask_live',side_effect=AssertionError('Replay cannot call the model')):
            replay=server.officer_ask([{'role':'user','content':'A fictional self question.'}],request_id=capture.stage.request_id)
        self.assertEqual(replay['self_change']['generation'],2)
        self.assertEqual(replay['self_proposals'][0]['id'],first['self_proposals'][0]['id'])
        self.assertEqual(self.service.snapshot.running_generation,2)
        self.assertEqual(len(self.store.active_cards()),1)

    def test_storage_refusal_keeps_pinned_answers_and_tell_available_without_self_tool(self):
        self.service._recovery_pending = True  # Exercise a required recovery, not the ordinary idle fast path.
        with patch.object(self.store,'settle',side_effect=OSError('Fictional recovery failure')), \
                patch.object(server,'_officer_ask_live',return_value={'text':'The existing checked dispatch result.'}) as ask:
            result=server.officer_ask([{'role':'user','content':'A fictional ordinary question.'}],request_id=str(uuid.uuid4()))
        self.assertEqual(result['text'],'The existing checked dispatch result.')
        self.assertIn('self_notice',result)
        self.assertEqual(self.service.snapshot.running_generation,1)
        self.assertIsNone(server.officer_answer_capture(str(uuid.uuid4())).stage)
        ask.assert_called_once()
        self.service.recover()
        self.assertIsNotNone(server.officer_answer_capture(str(uuid.uuid4())).stage)

    def test_pending_command_line_generation_blocks_staging_and_card_admission_until_restart(self):
        stage=staging.Stage(self.service.snapshot,str(uuid.uuid4()))
        stage.stage('RULES.md','A proposed owner rule.\n','A fictional proposal.',[],current_snapshot=self.service.snapshot)
        self.case.confirm(self.case.plan('activate',{'changes':{'RULES.md':1}}))
        self.service.recover()
        self.assertEqual(self.service.snapshot.running_generation,1)
        self.assertFalse(self.service.writable)
        capture=server.officer_answer_capture(str(uuid.uuid4()))
        self.assertIsNone(capture.stage)
        self.assertIs(capture.snapshot,self.service.snapshot)
        with self.assertRaises(history.SelfError):self.service.publish(stage)
        self.assertEqual(self.store.active_cards(),[])


    def test_model_setter_waits_before_save_and_publishes_both_revisions_under_locks(self):
        manager=SimpleNamespace(lock=threading.RLock(),generation=0,choice={'source':'claude'})
        reached=threading.Event();observed=[];results=[]
        original_wait=self.gate.wait_idle
        def wait():
            observed.append((manager.lock._is_owned(),server.OFFICER_LOCK._is_owned()))
            reached.set();return original_wait()
        def save(model):
            self.assertFalse(self.gate.in_flight)
            self.assertEqual(server.OFFICER_ROUTING_REVISION,0)
        with patch.multiple(server,ENGINES=manager,OFFICER_MODEL='fictional-old',ENGINE_CHOICE={'source':'claude'}), \
                patch.object(server,'officer_catalog',return_value=([{'id':'fictional-new'}],'')), \
                patch.object(server,'officer_models_view',return_value={}), \
                patch.object(server,'save_officer_model',side_effect=save) as saved, \
                patch.object(self.gate,'wait_idle',side_effect=wait):
            self.gate.begin()
            thread=threading.Thread(target=lambda:results.append(server.select_officer_model('fictional-new')),daemon=True)
            thread.start()
            try:
                self.assertTrue(reached.wait(5),'Picker did not reach its publication gate')
                saved.assert_not_called()
                self.assertEqual(server.OFFICER_MODEL,'fictional-old')
                self.assertEqual(server.OFFICER_ROUTING_REVISION,0)
            finally:
                self.gate.end();thread.join(5)
            self.assertFalse(thread.is_alive(),'Writer could not finish while picker held selection locks')
            self.assertEqual(results[0][0],200)
            self.assertEqual(observed,[(True,True)])
            self.assertEqual(server.OFFICER_ROUTING_REVISION,1)
            self.assertEqual(manager.generation,1)

    def test_failed_model_save_does_not_publish_routing_or_engine_revision(self):
        manager=SimpleNamespace(lock=threading.RLock(),generation=0,choice={'source':'claude'})
        with patch.multiple(server,ENGINES=manager,OFFICER_MODEL='fictional-old',ENGINE_CHOICE={'source':'claude'}), \
                patch.object(server,'officer_catalog',return_value=([{'id':'fictional-new'}],'')), \
                patch.object(server,'officer_models_view',return_value={}), \
                patch.object(server,'save_officer_model',side_effect=OSError('Fictional settings failure')):
            self.assertEqual(server.select_officer_model('fictional-new')[0],503)
            self.assertEqual(server.OFFICER_MODEL,'fictional-old')
            self.assertEqual(server.OFFICER_ROUTING_REVISION,0)
            self.assertEqual(manager.generation,0)
        self.assertFalse(self.gate.in_flight)

    def test_provider_stop_does_not_add_a_selection_discard_reason(self):
        server.ENGINES=SimpleNamespace(lock=threading.RLock(),generation=0,stops={})
        capture=self.staged()
        server.ENGINES.stops['claude']={'reason_code':'allowance'}
        self.assertEqual(self.publish(capture)['self_change']['generation'],2)



class TransportTests(unittest.TestCase):
    def setUp(self):
        self.f = evidence_fixtures.OfficerCapabilityTests(); self.f.setUp(); self.addCleanup(self.f.tearDown)
        self.case = fixtures.WriterTests(methodName='runTest'); self.case.setUp(); self.addCleanup(self.case.doCleanups)
        self.case.install()
        self.store = Store(self.case.live / 'fictional-self-changes.sqlite3'); self.addCleanup(self.store.close)
        self.service = control.Service(officer_self.load(str(self.case.home),str(self.case.release)),self.store,home=str(self.case.home),release_root=str(self.case.release))
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(server,SELF_SERVICE=self.service,SELF_SNAPSHOT=self.service.snapshot,
             SELF_GATE=control.PublicationGate(),ENGINES=None,ENGINE_CHOICE=None,OFFICER_ROUTING_REVISION=0))
        self.turns=[{'role':'user','content':'A fictional question about your wording.'}]

    def test_api_and_both_native_transports_use_new_notes_from_the_next_question(self):
        stage=staging.Stage(self.service.snapshot,str(uuid.uuid4()))
        stage.stage('VOCABULARY.md',self.service.snapshot.texts['VOCABULARY.md']+"\n## Motet's own notes\n- Keep my answers short.\n",'A fictional style preference.',[],current_snapshot=self.service.snapshot)
        self.service.publish(stage)
        for source in ('api','claude','codex'):
            with self.subTest(source=source):
                captured=[]
                if source=='api':
                    def api(body,**kwargs):
                        captured.append(body['system'])
                        return evidence_fixtures.message([{'type':'text','text':'A fictional answer.'}], 'end_turn')
                    out=server.officer_exchange(self.turns,api,model_snapshot=(evidence_fixtures.MODEL,False),history_request_id=str(uuid.uuid4()))
                else:
                    choice={'source':source,'model':'fictional-model','effort':'steady','display_name':'Fictional model','effort_label':'Steady'}
                    manager=SimpleNamespace(lock=threading.RLock(),generation=1,choice=choice,providers={source:Mock()})
                    def run(*args,**kwargs):
                        captured.append(args[4]);return {'result':'A fictional answer.'}
                    with patch.object(server,'ENGINES',manager),patch.object(engines,'run_'+source,side_effect=run):
                        out=server.officer_exchange(self.turns,None,engine=(choice,1),history_request_id=str(uuid.uuid4()))
                self.assertNotIn('error',out)
                self.assertEqual(len(captured),1)
                self.assertIn('Keep my answers short.',captured[0])
                self.assertIn('never change facts, outcomes or evidence',captured[0])
                self.assertLess(captured[0].index(staging.gate.NOTES_TITLE),captured[0].index(self.case.files['RULES.md'].strip()))
                self.assertIn('receipt',out)

    def test_api_and_mcp_dispatch_stage_but_cannot_apply_or_write(self):
        for source in ('api','claude'):
            with self.subTest(source=source):
                request_id=str(uuid.uuid4());base=self.service.snapshot
                proposal={'file':'SOUL.md','text':base.texts['SOUL.md']+"\n## Motet's own notes\n- I am curious.\n",'reason':'A fictional proposal.','conflicts':[]}
                if source=='api':
                    calls=[]
                    def api(body,**kwargs):
                        calls.append(body)
                        if len(calls)==1:
                            self.assertIn('propose_self_change',{t['name'] for t in body['tools']})
                            return evidence_fixtures.message([evidence_fixtures.tool('propose_self_change',proposal)])
                        return evidence_fixtures.message([{'type':'text','text':'A fictional answer.'}], 'end_turn')
                    out=server.officer_exchange(self.turns,api,model_snapshot=(evidence_fixtures.MODEL,False),history_request_id=request_id)
                else:
                    choice={'source':'claude','model':'fictional-model','effort':'steady','display_name':'Fictional model','effort_label':'Steady'}
                    manager=SimpleNamespace(lock=threading.RLock(),generation=1,choice=choice,providers={'claude':Mock()})
                    def run(*args,**kwargs):
                        self.assertIn('propose_self_change',{t['name'] for t in args[7]})
                        result=args[8]('propose_self_change',proposal)
                        self.assertTrue(result['staged'])
                        self.assertFalse(args[8]('apply_self_change',{}) .get('applied',False))
                        return {'result':'A fictional answer.'}
                    with patch.object(server,'ENGINES',manager),patch.object(engines,'run_claude',side_effect=run):
                        out=server.officer_exchange(self.turns,None,engine=(choice,1),history_request_id=request_id)
                self.assertEqual(self.service.snapshot.running_generation,1)
                self.assertEqual(dict(out['_self_capture'].stage.direct_files),{'SOUL.md':proposal['text']})
                self.assertFalse((self.case.root/'.history/changes/g2.json').exists())

    def test_automatic_route_change_after_capture_keeps_old_model_but_cannot_commit(self):
        routing=SimpleNamespace(automatic=True,qa=(evidence_fixtures.MODEL,False),summary=(evidence_fixtures.MODEL,False))
        request_id=str(uuid.uuid4())
        with patch.object(server,'officer_routing_snapshot',return_value=routing):
            selected,capture=server.officer_route_capture(request_id)
        self.assertIs(selected,routing)
        server.OFFICER_ROUTING_REVISION+=1
        proposal={'file':'SOUL.md','text':capture.snapshot.texts['SOUL.md']+"\n## Motet's own notes\n- I am curious.\n",'reason':'A fictional proposal.','conflicts':[]}
        calls=[]
        def api(body,**kwargs):
            calls.append(body)
            self.assertEqual(body['model'],evidence_fixtures.MODEL)
            if len(calls)==1:return evidence_fixtures.message([evidence_fixtures.tool('propose_self_change',proposal)])
            return evidence_fixtures.message([{'type':'text','text':'A fictional answer.'}],'end_turn')
        out=server.officer_exchange(self.turns,api,model_snapshot=selected.qa,history_request_id=request_id,_self_capture=capture)
        self.assertTrue(capture.stage.direct_files)
        result=server.officer_publish_answer(out)
        self.assertIn('model choice changed',result['error'])
        self.assertEqual(self.service.snapshot.running_generation,1)
        self.assertEqual(self.store.unseen(),[])



if __name__=='__main__':unittest.main()
