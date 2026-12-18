"""The rendered prompt follows the current conversation contract, including old self text."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_instructions as instructions
import officer_prompt as prompt
import engines
import engine_mcp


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
            self.assertIn('earlier', rendered.lower())
            self.assertIn('Never describe what an agent is thinking', rendered)
        self.assertEqual(bundle.system, original)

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
