"""Dormant startup integration on throwaway records and a fixture backup."""
import ast
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import move_backups, move_coordinator, move_storage, private_storage, storage
from duplum.move_result import MoveResult

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
import officer_move_start as start
from attachments_owner_guards import install_for_test

fixture = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name('test_move_coordinator.py'))))
WORDS = json.loads(Path(__file__).with_name('fixtures').joinpath('move_start_wording.json').read_text(encoding='utf-8'))



def fixture_refusal_lines(row, detail, state_dir):
    """Stand-in for the R1 backup command's existing row formatting."""
    if row in ('I17', 'I17b'):
        words = WORDS['I17_many' if row == 'I17' and len(detail.paths) > 1 else row]
        return [words] + [os.path.normpath(os.path.join(state_dir, path)) for path in detail.paths]
    if row == 'I30':
        return [WORDS[row], 'duplum storage backup --list']
    return [WORDS[row]]


_BACKUP = '20261231T134900Z-pre-move-00000000'
_NEWER = '20270101T134900Z-manual-00000001'
_RESULT_FIELDS = {'outcome', 'row', 'backup', 'moved_at', 'follow_up_row'}


class MoveStartTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.PartnerBuildTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.host = self.case.host
        self.h = self.case.h
        self.backups = self.host.parent / 'fictional-backups'
        private_storage.make_private_folder(str(self.backups))
        with closing(sqlite3.connect(str(self.h))) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for table in ('owner_intents', 'owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports',
                          'owner_attachment_payload_permit'):
                db.execute('DROP TABLE ' + table)
            install_for_test(db)

    @contextmanager
    def held_host(self):
        with private_storage.open_folder(str(self.host), private=True) as folder:
            held = storage._lock(folder, str(self.host), storage.HOST_LOCK, record_ownership=True)
            try:
                yield held
            finally:
                private_storage.close_lock(held)

    def run_start(self, make_backup=None, *, verify=lambda name: True, choose=lambda origin: None):
        with self.held_host() as held, private_storage.open_folder(str(self.backups), private=True,
                                                                   writable=True) as folder:
            def copy(scope):
                self.assertEqual(scope._phase, 'backup')
                os.lseek(scope.host_database_fd, 0, os.SEEK_SET)
                name = '20261231T134900Z-pre-move-%08x' % len(tuple(self.backups.iterdir()))
                with os.fdopen(folder.create(name), 'wb') as destination:
                    for part in iter(lambda: os.read(scope.host_database_fd, 65536), b''):
                        destination.write(part)
                saved = (self.backups / name).read_bytes()
                return move_storage.VerifiedBackup(len(saved), hashlib.sha256(saved).hexdigest()), name

            def create(scope):
                return copy(scope) if make_backup is None else make_backup(scope, backups)

            backups = move_backups.MoveBackups(folder, create, verify, fixture_refusal_lines)
            self.start = start.MoveStart(str(self.host), reader=storage.CURRENT_READER,
                                         backups=backups, choose_backup=choose)
            with patch.object(start, 'time', return_value=1001):
                result = self.start.run(held)
                self.lines = self.start.lines(result)
            self.assertEqual(vars(result).keys(), _RESULT_FIELDS)
            return result

    def add_traffic(self):
        with closing(sqlite3.connect(str(self.h))) as db, db:
            db.execute('INSERT INTO requests VALUES (?,?)', (fixture.uid(1), json.dumps(fixture.owner(1))))

    def test_whole_move_with_and_without_traffic_then_split_start(self):
        for traffic in (False, True):
            with self.subTest(traffic=traffic):
                if traffic:
                    self.setUp()
                    self.add_traffic()
                moved = self.run_start()
                self.assertEqual(moved.outcome, 'moved')
                self.assertEqual(start.start_action(moved, False).kind, 'split')
                with closing(sqlite3.connect(str(self.h))) as db:
                    self.assertIsNone(start.check_split_host(db, storage.CURRENT_READER))
                    expected = [(fixture.uid(1),)] if traffic else []
                    self.assertEqual(db.execute('SELECT id FROM owner_copies').fetchall(), expected)
                self.assertEqual(self.run_start(), MoveResult('already_moved'))

    def test_refused_pending_intent_passes_through_unchanged(self):
        before = self.h.read_bytes()
        error = storage.StorageError('origin', 'Fictional prior operation refused.')
        with patch.object(move_storage, '_pending_intents', side_effect=error) as hook:
            self.assertEqual(self.run_start(), MoveResult('origin', 'E15'))
        hook.assert_called_once()
        self.assertEqual(self.h.read_bytes(), before)

    def test_untyped_failures_before_commit_leave_one_file(self):
        operations = ('move_payload_rows', 'read_host_facts', 'drop_shared_request_namespace_guards',
                      'prepare_move_mirror', '_check_host_guards')
        for operation in operations:
            with self.subTest(operation=operation):
                self.setUp()
                before = self.h.read_bytes()
                with patch.object(start, operation, side_effect=TypeError('Fictional operation fault.')) as operation:
                    self.assertEqual(self.run_start(), MoveResult('waits', 'E12'))
                operation.assert_called()
                self.assertEqual(self.h.read_bytes(), before)

    def test_backup_fault_and_unreadable_marker_are_distinct(self):
        def refuse(scope, backups):
            raise TypeError('Fictional backup fault.')

        self.assertEqual(self.run_start(refuse), MoveResult('waits', 'E12'))
        with patch.object(start, '_read_host', side_effect=OSError('Fictional error reading H.')):
            result = self.run_start(refuse)
        self.assertEqual(start.start_action(result, None), start.StartAction('off', storage.HOST_START_REFUSED))

    def test_untyped_error_cannot_select_one_file_on_a_truncated_host(self):
        self.h.write_bytes(b'Fictional damaged records')
        with patch.object(move_coordinator, 'move_records', side_effect=TypeError('Fictional fault.')):
            result = self.run_start()
        self.assertEqual(result, MoveResult('unavailable'))
        self.assertEqual(start.start_action(result, None).kind, 'off')

    def test_untyped_error_with_a_host_journal_leaves_messaging_off(self):
        journal = self.h.with_name(self.h.name + '-journal')
        os.close(private_storage.create_private_file(str(journal)))
        with patch.object(move_coordinator, 'move_records', side_effect=TypeError('Fictional fault.')):
            result = self.run_start()
        self.assertEqual(result, MoveResult('unavailable'))
        self.assertEqual(start.start_action(result, True), start.StartAction('off', storage.HOST_START_REFUSED))
        self.assertEqual(self.lines, [])
        self.assertTrue(journal.exists())

    def test_untyped_error_after_host_commit_rechecks_pending_partner(self):
        with patch.object(move_coordinator, '_flush_host', side_effect=TypeError('Fictional flush fault.')):
            result = self.run_start()
        self.assertEqual(result.outcome, 'finish_later')
        self.assertEqual(start.start_action(result, False), start.StartAction('off', WORDS['A15']))

    def test_untyped_error_after_partner_finishes_rechecks_a_complete_pair(self):
        with patch.object(move_coordinator, 'result_for', side_effect=TypeError('Fictional return fault.')):
            self.assertEqual(self.run_start(), MoveResult('already_moved'))

    def test_backup_refusals_keep_their_rows_and_leave_host_intact(self):
        before = self.h.read_bytes()
        for row in (*sorted(move_backups.REFUSAL_ROWS), 'I38', 'fictional-unmapped'):
            with self.subTest(row=row):
                paths = ('fictional stray',)

                def refuse(scope, backups):
                    backups.refuse(row, SimpleNamespace(paths=paths))

                result = self.run_start(refuse)
                expected_row = 'I17b' if row == 'I38' else row if row in move_backups.REFUSAL_ROWS else None
                self.assertEqual(result.row, expected_row)
                self.assertEqual(result.follow_up_row, None if expected_row in (None, 'I4') else 'E45')
                self.assertEqual(start.start_action(result, True).kind, 'one_file')
                self.assertEqual(self.h.read_bytes(), before)
                lines = (fixture_refusal_lines(expected_row, SimpleNamespace(paths=paths), str(self.host))
                         if expected_row else [WORDS['E12']])
                if expected_row not in (None, 'I4'):
                    lines.append(WORDS['E45'])
                self.assertEqual(self.lines, lines)

    def test_two_backup_paths_remain_in_the_start_only(self):
        paths = ('first fictional file', 'second fictional file')

        def refuse(scope, backups):
            backups.refuse('I17', SimpleNamespace(paths=paths))

        result = self.run_start(refuse)
        self.assertEqual(self.lines, [WORDS['I17_many'],
                                      *(str(self.host / path) for path in paths), WORDS['E45']])
        self.assertTrue(all(path not in repr(result) for path in paths))
        self.assertEqual(result.row, 'I17')

    def test_rendering_checks_the_specific_pre_move_backup_before_printing(self):
        for verified in (True, False):
            for outcome, row in (('moved', 'E17'), ('finished_pending', 'E32b')):
                with self.subTest(verified=verified, row=row):
                    self.setUp()
                    self.run_start(verify=lambda name: verified and name == _BACKUP)
                    result = MoveResult(outcome, row, _BACKUP)
                    heading = [WORDS['E32b']] if row == 'E32b' else []
                    if verified:
                        self.assertEqual(self.start.lines(result), heading +
                                         [WORDS['E17'], 'The backup from before the move is in:',
                                          str(self.backups / _BACKUP)])
                    else:
                        self.assertEqual(self.start.lines(result), heading + [WORDS['E17b']])

    def test_e14_and_e15_choose_checked_backup_at_print_time_only_on_split_host(self):
        requested = []
        selection = None

        def choose(origin):
            requested.append(origin)
            return selection

        adapter = move_backups.MoveBackups(SimpleNamespace(path=str(self.backups)), None, None, None)
        move = start.MoveStart(str(self.host), reader=storage.CURRENT_READER,
                               backups=adapter, choose_backup=choose)
        for outcome, row in (('partner_missing', 'E14'), ('origin', 'E15')):
            result = MoveResult(outcome, row)
            self.assertEqual(move.lines(result),
                             [WORDS[row], 'To see your backups:', 'duplum storage backup --list'])
        self.assertFalse(requested)
        self.assertEqual(self.run_start().outcome, 'moved')
        for outcome, row in (('partner_missing', 'E14'), ('origin', 'E15')):
            result = MoveResult(outcome, row)
            for selection, caption in (
                (None, 'To see your backups:'),
                ((_BACKUP, 'pre-move'), 'The backup made before the move is in:'),
                ((_NEWER, 'newer'), 'Your newest good backup of these records is in:'),
            ):
                with self.subTest(row=row, selection=selection):
                    lines = move.lines(result)
                    self.assertEqual(lines[:2], [WORDS[row], caption])
                    if selection is None:
                        self.assertEqual(lines[2:], ['duplum storage backup --list'])
                    else:
                        folder = str(self.backups / selection[0])
                        self.assertEqual(lines[2:4], [folder, 'To restore it:'])
                        self.assertIn(folder, lines[4])
        self.assertEqual(len(requested), 6)
        self.assertEqual(len(set(requested)), 1)

    def test_split_host_refuses_each_damaged_tombstone_digest_and_marker(self):
        self.assertEqual(self.run_start().outcome, 'moved')
        with closing(sqlite3.connect(str(self.h))) as db:
            for table in storage.TOMBSTONES:
                with self.subTest(tombstone=table):
                    db.execute('BEGIN')
                    db.execute('DROP TABLE ' + table)
                    db.execute('CREATE TABLE ' + table + ' (unavailable INTEGER)')
                    actual = start.check_split_host(db, storage.CURRENT_READER)
                    db.rollback()
                    self.assertEqual(actual, 'schema_tombstones')
            for sql, reason in (
                ('DELETE FROM duplum_partner_digest', 'schema_digest'),
                ('PRAGMA user_version=0', 'schema_marker'),
                ('CREATE VIEW fictional_view AS SELECT 1', 'schema_objects'),
                ('ALTER TABLE controls ADD COLUMN fictional_extra TEXT', 'schema_tables'),
                ('CREATE INDEX fictional_index ON controls(id)', 'schema_indexes'),
                ('DROP TRIGGER owner_attachment_guard_v1_controls_update', 'schema_triggers'),
            ):
                with self.subTest(sql=sql):
                    db.execute('BEGIN')
                    db.execute(sql)
                    actual = start.check_split_host(db, storage.CURRENT_READER)
                    db.rollback()
                    self.assertEqual(actual, reason)
            db.execute('BEGIN')
            db.execute('DROP TRIGGER owner_attachment_guard_v1_controls_update')
            db.execute('CREATE TRIGGER owner_attachment_guard_v1_controls_update '
                       'BEFORE UPDATE ON controls BEGIN SELECT 1; END')
            actual = start.check_split_host(db, storage.CURRENT_READER)
            db.rollback()
            self.assertEqual(actual, 'schema_triggers')
            self.assertIsNone(start.check_split_host(db, storage.CURRENT_READER))


class MoveWordingTests(unittest.TestCase):
    def test_every_outcome_has_a_checked_start_action(self):
        outcomes = {
            'moved': ('split', None), 'finished_pending': ('split', None), 'already_moved': ('split', None),
            'waits': ('one_file', None), 'unrecognised': ('one_file', None),
            'storage_unsupported': ('one_file', None), 'backup': ('one_file', None),
            'finish_later': ('off', 'A15'), 'commit_unknown': ('off', 'A15'),
            'layout_unplaced': ('off', 'A16'), 'superjournal': ('off', 'A16'), 'host_prepared': ('off', 'A16'),
            'origin': ('off', 'A9'), 'partner_missing': ('off', 'A9'),
            'unavailable': ('off', None),
        }
        from duplum.move_result import _ROWS
        self.assertEqual(outcomes.keys(), _ROWS.keys())
        for outcome, (action, page) in outcomes.items():
            with self.subTest(outcome=outcome):
                result = MoveResult(outcome, _ROWS[outcome])
                reason = storage.HOST_START_REFUSED if outcome == 'unavailable' else WORDS.get(page)
                expected = start.StartAction(action, reason)
                self.assertEqual(start.start_action(result, action == 'one_file'), expected)
                if action == 'one_file':
                    self.assertEqual(start.start_action(result, False).kind, 'off')
                    self.assertEqual(start.start_action(result, None).kind, 'off')
        self.assertEqual(start.start_action(MoveResult('fictional-outcome'), True).kind, 'off')

    def test_rendered_rows_match_the_approved_wording(self):
        from duplum.move_result import _ROWS
        list_backup = 'duplum storage backup --list'
        adapter = move_backups.MoveBackups(SimpleNamespace(path='fictional-backup-root'), None, None, None)
        move = start.MoveStart('fictional-host', reader=storage.CURRENT_READER,
                               backups=adapter, choose_backup=lambda origin: None)
        for outcome, row in _ROWS.items():
            with self.subTest(outcome=outcome):
                if outcome in ('already_moved', 'unavailable'):
                    lines = []
                elif outcome == 'backup':
                    lines = [WORDS['E12']]
                elif row in ('E14', 'E15'):
                    lines = [WORDS[row], 'To see your backups:', list_backup]
                elif row == 'E17':
                    lines = [WORDS['E17b']]
                elif row == 'E32b':
                    lines = [WORDS[row], WORDS['E17b']]
                elif row == 'E38':
                    lines = [WORDS[row],
                             'Your records from before the move are in the backup made before it. To see your backups:',
                             list_backup]
                else:
                    lines = [WORDS[row]]
                self.assertEqual(move.lines(MoveResult(outcome, row)), lines)

    def test_pure_lines_can_be_used_without_a_host_start_adapter(self):
        from duplum.move_wording import move_lines

        result = MoveResult('commit_unknown', 'E32', 'fictional-backup')
        self.assertEqual(move_lines(result, backup_root='fictional backups'),
                         [WORDS['E32'], 'The backup made before the move is kept in:',
                          'fictional backups/fictional-backup'])
        self.assertEqual(move_lines(MoveResult('unavailable'), backup_root='fictional backups'), [])

    def test_no_product_module_assigns_the_move_stop_hook(self):
        paths = [path for root in (ROOT / 'src', ROOT / 'duplum/src', ROOT / 'scripts')
                 for path in root.rglob('*.py')]
        self.assertTrue(paths)
        for path in paths:
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = [alias.name for alias in node.names]
                    if isinstance(node, ast.ImportFrom):
                        names.append(node.module or '')
                    self.assertFalse(any(name.rsplit('.', 1)[-1] == 'officer_move_start' for name in names),
                                     str(path.relative_to(ROOT)))
                if (isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del))
                        and isinstance(node.value, ast.Name) and node.value.id == 'move_stop'):
                    self.assertNotEqual(node.attr, 'reached', str(path.relative_to(ROOT)))


if __name__ == '__main__':
    unittest.main()
