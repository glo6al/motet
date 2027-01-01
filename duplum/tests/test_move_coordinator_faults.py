"""Exercise coordinator refusals with real transaction and file boundaries."""

from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import move_coordinator, move_import, move_storage, storage
from duplum.move_records import MoveHostOperations

fixture = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name('test_move_coordinator.py'))))


_WRITER = """
import json
import sqlite3
import sys
db = sqlite3.connect(sys.argv[1], timeout=0)
try:
    try:
        db.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as error:
        if 'locked' not in str(error):
            raise
        print('busy')
    else:
        db.execute(*json.loads(sys.argv[2]))
        db.commit()
        print('committed')
finally:
    db.close()
"""


class MoveCoordinatorFaultTests(unittest.TestCase):
    setUp = fixture.PartnerBuildTests.setUp
    enter_fixture = fixture.PartnerBuildTests.enter_fixture
    host_facts = fixture.PartnerBuildTests.host_facts
    run_move = fixture.PartnerBuildTests.run_move

    def test_partner_lifetime_lock_waits_only_for_an_unmarked_host(self):
        for split, expected in ((False, 'waits'), (True, 'already_moved')):
            with self.subTest(split=split), patch.object(
                    move_storage, 'hold_move_locks', side_effect=move_storage.PartnerLocked(split)):
                self.assertEqual(self.run_move(), expected)

    @property
    def published_partner(self):
        return self.d.with_name(storage.DATABASE)

    def partner_state(self):
        with closing(sqlite3.connect(str(self.published_partner))) as db:
            return storage._read_meta(db)['state']

    def run_host_writer(self, sql, parameters=()):
        command = (sys.executable, '-B', '-I', '-c', _WRITER, str(self.h), json.dumps([sql, parameters]))
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as child:
            try:
                out, error = child.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                self.fail('The owned fictional SQLite writer reached its 15-second limit.')
        self.assertEqual(child.returncode, 0, error)
        return out.strip()

    def assert_apply_ends_writer(self, trigger):
        # A copy requires new pages before the original row is deleted. SQLite
        # with max_page_count at its current count fails there with SQLITE_FULL.
        with closing(sqlite3.connect(str(self.h))) as db, db:
            for number in (1, 2, 3):
                record = fixture.owner(number, reply='F' * 60000)
                db.execute('INSERT INTO requests VALUES (?,?)', (fixture.uid(number), json.dumps(record)))
        before = self.h.read_bytes()
        apply = move_import.apply_import_h
        write_copy = MoveHostOperations.write_copy
        abort = move_storage.MoveOperations.abort_move
        commit = move_coordinator.MoveCoordinatorOperations.commit_move
        statements = []
        refusal = []
        sqlite_failure = []
        fault_connection = []
        followup = []

        def observe_abort(operations):
            if fault_connection and operations.db is fault_connection[0]:
                followup.append('rollback')
            return abort(operations)

        def observe_commit(operations):
            if fault_connection and operations.db is fault_connection[0]:
                followup.append('commit')
            return commit(operations)

        def observe_copy(operations, values):
            try:
                return write_copy(operations, values)
            except sqlite3.DatabaseError as error:
                sqlite_failure.append(str(error))
                raise

        def apply_fault(db, d_read, plan, *, expected_digest):
            self.assertTrue(db.in_transaction)
            fault_connection.append(db)
            if trigger:
                db.execute("CREATE TEMP TRIGGER fiction_rollback BEFORE INSERT ON main.owner_copies "
                           "BEGIN SELECT RAISE(ROLLBACK,'fictional rollback'); END")
            else:
                pages, = db.execute('PRAGMA main.page_count').fetchone()
                limit, = db.execute(f'PRAGMA main.max_page_count={pages}').fetchone()
                self.assertEqual(limit, pages)
            db.set_trace_callback(statements.append)
            try:
                apply(db, d_read, plan, expected_digest=expected_digest)
            except move_import.MoveImportRefused as error:
                refusal.append((error.reason, db.in_transaction, len(statements)))
                raise
            self.fail('The fault must end the caller-owned H transaction in SQLite.')

        with patch.object(move_import, 'apply_import_h', apply_fault), \
                patch.object(MoveHostOperations, 'write_copy', observe_copy), \
                patch.object(move_storage.MoveOperations, 'abort_move', observe_abort), \
                patch.object(move_coordinator.MoveCoordinatorOperations, 'commit_move', observe_commit):
            self.assertEqual(self.run_move(), 'waits')
        self.assertTrue(sqlite_failure and any(
            ('fictional rollback' if trigger else 'full') in text.lower() for text in sqlite_failure))
        self.assertEqual(refusal, [('could_not_apply', False, len(statements))], statements)
        self.assertEqual(followup, [])
        self.assertEqual(self.h.read_bytes(), before)
        self.assertEqual(self.partner_state(), 'prepared')

    def test_sqlite_full_leaves_no_followup_statement_on_ended_host_writer(self):
        self.assert_apply_ends_writer(trigger=False)

    def test_trigger_rollback_leaves_no_followup_statement_on_ended_host_writer(self):
        self.assert_apply_ends_writer(trigger=True)

    def test_external_host_commit_between_steps_is_kept_and_the_switch_waits(self):
        write_info = move_coordinator._write_move_info
        changes = (
            ("UPDATE sqlite_sequence SET seq=? WHERE name='owner_changes'", (991,)),
            ('INSERT INTO foreign_ids(id,class) VALUES (?,?)', ('fictional-racer', 'control')),
        )
        for sql, params in changes:
            with self.subTest(sql=sql):
                self.setUp()
                committed = []

                def update_after_publish(*args):
                    write_info(*args)
                    self.assertEqual(self.run_host_writer(sql, params), 'committed')
                    committed.append(self.h.read_bytes())

                with patch.object(move_coordinator, '_write_move_info', update_after_publish):
                    self.assertEqual(self.run_move(with_result=True), fixture.MoveResult('waits', 'E12'))
                self.assertEqual(committed, [self.h.read_bytes()])
                with closing(sqlite3.connect(str(self.h))) as db:
                    self.assertIsNone(storage.read_host_marker(db))
                self.assertEqual(self.partner_state(), 'prepared')

    def test_external_writer_cannot_begin_during_the_host_switch(self):
        apply = move_import.apply_import_h
        reported = []

        def check_busy(db, d_read, plan, *, expected_digest):
            self.assertTrue(db.in_transaction)
            reported.append(self.run_host_writer(
                'INSERT INTO foreign_ids(id,class) VALUES (?,?)', ('fictional-busy', 'control')))
            return apply(db, d_read, plan, expected_digest=expected_digest)

        with patch.object(move_import, 'apply_import_h', check_busy):
            self.assertEqual(self.run_move(), 'moved')
        self.assertEqual(reported, ['busy'])

    def replace_partner_with_same_bytes(self, scope):
        # The open pin keeps the old inode live. An identical second file
        # isolates the identity check from the digest comparison.
        folder = scope.partner
        temporary = 'fictional-replacement.sqlite3'
        with os.fdopen(folder.create(temporary), 'wb') as target:
            target.write(self.published_partner.read_bytes())
        fixture.private_storage.replace_child(folder, temporary, folder, storage.DATABASE)

    def test_published_partner_replacement_before_switch_is_refused_by_the_pin(self):
        write_info = move_coordinator._write_move_info
        before = self.h.read_bytes()
        replaced = []

        def replace_after_publish(scope, *args):
            write_info(scope, *args)
            self.replace_partner_with_same_bytes(scope)
            replaced.append(True)

        with patch.object(move_coordinator, '_write_move_info', replace_after_publish):
            self.assertEqual(self.run_move(), 'waits')
        self.assertEqual(replaced, [True])
        self.assertEqual(self.h.read_bytes(), before)
        self.assertEqual(self.partner_state(), 'prepared')

    def test_partner_replacement_between_switch_and_finish_is_refused_by_the_pin(self):
        flush = move_coordinator._flush_host
        replaced = []

        def flush_then_replace(scope):
            flush(scope)
            self.replace_partner_with_same_bytes(scope)
            replaced.append(True)

        with patch.object(move_coordinator, '_flush_host', flush_then_replace):
            self.assertEqual(self.run_move(), 'layout_unplaced')
        self.assertEqual(replaced, [True])
        with closing(sqlite3.connect(str(self.h))) as db:
            self.assertEqual(storage.read_host_marker(db)['state'], 'split')
        self.assertEqual(self.partner_state(), 'prepared')

    def test_recovered_pending_switch_whose_host_is_now_unmarked_waits(self):
        before = self.h.read_bytes()
        with patch.object(move_coordinator, '_flush_host', side_effect=OSError('fictional power stop')):
            self.assertEqual(self.run_move(), 'waits')
        partner_before = self.published_partner.read_bytes()
        recover = move_storage.recover_move_records
        outcomes = []

        def recover_then_restore_h(path, *, scope, reader):
            result = recover(path, scope=scope, reader=reader)
            outcomes.append(result.action)
            self.assertEqual(result.action, 'step3_pending')
            self.assertFalse(scope._open_files)
            fd = scope.host_database_fd
            os.lseek(fd, 0, os.SEEK_SET)
            self.assertEqual(os.write(fd, before), len(before))
            os.ftruncate(fd, len(before))
            return result

        with patch.object(move_storage, 'recover_move_records', recover_then_restore_h), \
                patch.object(move_storage, 'qualify_move_storage',
                             side_effect=AssertionError('The pending start may not attempt a new move.')), \
                patch.object(move_storage, 'open_partner_finisher',
                             side_effect=AssertionError('An unmarked H may not finish D.')):
            self.assertEqual(self.run_move(), 'waits')
        self.assertEqual(outcomes, ['step3_pending'])
        self.assertEqual(self.h.read_bytes(), before)
        self.assertEqual(self.published_partner.read_bytes(), partner_before)


if __name__ == '__main__':
    unittest.main()
