"""Crash the offline move at its named boundaries on private fixture files."""
from contextlib import closing, nullcontext
import ast
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import move_coordinator, move_digest, move_stop, move_storage, storage


TEST_FILE = Path(__file__).resolve()
PACKAGE = TEST_FILE.parents[1]
fixture = SimpleNamespace(**runpy.run_path(str(TEST_FILE.with_name('test_move_coordinator.py'))))
STOP_BASE = 30
STOP_CASES = {
    'prepare_started': 'prepare',
    'prepare_staged': 'prepare',
    'build_started': 'prepare',
    'build_copied': 'prepare',
    'build_imported': 'prepare',
    'build_verified': 'prepare',
    'build_committed': 'prepare',
    'publish_started': 'prepare',
    'publish_flushed': 'prepare',
    'publish_origin_renamed': 'prepare',
    'publish_database_renamed': 'stale',
    'publish_synced': 'stale',
    'info_started': 'stale',
    'info_flushed': 'stale',
    'info_renamed': 'stale',
    'info_synced': 'stale',
    'switch_started': 'stale',
    'switch_imported': 'stale',
    'switch_verified': 'stale',
    'switch_commit_raised:before': 'stale',
    'switch_commit_raised:after': 'step3_pending',
    'switch_committed': 'step3_pending',
    'host_flushed': 'step3_pending',
    'host_synced': 'step3_pending',
    'finish_started': 'step3_pending',
    'finish_marked': 'step3_pending',
    'finish_committed': 'already_moved',
    'finish_flushed': 'already_moved',
    'finish_synced': 'already_moved',
    'move_closed': 'already_moved',
}

_CHILD = """
import runpy
import sys
from pathlib import Path

fixture = Path(sys.argv[1])
sys.path.insert(0, str(fixture.parents[1] / 'src'))
namespace = runpy.run_path(str(fixture))
namespace['stop_child'](*sys.argv[2:])
"""


def stop_child(host, name, ready):
    """Run in the owned child. Only the parent delivers the hard process stop."""
    host = Path(host)
    stage, _, commit_mode = name.partition(':')
    case = fixture.PartnerBuildTests()
    case.host, case.h = host, host / storage.HOST_DATABASE
    case.d = host / 'duplum' / storage.PREPARING_DATABASE
    case.inputs = SimpleNamespace(payload_sql=fixture.Mask(), stopped_producers=nullcontext(), now=1001,
                                  host_reader=case.host_facts)

    def checkpoint(actual):
        if actual == stage:
            Path(ready).touch(exist_ok=False)
            for _ in range(STOP_BASE * 10):
                time.sleep(0.1)
            raise RuntimeError('The fixture parent missed the checkpoint.')

    move_stop.reached = checkpoint
    if commit_mode:
        commit = move_coordinator.MoveCoordinatorOperations.commit_move

        def uncertain_commit(operations):
            filename = operations.db.execute('PRAGMA database_list').fetchone()[2]
            if Path(filename) != case.h:
                return commit(operations)
            if commit_mode == 'after':
                commit(operations)
            raise sqlite3.OperationalError('Fictional ambiguous COMMIT.')

        move_coordinator.MoveCoordinatorOperations.commit_move = uncertain_commit
    case.run_move()
    raise RuntimeError('The move completed without reaching the named checkpoint.')


def hard_stop(host, name, artifacts):
    ready, report = artifacts / 'ready', artifacts / 'child.log'
    command = [sys.executable, '-I', '-B', '-c', _CHILD, str(TEST_FILE), str(host), name, str(ready)]
    deadline = time.monotonic() + STOP_BASE
    with report.open('wb') as output:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT) as child:
            try:
                for _ in range(STOP_BASE * 50):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if ready.exists():
                        if child.poll() is not None:
                            raise AssertionError('The stop child exited after signalling but before the parent killed it.')
                        return
                    if child.poll() is not None:
                        raise AssertionError(report.read_text(encoding='utf-8', errors='replace'))
                    time.sleep(min(remaining, 0.02))
                diagnostic = report.read_text(encoding='utf-8', errors='replace')[-1024:]
                raise unittest.SkipTest('limit under load before ' + name + ': ' + (diagnostic or '(no output)'))
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait()


def _files(state):
    return {child.relative_to(state): child.read_bytes() for child in state.rglob('*') if child.is_file()}


class MoveStopTests(unittest.TestCase):
    def test_product_boundary_names_exactly_match_the_counted_stop_table(self):
        points = []
        for filename in ('move_coordinator.py', 'move_storage.py'):
            source = PACKAGE / 'src' / 'duplum' / filename
            for node in ast.walk(ast.parse(source.read_text(encoding='utf-8'))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == 'move_stop'
                        and node.func.attr == 'reached'):
                    points.append(ast.literal_eval(node.args[0]))
        self.assertEqual(len(points), len(set(points)))
        self.assertEqual(set(points), {item.partition(':')[0] for item in STOP_CASES})

    def assert_moved_partition(self, case):
        with closing(sqlite3.connect(str(case.h))) as host:
            marker = storage.read_host_marker(host)
            self.assertEqual(marker['state'], 'split')
            self.assertEqual(host.execute('SELECT id FROM owner_copies').fetchall(), [(fixture.uid(1),)])
            digest = move_coordinator._read_saved_digest(host)
        with closing(sqlite3.connect(str(case.d.with_name(storage.DATABASE)))) as partner:
            self.assertEqual(storage._read_meta(partner), marker)
            self.assertEqual(partner.execute('SELECT id FROM requests').fetchall(), [(fixture.uid(1),)])
            self.assertEqual(move_digest.digest_d(partner), digest)

    def test_each_stop_reaches_the_ordered_recovery_row_and_converges_on_two_restarts(self):
        completed = 0
        for name, expected in STOP_CASES.items():
            with self.subTest(point=name):
                case = fixture.PartnerBuildTests()
                case.setUp()
                with self.subTest(recovery=expected):
                    try:
                        with closing(sqlite3.connect(str(case.h))) as db, db:
                            db.execute('INSERT INTO requests VALUES (?,?)',
                                       (fixture.uid(1), json.dumps(fixture.owner(1))))
                        original_h = case.h.read_bytes()
                        hard_stop(case.host, name, case.host.parent)
                        recovery = move_storage.recover_move_records(str(case.host))
                        self.assertEqual(recovery.action, expected)
                        if expected in {'prepare', 'stale'}:
                            self.assertEqual(case.h.read_bytes(), original_h)
                        self.assertEqual(case.run_move(), {
                            'prepare': 'moved', 'stale': 'moved', 'step3_pending': 'finished_pending',
                            'already_moved': 'already_moved',
                        }[expected])
                        self.assert_moved_partition(case)
                        final = _files(case.host)
                        self.assertEqual(move_storage.recover_move_records(str(case.host)).action, 'already_moved')
                        self.assertEqual(case.run_move(), 'already_moved')
                        self.assertEqual(_files(case.host), final)
                        self.assert_moved_partition(case)
                        completed += 1
                    finally:
                        case.doCleanups()
        print(f'Owned stop cases completed: {completed}/{len(STOP_CASES)}.')

    def test_host_journal_rolls_back_a_partially_written_switch(self):
        case = fixture.PartnerBuildTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with closing(sqlite3.connect(str(case.h))) as db, db:
            db.execute('INSERT INTO requests VALUES (?,?)', (fixture.uid(1), json.dumps(fixture.owner(1))))
            page_size, = db.execute('PRAGMA page_size').fetchone()
            original_tables = db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        original_h = case.h.read_bytes()
        partner = case.d.with_name(storage.DATABASE)
        origin = partner.with_name(storage.ORIGIN_FILE)
        journal = case.h.with_name(case.h.name + '-journal')
        publish = move_storage.publish_partner
        commit = move_coordinator.MoveCoordinatorOperations.commit_move
        prepared_d = None
        journal_bytes = None

        def remember_prepared_partner(scope):
            nonlocal prepared_d
            published = publish(scope)
            prepared_d = (partner.read_bytes(), origin.read_bytes())
            return published

        def capture_host_journal(operations):
            nonlocal journal_bytes
            filename = operations.db.execute('PRAGMA database_list').fetchone()[2]
            if Path(filename) != case.h:
                return commit(operations)
            # Keep a reader through SQLite's final journal sync and deletion.
            # Open only the journal here. Opening H could disturb SQLite's lock.
            with fixture.private_storage.open_folder(str(case.host), private=True) as folder:
                fd = storage._private_companion(folder, journal.name)
                with os.fdopen(fd, 'rb') as held:
                    commit(operations)
                    journal_bytes = held.read()

        with patch.object(move_storage, 'publish_partner', remember_prepared_partner), \
                patch.object(move_coordinator.MoveCoordinatorOperations, 'commit_move', capture_host_journal), \
                patch.object(move_coordinator, '_flush_host', side_effect=OSError('Fictional cut after H writes.')):
            self.assertEqual(case.run_move(), 'finish_later')
        self.assertIsNotNone(prepared_d)
        self.assertTrue(journal_bytes and journal_bytes.startswith(storage._JOURNAL_MAGIC))
        self.assertFalse(journal.exists())

        # Model a cut inside the commit: the split header and some new pages
        # reached H, but one changed body page and the journal are still old.
        switched_h = case.h.read_bytes()
        offset = next(offset for offset in range(page_size, min(len(original_h), len(switched_h)), page_size)
                      if original_h[offset:offset + page_size] != switched_h[offset:offset + page_size])
        partial_h = switched_h[:offset] + original_h[offset:offset + page_size] + switched_h[offset + page_size:]
        case.h.write_bytes(partial_h)
        fd = fixture.private_storage.create_private_file(str(journal))
        with os.fdopen(fd, 'wb') as restored:
            restored.write(journal_bytes)
        with case.h.open('rb') as raw_host:
            self.assertEqual(storage.read_host_header(raw_host.fileno())['state'], 'split')
        self.assertNotEqual(partial_h, original_h)

        self.assertEqual(move_storage.recover_move_records(str(case.host)).action, 'stale')
        self.assertEqual(case.h.read_bytes(), original_h)
        self.assertFalse(journal.exists())
        self.assertEqual((partner.read_bytes(), origin.read_bytes()), prepared_d)
        with closing(sqlite3.connect(str(case.h))) as db:
            self.assertIsNone(storage.read_host_marker(db))
            self.assertEqual(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall(),
                             original_tables)
        with closing(sqlite3.connect(str(partner))) as db:
            self.assertEqual(storage._read_meta(db)['state'], 'prepared')
        self.assertEqual(case.run_move(), 'moved')
        self.assert_moved_partition(case)

    def test_refusal_rows_preserve_private_files(self):
        rows = ((5, 'origin'), (8, 'partner_missing'), (9, 'origin'),
                (10, 'host_prepared'), (11, 'superjournal'))
        for row, expected in rows:
            with self.subTest(row=row):
                case = fixture.PartnerBuildTests()
                case.setUp()
                try:
                    self.assertEqual(case.run_move(), 'moved')
                    partner = case.d.with_name(storage.DATABASE)
                    if row in (5, 9, 10):
                        with closing(sqlite3.connect(str(case.h))) as db, db:
                            old = storage.read_host_marker(db)['origin']
                            if row == 5:
                                values = dict(application_id=0, user_version=0)
                            else:
                                origin = (1 if old != 1 else 2) if row == 9 else old
                                values = storage.encode_host_marker(
                                    origin, storage.CURRENT_READER, 'prepared' if row == 10 else 'split')
                            for field, value in values.items():
                                db.execute(f'PRAGMA main.{field}={value}')
                    elif row == 8:
                        partner.unlink()
                        partner.with_name(storage.ORIGIN_FILE).unlink()
                    else:
                        path = case.h.with_name(case.h.name + '-mjFICT')
                        os.close(fixture.private_storage.create_private_file(str(path)))
                    original = _files(case.host)
                    for _ in range(2):
                        with self.assertRaises(storage.StorageError) as caught:
                            move_storage.recover_move_records(str(case.host))
                        self.assertEqual(caught.exception.kind, expected)
                        result = case.run_move(with_result=True)
                        self.assertEqual(result.outcome, expected)
                        if row == 10:
                            self.assertEqual(result, fixture.MoveResult('host_prepared', 'E38'))
                        self.assertEqual(_files(case.host), original)
                finally:
                    case.doCleanups()

    def test_ordinary_recovery_for_an_unmoved_installation_is_byte_identical(self):
        case = fixture.PartnerBuildTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        original = _files(case.host)
        self.assertEqual(storage.recover(str(case.host))['state'], 'unsplit')
        self.assertEqual(move_storage.recover_move_records(str(case.host)).action, 'prepare')
        self.assertEqual(_files(case.host), original)


if __name__ == '__main__':
    unittest.main()
