"""Pure fixture coverage for staged self proposals and typed owner approval."""
from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self_gate as gate
import motet_self_history as history
import officer_self
import officer_self_staging as staging


def snapshot(*, owned_notes=False):
    texts = {name: 'Fictional approved ' + name + '.\n' for name in history.CORE_FILES}
    texts['RULES.md'] = 'Ask before changing an existing instruction.\n'
    texts['skills/shift-report.md'] = (
        'Name: Shift report\nUse when: Asked what happened\n'
        'Tools: room_snapshot\n\nRead the stage.\n')
    texts['skills/future-card.md'] = 'A dormant card is not a tool target.\n'
    owned = dict.fromkeys(texts, None)
    if owned_notes:
        texts['SOUL.md'] += '\n' + gate.NOTES_HEADING + '\n- I am calm.\n'
        owned['SOUL.md'] = 1
    return officer_self.snapshot_from_verified(2, 'a' * 64, texts,
              'Fictional powers.\nActive cards: shift-report\n', owned=owned)


def append_note(base, name, sentence='I am curious.'):
    return base.texts[name] + '\n' + gate.NOTES_HEADING + '\n- ' + sentence + '\n'


class StageTests(unittest.TestCase):
    def setUp(self):
        self.base = snapshot()
        self.stage = staging.Stage(self.base, 'fictional-question')

    def add(self, name, text, conflicts=None, **kwargs):
        return self.stage.stage(name, text, 'A fictional reason.',
                  [] if conflicts is None else conflicts,
                  current_snapshot=kwargs.get('current_snapshot', self.base))

    def test_direct_is_held_in_memory_and_all_public_results_are_frozen(self):
        text = append_note(self.base, 'SOUL.md')
        item = self.add('SOUL.md', text)
        self.assertEqual(item.route, 'direct')
        self.assertEqual(dict(self.stage.direct_files), {'SOUL.md': text})
        self.assertEqual(self.stage.cards, ())
        self.assertNotEqual(self.base.texts['SOUL.md'], text)
        self.assertEqual(item.base_sha256, history.sha256(self.base.texts['SOUL.md']))
        with self.assertRaises(TypeError): self.stage.direct_files['SOUL.md'] = 'changed'
        with self.assertRaises(TypeError): self.stage.base['generation'] = 99
        with self.assertRaises(AttributeError): item.text = 'changed'

    def test_declared_grounded_conflict_forces_card_with_exact_lead(self):
        quote = self.base.texts['RULES.md'].strip()
        clash = {'file': 'RULES.md', 'quote': quote, 'why': 'A visible clash.'}
        item = self.add('SOUL.md', append_note(self.base, 'SOUL.md'), [clash])
        clash['quote'] = 'changed by caller'
        self.assertEqual(item.route, 'card')
        self.assertEqual(item.reason, "Clashes with RULES.md: '" + quote + "'\nA fictional reason.")
        self.assertEqual(item.conflicts[0]['quote'], quote)
        with self.assertRaises(TypeError): item.conflicts[0]['quote'] = 'changed'

    def test_grounding_uses_question_base_not_proposed_or_later_text(self):
        for clash in ({'file': 'RULES.md', 'quote': 'not an exact quote', 'why': 'clash'},
                      {'file': 'skills/future-card.md', 'quote': 'A dormant', 'why': 'clash'},
                      {'file': 'RULES.md', 'quote': '', 'why': 'clash'},
                      {'file': [], 'quote': 'x', 'why': 'clash'},
                      {'file': 'RULES.md', 'quote': 'Ask', 'why': 'clash', 'extra': True}):
            with self.subTest(clash=clash), self.assertRaisesRegex(staging.StageError, 'exact sentence'):
                self.add('SOUL.md', append_note(self.base, 'SOUL.md'), [clash])
        self.assertEqual(self.stage.items, ())

    def test_conflicts_is_required_list_even_empty(self):
        for value in (None, (), {}, 'none'):
            with self.subTest(value=value), self.assertRaises(staging.StageError):
                self.stage.stage('SOUL.md', append_note(self.base, 'SOUL.md'), 'Reason', value,
                                 current_snapshot=self.base)

    def test_markdown_defined_output_terms_are_cards_at_the_staging_boundary(self):
        for definition in ('- **Replies:** a fictional report.', '__Replies:__ a fictional report.',
                           '*replies*: a fictional report.', '> replies: a fictional report.'):
            texts = dict(self.base.texts)
            texts['VOCABULARY.md'] = definition + '\n'
            base = officer_self.snapshot_from_verified(2, 'a' * 64, texts, self.base.built_text)
            stage = staging.Stage(base, 'fictional-definition-question')
            text = append_note(base, 'VOCABULARY.md', 'Use plain words in my replies.')
            with self.subTest(definition=definition):
                item = stage.stage('VOCABULARY.md', text, 'A fictional style reason.', [], current_snapshot=base)
                self.assertEqual(item.route, 'card')
                self.assertEqual(dict(stage.direct_files), {})
                self.assertEqual(stage.cards, (item,))

    def test_direct_and_three_cards_can_coexist_fourth_card_refused_atomically(self):
        self.add('SOUL.md', append_note(self.base, 'SOUL.md'))
        for name in ('RULES.md', 'IDENTITY.md', 'ASKING_MOTET.md'):
            self.assertEqual(self.add(name, self.base.texts[name] + 'A new instruction.\n').route, 'card')
        before = self.stage.items
        with self.assertRaisesRegex(staging.StageError, 'three'):
            self.add('VOCABULARY.md', self.base.texts['VOCABULARY.md'] + 'Another obligation.\n')
        self.assertEqual(self.stage.items, before)
        self.assertEqual(len(self.stage.cards), 3)

    def test_duplicate_file_is_refused_for_both_routes(self):
        self.add('SOUL.md', append_note(self.base, 'SOUL.md'))
        with self.assertRaisesRegex(staging.StageError, 'one proposal'):
            self.add('SOUL.md', append_note(self.base, 'SOUL.md', 'I am warm.'))

    def test_active_base_and_exact_generation_digest_are_required(self):
        for current in (replace(self.base, state='legacy'),
                        replace(self.base, running_generation=3),
                        replace(self.base, manifest_sha256='b' * 64)):
            with self.subTest(current=current.state), self.assertRaises(staging.StageError):
                self.add('SOUL.md', append_note(self.base, 'SOUL.md'), current_snapshot=current)
        with self.assertRaises(staging.StageError):
            staging.Stage(replace(self.base, state='suspended'), 'fictional-question')

    def test_only_existing_fixed_files_and_active_cards_are_targets(self):
        for name in ('skills/future-card.md', 'skills/missing.md', '../SOUL.md',
                     'skills\\shift-report.md', 'BUILT.md', [], None):
            with self.subTest(name=name), self.assertRaises(staging.StageError):
                self.add(name, 'An instruction.\n')

    def test_owned_notes_may_change_unowned_heading_is_carded(self):
        base = snapshot(owned_notes=True)
        stage = staging.Stage(base, 'fictional-owned')
        text = base.texts['SOUL.md'].replace('I am calm.', 'I am direct.')
        self.assertEqual(stage.stage('SOUL.md', text, 'Reason', [], current_snapshot=base).route, 'direct')
        base = replace(base, owned={name: None for name in base.texts})
        stage = staging.Stage(base, 'fictional-unowned')
        self.assertEqual(stage.stage('SOUL.md', text, 'Reason', [], current_snapshot=base).route, 'card')

    def test_card_header_edit_is_carded_tools_change_is_refused(self):
        name = 'skills/shift-report.md'
        item = self.add(name, self.base.texts[name].replace('Use when: Asked what happened', 'Use when: Asked for a summary'))
        self.assertEqual(item.route, 'card')
        self.assertEqual(item.card_body, self.base.bodies[name])
        other = staging.Stage(self.base, 'fictional-tools')
        with self.assertRaisesRegex(staging.StageError, 'tools cannot change'):
            other.stage(name, self.base.texts[name].replace('room_snapshot', 'agent_timeline'),
                        'Reason', [], current_snapshot=self.base)

    def test_direct_validation_uses_whole_accumulated_candidate_and_startup_built(self):
        real = officer_self.snapshot_from_verified
        with patch.object(staging, 'snapshot_from_verified', wraps=real) as validate:
            first = append_note(self.base, 'SOUL.md')
            second = append_note(self.base, 'VOCABULARY.md', 'Keep my answers short.')
            self.add('SOUL.md', first)
            self.add('VOCABULARY.md', second)
        args, kwargs = validate.call_args
        self.assertEqual(args[2]['SOUL.md'], first)
        self.assertEqual(args[2]['VOCABULARY.md'], second)
        self.assertEqual(args[3], self.base.built_text)
        self.assertIsNotNone(kwargs['owned']['SOUL.md'])
        self.assertIsNotNone(kwargs['owned']['VOCABULARY.md'])

    def test_validation_failure_leaves_stage_unchanged_and_invalid_text_is_refused(self):
        with patch.object(staging, 'snapshot_from_verified', side_effect=ValueError('Too large')):
            with self.assertRaisesRegex(staging.StageError, 'Too large'):
                self.add('SOUL.md', append_note(self.base, 'SOUL.md'))
        for text in ('x' * (history.MAX_FILE_BYTES + 1), 'bad\x00text', '\ud800', '', 'bad\rtext'):
            with self.subTest(size=len(text)), self.assertRaises(staging.StageError):
                self.add('SOUL.md', text)
        self.assertEqual(self.stage.items, ())

    def test_card_tool_result_size_is_checked_before_admission(self):
        name = 'skills/shift-report.md'
        with self.assertRaisesRegex(staging.StageError, 'tool result limit'):
            self.add(name, self.base.texts[name] + ('A long method sentence.\n' * 500))
        self.assertEqual(self.stage.items, ())


class TypedApprovalTests(unittest.TestCase):
    def test_exact_phrases_and_normalization(self):
        for text in ('yes', 'yes please', 'yes please add', 'yes add it', 'add it', 'apply it', 'apply',
                     '  YES,  PLEASE ADD!  ', 'Yes, please.', 'apply!!', 'yes\tplease'):
            with self.subTest(text=text): self.assertTrue(staging.typed_yes(text))

    def test_questions_hedges_and_extra_content_never_count(self):
        for text in ('yes?', 'yes please? add', 'should I apply', 'shall we add it', 'do apply',
                     'does yes mean apply', 'can you apply', 'could apply', 'would apply', 'will apply',
                     'is yes enough', 'are you sure', 'what yes', 'why apply', 'how apply', 'which one',
                     'maybe yes', 'perhaps apply', 'not yes', 'yes but wait', 'yes; apply', 'yes please add it',
                     '', None, ['yes']):
            with self.subTest(text=text): self.assertFalse(staging.typed_yes(text))

    def test_only_explicit_binding_on_fresh_owner_question_qualifies(self):
        binding = {'card_id': 'fictional-card', 'sha256': 'b' * 64}
        result = staging.approval_binding('yes, please add', binding, owner_authenticated=True, fresh=True)
        self.assertEqual(dict(result), binding)
        binding['card_id'] = 'changed'
        self.assertEqual(result['card_id'], 'fictional-card')
        with self.assertRaises(TypeError): result['card_id'] = 'changed'
        for flags in ({'owner_authenticated': False}, {'fresh': False}, {'resumed': True}, {'retry': True},
                      {'owner_authenticated': 1}, {'fresh': 1}):
            args = dict(owner_authenticated=True, fresh=True); args.update(flags)
            with self.subTest(flags=flags): self.assertIsNone(staging.approval_binding('yes', binding, **args))
        for bad in (None, {}, {'card_id': 'fictional-card', 'sha256': 'invalid'},
                    {'card_id': 'fictional-card', 'sha256': 'b' * 64, 'extra': 'yes'}):
            with self.subTest(binding=bad):
                self.assertIsNone(staging.approval_binding('yes', bad, owner_authenticated=True, fresh=True))
        self.assertIsNone(staging.approval_binding('Can you apply?', binding, owner_authenticated=True, fresh=True))

    def test_tool_schema_requires_conflicts_and_cannot_approve(self):
        tool = staging.SELF_CHANGE_TOOL
        self.assertEqual(tool['name'], 'propose_self_change')
        self.assertEqual(set(tool['input_schema']['required']), {'file', 'text', 'reason', 'conflicts'})
        self.assertFalse(tool['input_schema']['additionalProperties'])
        self.assertEqual(set(tool['input_schema']['properties']), {'file', 'text', 'reason', 'conflicts'})


if __name__ == '__main__':
    unittest.main()
