"""The offline move owns its lock scope and recovers only checked files."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from duplum import move_storage as move, private_storage as private, storage
from duplum.attachment_marker import CLEAR


build_split_pair = runpy.run_path(str(Path(__file__).with_name('split_fixture.py')))['build_split_pair']
JOURNAL_FIXTURE = runpy.run_path(str(Path(__file__).with_name('storage_journal_fixture.py')))
changed_pages = JOURNAL_FIXTURE['changed_pages']
write_hot_journal = JOURNAL_FIXTURE['write_hot_journal']


@contextmanager
def edit(path):
    with closing(sqlite3.connect(str(path))) as db, db:
        yield db


def private_bytes(path, raw):
    with os.fdopen(private.create_private_file(str(path)), 'wb') as stream:
        stream.write(raw)


def snapshot(folder, held=()):
    """Every file's bytes. A lock file the caller names as held is recorded by its size instead: on Windows a
    second handle cannot read a byte range that is locked, on any system its bytes are the lock's own."""
    held = set(held)
    return {path.relative_to(folder): ('held lock', path.stat().st_size) if path.relative_to(folder) in held
            else path.read_bytes() for path in folder.rglob('*') if path.is_file()}


def backup_for(path):
    body = path.read_bytes()
    return move.VerifiedBackup(len(body), hashlib.sha256(body).hexdigest())


class MoveStorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.serial = 0
        self.fresh()

    def fresh(self):
        self.serial += 1
        self.host = self.root / ('records-%d' % self.serial)
        private.make_private_folder(str(self.host))
        self.h = self.host / storage.HOST_DATABASE
        self.partner = self.host / 'duplum'
        self.d = self.partner / storage.DATABASE
        self.origin = self.partner / storage.ORIGIN_FILE
        self.staged_db = self.partner / storage.PREPARING_DATABASE
        self.staged_origin = self.partner / storage.PREPARING_ORIGIN
        private_bytes(self.host / storage.HOST_LOCK, b'')
        private_bytes(self.h, b'')
        with edit(self.h) as db:
            db.execute('CREATE TABLE notes(message TEXT)')
            db.execute("INSERT INTO notes VALUES ('Fictional delivery')")

    def scope(self, **kwargs):
        return move.hold_move_locks(str(self.host), **kwargs)

    def held_locks(self):
        # The two lock files a move scope holds: the host lifetime lock and the partner's lock.
        return {Path(storage.HOST_LOCK), self.partner.relative_to(self.host) / storage.LOCK_FILE}

    def test_move_scope_holds_one_writable_pin_for_the_existing_host(self):
        before = self.h.read_bytes()
        original = private.NoLinkFolder.open_existing_rw
        with patch.object(private.NoLinkFolder, 'open_existing_rw', autospec=True,
                          side_effect=original) as opened:
            with self.scope() as held:
                opened.assert_called_once_with(held.host, storage.HOST_DATABASE)
                pin = held.host_database_fd
                self.assertEqual(private.file_identity(pin)[:2], private.path_identity(str(self.h)))
                self.assertEqual(os.read(pin, len(before)), before)
        with self.assertRaises(OSError):
            os.fstat(pin)
        self.assertEqual(self.h.read_bytes(), before)

    def test_one_file_openers_never_overlap_connections_to_the_writer_file(self):
        staging = self.staging()
        backup = backup_for(self.h)
        active, writes = {}, []
        begin = move.MoveOperations.begin_move

        def track(opener):
            @contextmanager
            def opened(*args, **kwargs):
                with opener(*args, **kwargs) as db:
                    files = [(name, Path(path)) for _, name, path in db.execute('PRAGMA database_list')
                             if name != 'temp']
                    self.assertEqual([name for name, _ in files], ['main'])
                    active[db] = files[0][1]
                    try:
                        yield db
                    finally:
                        del active[db]
            return opened

        def checked_begin(operations, *, readonly=False):
            if not readonly:
                path = active[operations.db]
                self.assertEqual(list(active.values()).count(path), 1)
                writes.append((path, set(active.values()) - {path}))
                if path == self.h:
                    self.assert_busy_writer(self.d, exclusive=True)
            return begin(operations, readonly=readonly)

        with patch.object(move, '_host_connection', track(move._host_connection)), \
                patch.object(move, '_partner_connection', track(move._partner_connection)), \
                patch.object(move.MoveOperations, 'begin_move', checked_begin), self.scope() as held:
            held._pin_partner(storage.PREPARING_DATABASE)
            pin = held.partner_database_fd
            with move.open_partner_builder(held, backup) as (db_d, host):
                self.assertTrue(db_d.in_transaction and host.in_transaction)
                db_d.execute('CREATE TABLE fictional_uncommitted(value TEXT)')
            with self.assertRaises(sqlite3.ProgrammingError):
                host.execute('SELECT 1')
            names = []
            rename = private.publish_no_replace

            def record(source, temporary, target, final):
                names.append(final)
                return rename(source, temporary, target, final)

            with patch.object(private, 'publish_no_replace', side_effect=record):
                self.assertEqual(move.publish_partner(held), staging['origin'])
            self.assertEqual(names, [storage.ORIGIN_FILE, storage.DATABASE])
            self.assertEqual(held.partner_database_fd, pin)
            with move.open_host_switch(held, backup) as (db_h, partner):
                self.assertTrue(db_h.in_transaction and partner.in_transaction)
                self.assert_busy_writer(self.h)
                db_h.execute("UPDATE notes SET message='Fictional uncommitted edit'")
            with self.assertRaises(sqlite3.ProgrammingError):
                partner.execute('SELECT 1')
            with move.open_partner_finisher(held) as db_d:
                self.assertTrue(db_d.in_transaction)
                self.assertIsNone(db_d.execute("SELECT 1 FROM sqlite_master WHERE name='fictional_uncommitted'").fetchone())
                with self.assertRaisesRegex(storage.StorageError, 'already in use'):
                    with move._partner_connection(held, storage.DATABASE, readonly=True):
                        self.fail('A second connection cannot open on this file.')
        self.assertEqual(writes, [(self.staged_db, {self.h}), (self.h, {self.d}), (self.d, set())])
        self.assertEqual(backup_for(self.h), backup)

    def test_partner_identity_is_checked_before_and_after_sqlite_opens(self):
        for when in ('before', 'during'):
            with self.subTest(when=when):
                self.fresh()
                self.staging()
                backup = backup_for(self.h)
                raw = self.staged_db.read_bytes()
                connect = storage._connect

                def replace_partner():
                    self.staged_db.rename(self.root / ('old-partner-' + when))
                    private_bytes(self.staged_db, raw)

                def open_with_replacement(path, **options):
                    if path == str(self.staged_db):
                        self.assertEqual(when, 'during')
                        replace_partner()
                    return connect(path, **options)

                with self.scope() as held:
                    held._pin_partner(storage.PREPARING_DATABASE)
                    if when == 'before':
                        replace_partner()
                    with patch.object(storage, '_connect', side_effect=open_with_replacement):
                        with self.assertRaises(storage.StorageError) as refused, move.open_partner_builder(held, backup):
                            self.fail('A different database was opened under the pinned name.')
                    self.assertEqual(refused.exception.kind, 'changed')
                    self.assertFalse(held._open_files)
                self.assertEqual(backup_for(self.h), backup)

    def test_host_switch_checks_the_backup_after_taking_the_writer_reservation(self):
        self.staging()
        proof = backup_for(self.h)
        with self.scope() as held:
            held._pin_partner(storage.PREPARING_DATABASE)
            move.publish_partner(held)
            with edit(self.h) as db:
                db.execute("UPDATE notes SET message='Fictional committed change before the switch'")
            old = move._verify_backup
            calls = []

            def check(scope, backup):
                self.assert_busy_writer(self.h)
                calls.append('reserved')
                return old(scope, backup)

            with patch.object(move, '_verify_backup', side_effect=check):
                with self.assertRaises(storage.StorageError) as refused, move.open_host_switch(held, proof):
                    self.fail('The switch accepted records that differed from their backup.')
            self.assertEqual(refused.exception.kind, 'backup')
            self.assertEqual(calls, ['reserved'])
            self.assertFalse(held._open_files)

    def assert_busy_writer(self, path, *, exclusive=False):
        args = [sys.executable, '-B', '-c', LOCK_PROBE, str(path)]
        if exclusive:
            args.append('exclusive')
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                _, error = child.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                self.fail('The writer probe did not finish.')
        self.assertEqual(child.returncode, 23, error.decode(errors='replace'))

    def prepare(self):
        proof = backup_for(self.h)
        with self.scope() as held:
            return self.prepare_and_publish(held, proof)

    def prepare_and_publish(self, held, proof):
        result = move.prepare_move(held, proof)
        self.assertEqual(result.action, 'prepared')
        self.assertEqual(move.publish_partner(held), result.origin)
        return result

    def recover(self, **kwargs):
        return move.recover_move_records(str(self.host), **kwargs)

    def staging(self):
        fd = private.open_private_rw(str(self.host / storage.HOST_LOCK))
        try:
            self.assertTrue(private.try_lock(fd, record_ownership=True))
            return storage.prepare_production(str(self.host), host_lock_fd=fd)
        finally:
            private.close_lock(fd)

    def set_host_marker(self, origin, state):
        with edit(self.h) as db:
            for name, value in storage.encode_host_marker(origin, storage.CURRENT_READER, state).items():
                db.execute('PRAGMA %s=%d' % (name, value))

    def refuse_preserving_files(self, kind):
        before = snapshot(self.host)
        with self.assertRaises(storage.StorageError) as refused:
            self.recover()
        self.assertEqual(refused.exception.kind, kind)
        self.assertEqual(snapshot(self.host), before)

    def test_missing_lock_only_and_temporary_only_are_preparable(self):
        for contents in ('nothing', 'lock', 'temporary'):
            with self.subTest(contents=contents):
                self.fresh()
                original = self.h.read_bytes()
                if contents != 'nothing':
                    self.staging()
                    if contents == 'lock':
                        self.staged_origin.unlink()
                        self.staged_db.unlink()
                    else:
                        self.staged_db.write_bytes(b'Fictional interrupted preparation')
                        private_bytes(self.partner / storage.PREPARING_JOURNAL, b'Fictional scratch journal')
                with patch.object(storage, '_connect', wraps=storage._connect) as connect:
                    self.assertEqual(self.recover().action, 'prepare')
                self.assertEqual([call.args[0] for call in connect.call_args_list], [str(self.h)])
                if contents == 'nothing':
                    self.assertFalse(self.partner.exists())
                self.assertEqual(self.prepare().action, 'prepared')
                self.assertEqual(self.h.read_bytes(), original)
                self.assertEqual(self.recover().action, 'reuse')
                self.assertEqual(set(path.name for path in self.partner.iterdir()),
                                 {storage.DATABASE, storage.ORIGIN_FILE, storage.LOCK_FILE})

    def test_final_origin_with_matching_preparation_waits_without_changing_records(self):
        self.staging()
        self.staged_origin.rename(self.origin)
        with edit(self.staged_db) as db:
            db.execute("INSERT INTO owner_record_identity VALUES ('fictional','{}')")
        before = snapshot(self.host)
        self.assertEqual(self.recover().action, 'prepare')
        self.assertEqual(snapshot(self.host), before)
        self.assertEqual(self.prepare().action, 'prepared')
        with edit(self.d) as db:
            self.assertEqual(db.execute('SELECT * FROM owner_record_identity').fetchall(), [])
        self.assertEqual(self.recover().action, 'reuse')
        self.assertEqual(self.h.read_bytes(), before[self.h.relative_to(self.host)])

    def test_ordinary_clutter_is_ignored_without_removing_or_opening_it(self):
        private.make_private_folder(str(self.partner))
        noise = {'.DS_Store': b'fictional finder data', '._document': b'fictional resource fork'}
        for name, body in noise.items():
            private_bytes(self.partner / name, body)
        self.assertEqual(self.recover().action, 'prepare')
        self.assertEqual(self.prepare().action, 'prepared')
        self.assertEqual(self.recover().action, 'reuse')
        self.assertEqual({name: (self.partner / name).read_bytes() for name in noise}, noise)

        self.host = self.root / 'finished-with-clutter'
        pair = build_split_pair(self.host)
        partner = self.host / 'duplum'
        private_bytes(partner / '.DS_Store', noise['.DS_Store'])
        before = snapshot(self.host)
        self.assertEqual(self.recover(), move.MoveRecovery('already_moved', pair['origin']))
        self.assertEqual(snapshot(self.host), before)

    def test_unrelated_and_nonregular_clutter_are_named_and_left_alone(self):
        for name, is_folder in (('fictional-unrelated', False), ('.DS_Store', True), ('._folder', True)):
            with self.subTest(name=name):
                self.fresh()
                private.make_private_folder(str(self.partner))
                stray = self.partner / name
                if is_folder:
                    private.make_private_folder(str(stray))
                else:
                    private_bytes(stray, b'fictional other data')
                before = snapshot(self.host)
                with patch.object(storage, '_connect') as connect, self.assertRaises(storage.StorageError) as refused:
                    self.recover()
                self.assertEqual(refused.exception.kind, 'preparation_entries')
                self.assertIn(name, str(refused.exception))
                connect.assert_not_called()
                self.assertEqual(snapshot(self.host), before)
                self.assertEqual(stray.is_dir(), is_folder)

    def test_service_and_repoint_writers_do_not_add_unrecognized_bridge_entries(self):
        from duplum.credential_repoint_files import RepointFiles
        from duplum.service_config import launcher_files
        from duplum.service_managers import Windows
        from duplum.service_owner import owner_credential
        from duplum.services import ServiceFiles

        for finished in (False, True):
            with self.subTest(finished=finished):
                if finished:
                    self.host = self.root / 'finished-with-service'
                    build_split_pair(self.host)
                    self.partner = self.host / 'duplum'
                else:
                    private.make_private_folder(str(self.partner))
                create_temp = private.create_temp
                temporary = set()

                def record_temp(parent, prefix):
                    fd, name = create_temp(parent, prefix)
                    if parent.path == str(self.partner):
                        temporary.add(name)
                    return fd, name

                with patch.object(private, 'create_temp', record_temp), private.open_folder(
                        str(self.partner), private=True, writable=True) as folder:
                    owner_credential(folder, create=True)
                    with RepointFiles(self.root, self.partner).locked() as repoint:
                        repoint.save_journal(None, b'{}')
                for name in temporary:
                    private_bytes(self.partner / name, b'fictional interrupted file')
                files = ServiceFiles(self.host)
                for platform in ('macos', 'windows'):
                    for path, body in launcher_files(self.partner, self.root / 'pythonw.exe', platform).items():
                        files.add(path, body, executable=True)

                def do_not_run_manager(_):
                    self.fail('The service manager must never run in this fixture.')

                manager = Windows(do_not_run_manager, self.root, self.partner,
                                  (str(self.root / 'pythonw.exe'),), account='S-1-5-21-1000')
                files.add(manager.path, manager.render())
                entries = {path.name for path in self.partner.iterdir()} - {
                    storage.DATABASE, storage.ORIGIN_FILE, storage.LOCK_FILE,
                }
                self.assertEqual(len(temporary), 2)
                self.assertEqual(entries, move._SERVICE_FOLDERS | move._SERVICE_FILES | temporary)
                before = snapshot(self.host)
                self.assertEqual(self.recover().action, 'already_moved' if finished else 'prepare')
                self.assertEqual(snapshot(self.host), before)

    def test_missing_host_database_or_lock_is_a_typed_refusal(self):
        for name in (storage.HOST_DATABASE, storage.HOST_LOCK):
            with self.subTest(name=name):
                self.fresh()
                if name == storage.HOST_DATABASE:
                    private.make_private_folder(str(self.partner))
                (self.host / name).unlink()
                before = snapshot(self.host)
                with self.assertRaises(storage.StorageError) as refused:
                    self.recover()
                self.assertEqual(refused.exception.kind, 'host_missing')
                self.assertEqual(snapshot(self.host), before)
                self.assertEqual(self.partner.exists(), name == storage.HOST_DATABASE)

    def test_damaged_prepared_records_are_not_changed_by_recovery(self):
        for published in (False, True):
            with self.subTest(published=published):
                self.fresh()
                if published:
                    self.prepare()
                    path = self.d
                else:
                    self.staging()
                    self.staged_origin.rename(self.origin)
                    path = self.staged_db
                with edit(path) as db:
                    size, = db.execute('PRAGMA page_size').fetchone()
                    page, = db.execute("SELECT rootpage FROM sqlite_master WHERE name='owner_record_identity'").fetchone()
                with path.open('r+b') as stream:
                    stream.seek((page - 1) * size)
                    stream.write(bytes(size))
                before = snapshot(self.host)
                self.assertEqual(self.recover().action, 'stale' if published else 'prepare')
                self.assertEqual(snapshot(self.host), before)

    def test_preparation_barriers_a_new_folder_and_leaves_only_staging_names(self):
        proof = backup_for(self.h)
        with self.scope() as held, patch.object(private, 'folder_barrier', wraps=private.folder_barrier) as barrier, \
                patch.object(private, 'publish_no_replace') as publish:
            result = move.prepare_move(held, proof)
            self.assertEqual(result.action, 'prepared')
            self.assertTrue(held.partner_created)
            barrier.assert_any_call(held.host, held.host_database_fd)
            publish.assert_not_called()
            self.assertEqual(held._partner_name, storage.PREPARING_DATABASE)
            self.assertEqual(private.file_identity(held.partner_database_fd)[:2],
                             private.path_identity(str(self.staged_db)))
        self.assertEqual({path.name for path in self.partner.iterdir()},
                         {storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN, storage.LOCK_FILE})
        self.assertEqual(backup_for(self.h), proof)

    def test_partial_publication_checks_origin_before_leaving_layout_for_prepare(self):
        self.staging()
        self.staged_origin.rename(self.origin)
        original = self.origin.read_bytes()
        data = json.loads(original)
        data['origin'] = 1 if data['origin'] != 1 else 2
        self.origin.write_text(json.dumps(data), encoding='utf-8')
        self.refuse_preserving_files('layout_unplaced')
        self.origin.write_bytes(original)
        with edit(self.staged_db) as db:
            db.execute('ALTER TABLE owner_historical_bindings ADD COLUMN extra TEXT')
        before = snapshot(self.host)
        self.assertEqual(self.recover().action, 'prepare')
        self.assertEqual(snapshot(self.host), before)

    def test_prepare_unpublishes_reusable_and_stale_database_before_the_origin(self):
        rename = private.publish_no_replace
        for filled, action in ((False, 'reuse'), (True, 'stale')):
            with self.subTest(filled=filled):
                self.fresh()
                published = self.prepare()
                if filled:
                    with edit(self.d) as db:
                        db.execute("INSERT INTO owner_record_identity VALUES ('fictional','{}')")
                proof = backup_for(self.h)
                before = snapshot(self.host)
                self.assertEqual(self.recover(), move.MoveRecovery(action, published.origin))
                self.assertEqual(snapshot(self.host), before)
                calls = []

                def unpublish(source, old, target, new):
                    calls.append((old, new))
                    return rename(source, old, target, new)

                with self.scope() as held, patch.object(private, 'publish_no_replace', side_effect=unpublish):
                    prepared = move.prepare_move(held, proof)
                    self.assertEqual(prepared.action, 'prepared')
                self.assertEqual(calls, [(storage.DATABASE, storage.PREPARING_DATABASE),
                                         (storage.ORIGIN_FILE, storage.PREPARING_ORIGIN)])
                self.assertFalse(self.d.exists() or self.origin.exists())
                with edit(self.staged_db) as db:
                    self.assertEqual(db.execute('SELECT * FROM owner_record_identity').fetchall(), [])
                self.assertEqual(backup_for(self.h), proof)

    def test_interrupted_unpublish_waits_and_next_prepare_discards_the_filled_file(self):
        self.prepare()
        with edit(self.d) as db:
            db.execute("INSERT INTO owner_record_identity VALUES ('fictional','{}')")
        proof = backup_for(self.h)
        result = subprocess.run([sys.executable, '-B', '-c', PUBLISH_CHILD, str(self.host), 'unpublish-database'],
                                capture_output=True, timeout=25)
        self.assertEqual(result.returncode, 71, result.stderr.decode(errors='replace'))
        self.assertEqual({path.name for path in self.partner.iterdir()},
                         {storage.PREPARING_DATABASE, storage.ORIGIN_FILE, storage.LOCK_FILE})
        before = snapshot(self.host)
        self.assertEqual(self.recover().action, 'prepare')
        self.assertEqual(snapshot(self.host), before)
        with self.scope() as held:
            self.assertEqual(move.prepare_move(held, proof).action, 'prepared')
        with edit(self.staged_db) as db:
            self.assertEqual(db.execute('SELECT * FROM owner_record_identity').fetchall(), [])
        self.assertFalse(self.d.exists() or self.origin.exists())
        self.assertEqual(backup_for(self.h), proof)

    def test_unpublish_rechecks_each_b5_condition_and_preserves_both_files(self):
        tombstone = next(iter(storage.TOMBSTONES.values()))
        cases = (('host journal', 'journal'), ('marked host', 'marker'),
                 ('host application id', 'PRAGMA application_id=33'), ('host version', 'PRAGMA user_version=33'),
                 ('host tombstone', tombstone), ('host digest', 'CREATE TABLE duplum_partner_digest (digest TEXT)'),
                 ('split partner', "UPDATE duplum_meta SET state='split'"),
                 ('mismatched origin', 'PRAGMA application_id=0'), ('partner integrity', 'integrity'))
        for description, sql in cases:
            with self.subTest(description=description):
                self.fresh()
                origin = self.prepare().origin
                if sql == 'journal':
                    private_bytes(self.journal(self.h), b'\0')
                elif sql == 'marker':
                    self.set_host_marker(origin, 'split')
                elif sql == 'integrity':
                    with edit(self.d) as db:
                        page_size, = db.execute('PRAGMA page_size').fetchone()
                        root_page, = db.execute("SELECT rootpage FROM sqlite_master WHERE name='owner_record_identity'").fetchone()
                    with self.d.open('r+b') as stream:
                        stream.seek((root_page - 1) * page_size)
                        stream.write(bytes(page_size))
                else:
                    file = self.d if description in ('split partner', 'mismatched origin') else self.h
                    with edit(file) as db:
                        db.execute(sql)
                before = snapshot(self.host)
                proof = backup_for(self.h)
                with self.scope() as held:
                    held._pin_partner(storage.DATABASE)
                    with patch.object(move, '_checked_recovery', return_value=move.MoveRecovery('reuse', origin)), \
                            patch.object(private, 'publish_no_replace') as rename, \
                            self.assertRaises(storage.StorageError) as refused:
                        move.prepare_move(held, proof)
                    self.assertEqual(refused.exception.kind, 'layout_unplaced')
                    rename.assert_not_called()
                self.assertEqual(snapshot(self.host), before)

    def test_prepare_refuses_to_rebuild_a_partner_with_step_three_pending(self):
        origin = self.prepare().origin
        self.set_host_marker(origin, 'split')
        with edit(self.d) as db:
            db.execute("INSERT INTO owner_record_identity VALUES ('fictional','{}')")
        before = snapshot(self.host)
        with self.scope() as held, self.assertRaises(storage.StorageError) as refused:
            move.prepare_move(held, backup_for(self.h))
        self.assertEqual(refused.exception.kind, 'step3_pending')
        self.assertEqual(snapshot(self.host), before)

    def test_ordinary_preparation_never_treats_a_published_partner_as_staging(self):
        staged = self.staging()
        self.assertEqual(staged['database'], storage.PREPARING_DATABASE)
        self.assertEqual(staged['origin_file'], storage.PREPARING_ORIGIN)
        self.assertFalse(self.d.exists() or self.origin.exists())
        self.prepare()
        before = snapshot(self.host)
        with self.assertRaises(storage.StorageError) as refused:
            self.staging()
        self.assertEqual(refused.exception.kind, 'preparation_entries')
        self.assertEqual(snapshot(self.host), before)

    def test_unmarked_host_keeps_stale_prepared_records_and_refuses_split_records(self):
        variations = (
            ('counter', "INSERT INTO sqlite_sequence VALUES ('owner_changes', 1)"),
            ('trigger', 'DROP TRIGGER duplum_foreign_ids_owner_historical_bindings_id_insert'),
            ('split', "UPDATE duplum_meta SET state='split'"),
            ('header', 'PRAGMA user_version=4'),
            ('table', 'CREATE TABLE unrelated(id)'),
            ('row', "INSERT INTO owner_record_identity VALUES ('fictional','{}')"),
        )
        for description, sql in variations:
            with self.subTest(description=description):
                self.fresh()
                self.prepare()
                with edit(self.d) as db:
                    db.execute(sql)
                if description == 'split':
                    self.refuse_preserving_files('origin')
                else:
                    before = snapshot(self.host)
                    self.assertEqual(self.recover().action, 'stale')
                    self.assertEqual(snapshot(self.host), before)

    def test_final_database_without_origin_is_never_created_again(self):
        self.prepare()
        self.origin.unlink()
        self.refuse_preserving_files('layout_unplaced')

    def test_recovery_orders_host_state_names_origin_and_partner_header(self):
        cases = (
            ('prepared', 'missing-lock', 'host_prepared'),
            ('prepared', 'short', 'host_prepared'),
            ('split', 'staging-only', 'partner_missing'),
            ('split', 'staging-origin', 'layout_unplaced'),
            ('split', 'empty-origin', 'layout_unplaced'),
            (None, 'empty-origin', 'layout_unplaced'),
            (None, 'bad-origin', 'layout_unplaced'),
            ('split', 'bad-origin', 'origin'),
            ('split', 'wal-and-bad-origin', 'journal_mode'),
        )
        for state, damage, expected in cases:
            with self.subTest(state=state, damage=damage):
                self.fresh()
                origin = self.prepare().origin
                if state is not None:
                    self.set_host_marker(origin, state)
                if damage == 'missing-lock':
                    (self.partner / storage.LOCK_FILE).unlink()
                elif damage == 'short':
                    self.d.write_bytes(b'')
                elif damage == 'staging-only':
                    self.d.rename(self.staged_db)
                    self.origin.rename(self.staged_origin)
                    self.staged_db.write_bytes(b'')
                elif damage == 'staging-origin':
                    self.origin.rename(self.staged_origin)
                elif damage == 'empty-origin':
                    self.origin.write_bytes(b'')
                else:
                    header = bytearray(self.d.read_bytes())
                    header[68:72] = (2 if origin == 1 else 1).to_bytes(4, 'big')
                    if damage == 'wal-and-bad-origin':
                        header[18:20] = b'\x02\x02'
                    self.d.write_bytes(header)
                with patch.object(storage, '_connect') as opened:
                    for _ in range(2):
                        self.refuse_preserving_files(expected)
                    opened.assert_not_called()

    def test_split_recovery_refuses_empty_and_unreadable_origin_before_sqlite_opens(self):
        open_file = private.NoLinkFolder.open
        for damage in ('empty', 'unreadable'):
            with self.subTest(damage=damage):
                self.host = self.root / ('split-origin-' + damage)
                build_split_pair(self.host)
                partner = self.host / 'duplum'
                if damage == 'empty':
                    (partner / storage.ORIGIN_FILE).write_bytes(b'')
                origin_reads = []

                def open_origin(folder, name, *args, **kwargs):
                    if folder.path == str(partner) and name == storage.ORIGIN_FILE:
                        origin_reads.append(name)
                        if damage == 'unreadable':
                            raise PermissionError('Fictional origin file access refusal.')
                    return open_file(folder, name, *args, **kwargs)

                with patch.object(private.NoLinkFolder, 'open', open_origin), \
                        patch.object(storage, '_connect') as opened:
                    for _ in range(2):
                        self.refuse_preserving_files('layout_unplaced')
                    opened.assert_not_called()
                self.assertEqual(origin_reads, [storage.ORIGIN_FILE] * 2)

    def test_recovery_wraps_access_failures_at_each_partner_file(self):
        cases = (
            ('open', storage.LOCK_FILE),
            ('open_existing_rw', storage.DATABASE),
            ('open', storage.ORIGIN_FILE),
        )
        faults = (FileNotFoundError, OSError, private.PrivateStorageError, BlockingIOError)
        for method, name in cases:
            for fault in faults:
                with self.subTest(name=name, fault=fault.__name__):
                    self.fresh()
                    self.prepare()
                    original = getattr(private.NoLinkFolder, method)
                    error = fault('Fictional partner file access refusal.')

                    def fail_at_partner(folder, entry, *args, **kwargs):
                        if folder.path == str(self.partner) and entry == name:
                            raise error
                        return original(folder, entry, *args, **kwargs)

                    before = snapshot(self.host)
                    with patch.object(private.NoLinkFolder, method, fail_at_partner):
                        with self.assertRaises(storage.StorageError) as refused:
                            self.recover()
                    self.assertEqual(refused.exception.kind, 'layout_unplaced')
                    cause = refused.exception.__cause__
                    while cause is not None and cause is not error:
                        cause = cause.__cause__
                    self.assertIs(cause, error)
                    self.assertEqual(snapshot(self.host), before)

    def test_a_vanished_pinned_host_file_keeps_the_host_missing_refusal(self):
        identify = private.path_identity
        for name in (storage.HOST_DATABASE, storage.HOST_LOCK):
            with self.subTest(name=name), self.scope() as held:
                path = str(self.host / name)

                def identify_existing(value):
                    if value == path:
                        raise FileNotFoundError('Fictional disappearance of a pinned host file.')
                    return identify(value)

                with patch.object(private, 'path_identity', identify_existing):
                    with self.assertRaises(storage.StorageError) as refused:
                        self.recover(scope=held)
                self.assertEqual(refused.exception.kind, 'host_missing')

    def test_checked_recovery_types_sqlite_busy_for_both_files_without_writes(self):
        connector = storage._connect
        closed = []
        opened = []
        case_number = 0

        class Tracked:
            def __init__(self, connection):
                self.connection = connection
                opened.append(self)

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def close(self):
                closed.append((self, self.connection.in_transaction))
                self.connection.close()

        def connect(*args, **kwargs):
            return Tracked(connector(*args, **kwargs))

        child_source = """
import sqlite3, sys
from pathlib import Path
with sqlite3.connect(sys.argv[1], isolation_level=None) as db:
    db.execute('BEGIN ' + sys.argv[2])
    Path(sys.argv[3]).touch(exist_ok=False)
    sys.stdin.read()
    db.rollback()
"""
        for split in (False, True):
            for target in ('host', 'partner'):
                for mode in ('IMMEDIATE', 'EXCLUSIVE'):
                    with self.subTest(split=split, target=target, mode=mode):
                        case_number += 1
                        self.fresh()
                        if split:
                            self.host = self.root / ('split-%d' % case_number)
                            build_split_pair(self.host)
                        else:
                            self.prepare()
                        host_db = self.host / storage.HOST_DATABASE
                        database = host_db if target == 'host' else self.host / 'duplum' / storage.DATABASE
                        ready = self.root / ('sqlite-ready-%d' % case_number)
                        before = snapshot(self.host)
                        inventory = {p.relative_to(self.host): (p.lstat().st_ino, p.lstat().st_mode)
                                     for p in self.host.rglob('*')}
                        command = (sys.executable, '-B', '-I', '-c', child_source, str(database), mode, str(ready))
                        deadline = time.monotonic() + 29
                        with subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                            try:
                                for _ in range(1450):
                                    if ready.exists():
                                        break
                                    if child.poll() is not None or time.monotonic() >= deadline:
                                        self.fail('SQLite writer fixture did not reach its busy state.')
                                    time.sleep(0.02)
                                else:
                                    self.fail('SQLite writer fixture reached its deadline.')
                                for _ in range(2):
                                    with patch.object(storage, '_connect', connect):
                                        with self.assertRaises(storage.StorageError) as refused:
                                            self.recover()
                                    error = refused.exception.__cause__
                                    self.assertEqual(refused.exception.kind, 'locked')
                                    self.assertTrue(move._sqlite_busy(error))
                                    self.assertEqual(str(error), 'database is locked')
                                self.assertEqual(snapshot(self.host), before)
                                self.assertEqual({p.relative_to(self.host): (p.lstat().st_ino, p.lstat().st_mode)
                                                  for p in self.host.rglob('*')}, inventory)
                                if not split and target == 'partner':
                                    marker = storage.encode_host_marker(7, storage.CURRENT_READER, 'prepared')
                                    with edit(host_db) as db:
                                        for name, value in marker.items():
                                            db.execute('PRAGMA %s=%d' % (name, value))
                                    self.refuse_preserving_files('host_prepared')
                            finally:
                                child.kill()
                                child.communicate(timeout=1)
                        self.assertEqual({id(item) for item in opened}, {id(item) for item, _ in closed})
                        self.assertTrue(all(not in_transaction for _, in_transaction in closed))

    def test_busy_classifier_uses_sqlite_code_or_the_exact_legacy_message(self):
        for message, expected in (('database is locked', True), ('database table is locked', False),
                                  ('disk I/O error', False)):
            self.assertEqual(move._sqlite_busy(sqlite3.OperationalError(message)), expected)
        error = sqlite3.OperationalError('disk I/O error')
        error.sqlite_errorcode = 5 | (2 << 8)
        self.assertTrue(move._sqlite_busy(error))
        error = sqlite3.OperationalError('database is locked')
        error.sqlite_errorcode = 6
        self.assertFalse(move._sqlite_busy(error))
        self.assertFalse(move._sqlite_busy(sqlite3.DatabaseError('database is locked')))

    def test_recovery_preserves_busy_through_marker_empty_check_and_unpublish(self):
        for owner, name in ((storage.StorageOperations, 'metadata'), (move.MoveOperations, 'prepared_entry')):
            with self.subTest(boundary=name):
                self.fresh()
                self.prepare()
                error = sqlite3.OperationalError('database is locked')
                with patch.object(owner, name, side_effect=error):
                    self.refuse_preserving_files('locked')
        locked = storage.StorageError('locked', 'Duplum storage is already in use.')
        with patch.object(move, '_check_unpublish', side_effect=locked):
            with self.assertRaises(storage.StorageError) as refused:
                move._unpublish_partner(None, 7, storage.CURRENT_READER)
            self.assertIs(refused.exception, locked)
        self.fresh()
        self.prepare()
        for file, kind in ((storage.HOST_DATABASE, 'recovery'), (storage.DATABASE, 'layout_unplaced')):
            def io_failure(path, *args, **kwargs):
                if Path(path).name == file:
                    raise sqlite3.OperationalError('disk I/O error')
                return connector(path, *args, **kwargs)

            connector = storage._connect
            with patch.object(storage, '_connect', io_failure):
                self.refuse_preserving_files(kind)

    def test_partner_lifetime_lock_wins_before_database_access_but_after_host_prepared(self):
        origin = self.prepare().origin
        lock = self.partner / storage.LOCK_FILE
        ready = self.root / 'lifetime-ready'
        before = snapshot(self.host)
        code = """
import sys
from pathlib import Path
from duplum import private_storage
fd = private_storage.open_private_rw(sys.argv[1])
try:
    assert private_storage.try_lock(fd, record_ownership=True)
    Path(sys.argv[2]).touch(exist_ok=False)
    sys.stdin.read()
finally:
    private_storage.close_lock(fd)
"""
        source = Path(move.__file__).resolve().parent.parent
        bootstrap = 'import sys;sys.path.insert(0, sys.argv.pop(1));' + code
        command = [sys.executable, '-B', '-I', '-c', bootstrap, str(source), str(lock), str(ready)]
        deadline = time.monotonic() + 29
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE) as child:
            try:
                for _ in range(1450):
                    if ready.exists():
                        break
                    if child.poll() is not None or time.monotonic() >= deadline:
                        self.fail('Lifetime lock fixture did not reach its held state.')
                    time.sleep(0.02)
                else:
                    self.fail('Lifetime lock fixture reached its deadline.')
                for _ in range(2):
                    with self.assertRaises(move.PartnerLocked) as refused:
                        self.recover()
                    self.assertEqual(refused.exception.kind, 'locked')
                    self.assertFalse(refused.exception.split_host)
                self.set_host_marker(origin, 'split')
                with self.assertRaises(move.PartnerLocked) as refused:
                    self.recover()
                self.assertTrue(refused.exception.split_host)
                self.set_host_marker(origin, 'prepared')
                with self.assertRaises(storage.StorageError) as refused:
                    self.recover()
                self.assertEqual(refused.exception.kind, 'host_prepared')
            finally:
                child.kill()
                child.communicate(timeout=1)
        self.assertEqual({k: v for k, v in snapshot(self.host).items() if k.name != storage.HOST_DATABASE},
                         {k: v for k, v in before.items() if k.name != storage.HOST_DATABASE})

    def test_recovery_distinguishes_staging_names_from_unplaced_final_files(self):
        for staged in ('origin', 'database', 'filled'):
            with self.subTest(staged=staged):
                self.fresh()
                prepared = self.staging()
                if staged == 'origin':
                    self.staged_db.unlink()
                elif staged == 'database':
                    self.staged_origin.unlink()
                else:
                    with edit(self.staged_db) as db:
                        db.execute("INSERT INTO owner_record_identity VALUES ('fictional','{}')")
                before = snapshot(self.host)
                self.assertEqual(self.recover().action, 'prepare')
                self.assertEqual(snapshot(self.host), before)
                self.set_host_marker(prepared['origin'], 'split')
                self.refuse_preserving_files('partner_missing')

        self.fresh()
        self.staging()
        self.staged_db.rename(self.d)
        before = snapshot(self.host)
        self.assertEqual(self.recover().action, 'prepare')
        self.assertEqual(snapshot(self.host), before)
        with edit(self.d) as db:
            db.execute("UPDATE duplum_meta SET state='split'")
        self.refuse_preserving_files('layout_unplaced')

        self.fresh()
        self.staging()
        self.staged_origin.rename(self.origin)
        self.staged_db.unlink()
        self.refuse_preserving_files('layout_unplaced')

    def test_recovery_refuses_published_wal_partner_before_sqlite_and_keeps_every_file(self):
        self.prepare()
        with closing(sqlite3.connect(str(self.d))) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        self.assertEqual(self.d.read_bytes()[18:20], b'\x02\x02')
        names = {entry.name for entry in self.partner.iterdir()}
        self.assertEqual(names, {storage.DATABASE, storage.ORIGIN_FILE, storage.LOCK_FILE})
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            for _ in range(3):
                self.refuse_preserving_files('journal_mode')
                self.assertEqual({entry.name for entry in self.partner.iterdir()}, names)
        connect.assert_not_called()

    def test_empty_partner_preserves_hot_journal_and_one_page_can_still_recover(self):
        for action in ('reuse', 'already_moved'):
            with self.subTest(action=action):
                self.fresh()
                if action == 'already_moved':
                    self.host = self.root / 'split-with-missing-partner-pages'
                    pair = build_split_pair(self.host)
                    self.h, self.partner, self.d = (pair[key] for key in ('host', 'partner', 'database'))
                else:
                    self.prepare()
                original = self.d.read_bytes()
                page_size = int.from_bytes(original[16:18], 'big')
                if page_size == 1:
                    page_size = 65536
                journal = write_hot_journal(self.d, original, tuple(range(1, len(original) // page_size + 1)))
                self.d.write_bytes(b'')
                before = journal.read_bytes(), private.path_identity(str(journal)), journal.stat().st_mode
                with patch.object(storage, '_connect', wraps=storage._connect) as connect:
                    for _ in range(3):
                        self.refuse_preserving_files('layout_unplaced')
                connect.assert_not_called()
                self.assertEqual((journal.read_bytes(), private.path_identity(str(journal)), journal.stat().st_mode),
                                 before)
                self.d.write_bytes(original[:page_size])
                self.assertEqual(self.recover().action, action)
                self.assertEqual(self.d.read_bytes(), original)
                self.assertFalse(journal.exists())

    def test_catalogue_errors_with_invalid_utf8_messages_have_typed_refusals(self):
        for side, expected in (('H', 'recovery'), ('D', 'layout_unplaced')):
            with self.subTest(side=side):
                self.fresh()
                self.prepare()
                path = self.h if side == 'H' else self.d
                with edit(path) as db:
                    db.execute('CREATE TABLE ficQQQional(x)')
                raw = path.read_bytes()
                damaged = raw.replace(b'TABLE ficQQQional', b'TABLX ficQQQional').replace(b'QQQ', b'\xff\xfeQ')
                self.assertNotEqual(raw, damaged)
                path.write_bytes(damaged)
                for _ in range(3):
                    self.refuse_preserving_files(expected)

    def test_bad_partner_schema_format_without_a_readable_marker_is_unplaced(self):
        for byte in (9, 255):
            with self.subTest(byte=byte):
                self.fresh()
                self.prepare()
                raw = bytearray(self.d.read_bytes())
                raw[47] = byte
                self.d.write_bytes(raw)
                for _ in range(3):
                    self.refuse_preserving_files('layout_unplaced')

    def test_prepared_partner_with_unreadable_extra_catalogue_entries_is_not_empty(self):
        for expected in ('stale', 'step3_pending'):
            for declaration in ('CREATE TABLE ficQQQional(x)', 'CREATE VIEW vv AS SELECT 1 /*QQQ*/'):
                with self.subTest(host=expected, declaration=declaration):
                    self.fresh()
                    origin = self.prepare().origin
                    if expected == 'step3_pending':
                        self.set_host_marker(origin, 'split')
                    with edit(self.d) as db:
                        db.execute(declaration)
                    self.d.write_bytes(self.d.read_bytes().replace(b'QQQ', b'f\xfff'))
                    before = snapshot(self.host)
                    for _ in range(3):
                        self.assertEqual(self.recover().action, expected)
                        self.assertEqual(snapshot(self.host), before)

    def test_recovery_keeps_a_final_partner_with_an_unreadable_marker(self):
        self.prepare()
        with edit(self.d) as db:
            db.execute('DROP TABLE duplum_meta')
        self.refuse_preserving_files('layout_unplaced')

    def test_recovery_calls_pending_intents_before_inventory_or_sqlite_open(self):
        before = snapshot(self.host)
        with self.scope() as held, patch.object(move, '_pending_intents') as intents, \
                patch.object(move, '_partner_names', wraps=move._partner_names) as names, \
                patch.object(storage, '_connect', wraps=storage._connect) as connect:
            def check(scope):
                self.assertIs(scope, held)
                names.assert_not_called()
                connect.assert_not_called()

            intents.side_effect = check
            self.assertEqual(self.recover(scope=held).action, 'prepare')
            intents.assert_called_once_with(held)
            names.assert_called()
            connect.assert_called()
        self.assertEqual(snapshot(self.host), before)

    def test_publication_cannot_replace_a_file_that_appeared_after_recovery(self):
        publish = private.publish_no_replace
        for name in (storage.ORIGIN_FILE, storage.DATABASE):
            with self.subTest(name=name):
                self.fresh()
                original = self.h.read_bytes()

                def arriving(source, old, target, new):
                    if new == name:
                        private_bytes(self.partner / name, b'Fictional file that appeared')
                    return publish(source, old, target, new)

                with patch.object(private, 'publish_no_replace', arriving):
                    with self.assertRaises(FileExistsError):
                        self.prepare()
                self.assertEqual((self.partner / name).read_bytes(), b'Fictional file that appeared')
                self.assertEqual(self.h.read_bytes(), original)

    def test_split_host_recovers_only_its_matching_partner_and_never_creates_one(self):
        origin = self.prepare().origin
        self.set_host_marker(origin, 'split')
        self.refuse_preserving_files('origin')
        with edit(self.d) as db:
            db.execute("INSERT INTO owner_record_identity VALUES ('fictional','{}')")
        before = snapshot(self.host)
        self.assertEqual(self.recover(), move.MoveRecovery('step3_pending', origin))
        self.assertEqual(snapshot(self.host), before)
        with edit(self.d) as db:
            db.execute("UPDATE duplum_meta SET state='split'")
        self.refuse_preserving_files('split_schema')
        self.set_host_marker(1 if origin != 1 else 2, 'split')
        self.refuse_preserving_files('origin')
        self.fresh()
        self.set_host_marker(origin, 'split')
        self.refuse_preserving_files('partner_missing')
        self.assertFalse(self.partner.exists())
        self.host = self.root / 'finished'
        pair = build_split_pair(self.host)
        before = snapshot(self.host)
        self.assertEqual(self.recover(), move.MoveRecovery('already_moved', pair['origin']))
        self.assertEqual(snapshot(self.host), before)

    def test_split_recovery_checks_one_file_at_a_time_and_reflushes_partner(self):
        self.host = self.root / 'finished-cursors'
        pair = build_split_pair(self.host)
        events = []
        before = snapshot(self.host)

        def track(opener, label):
            @contextmanager
            def opened(*args, **kwargs):
                with opener(*args, **kwargs) as db:
                    events.append(('open', label))
                    schemas = [name for _, name, _ in db.execute('PRAGMA database_list') if name != 'temp']
                    self.assertEqual(schemas, ['main'])
                    yield db
                events.append(('closed', label))
            return opened

        with patch.object(move, '_host_connection', track(move._host_connection, 'H')), \
                patch.object(move, '_partner_connection', track(move._partner_connection, 'D')), \
                patch.object(private, 'full_flush', side_effect=lambda fd: events.append(('flush', fd))), \
                patch.object(private, 'folder_barrier', side_effect=lambda folder, fd: events.append(('barrier', fd))):
            for _ in range(2):
                events.clear()
                self.assertEqual(self.recover(), move.MoveRecovery('already_moved', pair['origin']))
                self.assertEqual(events[:4], [('open', 'H'), ('closed', 'H'), ('open', 'D'), ('closed', 'D')])
                self.assertEqual([event for event, _ in events[4:]], ['flush', 'barrier'])
                self.assertEqual(events[4][1], events[5][1])
        self.assertEqual(snapshot(self.host), before)

    def test_prepared_host_and_each_nonzero_unmarked_header_refuse(self):
        origin = self.prepare().origin
        self.set_host_marker(origin, 'prepared')
        self.refuse_preserving_files('host_prepared')
        for key in ('application_id', 'user_version'):
            with self.subTest(key=key):
                self.fresh()
                with edit(self.h) as db:
                    db.execute('PRAGMA ' + key + '=17')
                self.refuse_preserving_files('host_header')
                self.assertFalse(self.partner.exists())

    def test_borrowed_host_lock_and_backup_holds_cannot_overlap_writer(self):
        fd = private.open_private_rw(str(self.host / storage.HOST_LOCK))
        try:
            self.assertTrue(private.try_lock(fd, record_ownership=True))
            self.assertEqual(self.recover(host_lock_fd=fd).action, 'prepare')
            self.assertTrue(private.lock_is_held(fd))
            proof = backup_for(self.h)
            with self.scope(host_lock_fd=fd) as held:
                move.prepare_move(held, proof)
                self.assertIsNotNone(held.partner_lock_fd)
                with held.backup_holds() as backup_scope:
                    self.assertEqual((backup_scope.host_lock_fd, backup_scope.host_database_fd),
                                     (fd, held.host_database_fd))
                    for folder, name in ((held.host, storage.HOST_LOCK), (held.partner, storage.LOCK_FILE)):
                        probe = private.open_private_rw(os.path.join(folder.path, name))
                        try:
                            self.assertFalse(private.try_lock(probe))
                        finally:
                            private.close_lock(probe)
                    with self.assertRaises(storage.StorageError) as refused:
                        with move.open_partner_builder(held, proof):
                            self.fail('Backup A lock may still be held.')
                    self.assertEqual(refused.exception.kind, 'move_scope')

                def check_writer(db):
                    self.assertTrue(db.in_transaction)
                    self.assertIsNone(db.isolation_level)
                    self.assertEqual(db.execute('PRAGMA fullfsync').fetchone(), (1,))
                    self.assertEqual(db.execute('PRAGMA main.secure_delete').fetchone(), (1,))

                with move.open_partner_builder(held, proof) as (db, _):
                    check_writer(db)
                move.publish_partner(held)
                with move.open_host_switch(held, proof) as (db, _):
                    check_writer(db)
                self.assertTrue(private.lock_is_held(fd))
            with self.assertRaises(storage.StorageError):
                held.check_paths()
            self.assertTrue(private.lock_is_held(fd))
        finally:
            private.close_lock(fd)

    def test_single_file_writers_qualify_bridge_attachment_marker(self):
        for name, opener in ((storage.PREPARING_DATABASE, move.open_partner_builder),
                             (storage.DATABASE, move.open_host_switch)):
            with self.subTest(name=name):
                self.fresh()
                proof = backup_for(self.h)
                if name == storage.PREPARING_DATABASE:
                    self.staging()
                else:
                    self.prepare()
                before = snapshot(self.host)
                with self.scope() as held:
                    held._pin_partner(name)
                    locks = self.held_locks()
                    self.assertEqual({private.path_identity(str(self.host / path)) for path in locks},
                                     {private.file_identity(fd)[:2]
                                      for fd in (held.host_lock_fd, held.partner_lock_fd)})
                    held_before = snapshot(self.host, locks)
                    self.assertEqual({path for path, value in held_before.items() if isinstance(value, tuple)},
                                     locks)
                    with opener(held, proof) as (db, _):
                        self.assertEqual(db.execute('SELECT duplum_bridge_attachment_state(?)', (b'{}',)).fetchone(),
                                         (CLEAR,))
                    with patch.object(move, 'bind_bridge_marker', return_value=False):
                        with self.assertRaises(storage.StorageError) as refused:
                            with opener(held, proof):
                                self.fail('Writer accepted an unavailable marker.')
                        self.assertEqual(refused.exception.kind, 'schema_marker_unavailable')
                    self.assertEqual(snapshot(self.host, locks), held_before)
                self.assertEqual(snapshot(self.host), before)

    def test_backup_digest_is_checked_before_preparation_and_writer(self):
        proof = backup_for(self.h)
        with edit(self.h) as db:
            db.execute("UPDATE notes SET message='Fictional new body'")
        with self.scope() as held:
            with self.assertRaises(storage.StorageError) as refused:
                move.prepare_move(held, proof)
            self.assertEqual(refused.exception.kind, 'backup')
            self.assertFalse(self.partner.exists())
            self.prepare_and_publish(held, backup_for(self.h))
            with self.assertRaises(storage.StorageError) as refused:
                with move.open_host_switch(held, proof):
                    self.fail('Writer used an older backup.')
            self.assertEqual(refused.exception.kind, 'backup')

    def test_prepare_refuses_when_fullfsync_cannot_be_enabled(self):
        def unavailable(backend):
            return backend.db.execute('PRAGMA fullfsync=OFF')
        with patch.object(storage.StorageOperations, 'enable_fullfsync', unavailable):
            with self.assertRaises(storage.StorageError) as refused:
                self.staging()
        self.assertEqual(refused.exception.kind, 'fullfsync')
        self.assertFalse(self.d.exists())
        self.assertFalse(self.origin.exists())

    def journal(self, database, kind='-journal'):
        return database.with_name(database.name + kind)

    def test_empty_host_preserves_journal_for_an_original_nonempty_database(self):
        original = self.h.read_bytes()
        write_hot_journal(self.h, original, (1, 2))
        self.h.write_bytes(b'')
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            self.refuse_preserving_files('recovery')
        connect.assert_not_called()

    def test_empty_host_can_recover_a_journal_from_a_zero_page_database(self):
        journal = write_hot_journal(self.h, self.h.read_bytes(), ())
        with journal.open('r+b') as stream:
            stream.seek(16)  # Before first use, the database has zero original pages.
            stream.write(bytes(4))
        self.h.write_bytes(b'')

        self.assertEqual(self.recover().action, 'prepare')
        self.assertEqual(self.h.read_bytes(), b'')
        self.assertFalse(self.partner.exists())

    def hot_pair(self):
        origin = self.prepare().origin
        before = snapshot(self.host)
        self.set_host_marker(origin, 'split')
        with edit(self.h) as db:
            db.execute("UPDATE notes SET message='Fictional uncommitted body'")
        with edit(self.d) as db:
            db.execute("UPDATE duplum_meta SET state='split'")
        master = self.journal(self.h, '-mjA1B2C39D4')
        private_bytes(master, b''.join(os.fsencode(str(self.journal(db))) + b'\0' for db in (self.h, self.d)))
        for path in (self.h, self.d):
            original = before[path.relative_to(self.host)]
            write_hot_journal(path, original, changed_pages(original, path.read_bytes()), super_journal=master)
        return before, master

    def test_recovery_refuses_hot_two_file_journal_without_recovering_either_file(self):
        original, _ = self.hot_pair()
        self.assertNotEqual(self.h.read_bytes(), original[self.h.relative_to(self.host)])
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            self.refuse_preserving_files('superjournal')
        connect.assert_not_called()

    def test_recovery_rolls_back_independent_hot_journals(self):
        self.prepare()
        original = snapshot(self.host)
        with edit(self.h) as db:
            db.execute("UPDATE notes SET message='Fictional uncommitted body'")
        with edit(self.d) as db:
            db.execute("INSERT INTO owner_record_identity VALUES ('fictional','{}')")
        for path in (self.h, self.d):
            before = original[path.relative_to(self.host)]
            write_hot_journal(path, before, changed_pages(before, path.read_bytes()))
        self.assertEqual(self.recover().action, 'reuse')
        self.assertEqual(snapshot(self.host), original)
        self.assertEqual(storage.recover(str(self.host))['state'], 'unsplit')

    def test_renamed_folder_with_hot_two_file_journal_refuses_before_sqlite(self):
        self.hot_pair()
        moved = self.root / 'renamed'
        self.host.rename(moved)
        self.host = moved
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            self.refuse_preserving_files('superjournal')
        connect.assert_not_called()

    def test_hot_superjournal_cannot_name_files_outside_checked_pair(self):
        _, master = self.hot_pair()
        master.write_bytes(os.fsencode(str(self.root / 'elsewhere')) + b'\0')
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            self.refuse_preserving_files('superjournal')
        connect.assert_not_called()

    def test_recovery_refuses_a_hot_journal_trailer_even_without_its_superjournal(self):
        original, master = self.hot_pair()
        with self.h.open('r+b') as stream:
            stream.write(original[self.h.relative_to(self.host)][:100])
        self.d.write_bytes(original[self.d.relative_to(self.host)])
        master.unlink()
        with patch.object(storage, '_connect') as connect:
            self.refuse_preserving_files('superjournal')
        connect.assert_not_called()

    def test_case_alias_for_hot_journal_refuses_before_sqlite_can_use_it(self):
        original = self.h.read_bytes()
        with edit(self.h) as db:
            db.execute("UPDATE notes SET message='Fictional uncommitted body'")
        outside = self.root / 'fictional-master'
        private_bytes(outside, b'fictional out-of-cohort super-journal')
        canonical = self.journal(self.h)
        write_hot_journal(self.h, original, changed_pages(original, self.h.read_bytes()), super_journal=outside)
        intermediary = self.host / 'fictional-intermediary'
        alias = self.host / (self.h.name.upper() + '-journal')
        canonical.rename(intermediary)
        intermediary.rename(alias)
        self.assertIn(alias.name, {path.name for path in self.host.iterdir()})
        if not canonical.exists() or not canonical.samefile(alias):
            self.skipTest('The fixture volume uses case-sensitive paths.')
        before = snapshot(self.host)
        with patch.object(storage, '_connect') as connect, self.assertRaises(storage.StorageError) as refused:
            self.recover()
        self.assertEqual(refused.exception.kind, 'companions')
        self.assertIn(alias.name, str(refused.exception))
        connect.assert_not_called()
        self.assertEqual(snapshot(self.host), before)
        self.assertEqual(outside.read_bytes(), b'fictional out-of-cohort super-journal')

    def test_recovery_removes_remaining_empty_and_zero_headed_one_file_journals(self):
        self.prepare()
        original = snapshot(self.host)
        private_bytes(self.journal(self.h), b'\0Fictional leftover')
        private_bytes(self.journal(self.d), b'')
        old = private.NoLinkFolder.remove
        removed = []

        def tracking(folder, name, expect):
            removed.append(name)
            return old(folder, name, expect)

        with patch.object(private.NoLinkFolder, 'remove', tracking):
            self.assertEqual(self.recover().action, 'reuse')
        self.assertLessEqual(set(removed), {self.journal(self.h).name, self.journal(self.d).name})
        self.assertFalse(self.journal(self.h).exists())
        self.assertFalse(self.journal(self.d).exists())
        self.assertEqual(snapshot(self.host), original)

    def test_recovery_refuses_an_orphan_superjournal_in_either_folder(self):
        for side in ('host', 'partner'):
            with self.subTest(side=side):
                self.fresh()
                self.prepare()
                private_bytes(self.journal(self.h if side == 'host' else self.d, '-mjA1B2C39D4'), b'Fictional orphan')
                with patch.object(storage, '_connect') as connect:
                    self.refuse_preserving_files('superjournal')
                connect.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'A shared mode is a POSIX journal fault.')
    def test_nonprivate_leftover_and_identity_swap_refuse_without_removal(self):
        self.prepare()
        journal = self.journal(self.h)
        private_bytes(journal, b'\0first')
        journal.chmod(0o644)
        self.refuse_preserving_files('companions')
        journal.chmod(0o600)
        replacement = self.root / 'replacement'
        private_bytes(replacement, b'\0changed')
        old = private.NoLinkFolder.remove

        def swapping(folder, name, expect):
            if name == journal.name:
                replacement.replace(journal)
            return old(folder, name, expect)

        with patch.object(private.NoLinkFolder, 'remove', swapping):
            with self.assertRaises(storage.StorageError) as refused:
                self.recover()
        self.assertEqual(refused.exception.kind, 'changed')
        self.assertEqual(journal.read_bytes(), b'\0changed')

    def test_another_sqlite_writer_keeps_its_live_journal(self):
        self.prepare()
        ready = self.root / 'ready'
        child = subprocess.Popen([sys.executable, '-B', '-c', LIVE_CHILD, str(self.h), str(ready)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            limit = time.monotonic() + 10
            while not ready.exists() and child.poll() is None and time.monotonic() < limit:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            journal = self.journal(self.h)
            self.assertTrue(journal.exists())
            before = journal.read_bytes()
            with self.assertRaises(storage.StorageError) as refused:
                self.recover()
            self.assertEqual(refused.exception.kind, 'locked')
            self.assertIn('locked', str(refused.exception.__cause__))
            self.assertEqual(journal.read_bytes(), before)
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)

    def test_writer_rechecks_keep_sqlite_lock_against_a_second_process(self):
        proof = backup_for(self.h)
        with self.scope() as held:
            self.prepare_and_publish(held, proof)
            with move.open_host_switch(held, proof) as (db, _):
                self.assert_busy_writer(self.h)
                held.check_paths()
                held.check_partner()
                self.assert_busy_writer(self.h)
                db.execute("UPDATE notes SET message='Fictional rolled back body'")
        self.assertEqual(backup_for(self.h), proof)

    def test_refused_host_reentry_leaves_writer_lock_in_place(self):
        proof = backup_for(self.h)
        with self.scope() as held:
            self.prepare_and_publish(held, proof)
            with move.open_host_switch(held, proof):
                open_file = private.NoLinkFolder.open_existing_rw

                def reject_another_database_open(folder, name):
                    self.assertFalse(folder.path == str(self.host) and name == storage.HOST_DATABASE)
                    return open_file(folder, name)

                with patch.object(private.NoLinkFolder, 'open_existing_rw', reject_another_database_open):
                    with self.assertRaises(storage.StorageError) as refused:
                        self.recover(host_lock_fd=held.host_lock_fd)
                self.assertEqual(refused.exception.kind, 'move_scope')
                self.assert_busy_writer(self.h)
        self.assertEqual(backup_for(self.h), proof)
        self.assertEqual(self.recover().action, 'reuse')

    def test_process_stop_after_each_publication_step(self):
        for step, expected in (('origin', 'prepare'), ('database', 'reuse'), ('folder', 'reuse')):
            with self.subTest(step=step):
                self.fresh()
                original = self.h.read_bytes()
                result = subprocess.run([sys.executable, '-B', '-c', PUBLISH_CHILD, str(self.host), step],
                                        capture_output=True, timeout=25)
                self.assertEqual(result.returncode, 71, result.stderr.decode(errors='replace'))
                self.assertEqual(self.h.read_bytes(), original)
                self.assertEqual(self.recover().action, expected)
                self.assertEqual(self.prepare().action, 'prepared')
                self.assertEqual(self.h.read_bytes(), original)


LIVE_CHILD = """
import os, pathlib, sqlite3, sys
os.umask(0o077)
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute('PRAGMA cache_spill=OFF')
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE notes SET message='Fictional live writer'")
pathlib.Path(sys.argv[2]).touch()
sys.stdin.read()
"""

LOCK_PROBE = """
import sqlite3, sys
with sqlite3.connect(sys.argv[1], timeout=0) as db:
    try:
        db.execute('BEGIN EXCLUSIVE' if len(sys.argv) == 3 else 'BEGIN IMMEDIATE')
    except sqlite3.OperationalError as error:
        if 'locked' in str(error):
            sys.exit(23)
        raise
    db.rollback()
"""

PUBLISH_CHILD = """
import hashlib, os, sys
from pathlib import Path
sys.path.insert(0, str(Path('duplum/src').resolve()))
from duplum import move_storage, private_storage, storage
state, step = sys.argv[1:]
body = (Path(state) / storage.HOST_DATABASE).read_bytes()
proof = move_storage.VerifiedBackup(len(body), hashlib.sha256(body).hexdigest())
publish = private_storage.publish_no_replace
def stop_after_publish(source, old, target, new):
    publish(source, old, target, new)
    if new == {'origin': storage.ORIGIN_FILE, 'database': storage.DATABASE,
               'unpublish-database': storage.PREPARING_DATABASE}.get(step):
        os._exit(71)
sync = private_storage.NoLinkFolder.sync
def stop_after_sync(folder):
    sync(folder)
    if step == 'folder' and storage.DATABASE in folder.names():
        os._exit(71)
private_storage.publish_no_replace = stop_after_publish
private_storage.NoLinkFolder.sync = stop_after_sync
with move_storage.hold_move_locks(state) as held:
    move_storage.prepare_move(held, proof)
    move_storage.publish_partner(held)
"""


if __name__ == '__main__':
    unittest.main()
