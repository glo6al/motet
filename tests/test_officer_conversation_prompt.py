"""The rendered prompt follows the current conversation contract, including old self text."""
from pathlib import Path
import copy
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_instructions as instructions
import officer_prompt as prompt
import engines
import engine_mcp
import officer_conversation


class StableConversationTests(unittest.TestCase):
    def snapshot(self):
        return dict(version=dict(store='fictional-private-store', erasure=4), digest='old', entries=[
            dict(id='exchange-one', request_id='request-one', question='What passed?', answer='The parser passed.',
                 started_at=1, updated_at=2, actions=[dict(kind='message', request_id='message-one',
                 agent='x:fictional', action=None, name='Atlas', text='Check the parser.',
                 outcome='queued', observed_at='earlier')])])

    def test_delivery_fields_and_new_exchanges_are_not_conversation_erasure(self):
        captured = self.snapshot(); current = copy.deepcopy(captured)
        current.update(digest='new')
        current['entries'][0].update(started_at=3, updated_at=4, state='answered')
        current['entries'][0]['actions'][0].update(outcome='answered', observed_at='later', observation_status='recorded')
        current['entries'].append(dict(id='exchange-two', request_id='request-two',
            question='Another question.', answer='Another answer.', actions=[]))
        self.assertTrue(officer_conversation.current(current, captured))

    def test_every_captured_exchange_and_action_identity_or_text_remains_required(self):
        captured = self.snapshot()
        for field in ('id', 'request_id', 'question', 'answer'):
            with self.subTest(exchange=field):
                current = copy.deepcopy(captured); current['entries'][0][field] = 'Changed.'
                self.assertFalse(officer_conversation.current(current, captured))
        for field in ('kind', 'request_id', 'agent', 'action', 'name', 'text'):
            with self.subTest(action=field):
                current = copy.deepcopy(captured); current['entries'][0]['actions'][0][field] = 'Changed.'
                self.assertFalse(officer_conversation.current(current, captured))
        self.assertFalse(officer_conversation.current(dict(captured, entries=[dict(captured['entries'][0], actions=[])]), captured))
        self.assertTrue(officer_conversation.current(dict(captured, entries=[]), captured))
        unavailable = dict(entries=[], version=None, digest=None)
        self.assertFalse(officer_conversation.current(unavailable, dict(captured, version=None)))

    def test_store_replacement_and_erasure_refuse_even_when_text_is_unchanged(self):
        captured = self.snapshot()
        for field in ('store', 'erasure'):
            current = copy.deepcopy(captured); current['version'][field] = 'changed'
            self.assertFalse(officer_conversation.current(current, captured))
        self.assertFalse(officer_conversation.current(dict(entries=[], version=None, digest=None), captured))
        empty = dict(entries=[], version=None, digest=None)
        self.assertTrue(officer_conversation.current(empty, empty))


class ConversationPromptTests(unittest.TestCase):
    def test_both_renderers_replace_only_the_old_shipped_routing_contract(self):
        original = instructions.BUILTIN_OFFICER_SYSTEM + instructions.CORE_AUTHORITY
        bundle = instructions.InstructionBundle(instructions.BUILTIN_PLAIN_ENGLISH, original)
        for codex in (False, True):
            rendered = prompt.render_system(bundle, {}, '{}', [], codex=codex)
            self.assertNotIn('You have no messaging tool.', rendered)
            self.assertNotIn('handled separately before this log-reading conversation', rendered)
            self.assertNotIn("still needs an explicit named recipient", rendered)
            self.assertIn('Only one messaging or control action', rendered)
            self.assertIn('If messaging tools are absent', rendered)
            self.assertIn('Never say a message was sent, steered or stopped unless the tool returned that it was', rendered)
            self.assertIn('the receipt shown by the page is the record.', rendered)
            self.assertIn('earlier', rendered.lower())
            self.assertIn('Never describe what an agent is thinking', rendered)
        self.assertEqual(bundle.system, original)

    def test_shipped_active_bundle_describes_the_actual_answering_tools(self):
        folder = Path(__file__).resolve().parents[1] / 'motet'
        catalog = json.loads((folder / 'TEMPLATE_DIGESTS.json').read_text(encoding='utf-8'))
        texts = {name: (folder / name).read_text(encoding='utf-8') for name in catalog['current']}
        built = (folder / 'BUILT.md').read_text(encoding='utf-8')
        from motet_self import _read_release
        import hashlib
        checked_catalog, built_raw, checked_built = _read_release(str(folder.parent))
        self.assertEqual(checked_catalog, catalog)
        self.assertEqual(checked_built, built)
        self.assertIn(hashlib.sha256(built_raw).hexdigest(), catalog['shipped']['BUILT.md'])
        self.assertGreaterEqual(len(catalog['shipped']['BUILT.md']), 2)
        self.assertNotIn('BUILT.md', catalog['current'], 'The release-owned power list is never an installed self file.')
        bundle = prompt.active_bundle(texts, built)
        for codex in (False, True):
            rendered = prompt.render_system(bundle, {}, '{}', [], codex=codex)
            for obsolete in ('You have no messaging tool.', 'stage-answer engine has no messaging tool',
                             'handled separately before this log-reading conversation',
                             "Motet's separate checked dispatch step", "recipient, and any steer or stop, come only"):
                self.assertNotIn(obsolete, rendered)
            for current in ('Hold one conversation', 'answering engine has messaging, steer and stop tools',
                            "only the owner's current message can start an action",
                            'at most one messaging or control action per owner message',
                            "server's receipt is the record", 'two by default, three at most',
                            '23 hours', 'A reply can end a loop, never extend or redirect it.'):
                self.assertIn(current, rendered)
        names = {tool['name'] for tool in prompt.tools_for(bundle, actions=True)}
        self.assertTrue({'relay_question', 'steer_agent', 'interrupt_agent', 'retry_unsent'} <= names)
        self.assertNotIn('merge_fix', names)

    def test_owner_text_outside_the_exact_old_contract_is_preserved(self):
        text = 'Use plain words. Ask before changing settings. Keep reserved approvals.'
        self.assertEqual(prompt.conversation_system(text), text)

    def active(self):
        return instructions.InstructionBundle('Use plain words.', 'Use plain words.', True, (), True)

    def test_action_tools_are_opt_in_copies_and_count_toward_installed_tool_limits(self):
        bundle = self.active()
        plain = prompt.tools_for(bundle, self_change=True, report_bug=True, subscription=True)
        names = {'retry_unsent', 'relay_question', 'steer_agent', 'interrupt_agent'}
        self.assertTrue(names.isdisjoint({tool['name'] for tool in plain}))
        actual = prompt.tools_for(bundle, actions=True)
        relay = next(tool for tool in actual if tool['name'] == 'relay_question')
        self.assertNotIn('needs_context', relay['input_schema']['properties'])
        self.assertTrue(names <= {tool['name'] for tool in actual})
        next(tool for tool in actual if tool['name'] == 'relay_question')['description'] = 'Local mutation.'
        self.assertNotIn('Local mutation.', json.dumps(prompt.ACTION_TOOLS))
        wire = [dict(name=tool['name'], description=tool['description'], inputSchema=tool['input_schema']) for tool in plain]
        old_size = len(json.dumps({'tools': wire}).encode('utf-8'))
        with patch.object(engine_mcp, 'LIMIT', old_size + 1):
            with self.assertRaisesRegex(ValueError, 'MCP reply limit'):
                prompt.validate_candidate({}, '', bundle=bundle)

    def test_resume_notice_is_included_in_installed_developer_argument_validation(self):
        bundle = self.active()
        base = prompt.render_system(bundle, {}, '{}', [], codex=True)
        identity = 'x' * prompt.MAX_IDENTITY_SUFFIX_BYTES
        old_size = engines.developer_arg_size(base, identity)
        self.assertGreater(len(prompt.RESUME_NOTICE.encode('utf-8')), 100)
        with patch.object(engines, 'MAX_DEVELOPER_ARG_BYTES', old_size + 1):
            with self.assertRaisesRegex(ValueError, 'Codex argument limit'):
                prompt.validate_candidate({}, '', bundle=bundle)

    def test_conversation_input_enforces_the_actual_encoded_json_byte_boundary(self):
        bundle = self.active()
        messages = [dict(role='user', content='')]
        overhead = len(json.dumps(messages, ensure_ascii=True).encode('utf-8'))
        messages[0]['content'] = 'x' * (prompt.MAX_CONVERSATION_INPUT_BYTES - overhead)
        prompt.check_request_parts(bundle, {}, '{}', [], messages=messages)
        messages[0]['content'] += 'x'
        with self.assertRaisesRegex(ValueError, 'conversation is too large'):
            prompt.check_request_parts(bundle, {}, '{}', [], messages=messages)

    def test_candidate_validation_reserves_space_for_the_bounded_conversation(self):
        bundle = self.active()
        report = prompt.validate_candidate({}, '', bundle=bundle)
        fixed = max(report['claude']['system_file_bytes'], report['api']['system_tools_bytes'], report['codex']['tools_list_bytes'])
        with patch.object(engines, 'MAX_INPUT', fixed + prompt.MAX_CONVERSATION_INPUT_BYTES - 1):
            with self.assertRaisesRegex(ValueError, 'engine input limit'):
                prompt.validate_candidate({}, '', bundle=bundle)



if __name__ == '__main__':
    unittest.main()
