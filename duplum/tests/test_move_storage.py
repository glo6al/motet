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


def snapshot(folder):
    return {path.relative_to(folder): path.read_bytes() for path in folder.rglob('*') if path.is_file()}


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

    def prepare(self):
        proof = backup_for(self.h)
        with self.scope() as held:
            return move.prepare_move(held, proof)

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
                self.assertEqual(self.prepare().action, 'reuse')
                self.assertEqual(self.h.read_bytes(), original)
                self.assertEqual(self.recover().action, 'reuse')
                self.assertEqual(set(path.name for path in self.partner.iterdir()),
                                 {storage.DATABASE, storage.ORIGIN_FILE, storage.LOCK_FILE})

    def test_final_origin_with_matching_preparation_finishes_without_rebuilding(self):
        prepared = self.staging()
        self.staged_origin.rename(self.origin)
        before = snapshot(self.host)
        self.assertEqual(self.recover(), move.MoveRecovery('finish', prepared['origin']))
        self.assertEqual(snapshot(self.host), before)
        self.assertEqual(self.prepare(), move.MoveRecovery('reuse', prepared['origin']))
        self.assertEqual(self.d.read_bytes(), before[self.staged_db.relative_to(self.host)])
        self.assertEqual(self.origin.read_bytes(), before[self.origin.relative_to(self.host)])
        self.assertEqual(self.h.read_bytes(), before[self.h.relative_to(self.host)])

    def test_partial_publication_with_different_origin_or_bad_schema_refuses(self):
        self.staging()
        self.staged_origin.rename(self.origin)
        original = self.origin.read_bytes()
        data = json.loads(original)
        data['origin'] = 1 if data['origin'] != 1 else 2
        self.origin.write_text(json.dumps(data), encoding='utf-8')
        self.refuse_preserving_files('origin')
        self.origin.write_bytes(original)
        with edit(self.staged_db) as db:
            db.execute('ALTER TABLE owner_historical_bindings ADD COLUMN extra TEXT')
        self.refuse_preserving_files('partner_prepared')

    def test_prepared_partner_is_reused_exactly_without_changing_host(self):
        result = self.prepare()
        before = snapshot(self.host)
        identity = private.path_identity(str(self.d))
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.prepare(), result)
        self.assertEqual(snapshot(self.host), before)
        self.assertEqual(private.path_identity(str(self.d)), identity)

    def test_unmarked_host_refuses_nonempty_split_or_different_partner(self):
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
                self.refuse_preserving_files('partner_prepared')

    def test_final_database_without_origin_is_never_created_again(self):
        self.prepare()
        self.origin.unlink()
        self.refuse_preserving_files('preparation_entries')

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

    def test_split_host_requires_matching_split_partner_and_never_creates_one(self):
        origin = self.prepare().origin
        self.set_host_marker(origin, 'split')
        self.refuse_preserving_files('marker')
        with edit(self.d) as db:
            db.execute("UPDATE duplum_meta SET state='split'")
        self.refuse_preserving_files('split_schema')
        self.set_host_marker(1 if origin != 1 else 2, 'split')
        self.refuse_preserving_files('origin')
        self.fresh()
        self.set_host_marker(origin, 'split')
        self.refuse_preserving_files('origin')
        self.assertFalse(self.partner.exists())
        self.host = self.root / 'finished'
        pair = build_split_pair(self.host)
        before = snapshot(self.host)
        self.assertEqual(self.recover(), move.MoveRecovery('already_moved', pair['origin']))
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
                        with move.open_move_writer(held, proof):
                            self.fail('Backup A lock may still be held.')
                    self.assertEqual(refused.exception.kind, 'move_scope')
                with move.open_move_writer(held, proof) as db:
                    self.assertTrue(db.in_transaction)
                    self.assertIsNone(db.isolation_level)
                    self.assertEqual(db.execute('PRAGMA fullfsync').fetchone(), (1,))
                    for schema in ('main', 'duplum'):
                        self.assertEqual(db.execute('PRAGMA ' + schema + '.secure_delete').fetchone(), (1,))
                self.assertTrue(private.lock_is_held(fd))
            with self.assertRaises(storage.StorageError):
                held.check_paths()
            self.assertTrue(private.lock_is_held(fd))
        finally:
            private.close_lock(fd)

    def test_backup_digest_is_checked_before_preparation_and_writer(self):
        proof = backup_for(self.h)
        with edit(self.h) as db:
            db.execute("UPDATE notes SET message='Fictional new body'")
        with self.scope() as held:
            with self.assertRaises(storage.StorageError) as refused:
                move.prepare_move(held, proof)
            self.assertEqual(refused.exception.kind, 'backup')
            self.assertFalse(self.partner.exists())
            move.prepare_move(held, backup_for(self.h))
            with self.assertRaises(storage.StorageError) as refused:
                with move.open_move_writer(held, proof):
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

    def hot_pair(self):
        origin = self.prepare().origin
        before = snapshot(self.host)
        self.set_host_marker(origin, 'split')
        with edit(self.h) as db:
            db.execute("UPDATE notes SET message='Fictional uncommitted body'")
        with edit(self.d) as db:
            db.execute("UPDATE duplum_meta SET state='split'")
        master = self.journal(self.h, '-mjA123')
        private_bytes(master, b''.join(os.fsencode(str(self.journal(db))) + b'\0' for db in (self.h, self.d)))
        for path in (self.h, self.d):
            original = before[path.relative_to(self.host)]
            write_hot_journal(path, original, changed_pages(original, path.read_bytes()), super_journal=master)
        return before, master

    def test_recovery_rolls_back_both_files_before_using_raw_split_marker(self):
        original, _ = self.hot_pair()
        self.assertNotEqual(self.h.read_bytes(), original[self.h.relative_to(self.host)])
        self.assertEqual(self.recover().action, 'reuse')
        self.assertEqual(snapshot(self.host), original)
        self.assertEqual(storage.recover(str(self.host))['state'], 'unsplit')

    def test_renamed_folder_with_hot_two_file_journal_refuses_before_sqlite(self):
        self.hot_pair()
        moved = self.root / 'renamed'
        self.host.rename(moved)
        self.host = moved
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            self.refuse_preserving_files('recovery')
        connect.assert_not_called()

    def test_hot_superjournal_cannot_name_files_outside_checked_pair(self):
        _, master = self.hot_pair()
        master.write_bytes(os.fsencode(str(self.root / 'elsewhere')) + b'\0')
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            self.refuse_preserving_files('recovery')
        connect.assert_not_called()

    def test_empty_zero_headed_and_orphan_superjournals_are_removed_in_order(self):
        self.prepare()
        original = snapshot(self.host)
        private_bytes(self.journal(self.h), b'\0Fictional leftover')
        private_bytes(self.journal(self.d), b'')
        private_bytes(self.journal(self.h, '-mjA123'), b'Fictional orphan')
        old = private.NoLinkFolder.remove
        removed = []

        def tracking(folder, name, expect):
            removed.append(name)
            return old(folder, name, expect)

        with patch.object(private.NoLinkFolder, 'remove', tracking):
            self.assertEqual(self.recover().action, 'reuse')
        self.assertEqual(removed[-1], storage.HOST_DATABASE + '-mjA123')
        self.assertEqual(snapshot(self.host), original)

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
            self.assertEqual(refused.exception.kind, 'recovery')
            self.assertIn('locked', str(refused.exception.__cause__))
            self.assertEqual(journal.read_bytes(), before)
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)

    def test_writer_rechecks_keep_sqlite_lock_against_a_second_process(self):
        proof = backup_for(self.h)
        with self.scope() as held:
            move.prepare_move(held, proof)
            attached = []
            connect = sqlite3.connect

            def outside_writer(*args, **kwargs):
                self.assertFalse(any(connection.in_transaction for connection in attached))
                connection = connect(*args, **kwargs)
                if args[0] != ':memory:':
                    attached.append(connection)
                return connection

            with patch.object(sqlite3, 'connect', outside_writer), move.open_move_writer(held, proof) as db:
                for recheck in (False, True):
                    if recheck:
                        held.check_paths()
                    probe = subprocess.run([sys.executable, '-B', '-c', LOCK_PROBE, str(self.h)],
                                           capture_output=True, timeout=15)
                    self.assertEqual(probe.returncode, 23, probe.stderr.decode(errors='replace'))
                db.execute("UPDATE notes SET message='Fictional rolled back body'")
        self.assertEqual(backup_for(self.h), proof)

    def test_process_stop_after_each_publication_step(self):
        for step, expected in (('origin', 'finish'), ('database', 'reuse'), ('folder', 'reuse')):
            with self.subTest(step=step):
                self.fresh()
                original = self.h.read_bytes()
                result = subprocess.run([sys.executable, '-B', '-c', PUBLISH_CHILD, str(self.host), step],
                                        capture_output=True, timeout=25)
                self.assertEqual(result.returncode, 71, result.stderr.decode(errors='replace'))
                self.assertEqual(self.h.read_bytes(), original)
                self.assertEqual(self.recover().action, expected)
                self.assertEqual(self.prepare().action, 'reuse')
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
        db.execute('BEGIN IMMEDIATE')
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
    if new == {'origin': storage.ORIGIN_FILE, 'database': storage.DATABASE}.get(step):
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
"""


if __name__ == '__main__':
    unittest.main()
