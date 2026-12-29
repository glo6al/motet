#!/usr/bin/env python3
"""Every tests/test_*.py file is run by a step of the GitHub workflow, or is exempt here with its reason."""
from pathlib import Path
import re
import shlex
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'tests.yml'

# A file named here is run by no step on purpose. Each entry carries its reason; an entry for a file that is gone,
# or that a step runs after all, fails the check below.
EXEMPT = {}

# What counts as running a file: a command in a step's run, in one of three forms, quoted or not,
#   python tests/test_x.py                                (or ./tests/test_x.py, python3, after VAR=value)
#   python -m unittest discover -s tests -p test_x.py    (discovery in the root tests folder, one exact file)
#   python -c "...runpy.run_path('tests/test_x.py', run_name='__main__')..."   (run as its own main)
# Anything else names nothing: an echo, a variable's value, a comment, discovery elsewhere, a glob, and every
# command of a step that a constant condition switches off.
PYTHONS = {'python', 'python3'}
FILE = re.compile(r'test_[\w-]*\.py')
ROOT_TESTS = {'tests', './tests', 'tests/', './tests/'}
RUN_PATH = re.compile(r"""runpy\.run_path\(\s*(['"])(?:\./)?tests/(test_[\w-]*\.py)\1\s*,\s*run_name\s*=\s*(['"])__main__\3\s*\)""")
KEYWORDS = {'if', 'then', 'else', 'elif', 'do', 'while', 'until', '!', '{', '}', '(', ')', 'time'}
SEPARATORS = {';', '&&', '||', '|', '&', '(', ')', ';;'}


def steps(text):
    """Each step of the workflow as ``(condition, run)``: its ``if`` (None without one) and its run text."""
    lines = text.splitlines()
    found, step, indent = [], None, None
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        index += 1
        if not stripped or stripped.startswith('#'):
            continue
        if indent is None:
            if stripped == 'steps:':
                indent = -1
            continue
        here = len(line) - len(line.lstrip())
        if stripped.startswith('- ') and (indent == -1 or here == indent):
            indent = here
            step = {'if': None, 'run': ''}
            found.append(step)
            stripped, here = stripped[2:].lstrip(), here + 2
        elif here <= indent:
            step, indent = None, None if not stripped.endswith(':') else indent
            continue
        if step is None:
            continue
        key, _, value = stripped.partition(':')
        if key not in ('if', 'run'):
            continue
        value = value.strip()
        if value[:1] in ('|', '>'):
            block = []
            while index < len(lines) and (not lines[index].strip()
                                          or len(lines[index]) - len(lines[index].lstrip()) > here):
                block.append(lines[index].strip() if value[0] == '>' else lines[index])
                index += 1
            value = (' ' if value[0] == '>' else '\n').join(block)
        else:
            value = re.sub(r'\s+#.*$', '', value)
            if len(value) > 1 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
        step[key] = value
    return [(step['if'], step['run']) for step in found]


def switched_off(condition):
    """Whether a step's condition is false whatever runs it: ``false``, or a conjunction with a ``false`` in it."""
    if condition is None:
        return False
    expression = condition.strip()
    if expression.startswith('${{') and expression.endswith('}}'):
        expression = expression[3:-2]
    return any(part.strip().strip('()').strip() == 'false' for part in expression.split('&&'))


def commands(run):
    """The simple commands of a run text, each as its words (comments and line continuations removed)."""
    out = []
    for line in run.replace('\\\n', ' ').splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:                     # an unterminated quote: this line names nothing
            continue
        current = []
        for word in words + [';']:
            if word in SEPARATORS:
                if current:
                    out.append(current)
                current = []
            elif current or word not in KEYWORDS:
                current.append(word)
    return out


def ran(words):
    """The root test file this command runs, or None."""
    while words and re.fullmatch(r'[A-Za-z_]\w*=.*', words[0]):
        words = words[1:]
    if len(words) < 2 or Path(words[0]).name not in PYTHONS:
        return None
    rest = words[1:]
    if '-c' in rest[:-1]:
        found = RUN_PATH.search(rest[rest.index('-c') + 1])
        return found.group(2) if found else None
    if rest[0] != '-m':
        target = rest[0]
        target = target[2:] if target.startswith('./') else target
        folder, _, name = target.partition('/')
        return name if folder == 'tests' and FILE.fullmatch(name) else None
    if rest[1:3] != ['unittest', 'discover']:
        return None
    options = rest[3:]
    def option(flag):
        return options[options.index(flag) + 1] if flag in options[:-1] else None
    folder, pattern = option('-s'), option('-p')
    return pattern if folder in ROOT_TESTS and pattern and FILE.fullmatch(pattern) else None


def named(text):
    found = set()
    for condition, run in steps(text):
        if switched_off(condition):
            continue
        for words in commands(run):
            name = ran(words)
            if name:
                found.add(name)
    return found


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

    def test_the_check_counts_only_commands_that_run_a_root_test_file(self):
        sample = '\n'.join((
            'jobs:',
            '  tests:',
            '    steps:',
            '      - uses: actions/checkout@fictional',
            '      - run: python tests/test_fictional_one.py',
            '      - run: python -m unittest discover -s tests -p test_fictional_two.py   # its __main__ is a helper',
            '        if: ${{ !cancelled() }}',
            '      - name: A block of commands',
            '        if: ${{ !cancelled() && runner.os != \'Windows\' }}',
            '        env:',
            '          FICTIONAL: tests/test_fictional_in_env.py',
            '        run: |',
            '          python tests/test_fictional_three.py || failed+=(tests/test_fictional_three.py)',
            '          # python tests/test_fictional_comment.py',
            '          python tests/test_fictional_four.py;# python tests/test_fictional_after_semicolon.py',
            '          echo python tests/test_fictional_echo.py',
            '          LABEL=tests/test_fictional_value.py',
            '          python ./tests/test_fictional_five.py',
            '          python -m unittest discover -s tests -p \'test_fictional_six.py\'',
            '          python -m unittest discover -s other/tests -p test_fictional_other.py',
            '          python -m unittest discover -s tests -p \'test_fictional_*.py\'',
            '          python other/tests/test_fictional_other_folder.py',
            '          if [ "$RUNNER_OS" != Windows ]; then',
            '            FICTIONAL=1 python3 "tests/test_fictional_seven.py"',
            '          fi',
            '      - run: python tests/test_fictional_off.py',
            '        if: false',
            '      - name: Off for good',
            '        if: ${{ !cancelled() && false }}',
            '        run: python tests/test_fictional_also_off.py',
            '      - run: >-',
            '          python',
            '          tests/test_fictional_eight.py',
            '      - run: >-',
            '          python -u -c "import runpy; runpy.run_path(\'tests/test_fictional_nine.py\', run_name=\'__main__\')"',
            '      - run: python -c "import runpy; runpy.run_path(\'tests/test_fictional_imported.py\')"',
        ))
        self.assertEqual(named(sample), {'test_fictional_one.py', 'test_fictional_two.py', 'test_fictional_three.py',
                                         'test_fictional_four.py', 'test_fictional_five.py', 'test_fictional_six.py',
                                         'test_fictional_seven.py', 'test_fictional_eight.py',
                                         'test_fictional_nine.py'})


if __name__ == '__main__':
    unittest.main()
