"""The offline namespace table and bounded managed-run backup cohort."""
from contextlib import ExitStack, closing, contextmanager
import json
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import unittest
from unittest.mock import patch

from duplum import backup, backup_files as files, backup_layout as layout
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

    @contextmanager
    def hold_native(self, relative):
        fd = private.open_private_rw(str(self.root / relative))
        self.assertTrue(private.try_lock(fd))
        key = str(Path(relative))
        self.fixture.held_locks[key] = fd
        try:
            yield fd
        finally:
            self.fixture.held_locks.pop(key)
            private.close_lock(fd)

    def test_regular_finder_noise_is_ignored_in_each_native_folder(self):
        relative = self.add_run(('token',))
        self.mkdir(layout.NEW_CHAT)
        folders = (layout.MANAGED, relative, layout.NEW_CHAT)
        for folder in folders:
            for name in ('.DS_Store', '._fictional'):
                self.write(folder+'/'+name)
        # The managed folder, one run folder and its token are the whole count.
        with patch.object(layout, 'MAX_MANAGED_INVENTORY', 3):
            with self.fixture.open() as source:
                self.assertFalse(any('/.DS_Store' in name or '/._' in name
                                     for name in source['files']))
                for folder in folders:
                    self.write(folder+'/._arrived-later')
                source['verify']()
        for folder in folders:
            path = folder+'/unknown'
            self.write(path)
            self.assertEqual(self.refuse('managed_stray').paths, (path,))
            (self.root/path).unlink()

    def test_new_finder_noise_during_real_copy_does_not_change_the_cohort(self):
        relative = self.add_run(('token',))
        self.mkdir(layout.NEW_CHAT)
        original_copy = files.copy
        copied = []

        def copy(fd, parent, name):
            if not copied:
                for folder in (layout.MANAGED, relative, layout.NEW_CHAT):
                    self.write(folder+'/._arrived-during-copy')
            copied.append(name)
            return original_copy(fd, parent, name)

        with patch.object(files, 'copy', side_effect=copy):
            result = backup.make_backup(self.root)
        self.assertTrue(copied)
        verified = backup.verify_backup(Path(result).parent, Path(result).name)
        self.assertFalse(any('/._' in name for name in verified['files']))
        self.assertIn(relative+'/token', verified['files'])

    def test_empty_new_chat_companion_is_a_named_managed_stray(self):
        self.mkdir(layout.NEW_CHAT)
        for suffix in ('-journal', '-wal', '-shm'):
            path = layout.NEW_CHAT+'/'+layout.NEW_CHAT_DATABASE+suffix
            self.write(path, b'')
            self.assertEqual(self.refuse('managed_stray').paths, (path,))
            (self.root/path).unlink()

    def test_finder_named_directories_and_links_are_not_ignored(self):
        relative = self.add_run(())
        self.mkdir(layout.NEW_CHAT)
        for folder in (layout.MANAGED, relative, layout.NEW_CHAT):
            path = folder+'/.DS_Store'
            self.mkdir(path)
            self.assertEqual(self.refuse('managed_stray').paths, (path,))
            (self.root/path).rmdir()
            if os.name != 'nt':
                (self.root/path).symlink_to(self.root/storage.HOST_DATABASE)
                self.assertEqual(self.refuse('managed_stray').paths, (path,))
                (self.root/path).unlink()

    def test_native_lock_data_uses_the_already_locked_descriptor(self):
        self.managed(complete=True)
        self.witness('initialized')
        self.mkdir(layout.NEW_CHAT)
        self.write(layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK, b'')
        names = (layout.MANAGED+'/'+layout.REGISTRY_LOCK,
                 layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK)
        identities = {private.path_identity(str(self.root/name)): name for name in names}
        held = {}
        original_lock, original_read = private.try_lock, os.read
        original_open = files.open_source

        def lock(fd, *args, **kwargs):
            result = original_lock(fd, *args, **kwargs)
            identity = private.file_identity(fd)[:2]
            if result and identity in identities:
                held[identities[identity]] = fd
            return result

        def read(fd, size):
            name = identities.get(private.file_identity(fd)[:2])
            if name is not None and fd != held.get(name):
                raise PermissionError('fictional second-descriptor lock read')
            return original_read(fd, size)

        def open_source(parent, name, policy='private'):
            identity = private.path_identity(str(Path(parent.path)/name))
            if identity in identities:
                raise PermissionError('fictional second data open')
            return original_open(parent, name, policy)

        with patch.object(private, 'try_lock', side_effect=lock), \
                patch.object(os, 'read', side_effect=read), \
                patch.object(files, 'open_source', side_effect=open_source):
            with self.fixture.open() as source:
                self.assertEqual(set(held), set(names))
                for name in names:
                    self.assertEqual(source['files'][name], held[name])
                source['verify']()
                for name in names:
                    self.assertEqual(os.fstat(held[name]).st_size, 0)

    def test_creating_registry_journal_is_opaque_but_initialized_refuses(self):
        self.managed(complete=True)
        self.witness('creating')
        registry = layout.MANAGED+'/'+layout.REGISTRY
        journal = registry+'-journal'
        self.write(registry, b'fictional interrupted registry')
        self.write(journal, b'fictional interrupted journal')
        with self.fixture.open() as source:
            self.assertNotIn(registry, source['databases'])
            for name in (registry, journal):
                os.lseek(source['files'][name], 0, os.SEEK_SET)
                self.assertEqual(os.read(source['files'][name], 100), (self.root/name).read_bytes())
            source['verify']()
        self.witness('initialized')
        self.assertEqual(self.refuse('journal').program, 'Motet')

    def test_both_controls_name_only_the_foreign_control_after_running_probe(self):
        relative = self.add_run(('run.lock', 'control.json', 'control.sock'))
        for windows, foreign in ((False, 'control.json'), (True, 'control.sock')):
            with self.subTest(windows=windows), patch.object(native, '_WINDOWS_CONTROL', windows):
                with self.hold_native(relative+'/run.lock'):
                    error = self.refuse('running')
                    self.assertEqual(error.running, ('Motet',))
                    self.assertFalse(hasattr(error, 'paths'))
                self.assertEqual(self.refuse('managed_stray').paths, (relative+'/'+foreign,))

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
        self.refuse('managed_stray')

    def test_run_unknown_directory_wal_and_symlink_refuse(self):
        relative=self.add_run(())
        for name in ('unknown','ledger.sqlite3-wal','ledger.sqlite3-shm'):
            self.write(relative+'/'+name);self.refuse('managed_stray');(self.root/relative/name).unlink()
        self.mkdir(relative+'/nested');self.refuse('managed_stray');(self.root/relative/'nested').rmdir()
        if os.name!='nt':
            (self.root/relative/'manifest.json').symlink_to(self.root/storage.HOST_DATABASE)
            self.refuse('managed_stray')

    def test_managed_registry_and_run_busy_refuse(self):
        relative=self.add_run()
        self.write(layout.MANAGED_LOCK,b'')
        self.write(layout.MANAGED+'/'+layout.REGISTRY_LOCK,b'')
        for name in (layout.MANAGED_LOCK,layout.MANAGED+'/'+layout.REGISTRY_LOCK,relative+'/run.lock'):
            with self.hold_native(name):self.assertEqual(self.refuse('running').running,('Motet',))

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
        with self.hold_native(layout.NEW_CHAT+'/'+layout.NEW_CHAT_LOCK):self.refuse('running')
        self.write(layout.NEW_CHAT+'/unknown');self.refuse('managed_stray');(self.root/layout.NEW_CHAT/'unknown').unlink()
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
        self.write(layout.MANAGED_LOCK, b'')
        if os.name != 'nt':
            with self.assertRaises(storage.StorageError) as error:
                with self.fixture.open():self.write(layout.MANAGED_LOCK, b'')
            self.assertEqual(error.exception.kind, 'changed')
        self.managed()
        if os.name != 'nt':
            with self.assertRaises(storage.StorageError) as error:
                with self.fixture.open():
                    (self.root/layout.MANAGED).rename(self.root/'fictional-old-managed')
                    self.mkdir(layout.MANAGED)
            self.assertEqual(error.exception.kind, 'changed')

        # Model changed named entries without unlinking Windows' held files/folders.
        # Both simulations also run on POSIX, beside its real replacement checks.
        self.write('fictional-replacement-lock', b'')
        self.mkdir('fictional-replacement-managed')
        original_open = private.NoLinkFolder.open
        original_stat = private.NoLinkFolder.child_stat
        seen = []

        def open_replacement(parent, name, *args, **kwargs):
            if Path(parent.path) == self.root and name == layout.MANAGED_LOCK:
                seen.append('lock')
                name = 'fictional-replacement-lock'
            return original_open(parent, name, *args, **kwargs)

        def stat_replacement(parent, name):
            if Path(parent.path) == self.root and name == layout.MANAGED:
                seen.append('folder')
                name = 'fictional-replacement-managed'
            return original_stat(parent, name)

        for label, method, replacement in (('lock', 'open', open_replacement),
                                           ('folder', 'child_stat', stat_replacement)):
            with self.subTest(replacement=label), self.fixture.open() as source:
                with patch.object(private.NoLinkFolder, method, replacement):
                    with self.assertRaises(storage.StorageError) as error:
                        source['verify']()
                    self.assertEqual(error.exception.kind, 'changed')
                self.assertIn(label, seen)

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
        with patch.object(layout,'MAX_MANAGED_INVENTORY',11):
            self.assertFalse(hasattr(self.refuse('managed_limit'), 'paths'))
        self.mkdir(layout.MANAGED+'/b1234567-1234-4234-8234-123456789abc')
        with patch.object(layout,'MAX_MANAGED_INVENTORY',12):
            self.assertFalse(hasattr(self.refuse('managed_limit'), 'paths'))


# The fixture is loaded as data; do not collect its separate test class twice.
if __name__=='__main__':unittest.main()
