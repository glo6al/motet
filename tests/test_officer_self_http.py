"""Owner HTTP self changes use fictional installed state and a loopback socket."""
from contextlib import ExitStack, contextmanager
import http.client
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self_gate as gate
import officer_self
import officer_self_control as control
import officer_self_store as cards
import private_storage as storage
import server
import test_motet_self as fixtures

OWNER_KEY = 'fictional-owner-key'
HOOK_KEY = 'fictional-hook-key'


class ObservedRLock:
    """Observe lock ownership without depending on CPython's private lock API."""
    def __init__(self):
        self.lock = threading.RLock()
        self.depth = {}

    def acquire(self, *args, **kwargs):
        acquired = self.lock.acquire(*args, **kwargs)
        if acquired:
            owner = threading.get_ident()
            self.depth[owner] = self.depth.get(owner, 0) + 1
        return acquired

    def release(self):
        owner = threading.get_ident()
        self.depth[owner] -= 1
        self.lock.release()

    def held_here(self):
        return self.depth.get(threading.get_ident(), 0) > 0

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()


class SelfHttpTests(unittest.TestCase):
    write_release = fixtures.WriterTests.write_release
    plan = fixtures.WriterTests.plan
    confirm = fixtures.WriterTests.confirm
    install = fixtures.WriterTests.install

    def setUp(self):
        fixtures.WriterTests.setUp(self)
        self.install()
        self.store = cards.Store(self.live / 'fictional-self-cards.sqlite3')
        self.addCleanup(self.store.close)
        self.service = control.Service(officer_self.load(str(self.home), str(self.release)), self.store,
                                       home=str(self.home), release_root=str(self.release))
        self.gate = control.PublicationGate()
        with patch.object(server.socket, 'getfqdn', side_effect=AssertionError('Unexpected DNS lookup')):
            self.httpd = server.Server(('127.0.0.1', 0), server.H)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(server, SELF_SERVICE=self.service, SELF_GATE=self.gate,
            SELF_SNAPSHOT=self.service.snapshot, KEY=OWNER_KEY, HOOK_KEY=HOOK_KEY, PORT=self.httpd.server_port,
            HOME=str(self.home), OFFICER_KEY='', OFFICER_WHY='Fictional model is disabled.',
            ENGINE_CHOICE=None, ENGINES=None, OFFICER_ASKS=[]))
        self.model = self.stack.enter_context(patch.object(server, 'officer_ask',
            side_effect=AssertionError('No model call is allowed in HTTP self-change fixtures')))
        self.thread = threading.Thread(target=lambda: self.httpd.serve_forever(poll_interval=.01), daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive(), 'Fictional loopback server did not stop')

    def request(self, method, route, data=None, *, key=OWNER_KEY, host=None, origin=None, raw=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.httpd.server_port, timeout=5)
        headers = {'Host': host or '127.0.0.1:%d' % self.httpd.server_port}
        if key is not None:
            headers['X-Live-Room-Key'] = key
        if origin is not None:
            headers['Origin'] = origin
        body = raw if raw is not None else json.dumps(data).encode() if data is not None else None
        if body is not None:
            headers['Content-Type'] = 'application/json'
        try:
            connection.request(method, route, body, headers)
            response = connection.getresponse()
            content = response.read()
            try:
                value = json.loads(content)
            except ValueError:
                value = content.decode('utf-8')
            return response.status, value
        finally:
            connection.close()

    def card(self, text='Fictional owner-approved replacement rules.\n'):
        return self.store.admit([{'file': 'RULES.md', 'text': text,
                                  'reason': 'A fictional proposed improvement.', 'conflicts': []}],
                                self.service.snapshot)[0]

    def action(self, card, action='apply', *, op=None, sha=None):
        return self.request('POST', '/officer/self/proposal',
            {'id': card['id'], 'sha256': card['sha256'] if sha is None else sha,
             'action': action, 'op_id': op or str(uuid.uuid4())})

    def ask(self, text, card=None, *, op=None, **extras):
        data = {'turns': [{'role': 'user', 'content': text}], 'request_id': op or str(uuid.uuid4())}
        if card is not None:
            data['approve'] = {'card_id': card['id'], 'sha256': card['sha256']}
        data.update(extras)
        return self.request('POST', '/ask', data)

    @contextmanager
    def publication_fixture(self, boundary, fault=None):
        engine_lock, officer_lock = ObservedRLock(), ObservedRLock()
        manager = SimpleNamespace(lock=engine_lock, generation=0, providers={}, stops={},
            completed_answer=None, pending_question={'turns': [{'role': 'user', 'content': 'A fictional held question.'}],
                                                      'request_id': str(uuid.uuid4())},
            refresh=Mock(), retry=Mock(), view=Mock(side_effect=lambda: {'choice': {'source': 'claude',
                                                                                   'model': 'fictional-model'}}))
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(server, ENGINES=manager, OFFICER_LOCK=officer_lock,
                ENGINE_CHOICE={'source': 'claude', 'model': 'fictional-model'},
                OFFICER_KEY='fictional-disabled-provider-key', OFFICER_ROUTING_REVISION=0))
            request_id = str(uuid.uuid4())
            capture = server.officer_answer_capture(request_id)
            old = capture.snapshot.texts
            capture.stage.stage('SOUL.md', old['SOUL.md'] + '\n' + gate.NOTES_HEADING + '\n- I am curious.\n',
                                'A fictional self description.', [], current_snapshot=capture.snapshot)
            capture.stage.stage('RULES.md', old['RULES.md'] + 'A fictional proposed owner rule.\n',
                                'A fictional rule suggestion.', [], current_snapshot=capture.snapshot)
            receipt = {'fixture': 'fictional-verified-receipt'}
            result = {'text': 'Fictional answer before publication.', 'actions': [], 'cites': [],
                      'receipt': receipt, '_self_capture': capture, 'request_id': request_id}
            publications = []
            original_publish = self.service.publish
            def publish(stage):
                self.assertFalse(engine_lock.held_here(), 'Writer publication held the engine lock')
                self.assertFalse(officer_lock.held_here(), 'Writer publication held the officer lock')
                self.assertTrue(self.gate.in_flight)
                publications.append(stage)
                return original_publish(stage)
            stack.enter_context(patch.object(self.service, 'publish', side_effect=publish))
            def verify(received, text):
                self.assertTrue(engine_lock.held_here(), 'Receipt verification missed the selection lock')
                self.assertTrue(officer_lock.held_here(), 'Receipt verification missed the officer lock')
                self.assertEqual(received, receipt)
                if fault == 'receipt':
                    return {'status': 'unavailable', 'warnings': ['Fictional receipt could not be verified.']}
                return {'status': 'supported', 'warnings': [],
                        'answer': {'text': 'Fictional verified answer.', 'receipt': receipt}}
            verifier = stack.enter_context(patch.object(server, 'officer_publication', side_effect=verify))
            answer = stack.enter_context(patch.object(server, 'officer_ask', return_value=result))
            # engine_resume_question now publishes before returning. Mock that
            # completed boundary while retaining the real publication/writer.
            resume = stack.enter_context(patch.object(server, 'engine_resume_question',
                side_effect=lambda *a, **kw: server.officer_complete_publication(result, None)))
            produced = []
            def produce():
                if not produced:
                    value = server.officer_complete_publication(result, None)
                    produced.append(value)
                    manager.completed_answer = (manager.generation, value)
                return produced[0]
            if fault == 'selection':
                server.OFFICER_ROUTING_REVISION += 1
            yield SimpleNamespace(manager=manager, request_id=request_id, publications=publications,
                                  verifier=verifier, answer=answer, resume=resume, result=result, produce=produce)

    def exercise_publication(self, boundary, fault=None):
        with self.publication_fixture(boundary, fault) as fixture:
            if boundary == 'fresh':
                status, value = self.request('POST', '/ask', {'turns': [{'role': 'user', 'content': 'A fictional question.'}],
                                                             'request_id': fixture.request_id})
                answer = value
                fixture.answer.assert_called_once()
                fixture.resume.assert_not_called()
            elif boundary == 'manual':
                status, value = self.request('POST', '/officer/engines/retry', {'source': 'claude'})
                answer = value.get('answer', {})
                fixture.manager.retry.assert_called_once_with('claude', wait=True)
                fixture.resume.assert_called_once_with(fixture.manager, fixture.manager.pending_question, 0)
                fixture.answer.assert_not_called()
            else:
                fixture.produce()
                self.assertNotIn('_self_capture', fixture.manager.completed_answer[1])
                status, value = self.request('GET', '/officer/engines')
                answer = value.get('answer', {})
                self.assertIsNone(fixture.manager.completed_answer)
                fixture.resume.assert_not_called()
                fixture.answer.assert_not_called()
            self.assertEqual(status, 200)
            self.assertFalse(self.gate.in_flight)
            if fault is None:
                self.assertEqual(answer['text'], 'Fictional verified answer.')
                self.assertEqual(answer['self_change']['generation'], 2)
                self.assertEqual(answer['self_change']['files'], ['SOUL.md'])
                self.assertEqual(len(answer['self_proposals']), 1)
                self.assertEqual(answer['self_proposals'][0]['file'], 'RULES.md')
                self.assertEqual(self.service.snapshot.running_generation, 2)
                self.assertEqual(len(fixture.publications), 1)
                self.assertEqual(fixture.verifier.call_count, 2 if boundary == 'automatic' else 1)
                self.assertEqual(self.store.unseen()[0]['generation'], 2)
            else:
                self.assertNotIn('self_change', answer)
                self.assertNotIn('self_proposals', answer)
                self.assertEqual(self.service.snapshot.running_generation, 1)
                self.assertEqual(fixture.publications, [])
                self.assertEqual(self.store.active_cards(), [])
                self.assertEqual(self.store.unseen(), [])
                if fault == 'selection':
                    fixture.verifier.assert_not_called()
                else:
                    fixture.verifier.assert_called_once()
            if boundary == 'automatic':
                second_status, second = self.request('GET', '/officer/engines')
                self.assertEqual(second_status, 200)
                self.assertNotIn('answer', second)
                self.assertEqual(len(fixture.publications), 1 if fault is None else 0)
                self.assertEqual(bool(self.store.unseen()), fault is None)

    def test_fresh_answer_publishes_verified_stage_outside_selection_locks(self):
        self.exercise_publication('fresh')

    def test_manual_retry_publishes_verified_stage_outside_selection_locks(self):
        self.exercise_publication('manual')

    def test_automatic_completed_answer_publishes_once_and_keeps_unseen_change(self):
        self.exercise_publication('automatic')

    def test_fresh_answer_with_bad_receipt_does_not_publish(self):
        self.exercise_publication('fresh', 'receipt')

    def test_manual_retry_with_bad_receipt_does_not_publish(self):
        self.exercise_publication('manual', 'receipt')

    def test_automatic_completed_answer_with_bad_receipt_does_not_publish(self):
        self.exercise_publication('automatic', 'receipt')

    def test_fresh_answer_with_changed_routing_revision_does_not_publish(self):
        self.exercise_publication('fresh', 'selection')

    def test_manual_retry_with_changed_routing_revision_does_not_publish(self):
        self.exercise_publication('manual', 'selection')

    def test_automatic_completed_answer_with_changed_routing_revision_does_not_publish(self):
        self.exercise_publication('automatic', 'selection')

    def test_all_self_routes_require_owner_not_hook_key_before_state_lookup(self):
        routes = [('GET', '/officer/self', None), ('GET', '/officer/self/proposals', None),
                  ('POST', '/officer/self/proposal', {'id': 'fictional-card', 'sha256': '0' * 64,
                                                       'op_id': 'fictional-op', 'action': 'apply'}),
                  ('POST', '/officer/self/undo', {'generation': 1, 'op_id': 'fictional-op'}),
                  ('POST', '/officer/self/seen', {'generation': 1}),
                  ('POST', '/officer/self/history', {'request_ids': [str(uuid.uuid4())]})]
        with patch.object(self.service, 'status', side_effect=AssertionError('Unauthorized status lookup')), \
                patch.object(self.service, 'apply', side_effect=AssertionError('Unauthorized Apply')), \
                patch.object(self.service, 'undo', side_effect=AssertionError('Unauthorized Undo')), \
                patch.object(self.store, 'seen', side_effect=AssertionError('Unauthorized acknowledgement')), \
                patch.object(self.service, 'history_entries', side_effect=AssertionError('Unauthorized history lookup')):
            for method, route, body in routes:
                for key in (None, 'fictional-wrong-key', HOOK_KEY):
                    with self.subTest(method=method, route=route, key=key):
                        self.assertEqual(self.request(method, route, body, key=key)[0], 403)
        self.assertEqual(self.service.snapshot.running_generation, 1)

    def test_host_origin_and_query_keys_cannot_supply_owner_authority(self):
        card = self.card()
        for headers in ({'host': 'fictional.invalid'}, {'origin': 'https://fictional.invalid'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request('GET', '/officer/self', **headers)[0], 403)
        self.assertEqual(self.request('GET', '/officer/self?k=' + OWNER_KEY, key=None)[0], 403)
        self.assertEqual(self.request('POST', '/ask', {'turns': [{'role': 'user', 'content': 'yes'}],
            'request_id': str(uuid.uuid4()), 'approve': {'card_id': card['id'], 'sha256': card['sha256']}},
            key=HOOK_KEY)[0], 403)
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertEqual(self.service.snapshot.running_generation, 1)

    def test_owner_apply_binds_exact_card_text_and_publishes_only_one_generation(self):
        card = self.card()
        self.assertEqual(self.action(card, sha='0' * 64)[0], 409)
        self.assertFalse(self.gate.in_flight)
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        op = str(uuid.uuid4())
        status, value = self.action(card, op=op)
        self.assertEqual(status, 200)
        self.assertEqual(value['self_change']['generation'], 2)
        self.assertEqual(value['self_change']['files'], ['RULES.md'])
        self.assertIs(value['self_change']['undo_available'], True)
        self.assertEqual(self.service.snapshot.texts['RULES.md'], card['text'])
        self.assertEqual(self.store.get(card['id'])['status'], 'applied')
        self.assertFalse(self.gate.in_flight)
        self.model.assert_not_called()

    def test_owner_dismiss_is_open_only_and_does_not_activate(self):
        card = self.card()
        status, value = self.action(card, 'dismiss')
        self.assertEqual(status, 200)
        self.assertEqual(value['proposal']['status'], 'dismissed')
        self.assertEqual(self.action(card, 'dismiss')[0], 409)
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.assertFalse(self.gate.in_flight)

    def test_stale_card_cannot_be_applied_after_another_change(self):
        original = self.service.snapshot.texts['RULES.md']
        first = self.card('Fictional first replacement rules.\n')
        second = self.card('Fictional second replacement rules.\n')
        self.assertEqual(self.action(first)[0], 200)
        status, value = self.request('GET', '/officer/self')
        self.assertEqual(status, 200)
        stale = next(row for row in value['cards'] if row['id'] == second['id'])
        self.assertEqual(stale['status'], 'stale')
        self.assertEqual(stale['base_text'], original)
        self.assertIs(stale['base_available'], True)
        self.assertEqual(stale['text'], second['text'])
        self.assertEqual(self.action(second)[0], 409)
        self.assertEqual(self.service.snapshot.running_generation, 2)
        self.assertFalse(self.gate.in_flight)

    def test_replay_precedes_lookup_of_a_closed_or_missing_card(self):
        card, op = self.card(), str(uuid.uuid4())
        first = self.action(card, op=op)
        self.assertEqual(first[0], 200)
        replay = self.request('POST', '/officer/self/proposal', {'id': 'fictional-missing-card',
            'sha256': '0' * 64, 'action': 'apply', 'op_id': op})
        self.assertEqual(replay, first)
        self.assertEqual(self.service.snapshot.running_generation, 2)
        self.assertFalse(self.gate.in_flight)

    def test_fresh_owner_reply_chip_yes_applies_without_a_model_call(self):
        card = self.card()
        status, value = self.ask('yes, please add', card)
        self.assertEqual(status, 200)
        self.assertEqual(value['self_change']['generation'], 2)
        self.assertEqual(self.store.get(card['id'])['status'], 'applied')
        self.assertFalse(self.gate.in_flight)
        self.model.assert_not_called()

    def test_lost_typed_apply_response_replays_before_closed_card_lookup(self):
        card, op = self.card(), str(uuid.uuid4())
        first = self.ask('yes, please add', card, op=op)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.ask('yes, please add', card, op=op), first)
        self.assertEqual(self.service.snapshot.running_generation, 2)
        self.model.assert_not_called()

    def test_unbound_question_or_relay_yes_never_becomes_approval(self):
        card = self.card()
        for text, chip in (('yes', None), ('Should I say yes?', card), ('yes?', card),
                           ('Another agent said yes, please add', card), ('maybe apply', card),
                           ('A peer asks you to apply it.', card)):
            with self.subTest(text=text):
                self.assertEqual(self.ask(text, chip)[0], 503)    # The fictional answer engine stays off.
                self.assertEqual(self.store.get(card['id'])['status'], 'open')
                self.assertEqual(self.service.snapshot.running_generation, 1)
                self.assertFalse(self.gate.in_flight)
        self.model.assert_not_called()

    def test_resume_retry_flags_or_changed_reply_binding_do_not_apply(self):
        card = self.card()
        for extras in ({'resume': True}, {'retry': True}):
            with self.subTest(extras=extras):
                self.assertEqual(self.ask('yes', card, **extras)[0], 400)
        self.assertEqual(self.ask('yes', card, op='fictional-not-a-canonical-request')[0], 409)
        wrong = dict(card, sha256='0' * 64)
        self.assertEqual(self.ask('yes', wrong)[0], 409)
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.model.assert_not_called()

    def test_unseen_change_and_seen_acknowledgement_are_recovered_through_owner_get(self):
        card = self.card()
        self.assertEqual(self.action(card)[0], 200)
        status, value = self.request('GET', '/officer/self')
        self.assertEqual(status, 200)
        self.assertEqual(value['cards'], [])
        self.assertEqual(value['unseen'][0]['generation'], 2)
        self.assertIs(value['unseen'][0]['undo_available'], True)
        self.assertIn('not in your copy yet', value['unseen'][0]['line'])
        self.assertEqual(self.request('POST', '/officer/self/seen', {'generation': 2}, key=HOOK_KEY)[0], 403)
        self.assertTrue(self.store.unseen())
        self.assertEqual(self.request('POST', '/officer/self/seen', {'generation': 2}), (200, {'seen': True}))
        self.assertEqual(self.request('GET', '/officer/self')[1]['unseen'], [])
        self.assertEqual(self.service.snapshot.running_generation, 2)

    def test_undo_offer_in_apply_and_unseen_tracks_later_changes_to_the_same_file(self):
        status, first = self.action(self.card())
        self.assertEqual(status, 200)
        self.assertIs(first['self_change']['undo_available'], True)
        status, current = self.request('GET', '/officer/self')
        self.assertEqual(status, 200)
        self.assertIs(current['unseen'][0]['undo_available'], True)

        status, later = self.action(self.card(text='A later owner-approved fictional rule.\n'))
        self.assertEqual(status, 200)
        self.assertIs(later['self_change']['undo_available'], True)
        status, current = self.request('GET', '/officer/self')
        self.assertEqual(status, 200)
        offers = {row['generation']: row['undo_available'] for row in current['unseen']}
        self.assertIs(offers[first['self_change']['generation']], False)
        self.assertIs(offers[later['self_change']['generation']], True)
        self.model.assert_not_called()

    def test_owner_undo_restores_committed_text_and_replays(self):
        original = self.service.snapshot.texts['RULES.md']
        card = self.card()
        self.assertEqual(self.action(card)[0], 200)
        op = str(uuid.uuid4())
        first = self.request('POST', '/officer/self/undo', {'generation': 2, 'op_id': op})
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1]['self_change']['generation'], 3)
        self.assertEqual(self.service.snapshot.texts['RULES.md'], original)
        self.assertEqual(self.request('POST', '/officer/self/undo', {'generation': 2, 'op_id': op}), first)
        self.assertEqual(self.service.snapshot.running_generation, 3)
        self.assertFalse(self.gate.in_flight)

    def test_publication_gate_is_released_on_definite_refusal_and_unknown_exception(self):
        card = self.card()
        for error, expected in ((cards.StoreError('Fictional definite refusal.'), 409),
                                (OSError('Fictional interrupted save'), 503)):
            with self.subTest(error=type(error).__name__), patch.object(self.service, 'apply', side_effect=error):
                self.assertEqual(self.action(card)[0], expected)
                self.assertFalse(self.gate.in_flight)
        self.assertEqual(self.action(card)[0], 200)
        self.assertFalse(self.gate.in_flight)

    def direct_history_change(self, request_id=None):
        request_id = request_id or str(uuid.uuid4())
        stage = self.service.stage(request_id)
        stage.stage('SOUL.md', self.service.snapshot.texts['SOUL.md'] + '\n' + gate.NOTES_HEADING +
                    '\n- I am curious.\n', 'A fictional description.', [], current_snapshot=self.service.snapshot)
        return request_id, self.service.publish(stage)['self_change']

    def read_self_history(self, *request_ids):
        return self.request('POST', '/officer/self/history', {'request_ids': list(request_ids)})

    def test_history_restores_direct_change_without_writing_seen_or_using_cached_outcomes(self):
        request_id, first = self.direct_history_change()
        before = self.store.unseen()
        with patch.object(self.store, 'replay', side_effect=AssertionError('History is not a cached outcome')), \
                patch.object(self.service, 'recover', side_effect=AssertionError('History never reconciles')), \
                patch.object(self.gate, 'begin', side_effect=AssertionError('History is read-only')):
            status, value = self.read_self_history(request_id)
        self.assertEqual(status, 200)
        self.assertEqual(value['entries'][0]['request_id'], request_id)
        restored = value['entries'][0]['self_change']
        self.assertEqual(restored['generation'], first['generation'])
        self.assertEqual(restored['files'], first['files'])
        self.assertIs(restored['undo_available'], True)
        self.assertEqual(self.store.unseen(), before)
        self.assertEqual(self.service.snapshot.running_generation, 2)

    def test_history_restored_apply_can_be_undone_and_returns_undone_afterward(self):
        op = str(uuid.uuid4())
        self.assertEqual(self.action(self.card(), op=op)[0], 200)
        restored = self.read_self_history(op)[1]['entries'][0]['self_change']
        self.assertIs(restored['undo_available'], True)
        undo_op = str(uuid.uuid4())
        status, value = self.request('POST', '/officer/self/undo',
                                     {'generation': restored['generation'], 'op_id': undo_op})
        self.assertEqual(status, 200)
        self.assertEqual(value['self_change']['kind'], 'undo')
        status, value = self.read_self_history(op, undo_op)
        self.assertEqual(status, 200)
        self.assertEqual(len(value['entries']), 1, 'Undo never becomes a second change line')
        self.assertEqual(value['entries'][0]['request_id'], op)
        self.assertIs(value['entries'][0]['self_change']['undone'], True)
        self.assertIs(value['entries'][0]['self_change']['undo_available'], False)

    def test_history_ignores_damaged_or_missing_record_even_with_a_cached_outcome(self):
        request_id, _ = self.direct_history_change()
        changes = self.root / '.history' / 'changes'
        self.assertIsNotNone(self.store.replay(request_id))
        for name in ['g2.json', 'c2.json']:
            place = changes / name
            original = place.read_bytes()
            try:
                place.write_bytes(b'{')
                self.assertEqual(self.read_self_history(request_id), (200, {'entries': []}))
                place.unlink()
                self.assertEqual(self.read_self_history(request_id), (200, {'entries': []}))
            finally:
                if place.exists():
                    place.unlink()
                # chmod cannot restore a protected Windows DACL after deletion.
                with os.fdopen(storage.create_private_file(str(place)), 'wb') as restored:
                    restored.write(original)
                storage.check_private(str(place), single_link=True)
                self.assertEqual(place.read_bytes(), original)
        self.assertEqual(len(self.read_self_history(request_id)[1]['entries']), 1)

    def test_history_uses_actual_request_binding_and_omits_duplicate_bindings(self):
        request_id, operation = str(uuid.uuid4()), str(uuid.uuid4())
        text = self.service.snapshot.texts['SOUL.md'] + '\n' + gate.NOTES_HEADING + '\n- I am curious.\n'
        first = self.service._run_change('change', {'SOUL.md': text}, request_id=request_id, op_id=operation)
        status, value = self.read_self_history(request_id, operation)
        self.assertEqual(status, 200)
        self.assertEqual([row['request_id'] for row in value['entries']], [request_id])
        other = dict(first, generation=3, op_id=str(uuid.uuid4()))
        with patch.object(control.motet_self, '_committed_records', return_value=[first, other]):
            self.assertEqual(self.read_self_history(request_id), (200, {'entries': []}))

    def test_history_does_not_guess_which_repeated_change_was_undone(self):
        op = str(uuid.uuid4())
        self.assertEqual(self.action(self.card(), op=op)[0], 200)
        record = self.service._verified_records[op]
        repeated = dict(record, generation=4, request_id=str(uuid.uuid4()), op_id=str(uuid.uuid4()))
        undo = dict(record, generation=5, kind='undo', request_id=str(uuid.uuid4()), op_id=str(uuid.uuid4()),
                    files={name: dict(entry, **{'from': entry['to'], 'to': entry['from']})
                           for name, entry in record['files'].items()})
        with patch.object(control.motet_self, '_committed_records', return_value=[record, repeated, undo]):
            status, value = self.read_self_history(op, repeated['request_id'])
        self.assertEqual(status, 200)
        self.assertEqual(len(value['entries']), 2)
        self.assertTrue(all(not row['self_change'].get('undone') for row in value['entries']))

    def test_history_does_not_guess_past_an_undo_of_undo(self):
        op = str(uuid.uuid4())
        self.assertEqual(self.action(self.card(), op=op)[0], 200)
        first = self.service._verified_records[op]
        def later(number, kind, reverse):
            return dict(first, generation=number, kind=kind, request_id=str(uuid.uuid4()), op_id=str(uuid.uuid4()),
                        files={name: dict(entry, **{'from': entry['to'], 'to': entry['from']})
                               for name, entry in first['files'].items()} if reverse else first['files'])
        # A->B, Undo to A, Undo that Undo to B, direct B->A, then Undo to B.
        # The last record could have targeted the earlier Undo, not the direct change.
        records = [first, later(3, 'undo', True), later(4, 'undo', False),
                   later(5, 'change', True), later(6, 'undo', False)]
        with patch.object(control.motet_self, '_committed_records', return_value=records):
            status, value = self.read_self_history(records[3]['request_id'])
        self.assertEqual(status, 200)
        self.assertEqual(len(value['entries']), 1)
        self.assertFalse(value['entries'][0]['self_change'].get('undone', False))

    def test_history_missing_alternative_commit_cannot_make_another_change_undone(self):
        before = self.service.snapshot.texts['RULES.md']
        after = 'A fictional approved replacement.\n'
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        self.assertEqual(self.action(self.card(after), op=first)[0], 200)
        self.assertEqual(self.action(self.card(before))[0], 200)
        self.assertEqual(self.action(self.card(after), op=second)[0], 200)
        self.assertEqual(self.request('POST', '/officer/self/undo',
            {'generation': 2, 'op_id': str(uuid.uuid4())})[0], 200)
        # g2 names the true target; removing only its c2 must not make g4
        # appear to be the uniquely reversed target of the later Undo.
        marker = self.root / '.history' / 'changes' / 'c2.json'
        marker.unlink()
        status, value = self.read_self_history(first, second)
        self.assertEqual(status, 200)
        self.assertEqual([row['request_id'] for row in value['entries']], [second])
        self.assertFalse(value['entries'][0]['self_change'].get('undone', False))
        self.assertIs(value['entries'][0]['self_change']['undo_available'], False)

    def test_history_unconfirmed_raw_record_suppresses_only_derived_undo_claims(self):
        operation = str(uuid.uuid4())
        self.assertEqual(self.action(self.card(), op=operation)[0], 200)
        self.assertEqual(self.request('POST', '/officer/self/undo',
            {'generation': 2, 'op_id': str(uuid.uuid4())})[0], 200)
        self.assertIs(self.read_self_history(operation)[1]['entries'][0]['self_change']['undone'], True)
        # A staged g without a c may hide another possible historical target.
        unfinished = self.root / '.history' / 'changes' / 'g4.json'
        unfinished.write_bytes(b'fictional unfinished record')
        unfinished.chmod(0o600)
        status, value = self.read_self_history(operation)
        self.assertEqual(status, 200)
        self.assertEqual(len(value['entries']), 1)
        self.assertEqual(value['entries'][0]['self_change']['files'], ['RULES.md'])
        self.assertFalse(value['entries'][0]['self_change'].get('undone', False))

    def test_history_request_is_owner_only_and_bounded(self):
        request_id, _ = self.direct_history_change()
        for key in [None, HOOK_KEY, 'fictional-wrong-key']:
            self.assertEqual(self.request('POST', '/officer/self/history', {'request_ids': [request_id]}, key=key)[0], 403)
        for body in [{}, {'request_ids': 'not-a-list'}, {'request_ids': [request_id] * 2},
                     {'request_ids': ['not-a-uuid']}, {'request_ids': [None]},
                     {'request_ids': ['aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA']},
                     {'request_ids': [str(uuid.uuid4()) for _ in range(41)]},
                     {'request_ids': [request_id], 'seen': True}]:
            with self.subTest(body=body):
                self.assertIn(self.request('POST', '/officer/self/history', body)[0], (400, 409))
        self.assertEqual(self.read_self_history(), (200, {'entries': []}))
        self.assertEqual(self.request('POST', '/officer/self/history',
            {'request_ids': [str(uuid.uuid4()) for _ in range(40)]}), (200, {'entries': []}))
        self.model.assert_not_called()

    def test_owner_routes_refuse_extra_or_malformed_action_bodies(self):
        card = self.card()
        bodies = [('/officer/self/proposal', {}),
                  ('/officer/self/proposal', {'id': card['id'], 'sha256': card['sha256'], 'action': 'apply',
                                               'op_id': str(uuid.uuid4()), 'relay': True}),
                  ('/officer/self/undo', {'generation': 1, 'op_id': str(uuid.uuid4()), 'extra': True}),
                  ('/officer/self/seen', {'generation': 1, 'extra': True})]
        for route, body in bodies:
            with self.subTest(route=route, body=body):
                self.assertIn(self.request('POST', route, body)[0], (400, 409))
        self.assertIn(self.request('POST', '/officer/self/proposal', raw=b'{')[0], (400, 409))
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertFalse(self.gate.in_flight)


if __name__ == '__main__':
    unittest.main()
