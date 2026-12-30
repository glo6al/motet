"""Offline backup cohort gates touch only private fictional source files."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from duplum import backup_layout as layout, private_storage as private, storage


class CohortTests(unittest.TestCase):
    def setUp(self):
        self.held_locks = {}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'fictional-state'
        private.make_private_folder(str(self.root))
        self.mkdir(self.root / 'attachments')
        self.mkdir(self.root / layout.ATTACHMENT_OBJECTS)
        self.write(self.root / storage.HOST_LOCK, b'')
        self.write(self.root / layout.ATTACHMENT_LOCK, b'')
        self.database(self.root / storage.HOST_DATABASE)
        self.database(self.root / layout.ATTACHMENT_DATABASE)

    def mkdir(self, path):
        private.make_private_folder(str(path))

    def write(self, path, raw):
        if path.exists(): path.unlink()
        with os.fdopen(private.create_private_file(str(path)), 'wb') as stream:
            stream.write(raw)

    def database(self, path):
        self.write(path, b'')
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE fictional(value TEXT)')
            db.execute("INSERT INTO fictional VALUES ('fictional delivery')")

    def split(self):
        self.mkdir(self.root / 'duplum')
        self.write(self.root / 'duplum' / storage.LOCK_FILE, b'')
        self.database(self.root / 'duplum' / storage.DATABASE)
        origin=173117
        self.write(self.root / 'duplum' / storage.ORIGIN_FILE,
                   json.dumps({'version':1,'origin':origin}).encode())
        with closing(sqlite3.connect(self.root / 'duplum' / storage.DATABASE)) as db, db:
            db.execute(storage.META_SQL)
            db.execute("INSERT INTO duplum_meta VALUES (1,1,?,1,'split')",(origin,))
            db.execute('PRAGMA application_id=%d' % origin)
        marker=storage.encode_host_marker(origin,1,'split')
        with closing(sqlite3.connect(self.root/storage.HOST_DATABASE)) as db:
            for name,value in marker.items(): db.execute('PRAGMA '+name+'='+str(value))

    def open(self): return storage.check_pair_offline(str(self.root))

    def bytes(self):
        result = {}
        for path in self.root.rglob('*'):
            if not path.is_file():
                continue
            relative = str(path.relative_to(self.root))
            fd = self.held_locks.get(relative)
            if fd is None:
                result[relative] = path.read_bytes()
            else:
                named = path.stat()
                result[relative] = ('held-lock', private.file_identity(fd), os.fstat(fd).st_size,
                                    (named.st_dev, named.st_ino, named.st_size))
        return result

    def refuse(self, kind):
        before=self.bytes()
        with self.assertRaises(storage.StorageError) as caught:
            with self.open(): self.fail('The refusal gate did not run')
        self.assertEqual(caught.exception.kind,kind)
        self.assertEqual(self.bytes(),before)
        return caught.exception

    def hold(self, relative):
        fd=private.open_private_rw(str(self.root/relative))
        self.assertTrue(private.try_lock(fd))
        self.held_locks[str(Path(relative))] = fd
        self.addCleanup(private.close_lock,fd)
        return fd

    def test_snapshot_reads_all_nonlocks_and_no_held_lock_bytes(self):
        fd = self.hold(storage.HOST_LOCK)
        native, seen = Path.read_bytes, []
        def read(path):
            self.assertNotEqual(path, self.root / storage.HOST_LOCK)
            seen.append(str(path.relative_to(self.root)))
            return native(path)
        with patch.object(Path, 'read_bytes', read):
            snapshot = self.bytes()
        expected = {str(path.relative_to(self.root)) for path in self.root.rglob('*') if path.is_file()}
        self.assertEqual(set(seen), expected - {storage.HOST_LOCK})
        self.assertEqual(snapshot[storage.HOST_LOCK][1], private.file_identity(fd))
        self.assertTrue(all(isinstance(snapshot[name], bytes) for name in seen))

    def test_snapshot_keeps_held_lock_identity_and_size_checks(self):
        fd = self.hold(storage.HOST_LOCK)
        before = self.bytes()
        identity = private.file_identity(fd)
        altered = (identity[0], identity[1] + 1) + identity[2:]
        with patch.object(private, 'file_identity', return_value=altered):
            self.assertNotEqual(self.bytes(), before)
        # Prove the separate size check still notices growth even if the
        # identity provider reports the same saved facts.
        os.write(fd, b'fictional lock growth')
        with patch.object(private, 'file_identity', return_value=identity):
            self.assertNotEqual(self.bytes(), before)

    def test_unsplit_pins_exact_files_and_never_opens_partner(self):
        before=self.bytes()
        with self.open() as cohort:
            self.assertEqual(set(cohort['files']),{storage.HOST_DATABASE,layout.ATTACHMENT_DATABASE})
            self.assertEqual(cohort['report']['state'],'unsplit')
            for fd in cohort['files'].values(): self.assertEqual(os.read(fd,16),b'SQLite format 3\0')
            self.assertEqual(cohort['objects'].path,str(self.root/layout.ATTACHMENT_OBJECTS))
        self.assertEqual(self.bytes(),before)
        self.assertFalse((self.root/'duplum').exists())

    def test_split_pins_origin_and_both_databases(self):
        self.split()
        with self.open() as cohort:
            self.assertEqual(cohort['report']['state'],'split')
            self.assertEqual(len(cohort['files']),4)
            self.assertIn('duplum/'+storage.ORIGIN_FILE,cohort['files'])

    def test_each_lock_is_held_for_the_entire_cohort_scope(self):
        self.split()
        with self.open():
            for relative in (storage.HOST_LOCK,'duplum/'+storage.LOCK_FILE,layout.ATTACHMENT_LOCK):
                fd=private.open_private_rw(str(self.root/relative))
                try: self.assertFalse(private.try_lock(fd),relative)
                finally: private.close_lock(fd)

    def test_host_running_names_only_motet(self):
        self.hold(storage.HOST_LOCK)
        self.assertEqual(self.refuse('running').running,('Motet',))

    def test_busy_host_header_is_never_read_even_if_torn_or_newer(self):
        self.hold(storage.HOST_LOCK)
        path=self.root/storage.HOST_DATABASE
        original=path.read_bytes()
        for raw in (b'torn header', original[:60]+b'fictional future marker'+original[83:]):
            self.write(path,raw)
            with patch.object(storage,'read_host_header',side_effect=AssertionError('busy data was read')):
                self.assertEqual(self.refuse('running').running,('Motet',))

    def test_busy_host_missing_other_records_does_not_mask_running(self):
        self.hold(storage.HOST_LOCK)
        (self.root/layout.ATTACHMENT_DATABASE).unlink()
        (self.root/layout.ATTACHMENT_LOCK).unlink()
        self.assertEqual(self.refuse('running').running,('Motet',))

    def test_busy_host_torn_header_still_names_both_held_locks(self):
        self.split();self.hold(storage.HOST_LOCK);self.hold('duplum/'+storage.LOCK_FILE)
        self.write(self.root/storage.HOST_DATABASE,b'torn header')
        self.assertEqual(self.refuse('running').running,('Motet','Duplum'))

    def test_partner_running_names_only_duplum(self):
        self.split();self.hold('duplum/'+storage.LOCK_FILE)
        self.assertEqual(self.refuse('running').running,('Duplum',))

    def test_both_running_names_both_in_order(self):
        self.split();self.hold(storage.HOST_LOCK);self.hold('duplum/'+storage.LOCK_FILE)
        self.assertEqual(self.refuse('running').running,('Motet','Duplum'))

    def test_attachment_writer_names_motet(self):
        self.hold(layout.ATTACHMENT_LOCK)
        self.assertEqual(self.refuse('running').running,('Motet',))

    def test_every_companion_is_refused_even_empty_or_cleared(self):
        for relative,program in ((storage.HOST_DATABASE,'Motet'),(layout.ATTACHMENT_DATABASE,'Motet')):
            for suffix in ('-journal','-wal','-shm','-mjAB12'):
                path=self.root/(relative+suffix)
                self.write(path,b'\0')
                self.assertEqual(self.refuse('journal').program,program)
                path.unlink()

    def test_partner_companion_names_duplum(self):
        self.split();self.write(self.root/'duplum'/(storage.DATABASE+'-journal'),b'')
        self.assertEqual(self.refuse('journal').program,'Duplum')

    def test_wal_header_without_sidecar_is_refused(self):
        path=self.root/layout.ATTACHMENT_DATABASE
        raw=bytearray(path.read_bytes());raw[18:20]=b'\2\2';self.write(path,raw)
        self.assertEqual(self.refuse('journal').program,'Motet')

    def test_missing_source_or_lock_never_creates_it(self):
        for relative in (storage.HOST_DATABASE,storage.HOST_LOCK,layout.ATTACHMENT_DATABASE,layout.ATTACHMENT_LOCK):
            path=self.root/relative;raw=path.read_bytes();path.unlink()
            self.refuse('missing');self.assertFalse(path.exists());self.write(path,raw)

    @unittest.skipIf(os.name=='nt','POSIX modes; Windows native ACL checks cover the same helper')
    def test_nonprivate_source_is_refused_without_repair(self):
        path=self.root/layout.ATTACHMENT_DATABASE;path.chmod(0o644)
        self.refuse('verification');self.assertEqual(path.stat().st_mode & 0o777,0o644)

    @unittest.skipIf(os.name=='nt','POSIX hard-link fixture')
    def test_second_source_name_is_refused(self):
        os.link(self.root/layout.ATTACHMENT_DATABASE,self.root/'fictional-link')
        self.refuse('verification')

    def test_permission_refusal_is_verification_not_missing(self):
        original=private.NoLinkFolder.open
        def denied(parent,name,*args,**kwargs):
            if name=='ledger.sqlite3':
                raise PermissionError('fictional existing-file permission refusal')
            return original(parent,name,*args,**kwargs)
        with patch.object(private.NoLinkFolder,'open',denied):
            self.refuse('verification')

    @unittest.skipIf(os.name=='nt','POSIX symlink fixture')
    def test_objects_link_is_refused(self):
        path=self.root/layout.ATTACHMENT_OBJECTS;path.rmdir();path.symlink_to(self.root,target_is_directory=True)
        with self.assertRaises(storage.StorageError):
            with self.open(): self.fail('objects link was followed')

    def test_marker_mismatch_refuses(self):
        self.split()
        with closing(sqlite3.connect(self.root/'duplum'/storage.DATABASE)) as db, db:
            db.execute('UPDATE duplum_meta SET origin=origin+1')
        self.refuse('origin')

    def test_newer_marker_reader_refuses(self):
        self.split()
        marker=storage.encode_host_marker(173117,2,'split')
        with closing(sqlite3.connect(self.root/storage.HOST_DATABASE)) as db:
            db.execute('PRAGMA user_version=%d' % marker['user_version'])
        self.refuse('reader')

    def test_only_immutable_source_connections_are_used(self):
        real=storage._connect;calls=[]
        def connect(path,*args,**kwargs):
            calls.append(kwargs);return real(path,*args,**kwargs)
        self.split()
        with patch.object(storage,'_connect',connect):
            with self.open(): pass
        self.assertEqual(calls,[{'readonly':True,'immutable':True}]*2)

    def test_exception_inside_scope_releases_locks_without_conversion(self):
        with self.assertRaisesRegex(RuntimeError,'fictional caller'):
            with self.open(): raise RuntimeError('fictional caller')
        with self.open(): pass

    def test_changed_source_during_scope_refuses_on_exit(self):
        with self.assertRaises(storage.StorageError) as error:
            with self.open():
                with open(self.root/layout.ATTACHMENT_DATABASE,'ab') as stream: stream.write(b'fictional change')
        self.assertEqual(error.exception.kind,'changed')

    def test_companion_appearing_during_scope_refuses_on_exit(self):
        with self.assertRaises(storage.StorageError) as error:
            with self.open():
                self.write(self.root/(layout.ATTACHMENT_DATABASE+'-journal'),b'')
        self.assertEqual(error.exception.kind,'journal')
        self.assertEqual(error.exception.program,'Motet')

    def test_cohort_active_marker_expires_on_success_and_caller_error(self):
        with self.open() as cohort:
            self.assertIs(cohort['_offline_active'],True)
        self.assertIs(cohort['_offline_active'],False)
        with self.assertRaises(RuntimeError):
            with self.open() as failed:
                self.assertIs(failed['_offline_active'],True)
                raise RuntimeError('fictional caller failure')
        self.assertIs(failed['_offline_active'],False)

    def test_readonly_operation_aliases_are_bounded(self):
        with closing(sqlite3.connect(':memory:')) as db:
            operations=storage.StorageOperations(db)
            self.assertEqual(operations.integrity_check().fetchone(),('ok',))
            for method in (operations.integrity_check,operations.application_id_schema,operations.user_version_schema):
                with self.assertRaises(ValueError):method('unsafe;pragma')


if __name__=='__main__':unittest.main()
