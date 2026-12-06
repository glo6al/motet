"""Markdown definition exclusions are repeated by the locked writer."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self as writer
import motet_self_gate as gate
import motet_self_history as history
import officer_self
from test_motet_self_failures import fictional_home


class DefinitionWriterTests(unittest.TestCase):
    def test_markdown_defined_output_terms_are_refused_before_writer_publication(self):
        for definition in ('- **Replies:** a fictional report.', '__Replies:__ a fictional report.',
                           '*replies*: a fictional report.', '> replies: a fictional report.'):
            with self.subTest(definition=definition), fictional_home() as case:
                case.refresh('VOCABULARY.md', definition + '\n')
                case.install()
                snapshot = officer_self.load(home=str(case.home), release_root=str(case.release))
                self.assertEqual(snapshot.state, 'active', snapshot.reason)
                runtime = officer_self.Runtime(snapshot)
                text = snapshot.texts['VOCABULARY.md'] + '\n' + gate.NOTES_HEADING + '\n- Use plain words in my replies.\n'
                before = case.tree()
                with self.assertRaisesRegex(history.SelfError, 'needs an Apply card'):
                    writer.self_change('change', {'VOCABULARY.md': text}, base=snapshot, runtime=runtime,
                                       request_id='fictional-style-question', op_id='fictional-style-operation',
                                       home=str(case.home), release_root=str(case.release))
                self.assertEqual(case.tree(), before)
                self.assertIs(runtime.snapshot, snapshot)
                self.assertFalse(case.manifest(2).exists())

    def test_unrelated_markdown_definition_does_not_block_a_different_output_term(self):
        with fictional_home() as case:
            case.refresh('VOCABULARY.md', '> replies: a fictional report.\n')
            case.install()
            snapshot = officer_self.load(home=str(case.home), release_root=str(case.release))
            runtime = officer_self.Runtime(snapshot)
            text = snapshot.texts['VOCABULARY.md'] + '\n' + gate.NOTES_HEADING + '\n- Use plain words in my answers.\n'
            working = (case.root / 'VOCABULARY.md').read_bytes()
            result = writer.self_change('change', {'VOCABULARY.md': text}, base=snapshot, runtime=runtime,
                                       request_id='fictional-style-question', op_id='fictional-style-operation',
                                       home=str(case.home), release_root=str(case.release))
            self.assertTrue(result['durable'])
            self.assertEqual(runtime.snapshot.running_generation, 2)
            self.assertEqual((case.root / 'VOCABULARY.md').read_bytes(), working)


if __name__ == '__main__':
    unittest.main()
