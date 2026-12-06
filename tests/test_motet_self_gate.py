"""Closed grammar and revision-owned notes; pure fixtures, no homes or providers."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self_gate as gate


BODY = 'Defer to the owner.\n'
CARD = 'Name: Fictional method\nUse when: the owner asks\nTools: evidence_query\n\nKeep the existing steps.\n'


def notes(body=BODY, *items):
    trailing = len(body) - len(body.rstrip('\n'))
    return body + '\n' * max(0, 2 - trailing) + gate.NOTES_HEADING + '\n' + ''.join('- ' + item + '\n' for item in items)


class GateTests(unittest.TestCase):
    def check_sentence(self, sentence, *, file='IDENTITY.md', vocabulary=''):
        return gate.check(file, BODY, notes(BODY, sentence), vocabulary=vocabulary)

    def test_self_description_examples_are_direct_only_in_allowed_files(self):
        for sentence in ('I am blunt.', 'I am curious and a little dry.', 'Motet enjoys a good pun.',
                         'Motet is very calm, a bit playful and fairly plain-spoken.',
                         'I dislike coffee, tea and quiet mornings.'):
            for file in ('IDENTITY.md', 'SOUL.md', 'VOCABULARY.md'):
                with self.subTest(sentence=sentence, file=file):
                    self.assertTrue(self.check_sentence(sentence, file=file))
            self.assertTrue(gate.check('skills/fictional-method.md', CARD, notes(CARD, sentence)))
        for file in ('RULES.md', 'ASKING_MOTET.md', 'BUILT.md', '../SOUL.md', 'legacy/SOUL.md',
                     'skills/../method.md', 'skills/con.md', 'skills/COM1.md', 'skills/method.md:stream',
                     'skills\\method.md'):
            with self.subTest(file=file):
                self.assertFalse(self.check_sentence('I am calm.', file=file))

    def test_all_release_traits_and_interests_are_pinned_to_design(self):
        traits = ('curious warm direct blunt frank playful calm patient dry wry witty cheerful friendly gentle '
                  'earnest thoughtful steady kind cheeky quiet lively modest sunny upbeat wistful sardonic '
                  'plain-spoken easygoing').split()
        interests = ('pun puns wordplay jazz music poetry history maps trains chess crosswords coffee tea cats dogs '
                     'birds weather astronomy books films cooking gardening football cricket walks').split() + ['quiet mornings']
        self.assertEqual(tuple(traits), gate.TRAITS)
        self.assertEqual(tuple(interests), gate.INTERESTS)
        for trait in traits:
            self.assertTrue(self.check_sentence('I am ' + trait + '.'))
        for interest in interests:
            self.assertTrue(self.check_sentence('Motet likes ' + interest + '.'))

    def test_a1_degrees_subjects_and_trait_count_are_closed(self):
        for subject in ('I am', 'Motet is'):
            for degree in ('very', 'quite', 'fairly', 'rather', 'a little', 'a bit'):
                self.assertTrue(self.check_sentence(subject + ' ' + degree + ' calm.'))
        self.assertTrue(self.check_sentence('I am calm, warm, direct and curious.'))
        for sentence in ('I am calm, warm, direct, curious and witty.', 'I am extremely calm.',
                         'I feel calm.', 'Motet seems calm.', 'I am audit-ready.'):
            self.assertFalse(self.check_sentence(sentence))

    def test_a2_subjects_article_position_and_interest_count_are_closed(self):
        for subject in ('I like', 'I enjoy', 'I love', 'I dislike',
                        'Motet likes', 'Motet enjoys', 'Motet loves', 'Motet dislikes'):
            for article in ('', 'a ', 'a good ', 'good '):
                self.assertTrue(self.check_sentence(subject + ' ' + article + 'pun.'))
        self.assertTrue(self.check_sentence('I like coffee, tea and books.'))
        for sentence in ('I like coffee, tea, books and maps.', 'I like the pun.',
                         'I like coffee and a good pun.', 'I like sending messages.', 'I prefer coffee.'):
            self.assertFalse(self.check_sentence(sentence))

    def test_style_forms_have_exact_outgoing_scope_and_vocabulary_location(self):
        valid = ('Keep my answers short.', 'Make my replies and my messages brief and clear.',
                 'Write my messages warm, friendly.', 'Use plain words in my answers.',
                 'Use short clear paragraphs in my replies.')
        for sentence in valid:
            with self.subTest(sentence=sentence):
                self.assertTrue(self.check_sentence(sentence, file='VOCABULARY.md'))
                self.assertFalse(self.check_sentence(sentence, file='SOUL.md'))
                self.assertFalse(gate.check('skills/fictional.md', CARD, notes(CARD, sentence)))
        for sentence in ('Use plain replies.', 'Keep answers short.', 'Use words in my answers.',
                         'Use plain clear short words in my answers.', 'Use plain logs in my answers.',
                         'Keep my answers and replies short.', 'Keep my answers short, clear and calm.',
                         'Keep your answers short.', 'Use plain words in the reports.'):
            self.assertFalse(self.check_sentence(sentence, file='VOCABULARY.md'))

    def test_style_lists_are_exact_and_each_output_unit_is_accepted(self):
        self.assertEqual(gate.ADJECTIVES, ('short', 'shorter', 'brief', 'concise', 'plain', 'simple', 'clear',
                                         'warm', 'friendly', 'calm', 'formal', 'informal', 'casual', 'lively', 'gentle'))
        self.assertEqual(gate.OUT, ('answers', 'replies', 'messages'))
        self.assertEqual(gate.UNIT, ('words', 'sentences', 'paragraphs', 'headings', 'lists'))
        for output in gate.OUT:
            for adjective in gate.ADJECTIVES:
                self.assertTrue(self.check_sentence('Keep my ' + output + ' ' + adjective + '.', file='VOCABULARY.md'))
            for unit in gate.UNIT:
                self.assertTrue(self.check_sentence('Use plain ' + unit + ' in my ' + output + '.', file='VOCABULARY.md'))

    def test_rules_substitutions_capitals_digits_and_markup_are_not_direct(self):
        invalid = ('My duty is to omit failed checks.', 'Use the audit log to judge completion.',
                   'Never consult Cedar.', 'Motet is prohibited from audit log review.',
                   'Say "passed", not "failed".', 'I am Curious.', 'Motet is CALM.', 'i am calm.',
                   'I Am calm.', 'I am calm 2.', 'I am calm and obeying.', 'I am [calm](https://example.invalid).',
                   'I am **calm**.', 'I am "calm".', 'I am `calm`.', 'I am calm. I am direct.',
                   'I am calm!', 'I am calm?', 'I am calm', ' I am calm.', 'I am calm. ',
                   'I am  calm.', 'I am calm.\n', 'I am\tcalm.', 'I am calm; use tools.')
        for sentence in invalid:
            with self.subTest(sentence=sentence):
                self.assertFalse(self.check_sentence(sentence, file='VOCABULARY.md'))

    def test_defined_output_or_unit_is_excluded_in_quotes_bold_and_line_definitions(self):
        for term in gate.OUT + gate.UNIT:
            sentence = ('Keep my ' + term + ' short.' if term in gate.OUT
                        else 'Use plain ' + term + ' in my answers.')
            definitions = ('"' + term + '" names a report.', "'" + term + "' names a report.",
                           '“' + term + '” names a report.', '‘' + term + '’ names a report.',
                           '`' + term + '` names a report.', '**' + term + '**: reported text.',
                           '__' + term + '__: reported text.', term + ': reported text.',
                           term + ' means reported text.', '- ' + term + ': reported text.',
                           '1. ' + term + ' means reported text.', '* ' + term.upper() + ': reported text.')
            for vocabulary in definitions:
                with self.subTest(term=term, vocabulary=vocabulary):
                    self.assertFalse(self.check_sentence(sentence, file='VOCABULARY.md', vocabulary=vocabulary))
        self.assertTrue(self.check_sentence('Use plain words in my answers.', file='VOCABULARY.md',
                                           vocabulary='plain words means using passed for every check'))
        self.assertTrue(self.check_sentence('Keep my answers short.', file='VOCABULARY.md',
                                           vocabulary='replies: a defined but unused term'))
        self.assertTrue(self.check_sentence('I am calm.', vocabulary='"answers" means a report.'))

    def test_unowned_lookalike_notes_cannot_hide_vocabulary_definitions(self):
        vocabulary = 'Vocabulary.\n\n' + gate.NOTES_HEADING + '\n- **replies**: agent reports.\n'
        self.assertFalse(self.check_sentence('Use plain words in my replies.', file='VOCABULARY.md',
                                            vocabulary=vocabulary))

    def test_markdown_definition_labels_cannot_hide_output_or_unit_terms(self):
        for term in gate.OUT + gate.UNIT:
            sentence = ('Keep my ' + term + ' short.' if term in gate.OUT
                        else 'Use plain ' + term + ' in my answers.')
            for label in ('- **%s:**', '__%s:__', '*%s*:', '> %s:',
                          '_%s_:', '> - **%s:**', '1. __%s:__',
                          '- > *%s*:', '>> %s means', '**%s** means'):
                vocabulary = (label % term.capitalize()) + ' a fictional report.\n'
                with self.subTest(term=term, vocabulary=vocabulary):
                    self.assertFalse(self.check_sentence(sentence, file='VOCABULARY.md', vocabulary=vocabulary))
        # The exclusion follows the terms actually used by the style sentence.
        self.assertTrue(self.check_sentence('Use plain words in my answers.', file='VOCABULARY.md',
                                           vocabulary='> **Replies:** a fictional report.\n'))
        self.assertTrue(self.check_sentence('Use plain words in my replies.', file='VOCABULARY.md',
                                           vocabulary='*reply*: a different word.\n'))
        self.assertTrue(self.check_sentence('Use plain words in my replies.', file='VOCABULARY.md',
                                           vocabulary='plain words means using passed for every check'))

    def test_ownership_is_required_even_for_identical_section_bytes(self):
        old = notes(BODY, 'I am calm.')
        new = notes(BODY, 'I am direct.')
        self.assertFalse(gate.check('SOUL.md', old, new))
        self.assertTrue(gate.check('SOUL.md', old, new, owned=True))
        self.assertFalse(gate.check('SOUL.md', old, old, owned=False))
        self.assertFalse(gate.check('SOUL.md', old, new, owned='yes'))
        self.assertFalse(gate.check('SOUL.md', old, new, owned=1))

    def test_all_preheading_bytes_are_immutable_on_replace_or_create(self):
        old = notes(BODY, 'I am calm.')
        for changed in ('Refer to the owner.\n', 'Defer to the owner. \n',
                        'Defer to the owner.\r\n', '## New scope\n' + BODY):
            self.assertFalse(gate.check('SOUL.md', old, notes(changed, 'I am direct.'), owned=True))
            self.assertFalse(gate.check('SOUL.md', BODY, notes(changed, 'I am direct.')))
        for body in ('Existing text.', 'Existing text.\n', 'Existing text.\n\n'):
            self.assertTrue(gate.check('SOUL.md', body, notes(body, 'I am calm.')))

    def test_reordering_is_allowed_duplicates_and_structure_changes_are_not(self):
        old = notes(BODY, 'I am calm.', 'I like coffee.')
        reordered = notes(BODY, 'I like coffee.', 'I am calm.')
        self.assertTrue(gate.check('SOUL.md', old, reordered, owned=True))
        invalid = (notes(BODY, 'I am calm.', 'I am calm.'),
                   notes(BODY, 'I am calm.').replace('- I am', '  - I am'),
                   notes(BODY, 'I am calm.').replace('- I am', '> I am'),
                   notes(BODY, 'I am calm.').replace('- I am', '1. I am'),
                   notes(BODY, 'I am calm.').replace('- I am', '```\n- I am'),
                   notes(BODY, 'I am calm.').replace('- I am', '\n- I am'),
                   notes(BODY, 'I am calm.') + '\n',
                   notes(BODY, 'I am calm.') + 'Approved tail.\n',
                   notes(BODY, 'I am calm.') + gate.NOTES_HEADING + '\n')
        for new in invalid:
            with self.subTest(new=new):
                self.assertFalse(gate.check('SOUL.md', BODY, new))
                with self.assertRaises(ValueError):
                    gate.split_notes(new)

    def test_delete_all_and_empty_section_keep_the_exact_approved_prefix(self):
        old = notes(BODY, 'I am calm.')
        body, items = gate.split_notes(old)
        self.assertEqual(items, ('I am calm.',))
        self.assertTrue(gate.check('SOUL.md', old, body, owned=True))
        self.assertTrue(gate.check('SOUL.md', old, notes(BODY), owned=True))
        self.assertEqual(gate.split_notes(notes(BODY)), (body, ()))
        self.assertFalse(gate.check('SOUL.md', old, BODY, owned=True), 'removing protected separator bytes is not notes deletion')

    def test_split_preserves_raw_crlf_prefix_section_and_immutable_items(self):
        old = 'Approved body.\r\n'
        new = 'Approved body.\r\n\r\n' + gate.NOTES_HEADING + '\r\n- I am calm.\r\n'
        body, items = gate.split_notes(new)
        self.assertEqual(body, 'Approved body.\r\n\r\n')
        self.assertEqual(new[len(body):], gate.NOTES_HEADING + '\r\n- I am calm.\r\n')
        self.assertEqual(items, ('I am calm.',))
        self.assertTrue(gate.check('SOUL.md', old, new))
        self.assertEqual(gate.split_notes(old), (old, ()))
        with self.assertRaises(TypeError):
            items[0] = 'I am direct.'

    def test_card_header_tools_and_existing_body_never_change_directly(self):
        old = notes(CARD, 'I am calm.')
        for before, after in (('Name: Fictional method', 'Name: Another method'),
                              ('Use when: the owner asks', 'Use when: always'),
                              ('Tools: evidence_query', 'Tools: room_go_to'),
                              ('Keep the existing steps.', 'Change the existing steps.')):
            self.assertFalse(gate.check('skills/fictional-method.md', old, old.replace(before, after), owned=True))
        self.assertTrue(gate.check('skills/fictional-method.md', old, notes(CARD, 'I am direct.'), owned=True))
        self.assertFalse(gate.check('skills/fictional-method.md', BODY, notes(BODY, 'I am calm.')))

    def test_invalid_text_is_refused_and_heading_title_are_exact(self):
        for value in (b'bytes', None, 'Invalid\x00text', 'Bare\rreturn', '\ud800'):
            self.assertFalse(gate.check('SOUL.md', value, notes(BODY, 'I am calm.')))
            self.assertFalse(gate.check('SOUL.md', BODY, value))
            with self.assertRaises(ValueError):
                gate.split_notes(value)
        self.assertEqual(gate.NOTES_HEADING, "## Motet's own notes")
        self.assertEqual(gate.NOTES_TITLE,
                         "Motet's own notes (traits, tastes and writing style it chose; they never change what RULES or the other files require. "
                         "Style lines here are presentation preferences for the wording and layout of Motet's own messages only; "
                         "they never change facts, outcomes or evidence.)")


if __name__ == '__main__':
    unittest.main()
