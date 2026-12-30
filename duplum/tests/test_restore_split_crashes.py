"""Split restore stops: 13 default children; 4,503 in explicit full mode.

Full mode is DUPLUM_RESTORE_FULL_MATRIX=1. Its exact count is
3 + 4*FULL_RESTORE_EVENTS + 2*FULL_UNDO_EVENTS. Census changes fail against
explicit pins, never a dynamically accepted count. Each Case retains the existing
single-thread, one-live-child, no-descendant, 30-second absolute deadline.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / 'src')]
from duplum import backup, private_storage as private, restore_engine as engine
from duplum import restore_journal as journal, restore_state as state, storage
Probe = runpy.run_path(str(HERE / 'test_restore_engine_crashes.py'))
_SPLIT = runpy.run_path(str(HERE / 'test_restore_split.py'))
_GLOBALS = Probe['Case'].run.__globals__
DATA = Probe['DATA'] + tuple('duplum/' + name for name in
                            (storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN, storage.PREPARING_JOURNAL))
LOCKS = Probe['LOCKS']
PARTNER_LOCK = 'duplum/' + storage.LOCK_FILE
DEATH = Probe['DEATH']
FULL = os.environ.get('DUPLUM_RESTORE_FULL_MATRIX') == '1'
FULL_RESTORE_EVENTS = 795
FULL_UNDO_EVENTS = 660
FULL_CHILDREN = 4503
assert FULL_CHILDREN == 3 + 4*FULL_RESTORE_EVENTS + 2*FULL_UNDO_EVENTS
DEFAULT_CHILDREN = 13
assert DEFAULT_CHILDREN == 2 + 5 + 1 + 3 + 1 + 1
RESTORE_POINTS = (
    ('during split object copy', 'copy-write', 'after', '1048576', 1, None),
    ('after D staging is durable', 'receipt', 'after', 'place.prepare:' + backup.PARTNER, 1, None),
    ('after D rename before flush', 'rename', 'after', storage.DATABASE, 1, None),
    ('after origin rename before flush', 'rename', 'after', storage.ORIGIN_FILE, 1, None),
    ('before placed receipt', 'receipt', 'before', 'placed:', 1, None),
)
UNDO_POINTS = (
    ('after D parking rename', 'rename', 'after', storage.DATABASE, 1, None),
    ('before origin absence is done', 'receipt', 'before', 'undo.done:' + backup.ORIGIN, 1, None),
    ('after retirement before root flush', 'folder-sync', 'before', '.', 1,
     ('rename', 'after', 'retired.json')),
)


def snapshot(root):
    result = {}
    root = Path(root)
    for relative in DATA:
        path = root / relative
        if not path.exists():continue
        if path.is_dir():
            result[relative + '/'] = None
            for child in sorted(path.rglob('*')):
                key = child.relative_to(root).as_posix()
                result[key + ('/' if child.is_dir() else '')] = None if child.is_dir() else child.read_bytes()
        else:
            result[relative] = path.read_bytes()
    return result


def prepare(case, operation):
    case = Path(case)
    fixture = _SPLIT['SplitRestoreTests']()
    original_split = fixture.real_split
    def large_split(root):
        result = original_split(root)
        fixture.fixture.write(root / 'attachments/objects' / ('a' * 32),
                              b'fictional archived split object\n' * 45000)
        return result
    fixture.real_split = large_split
    with patch.object(tempfile, 'TemporaryDirectory', return_value=SimpleNamespace(name=str(case), cleanup=lambda: None)):
        fixture.setUp()
    root, image = fixture.root, fixture.image
    fixture.write('attachments/objects/' + 'a' * 32, b'newer fictional split object')
    fixture.write('attachments/objects/' + 'b' * 32, b'current-only fictional object')
    fixture.write('unrelated-note', b'keep this fictional note')
    Probe['_save'](case, snapshot(root), snapshot(image),
                   {name: private.path_identity(str(root / name)) for name in LOCKS})
    descriptor = os.open(case / 'split-paths.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(dict(root=root.relative_to(case).as_posix(), image=image.relative_to(case).as_posix()), stream)
    if operation == 'undo':
        engine.Engine(root, fixture=True).restore(image)


def paths(case):
    case = Path(case).resolve()
    names = json.loads((case / 'split-paths.json').read_text())
    if set(names) != {'root', 'image'}:raise AssertionError('Unexpected split fixture paths')
    result = []
    for name in ('root', 'image'):
        path = (case / names[name]).resolve()
        if path == case or not path.is_relative_to(case):
            raise AssertionError('A split fixture path escaped its owned case')
        result.append(path)
    return tuple(result)


def representative(roster, points):
    selected = []
    for label, kind, phase, detail, occurrence, anchor in points:
        after = -1
        if anchor is not None:
            matches = [entry for entry in roster if (entry['kind'], entry['phase'], entry['detail']) == anchor]
            if not matches:raise AssertionError(('Missing split anchor', label, anchor))
            after = matches[0]['index']
        matches = [entry for entry in roster if entry['kind'] == kind and entry['phase'] == phase
                   and entry['detail'] == detail and entry['index'] > after]
        if len(matches) < occurrence:raise AssertionError(('Missing split stop', label, detail))
        selected.append((label, matches[occurrence - 1]))
    if len({entry['index'] for _, entry in selected}) != len(selected):
        raise AssertionError('Split representative stops are not distinct')
    return selected


def verify_case(root, image, request, saved):
    check = unittest.TestCase()
    label = (request['operation'], request['entry'], request['continuation'])
    original, archived, expected_locks = saved['original'], saved['archived'], saved['locks']
    partner = root / PARTNER_LOCK
    partner_identity = private.path_identity(str(partner)) if partner.exists() else None
    Probe['CrashTests']().assert_originals_retained(root, original, label)
    check.assertEqual(snapshot(image), archived, label)
    check.assertEqual({name: private.path_identity(str(root / name)) for name in LOCKS}, expected_locks, label)
    mechanic = engine.Engine(root, fixture=True)
    if request['continuation'] == 'restore':
        report = mechanic.restore(image)
        check.assertEqual(report['stage'], 'placed', label)
        check.assertEqual(snapshot(root), archived, label)
        check.assertEqual(snapshot(report['set_aside']), original, label)
        check.assertEqual(state.read_pending(root).stage, 'placed', label)
        with check.assertRaises(storage.StorageError):storage.restore_gate(root)
        with check.assertRaises(state.RestoreError):mechanic.confirm()
    try:
        report = mechanic.undo()
    except state.RestoreError as error:
        check.assertEqual(error.code, 'missing', label)
    else:
        check.assertEqual(report['stage'], 'undone', label)
    check.assertEqual(snapshot(root), original, label)
    check.assertIsNone(state.read_pending(root), label)
    check.assertEqual(snapshot(image), archived, label)
    check.assertEqual((root / 'unrelated-note').read_bytes(), b'keep this fictional note', label)
    check.assertEqual({name: private.path_identity(str(root / name)) for name in LOCKS}, expected_locks, label)
    if partner_identity is not None:
        check.assertEqual(private.path_identity(str(partner)), partner_identity, label)
    if (root / 'duplum').exists():
        check.assertTrue({path.name for path in (root / 'duplum').iterdir()} <= {storage.LOCK_FILE}, label)
    Probe['CrashTests']().assert_private_leftovers(root, label)


def split_child(request, case):
    """Runs inside the existing child harness's resource-denial scope."""
    action = request['action']
    if action == 'verify-batch':
        cases = request['cases']
        if len(cases) not in (len(RESTORE_POINTS), len(UNDO_POINTS)):
            raise AssertionError('Unexpected split representative batch size')
        seen = set()
        for item in cases:
            previous = Path(item['case']).resolve()
            if previous == case or previous.parent != case.parent or previous in seen:
                raise AssertionError('Expected independent sibling split cases')
            seen.add(previous)
            root, image = paths(previous)
            verify_case(root, image, item, Probe['_expected'](previous))
        return
    if action == 'operation':prepare(case, request['operation'])
    root, image = paths(case)
    if action in ('operation', 'mutate'):
        with Probe['instrument'](root, request['cut']):
            mechanic = engine.Engine(root, fixture=True)
            report = mechanic.restore(image) if request['operation'] == 'restore' else mechanic.undo()
        print(json.dumps(dict(complete=True, stage=report['stage'])), flush=True)
    elif action == 'verify':
        verify_case(root, image, request, Probe['_expected'](case))
    elif action == 'partner-lock-probe':
        fd = private.open_private_rw(str(root / PARTNER_LOCK))
        try:
            if private.try_lock(fd):raise AssertionError('The split engine did not retain its D lock')
            identity = list(private.file_identity(fd)[:2])
        finally:
            private.close_lock(fd)
        print(json.dumps(dict(partner_locked=True, partner_identity=identity)), flush=True)
    else:
        raise AssertionError('Unknown split child action')


def census(operation):
    """One bounded child; observes the trace without updating its expected count."""
    with Probe['Case']() as case:
        _, entries = case.run('operation', fixture='split', operation=operation, cut=-1)
        return entries


class SplitCrashTests(unittest.TestCase):
    def exercise_cut(self, operation, entry, continuation):
        with Probe['Case']() as case:
            _, trace = case.run('operation', expected=DEATH, fixture='split',
                               operation=operation, cut=entry['index'], entry=entry)
            self.assertEqual(trace[-1], entry)
            case.run('verify', fixture='split', operation=operation,
                     entry=entry, continuation=continuation)

    def representative_batch(self, operation, roster):
        requests, deadlines = [], []
        points = RESTORE_POINTS if operation == 'restore' else UNDO_POINTS
        with ExitStack() as fixtures:
            for number, (label, entry) in enumerate(representative(roster, points)):
                case = fixtures.enter_context(Probe['Case']())
                prepare(case.path, operation)
                proof, trace = case.run('mutate', expected=DEATH, fixture='split',
                                       operation=operation, cut=entry['index'], entry=entry)
                self.assertEqual(trace[-1], entry, label)
                self.assertEqual(proof['returncode'], DEATH, label)
                requests.append(dict(case=str(case.path), operation=operation, entry=entry,
                                     continuation='restore' if operation == 'restore' and number % 2 else 'undo'))
                deadlines.append(case.deadline)
            verifier = fixtures.enter_context(Probe['Case']())
            verifier.deadline = min(deadlines)
            verifier.run('verify-batch', fixture='split', cases=requests)

    def test_split_restore_stops_in_default_or_explicit_full_mode(self):
        self.assertIs(type(FULL_RESTORE_EVENTS), int,
                      'Pin the measured split restore census before qualification; never infer it silently.')
        before = _GLOBALS['_CHILDREN_STARTED']
        roster = census('restore')
        self.assertEqual(len(roster), FULL_RESTORE_EVENTS, 'Split restore census drift: update its stated full count.')
        self.assertTrue({'copy', 'copy-write', 'rename', 'file-fsync', 'folder-sync', 'receipt'} <= {row['kind'] for row in roster})
        if FULL:
            for entry in roster:
                for continuation in ('restore', 'undo'):
                    self.exercise_cut('restore', entry, continuation)
        else:
            self.representative_batch('restore', roster)
        self.assertEqual(_GLOBALS['_CHILDREN_STARTED'] - before,
                         1 + 4 * FULL_RESTORE_EVENTS if FULL else 7)

    def test_split_undo_stops_in_default_or_explicit_full_mode(self):
        self.assertIs(type(FULL_UNDO_EVENTS), int,
                      'Pin the measured split undo census before qualification; never infer it silently.')
        before = _GLOBALS['_CHILDREN_STARTED']
        roster = census('undo')
        self.assertEqual(len(roster), FULL_UNDO_EVENTS, 'Split undo census drift: update its stated full count.')
        self.assertTrue({'rename', 'file-fsync', 'folder-sync', 'receipt'} <= {row['kind'] for row in roster})
        if FULL:
            for entry in roster:
                self.exercise_cut('undo', entry, 'undo')
        else:
            self.representative_batch('undo', roster)
        self.assertEqual(_GLOBALS['_CHILDREN_STARTED'] - before,
                         1 + 2 * FULL_UNDO_EVENTS if FULL else 5)

    def test_split_engine_retains_d_lock_against_a_second_process(self):
        before = _GLOBALS['_CHILDREN_STARTED']
        with Probe['Case']() as case:
            prepare(case.path, 'restore')
            root, image = paths(case.path)
            append, checked = journal.append_receipt, []
            def receipt(held, session, operation, relative, metadata):
                if not checked:
                    partner = next(fd for _, name, fd, _ in held._locks if name == storage.LOCK_FILE)
                    proof, trace = case.run('partner-lock-probe', fixture='split')
                    self.assertEqual(trace, [])
                    self.assertEqual(proof['returncode'], 0)
                    records = [json.loads(line) for line in (case.path / 'output-1.log').read_text().splitlines()
                               if line.startswith('{')]
                    self.assertEqual([record for record in records if 'partner_locked' in record],
                                     [dict(partner_locked=True, partner_identity=list(private.file_identity(partner)[:2]))])
                    checked.append(operation)
                return append(held, session, operation, relative, metadata)
            with patch.object(journal, 'append_receipt', receipt):
                self.assertEqual(engine.Engine(root, fixture=True).restore(image)['stage'], 'placed')
            self.assertEqual(len(checked), 1)
            self.assertEqual(engine.Engine(root, fixture=True).undo()['stage'], 'undone')
            self.assertEqual(snapshot(root), Probe['_expected'](case.path)['original'])
        self.assertEqual(_GLOBALS['_CHILDREN_STARTED'] - before, 1)


def print_census():
    """Explicit observation only: no stop matrix runs and no pins change."""
    import hashlib
    for operation in ('restore', 'undo'):
        entries = census(operation)
        raw = json.dumps(entries, sort_keys=True, separators=(',', ':')).encode()
        print(json.dumps(dict(operation=operation, events=len(entries),
                              trace_sha256=hashlib.sha256(raw).hexdigest(),
                              child_proof=_GLOBALS['_CASE_PROOFS'][-1]), sort_keys=True), flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--split-census']:
        print_census()
    else:
        unittest.main()
