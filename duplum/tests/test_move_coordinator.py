"""Exercise the offline D writer on private files with fictional records."""
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from duplum import move_coordinator as coordinator, move_digest, move_preflight, move_storage, private_storage, storage
from duplum.attachment_marker import bind_bridge_marker
from duplum.move_result import BackupRefused, MoveResult
_split = runpy.run_path(str(Path(__file__).with_name('split_fixture.py')))
_import = runpy.run_path(str(Path(__file__).with_name('test_move_import.py')))
OWNER_CHANGE_FRONTIER = _split['OWNER_CHANGE_FRONTIER']
_synthetic_host = _split['_synthetic_host']
build_split_pair = _split['build_split_pair']
Mask, attached_oracle, owner, uid = (_import[name] for name in ('Mask', 'attached_oracle', 'owner', 'uid'))


class PartnerBuildTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enter_fixture()
        self.host = scratch / 'fictional-state'
        private_storage.make_private_folder(str(self.host))
        self.h = self.host / storage.HOST_DATABASE
        os.close(private_storage.create_private_file(str(self.h)))
        os.close(private_storage.create_private_file(str(self.host / storage.HOST_LOCK)))
        self.d = self.host / 'duplum' / storage.PREPARING_DATABASE
        with closing(sqlite3.connect(str(self.h))) as db:
            _synthetic_host(db)
        self.inputs = SimpleNamespace(payload_sql=Mask(), stopped_producers=nullcontext(), now=1001,
                                      host_reader=self.host_facts)

    def enter_fixture(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name).resolve()

    def host_facts(self, db, kinds):
        paths = [Path(path) for _, name, path in db.execute('PRAGMA database_list') if name == 'main']
        self.assertEqual(paths, [self.h])
        return move_preflight.HostFacts({'fictional-host-control': frozenset({'controls.id'})},
                                        0, 0, 0, frozenset())

    def build(self):
        before = self.h.read_bytes()
        backup = move_storage.VerifiedBackup(len(before), hashlib.sha256(before).hexdigest())
        with move_storage.hold_move_locks(str(self.host)) as scope:
            prepared = move_storage.prepare_move(scope, backup)
            plan, digest = coordinator._build_partner(scope, backup, self.inputs, storage.CURRENT_READER)
            self.assertEqual(self.h.read_bytes(), before)
            self.assertEqual({path.name for path in self.d.parent.iterdir()},
                             {storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN, storage.LOCK_FILE})
        with closing(sqlite3.connect(str(self.d))) as db:
            self.assertEqual(move_digest.digest_d(db), digest)
            self.assertEqual(storage._read_meta(db)['state'], 'prepared')
            self.assertEqual(storage._read_meta(db)['origin'], prepared.origin)
        return plan

    def test_no_traffic_build_preserves_empty_frontier(self):
        plan = self.build()
        self.assertEqual(plan.inverse.frontier, OWNER_CHANGE_FRONTIER)
        with closing(sqlite3.connect(str(self.d))) as db:
            self.assertEqual(db.execute('SELECT * FROM requests').fetchall(), [])
            self.assertEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchall(),
                             [(OWNER_CHANGE_FRONTIER,)])

    def test_whole_rows_and_moved_owner_request_keep_exact_rowids_and_types(self):
        body = json.dumps(owner(1), ensure_ascii=False)
        with closing(sqlite3.connect(str(self.h))) as db, db:
            db.execute('INSERT INTO requests(rowid,id,data) VALUES (41,?,?)', (uid(1), body))
            db.execute("INSERT INTO owner_refusals(rowid,id,hash,kind,status,message,at) VALUES "
                       "(79,'fictional-ended','fictional-hash','fictional-kind',409,CAST(X'80FF' AS TEXT),1)")
            db.execute("INSERT INTO foreign_ids(rowid,id,class) VALUES (53,'fictional-control','control')")
        self.build()
        with closing(sqlite3.connect(str(self.d))) as db:
            self.assertEqual(db.execute('SELECT rowid,id,data FROM requests').fetchall(), [(41, uid(1), body)])
            self.assertEqual(db.execute('SELECT rowid,id,class FROM foreign_ids ORDER BY rowid').fetchall(),
                             [(53, 'fictional-control', 'control'), (54, 'fictional-host-control', 'host_kept')])
            self.assertEqual(db.execute('SELECT rowid,typeof(message),CAST(message AS BLOB) FROM owner_refusals').fetchall(),
                             [(79, 'text', b'\x80\xff')])
            self.assertEqual(db.execute('SELECT id FROM owner_historical_bindings').fetchall(), [(uid(1),)])

    def run_move(self, *, make_backup=None, with_result=False):
        backup_directory = self.host.parent / 'backups'
        if not backup_directory.exists():
            private_storage.make_private_folder(str(backup_directory))
        with private_storage.open_folder(str(backup_directory), private=True, listing=True, writable=True) as folder:
            def copy_backup(scope):
                self.assertEqual(scope._phase, 'backup')
                os.lseek(scope.host_database_fd, 0, os.SEEK_SET)
                generation = len(tuple(backup_directory.iterdir()))
                name = '20261231T134900Z-pre-move-%08x' % generation
                with os.fdopen(folder.create(name), 'wb') as out:
                    for chunk in iter(lambda: os.read(scope.host_database_fd, 4096), b''):
                        out.write(chunk)
                saved = (backup_directory / name).read_bytes()
                return move_storage.VerifiedBackup(len(saved), hashlib.sha256(saved).hexdigest()), name

            def drop_guards(db):
                for event in ('insert', 'update'):
                    db.execute('DROP TRIGGER duplum_foreign_ids_requests_id_' + event)

            def prepare_mirror(db):
                self.assertTrue(db.in_transaction)
                # This package fixture starts from the canonical full group.
                self.assertEqual(db.execute('SELECT COUNT(*) FROM owner_copies').fetchone(), (0,))

            self.inputs.drop_host_guards = drop_guards
            self.inputs.prepare_host_mirror = prepare_mirror
            self.inputs.check_host_guards = lambda db: db.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'duplum_foreign_ids_requests_%'").fetchone() == (0,)
            participant = SimpleNamespace(folder=folder, make_backup=make_backup or copy_backup)
            result = coordinator.move_records(str(self.host), host_lock_fd=None,
                                              backups=participant, inputs=self.inputs)
            return result if with_result else result.outcome

    def test_whole_move_switches_both_files_and_records_the_frontier(self):
        with closing(sqlite3.connect(str(self.h))) as db, db:
            db.execute('INSERT INTO requests VALUES (?,?)', (uid(1), json.dumps(owner(1))))
        self.assertEqual(self.run_move(), 'moved')
        with closing(sqlite3.connect(str(self.h))) as db_h, \
                closing(sqlite3.connect(str(self.d.with_name(storage.DATABASE)))) as db_d:
            self.assertEqual(storage.read_host_marker(db_h), storage._read_meta(db_d))
            self.assertEqual(storage._read_meta(db_d)['state'], 'split')
            self.assertEqual(coordinator._read_saved_digest(db_h), move_digest.digest_d(db_d))
            self.assertEqual(db_h.execute('SELECT id FROM owner_copies').fetchall(), [(uid(1),)])
        data = json.loads((self.host / 'duplum-move.json').read_text())
        self.assertEqual(data['owner_changes_frontier'], OWNER_CHANGE_FRONTIER)
        self.assertEqual(self.run_move(), 'already_moved')

    def test_whole_move_matches_frozen_attached_oracle_with_and_without_traffic(self):
        for traffic in (False, True):
            with self.subTest(traffic=traffic):
                self.setUp()
                if traffic:
                    with closing(sqlite3.connect(str(self.h))) as db, db:
                        db.execute('INSERT INTO requests(rowid,id,data) VALUES (41,?,?)',
                                   (uid(1), json.dumps(owner(1))))
                        db.execute('INSERT INTO peer_nonces(rowid,sender,nonce,created) VALUES (79,?,?,?)',
                                   ('fictional-sender', 'fictional-nonce', 1000))

                expected = build_split_pair(self.host.parent / 'oracle')
                expected['host_text'].write_bytes(self.h.read_bytes())
                with closing(sqlite3.connect(str(expected['host_text']))) as oracle:
                    oracle.execute('ATTACH DATABASE ? AS duplum', (str(expected['database']),))
                    self.assertTrue(bind_bridge_marker(oracle))
                    oracle.execute('BEGIN IMMEDIATE')
                    oracle.execute('INSERT INTO duplum.peer_nonces(rowid,sender,nonce,created) '
                                   'SELECT rowid,sender,nonce,created FROM main.peer_nonces')
                    with coordinator._evidence(oracle, nullcontext()) as evidence:
                        plan = attached_oracle.plan_import(
                            oracle, evidence, payload_sql=Mask(), now=1001,
                            host_reader=lambda kinds: move_preflight.HostFacts(
                                {'fictional-host-control': frozenset({'controls.id'})},
                                0, 0, 0, frozenset()))
                        attached_oracle.apply_import(oracle, plan)
                        attached_oracle.verify_import(oracle, plan)
                    oracle.commit()

                self.assertEqual(self.run_move(), 'moved')
                with closing(sqlite3.connect(str(self.d.with_name(storage.DATABASE)))) as actual, \
                        closing(sqlite3.connect(str(expected['database']))) as oracle, oracle:
                    origin = storage._read_meta(actual)['origin']
                    # The independently generated origin is the sole variable fixture value.
                    oracle.execute('UPDATE duplum_meta SET origin=?', (origin,))
                    self.assertEqual(move_digest.digest_d(actual), move_digest.digest_d(oracle))
                    self.assertEqual(actual.execute('SELECT rowid FROM requests').fetchall(),
                                     [(41,)] if traffic else [])
                    self.assertEqual(actual.execute('SELECT rowid FROM peer_nonces').fetchall(),
                                     [(79,)] if traffic else [])

    def test_single_entry_exclusion_stays_held_between_both_host_snapshots(self):
        observations = []

        @contextmanager
        def stop_once():
            observations.append('stop')
            try:
                yield
            finally:
                observations.append('resume')

        def read_host(db, kinds):
            self.assertEqual(observations[0], 'stop')
            self.assertNotIn('resume', observations)
            self.assertTrue(db.in_transaction)
            observations.append(db)
            return self.host_facts(db, kinds)

        self.inputs.stopped_producers = stop_once()
        self.inputs.host_reader = read_host
        self.assertEqual(self.run_move(), 'moved')
        snapshots = observations[1:-1]
        self.assertEqual(observations[-1], 'resume')
        self.assertEqual(len(set(snapshots)), 2)

    def test_wal_partner_refuses_as_unplaced_before_recovery_or_switch(self):
        def make_wal():
            target = self.d.with_name(storage.DATABASE)
            original = target.read_bytes()
            target.write_bytes(original[:18] + b'\x02\x02' + original[20:])

        write_info = coordinator._write_move_info

        def replace_header(*args):
            write_info(*args)
            make_wal()

        before = self.h.read_bytes()
        with patch.object(coordinator, '_write_move_info', side_effect=replace_header):
            self.assertEqual(self.run_move(), 'layout_unplaced')
        self.assertEqual(self.h.read_bytes(), before)
        self.assertEqual(self.run_move(), 'layout_unplaced')
        self.assertEqual(self.h.read_bytes(), before)
        self.assertEqual(set(path.name for path in self.d.parent.iterdir()),
                         {storage.DATABASE, storage.ORIGIN_FILE, storage.LOCK_FILE})

    def test_backup_mismatch_refuses_before_a_database_is_staged(self):
        before = self.h.read_bytes()
        saved = move_storage.VerifiedBackup(len(before), '0' * 64)
        result = self.run_move(
            make_backup=lambda scope: (saved, '20261231T134900Z-pre-move-00000000'), with_result=True)
        self.assertEqual(result, MoveResult('waits', 'E12'))
        self.assertEqual(self.h.read_bytes(), before)
        self.assertFalse(self.d.exists())

    def test_backup_participant_refusals_keep_their_row_then_e45_except_i4(self):
        before = self.h.read_bytes()
        for row, follow_up, settings_row in (
                ('I4', None, 'I4'), ('I8', 'E45', 'B17'), ('I17', 'E45', 'B17'),
                ('I17b', 'E45', 'B17'), ('I30', 'E45', 'B17'), ('I36', 'E45', 'B17'),
                ('I37', 'E45', 'B17')):
            with self.subTest(row=row):
                refuse = BackupRefused(row)
                with patch.object(move_storage, 'prepare_move') as prepare:
                    result = self.run_move(make_backup=Mock(side_effect=refuse), with_result=True)
                prepare.assert_not_called()
                self.assertEqual(result, MoveResult('backup', row, follow_up_row=follow_up))
                self.assertEqual(result.settings_row, settings_row)
                self.assertEqual(self.h.read_bytes(), before)
                self.assertFalse(self.d.exists())

    def test_malformed_backup_proof_never_reaches_a_product_opener(self):
        before = self.h.read_bytes()
        name = '20261231T134900Z-pre-move-00000000'
        malformed = (
            None, (object(), name), (move_storage.VerifiedBackup(True, '0' * 64), name),
            (move_storage.VerifiedBackup(len(before), 'not-a-digest'), name),
            (move_storage.VerifiedBackup(len(before), hashlib.sha256(before).hexdigest()), '../' + name),
        )
        for case, saved in enumerate(malformed, 1):
            with self.subTest(case=case):
                with patch.object(move_storage, 'prepare_move') as prepare:
                    result = self.run_move(make_backup=lambda scope: saved, with_result=True)
                prepare.assert_not_called()
                self.assertEqual(result, MoveResult('backup'))
                self.assertEqual(self.h.read_bytes(), before)
                self.assertFalse(self.d.exists())
        with self.assertRaises(move_storage.InvalidVerifiedBackup) as refused:
            move_storage._require_verified_backup(object())
        self.assertEqual(refused.exception.kind, 'backup')

    def test_ordinary_moved_start_has_no_wording_and_never_asks_for_a_backup(self):
        self.assertEqual(self.run_move(), 'moved')
        before = self.h.read_bytes()
        backup = Mock(side_effect=AssertionError('Asked for a second backup.'))
        result = self.run_move(make_backup=backup, with_result=True)
        backup.assert_not_called()
        self.assertEqual(result, MoveResult('already_moved'))
        self.assertEqual(self.h.read_bytes(), before)

    def test_bad_saved_digest_rolls_back_host_and_keeps_the_published_partner(self):
        original = coordinator.MoveCoordinatorOperations.save_partner_digest

        def save_wrong(ops, digest):
            original(ops, ('0' * 64, *digest[1:]))

        before = self.h.read_bytes()
        with patch.object(coordinator.MoveCoordinatorOperations, 'save_partner_digest', save_wrong):
            self.assertEqual(self.run_move(), 'waits')
        self.assertEqual(self.h.read_bytes(), before)
        self.assertTrue((self.host / 'duplum-move.json').exists())
        with closing(sqlite3.connect(str(self.d.with_name(storage.DATABASE)))) as db:
            self.assertEqual(storage._read_meta(db)['state'], 'prepared')

    def test_row_six_finishes_after_host_flush_failed(self):
        with patch.object(coordinator, '_flush_host', side_effect=OSError('fictional failure')):
            self.assertEqual(self.run_move(), 'finish_later')
        with closing(sqlite3.connect(str(self.h))) as db_h:
            self.assertEqual(storage.read_host_marker(db_h)['state'], 'split')
        self.assertEqual(self.run_move(), 'finished_pending')
        self.assertEqual(self.run_move(), 'already_moved')

    def test_switch_refuses_each_host_layout_fault_without_committing(self):
        faults = {
            'shape': ('ALTER TABLE duplum_partner_digest RENAME TO fictional_digest_copy',
                      'CREATE TABLE duplum_partner_digest(digest TEXT,tables INTEGER,rows INTEGER)',
                      'INSERT INTO duplum_partner_digest SELECT * FROM fictional_digest_copy',
                      'DROP TABLE fictional_digest_copy'),
            'zero': ('DELETE FROM duplum_partner_digest',),
            'two': ('INSERT INTO duplum_partner_digest SELECT * FROM duplum_partner_digest',),
            'value': ("UPDATE duplum_partner_digest SET digest='fictional-wrong-digest'",),
            'tombstone shape': ('DROP TABLE foreign_ids', 'CREATE TABLE foreign_ids(unavailable INTEGER)'),
            'moved table stayed': ('DROP TABLE foreign_ids',
                                   'CREATE TABLE foreign_ids(id TEXT PRIMARY KEY NOT NULL,class TEXT NOT NULL)'),
            'owner protocol table stayed': (storage.BORN_TABLE_SQL['owner_admissions'],),
            'guard layout': ('CREATE TRIGGER duplum_foreign_ids_requests_id_insert '
                             'BEFORE INSERT ON requests BEGIN SELECT 1; END',),
            'marker': ('PRAGMA user_version=0',),
        }
        verify = coordinator._verify_switched_host
        for label, statements in faults.items():
            with self.subTest(label=label):
                self.setUp()
                before = self.h.read_bytes()

                def damage(db, *args):
                    for statement in statements:
                        db.execute(statement)
                    return verify(db, *args)

                with patch.object(coordinator, '_verify_switched_host', damage):
                    self.assertEqual(self.run_move(), 'waits')
                self.assertEqual(self.h.read_bytes(), before)

    def test_partner_digest_is_checked_before_switch_and_again_before_finish(self):
        def change_partner(path):
            with closing(sqlite3.connect(str(path))) as db, db:
                # Mutate a whole-moved table without issuing a fixture-only owner binding.
                db.execute("INSERT INTO peer_nonces VALUES('fictional-sender','fictional-nonce',1)")

        after_publish = coordinator.move_storage.publish_partner
        after_host_flush = coordinator._flush_host

        def publish(scope):
            origin = after_publish(scope)
            change_partner(self.d.with_name(storage.DATABASE))
            return origin

        def flush(scope):
            after_host_flush(scope)
            change_partner(self.d.with_name(storage.DATABASE))

        before = self.h.read_bytes()
        with patch.object(coordinator.move_storage, 'publish_partner', publish):
            self.assertEqual(self.run_move(), 'waits')
        self.assertEqual(self.h.read_bytes(), before)
        self.setUp()
        with patch.object(coordinator, '_flush_host', flush):
            self.assertEqual(self.run_move(), 'layout_unplaced')
        with closing(sqlite3.connect(str(self.d.with_name(storage.DATABASE)))) as db:
            self.assertEqual(storage._read_meta(db)['state'], 'prepared')

    def test_switch_commit_refusal_rechecks_once_after_closing_the_connections(self):
        original_commit = coordinator.MoveCoordinatorOperations.commit_move
        original_recover = move_storage.recover_move_records
        for phase, expected in (('before', 'waits'), ('after', 'finished_pending'),
                                ('unknown-before', 'commit_unknown'), ('unknown-after', 'commit_unknown')):
            with self.subTest(phase=phase):
                self.setUp()
                attempts = []

                def commit(ops):
                    filename = ops.db.execute('PRAGMA database_list').fetchone()[2]
                    if Path(filename) != self.h:
                        return original_commit(ops)
                    if phase in ('after', 'unknown-after'):
                        original_commit(ops)
                    raise sqlite3.OperationalError('Fictional ambiguous commit.')

                def recover(state, **kwargs):
                    scope = kwargs['scope']
                    self.assertFalse(scope._open_files)
                    attempts.append(state)
                    if len(attempts) == 2 and phase.startswith('unknown'):
                        raise storage.StorageError('recovery', 'Fictional recovery failure.')
                    return original_recover(state, **kwargs)

                with patch.object(coordinator.MoveCoordinatorOperations, 'commit_move', commit), \
                        patch.object(move_storage, 'recover_move_records', recover):
                    result = self.run_move(with_result=True)
                self.assertEqual(result.outcome, expected)
                if expected == 'commit_unknown':
                    self.assertEqual((result.row, result.settings_row, result.backup),
                                     ('E32', 'B10', '20261231T134900Z-pre-move-00000000'))
                self.assertEqual(len(attempts), 2)

    def test_schema_verification_refusal_rolls_back_before_publication(self):
        with patch.object(storage, 'check_split_schema', return_value='schema_host_text') as check:
            with self.assertRaises(storage.StorageError) as refused:
                self.build()
        self.assertEqual(refused.exception.kind, 'unrecognised')
        self.assertTrue(check.call_args.kwargs['host_rows'])
        with closing(sqlite3.connect(str(self.d))) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='requests'").fetchone())
        self.assertFalse((self.d.parent / storage.DATABASE).exists())


if __name__ == '__main__':
    unittest.main()
