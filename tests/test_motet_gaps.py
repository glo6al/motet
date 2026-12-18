"""Small gap regressions with fictional records, scripted models and no live sends."""
import copy
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import threading
import os
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

import test_officer_capabilities as fixtures
import server
from officer_diagnostics import TOOLS, diagnostic


class SearchReplayTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)

    def signed_search(self, *, partial=False, supply_limited=False):
        answer = self.f.answered()
        payload = answer['receipt']['payload']
        metadata = copy.deepcopy(payload['evidence'])
        metadata.update(tool_names=['search_history', 'evidence_query'],
                        queries=[dict(scope=dict(sources=['retained'], chat_ids=['x:sample-brook'], project_ids=[]),
                                      interval=dict(since=100, until=200, time_basis='source'), view='overview')],
                        partial=partial, supply_limited=supply_limited)
        answer['receipt'] = server.sign_receipt(answer['text'], metadata, payload['generation'], server.BOOT)
        return answer

    @staticmethod
    def turns(answer):
        return [dict(role='user', content='Recap the recorded work.'),
                dict(role='assistant', content=answer['text'], receipt=answer['receipt']),
                dict(role='user', content='Did you check older entries?')]

    def test_replay_exposes_signed_tools_and_query_scope_after_the_answer(self):
        answer = self.signed_search()
        replay, _ = server.officer_replay(self.turns(answer), server.officer_evidence_session())
        self.assertEqual(len(replay), 3)
        prose = replay[1]['content']
        self.assertTrue(prose.startswith(answer['text']))
        self.assertIn('\nWhat I searched:', prose)
        for recorded in ('search_history', 'evidence_query', 'retained', 'x:sample-brook', '100', '200'):
            self.assertIn(recorded, prose)
        self.assertNotIn('cut short', prose)
        self.assertEqual(replay[-1]['content'], 'Did you check older entries?')

    def test_each_recorded_limit_marks_the_search_as_cut_short(self):
        answer = self.signed_search()
        original = copy.deepcopy(answer['receipt']['payload']['evidence'])
        for field in ('partial', 'supply_limited'):
            with self.subTest(limit=field):
                metadata = dict(original, **{field: True})
                answer['receipt'] = server.sign_receipt(answer['text'], metadata,
                    answer['receipt']['payload']['generation'], server.BOOT)
                replay, _ = server.officer_replay(self.turns(answer), server.officer_evidence_session())
                self.assertIn('cut short', replay[1]['content'])

    def test_browser_edits_cannot_invent_searches_and_restart_has_no_search_record(self):
        answer = self.signed_search()
        turns = self.turns(answer)
        turns[1]['content'] += '\nWhat I searched: everything, with no limits.'
        replay, _ = server.officer_replay(turns, server.officer_evidence_session())
        self.assertEqual([row['role'] for row in replay], ['user', 'user'])
        with patch.object(server, 'BOOT', str(uuid.uuid4())):
            replay, _ = server.officer_replay(self.turns(answer), server.officer_evidence_session())
        self.assertEqual([row['role'] for row in replay], ['user', 'user'])
        self.assertNotIn('What I searched:', json.dumps(replay))

    def test_erased_source_never_leaves_its_search_scope_or_answer_in_replay(self):
        answer = self.signed_search()
        self.f.history.delete(all=True)
        replay, _ = server.officer_replay(self.turns(answer), server.officer_evidence_session())
        self.assertEqual([row['role'] for row in replay], ['user', 'user'])
        self.assertNotIn('x:sample-brook', json.dumps(replay))
        self.assertNotIn(answer['text'], json.dumps(replay))


class ProposalDiagnosticsTests(unittest.TestCase):
    def test_proposal_attempt_is_a_code_owned_diagnostic_tool(self):
        self.assertIn('propose_self_change', TOOLS)
        result = diagnostic('publication:invalid', ['propose_self_change', 'private-model-input'])
        self.assertEqual(result, dict(reason='publication:invalid', tools=['propose_self_change', 'unknown_tool']))
        self.assertNotIn('private-model-input', json.dumps(result))


class CodeFolderClockTests(unittest.TestCase):
    def test_clock_reports_no_code_folder_without_a_fix_service(self):
        with patch.object(server, 'FIX_SERVICE', None):
            self.assertEqual(server.officer_local_clock()['code_folder'], 'none chosen')

    def test_clock_keeps_reporting_only_service_answers_available(self):
        with patch.object(server, 'FIX_SERVICE', SimpleNamespace()):
            self.assertEqual(server.officer_local_clock()['code_folder'], 'none chosen')

    def test_clock_uses_only_the_resolved_code_folder_label(self):
        class Config:
            def label(self): return 'Orchard'
            def status(self): raise AssertionError('Clock must not check Git or expose a path')
        with patch.object(server, 'FIX_SERVICE', SimpleNamespace(config=Config())):
            self.assertEqual(server.officer_local_clock()['code_folder'], 'Orchard')


class CodexWakeTransportTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'The quiet Codex fixture uses POSIX private bridge state')
    def test_owner_admission_uses_exact_bound_wording_and_writes_no_queue_row(self):
        import peer_bridge
        import officer_messaging
        import test_peer_recovery
        fixture = test_peer_recovery.CodexWakeRouteTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.long_tool_outputs(1)
        with patch.object(peer_bridge, 'QUIET_MAX', 2 * peer_bridge.QUIET_TAIL):
            with self.assertRaises(officer_messaging.MessageNotSubmitted) as refusal:
                fixture.store.owner_action('queue', fixture.aid, 'Motet: Inspect the fictional parser.',
                    str(uuid.uuid4()), {}, author='motet', directory_revision=fixture.selected['identity_revision'])
        self.assertEqual(str(refusal.exception), 'Cedar\u2019s last turn is too long for Motet to check, so nothing was sent. Send any message in Cedar\u2019s chat in Codex, then ask again.')
        self.assertEqual(fixture.store._rows(), [])

    @unittest.skipIf(os.name == 'nt', 'The quiet Codex fixture uses POSIX private bridge state')
    def test_owner_worker_bound_refusal_does_not_repeat_admission_only_guidance(self):
        import peer_bridge
        import test_peer_recovery
        fixture = test_peer_recovery.CodexWakeRouteTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        request_id = str(uuid.uuid4())
        fixture.store.owner_action('queue', fixture.aid, 'Motet: Inspect the fictional parser.',
            request_id, {}, author='motet', directory_revision=fixture.selected['identity_revision'])
        fixture.long_tool_outputs(1)
        with patch.object(peer_bridge, 'QUIET_MAX', 2 * peer_bridge.QUIET_TAIL):
            fixture.tick().assert_not_called()
        [row] = fixture.store._rows()
        self.assertEqual((row['request_id'], row['state']), (request_id, 'failed'))
        self.assertNotIn('last turn is too long', row['error'])
        self.assertNotIn('then ask again', row['error'])

    @unittest.skipIf(os.name == 'nt', 'The quiet Codex fixture uses POSIX private bridge state')
    def test_owner_worker_keeps_discovery_wording_without_admission_only_guidance(self):
        import test_peer_recovery
        for rejoined in (False, True):
            with self.subTest(rejoined=rejoined):
                fixture = test_peer_recovery.CodexWakeRouteTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                request_id = str(uuid.uuid4())
                fixture.store.owner_action('queue', fixture.aid, 'Motet: Inspect the fictional parser.',
                    request_id, {}, author='motet', directory_revision=fixture.selected['identity_revision'])
                fixture.followed = rejoined
                status = dict(complete=False, reasons=[fixture.directory_module._WALK_PENDING])
                with patch.object(fixture.directory, 'status', return_value=status), \
                        patch.object(fixture.store.shared, '_quiet_evidence',
                                     wraps=fixture.store.shared._quiet_evidence) as scan:
                    fixture.tick().assert_not_called()
                scan.assert_called_once()
                self.assertIs(scan.call_args.kwargs.get('admission', False), False)
                [row] = fixture.store._rows()
                self.assertEqual((row['request_id'], row['state']), (request_id, 'failed'))
                self.assertEqual(row['error'], 'Motet is still finding chats, so nothing was sent to Cedar.')
                self.assertFalse(row.get('launched'))

    def test_scan_checks_waiting_messages_even_without_an_active_chain(self):
        import officer_wake
        class Stop:
            def __init__(self): self.waits = []
            def wait(self, seconds):
                self.waits.append(seconds)
                return len(self.waits) > 1
        stop, store = Stop(), object()
        with patch.object(server, 'MESSAGING', store), patch.object(server, 'officer_chain_tick'), \
                patch.object(officer_wake, 'tick') as wake:
            server.officer_chain_loop(stop)
            wake.assert_called_once_with(store)
        self.assertEqual(stop.waits, [3, 3])

    def test_only_the_mac_system_opener_can_confirm_an_open(self):
        target = 'codex://threads/' + str(uuid.uuid4())
        with patch.object(server.sys, 'platform', 'darwin'), patch.object(server.subprocess, 'run') as opener:
            opener.return_value = SimpleNamespace(returncode=0)
            self.assertTrue(server.codex_wake_open(target))
            self.assertEqual(opener.call_args.args[0], ['/usr/bin/open', target])
            self.assertEqual(opener.call_args.kwargs['timeout'], 5)
            self.assertTrue(opener.call_args.kwargs['check'])
            opener.side_effect = OSError('Fictional unavailable opener')
            with self.assertRaises(OSError):
                server.codex_wake_open(target)
        for platform in ('win32', 'linux'):
            with self.subTest(platform=platform), patch.object(server.sys, 'platform', platform), \
                    patch.object(server.subprocess, 'run', side_effect=AssertionError('No opener')):
                self.assertFalse(server.codex_wake_open(target))


class PreviousQuestionTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.base = self.f.now

    def begin(self, at):
        self.f.now = at
        request_id = str(uuid.uuid4())
        token = self.f.history.officer_begin(request_id, 'A fictional question.', {'scope': 'room'})
        self.assertEqual(token['status'], 'recorded')
        return request_id

    @staticmethod
    def local_stamp(value):
        return datetime.fromtimestamp(value, timezone.utc).astimezone().isoformat(timespec='seconds')

    def test_clock_uses_the_newest_question_strictly_before_this_questions_start(self):
        self.begin(self.base - 7200)
        self.begin(self.base - 3600)
        current = self.begin(self.base)
        self.begin(self.base + 1800)
        local = datetime.fromtimestamp(self.base + 7200, timezone.utc).astimezone()
        clock = server.officer_local_clock(local, history_request_id=current)
        self.assertEqual(clock['previous_question'], self.local_stamp(self.base - 3600))
        self.assertEqual(clock['previous_question_basis'], 'previous recorded question')

    def test_simultaneous_questions_never_select_each_other(self):
        self.begin(self.base - 60)
        first = self.begin(self.base)
        second = self.begin(self.base)
        local = datetime.fromtimestamp(self.base + 30, timezone.utc).astimezone()
        for request_id in (first, second):
            with self.subTest(request=request_id):
                clock = server.officer_local_clock(local, history_request_id=request_id)
                self.assertEqual(clock['previous_question'], self.local_stamp(self.base - 60))

    def test_resumed_question_keeps_its_original_start_anchor(self):
        self.begin(self.base - 3600)
        held = self.begin(self.base)
        self.begin(self.base + 1800)
        resumed_at = datetime.fromtimestamp(self.base + 86400, timezone.utc).astimezone()
        clock = server.officer_local_clock(resumed_at, history_request_id=held)
        self.assertEqual(clock['previous_question'], self.local_stamp(self.base - 3600))
        self.assertNotEqual(clock['previous_question'], self.local_stamp(self.base + 1800))

    def test_no_earlier_question_uses_this_local_days_midnight_and_says_so(self):
        local = datetime(2027, 1, 1, 0, 5, tzinfo=timezone(timedelta(hours=14)))
        current = self.begin(local.timestamp())
        clock = server.officer_local_clock(local, history_request_id=current)
        self.assertEqual(clock['previous_question'], '2027-01-01T00:00:00+14:00')
        self.assertEqual(clock['previous_question_basis'], 'local midnight fallback')

    def test_unreadable_history_or_missing_current_question_uses_midnight(self):
        local = datetime(2027, 1, 2, 16, 20, tzinfo=timezone(timedelta(hours=-5)))
        self.begin(local.timestamp() - 3600)
        current = self.begin(local.timestamp())
        for unavailable in ('read failure', 'missing question', 'no history'):
            with self.subTest(reason=unavailable):
                if unavailable == 'read failure':
                    with patch.object(self.f.history, 'officer_previous_question', side_effect=OSError('fictional unavailable read')):
                        clock = server.officer_local_clock(local, history_request_id=current)
                elif unavailable == 'missing question':
                    clock = server.officer_local_clock(local, history_request_id=str(uuid.uuid4()))
                else:
                    with patch.object(server, 'HISTORY', None):
                        clock = server.officer_local_clock(local, history_request_id=current)
                self.assertEqual(clock['previous_question'], '2027-01-02T00:00:00-05:00')
                self.assertEqual(clock['previous_question_basis'], 'local midnight fallback')

    def test_pausing_recording_does_not_hide_readable_previous_questions(self):
        self.begin(self.base - 3600)
        current = self.begin(self.base)
        self.f.history.configure(paused=True)
        clock = server.officer_local_clock(datetime.fromtimestamp(self.base, timezone.utc).astimezone(),
                                           history_request_id=current)
        self.assertEqual(clock['previous_question'], self.local_stamp(self.base - 3600))


class IntentLedger:
    """Record intent and queue boundaries without a provider or native chat."""
    def __init__(self):
        self.lock = threading.RLock()
        self.decisions = {}
        self.sent = []

    def claim_ask(self, request_id, text):
        return self.decisions.get(request_id)

    def decide_ask(self, request_id, decision):
        self.decisions[request_id] = decision

    def owner_action(self, action, agent, question, request_id, agents, **kwargs):
        admission = kwargs.get('admission')
        with admission() if admission is not None else nullcontext():
            if admission is not None and not server.HISTORY.lock._is_owned():
                raise AssertionError('Context admission must hold the history gate through the queue append')
            item = dict(action=action, agent=agent, question=question, request_id=request_id,
                        name=agents[agent]['name'], state='sending', author=kwargs.get('author'))
            self.sent.append(item)
        return item


class SendContextTests(unittest.TestCase):
    """The shared action session, using server-owned history and a fake queue boundary."""
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp(); self.addCleanup(self.f.tearDown)
        self.ledger = IntentLedger(); server.MESSAGING = self.ledger
        self.atlas = 'x:11111111-1111-4111-8111-111111111111'
        self.brook = 'x:22222222-2222-4222-8222-222222222222'
        server.AGENTS.update({self.atlas: dict(name='Atlas', runtime='Codex'), self.brook: dict(name='Brook', runtime='Codex')})
        self.resolve = patch.object(server, 'officer_message_target', side_effect=lambda name, **kwargs:
            ({'Atlas': self.atlas, 'Brook': self.brook, self.atlas: self.atlas, self.brook: self.brook}.get(name), 'f' * 64, None))
        self.resolve.start(); self.addCleanup(self.resolve.stop)

    def session(self, current='Send the earlier note.', *, request_id=None, authorized=True):
        import officer_actions
        request_id = request_id or str(uuid.uuid4())
        self.f.now += 1
        self.f.history.officer_begin(request_id, current, {'scope': 'room'})
        snapshot = self.f.history.officer_conversation({'scope': 'room'}, request_id=request_id)
        return officer_actions.Session(server, request_id, current, {'scope': 'room'}, snapshot, authorized=authorized)

    def ask(self, prior, current, composition=None, *, intent=None):
        # Kept as the small chain fixture adapter; the model no longer has a separate composing pass.
        response, _ = intent({})
        [tool] = [block for block in response['content'] if block['type'] == 'tool_use']
        return self.session(current).call(tool['name'], tool['input'])

    def earlier(self, text):
        token = self.f.history.officer_begin(str(uuid.uuid4()), 'Prepare the fictional handoff.', {'scope': 'room'})
        self.f.history.officer_finish(token, {'text': text})
        return token

    def test_session_uses_server_history_and_preserves_exact_model_wording(self):
        self.earlier('Check the fictional parser and report its result.')
        session = self.session('Tell him to check that.')
        self.assertIn('Check the fictional parser', json.dumps(session.conversation))
        text = 'Motet: Check the fictional parser and report its result.'
        out = session.call('relay_question', dict(agent='Atlas', question=text))
        self.assertEqual(out['messages'][0]['question'], text)
        self.assertEqual(self.ledger.sent[0]['author'], 'motet')

    def test_one_session_cannot_add_a_second_recipient_or_control(self):
        session = self.session()
        session.call('relay_question', dict(agent='Atlas', question='Check the parser.'))
        result = session.call('interrupt_agent', dict(agent='Brook'))
        self.assertIn('error', result)
        self.assertEqual(len(self.ledger.sent), 1)

    def test_absent_owner_permission_never_reaches_the_queue(self):
        result = self.session(authorized=False).call('relay_question', dict(agent='Atlas', question='Check the parser.'))
        self.assertIn('error', result); self.assertEqual(self.ledger.sent, [])

    def test_erasure_after_model_interpretation_refuses_the_queue(self):
        self.earlier('ERASED_DRAFT: Check the fictional parser.')
        session = self.session()
        self.f.history.delete(all=True)
        result = session.call('relay_question', dict(agent='Atlas', question='Check the fictional parser.'))
        self.assertFalse(result.get('messages')); self.assertEqual(self.ledger.sent, [])

    def test_erasure_at_the_queue_boundary_is_checked_inside_admission(self):
        self.earlier('BOUNDARY_DRAFT: Check the fictional parser.')
        session = self.session()
        original = self.ledger.owner_action
        def erase_then_queue(*args, **kwargs):
            self.f.history.delete(all=True)
            return original(*args, **kwargs)
        with patch.object(self.ledger, 'owner_action', side_effect=erase_then_queue):
            result = session.call('relay_question', dict(agent='Atlas', question='Check the parser.'))
        self.assertFalse(result.get('messages')); self.assertEqual(self.ledger.sent, [])

    def test_cached_decision_cannot_send_erased_context(self):
        self.earlier('CACHED_DRAFT: Check the parser.')
        session = self.session()
        with patch.object(self.ledger, 'owner_action', side_effect=server.MessageNotSubmitted(503, 'Fictional queue unavailable.')):
            first = session.call('relay_question', dict(agent='Atlas', question='Check the parser.'))
        self.assertEqual(first['delivery'], 'not_submitted')
        self.f.history.delete(all=True)
        import officer_actions
        replay = officer_actions.Session(server, session.request_id, session.user_text, session.scope, session.conversation, authorized=True)
        result = replay.call('relay_question', dict(agent='Brook', question='Changed words must not replan.'))
        self.assertEqual(self.ledger.sent, []); self.assertFalse(result.get('messages'))

    def test_action_schema_rejects_extra_fields_and_invalid_controls(self):
        for name, inp in [('relay_question', dict(agent='Atlas', question='Check the parser.', action='interrupt')),
                          ('interrupt_agent', dict(agent='Atlas', instruction='Unexpected text')),
                          ('steer_agent', dict(agent='Atlas'))]:
            with self.subTest(name=name):
                result = self.session().call(name, inp)
                self.assertFalse(result.get('messages')); self.assertFalse(result.get('controls'))
        self.assertEqual(self.ledger.sent, [])

    def test_explicit_control_uses_the_same_admission_and_frozen_recipient(self):
        result = self.session('Steer him now.').call('steer_agent', dict(agent='Atlas', instruction='Focus on the parser.'))
        self.assertEqual(len(result['controls']), 1)
        self.assertEqual(self.ledger.sent[0]['action'], 'steer')
        self.assertEqual(self.ledger.sent[0]['agent'], self.atlas)


if __name__ == '__main__':
    unittest.main()
