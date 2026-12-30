"""The offline namespace table and bounded managed-run backup cohort."""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import unittest
from unittest.mock import patch

from duplum import backup_files as files, backup_layout as layout
from duplum import backup_namespace as native, private_storage as private, storage


_fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
RUN = 'a1234567-1234-4234-8234-123456789abc'


class NamespaceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _fixture['CohortTests']()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root

    def write(self, relative, raw=b'fictional'):
        self.fixture.write(self.root / relative, raw)

    def mkdir(self, relative):
        self.fixture.mkdir(self.root / relative)

    def witness(self, state='never_created'):
        self.write(layout.MANAGED_LOCK, b'')
        self.write(layout.ANCHOR, b'fictional anchor bytes')
        rows = [dict(v=1, state='never_created', owner='a'*64)]
        if state != 'never_created':
            rows.append(dict(state='creating', nonce='b'*64))
        if state == 'initialized':
            rows.append(dict(state='initialized', nonce='b'*64,
                             files={name:[1,2] for name in (layout.MANAGED, layout.REGISTRY,
                                    layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED, layout.MANAGED_EXPECTED)}))
        self.write(layout.AUTHORITY, b''.join((json.dumps(row,sort_keys=True,separators=(',',':'))+'\n').encode() for row in rows))

    def managed(self, complete=False):
        self.mkdir(layout.MANAGED)
        if complete:
            self.fixture.database(self.root/layout.MANAGED/layout.REGISTRY)
            self.write(layout.MANAGED+'/'+layout.REGISTRY_LOCK,b'')
            self.write(layout.MANAGED+'/'+layout.REGISTRY_EXPECTED)
            self.write(layout.MANAGED_EXPECTED)

    def add_run(self, names=('manifest.json','token','run.lock')):
        if not (self.root/layout.MANAGED).exists():self.managed()
        relative=layout.MANAGED+'/'+RUN
        self.mkdir(relative)
        for name in names:self.write(relative+'/'+name,b'' if name=='run.lock' else b'fictional run')
        return relative

    def refuse(self, kind):
        return self.fixture.refuse(kind)

    def test_table_all_eleven_rows_and_lone_lock(self):
        defaults=dict(anchor=False,authority=False,lock=False,managed=False,expected=False,
                      installed=False,state=None,complete=False)
        good=[({},'absent'),({'lock':True},'absent'),({'managed':True},'legacy'),
              ({'expected':True},'legacy'),
              (dict(anchor=True,authority=True,lock=True,state='never_created'),'never_created'),
              (dict(anchor=True,authority=True,lock=True,state='creating',managed=True),'creating'),
              (dict(anchor=True,authority=True,lock=True,state='initialized',managed=True,complete=True),'initialized')]
        for changes, result in good:
            with self.subTest(changes=changes):self.assertEqual(native.classify(**dict(defaults,**changes)),result)
        bad=[dict(anchor=True),dict(authority=True),dict(anchor=True,authority=True),
             dict(anchor=True,authority=True,lock=True,state='initialized'),
             dict(anchor=True,authority=True,lock=True,state='never_created',managed=True),
             dict(installed=True),dict(anchor=True,authority=True,lock=True,state='foreign')]
        for changes in bad:
            with self.subTest(changes=changes):
                with self.assertRaises(native.CaptureError) as error:
                    native.classify(**dict(defaults,**changes))
                self.assertEqual(error.exception.kind,'attachments_incomplete')

    def test_authority_canonical_chain_and_bounded_refusals(self):
        for state in ('never_created','creating','initialized'):
            self.witness(state)
            with private.open_folder(str(self.root),private=True) as root:
                fd=root.open(layout.AUTHORITY,private=True,single_link=True)
                try:self.assertEqual(native.authority_state(fd),state)
                finally:os.close(fd)
        for raw in (b'{}\n',b'{"state":"creating"}\n',b'x'*4097,b'{}',b'\n',b'[]\n'):
            self.write(layout.AUTHORITY,raw)
            with private.open_folder(str(self.root),private=True) as root:
                fd=root.open(layout.AUTHORITY,private=True,single_link=True)
                try:
                    with self.assertRaises(native.CaptureError):native.authority_state(fd)
                finally:os.close(fd)

    def test_absent_native_and_lone_lock_create_nothing(self):
        for lock in (False,True):
            if lock:self.write(layout.MANAGED_LOCK,b'')
            before=self.fixture.bytes()
            with self.fixture.open() as source:
                self.assertEqual(set(source['directories']),{'',layout.ATTACHMENT_DIRECTORY,layout.OBJECTS_PATH})
                self.assertEqual(set(source['locks']),{layout.MANAGED_LOCK} if lock else set())
                source['verify']()
            self.assertEqual(self.fixture.bytes(),before)

    def test_legacy_and_creating_registry_bytes_are_not_opened_as_sqlite(self):
        self.managed()
        self.write(layout.MANAGED+'/'+layout.REGISTRY,b'not sqlite')
        for state in (None,'creating'):
            if state:self.witness(state)
            with self.fixture.open() as source:
                self.assertNotIn(layout.MANAGED+'/'+layout.REGISTRY,source['databases'])
                source['verify']()

    def test_initialized_checks_registry_and_copies_fixed_entries(self):
        self.managed(complete=True);self.witness('initialized')
        self.write(layout.READINESS,b'fictional readiness')
        with self.fixture.open() as source:
            self.assertIn(layout.MANAGED+'/'+layout.REGISTRY,source['databases'])
            self.assertIn(layout.READINESS,source['files'])
            self.assertTrue({layout.ANCHOR,layout.AUTHORITY,layout.MANAGED_EXPECTED} <= source['files'].keys())
            self.assertEqual(set(source['locks']),{layout.MANAGED_LOCK})
        self.write(layout.MANAGED+'/'+layout.REGISTRY,b'broken')
        self.refuse('marker')

    def test_incomplete_states_refuse_without_writes(self):
        self.witness();(self.root/layout.MANAGED_LOCK).unlink();self.refuse('attachments_incomplete')
        self.write(layout.MANAGED_LOCK,b'');self.managed();self.refuse('attachments_incomplete')
        (self.root/layout.ANCHOR).unlink();self.refuse('attachments_incomplete')
        self.write(layout.ANCHOR);self.write(layout.AUTHORITY,b'bad\n');self.refuse('attachments_incomplete')

    def test_host_native_identity_and_owner_guard_each_refuse_missing_witnesses(self):
        for statement in ('CREATE TABLE owner_attachment_namespace_identity(value)',
                          'CREATE TABLE owner_attachment_links(value)',
                          'CREATE TRIGGER owner_attachment_guard_v1_fictional AFTER INSERT ON fictional BEGIN SELECT 1; END'):
            with closing(sqlite3.connect(self.root/storage.HOST_DATABASE)) as db:db.execute(statement)
            self.refuse('attachments_incomplete')
            self.fixture.database(self.root/storage.HOST_DATABASE)

    def test_run_refs_partial_folders_and_opaque_journal(self):
        relative=self.add_run(('manifest.json','token','run.lock','ledger.sqlite3','ledger.sqlite3-journal'))
        self.mkdir(layout.MANAGED+'/b1234567-1234-4234-8234-123456789abc')
        with self.fixture.open() as source:
            self.assertIsInstance(source['directories'][relative],files.DirectoryRef)
            for name in ('manifest.json','ledger.sqlite3','ledger.sqlite3-journal'):
                ref=source['files'][relative+'/'+name]
                self.assertIsInstance(ref,files.FileRef)
                with ExitStack() as stack:self.assertEqual(os.read(files.open_ref(ref,stack),100),b'fictional run')
            self.assertEqual(source['files'][relative+'/ledger.sqlite3-journal'].policy,'sqlite_companion')
            self.assertNotIn(relative+'/ledger.sqlite3',source['databases'])

    @unittest.skipIf(os.name=='nt','POSIX socket name')
    def test_socket_is_recorded_and_not_copied(self):
        relative=self.add_run()
        listener=socket.socket(socket.AF_UNIX);self.addCleanup(listener.close)
        previous=os.getcwd()
        try:
            os.chdir(self.root/relative)
            listener.bind('control.sock')
        finally:os.chdir(previous)
        with self.fixture.open() as source:
            self.assertEqual(source['skipped'],[relative+'/control.sock'])
            self.assertNotIn(relative+'/control.sock',source['files'])
        self.write(relative+'/control.json')
        self.refuse('stray')

    def test_run_unknown_directory_wal_and_symlink_refuse(self):
        relative=self.add_run(())
        for name in ('unknown','ledger.sqlite3-wal','ledger.sqlite3-shm'):
            self.write(relative+'/'+name);self.refuse('stray');(self.root/relative/name).unlink()
        self.mkdir(relative+'/nested');self.refuse('stray');(self.root/relative/'nested').rmdir()
        if os.name!='nt':
            (self.root/relative/'manifest.json').symlink_to(self.root/storage.HOST_DATABASE)
            self.refuse('stray')

    def test_managed_registry_and_run_busy_refuse(self):
        relative=self.add_run()
        self.write(layout.MANAGED_LOCK,b'')
        self.write(layout.MANAGED+'/'+layout.REGISTRY_LOCK,b'')
        for name in (layout.MANAGED_LOCK,layout.MANAGED+'/'+layout.REGISTRY_LOCK,relative+'/run.lock'):
            fd=private.open_private_rw(str(self.root/name));self.assertTrue(private.try_lock(fd))
            try:self.assertEqual(self.refuse('running').running,('Motet',))
            finally:private.close_lock(fd)

    def test_run_is_probed_again_after_copy(self):
        relative=self.add_run()
        with self.assertRaises(storage.StorageError) as error:
            with self.fixture.open():
                fd=private.open_private_rw(str(self.root/relative/'run.lock'))
                self.assertTrue(private.try_lock(fd))
                self.addCleanup(private.close_lock,fd)
        self.assertEqual(error.exception.kind,'running')

    def test_native_source_names_identity_and_digest_are_rechecked(self):
        relative=self.add_run()
        with self.assertRaises(storage.StorageError) as error:
            with self.fixture.open() as source:
                self.write(relative+'/token',b'fictional run')
                source['verify']()
        self.assertEqual(error.exception.kind,'changed')

    def test_absent_optional_entry_must_stay_absent_and_expired_callback_refuses(self):
        with self.fixture.open() as source:callback=source['verify']
        with self.assertRaises(storage.StorageError):callback()
        with self.assertRaises(storage.StorageError) as error:
            with self.fixture.open():self.write(layout.READINESS)
        self.assertEqual(error.exception.kind,'changed')

    def test_new_chat_partial_states_and_clean_nonempty_journal(self):
        self.mkdir(layout.NEW_CHAT)
        for state in ('empty','lock','zero','database','no-lock'):
            if state=='lock':self.write(layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK,b'')
            if state=='zero':self.write(layout.NEW_CHAT+'/'+layout.NEW_CHAT_DATABASE,b'')
            if state=='database':self.fixture.database(self.root/layout.NEW_CHAT/layout.NEW_CHAT_DATABASE)
            if state=='no-lock':(self.root/layout.NEW_CHAT/layout.NEW_CHAT_LOCK).unlink()
            with self.subTest(state=state),self.fixture.open() as source:
                self.assertIn(layout.NEW_CHAT,source['directories'])
                self.assertEqual(layout.NEW_CHAT+'/'+layout.NEW_CHAT_DATABASE in source['databases'],state in ('database','no-lock'))
                source['verify']()

    def test_new_chat_busy_unknown_and_hot_journal_refuse(self):
        self.mkdir(layout.NEW_CHAT);self.write(layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK,b'')
        fd=private.open_private_rw(str(self.root/layout.NEW_CHAT/layout.NEW_CHAT_LOCK));self.assertTrue(private.try_lock(fd))
        try:self.refuse('running')
        finally:private.close_lock(fd)
        self.write(layout.NEW_CHAT+'/unknown');self.refuse('stray');(self.root/layout.NEW_CHAT/'unknown').unlink()
        self.fixture.database(self.root/layout.NEW_CHAT/layout.NEW_CHAT_DATABASE)
        self.write(layout.NEW_CHAT+'/'+layout.NEW_CHAT_DATABASE+'-journal',b'journal')
        self.refuse('journal')

    def test_all_native_lifetime_locks_are_still_held_inside_scope(self):
        self.managed(complete=True);self.witness('initialized')
        self.mkdir(layout.NEW_CHAT);self.write(layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK,b'')
        with self.fixture.open():
            for name in (layout.MANAGED_LOCK,layout.MANAGED+'/'+layout.REGISTRY_LOCK,layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK):
                fd=private.open_private_rw(str(self.root/name))
                try:self.assertFalse(private.try_lock(fd),name)
                finally:private.close_lock(fd)

    def test_registry_companions_refuse_even_for_opaque_legacy(self):
        self.managed()
        self.write(layout.MANAGED+'/'+layout.REGISTRY,b'opaque registry')
        self.write(layout.MANAGED+'/'+layout.REGISTRY+'-journal',b'journal')
        self.assertEqual(self.refuse('journal').program,'Motet')

    def test_registry_and_new_chat_wal_headers_refuse(self):
        self.managed(complete=True);self.witness('initialized')
        path=self.root/layout.MANAGED/layout.REGISTRY
        raw=bytearray(path.read_bytes());raw[18:20]=b'\2\2';self.write(str(path.relative_to(self.root)),raw)
        self.refuse('journal')
        raw[18:20]=b'\1\1';self.write(str(path.relative_to(self.root)),raw)
        self.mkdir(layout.NEW_CHAT)
        self.fixture.database(self.root/layout.NEW_CHAT/layout.NEW_CHAT_DATABASE)
        path=self.root/layout.NEW_CHAT/layout.NEW_CHAT_DATABASE
        raw=bytearray(path.read_bytes());raw[18:20]=b'\2\2';self.write(str(path.relative_to(self.root)),raw)
        self.refuse('journal')

    def test_folder_and_canonical_lock_replacements_refuse(self):
        self.write(layout.MANAGED_LOCK,b'')
        with self.assertRaises(storage.StorageError) as error:
            with self.fixture.open():self.write(layout.MANAGED_LOCK,b'')
        self.assertEqual(error.exception.kind,'changed')
        self.managed()
        with self.assertRaises(storage.StorageError) as error:
            with self.fixture.open():
                (self.root/layout.MANAGED).rename(self.root/'fictional-old-managed')
                self.mkdir(layout.MANAGED)
        self.assertEqual(error.exception.kind,'changed')

    def test_source_content_digest_is_checked_even_with_unchanged_facts(self):
        relative=self.add_run(('token',))
        facts=None
        original=private.file_identity
        def reported(fd):
            value=original(fd)
            return facts if facts is not None and value[:2]==facts[:2] else value
        with patch.object(private,'file_identity',side_effect=reported):
            with self.assertRaises(storage.StorageError) as error:
                with self.fixture.open() as source:
                    facts=source['files'][relative+'/token'].identity
                    with (self.root/relative/'token').open('r+b') as stream:stream.write(b'Fictional run')
                    source['verify']()
        self.assertEqual(error.exception.kind,'changed')

    def test_new_run_or_new_chat_lock_after_capture_refuses(self):
        self.managed();self.mkdir(layout.NEW_CHAT)
        with self.assertRaises(storage.StorageError) as error:
            with self.fixture.open():self.mkdir(layout.MANAGED+'/'+RUN)
        self.assertEqual(error.exception.kind,'changed')
        (self.root/layout.MANAGED/RUN).rmdir()
        with self.assertRaises(storage.StorageError) as error:
            with self.fixture.open():self.write(layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK,b'')
        self.assertEqual(error.exception.kind,'changed')

    def test_empty_managed_and_new_chat_are_explicit_folders(self):
        self.managed();self.mkdir(layout.NEW_CHAT)
        before=self.fixture.bytes()
        with self.fixture.open() as source:
            self.assertIn(layout.MANAGED,source['directories'])
            self.assertIn(layout.NEW_CHAT,source['directories'])
            self.assertNotIn(layout.MANAGED+'/'+layout.REGISTRY,source['files'])
            self.assertNotIn(layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK,source['files'])
        self.assertEqual(self.fixture.bytes(),before)

    def test_managed_inventory_bound_counts_fixed_files_and_empty_runs(self):
        self.managed(complete=True)
        self.add_run(tuple(sorted(layout.RUN_FILES)))
        # Four fixed entries and eight entries in the full run.
        with patch.object(layout,'MAX_MANAGED_INVENTORY',12):
            with self.fixture.open() as source:source['verify']()
        with patch.object(layout,'MAX_MANAGED_INVENTORY',11):self.refuse('stray')
        self.mkdir(layout.MANAGED+'/b1234567-1234-4234-8234-123456789abc')
        with patch.object(layout,'MAX_MANAGED_INVENTORY',12):self.refuse('stray')


# The fixture is loaded as data; do not collect its separate test class twice.
if __name__=='__main__':unittest.main()
