"""The rendered prompt follows the current conversation contract, including old self text."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_instructions as instructions
import officer_prompt as prompt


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


if __name__ == '__main__':
    unittest.main()
