"""Opt-in live-split/preparing matrix: default two skips and zero children.

Explicit mode: DUPLUM_RESTORE_FULL_MATRIX=1. Pin both observed census
totals first; full children = 2 + 4*RESTORE_EVENTS + 2*UNDO_EVENTS. Each existing
Case keeps one controller thread, one live single-thread child, no descendants,
and a shared 30-second deadline. The existing 795/660/default-13 proof is intact.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import unittest
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / 'src')]
from duplum import backup, private_storage as private, restore_engine as engine
from duplum import restore_state as state, storage

Base = runpy.run_path(str(HERE / 'test_restore_split_crashes.py'))
Probe = runpy.run_path(str(HERE / 'test_restore_engine_crashes.py'))
Fixture = runpy.run_path(str(HERE / 'test_backup_cohort.py'))
Canonical = runpy.run_path(str(HERE / 'test_restore_split.py'))
RESTORE_EVENTS = 999
UNDO_EVENTS = 990
LIVE_FULL = os.environ.get('DUPLUM_RESTORE_FULL_MATRIX') == '1'
FULL_CHILDREN = 5978
assert FULL_CHILDREN == 2 + 4*RESTORE_EVENTS + 2*UNDO_EVENTS
LOCKS = Probe['LOCKS'] + ('duplum/' + storage.LOCK_FILE,)
TEMPORARY = tuple('duplum/' + name for name in
                  (storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN, storage.PREPARING_JOURNAL))
_GLOBALS = Probe['Case'].run.__globals__


class LiveCase(Probe['Case']):
    child_script = Path(__file__).resolve()


def prepare(case, operation):
    # Reuse the real canonical large split archive, then create an independent
    # live split pair. Everything remains inside this Case's owned folder.
    Base['prepare'](case, 'restore')
    unused, image = Base['paths'](case)
    root = unused.with_name('fictional-live-split')
    builder = Canonical['SplitRestoreTests']()
    builder.fixture = Fixture['CohortTests']()
    builder.real_split(root)
    with closing(sqlite3.connect(root / backup.HOST)) as database, database:
        database.execute("UPDATE controls SET data='fictional live split control'")
    for relative in TEMPORARY:
        builder.fixture.write(root / relative, ('fictional interrupted ' + relative).encode())
    builder.fixture.write(root / 'unrelated-note', b'keep this fictional note')
    Probe['_save'](case, Base['snapshot'](root), Base['snapshot'](image),
                   {name: private.path_identity(str(root / name)) for name in LOCKS})
    # Base.prepare created this exact private control file in this Case.
    with (Path(case) / 'split-paths.json').open('w') as stream:
        json.dump(dict(root=root.relative_to(case).as_posix(), image=image.relative_to(case).as_posix()), stream)
    if operation == 'undo':
        engine.Engine(root, fixture=True).restore(image)


def verify_case(root, image, request, saved):
    check = unittest.TestCase()
    original, archived, identities = saved['original'], saved['archived'], saved['locks']
    label = (request['operation'], request['entry'], request['continuation'])
    _original_checks.assert_originals_retained(root, original, label)
    check.assertEqual(Base['snapshot'](image), archived, label)
    check.assertEqual({name: private.path_identity(str(root / name)) for name in LOCKS}, identities, label)
    mechanic = engine.Engine(root, fixture=True)
    if request['continuation'] == 'restore':
        report = mechanic.restore(image)
        check.assertEqual(report['stage'], 'placed', label)
        check.assertEqual(Base['snapshot'](root), archived, label)
        check.assertEqual(Base['snapshot'](report['set_aside']), original, label)
        check.assertEqual(state.read_pending(root).stage, 'placed', label)
        with check.assertRaises(storage.StorageError):storage.restore_gate(root)
        with check.assertRaises(state.RestoreError):mechanic.confirm()
    try:
        report = mechanic.undo()
    except state.RestoreError as error:
        check.assertEqual(error.code, 'missing', label)
    else:
        check.assertEqual(report['stage'], 'undone', label)
    check.assertEqual(Base['snapshot'](root), original, label)
    check.assertEqual(Base['snapshot'](image), archived, label)
    check.assertIsNone(state.read_pending(root), label)
    check.assertEqual({name: private.path_identity(str(root / name)) for name in LOCKS}, identities, label)
    check.assertEqual((root / 'unrelated-note').read_bytes(), b'keep this fictional note', label)
    for relative in TEMPORARY:
        check.assertEqual((root / relative).read_bytes(), original[relative], label)
    _original_checks.assert_private_leftovers(root, label)


# Configure this separately loaded instance, not the original module or fixtures.
_original_checks = Probe['CrashTests']()
_GLOBALS['prepare'] = prepare
_GLOBALS['_paths'] = Base['paths']
_GLOBALS['CrashTests'] = lambda: SimpleNamespace(_verify_case=verify_case)


def census(operation):
    with LiveCase() as case:
        _, entries = case.run('operation', operation=operation, cut=-1)
        return entries


@unittest.skipUnless(LIVE_FULL, 'Explicit live-split and preparing-file full matrix only')
class LiveSplitCrashTests(unittest.TestCase):
    def exercise(self, operation, entry, continuation):
        with LiveCase() as case:
            _, trace = case.run('operation', expected=Probe['DEATH'], operation=operation,
                               cut=entry['index'], entry=entry)
            self.assertEqual(trace[-1], entry)
            case.run('verify', operation=operation, entry=entry, continuation=continuation)

    def test_live_split_restore_all_stops_with_both_continuations(self):
        self.assertIs(type(RESTORE_EVENTS), int, 'Pin the live-split restore census before qualification')
        before = _GLOBALS['_CHILDREN_STARTED']
        roster = census('restore')
        self.assertEqual(len(roster), RESTORE_EVENTS, 'Live-split restore census drift')
        self.assertTrue({'copy', 'rename', 'folder-sync', 'receipt'} <= {row['kind'] for row in roster})
        for entry in roster:
            for continuation in ('restore', 'undo'):
                self.exercise('restore', entry, continuation)
        self.assertEqual(_GLOBALS['_CHILDREN_STARTED'] - before, 1 + 4 * RESTORE_EVENTS)

    def test_live_split_undo_all_stops_returns_pair_and_preparing_files(self):
        self.assertIs(type(UNDO_EVENTS), int, 'Pin the live-split undo census before qualification')
        before = _GLOBALS['_CHILDREN_STARTED']
        roster = census('undo')
        self.assertEqual(len(roster), UNDO_EVENTS, 'Live-split undo census drift')
        self.assertTrue({'rename', 'folder-sync', 'receipt'} <= {row['kind'] for row in roster})
        for entry in roster:
            self.exercise('undo', entry, 'undo')
        self.assertEqual(_GLOBALS['_CHILDREN_STARTED'] - before, 1 + 2 * UNDO_EVENTS)


def print_census():
    for operation in ('restore', 'undo'):
        entries = census(operation)
        raw = json.dumps(entries, sort_keys=True, separators=(',', ':')).encode()
        print(json.dumps(dict(operation=operation, events=len(entries),
                              trace_sha256=hashlib.sha256(raw).hexdigest(),
                              child_proof=_GLOBALS['_CASE_PROOFS'][-1]), sort_keys=True), flush=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--restore-case-child']:
        Probe['case_child'](sys.argv[2])
    elif sys.argv[1:] == ['--live-split-census']:
        print_census()
    else:
        unittest.main()
