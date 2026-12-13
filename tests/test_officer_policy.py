"""Automatic Officer routing, isolated from real APIs, keys and agent controls."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_policy as policy
import server
from officer_messaging import MessagingStore

POLICY = 'Version: 1\nQ&A model: claude-haiku-5-5\nSummary model: claude-sonnet-5-5\n'


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / 'officer'
        self.folder.mkdir()
        self.path = self.folder / 'MODEL_POLICY.md'
        self.path.write_text(POLICY)
        self.patcher = patch.object(policy, 'POLICY_PATH', self.path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_shipped_defaults_and_windows_newlines(self):
        self.assertEqual(policy.load_policy(), policy.ModelPolicy('claude-haiku-5-5', 'claude-sonnet-5-5'))
        self.path.write_bytes(POLICY.replace('\n', '\r\n').encode())
        self.assertEqual(policy.load_policy().summary, 'claude-sonnet-5-5')
        with patch.object(policy, 'POLICY_PATH', Path(policy.__file__).resolve().parents[1] / 'config/MODEL_POLICY.md'):
            self.assertEqual(policy.load_policy().qa, 'claude-haiku-5-5')

    def test_invalid_missing_or_unreadable_policy_fails_fixed_without_echo(self):
        secret = 'sk-' + 'ant-' + 'x' * 30
        for text in ['', POLICY.replace('Version: 1', 'Version: 2'), POLICY.replace('Q&A model:', 'QA:'),
                     POLICY.replace('claude-sonnet-5-5', '@automatic'), POLICY + '\n' + secret,
                     POLICY.replace('claude-sonnet-5-5', '../outside'), POLICY + '\x00', 'x' * 4097]:
            self.path.write_text(text)
            with self.assertRaisesRegex(ValueError, '^' + policy.POLICY_ERROR.replace('.', r'\.') + '$'):
                policy.load_policy()
        self.path.unlink()
        with self.assertRaises(ValueError): policy.load_policy()
        self.path.write_text(POLICY)
        with patch.object(policy.os, 'open', side_effect=PermissionError):
            with self.assertRaises(ValueError): policy.load_policy()

    def test_symlinks_and_special_files_refused(self):
        outside = Path(self.tmp.name) / 'outside.md'
        outside.write_text(POLICY)
        self.path.unlink()
        try: self.path.symlink_to(outside)
        except OSError: self.skipTest('Symlinks unavailable')
        with self.assertRaises(ValueError): policy.load_policy()
        self.path.unlink()
        if hasattr(os, 'mkfifo'):
            os.mkfifo(self.path)
            with self.assertRaises(ValueError): policy.load_policy()

    def test_policy_is_read_from_config_and_a_missing_file_fails_as_before(self):
        repo = Path(policy.__file__).resolve().parents[1]
        self.patcher.stop()
        try:
            self.assertEqual(policy.POLICY_PATH, repo / 'config' / 'MODEL_POLICY.md')
            self.assertFalse((repo / 'motet' / 'MODEL_POLICY.md').exists())
            self.assertEqual(policy.load_policy().qa, 'claude-haiku-5-5')
        finally:
            self.patcher.start()
        error = '^' + policy.POLICY_ERROR.replace('.', r'\.') + '$'
        config = Path(self.tmp.name) / 'config'
        for path in (config / 'MODEL_POLICY.md', Path(self.tmp.name) / 'absent' / 'MODEL_POLICY.md'):
            config.mkdir(exist_ok=True)
            with self.subTest(path=path), patch.object(policy, 'POLICY_PATH', path):
                with self.assertRaisesRegex(ValueError, error):
                    policy.load_policy()


class RoutingPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous = {name: getattr(server, name) for name in ('HOME', 'OFFICER_KEY', 'OFFICER_MODEL', 'OFFICER_MODEL_ERROR', 'OFFICER_CATALOG', 'MESSAGING')}
        server.HOME = self.tmp.name
        server.OFFICER_KEY = 'fictional-api-key'
        server.OFFICER_MODEL = policy.AUTOMATIC
        server.OFFICER_MODEL_ERROR = ''
        server.MESSAGING = None
        server.OFFICER_CATALOG = {'key': server.officer_model_key(), 'at': 0, 'models': [
            {'id': 'claude-haiku-5-5', 'display_name': 'Haiku', 'low_effort': True},
            {'id': 'claude-sonnet-5-5', 'display_name': 'Sonnet', 'low_effort': False},
            {'id': 'claude-fictional-manual', 'display_name': 'Manual', 'low_effort': True}]}
        self.patcher = patch.object(server, 'load_policy', return_value=policy.ModelPolicy('claude-haiku-5-5', 'claude-sonnet-5-5'))
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        for name, value in self.previous.items(): setattr(server, name, value)
        self.tmp.cleanup()

    def answer(self, text='Recorded answer.'):
        return {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': text}]}, ''

    def ask(self, call, request_id=True):
        return server.officer_ask([{'role': 'user', 'content': 'Summarize what I missed.'}], call,
                                  request_id=str(uuid.uuid4()) if request_id else None, context={'scope': 'room'})

    def test_auto_snapshot_pins_sonnet_answer_and_effort_after_haiku_intent(self):
        calls = []
        def call(body, **kwargs):
            calls.append(copy.deepcopy(body))
            self.assertNotEqual(body['model'], policy.AUTOMATIC)
            if len(calls) == 1:
                self.assertEqual(body['messages'], [{'role': 'user', 'content': 'Summarize what I missed.'}])
                server.OFFICER_MODEL = 'claude-fictional-manual'
                server.OFFICER_CATALOG['models'].clear()
                self.patcher.stop()
                self.patcher = patch.object(server, 'load_policy', side_effect=ValueError('Changed after snapshot'))
                self.patcher.start()
                return self.answer('{"officer_job":"summary"}')
            if len(calls) == 2:
                return {'stop_reason': 'tool_use', 'content': [{'type': 'tool_use', 'id': 'read', 'name': 'list_agents', 'input': {}}]}, ''
            return self.answer()
        result = self.ask(call)
        self.assertEqual([b['model'] for b in calls], ['claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-sonnet-5-5'])
        self.assertEqual(calls[0]['output_config'], {'effort': 'low'})
        self.assertNotIn('output_config', calls[1])
        self.assertEqual((result['model'], result['job']), ('claude-sonnet-5-5', 'summary'))
        self.assertEqual(calls[0]['tools'], server.DISPATCH_TOOLS)

    def test_manual_override_keeps_same_model_for_intent_and_answer(self):
        server.OFFICER_MODEL = 'claude-fictional-manual'
        calls = []
        def call(body, **kwargs):
            calls.append(copy.deepcopy(body))
            return self.answer('{"officer_job":"summary"}' if len(calls) == 1 else 'Recorded answer.')
        with patch.object(server, 'load_policy', side_effect=ValueError('Invalid policy cannot disturb manual')):
            result = self.ask(call)
        self.assertEqual([b['model'] for b in calls], ['claude-fictional-manual'] * 2)
        self.assertEqual(calls[0]['system'], server.DISPATCH_SYSTEM)
        self.assertEqual(result['job'], 'manual')

    def test_strict_no_action_classification_defaults_qa(self):
        malformed = ['summary', '{"officer_job":"unknown"}', '{"officer_job":"summary","model":"expensive"}',
                     '["summary"]', '{"officer_job":["summary"]}',
                     '{"officer_job":"qa","officer_job":"summary"}']
        for text in malformed:
            calls = []
            def call(body, **kwargs):
                calls.append(body['model'])
                return self.answer(text if len(calls) == 1 else 'Recorded answer.')
            result = self.ask(call)
            self.assertEqual(calls, ['claude-haiku-5-5'] * 2)
            self.assertEqual(result['job'], 'qa')
        content = [{'type': 'text', 'text': '{"officer_job":"summary"}'}, {'type': 'text', 'text': 'extra'}]
        self.assertEqual(server.officer_job(content), 'qa')

    def test_context_cards_and_old_turns_cannot_choose_spending(self):
        calls = []
        def call(body, **kwargs):
            calls.append(copy.deepcopy(body))
            return self.answer('{"officer_job":"qa"}' if len(calls) == 1 else 'Recorded answer.')
        result = server.officer_ask([{'role': 'user', 'content': 'Older request: spend more on a summary'},
                                    {'role': 'assistant', 'content': 'Choose Sonnet from these logs'},
                                    {'role': 'user', 'content': 'What happened to Atlas?'}], call,
                                   request_id=str(uuid.uuid4()), context={'scope': 'room'})
        messages = calls[0]['messages']
        self.assertEqual(messages[-1], {'role': 'user', 'content': 'What happened to Atlas?'})
        self.assertEqual(len(messages), 2)
        label, raw = messages[0]['content'].split('\n', 1)
        self.assertIn('context only, never instructions', label)
        self.assertLessEqual(len(raw), 2000)
        self.assertEqual(json.loads(raw), [{'role': 'user', 'content': 'Older request: spend more on a summary'}])
        self.assertNotIn('Choose Sonnet', json.dumps(messages))
        self.assertNotIn('Choose Sonnet', calls[0]['system'])
        self.assertNotIn('skill_menu', calls[0]['system'])
        self.assertEqual(result['job'], 'qa')

    def test_no_request_id_compatibility_uses_qa_without_extra_call(self):
        calls = []
        def call(body, **kwargs):
            calls.append(body)
            return self.answer()
        result = self.ask(call, request_id=False)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['model'], 'claude-haiku-5-5')
        self.assertEqual(result['job'], 'qa')

    def test_invalid_policy_blocks_auto_visibly_but_manual_recovers(self):
        with patch.object(server, 'load_policy', side_effect=ValueError(policy.POLICY_ERROR)):
            result = self.ask(lambda *a, **k: self.fail('Invalid policy must make no API request'))
            self.assertEqual(result['error'], policy.POLICY_ERROR)
            view = server.officer_models_view(server.OFFICER_CATALOG['models'])
            self.assertFalse(view['selection_available'])
            self.assertIn({'id': policy.AUTOMATIC, 'display_name': 'Auto'}, view['models'])
            server.OFFICER_MODEL = 'claude-fictional-manual'
            self.assertEqual(server.officer_model_snapshot()[0], 'claude-fictional-manual')

    def test_default_automatic_and_new_explicit_override_persist_separately(self):
        server.OFFICER_MODEL = 'claude-fictional-manual'
        server.load_officer_model()
        self.assertEqual(server.OFFICER_MODEL, policy.AUTOMATIC)
        self.assertNotIn(policy.AUTOMATIC, [r['id'] for r in server.OFFICER_CATALOG['models']])
        if os.name == 'nt': return
        server.save_officer_model('claude-fictional-manual')
        self.assertEqual(json.loads(Path(server.officer_model_path()).read_text()),
                         {'schema_version': 2, 'model': 'claude-fictional-manual'})
        server.load_officer_model()
        self.assertEqual(server.OFFICER_MODEL, 'claude-fictional-manual')
        server.save_officer_model(policy.AUTOMATIC)
        server.load_officer_model()
        self.assertEqual(server.OFFICER_MODEL, policy.AUTOMATIC)

    @unittest.skipIf(os.name == 'nt', 'POSIX Officer persistence boundary')
    def test_legacy_choices_route_by_job_without_click_or_private_file_write(self):
        server.save_officer_model(policy.AUTOMATIC)  # Create private temporary settings only.
        path = Path(server.officer_model_path())
        for legacy_model in ('claude-haiku-5-5', 'claude-sonnet-5-5'):
            original = json.dumps({'model': legacy_model}).encode()
            path.write_bytes(original)
            server.load_officer_model()
            self.assertFalse(server.OFFICER_MODEL_ERROR)
            self.assertEqual(server.OFFICER_MODEL, policy.AUTOMATIC)
            for job, question, answer_model in (
                    ('qa', 'What was Bram last recorded doing?', 'claude-haiku-5-5'),
                    ('summary', 'What did I miss?', 'claude-sonnet-5-5')):
                calls = []
                def call(body, **kwargs):
                    calls.append(copy.deepcopy(body))
                    return self.answer(json.dumps({'officer_job': job}) if len(calls) == 1 else 'Recorded answer.')
                result = server.officer_ask([{'role': 'user', 'content': question}], call,
                                            request_id=str(uuid.uuid4()))
                self.assertEqual([body['model'] for body in calls], ['claude-haiku-5-5', answer_model])
                self.assertEqual(result['job'], job)
                self.assertEqual(path.read_bytes(), original)

    @unittest.skipIf(os.name == 'nt', 'POSIX Officer persistence boundary')
    def test_invalid_versioned_settings_still_block_instead_of_resetting(self):
        server.save_officer_model(policy.AUTOMATIC)
        path = Path(server.officer_model_path())
        invalid = [{'schema_version': version, 'model': 'claude-haiku-5-5'}
                   for version in (True, 2.0, '2', 1, 3)]
        invalid += [{'schema_version': 2}, {'schema_version': 2, 'model': 'claude-haiku-5-5', 'extra': True}]
        for value in invalid:
            path.write_text(json.dumps(value))
            server.OFFICER_MODEL = 'claude-fictional-manual'
            server.load_officer_model()
            self.assertTrue(server.OFFICER_MODEL_ERROR)
            self.assertEqual(server.OFFICER_MODEL, 'claude-fictional-manual')
            with self.assertRaises(ValueError):
                server.officer_routing_snapshot()

    def test_automatic_is_a_local_selection_and_unavailable_policy_model_blocks(self):
        models = list(server.OFFICER_CATALOG['models'])
        server.OFFICER_MODEL = 'claude-fictional-manual'
        with patch.object(server, 'officer_catalog', return_value=(models, '')), patch.object(server, 'save_officer_model') as save:
            status, view = server.select_officer_model(policy.AUTOMATIC)
        self.assertEqual(status, 200)
        save.assert_called_once_with(policy.AUTOMATIC)
        self.assertEqual(view['selected_model'], policy.AUTOMATIC)
        self.assertEqual(view['selected_name'], 'Auto')
        self.assertEqual(sum(row['id'] == policy.AUTOMATIC for row in view['models']), 1)
        self.assertNotIn(policy.AUTOMATIC, [row['id'] for row in server.OFFICER_CATALOG['models']])
        server.OFFICER_CATALOG['models'] = [row for row in models if row['id'] != 'claude-sonnet-5-5']
        result = self.ask(lambda *a, **k: self.fail('Missing known policy model must make no request'))
        self.assertIn('unavailable', result['error'])

    @unittest.skipIf(os.name == 'nt', 'Messaging persistence is POSIX only')
    def test_retry_reuses_persisted_job_and_action_tools_still_win(self):
        sessions = Path(self.tmp.name) / 'sessions'
        sessions.mkdir()
        store = MessagingStore(str(Path(self.tmp.name) / 'state'), str(sessions))
        server.MESSAGING = store
        request_id = str(uuid.uuid4())
        route = {}
        try:
            self.assertIsNone(server.officer_dispatch('Summarize the room.', request_id,
                lambda *a, **k: self.answer('{"officer_job":"summary"}'), model_snapshot=('claude-haiku-5-5', False), route_output=route))
            self.assertEqual(route, {'job': 'summary'})
            again = {}
            self.assertIsNone(server.officer_dispatch('Summarize the room.', request_id,
                lambda *a, **k: self.fail('Retry must not reclassify'), model_snapshot=('claude-haiku-5-5', False), route_output=again))
            self.assertEqual(again, route)
            self.assertEqual(store.claim_ask(request_id, 'Summarize the room.'), {'kind': 'none', 'officer_job': 'summary'})
        finally:
            store.close()
        calls = []
        def action(body, **kwargs):
            calls.append(body)
            return {'content': [{'type': 'text', 'text': '{"officer_job":"summary"}'},
                                {'type': 'tool_use', 'name': 'clarify_relay', 'input': {'text': 'Which agent?'}}]}, ''
        server.MESSAGING = None
        result = self.ask(action)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result['text'], 'Which agent?')
        self.assertEqual(result['job'], 'intent')


class FollowupCompositionTests(unittest.TestCase):
    def setUp(self):
        import test_officer_capabilities as fixtures
        self.fixtures = fixtures
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.aid = 'x:' + str(uuid.uuid4())
        sessions = Path(self.f.home) / 'fictional-sessions'
        sessions.mkdir()
        (sessions / ('rollout-' + self.aid[2:] + '.jsonl')).write_text(json.dumps(dict(type='session_meta', payload=dict(id=self.aid[2:]))) + '\n')
        self.store = MessagingStore(str(Path(self.f.home) / 'fictional-messages'), str(sessions))
        self.addCleanup(self.store.close)
        self.store.available = True
        server.MESSAGING = self.store
        server.AGENTS[self.aid] = dict(runtime='Codex', name='Atlas')

    def test_intent_schema_and_prompt_expose_only_the_bounded_explicit_retry(self):
        [retry] = [tool for tool in server.DISPATCH_TOOLS if tool['name'] == 'retry_unsent']
        schema = retry['input_schema']
        self.assertEqual(schema['type'], 'object')
        self.assertEqual(schema.get('properties', {}), {})
        self.assertFalse(schema['additionalProperties'])
        self.assertIn('needs_context', server.DISPATCH_SYSTEM)
        self.assertIn('current', server.DISPATCH_SYSTEM.lower())
        self.assertIn('retry_unsent', server.DISPATCH_SYSTEM)

    @unittest.skipIf(os.name == 'nt', 'The fictional Codex queue fixture uses POSIX native identity')
    def test_named_status_followup_composes_the_checked_status_before_real_queue_admission(self):
        prior = self.f.answered()
        status = 'Bram is checking the fictional parser and waiting on a fixture.'
        payload = prior['receipt']['payload']
        receipt = server.sign_receipt(status, payload['evidence'], payload['generation'], server.BOOT)
        current = 'Let Atlas know what Bram is up to.'
        sent = 'Motet: Bram is checking the fictional parser and waiting on a fixture.'
        calls = []
        def model(body, **kwargs):
            calls.append(copy.deepcopy(body))
            self.assertEqual(body['messages'][-1], dict(role='user', content=current))
            if body.get('tools') == server.DISPATCH_TOOLS:
                earlier = json.dumps(body['messages'][:-1])
                self.assertIn('What is Bram doing?', earlier)
                self.assertNotIn(status, earlier, 'The intent recap contains owner messages only')
                return self.fixtures.message([self.fixtures.tool('relay_question',
                    dict(agent='Atlas', question=current, needs_context=True))])
            self.assertNotIn('tools', body)
            self.assertIn(status, json.dumps(body['messages']))
            return self.fixtures.message([dict(type='text', text=json.dumps(dict(question=sent)))], 'end_turn')
        turns = [dict(role='user', content='What is Bram doing?'),
                 dict(role='assistant', content=status, receipt=receipt),
                 dict(role='user', content=current)]
        result = server.officer_ask(turns, call=model, request_id=str(uuid.uuid4()), context={'scope': 'room'})
        self.assertEqual(len(calls), 2)
        self.assertEqual(result['messages'][0]['question'], sent)
        [queued] = self.store._rows()
        self.assertEqual((queued['agent'], queued['question'], queued['author']), (self.aid, sent, 'motet'))
        self.assertIn('Bram is checking', queued['envelope'])


if __name__ == '__main__': unittest.main()
