"""Answer-preservation regressions with fictional sources and scripted models only."""
import copy
import json
import unittest
from unittest.mock import patch

import test_officer_capabilities as fixtures
from test_officer_capabilities import message, tool
import server
from officer_capabilities import authenticate_receipt, record_fingerprint, sign_receipt
from officer_evidence import EvidenceService, EvidenceSession
from deck_log import DeckLog


class AnswerAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests(); self.f.setUp(); self.addCleanup(self.f.tearDown)

    def test_excerpt_keeps_early_epoch_time_without_naive_local_conversion(self):
        record = dict(seq=0, provider='codex', chat_id='x:demo-ada', chat_name='Ada',
                      project_id='', project_name='', source_ts=100, time_basis='source',
                      certainty='recorded', kind='message', role='assistant', text='Recorded example.')
        session = EvidenceService(self.f.history, lambda: dict(boot=server.BOOT, cutoff_seq=0, events=[record])).start()
        self.f.history.delete(all=True)
        real_datetime = server.datetime
        class AwareRequired:
            @staticmethod
            def fromtimestamp(value, tz=None):
                if tz is None:
                    raise OSError('synthetic Windows naive-local conversion rejection')
                return real_datetime.fromtimestamp(value, tz)
        with patch.object(server, 'datetime', AwareRequired):
            result = server.officer_surviving_answer(session, ['live:' + server.BOOT + ':0'])
        self.assertIn(real_datetime.fromtimestamp(100, server.timezone.utc).astimezone().isoformat(timespec='seconds'), result['text'])
        self.assertNotIn('time not recorded', result['text'])

    def two_source_answer(self, erase_during=False):
        f = self.f
        f.add('REMOVED_ALPHA: owner private decision.', chat='x:demo-ada', name='Ada')
        f.add('SURVIVING_BETA: report still available.', chat='x:demo-bram', name='Bram')
        f.settle_archive()
        def model(body):
            if len(f.calls) == 1:
                return message([tool('evidence_query', f.query())])
            result = f.supplied(body)[0]
            ref = next(row['ref'] for row in result['evidence'] if row['chat_id'] == 'x:demo-bram')
            if erase_during:
                f.history.delete(chat_id='x:demo-ada')
            # Deliberately misattribute Alpha's information to Beta's citation.
            # Fresh dependency-safe rendering must not preserve this prose.
            return message([tool('finish_answer', dict(text='REMOVED_ALPHA model prose.', references=[ref], assertions=[]))])
        return f.execute(model)

    def test_erasure_during_model_preserves_beta_without_alpha_or_paid_retry(self):
        result = self.two_source_answer(erase_during=True)
        self.assertEqual(result['verification'], 'filtered')
        self.assertIn('SURVIVING_BETA', result['text'])
        self.assertNotIn('REMOVED_ALPHA', str(result))
        self.assertEqual(len(self.f.calls), 2)

    def test_erasure_before_second_paid_call_preserves_fresh_pending_survivors(self):
        original = EvidenceSession.validate_pending
        erased = []
        def erase_before_supply(evidence, results):
            if results and not erased:
                erased.append(True)
                self.f.history.delete(chat_id='x:demo-ada')
            return original(evidence, results)
        with patch.object(EvidenceSession, 'validate_pending', erase_before_supply):
            result = self.two_source_answer()
        self.assertEqual(len(self.f.calls), 1)
        self.assertEqual(result['verification'], 'filtered')
        self.assertIn('SURVIVING_BETA', result['text'])
        self.assertNotIn('REMOVED_ALPHA', str(result))

    def test_late_erasure_of_uncited_input_does_not_trust_declared_citation(self):
        result = self.two_source_answer()
        self.f.history.delete(chat_id='x:demo-ada')
        assessment = server.officer_publication(result['receipt'], result['text'])
        self.assertEqual(assessment['status'], 'filtered')
        self.assertFalse(assessment['valid'])  # Old clients must not accept their unchanged original.
        self.assertTrue(assessment['publication'])
        self.assertIn('SURVIVING_BETA', assessment['answer']['text'])
        self.assertNotIn('REMOVED_ALPHA', str(assessment))
        self.assertEqual(len(self.f.calls), 2)

    def test_archive_answer_survives_unrelated_live_ring_trim(self):
        result = self.f.answered()
        server.BASE += 1000
        assessment = server.officer_publication(result['receipt'], result['text'])
        # Derived current live totals could become stale; archive-only counts do not.
        self.assertEqual(assessment['status'], 'supported')
        self.assertEqual(assessment['answer']['text'], result['text'])
        self.assertTrue(assessment['valid'])

    def test_first_archive_input_read_after_erasure_is_supported_and_replayable(self):
        f = self.f
        f.add('Earlier removed material.', chat='x:demo-ada', name='Ada')
        f.add('Fresh surviving report.', chat='x:demo-bram', name='Bram')
        f.settle_archive()
        # Capture the new conversation only after the erasure; erasing during
        # a model call correctly invalidates that call's retained context.
        f.history.delete(chat_id='x:demo-ada')
        def model(body):
            if len(f.calls) == 1:
                return message([tool('evidence_query', f.query())])
            return message([f.finish(f.supplied(body)[0], include_quantity=False)])
        result = f.execute(model)
        self.assertEqual(result['verification'], 'supported')
        self.assertEqual(result['warnings'], [])
        self.assertEqual(result['receipt']['payload']['generation']['erasure'], 1)
        self.assertTrue(server.officer_receipt_valid(result['receipt'], result['text']))
        turns = [dict(role='user', content='Earlier question'), dict(role='assistant', content=result['text'], receipt=result['receipt'])]
        replay, _ = server.officer_replay(turns, server.officer_evidence_session())
        self.assertEqual(len(replay), 2)
        answer, separator, searched = replay[1]['content'].partition('\nWhat I searched: ')
        self.assertEqual(answer, result['text'])
        self.assertTrue(separator, 'Replay keeps the signed search record after the exact answer')
        metadata = result['receipt']['payload']['evidence']
        cut_short = bool(metadata.get('partial') or metadata.get('supply_limited'))
        self.assertEqual(searched.endswith(' (cut short)'), cut_short)
        if cut_short:
            searched = searched[:-len(' (cut short)')]
        self.assertEqual(json.loads(searched), dict(tools=metadata.get('tool_names', []),
            queries=metadata.get('queries', []), partial=bool(metadata.get('partial')),
            supply_limited=bool(metadata.get('supply_limited'))))

    def archive_change_answer(self, change, *, expire_cited=False):
        f = self.f
        f.add('Old unrelated note.', chat='x:demo-old', stamp=f.now-30*86400+1)
        f.add('Corvin sent: the tests passed.', chat='x:demo-corvin',
              stamp=f.now-30*86400+1 if expire_cited else f.now-60)
        f.settle_archive()
        before = f.history.evidence_state()['erasure']
        def model(body):
            if len(f.calls) == 1:
                return message([tool('evidence_query', f.query(scope={'sources':['retained'], 'chat_ids':['x:demo-corvin']}))])
            result = f.supplied(body)[0]
            change()
            return message([f.finish(result, text='Corvin last said that the tests passed.', include_quantity=False)])
        return f.execute(model), before

    def test_unrelated_retention_expiry_keeps_answer_and_receipt(self):
        result, before = self.archive_change_answer(lambda: setattr(self.f, 'now', self.f.now+2))
        self.assertEqual(self.f.history.evidence_state()['erasure'], before)
        self.assertEqual(result['verification'], 'supported')
        self.assertEqual(result['text'], 'Corvin last said that the tests passed.')
        assessment = server.officer_receipt_assessment(result['receipt'], result['text'])
        self.assertEqual(assessment['status'], 'supported')
        self.assertEqual(assessment['answer']['text'], result['text'])

    def test_first_archive_read_expiring_unrelated_history_keeps_answer(self):
        f = self.f
        f.add('Old unrelated note.', chat='x:demo-old', stamp=f.now-30*86400+1)
        f.add('Corvin sent: the tests passed.', chat='x:demo-corvin')
        f.settle_archive()
        def model(body):
            if len(f.calls) == 1:
                f.now += 2
                return message([tool('evidence_query', f.query(scope={'sources':['retained'], 'chat_ids':['x:demo-corvin']}))])
            return message([f.finish(f.supplied(body)[0], text='Corvin last said that the tests passed.', include_quantity=False)])
        result = f.execute(model)
        self.assertEqual(f.history.evidence_state()['erasure'], 0)
        self.assertEqual(result['verification'], 'supported')
        self.assertEqual(result['text'], 'Corvin last said that the tests passed.')

    def test_owner_chat_deletion_still_filters_unrelated_archive_answer(self):
        result, before = self.archive_change_answer(lambda: self.f.history.delete(chat_id='x:demo-old'))
        self.assertEqual(self.f.history.evidence_state()['erasure'], before+1)
        self.assertEqual(result['verification'], 'filtered')
        self.assertIn('Saved history changed', result['text'])

    def test_owner_erase_all_still_filters_archive_answer(self):
        result, before = self.archive_change_answer(lambda: self.f.history.delete(all=True))
        self.assertEqual(self.f.history.evidence_state()['erasure'], before+1)
        self.assertEqual(result['verification'], 'filtered')
        self.assertNotIn('the tests passed', result['text'])

    def test_cited_retention_expiry_still_filters_answer(self):
        result, before = self.archive_change_answer(lambda: setattr(self.f, 'now', self.f.now+2), expire_cited=True)
        self.assertEqual(self.f.history.evidence_state()['erasure'], before)
        self.assertEqual(result['verification'], 'filtered')
        self.assertNotIn('the tests passed', result['text'])

    def test_changed_fact_keeps_original_observation_and_original_proof(self):
        f = self.f
        view = dict(boot=server.BOOT, events=[], subjects=[], facts=[dict(subject='x:demo-ada', field='model', value='fictional-small')])
        service = EvidenceService(f.history, lambda: copy.deepcopy(view))
        session = service.start()
        fact = session.facts[0]; ref = fact['ref']
        text = 'The observed model was fictional-small.'
        receipt = sign_receipt(text, dict(refs=[ref], fingerprints={ref: record_fingerprint(fact)}, archive_used=False), session.generation(), server.BOOT)
        view['facts'][0]['value'] = 'fictional-large'
        assessment = server.officer_receipt_assessment(receipt, text, service.start())
        self.assertEqual(assessment['status'], 'stale')
        self.assertEqual(assessment['answer']['text'], text)
        self.assertEqual(assessment['answer']['receipt'], receipt)
        self.assertTrue(assessment['warnings'])

    def test_temporary_archive_failure_is_not_deletion(self):
        result = self.f.answered(); state = self.f.history.evidence_state()
        unavailable = dict(available=False, known_store=state['store'], committed_erasure=state['erasure'])
        with patch.object(self.f.history, 'evidence_state', return_value=unavailable):
            assessment = server.officer_publication(result['receipt'], result['text'])
        self.assertEqual(assessment['status'], 'unavailable')
        self.assertFalse(assessment['removed'])
        self.assertNotIn('deleted', str(assessment))

    def test_surviving_source_can_be_read_after_other_input_is_deleted(self):
        result = self.two_source_answer(); self.f.start_http()
        self.f.history.delete(chat_id='x:demo-ada')
        ref = result['cites'][0]['ref']
        status, body = self.f.post('/officer/evidence', dict(text=result['text'], receipt=result['receipt'], ref=ref))
        self.assertEqual(status, 200)
        self.assertIn('SURVIVING_BETA', body['event']['text'])
        self.assertNotIn('REMOVED_ALPHA', str(body))

    def test_forged_receipt_never_authorizes_sources_or_replay(self):
        result = self.f.answered(); receipt = copy.deepcopy(result['receipt'])
        receipt['payload']['evidence']['archive_used'] = False
        self.assertFalse(authenticate_receipt(receipt, result['text'], server.BOOT))
        assessment = server.officer_publication(receipt, result['text'])
        self.assertEqual(assessment['status'], 'invalid')
        self.assertNotIn('answer', assessment)

    def test_different_store_absence_is_unavailable_not_deletion(self):
        result = self.f.answered()
        with self.subTest('different-store'):
            # An independent fictional archive intentionally lacks the old ID.
            other = DeckLog(self.f.home + '/other-fictional-store')
            try:
                other.configure(enabled=True)
                session = EvidenceService(other, server.officer_evidence_view).start()
                assessment = server.officer_receipt_assessment(result['receipt'], result['text'], session)
            finally:
                other.close()
        self.assertEqual(assessment['status'], 'unavailable')
        self.assertFalse(assessment['removed'])
        self.assertNotIn('answer', assessment)

    def test_known_erasure_dominates_missing_or_malformed_receipt_proof(self):
        result = self.two_source_answer(); self.f.history.delete(chat_id='x:demo-ada'); self.f.start_http()
        for malformed_fallback in (False, True):
            metadata = copy.deepcopy(result['receipt']['payload']['evidence'])
            metadata['fingerprints'] = {}
            if malformed_fallback:
                metadata['fallback_refs'] = 'not-a-reference-list'
            receipt = sign_receipt(result['text'], metadata, result['receipt']['payload']['generation'], server.BOOT)
            packet = dict(result, receipt=receipt)
            assessment = server.officer_publication(receipt, result['text'])
            self.assertEqual(assessment['status'], 'filtered')
            self.assertNotIn('REMOVED_ALPHA', str(assessment))
            with patch.object(server, 'officer_ask', return_value=packet):
                status, body = self.f.post('/ask', dict(turns=[dict(role='user', content='Review activity')], context=dict(scope='room')))
            self.assertEqual(status, 200)
            self.assertEqual(body['verification'], 'filtered')
            self.assertNotIn('REMOVED_ALPHA', str(body))
            self.assertIn('SURVIVING_BETA', body['text'])

    def test_fresh_excerpts_preserve_speaker_time_and_process_qualifications(self):
        base = dict(provider='codex', chat_id='x:demo-ada', chat_name='Ada', project_id='', project_name='',
                    source_ts=self.f.now - 60, time_basis='source', certainty='recorded')
        events = [dict(base, seq=0, kind='message', role='user', text='Owner requested a review.'),
                  dict(base, seq=1, kind='message', role='assistant', text='Agent reported a review.'),
                  dict(base, seq=2, kind='operation', role='', phase='started', outcome='unknown', operation='run',
                       observation_source='process_list; completion is not established', source_qualification='Observed process only.')]
        session = EvidenceService(self.f.history, lambda: dict(boot=server.BOOT, cutoff_seq=2, events=events)).start()
        self.f.history.delete(all=True)
        result = server.officer_surviving_answer(session, ['live:' + server.BOOT + ':' + str(i) for i in range(3)])
        self.assertIn('owner message', result['text']); self.assertIn('agent report', result['text'])
        self.assertIn('unknown', result['text']); self.assertIn('completion is not established', result['text'])
        self.assertIn('; source)', result['text'])
        self.assertNotIn('time not recorded', result['text'])

    def test_count_only_replay_retains_independent_archive_erasure_dependency(self):
        f = self.f; f.seed(); session = server.officer_evidence_session()
        text = 'The earlier retained population contained one record.'
        receipt = sign_receipt(text, dict(refs=[], fingerprints={}, archive_used=True,
                                          fallback_refs=['deck:' + f.history.search()['events'][0]['id']]), session.generation(), server.BOOT)
        turns = [dict(role='user', content='Earlier question'), dict(role='assistant', content=text, receipt=receipt), dict(role='user', content='Follow up')]
        replayed, _ = server.officer_replay(turns, session)
        self.assertIn(text, str(replayed))
        self.assertEqual(session._officer_archive_dependencies,
                         [receipt['payload']['generation']])
        self.assertEqual(session._officer_replay_fallback,
                         receipt['payload']['evidence']['fallback_refs'])
        f.history.delete(all=True)
        assessment = server.officer_receipt_assessment(receipt, text)
        self.assertEqual(assessment['status'], 'filtered')
        replayed, _ = server.officer_replay(turns, server.officer_evidence_session())
        self.assertEqual([turn['role'] for turn in replayed], ['user', 'user'])
        self.assertNotIn(text, str(replayed))
        self.assertEqual(f.calls, [])


if __name__ == '__main__':
    unittest.main()
