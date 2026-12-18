"""Optional change-store failures retain confirmed fictional startup instructions."""
from contextlib import ExitStack
from pathlib import Path
import sqlite3
import sys
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self_history as history
import officer_instructions
import officer_self
import officer_self_control as control
import server
import test_motet_self as fixtures
import test_officer_capabilities as evidence_fixtures


class StartupUnavailableTests(unittest.TestCase):
    def setUp(self):
        self.evidence = evidence_fixtures.OfficerCapabilityTests()
        self.evidence.setUp()
        self.addCleanup(self.evidence.tearDown)
        self.case = fixtures.WriterTests('runTest')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.install()
        self.confirmed = officer_self.load(str(self.case.home), str(self.case.release))
        self.assertEqual(self.confirmed.state, 'active', self.confirmed.reason)
        self.before = self.case.tree()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(server, HOME=str(self.case.home), SELF_SNAPSHOT=None,
                                               SELF_SERVICE=None, LEGACY_CATALOG=None, LEGACY_REASON='',
                                               ENGINES=None, ENGINE_CHOICE=None, OFFICER_ROUTING_REVISION=0))
        self.stack.enter_context(patch.object(officer_instructions, 'legacy_catalog', return_value={}))
        self.stack.enter_context(patch.object(officer_self, 'load', return_value=self.confirmed))

    def assert_confirmed_read_only(self):
        current = server.officer_current_self()
        self.assertEqual(current.state, 'active')
        self.assertEqual(current.running_generation, self.confirmed.running_generation)
        self.assertEqual(current.manifest_sha256, self.confirmed.manifest_sha256)
        for name in ('bundle', 'texts', 'built_text', 'bodies', 'notes', 'owned', 'validation'):
            self.assertIs(getattr(current, name), getattr(self.confirmed, name), name)
        self.assertIsNone(server.SELF_SERVICE)
        self.assertIsNone(server.self_refusal())
        self.assertIs(server.request_instructions(), self.confirmed.bundle)
        capture = server.officer_answer_capture(str(uuid.uuid4()))
        self.assertIs(capture.snapshot, current)
        self.assertIsNone(capture.stage)
        self.assertIn('Self changes are unavailable', server.self_status()['reason'])
        self.assertEqual(self.case.tree(), self.before)

    def test_store_open_failures_keep_active_snapshot_and_expose_notice(self):
        for error in (OSError('Fictional open failure'), ValueError('Fictional private-store refusal'),
                      sqlite3.OperationalError('Fictional database failure'), history.SelfError('Fictional busy lock')):
            with self.subTest(error=type(error).__name__), patch.object(server, 'SelfStore', side_effect=error):
                server.start_officer_self()
                self.assert_confirmed_read_only()

    def test_busy_recovery_closes_store_and_startup_still_returns(self):
        store = Mock()
        with patch.object(server, 'SelfStore', return_value=store), \
                patch.object(control.Service, 'recover', side_effect=history.SelfError('Fictional writer is busy')):
            server.start_officer_self()
        store.pin.assert_called_once_with(self.confirmed)
        self.assertTrue(store.close.called)
        self.assert_confirmed_read_only()

    def test_constructor_pin_failure_closes_store_without_running_recovery(self):
        store = Mock()
        error = sqlite3.OperationalError('Fictional pin failed')
        store.pin.side_effect = error
        with patch.object(control.Service, 'recover') as recover, self.assertRaises(sqlite3.OperationalError) as caught:
            control.Service(self.confirmed, store, home=str(self.case.home), release_root=str(self.case.release))
        self.assertIs(caught.exception, error)
        store.close.assert_called_once_with()
        recover.assert_not_called()
        self.assertEqual(self.case.tree(), self.before)

    def test_constructor_busy_failure_preserves_original_error_when_cleanup_also_fails(self):
        store = Mock()
        error = history.SelfError('Fictional recovery is busy')
        store.close.side_effect = OSError('Fictional close error')
        with patch.object(control.Service, 'recover', side_effect=error), self.assertRaises(history.SelfError) as caught:
            control.Service(self.confirmed, store, home=str(self.case.home), release_root=str(self.case.release))
        self.assertIs(caught.exception, error)
        store.close.assert_called_once_with()
        self.assertEqual(self.case.tree(), self.before)

    def test_ordinary_answer_uses_confirmed_prompt_without_self_tool_or_writes(self):
        with patch.object(server, 'SelfStore', side_effect=OSError('Fictional unavailable store')):
            server.start_officer_self()
        calls = []

        def api(body, **kwargs):
            calls.append(body)
            return evidence_fixtures.message([{'type': 'text', 'text': 'A fictional ordinary answer.'}], 'end_turn')

        with patch.object(control.motet_self, 'self_change', side_effect=AssertionError('No unavailable-store write')):
            out = server.officer_exchange([{'role': 'user', 'content': 'A fictional question about your wording.'}], api,
                                          model_snapshot=(evidence_fixtures.MODEL, False), history_request_id=str(uuid.uuid4()))
            out = server.officer_publish_answer(out)
        self.assertNotIn('error', out)
        self.assertEqual(out['text'], 'A fictional ordinary answer.')
        self.assertEqual(len(calls), 1)
        for name in ('IDENTITY.md', 'SOUL.md', 'VOCABULARY.md', 'RULES.md'):
            self.assertIn(self.confirmed.bodies[name].strip(), calls[0]['system'])
        self.assertNotIn('propose_self_change', {tool['name'] for tool in calls[0]['tools']})
        self.assert_confirmed_read_only()

    def test_owner_message_tool_remains_available_without_self_writes(self):
        with patch.object(server, 'SelfStore', side_effect=OSError('Fictional unavailable store')):
            server.start_officer_self()
        request_id = str(uuid.uuid4())
        words = 'Inspect the fictional parser.'
        session = Mock(authorized=True)
        session.conversation = server.officer_conversation.read_snapshot(server.HISTORY, {'scope': 'room'}, request_id)
        session.call.return_value = {'messages': [{'request_id': request_id, 'state': 'queued'}]}
        calls = []

        def api(body, **kwargs):
            calls.append(body)
            names = {tool['name'] for tool in body['tools']}
            self.assertIn('relay_question', names)
            self.assertNotIn('propose_self_change', names)
            for name in ('IDENTITY.md', 'SOUL.md', 'VOCABULARY.md', 'RULES.md'):
                self.assertIn(self.confirmed.bodies[name].strip(), body['system'])
            if len(calls) == 1:
                return evidence_fixtures.message([evidence_fixtures.tool('relay_question',
                    {'agent': 'Atlas', 'question': words})])
            return evidence_fixtures.message([{'type': 'text', 'text': 'The fictional message is queued.'}], 'end_turn')

        with patch.object(control.motet_self, 'self_change', side_effect=AssertionError('Messaging cannot write self files')):
            out = server.officer_exchange([{'role': 'user', 'content': 'Tell Atlas to check its work.'}], api,
                context={'scope': 'room'}, model_snapshot=(evidence_fixtures.MODEL, False),
                history_request_id=request_id, _owner_actions={'session': session})
            out = server.officer_publish_answer(out)
        session.call.assert_called_once_with('relay_question', {'agent': 'Atlas', 'question': words})
        self.assertEqual(out['text'], 'The fictional message is queued.')
        self.assertEqual(len(calls), 2)
        self.assert_confirmed_read_only()

    def test_resumed_codex_instructions_say_no_action_or_receipt_exists(self):
        with patch.object(server, 'SelfStore', side_effect=OSError('Fictional unavailable store')):
            server.start_officer_self()
        provider = object()
        manager = server.engines.Catalog({'codex': provider}, lambda: [])
        choice = dict(source='codex', model='fictional-subscription-model', effort=None)
        manager.choice = choice
        request_id = str(uuid.uuid4())
        held = dict(request_id=request_id, token=dict(status='not_recorded', reason='storage_unavailable'))

        def run(actual, keys, generation, selected, instructions, conversation, schema, tools, engine_call, **kwargs):
            self.assertIs(actual, provider)
            self.assertIn('This question was held', instructions)
            self.assertIn('Nothing can be sent, steered or stopped in this turn.', instructions)
            self.assertIn('they can ask again', instructions)
            self.assertIn('prior_action_receipts', instructions)
            self.assertIn("receipt_status is 'none'", instructions)
            self.assertNotIn('No action receipt exists for this turn.', instructions)
            names = {tool['name'] for tool in tools}
            self.assertIn('list_agents', names)
            self.assertTrue(names.isdisjoint({'relay_question', 'steer_agent', 'interrupt_agent', 'retry_unsent'}))
            return dict(result='The held question did not send a message; please ask again.')

        with patch.object(server, 'ENGINES', manager), patch.object(server.engines, 'run_codex', side_effect=run) as runner:
            out = server.officer_exchange([{'role': 'user', 'content': 'Tell Atlas to check the parser.'}], None,
                context={'scope': 'room'}, history_request_id=request_id,
                engine=(choice, manager.generation), resume_history=held)
        runner.assert_called_once()
        self.assertNotIn('error', out)
        self.assert_confirmed_read_only()


if __name__ == '__main__':
    unittest.main()
