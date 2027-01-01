"""Exercise coordinator refusals with real transaction and file boundaries."""

from contextlib import closing, contextmanager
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
            self.assertEqual(self.run_move(), 'finish_later')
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

    def test_busy_sqlite_during_finish_leaves_a_pending_move(self):
        child_program = """
import sqlite3,sys
from pathlib import Path
with sqlite3.connect(sys.argv[1], isolation_level=None) as db:
    db.execute('BEGIN ' + sys.argv[3])
    db.execute('SELECT state FROM duplum_meta').fetchall()
    Path(sys.argv[2]).touch(exist_ok=False)
    sys.stdin.read()
"""
        for mode in ('IMMEDIATE', 'DEFERRED'):
            with self.subTest(mode=mode):
                self.setUp()
                opener = move_storage.open_partner_finisher

                @contextmanager
                def busy(scope):
                    ready = self.host.parent / 'busy-ready'
                    command = [sys.executable, '-B', '-I', '-c', child_program,
                               str(self.published_partner), str(ready), mode]
                    deadline = time.monotonic() + 25
                    with subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                        try:
                            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                                time.sleep(0.01)
                            self.assertTrue(ready.exists(), 'The competing fixture never acquired its reservation.')
                            with opener(scope) as db:
                                yield db
                        finally:
                            child.kill()
                            child.communicate(timeout=1)

                with patch.object(move_storage, 'open_partner_finisher', busy):
                    self.assertEqual(self.run_move(), 'finish_later')
                self.assertEqual(self.partner_state(), 'prepared')
                self.assertEqual(self.run_move(), 'finished_pending')

    def test_finish_commit_and_each_flush_or_barrier_can_wait_for_next_start(self):
        for point in ('finish-commit', 'H-flush', 'H-barrier', 'D-flush', 'D-barrier'):
            with self.subTest(point=point):
                self.setUp()
                operations = move_coordinator.MoveCoordinatorOperations
                real_commit = operations.commit_move
                flush = fixture.private_storage.full_flush
                barrier = fixture.private_storage.folder_barrier

                def commit(ops):
                    path = Path(ops.db.execute('PRAGMA database_list').fetchone()[2])
                    if point == 'finish-commit' and path.name == storage.DATABASE:
                        raise OSError('Fictional finish commit error.')
                    return real_commit(ops)

                @contextmanager
                def failures(scope, *args, **kwargs):
                    def reject_flush(fd):
                        if point == ('H-flush' if fd == scope.host_database_fd else 'D-flush'):
                            raise OSError('Fictional flush error.')
                        return flush(fd)

                    def reject_barrier(folder, fd):
                        if point == ('H-barrier' if fd == scope.host_database_fd else 'D-barrier'):
                            raise OSError('Fictional barrier error.')
                        return barrier(folder, fd)

                    with patch.object(fixture.private_storage, 'full_flush', reject_flush), \
                            patch.object(fixture.private_storage, 'folder_barrier', reject_barrier):
                        yield

                real_finish = move_coordinator._finish_outcome
                real_flush_host = move_coordinator._flush_host

                def finish(scope, *args, **kwargs):
                    if point.startswith('D-'):
                        with failures(scope):
                            return real_finish(scope, *args, **kwargs)
                    return real_finish(scope, *args, **kwargs)

                def flush_host(scope):
                    if point.startswith('H-'):
                        with failures(scope):
                            return real_flush_host(scope)
                    return real_flush_host(scope)

                with patch.object(operations, 'commit_move', commit), \
                        patch.object(move_coordinator, '_finish_outcome', finish), \
                        patch.object(move_coordinator, '_flush_host', flush_host):
                    self.assertEqual(self.run_move(), 'finish_later')
                with closing(sqlite3.connect(str(self.h))) as db:
                    self.assertEqual(storage.read_host_marker(db)['state'], 'split')

    def test_recovery_refusal_uses_the_raw_host_state(self):
        modules = (storage, move_storage, move_coordinator, move_import, move_coordinator.move_journals,
                   move_coordinator.move_preflight)
        constructors = {'StorageError', 'PartnerJournalMode', '_refuse'}
        kinds = set()
        for module in modules:
            tree = ast.parse(Path(module.__file__).read_text(encoding='utf-8'))
            for call in ast.walk(tree):
                if not isinstance(call, ast.Call) or not call.args:
                    continue
                name = getattr(call.func, 'attr', getattr(call.func, 'id', None))
                first = call.args[0]
                if name in constructors and isinstance(first, ast.Constant) and isinstance(first.value, str):
                    kinds.add(first.value)
        kinds.update(('locked', 'fictional_new_kind'))
        self.assertIn('journal_mode', kinds)
        split_outcomes = {'reader': 'already_moved', 'locked': 'already_moved',
                          'origin': 'origin', 'partner_missing': 'partner_missing'}
        unmarked_outcomes = {'origin', 'partner_missing', 'storage_unsupported', 'layout_unplaced', 'unrecognised'}
        raw_outcomes = {'fresh', 'host_prepared', 'superjournal'}
        for state in ('unmarked', 'split', 'unknown'):
            self.setUp()
            if state == 'split':
                self.assertEqual(self.run_move(), 'moved')
            if state == 'unknown':
                journal = self.h.with_name(self.h.name + '-journal')
                with os.fdopen(fixture.private_storage.create_private_file(str(journal)), 'wb') as stream:
                    stream.write(b'\xd9')
            before = {p: p.read_bytes() for p in self.host.rglob('*') if p.is_file()}
            for kind in sorted(kinds):
                with self.subTest(state=state, kind=kind):
                    error = storage.StorageError(kind, 'Fictional checked recovery refusal.')
                    with patch.object(move_storage, '_recover_locked', side_effect=error):
                        if kind in raw_outcomes:
                            expected = kind
                        elif state == 'split':
                            expected = split_outcomes.get(kind, 'layout_unplaced')
                        elif state == 'unmarked':
                            expected = ('unrecognised' if kind == 'journal_mode'
                                        else kind if kind in unmarked_outcomes else 'waits')
                        else:
                            expected = 'unavailable'
                        self.assertEqual(self.run_move(), expected)
                    self.assertEqual({p: p.read_bytes() for p in self.host.rglob('*') if p.is_file()}, before)

    def test_split_host_header_refusals_keep_the_moved_state(self):
        for impairment, outcome in (('wal', 'layout_unplaced'), ('reader', 'already_moved')):
            with self.subTest(impairment=impairment):
                self.setUp()
                self.assertEqual(self.run_move(), 'moved')
                with closing(sqlite3.connect(str(self.h))) as db, db:
                    if impairment == 'wal':
                        self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
                    else:
                        marker = storage.read_host_marker(db)
                        version = storage.encode_host_marker(marker['origin'], storage.CURRENT_READER + 1,
                                                             'split')['user_version']
                        db.execute(f'PRAGMA user_version={version}')
                before = {p: p.read_bytes() for p in self.host.rglob('*') if p.is_file()}
                with patch.object(storage, '_connect', side_effect=AssertionError('SQLite opened H.')):
                    self.assertEqual(self.run_move(), outcome)
                self.assertEqual({p: p.read_bytes() for p in self.host.rglob('*') if p.is_file()}, before)

    def test_release_failures_keep_the_completed_outcome(self):
        for resource in ('exclusion', 'H', 'D'):
            with self.subTest(resource=resource):
                self.setUp()
                held = {}
                flush_host = move_coordinator._flush_host
                close_lock = fixture.private_storage.close_lock
                released = []

                @contextmanager
                def exclusion():
                    yield
                    if resource == 'exclusion':
                        released.append(resource)
                        raise ValueError('Fictional exclusion release failure.')

                def remember(scope):
                    held.update(H=scope.host_lock_fd, D=scope.partner_lock_fd)
                    flush_host(scope)

                def close(fd):
                    close_lock(fd)
                    if fd == held.get(resource) and not released:
                        released.append(resource)
                        raise OSError('Fictional lock release failure.')

                self.inputs.stopped_producers = exclusion()
                with patch.object(move_coordinator, '_flush_host', remember), \
                        patch.object(fixture.private_storage, 'close_lock', close), \
                        self.assertLogs(move_coordinator.__name__, level='WARNING'):
                    self.assertEqual(self.run_move(), 'moved')
                self.assertEqual(released, [resource])
                self.assertEqual(move_storage.recover_move_records(str(self.host)).action, 'already_moved')

    def test_typed_finisher_error_uses_the_split_host_rule(self):
        for kind, outcome in (('reader', 'already_moved'), ('locked', 'already_moved'),
                              ('origin', 'origin'), ('partner_missing', 'partner_missing'),
                              ('fictional_new_kind', 'layout_unplaced')):
            with self.subTest(kind=kind):
                self.setUp()
                error = storage.StorageError(kind, 'Fictional checked finisher refusal.')
                with patch.object(move_storage, 'open_partner_finisher', side_effect=error):
                    self.assertEqual(self.run_move(), outcome)
                with closing(sqlite3.connect(str(self.h))) as db:
                    self.assertEqual(storage.read_host_marker(db)['state'], 'split')

    def test_untyped_error_at_a_split_start_is_unavailable(self):
        self.assertEqual(self.run_move(), 'moved')
        for error in (OSError('Fictional I/O fault.'), sqlite3.OperationalError('Fictional SQLite fault.')):
            with self.subTest(error=type(error).__name__):
                with patch.object(move_storage, '_recover_for_move', side_effect=error):
                    self.assertEqual(self.run_move(), 'unavailable')

    def test_pending_move_durably_flushes_host_before_opening_the_finisher(self):
        with patch.object(move_coordinator, '_flush_host', side_effect=OSError('Fictional power stop.')):
            self.assertEqual(self.run_move(), 'finish_later')
        flush, open_finish = move_coordinator._flush_host, move_storage.open_partner_finisher
        events = []

        def observe_flush(scope):
            flush(scope)
            events.append('H flushed')

        def observe_finish(scope):
            events.append('D opened')
            return open_finish(scope)

        with patch.object(move_coordinator, '_flush_host', observe_flush), \
                patch.object(move_storage, 'open_partner_finisher', observe_finish):
            self.assertEqual(self.run_move(), 'finished_pending')
        self.assertEqual(events, ['H flushed', 'D opened'])

    def test_late_pins_after_the_openers_decide_whether_to_commit(self):
        verify = move_coordinator._verify_switched_host
        mark = move_coordinator.MoveCoordinatorOperations.finish_partner_marker
        for stage, method, outcome in (('switch', 'check_paths', 'waits'),
                                       ('switch', 'check_partner', 'waits'),
                                       ('finish', 'check_partner', 'layout_unplaced')):
            with self.subTest(stage=stage, method=method):
                self.setUp()
                original = getattr(move_storage._MoveScope, method)
                armed = False
                before = self.h.read_bytes()

                def verify_then_arm(*args):
                    nonlocal armed
                    verify(*args)
                    armed = stage == 'switch'

                def mark_then_arm(ops):
                    nonlocal armed
                    mark(ops)
                    armed = stage == 'finish'

                def check(scope):
                    if armed:
                        raise storage.StorageError('changed', 'Fictional late pin mismatch.')
                    return original(scope)

                with patch.object(move_coordinator, '_verify_switched_host', verify_then_arm), \
                        patch.object(move_coordinator.MoveCoordinatorOperations, 'finish_partner_marker', mark_then_arm), \
                        patch.object(move_storage._MoveScope, method, check):
                    self.assertEqual(self.run_move(), outcome)
                if stage == 'switch':
                    self.assertEqual(self.h.read_bytes(), before)
                self.assertEqual(self.partner_state(), 'prepared')

    def test_finish_checks_integrity_schema_and_saved_digest_separately(self):
        integrity = move_storage.MoveOperations.partner_integrity
        check_schema = storage.check_split_schema
        read_saved = move_coordinator.MoveCoordinatorOperations.saved_partner_digest
        flush = move_coordinator._flush_host
        for fault in ('integrity', 'schema', 'missing-row', 'missing-table', 'value'):
            with self.subTest(fault=fault):
                self.setUp()
                finishing = False

                def mark_finishing(scope):
                    nonlocal finishing
                    flush(scope)
                    if fault == 'missing-table':
                        with closing(sqlite3.connect(str(self.h))) as db, db:
                            db.execute('DROP TABLE duplum_partner_digest')
                    finishing = True

                def checked_integrity(ops):
                    if finishing and fault == 'integrity':
                        return SimpleNamespace(fetchall=lambda: [('fictional damage',)])
                    return integrity(ops)

                def checked_schema(*args, **kwargs):
                    if finishing and fault == 'schema':
                        return 'fictional damage'
                    return check_schema(*args, **kwargs)

                def saved(ops):
                    if finishing and fault == 'value':
                        raise ValueError('Fictional bad digest value.')
                    return [] if finishing and fault == 'missing-row' else read_saved(ops)

                with patch.object(move_coordinator, '_flush_host', mark_finishing), \
                        patch.object(move_storage.MoveOperations, 'partner_integrity', checked_integrity), \
                        patch.object(storage, 'check_split_schema', checked_schema), \
                        patch.object(move_coordinator.MoveCoordinatorOperations, 'saved_partner_digest', saved):
                    self.assertEqual(self.run_move(), 'layout_unplaced')
                self.assertEqual(self.partner_state(), 'prepared')

    def test_each_import_verifier_can_refuse_before_its_commit(self):
        for verifier in ('verify_import_d', 'verify_import_h'):
            with self.subTest(verifier=verifier):
                self.setUp()
                before = self.h.read_bytes()
                with patch.object(move_import, verifier, side_effect=ValueError('Fictional verification failure.')):
                    self.assertEqual(self.run_move(), 'waits')
                self.assertEqual(self.h.read_bytes(), before)
                self.assertEqual(self.published_partner.exists(), verifier == 'verify_import_h')

    def test_switch_refuses_unknown_indexes_and_triggers_in_its_snapshot(self):
        catalogue = move_coordinator._moved_catalogue
        additions = ('CREATE INDEX fictional_nonce_lookup ON peer_nonces(nonce)',
                     'CREATE TRIGGER fictional_nonce_guard BEFORE DELETE ON peer_nonces BEGIN SELECT 1; END')
        for sql in additions:
            with self.subTest(sql=sql):
                self.setUp()
                before = self.h.read_bytes()
                first = True

                def with_unknown_object(db):
                    nonlocal first
                    if first:
                        first = False
                        db.execute(sql)
                    return catalogue(db)

                with patch.object(move_coordinator, '_moved_catalogue', with_unknown_object):
                    self.assertEqual(self.run_move(), 'waits')
                self.assertEqual(self.h.read_bytes(), before)

    def test_step_one_distinguishes_host_shape_from_staging_faults(self):
        integrity = move_storage.MoveOperations.partner_integrity
        schema = storage.check_split_schema
        copy_row = move_coordinator.MoveCoordinatorOperations.insert_whole_row
        for fault, outcome in (
                ('table', 'unrecognised'), ('index', 'unrecognised'), ('rowid', 'unrecognised'),
                ('schema', 'unrecognised'), ('read-back', 'waits'), ('integrity', 'waits')):
            with self.subTest(fault=fault):
                self.setUp()
                with closing(sqlite3.connect(str(self.h))) as db, db:
                    if fault == 'table':
                        db.execute('DROP TABLE peer_nonces')
                    elif fault == 'index':
                        db.execute('DROP INDEX peer_requests_target')
                    elif fault == 'rowid':
                        declaration, = db.execute(
                            "SELECT sql FROM sqlite_master WHERE name='peer_nonces'").fetchone()
                        db.execute('DROP TABLE peer_nonces')
                        prefix, fields = declaration.split('(', 1)
                        db.execute(prefix + '(rowid TEXT, _rowid_ TEXT, oid TEXT, ' + fields)
                    elif fault == 'read-back':
                        db.execute("INSERT INTO peer_nonces VALUES ('fictional-sender','fictional-nonce',1)")
                before = self.h.read_bytes()
                built = False

                def check_schema(*args, **kwargs):
                    nonlocal built
                    if kwargs.get('host_rows') is not None:
                        built = True
                        if fault == 'schema':
                            return 'fictional wrong shape'
                    return schema(*args, **kwargs)

                def inspect_integrity(ops):
                    if built and fault == 'integrity':
                        return SimpleNamespace(fetchall=lambda: [('fictional damage',)])
                    return integrity(ops)

                def insert(ops, table, *args):
                    if fault == 'read-back' and table == '"peer_nonces"':
                        return
                    return copy_row(ops, table, *args)

                with patch.object(storage, 'check_split_schema', check_schema), \
                        patch.object(move_storage.MoveOperations, 'partner_integrity', inspect_integrity), \
                        patch.object(move_coordinator.MoveCoordinatorOperations, 'insert_whole_row', insert):
                    self.assertEqual(self.run_move(), outcome)
                self.assertEqual(self.h.read_bytes(), before)
                self.assertFalse(self.published_partner.exists())

    def test_step_one_storage_errors_wait_on_an_unmarked_host(self):
        stages = ((move_coordinator, '_build_partner'), (move_storage, 'publish_partner'))
        for module, stage in stages:
            for kind in ('layout_unplaced', 'origin', 'partner_missing'):
                with self.subTest(stage=stage, kind=kind):
                    self.setUp()
                    with self.h.open('rb') as host:
                        self.assertIsNone(storage.read_host_header(host.fileno()))
                    before = self.h.read_bytes()
                    error = storage.StorageError(kind, 'Fictional staging refusal.')
                    with patch.object(module, stage, side_effect=error) as inject:
                        outcome = self.run_move()
                    inject.assert_called_once()
                    self.assertEqual(outcome, 'waits')
                    self.assertEqual(self.h.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
