"""Default 17 children; explicit DUPLUM_RESTORE_FULL_MATRIX=1 runs 2,949.

Full mode keeps 521 restore cuts with both continuations and 430 undo cuts, with
fresh operation/recovery processes per case. Default mode names 6 restore and
4 undo cuts. It prepares independent fixtures in the controller and uses one
fresh verifier per batch, not per case. Every case retains the full byte,
lock, gate and privacy assertions. Every batch shares one 30-second deadline,
one live single-thread child, no grandchildren. Census drift fails closed.
"""
from contextlib import closing, contextmanager, ExitStack
import json
import _thread
import os
from pathlib import Path
import re
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from duplum import backup, backup_files as files, private_storage as private
from duplum import restore_engine as engine, restore_journal as journal, restore_state as state

DATA = ('officer-messages.sqlite3', 'attachments/ledger.sqlite3',
        'duplum/duplum.sqlite3', 'duplum/duplum-origin.json', 'attachments/objects')
LOCKS = ('officer-messages.lock', 'attachments/writer.lock')
DEATH = 73
FULL_MATRIX = os.environ.get('DUPLUM_RESTORE_FULL_MATRIX') == '1'
FULL_RESTORE_EVENTS = 521
FULL_UNDO_EVENTS = 430
DEFAULT_CHILDREN = 17
FULL_CHILDREN = 2949
assert FULL_CHILDREN == 2 + 2 * (2 * FULL_RESTORE_EVENTS + FULL_UNDO_EVENTS) + 3
assert DEFAULT_CHILDREN == 2 + 6 + 1 + 4 + 1 + 3
_CHILDREN_STARTED = 0
_CASE_PROOFS = []

# Label, kind, phase, detail, occurrence, optional earlier anchor. The
# after-rename/before-done cut is the undurable middle of the transition;
# a process cannot observe the inside of the atomic native rename itself.
RESTORE_POINTS = (
    ('after intent publication', 'rename', 'after', 'intent.json', 1, None),
    ('before staging creation', 'create', 'before', 'stage-<id>', 1, None),
    ('during a multi-block copy', 'copy-write', 'after', '1048576', 1, None),
    ('after a completed copy', 'copy', 'after', 'stage-<id>', 1, None),
    ('before a file flush', 'file-fsync', 'before', None, 1, None),
    ('after destination creation', 'mkdir', 'after', 'attachments', 1, None),
)
UNDO_POINTS = (
    ('before parking rename', 'rename', 'before', 'ledger.sqlite3', 1, None),
    ('after parking rename before flush', 'rename', 'after', 'ledger.sqlite3', 1, None),
    ('after durable parking before done', 'receipt', 'before', 'park.done:attachments/ledger.sqlite3', 1, None),
    ('after retirement before root flush', 'folder-sync', 'before', '.', 1, ('rename', 'after', 'retired.json')),
)
assert len(RESTORE_POINTS) == 6 and len(UNDO_POINTS) == 4
assert {point[1] for point in RESTORE_POINTS + UNDO_POINTS} == {'copy', 'copy-write', 'rename', 'file-fsync', 'folder-sync', 'receipt', 'mkdir', 'create'}


def representative_points(roster, operation):
    result = []
    for label, kind, phase, detail, occurrence, anchor in (RESTORE_POINTS if operation == 'restore' else UNDO_POINTS):
        after = -1
        if anchor is not None:
            matches = [entry for entry in roster if (entry['kind'], entry['phase'], entry['detail']) == anchor]
            if not matches:
                raise AssertionError(('Missing representative anchor', operation, label, anchor))
            after = matches[0]['index']
        matches = [entry for entry in roster if entry['kind'] == kind and entry['phase'] == phase
                   and (detail is None or entry['detail'] == detail) and entry['index'] > after]
        if len(matches) < occurrence:
            raise AssertionError(('Missing representative stop', operation, label))
        result.append((label, matches[occurrence - 1]))
    if len({entry['index'] for _, entry in result}) != len(result):
        raise AssertionError('Representative stops must be distinct')
    return result


def snapshot(base):
    base = Path(base)
    result = {}
    for name in DATA:
        path = base / name
        if not path.exists():
            continue
        if path.is_dir():
            result[name + '/'] = None
            for child in sorted(path.rglob('*')):
                relative = child.relative_to(base).as_posix()
                result[relative + ('/' if child.is_dir() else '')] = None if child.is_dir() else child.read_bytes()
        else:
            result[name] = path.read_bytes()
    return result


@contextmanager
def fictional_records():
    fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))['CohortTests']()
    try:
        fixture.setUp()
        # Larger than one copy block: a child can die with an incomplete copy.
        fixture.write(fixture.root / 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', b'fictional archived object\n' * 45000)
        image = Path(backup.make_backup(fixture.root))
        fixture.write(fixture.root / 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', b'newer fictional object')
        fixture.write(fixture.root / 'attachments/objects/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', b'current-only fictional object')
        fixture.write(fixture.root / 'unrelated-note', b'keep this fictional note')
        for name in DATA[:2]:
            with closing(sqlite3.connect(fixture.root / name)) as db, db:
                db.execute('UPDATE fictional SET value=?', ('newer fictional message',))
        yield fixture, image
    finally:
        fixture.doCleanups()


def normal_name(name):
    value = re.sub(r'[0-9]{8}T[0-9]{6}Z', '<time>', str(name))
    return re.sub(r'[0-9a-f]{24,64}', '<id>', value)


def instrument(root, cut):
    """Trace before/after real operations; os._exit bypasses every finally."""
    stack = ExitStack()
    index, copying = [0], [0]
    output = os.write

    def emit(kind, phase, detail=''):
        entry = dict(index=index[0], kind=kind, phase=phase, detail=normal_name(detail))
        index[0] += 1
        output(1, (json.dumps(entry, sort_keys=True) + '\n').encode())
        if entry['index'] == cut:
            os._exit(DEATH)

    def wrap(target, attribute, kind, detail):
        original = getattr(target, attribute)
        def call(*args, **kwargs):
            label = detail(*args, **kwargs)
            emit(kind, 'before', label)
            answer = original(*args, **kwargs)
            emit(kind, 'after', label)
            return answer
        stack.enter_context(patch.object(target, attribute, call))

    original_copy = files.copy
    def copy(*args, **kwargs):
        emit('copy', 'before', args[2])
        copying[0] += 1
        try:
            answer = original_copy(*args, **kwargs)
        finally:
            copying[0] -= 1
        emit('copy', 'after', args[2])
        return answer
    stack.enter_context(patch.object(files, 'copy', copy))
    original_write = os.write
    def write(fd, data):
        if not copying[0]:
            return original_write(fd, data)
        emit('copy-write', 'before', len(data))
        answer = original_write(fd, data)
        emit('copy-write', 'after', answer)
        return answer
    stack.enter_context(patch.object(os, 'write', write))
    original_fsync = os.fsync
    def fsync(fd):
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return original_fsync(fd)
        emit('file-fsync', 'before')
        answer = original_fsync(fd)
        emit('file-fsync', 'after')
        return answer
    stack.enter_context(patch.object(os, 'fsync', fsync))
    wrap(private, 'publish_no_replace', 'rename', lambda source, temporary, target, final, **kwargs: final)
    wrap(private.NoLinkFolder, 'sync', 'folder-sync', lambda folder: os.path.relpath(folder.path, root))
    wrap(private.NoLinkFolder, 'mkdir', 'mkdir', lambda folder, name, *a, **k: name)
    wrap(private.NoLinkFolder, 'create', 'create', lambda folder, name, *a, **k: name)
    wrap(journal, 'append_receipt', 'receipt', lambda held, session, operation, relative, metadata: operation + ':' + relative)
    return stack


# Each case has one controller thread and at most one live, single-thread child.
# Its one absolute deadline includes preparation, operation and verification.
_HALTED = False


class Case:
    child_script = Path(__file__).resolve()

    def __init__(self):
        if threading.active_count() != 1:
            raise AssertionError('Expected exactly one controller Python thread')
        self.controller_threads = threading.active_count()
        self.deadline = time.monotonic() + 30
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name).resolve()
        self.count, self.child = 0, None

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        global _HALTED
        try:
            if self.child is not None and self.child.poll() is None:
                _HALTED = True
                self.child.kill()
                self.child.wait(timeout=1)
        finally:
            if self.child is None or self.child.poll() is not None:
                self.temporary.cleanup()

    def run(self, action, *, expected=0, **values):
        global _HALTED, _CHILDREN_STARTED
        if _HALTED:
            raise AssertionError('A previous child terminated unexpectedly; no further children may run')
        if self.count == 2:
            _HALTED = True
            raise AssertionError('A filesystem case permits at most two serial children')
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            _HALTED = True
            raise AssertionError('The complete filesystem case exceeded 30 seconds')
        self.count += 1
        specification = self.path / ('request-%d.json' % self.count)
        fd = os.open(specification, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(dict(action=action, case=str(self.path), **values), stream)
        output = self.path / ('output-%d.log' % self.count)
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        started = time.time_ns()
        with os.fdopen(fd, 'w') as stream:
            try:
                self.child = subprocess.Popen([sys.executable, '-I', '-S', '-B', str(self.child_script),
                    '--restore-case-child', str(specification)], env=dict(os.environ), stdout=stream,
                    stderr=subprocess.STDOUT)
                _CHILDREN_STARTED += 1
            except OSError:
                _HALTED = True
                raise
            try:
                code = self.child.wait(timeout=max(0, self.deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _HALTED = True
                self.child.kill()
                self.child.wait(timeout=1)
                raise AssertionError('The complete filesystem case exceeded 30 seconds; child killed') from None
        text = output.read_text()
        if code != expected:
            _HALTED = True
            raise AssertionError(('Unexpected child termination; no retry', action, code, text))
        try:
            entries = [json.loads(line) for line in text.splitlines() if line.startswith('{')]
        except ValueError:
            _HALTED = True
            raise AssertionError(('Malformed child protocol; no retry', action, text)) from None
        identities = [entry for entry in entries if 'child_pid' in entry]
        trace = [entry for entry in entries if 'index' in entry]
        complete = any(entry.get('child_complete') is True for entry in entries)
        valid = len(identities) == 1 and identities[0]['child_pid'] == self.child.pid and (complete if expected == 0 else
            bool(trace) and trace[-1]['index'] == values['cut'] and not complete)
        if expected == DEATH and 'entry' in values:
            valid = valid and trace[-1] == values['entry']
        if not valid:
            _HALTED = True
            raise AssertionError(('Unexpected child protocol; no retry', action, text))
        proof = dict(identities[0],
            started_ns=started, finished_ns=time.time_ns(), returncode=code,
            controller_pid=os.getpid(), controller_threads=self.controller_threads)
        proof.update(action=action, operation=values.get('operation'), entry=values.get('entry'),
            continuation=values.get('continuation'), batch_cases=values.get('cases'))
        _CASE_PROOFS.append(proof)
        return proof, trace


def _save(case, original, archived, locks):
    def encode(value):
        return {name: None if raw is None else raw.hex() for name, raw in value.items()}
    path = Path(case) / 'expected.json'
    with path.open('w') as stream:
        json.dump(dict(original=encode(original), archived=encode(archived), locks=locks), stream)


def _expected(case):
    value = json.loads((Path(case) / 'expected.json').read_text())
    for key in ('original', 'archived'):
        value[key] = {name: None if raw is None else bytes.fromhex(raw) for name, raw in value[key].items()}
    value['locks'] = {name: tuple(identity) for name, identity in value['locks'].items()}
    return value


def prepare(case, operation):
    fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))['CohortTests']()
    with patch.object(tempfile, 'TemporaryDirectory', return_value=SimpleNamespace(name=str(case), cleanup=lambda: None)):
        fixture.setUp()
    fixture.write(fixture.root / 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', b'fictional archived object\n' * 45000)
    image = Path(backup.make_backup(fixture.root))
    fixture.write(fixture.root / 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', b'newer fictional object')
    fixture.write(fixture.root / 'attachments/objects/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', b'current-only fictional object')
    fixture.write(fixture.root / 'unrelated-note', b'keep this fictional note')
    for name in DATA[:2]:
        with closing(sqlite3.connect(fixture.root / name)) as db, db:
            db.execute('UPDATE fictional SET value=?', ('newer fictional message',))
    _save(case, snapshot(fixture.root), snapshot(image),
        {name: private.path_identity(str(fixture.root / name)) for name in LOCKS})
    if operation == 'undo':
        engine.Engine(fixture.root, fixture=True).restore(image)


def _paths(case):
    root = Path(case) / 'fictional-state'
    images = [path for path in (root / 'backups').iterdir() if path.is_dir()]
    if len(images) != 1:
        raise AssertionError('Expected exactly one fictional backup')
    return root, images[0]


def _no_launch(*args, **kwargs):
    raise AssertionError('Filesystem regression children cannot launch processes or threads')


def case_child(specification):
    request = json.loads(Path(specification).read_text())
    case = Path(request['case']).resolve()
    if case != Path(specification).resolve().parent or not case.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise AssertionError('Expected a disposable filesystem case')
    os.umask(0o077)
    print(json.dumps(dict(child_pid=os.getpid(), child_pgid=os.getpgid(0) if hasattr(os, 'getpgid') else None)), flush=True)
    with ExitStack() as blocked:
        blocked.enter_context(patch.object(_thread, 'start_new_thread', _no_launch))
        blocked.enter_context(patch.object(threading.Thread, 'start', _no_launch))
        blocked.enter_context(patch.object(subprocess, 'Popen', _no_launch))
        for name in ('fork', 'forkpty', 'posix_spawn', 'posix_spawnp', 'system', 'popen',
                     'spawnl', 'spawnle', 'spawnlp', 'spawnlpe', 'spawnv', 'spawnve', 'spawnvp', 'spawnvpe',
                     'execl', 'execle', 'execlp', 'execlpe', 'execv', 'execve', 'execvp', 'execvpe'):
            if hasattr(os, name): blocked.enter_context(patch.object(os, name, _no_launch))
        if threading.active_count() != 1:
            raise AssertionError('Expected exactly one child thread')
        action = request['action']
        if request.get('fixture') == 'split':
            split = runpy.run_path(str(Path(__file__).with_name('test_restore_split_crashes.py')))
            split['split_child'](request, case)
        elif action == 'retry':
            tests = CrashTests()
            if request['kind'] == 'ancestor': tests._retry_ancestor_case()
            else: tests._retry_both_case(request['kind'])
        elif action == 'verify-batch':
            cases = request['cases']
            if len(cases) not in (len(RESTORE_POINTS), len(UNDO_POINTS)):
                raise AssertionError('Unexpected representative batch length')
            seen = set()
            for item in cases:
                previous = Path(item['case']).resolve()
                if previous == case or previous.parent != case.parent or previous in seen:
                    raise AssertionError('Expected independent sibling fixture folders')
                seen.add(previous)
                root, image = _paths(previous)
                CrashTests()._verify_case(root, image, item, _expected(previous))
        else:
            if action == 'operation':
                prepare(case, request['operation'])
            root, image = _paths(case)
            if action in ('operation', 'mutate'):
                with instrument(root, request['cut']):
                    mechanic = engine.Engine(root, fixture=True)
                    report = mechanic.restore(image) if request['operation'] == 'restore' else mechanic.undo()
                print(json.dumps(dict(complete=True, stage=report['stage'])), flush=True)
            elif action == 'verify':
                CrashTests()._verify_case(root, image, request, _expected(case))
            else: raise AssertionError('Unknown filesystem case action')
        if threading.active_count() != 1:
            raise AssertionError('Unexpected child thread after filesystem case')
        print(json.dumps(dict(child_complete=True, action=action)), flush=True)


def census(operation):
    with Case() as case:
        _, entries = case.run('operation', operation=operation, cut=-1)
        return entries


class CrashTests(unittest.TestCase):
    def assert_originals_retained(self, root, original, label):
        bases = [Path(root)]
        progress = Path(root) / 'restore-set-aside'
        if progress.exists():
            bases.extend(child / 'old' for child in progress.iterdir() if child.is_dir())
        for relative, raw in original.items():
            matches = []
            for base in bases:
                path = base / relative.rstrip('/')
                if path.exists():
                    matches.append(path.is_dir() if raw is None else path.is_file() and path.read_bytes() == raw)
            self.assertTrue(any(matches), (label, relative, 'original bytes not retained'))

    def assert_private_leftovers(self, root, label):
        if os.name != 'nt':
            for path in Path(root).rglob('*'):
                self.assertEqual(stat.S_IMODE(path.lstat().st_mode) & 0o077, 0, (label, str(path)))

    def assert_original_undo(self, mechanic, root, original, label):
        try:
            report = mechanic.undo()
        except state.RestoreError as error:
            self.assertEqual(error.code, 'missing', label)
            self.assertIsNone(state.read_pending(root), label)
        else:
            self.assertEqual(report['stage'], 'undone', label)
        self.assertEqual(snapshot(root), original, label)
        self.assertIsNone(state.read_pending(root), label)

    def _verify_case(self, root, image, request, saved):
        label = (request['operation'], request['entry'], request['continuation'])
        original, archived, locks = saved['original'], saved['archived'], saved['locks']
        mechanic = engine.Engine(root, fixture=True)
        self.assert_originals_retained(root, original, label)
        self.assertEqual(snapshot(image), archived, label)
        self.assertEqual({name: private.path_identity(str(root / name)) for name in LOCKS}, locks, label)
        if request['continuation'] == 'restore':
            try:
                report = mechanic.restore(image)
            except BaseException as error:
                raise AssertionError(label) from error
            self.assertEqual(report['stage'], 'placed', label)
            self.assertEqual(snapshot(root), archived, label)
            self.assertEqual(snapshot(report['set_aside']), original, label)
            self.assertEqual(state.read_pending(root).stage, 'placed', label)
            with self.assertRaises(state.RestoreError): mechanic.confirm()
        self.assert_original_undo(mechanic, root, original, label)
        self.assertEqual((root / 'unrelated-note').read_bytes(), b'keep this fictional note', label)
        self.assertEqual({name: private.path_identity(str(root / name)) for name in LOCKS}, locks, label)
        self.assert_private_leftovers(root, label)

    def exercise_cut(self, operation, entry, continuation):
        with Case() as case:
            proof, trace = case.run('operation', expected=DEATH, operation=operation, cut=entry['index'], entry=entry)
            self.assertTrue(trace)
            self.assertEqual(trace[-1], entry)
            case.run('verify', operation=operation, entry=entry, continuation=continuation)
            return dict(proof, operation=operation, entry=entry, continuation=continuation)

    def _representative_batch(self, operation, roster):
        requests, deadlines = [], []
        with ExitStack() as fixtures:
            for number, (label, entry) in enumerate(representative_points(roster, operation)):
                case = fixtures.enter_context(Case())
                prepare(case.path, operation)
                proof, trace = case.run('mutate', expected=DEATH, operation=operation, cut=entry['index'], entry=entry)
                self.assertEqual(trace[-1], entry, label)
                self.assertEqual(proof['returncode'], DEATH, label)
                requests.append(dict(case=str(case.path), operation=operation, entry=entry,
                    continuation='restore' if operation == 'restore' and number % 2 else 'undo'))
                deadlines.append(case.deadline)
            verifier = fixtures.enter_context(Case())
            verifier.deadline = min(deadlines)
            verifier.run('verify-batch', cases=requests)

    def test_restore_crash_points_in_default_or_full_mode(self):
        before = _CHILDREN_STARTED
        roster = census('restore')
        self.assertEqual(len(roster), FULL_RESTORE_EVENTS, 'Update the stated full child count when the census changes.')
        self.assertTrue({'copy', 'copy-write', 'rename', 'file-fsync', 'folder-sync', 'receipt'} <= {entry['kind'] for entry in roster})
        if FULL_MATRIX:
            for entry in roster:
                for continuation in ('restore', 'undo'):
                    self.exercise_cut('restore', entry, continuation)
        else:
            self._representative_batch('restore', roster)
        self.assertEqual(_CHILDREN_STARTED - before, 1 + 4 * FULL_RESTORE_EVENTS if FULL_MATRIX else 8)

    def test_undo_crash_points_in_default_or_full_mode(self):
        before = _CHILDREN_STARTED
        roster = census('undo')
        self.assertEqual(len(roster), FULL_UNDO_EVENTS, 'Update the stated full child count when the census changes.')
        self.assertTrue({'rename', 'file-fsync', 'folder-sync', 'receipt'} <= {entry['kind'] for entry in roster})
        if FULL_MATRIX:
            for entry in roster:
                self.exercise_cut('undo', entry, 'undo')
        else:
            self._representative_batch('undo', roster)
        self.assertEqual(_CHILDREN_STARTED - before, 1 + 2 * FULL_UNDO_EVENTS if FULL_MATRIX else 6)

    def test_already_renamed_retry_flushes_both_parents_before_done(self):
        for kind in ('source', 'destination'):
            with Case() as case: case.run('retry', kind=kind)

    def test_retry_flushes_newly_visible_destination_ancestor_before_moving_original(self):
        with Case() as case: case.run('retry', kind='ancestor')

    def _retry_both_case(self, failing_parent):
        with fictional_records() as (fixture, image):
            root = fixture.root
            original = snapshot(root)
            mechanic = engine.Engine(root, fixture=True)
            rename, sync = private.publish_no_replace, private.NoLinkFolder.sync
            parents, injected = {}, []

            def renamed(source, temporary, destination, final):
                answer = rename(source, temporary, destination, final)
                if (temporary == 'ledger.sqlite3' and final == 'ledger.sqlite3'
                        and Path(source.path) == root / 'attachments'):
                    parents.update(source=source.identity()[:2], destination=destination.identity()[:2])
                return answer

            def interrupted(folder):
                if parents and not injected and folder.identity()[:2] == parents[failing_parent]:
                    injected.append(folder.identity()[:2])
                    raise OSError('fictional post-rename directory flush failure')
                return sync(folder)

            with patch.object(private, 'publish_no_replace', renamed), patch.object(private.NoLinkFolder, 'sync', interrupted):
                with self.assertRaises(state.RestoreError):
                    mechanic.restore(image)
            self.assertEqual(set(parents), {'source', 'destination'},
                             'The intended ledger rename was not reached before restore refused.')
            self.assertEqual(len(injected), 1,
                             'The intended post-rename parent flush failure was not injected.')
            self.assertEqual(injected, [parents[failing_parent]])
            self.assertNotEqual(parents['source'], parents['destination'])
            self.assertFalse((root / 'attachments/ledger.sqlite3').exists())
            pending = state.read_pending(root)
            moved = root / 'restore-set-aside' / pending.set_aside / 'old/attachments/ledger.sqlite3'
            self.assertEqual(moved.read_bytes(), original['attachments/ledger.sqlite3'])
            flushed, checked = [], []
            append = journal.append_receipt

            def successful(folder):
                answer = sync(folder)
                flushed.append(folder.identity()[:2])
                return answer

            def before_done(held, session, operation, relative, metadata):
                if operation == 'aside.done' and relative == 'attachments/ledger.sqlite3':
                    self.assertIn(parents['source'], flushed)
                    self.assertIn(parents['destination'], flushed)
                    checked.append(relative)
                return append(held, session, operation, relative, metadata)

            with patch.object(private.NoLinkFolder, 'sync', successful), patch.object(journal, 'append_receipt', before_done):
                report = mechanic.restore(image)
            self.assertTrue(checked)
            self.assertEqual(snapshot(report['set_aside']), original)
            self.assert_original_undo(mechanic, root, original, failing_parent)

    def _retry_ancestor_case(self):
        with fictional_records() as (fixture, image):
            root = fixture.root
            original = snapshot(root)
            mechanic = engine.Engine(root, fixture=True)
            mkdir, sync, rename = private.NoLinkFolder.mkdir, private.NoLinkFolder.sync, private.publish_no_replace
            ancestor, injected = [], []

            def created(folder, name):
                answer = mkdir(folder, name)
                if name == 'attachments' and Path(folder.path).name == 'old':
                    ancestor.append(folder.identity()[:2])
                return answer

            def interrupted(folder):
                if ancestor and not injected and folder.identity()[:2] == ancestor[-1]:
                    injected.append(folder.identity()[:2])
                    raise OSError('fictional new child parent flush failure')
                return sync(folder)

            with patch.object(private.NoLinkFolder, 'mkdir', created), patch.object(private.NoLinkFolder, 'sync', interrupted):
                with self.assertRaises(state.RestoreError):
                    mechanic.restore(image)
            self.assertEqual(len(ancestor), 1)
            self.assertEqual(injected, ancestor)
            self.assertEqual((root / 'attachments/ledger.sqlite3').read_bytes(), original['attachments/ledger.sqlite3'])
            flushed, checked = [], []

            def successful(folder):
                answer = sync(folder)
                flushed.append(folder.identity()[:2])
                return answer

            def before_move(source, temporary, destination, final):
                if temporary == 'ledger.sqlite3' and Path(source.path) == root / 'attachments':
                    self.assertIn(ancestor[0], flushed)
                    checked.append(final)
                return rename(source, temporary, destination, final)

            with patch.object(private.NoLinkFolder, 'sync', successful), patch.object(private, 'publish_no_replace', before_move):
                report = mechanic.restore(image)
            self.assertEqual(checked, ['ledger.sqlite3'])
            self.assertEqual(snapshot(report['set_aside']), original)
            self.assert_original_undo(mechanic, root, original, 'destination ancestor')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--restore-case-child']:
        case_child(sys.argv[2])
    else:
        unittest.main()
