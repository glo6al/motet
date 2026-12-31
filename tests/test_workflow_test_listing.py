#!/usr/bin/env python3
"""Every tests/test_*.py file is run by a step of the GitHub workflow, or is exempt here with its reason.

The check is an allow-list that fails closed, not a reader of shell or of GitHub's expressions. A file counts only
when it is a whole line of a step's own run, in one of the exact forms below, in a step whose condition is absent or
listed here, in a job with no condition and a matrix that keeps at least one row. Any other line of a run that names
a root test file fails the check, and so does workflow structure this reader does not know.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'tests.yml'

# A file named here is run by no step on purpose. Each entry carries its reason; an entry for a file that is gone,
# or that a step runs after all, fails the check below.
EXEMPT = {}

NAME = r'(test_[A-Za-z0-9_-]*\.py)'
COMMENT = r'(?:\s+#.*)?'
# The exact command lines the workflow uses to run a root test file, each a whole line.
FORMS = (
    re.compile(r'python tests/' + NAME + r'(?: -v)?' + COMMENT),
    re.compile(r'python tests/' + NAME + r' \|\| failed\+=\(tests/(?P=name)\)'.replace('(?P=name)', r'\1')),
    re.compile(r'python -m unittest discover -s tests -p ' + NAME + COMMENT),
    re.compile(re.escape('python -u -X faulthandler -c "import faulthandler, runpy; print(\'parser checks started\', '
                         'flush=True); faulthandler.dump_traceback_later(60, repeat=True); runpy.run_path(\'tests/')
               + NAME + re.escape('\', run_name=\'__main__\')"')),
)
# A file run in parts: the line names its part first, and the file counts only when each of its parts is run exactly
# once, all in one job and under one step condition, so no part can run where another does not.
PART_FORM = re.compile(r'(?P<part>[A-Z][A-Z0-9_]*=[a-z]+) python tests/(?P<file>test_[A-Za-z0-9_-]*\.py)' + COMMENT)
PARTS = {'test_duplum_downgrade_contract.py': {'DUPLUM_CONTRACT_PART=rest', 'DUPLUM_CONTRACT_PART=generator'}}
# A step's condition, as written, under which it runs on at least one row of the matrix.
CONDITIONS = {
    None,
    "${{ !cancelled() }}",
    "${{ !cancelled() && runner.os != 'Windows' }}",
    "${{ !cancelled() && runner.os == 'macOS' }}",
    "${{ !cancelled() && runner.os == 'Windows' }}",
    "${{ !cancelled() && matrix.python == '3.9' }}",
}
JOB_CONDITIONS = {None}
SHELLS = {None, 'bash'}
# A root test file mentioned anywhere in a line: its path, or a discovery pattern naming it.
MENTION = re.compile(r'(?<![\w./-])(?:\./)?tests/test_[\w-]*\.py|-p\s*[\'"]?test_[\w-]*\.py|test_[\w-]*\.py[\'"]?\s*,')
OPENERS = {'if', 'for', 'while', 'until', 'case', 'select'}
CLOSERS = {'fi', 'done', 'esac'}
STEP_KEYS = {'name', 'if', 'run', 'shell', 'uses', 'with', 'env', 'timeout-minutes', 'id'}
JOB_KEYS = {'timeout-minutes', 'runs-on', 'strategy', 'steps', 'if', 'name', 'env', 'needs', 'permissions'}


def indent(line):
    return len(line) - len(line.lstrip(' '))


def plain(value):
    """A scalar's value without a trailing YAML comment."""
    return re.sub(r'\s+#.*$', '', value).strip()


def flow_list(value, problems, where):
    value = plain(value)
    if not (value.startswith('[') and value.endswith(']')):
        problems.append('%s: a matrix list this check does not read: %r' % (where, value))
        return []
    return [item.strip().strip('\'"') for item in value[1:-1].split(',') if item.strip()]


def matrix_rows(lines, problems, job):
    """The rows of a job's matrix: its axes crossed, less what ``exclude`` removes, with what ``include`` adds."""
    axes, exclude, include, current, base = {}, [], [], None, None
    for line in lines:
        if not line.strip() or line.strip().startswith('#'):
            continue
        base = indent(line) if base is None else base
        text = line.strip()
        if indent(line) == base:
            key, _, value = text.partition(':')
            if key in ('exclude', 'include') and not value.strip():
                current = exclude if key == 'exclude' else include
            elif key not in ('exclude', 'include') and value.strip():
                axes[key] = flow_list(value, problems, job + ' matrix ' + key)
                current = None
            else:
                problems.append('%s: a matrix entry this check does not read: %r' % (job, text))
        elif current is not None and text.startswith('- '):
            key, _, value = text[2:].partition(':')
            current.append({key.strip(): plain(value).strip('\'"')})
        elif current is not None and current and ':' in text:
            key, _, value = text.partition(':')
            current[-1][key.strip()] = plain(value).strip('\'"')
        else:
            problems.append('%s: a matrix line this check does not read: %r' % (job, text))
    rows = [{}]
    for key, values in axes.items():
        rows = [dict(row, **{key: value}) for row in rows for value in values]
    rows = [row for row in rows if not any(all(row.get(k) == v for k, v in entry.items()) for entry in exclude)]
    rows += [entry for entry in include if entry not in rows]
    return rows


def blocks(lines, start, depth):
    """The lines after ``start`` that are deeper than ``depth`` (and blank lines among them)."""
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or indent(lines[end]) > depth):
        end += 1
    return lines[start + 1:end], end


def analyse(text, parts=PARTS):
    """``(named, problems)``: the root test files the workflow runs, and every reason the check cannot be sure."""
    lines = text.splitlines()
    named, problems = set(), []
    if '\t' in text:
        problems.append('the workflow has a tab, which this check does not read')
    try:
        jobs_at = lines.index('jobs:')
    except ValueError:
        return named, ['the workflow has no top-level jobs: mapping']
    jobs_lines, _ = blocks(lines, jobs_at, 0)
    index = 0
    while index < len(jobs_lines):
        line = jobs_lines[index]
        if not line.strip() or line.strip().startswith('#'):
            index += 1
            continue
        if indent(line) != 2 or not line.strip().endswith(':'):
            problems.append('a jobs line this check does not read: %r' % line.strip())
            index += 1
            continue
        job = line.strip()[:-1]
        body, after = blocks(jobs_lines, index, 2)
        index = after
        named |= analyse_job(job, body, problems)
    parted = {item for item in named if isinstance(item, tuple)}
    named -= parted
    for name in sorted({item[0] for item in parted}):
        runs = sorted(item[1:] for item in parted if item[0] == name)
        run = sorted(part for part, _, _, _ in runs)
        if run != sorted(parts.get(name, ())):
            problems.append('%s is run in parts %s, not in every one of %s' % (name, run,
                                                                            sorted(parts.get(name, ()))))
        elif len({(job, condition) for _, job, condition, _ in runs}) != 1:
            problems.append('%s is run in parts under different jobs or conditions: %s'
                            % (name, sorted({(job, condition or '') for _, job, condition, _ in runs})))
        else:
            named.add(name)
    return named, problems


def analyse_job(job, body, problems):
    keys, at = {}, {}
    for position, line in enumerate(body):
        if line.strip() and not line.strip().startswith('#') and indent(line) == 4:
            key, _, value = line.strip().partition(':')
            keys[key], at[key] = value.strip(), position
            if key not in JOB_KEYS:
                problems.append('%s: a job key this check does not read: %s' % (job, key))
    condition = plain(keys['if']) if 'if' in keys else None
    if condition not in JOB_CONDITIONS:
        problems.append('%s: a job condition not on the list: %s' % (job, condition))
    if 'strategy' in keys:
        strategy, _ = blocks(body, at['strategy'], 4)
        matrix = [n for n, line in enumerate(strategy) if line.strip() == 'matrix:' and indent(line) == 6]
        others = [line.strip() for line in strategy if line.strip() and indent(line) == 6
                  and line.strip() != 'matrix:' and not line.strip().startswith(('fail-fast:', '#'))]
        if others or len(matrix) != 1:
            problems.append('%s: a strategy this check does not read: %r' % (job, others))
        else:
            rows = matrix_rows(blocks(strategy, matrix[0], 6)[0], problems, job)
            if not rows:
                problems.append('%s: its matrix keeps no row' % job)
    if 'steps' not in keys:
        return set()
    steps, _ = blocks(body, at['steps'], 4)
    return analyse_steps(job, steps, problems)


def analyse_steps(job, lines, problems):
    named = set()
    starts = [n for n, line in enumerate(lines) if indent(line) == 6 and line.lstrip().startswith('- ')]
    strays = [line.strip() for n, line in enumerate(lines[:starts[0] if starts else len(lines)])
              if line.strip() and not line.strip().startswith('#')]
    if strays:
        problems.append('%s: steps lines this check does not read: %r' % (job, strays))
    for number, start in enumerate(starts):
        end = starts[number + 1] if number + 1 < len(starts) else len(lines)
        step = [lines[start].replace('- ', '  ', 1)] + lines[start + 1:end]
        named |= analyse_step('%s step %d' % (job, number + 1), step, problems, job)
    return named


def analyse_step(where, lines, problems, job=None):
    """The files one step runs; none if anything about the step is in doubt."""
    before = len(problems)
    keys, run, inline = {}, None, False
    position = 0
    while position < len(lines):
        line = lines[position]
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            position += 1
            continue
        if indent(line) != 8:
            problems.append('%s: a line this check does not read: %r' % (where, stripped))
            position += 1
            continue
        key, _, value = stripped.partition(':')
        value = value.strip()
        if key not in STEP_KEYS:
            problems.append('%s: a step key this check does not read: %s' % (where, key))
        body, after = blocks(lines, position, 8)
        if key == 'run':
            if value in ('|', '|-'):
                run = [item[10:] if item[:10].strip() == '' else item.strip() for item in body]
            elif value in ('>', '>-'):
                run = [' '.join(item.strip() for item in body if item.strip())]
            elif value and value[0] not in '|>"\'' and not [item for item in body if item.strip()]:
                run, inline = [value], True
            else:
                problems.append('%s: a run this check does not read: %r' % (where, value))
        elif key in ('if', 'shell', 'timeout-minutes', 'name', 'uses', 'id'):
            if [item for item in body if item.strip()]:
                problems.append('%s: a %s over several lines, which this check does not read' % (where, key))
            keys[key] = plain(value) if value else None
        elif key in ('env', 'with') and value:
            problems.append('%s: an inline %s, which this check does not read' % (where, key))
        position = after
    if run is None:
        return set()
    found, mentions = set(), []
    heredoc = any('<<' in line for line in run)
    depth = 0                                   # inside a shell if, loop, case, group or function
    for number, line in enumerate(run):
        text = line.strip()
        continued = number > 0 and run[number - 1].rstrip().endswith('\\')
        words = text.replace(';', ' ').split()
        opened = sum(word in OPENERS for word in words) + text.count('{')
        closed = sum(word in CLOSERS for word in words) + text.count('}')
        nested = depth > 0 or opened > closed
        depth = max(0, depth + opened - closed)
        match = None if heredoc or continued or nested else next((form.fullmatch(text) for form in FORMS
                                                                   if form.fullmatch(text)), None)
        part = None if match or heredoc or continued or nested else PART_FORM.fullmatch(text)
        if match:
            found.add(match.group(1))
        elif part:
            found.add((part.group('file'), part.group('part'), job, '%s line %d' % (where, number + 1)))
        elif MENTION.search(text if not inline else plain(text)):
            mentions.append(text)
    for text in mentions:
        problems.append('%s: a line names a root test file outside the allowed forms: %r' % (where, text))
    if found and keys.get('if') not in CONDITIONS:
        problems.append('%s: a step condition not on the list: %s' % (where, keys.get('if')))
    if found and keys.get('shell') not in SHELLS:
        problems.append('%s: a shell not on the list: %s' % (where, keys.get('shell')))
    found = {(item[0], item[1], item[2], keys.get('if'), item[3]) if isinstance(item, tuple) else item for item in found}
    return found if len(problems) == before else set()


class WorkflowListingTests(unittest.TestCase):
    def setUp(self):
        self.named, self.problems = analyse(WORKFLOW.read_text(encoding='utf-8'))
        self.files = {path.name for path in (ROOT / 'tests').glob('test_*.py')}

    def test_the_workflow_is_read_without_doubt(self):
        self.assertEqual(self.problems, [])

    def test_every_test_file_is_named_in_a_step_or_exempt_with_a_reason(self):
        missing = sorted(self.files - self.named - set(EXEMPT))
        self.assertEqual(missing, [], 'Name these in a workflow step, or exempt them with a reason: '
                                      + ', '.join(missing))

    def test_every_named_test_file_exists(self):
        self.assertEqual(sorted(self.named - self.files), [], 'The workflow names test files that are gone.')

    def test_every_exemption_is_current_and_has_a_reason(self):
        for name, reason in EXEMPT.items():
            with self.subTest(name=name):
                self.assertIn(name, self.files, 'An exemption for a file that is gone.')
                self.assertNotIn(name, self.named, 'An exemption for a file a step runs after all.')
                self.assertTrue(isinstance(reason, str) and reason.strip(), 'An exemption needs its reason.')


HEAD = '\n'.join((
    'name: fictional',
    'jobs:',
    '  tests:',
    '    runs-on: ${{ matrix.os }}',
    '    strategy:',
    '      fail-fast: false',
    '      matrix:',
    '        os: [fictional-mac, fictional-pc]',
    "        python: ['3.9', '3.x']",
    '        exclude:',
    '          - os: fictional-pc',
    "            python: '3.9'",
    '        include:',
    '          - os: fictional-box',
    "            python: '3.9'",
    '    steps:',
    '      - uses: actions/checkout@fictional',
))


def sample(*steps, head=HEAD):
    return head + '\n' + '\n'.join(steps) + '\n'


class ReaderTests(unittest.TestCase):
    def test_each_allowed_form_counts(self):
        named, problems = analyse(sample(
            '      - run: python tests/test_fictional_one.py',
            '        if: ${{ !cancelled() }}',
            '      - run: python tests/test_fictional_two.py -v',
            '      - run: python -m unittest discover -s tests -p test_fictional_three.py   # a helper main',
            '      - name: Several',
            "        if: ${{ !cancelled() && runner.os != 'Windows' }}",
            '        shell: bash',
            '        env:',
            '          FICTIONAL: value',
            '        run: |',
            '          failed=()',
            '          python tests/test_fictional_four.py || failed+=(tests/test_fictional_four.py)',
            '          python tests/test_fictional_five.py',
            '          if [ ${#failed[@]} -ne 0 ]; then exit 1; fi',
            '      - run: >-',
            '          python -u -X faulthandler -c "import faulthandler, runpy; print(\'parser checks started\', '
            'flush=True); faulthandler.dump_traceback_later(60, repeat=True); '
            'runpy.run_path(\'tests/test_fictional_six.py\', run_name=\'__main__\')"',
        ))
        self.assertEqual(problems, [])
        self.assertEqual(named, {'test_fictional_%s.py' % n for n in ('one', 'two', 'three', 'four', 'five', 'six')})

    def assert_refused(self, *steps, head=HEAD, problem, parts=PARTS):
        named, problems = analyse(sample(*steps, head=head), parts)
        self.assertNotIn('test_fictional_x.py', named)
        self.assertTrue(any(problem in item for item in problems), problems)

    def test_a_file_counts_when_every_one_of_its_parts_is_run(self):
        parts = {'test_fictional_x.py': {'PART=one', 'PART=two'}}
        named, problems = analyse(sample('      - run: PART=one python tests/test_fictional_x.py',
                                         '      - run: |', '          PART=two python tests/test_fictional_x.py'), parts)
        self.assertEqual(problems, [])
        self.assertEqual(named, {'test_fictional_x.py'})
        self.assert_refused('      - run: PART=one python tests/test_fictional_x.py', parts=parts,
                            problem="test_fictional_x.py is run in parts ['PART=one'], not in every one of")
        self.assert_refused('      - run: PART=one python tests/test_fictional_x.py',
                            '      - run: PART=three python tests/test_fictional_x.py', parts=parts,
                            problem='is run in parts')
        self.assert_refused('      - run: PART=one python tests/test_fictional_x.py',
                            '      - run: PART=two python tests/test_fictional_x.py',
                            problem='is run in parts')       # a file with no parts of its own
        self.assert_refused('      - run: |', '          if true; then', '          PART=two python tests/test_fictional_x.py',
                            '          fi', '      - run: PART=one python tests/test_fictional_x.py', parts=parts,
                            problem='outside the allowed forms')

    def test_a_part_run_twice_or_where_another_part_is_not(self):
        parts = {'test_fictional_x.py': {'PART=one', 'PART=two'}}
        one, two = '      - run: PART=one python tests/test_fictional_x.py', '      - run: PART=two python tests/test_fictional_x.py'
        self.assert_refused(one, two, two, parts=parts, problem='not in every one of')
        self.assert_refused(one, '      - run: |', '          PART=two python tests/test_fictional_x.py',
                            '          PART=two python tests/test_fictional_x.py', parts=parts, problem='not in every one of')
        self.assert_refused(one, two, "        if: ${{ !cancelled() && runner.os != 'Windows' }}", parts=parts,
                            problem='under different jobs or conditions')
        self.assert_refused(one, '        if: ${{ !cancelled() }}', two, parts=parts,
                            problem='under different jobs or conditions')
        other = HEAD.replace('  tests:', '  others:') + '\n' + one + '\n' + HEAD[HEAD.index('  tests:'):].replace(
            'jobs:\n', '') + '\n' + two
        named, problems = analyse(other + '\n', parts)
        self.assertNotIn('test_fictional_x.py', named)
        self.assertTrue(any('under different jobs or conditions' in item for item in problems), problems)
        named, problems = analyse(sample(one, '        if: ${{ !cancelled() }}', two, '        if: ${{ !cancelled() }}'), parts)
        self.assertEqual((named, problems), ({'test_fictional_x.py'}, []))

    def test_a_line_in_a_here_document(self):
        self.assert_refused('      - run: |', "          python - <<'EOF'", '          python tests/test_fictional_x.py',
                            '          EOF', problem='outside the allowed forms')

    def test_the_dead_side_of_a_shell_list(self):
        for line in ('true || python tests/test_fictional_x.py', 'false && python tests/test_fictional_x.py'):
            with self.subTest(line=line):
                self.assert_refused('      - run: ' + line, problem='outside the allowed forms')

    def test_a_runpy_call_inside_a_printed_string(self):
        self.assert_refused('      - run: python -c "print(\\"runpy.run_path(\'tests/test_fictional_x.py\', '
                            'run_name=\'__main__\')\\")"', problem='outside the allowed forms')

    def test_a_second_discovery_option(self):
        for line in ('python -m unittest discover -s tests -p test_fictional_x.py -p test_fictional_y.py',
                     'python -m unittest discover -s tests -p test_fictional_x.py -s other'):
            with self.subTest(line=line):
                self.assert_refused('      - run: ' + line, problem='outside the allowed forms')

    def test_an_echo_a_value_and_a_continued_line(self):
        self.assert_refused('      - run: echo python tests/test_fictional_x.py', problem='outside the allowed forms')
        self.assert_refused('      - run: |', '          LABEL=tests/test_fictional_x.py',
                            problem='outside the allowed forms')
        self.assert_refused('      - run: |', '          echo \\', '          python tests/test_fictional_x.py',
                            problem='outside the allowed forms')

    def test_a_line_inside_a_shell_block(self):
        self.assert_refused('      - run: |', '          if [ "$RUNNER_OS" != Windows ]; then',
                            '            python tests/test_fictional_x.py', '          fi',
                            problem='outside the allowed forms')
        self.assert_refused('      - run: |', '          for attempt in 1 2; do', '          python tests/test_fictional_x.py',
                            '          done', problem='outside the allowed forms')

    def test_a_nested_key_named_run(self):
        named, problems = analyse(sample('      - name: Not a command', '        env:',
                                         '          run: python tests/test_fictional_x.py'))
        self.assertNotIn('test_fictional_x.py', named)

    def test_a_step_condition_not_on_the_list(self):
        for condition in ('${{ 1 == 0 }}', 'false', '${{ !cancelled() && false }}', '${{ true || false && false }}'):
            with self.subTest(condition=condition):
                self.assert_refused('      - run: python tests/test_fictional_x.py', '        if: ' + condition,
                                    problem='a step condition not on the list')

    def test_a_shell_not_on_the_list(self):
        self.assert_refused('      - run: python tests/test_fictional_x.py', '        shell: pwsh',
                            problem='a shell not on the list')

    def test_keys_this_check_does_not_read(self):
        self.assert_refused('      - run: python tests/test_fictional_x.py', '        working-directory: other',
                            problem='a step key this check does not read')
        self.assert_refused('      - run: python tests/test_fictional_x.py', '        continue-on-error: true',
                            problem='a step key this check does not read')

    def test_a_job_condition(self):
        head = HEAD.replace('    runs-on:', '    if: ${{ false }}\n    runs-on:')
        named, problems = analyse(sample('      - run: python tests/test_fictional_x.py', head=head))
        self.assertTrue(any('a job condition not on the list' in item for item in problems), problems)

    def test_a_matrix_that_keeps_no_row(self):
        head = HEAD.replace("          - os: fictional-pc\n            python: '3.9'",
                            "          - os: fictional-pc\n          - os: fictional-mac").replace(
            "        include:\n          - os: fictional-box\n            python: '3.9'\n", '')
        named, problems = analyse(sample('      - run: python tests/test_fictional_x.py', head=head))
        self.assertTrue(any('its matrix keeps no row' in item for item in problems), problems)

    def test_the_sample_matrix_has_its_rows(self):
        lines = HEAD.splitlines()
        start = lines.index('      matrix:')
        rows = matrix_rows(blocks(lines, start, 6)[0], [], 'fictional')
        self.assertEqual(len(rows), 4)          # 2 x 2, one excluded, one included


if __name__ == '__main__':
    unittest.main()
