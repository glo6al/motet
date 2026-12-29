#!/usr/bin/env python3
"""Every tests/test_*.py file is run by a step of the GitHub workflow, or is exempt here with its reason."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'tests.yml'

# A file named here is run by no step on purpose. Each entry carries its reason; an entry for a file that is gone,
# or that a step names after all, fails the check below.
EXEMPT = {}

# A file is named when a command line carries its path (python tests/test_x.py) or a discovery pattern for it
# (python -m unittest discover -s tests -p test_x.py). Comments do not count.
NAMED = re.compile(r'(?:(?<![\w./-])tests/|(?<![\w-])-p\s+)(test_[\w-]*\.py)\b')


def commands(text):
    """The workflow without its comments: whole-line comments and a comment after a command."""
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith('#'):
            continue
        lines.append(re.sub(r'\s+#.*$', '', line))
    return '\n'.join(lines)


def named(text):
    return set(NAMED.findall(commands(text)))


class WorkflowListingTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding='utf-8')
        self.files = {path.name for path in (ROOT / 'tests').glob('test_*.py')}

    def test_every_test_file_is_named_in_a_step_or_exempt_with_a_reason(self):
        missing = sorted(self.files - named(self.text) - set(EXEMPT))
        self.assertEqual(missing, [], 'Name these in a workflow step, or exempt them with a reason: '
                                      + ', '.join(missing))

    def test_every_named_test_file_exists(self):
        self.assertEqual(sorted(named(self.text) - self.files), [], 'The workflow names test files that are gone.')

    def test_every_exemption_is_current_and_has_a_reason(self):
        for name, reason in EXEMPT.items():
            with self.subTest(name=name):
                self.assertIn(name, self.files, 'An exemption for a file that is gone.')
                self.assertNotIn(name, named(self.text), 'An exemption for a file a step runs after all.')
                self.assertTrue(isinstance(reason, str) and reason.strip(), 'An exemption needs its reason.')

    def test_the_check_reads_names_as_a_step_writes_them(self):
        sample = '\n'.join((
            '      - run: python tests/test_fictional_one.py',
            '      - run: python -m unittest discover -s tests -p test_fictional_two.py   # its __main__ is a helper',
            '          check tests/test_fictional_three.py',
            '      # python tests/test_fictional_four.py is only a comment',
            '      - run: python tests/test_fictional_five.py  # not tests/test_fictional_six.py',
            '      - run: python other/tests/test_fictional_seven.py',
            '      - run: python tests/test_fictional_one_more.py',
        ))
        self.assertEqual(named(sample), {'test_fictional_one.py', 'test_fictional_two.py', 'test_fictional_three.py',
                                         'test_fictional_five.py', 'test_fictional_one_more.py'})


if __name__ == '__main__':
    unittest.main()
