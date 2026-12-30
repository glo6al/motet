"""Dormant preparation on fictional files only, with deterministic durable-boundary faults."""
from contextlib import ExitStack, contextmanager, closing
import ast
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch
from types import SimpleNamespace
import errno

from duplum import namespace, peer_bridge, private_storage as private, storage


class Interrupted(BaseException):
    pass


@contextmanager
def boundaries(fail_at=None, die=False):
    """Trace/inject immediately before and after each Python-controlled durable operation."""
    seen = []
    def step(name):
        seen.append(name)
        if len(seen) == fail_at:
            if die: os._exit(73)
            raise Interrupted(name)
    def wrap(name, operation):
        def call(*args, **kwargs):
            step(name + ':before')
            answer = operation(*args, **kwargs)
            try:
                step(name + ':after')
            except Interrupted:
                # A killed process closes newly returned descriptors too.
                if name in ('folder.create', 'folder.open_or_create'):
                    private.close_lock(answer)
                raise
            return answer
        return call
    fdopen = os.fdopen
    class Marker:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): return self
        def __exit__(self, *args): return self.stream.__exit__(*args)
        def __getattr__(self, name): return getattr(self.stream, name)
        def write(self, raw): return wrap('origin.write', self.stream.write)(raw)
        def flush(self): return wrap('origin.flush', self.stream.flush)()
    original_transaction = peer_bridge.transaction
    @contextmanager
    def transaction(db):
        step('transaction.begin:before')
        with original_transaction(db):
            step('transaction.begin:after')
            yield
            step('transaction.commit:before')
        step('transaction.commit:after')
    with ExitStack() as stack:
        for name in ('mkdir', 'open_or_create', 'create', 'sync'):
            stack.enter_context(patch.object(private.NoLinkFolder, name,
                wrap('folder.' + name, getattr(private.NoLinkFolder, name))))
        stack.enter_context(patch.object(os, 'fsync', wrap('file.fsync', os.fsync)))
        stack.enter_context(patch.object(os, 'fdopen', lambda *a, **kw: Marker(fdopen(*a, **kw))))
        stack.enter_context(patch.object(peer_bridge, 'transaction', transaction))
        yield seen


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.count = 0
        self.host, self.lock = self.fixture()
        self.partner = self.host / 'duplum'

    def fixture(self):
        self.count += 1
        home = self.root / ('fictional-' + str(self.count))
        private.make_private_folder(str(home))
        fd = private.open_lock_file(str(home / storage.HOST_LOCK))
        self.assertTrue(private.try_lock(fd,record_ownership=True))
        self.addCleanup(private.close_lock, fd)
        with os.fdopen(private.create_private_file(str(home / storage.HOST_DATABASE)), 'wb') as stream:
            stream.write(b'fictional host bytes; preparation must never open SQLite here')
        return home, fd

    def prepare(self):
        return storage.prepare_production(str(self.host), host_lock_fd=self.lock)

    def discard(self):
        return storage.discard_stale_preparation(str(self.host), host_lock_fd=self.lock)

    def assert_host_unchanged(self, home):
        self.assertEqual((home / storage.HOST_DATABASE).read_bytes(),
                         b'fictional host bytes; preparation must never open SQLite here')
        self.assertEqual(set(p.name for p in home.iterdir()),
                         {storage.HOST_LOCK, storage.HOST_DATABASE, 'duplum'})

    def test_exact_d_born_tables_triggers_origin_and_pragmas(self):
        secured = []
        original = storage.StorageOperations.secure_delete_on
        def secure(operations):
            answer = original(operations)
            secured.append(operations.db.execute('PRAGMA secure_delete').fetchone())
            return answer
        with patch.object(storage.StorageOperations, 'secure_delete_on', secure):
            result = self.prepare()
        self.assertEqual(secured, [(1,)])
        self.assertEqual(set(result), {'origin', 'database', 'origin_file'})
        self.assertEqual(result['database'], storage.DATABASE + '.preparing')
        self.assertEqual(result['origin_file'], storage.ORIGIN_FILE + '.preparing')
        self.assertEqual(set(p.name for p in self.partner.iterdir()),
                         {storage.LOCK_FILE, result['database'], result['origin_file']})
        with closing(sqlite3.connect(str(self.partner / result['database']))) as db:
            tables = {n for n, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            self.assertEqual(tables, set(storage.BORN_TABLE_SQL) | {'sqlite_sequence'})
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
            self.assertEqual({k: namespace._normalized(v) for k,v in triggers.items()},
                             {k: namespace._normalized(v) for k,v in namespace.NEW_BINDING_TRIGGERS.items()})
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone(), ('delete',))
            self.assertEqual(db.execute('PRAGMA synchronous').fetchone(), (2,))
            self.assertEqual(db.execute('PRAGMA application_id').fetchone(), (result['origin'],))
            self.assertEqual(storage._read_meta(db), dict(id=1, version=1, origin=result['origin'], min_reader=1, state='prepared'))
            for table in tables - {storage.META_TABLE, 'sqlite_sequence'}:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM '+table).fetchone(), (0,))
        self.assertEqual(json.loads((self.partner/result['origin_file']).read_text()),
                         dict(version=1, origin=result['origin']))
        with private.open_folder(str(self.partner), private=True, listing=True) as folder:
            for name in folder.names():
                fd = folder.open(name, private=True, single_link=True); os.close(fd)
        if os.name != 'nt':
            self.assertEqual(self.partner.stat().st_mode & 0o777, 0o700)
            for entry in self.partner.iterdir(): self.assertEqual(entry.stat().st_mode & 0o777, 0o600)
        self.assert_host_unchanged(self.host)

    def test_born_declarations_are_paired_by_name_after_creator_reordering(self):
        tree = ast.parse(Path(storage.__file__).read_text(encoding='utf-8'))
        declaration = next(node.value for node in tree.body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == 'BORN_TABLE_SQL' for target in node.targets))
        environment = dict(vars(storage))
        environment['OwnerOperations'] = SimpleNamespace(_SCHEMA_SQL=tuple(reversed(storage.OwnerOperations._SCHEMA_SQL)))
        reordered = eval(compile(ast.Expression(declaration), '<fictional declarations>', 'eval'), environment)
        self.assertEqual(dict(reordered), dict(storage.BORN_TABLE_SQL))
        self.assertNotIn('requests', reordered)
        for name, sql in reordered.items():
            self.assertEqual(sql.split('(')[0].split()[-1], name)

    def test_prepare_and_discard_never_open_the_host_database_even_read_only(self):
        native_open=os.open
        native_connect=sqlite3.connect
        native_child=private.NoLinkFolder.open
        def reject(path):
            if isinstance(path,(str,bytes,os.PathLike)):
                self.assertNotIn(storage.HOST_DATABASE,os.fsdecode(path),'host database must never be opened')
        def open_file(path,*args,**kwargs):
            reject(path); return native_open(path,*args,**kwargs)
        def connect(path,*args,**kwargs):
            reject(path); return native_connect(path,*args,**kwargs)
        def child(folder,name,*args,**kwargs):
            reject(name); return native_child(folder,name,*args,**kwargs)
        with patch.object(os,'open',open_file), patch.object(sqlite3,'connect',connect), \
             patch.object(private.NoLinkFolder,'open',child):
            self.prepare(); self.assertTrue(self.discard())
        self.assert_host_unchanged(self.host)

    def test_private_mask_is_set_before_sqlite_connect_and_restored(self):
        umask = os.umask
        original = storage._connect
        observations = []
        def connect(*args, **kwargs):
            self.assertEqual(mask.call_args_list, [call(0o077)])
            current = umask(0o022)
            umask(current)
            observations.append(current)
            return original(*args, **kwargs)
        previous = umask(0o077)
        try:
            expected_private = umask(0o022)
            expected_restored = umask(0o022)
            with patch.object(os, 'umask', wraps=umask) as mask, patch.object(storage, '_connect', connect):
                self.prepare()
            self.assertEqual(mask.call_args_list, [call(0o077), call(expected_restored)])
            self.assertEqual(umask(0o022), expected_restored)
        finally:
            umask(previous)
        self.assertEqual(observations, [expected_private])

    def test_both_temporary_files_are_synced_before_the_final_folder_sync(self):
        events=[]
        original_fsync=os.fsync
        original_sync=private.NoLinkFolder.sync
        def fsync(fd):
            identity=private.file_identity(fd)[:2]
            result=original_fsync(fd)
            events.append(('file',identity))
            return result
        def sync(folder):
            result=original_sync(folder)
            events.append(('folder',folder.path))
            return result
        with patch.object(os,'fsync',fsync), patch.object(private.NoLinkFolder,'sync',sync):
            result=self.prepare()
        for name in (result['database'],result['origin_file']):
            identity=private.path_identity(str(self.partner/name))
            self.assertIn(('file',identity),events)
        self.assertIn(('folder',str(self.host)),events)
        self.assertEqual(events[-1],('folder',str(self.partner)))

    def test_mask_restores_after_failure(self):
        umask = os.umask
        previous = umask(0o022)
        try:
            expected_restored = umask(0o022)
            with patch.object(os, 'umask', wraps=umask) as mask, \
                    patch.object(private.NoLinkFolder, 'mkdir', side_effect=Interrupted()):
                with self.assertRaises(Interrupted):
                    self.prepare()
            self.assertEqual(mask.call_args_list, [call(0o077), call(expected_restored)])
            self.assertEqual(umask(0o022), expected_restored)
        finally:
            umask(previous)

    def test_host_lock_missing_wrong_closed_or_unheld_refuses_before_creating_duplum(self):
        wrong = private.create_private_file(str(self.host/'unrelated-lock'))
        try:
            for fd in (None, -1, wrong):
                with self.subTest(fd=fd), self.assertRaises(storage.StorageError):
                    storage.prepare_production(str(self.host), host_lock_fd=fd)
                self.assertFalse(self.partner.exists())
        finally: os.close(wrong)
        home, lock = self.fixture(); private.close_lock(lock)
        self._cleanups.pop()  # the fixture's lock was deliberately closed
        with self.assertRaises(storage.StorageError):
            storage.prepare_production(str(home), host_lock_fd=lock)
        fd = private.open_private_rw(str(home/storage.HOST_LOCK))
        try:
            with self.assertRaises(storage.StorageError): storage.prepare_production(str(home), host_lock_fd=fd)
        finally: os.close(fd)
        self.assertFalse((home/'duplum').exists())

    def test_other_duplum_lock_holder_refuses_without_discard(self):
        result = self.prepare()

        def snapshot():
            with private.open_folder(str(self.partner), private=True, listing=True) as folder:
                lock = folder.child_stat(storage.LOCK_FILE)
                files = {name: (self.partner / name).read_bytes()
                         for name in folder.names() if name != storage.LOCK_FILE}
                return (lock.st_dev, lock.st_ino, lock.st_size), files

        fd = private.open_private_rw(str(self.partner/storage.LOCK_FILE))
        try:
            self.assertTrue(private.try_lock(fd,record_ownership=True))
            before = snapshot()
            with self.assertRaises(storage.StorageError) as error: self.prepare()
            self.assertEqual(error.exception.kind, 'locked')
            self.assertEqual(snapshot(), before)
            self.assertTrue(private.lock_is_held(fd))
        finally: private.close_lock(fd)
        self.assertTrue((self.partner/result['database']).exists())

    def test_discard_missing_folder_does_not_create_it(self):
        self.assertFalse(self.discard()); self.assertFalse(self.partner.exists())

    def test_retry_flushes_an_existing_folder_entry_left_by_an_interrupted_creator(self):
        original=private.NoLinkFolder.sync
        def stop_before_parent_flush(folder):
            if folder.path==str(self.host):raise Interrupted()
            return original(folder)
        with patch.object(private.NoLinkFolder,'sync',stop_before_parent_flush):
            with self.assertRaises(Interrupted):self.prepare()
        self.assertTrue(self.partner.is_dir())
        seen=[]
        def sync(folder):
            seen.append(folder.path)
            return original(folder)
        with patch.object(private.NoLinkFolder,'sync',sync):self.prepare()
        self.assertEqual(seen[0],str(self.host))
        self.assertLess(seen.index(str(self.host)),seen.index(str(self.partner)))

    def test_exact_stale_files_are_removed_and_persistent_lock_allows_retry(self):
        self.prepare(); self.assertTrue(self.discard())
        self.assertEqual(set(p.name for p in self.partner.iterdir()), {storage.LOCK_FILE})
        self.assertFalse(self.discard())
        self.prepare(); self.prepare(); self.assert_host_unchanged(self.host)

    def test_foreign_final_or_companion_entry_refuses_before_removing_anything(self):
        for name in ('unrelated', storage.DATABASE, storage.ORIGIN_FILE,
                     storage.PREPARING_DATABASE+'-wal',
                     storage.PREPARING_DATABASE+'-shm', storage.PREPARING_DATABASE+'-mj123'):
            with self.subTest(entry=name):
                self.prepare()
                entry=self.partner/name
                with os.fdopen(private.create_private_file(str(entry)), 'wb') as stream: stream.write(b'keep')
                before={p.name:p.read_bytes() for p in self.partner.iterdir()}
                for operation in (self.discard,self.prepare):
                    with self.assertRaises(OSError): operation()
                    self.assertEqual({p.name:p.read_bytes() for p in self.partner.iterdir()}, before)
                entry.unlink(); self.discard()
        self.assert_host_unchanged(self.host)

    def test_checked_temporary_journal_is_removed_last_and_alone_is_stale(self):
        self.prepare()
        journal = self.partner / storage.PREPARING_JOURNAL
        with os.fdopen(private.create_private_file(str(journal)), 'wb') as stream:
            stream.write(b'fictional stale journal')
        removed = []
        original = private.NoLinkFolder.remove
        def remove(folder, name, *args, **kwargs):
            result = original(folder, name, *args, **kwargs)
            removed.append(name)
            return result
        with patch.object(private.NoLinkFolder, 'remove', remove), \
                patch.object(sqlite3, 'connect', side_effect=AssertionError('Discard must not recover stale SQLite')):
            self.assertTrue(self.discard())
        self.assertEqual(removed, [storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN, storage.PREPARING_JOURNAL])
        with os.fdopen(private.create_private_file(str(journal)), 'wb') as stream:
            stream.write(b'fictional journal after database unlink')
        self.assertTrue(self.discard())
        self.assertFalse(journal.exists())
        self.prepare()
        self.assert_host_unchanged(self.host)

    def test_temporary_journal_must_be_private_single_link_and_not_a_link(self):
        self.prepare()
        journal = self.partner / storage.PREPARING_JOURNAL
        def refuse_without_deleting():
            before = {path.name: path.lstat().st_ino for path in self.partner.iterdir()}
            for operation in (self.discard, self.prepare):
                with self.assertRaises(OSError): operation()
                self.assertEqual({path.name: path.lstat().st_ino for path in self.partner.iterdir()}, before)
        with os.fdopen(private.create_private_file(str(journal)), 'wb') as stream:
            stream.write(b'fictional stale journal')
        other = self.root / 'second-journal-name'
        os.link(journal, other)
        try: refuse_without_deleting()
        finally: other.unlink()
        if os.name != 'nt':
            journal.chmod(0o644)
            try: refuse_without_deleting()
            finally: journal.chmod(0o600)
        journal.unlink()
        try: os.symlink(self.partner / storage.PREPARING_DATABASE, journal)
        except OSError as error: self.skipTest('symbolic link unavailable: ' + str(error.errno))
        refuse_without_deleting()
        self.assertTrue(journal.is_symlink())

    def test_nonprivate_journal_refuses_without_removing_preparation(self):
        self.prepare()
        journal = self.partner / storage.PREPARING_JOURNAL
        journal.write_bytes(b'fictional private inherited journal')
        if not private.WIN:
            journal.chmod(0o600)
        with private.open_folder(str(self.partner), private=True) as folder:
            os.close(storage._private_companion(folder, journal.name))
        if private.WIN:
            subprocess.run(['icacls', str(journal), '/grant', '*S-1-1-0:(R)'],
                           check=True, capture_output=True, timeout=30)
        else:
            journal.chmod(0o644)
        before = {path.name: (path.stat().st_ino, path.read_bytes()) for path in self.partner.iterdir()}
        for operation in (self.discard, self.prepare):
            with self.subTest(operation=operation.__name__), self.assertRaises(OSError):
                operation()
            self.assertEqual({path.name: (path.stat().st_ino, path.read_bytes())
                              for path in self.partner.iterdir()}, before)
        self.assert_host_unchanged(self.host)

    def test_windows_journal_checks_identity_links_and_acl_again_at_removal(self):
        identity = (1, 2)
        journal = storage.PREPARING_JOURNAL
        removed = []

        def remove(name, expect):
            if not expect(13):
                return 'changed'
            removed.append(name)
            return 'removed'

        def sync():
            raise AssertionError('Nothing should have been removed.')

        folder = SimpleNamespace(remove=remove, sync=sync)
        for fault in ('identity', 'links', 'access'):
            with self.subTest(fault=fault), ExitStack() as stack:
                stack.enter_context(patch.object(private, 'WIN', True))
                stack.enter_context(patch.object(storage, '_preparation_entries', return_value={journal: identity}))
                stack.enter_context(patch.object(private, 'file_identity',
                    return_value=(1, 3 if fault == 'identity' else 2, 0, 0, 0)))
                stack.enter_context(patch.object(private, '_win_handle_of', return_value=113))
                stack.enter_context(patch.object(private, '_win_facts',
                    return_value=(0, 2 if fault == 'links' else 1, private._FILE_TYPE_DISK)))
                acl = stack.enter_context(patch.object(private, '_win_companion_check',
                    side_effect=private.PrivateStorageError('Fictional nonprivate ACL', 'access')
                    if fault == 'access' else None))
                with self.assertRaises(OSError):
                    storage._discard_preparation(folder)
                if fault == 'access':
                    acl.assert_called_once_with(113)
                else:
                    acl.assert_not_called()
                self.assertEqual(removed, [])

    def test_second_link_on_a_stale_file_is_refused_without_deleting_either_name(self):
        self.prepare(); path=self.partner/storage.PREPARING_DATABASE
        other=self.root/'second-name'; os.link(path,other)
        try:
            with self.assertRaises(OSError): self.discard()
            self.assertTrue(path.exists()); self.assertTrue(other.exists())
        finally: other.unlink()

    @unittest.skipIf(os.name == 'nt', 'POSIX mode proof; native protected access lists checked above')
    def test_nonprivate_stale_file_is_not_deleted_or_repaired(self):
        self.prepare(); path=self.partner/storage.PREPARING_DATABASE; path.chmod(0o644)
        before=path.read_bytes()
        with self.assertRaises(OSError): self.discard()
        self.assertEqual(path.stat().st_mode & 0o777,0o644);self.assertEqual(path.read_bytes(),before)

    def test_symlink_at_a_temporary_name_is_refused_without_following_or_deleting(self):
        self.prepare(); path=self.partner/storage.PREPARING_ORIGIN
        path.unlink(); target=self.root/'untouched';target.write_bytes(b'fictional untouched bytes')
        try: os.symlink(target,path)
        except OSError as error: self.skipTest('symbolic link unavailable: '+str(error.errno))
        with self.assertRaises(OSError):self.discard()
        self.assertTrue(path.is_symlink());self.assertEqual(target.read_bytes(),b'fictional untouched bytes')

    def test_actual_process_death_inside_each_schema_write_retries(self):
        script = """
import os,sys
sys.path.insert(0,sys.argv[2])
from duplum import storage,private_storage as p
home=sys.argv[1]
fd=p.open_private_rw(os.path.join(home,storage.HOST_LOCK))
assert p.try_lock(fd,record_ownership=True)
remaining=int(sys.argv[3])
def wrapped(operation):
    def write(*args,**kwargs):
        global remaining
        result=operation(*args,**kwargs)
        remaining-=1
        if remaining==0:os._exit(73)
        return result
    return write
for name in ('create_born_table','install_binding_triggers','insert_meta'):
    setattr(storage.StorageOperations,name,wrapped(getattr(storage.StorageOperations,name)))
storage.prepare_production(home,host_lock_fd=fd)
"""
        self.assertEqual(len(storage.BORN_TABLE_SQL) + 2, 8)
        for point in range(1,9):
            with self.subTest(schema_write=point):
                home, lock = self.fixture()
                private.close_lock(lock); self._cleanups.pop()
                result = subprocess.run([sys.executable, '-I', '-S', '-c', script, str(home),
                    str(Path(storage.__file__).resolve().parents[1]), str(point)], capture_output=True, timeout=30)
                self.assertEqual(result.returncode,73,result.stderr)
                partner=home/'duplum'
                self.assertTrue((partner/storage.PREPARING_JOURNAL).exists())
                with private.open_folder(str(partner), private=True, listing=True) as folder:
                    for name in folder.names():
                        if private.WIN and name == storage.PREPARING_JOURNAL:
                            fd = storage._private_companion(folder, name)
                        else:
                            fd = folder.open(name, private=True, single_link=True)
                        os.close(fd)
                fd=private.open_private_rw(str(home/storage.HOST_LOCK))
                try:
                    self.assertTrue(private.try_lock(fd,record_ownership=True))
                    if point%2:
                        self.assertTrue(storage.discard_stale_preparation(str(home),host_lock_fd=fd))
                    prepared=storage.prepare_production(str(home),host_lock_fd=fd)
                    self.assertFalse((partner/storage.PREPARING_JOURNAL).exists())
                    self.assertTrue((partner/prepared['database']).exists())
                finally: private.close_lock(fd)
                self.assert_host_unchanged(home)

    def test_actual_death_at_every_durable_boundary(self):
        home,lock=self.fixture()
        with boundaries() as trace: storage.prepare_production(str(home),host_lock_fd=lock)
        script="""
import os,runpy,sys
sys.path.insert(0,sys.argv[2])
from duplum import storage,private_storage as p
space=runpy.run_path(sys.argv[3])
fd=p.open_private_rw(os.path.join(sys.argv[1],storage.HOST_LOCK))
assert p.try_lock(fd,record_ownership=True)
with space['boundaries'](int(sys.argv[4]),die=True):
    storage.prepare_production(sys.argv[1],host_lock_fd=fd)
"""
        for number,label in enumerate(trace,1):
            with self.subTest(boundary=number,label=label):
                home,lock=self.fixture()
                private.close_lock(lock); self._cleanups.pop()
                process=subprocess.run([sys.executable,'-I','-S','-c',script,str(home),
                    str(Path(storage.__file__).resolve().parents[1]),str(Path(__file__).resolve()),str(number)],
                    capture_output=True,timeout=30)
                self.assertEqual(process.returncode,73,process.stderr)
                fd=private.open_private_rw(str(home/storage.HOST_LOCK))
                try:
                    self.assertTrue(private.try_lock(fd,record_ownership=True))
                    partner=home/'duplum'
                    before={p.name:p.read_bytes() for p in partner.iterdir()} if partner.exists() else {}
                    result=storage.prepare_production(str(home),host_lock_fd=fd)
                    self.assertTrue((partner/result['database']).exists())
                    self.assertFalse((partner/storage.PREPARING_JOURNAL).exists())
                finally:private.close_lock(fd)
                self.assert_host_unchanged(home)

    def test_each_durable_boundary_interrupts_safely_and_retries(self):
        home,lock=self.fixture()
        with boundaries() as trace: storage.prepare_production(str(home),host_lock_fd=lock)
        self.assertIn('transaction.commit:after',trace);self.assertIn('origin.write:after',trace)
        self.assertIn('file.fsync:after',trace);self.assertIn('folder.sync:after',trace)
        for number,label in enumerate(trace,1):
            with self.subTest(boundary=number,label=label):
                home,lock=self.fixture()
                with boundaries(number):
                    with self.assertRaises(Interrupted): storage.prepare_production(str(home),host_lock_fd=lock)
                before=(home/storage.HOST_DATABASE).read_bytes()
                result=storage.prepare_production(str(home),host_lock_fd=lock)
                self.assertTrue((home/'duplum'/result['database']).exists())
                self.assertEqual((home/storage.HOST_DATABASE).read_bytes(),before)
                self.assert_host_unchanged(home)


class WindowsLockReceiptTests(unittest.TestCase):
    @contextmanager
    def fake_windows(self):
        state=SimpleNamespace(held=False,calls=[],closed=[],handle=101)
        def locking(fd,operation,count):
            state.calls.append((fd,operation,count))
            if operation==1:
                if state.held: raise OSError(errno.EACCES,'nonreentrant byte lock')
                state.held=True
            else: state.held=False
        native=SimpleNamespace(LK_NBLCK=1,LK_UNLCK=0,locking=locking)
        with patch.dict(sys.modules,{'msvcrt':native}), patch.object(private,'WIN',True), \
             patch.object(os,'lseek'), patch.object(private,'_WINDOWS_LOCK_RECEIPTS',{}), \
             patch.object(private,'_win_handle_of',side_effect=lambda fd:state.handle), \
             patch.object(private,'_win_duplicate',return_value=201), \
             patch.object(private,'_win_close',side_effect=state.closed.append), \
             patch.object(private,'_same_windows_object',side_effect=lambda a,b:a==101 and b==201):
            yield state

    def test_default_lock_calls_do_not_keep_any_duplicate_or_receipt(self):
        with self.fake_windows() as state, patch.object(private,'_win_duplicate') as duplicate:
            self.assertTrue(private.try_lock(13))
            duplicate.assert_not_called()
            self.assertEqual(private._WINDOWS_LOCK_RECEIPTS,{})
            self.assertFalse(private.lock_is_held(13))
            private.unlock(13)
            self.assertEqual(state.closed,[])

    def test_ownership_proof_does_not_retake_a_nonreentrant_windows_lock(self):
        with self.fake_windows() as state:
            self.assertTrue(private.try_lock(13,record_ownership=True))
            self.assertTrue(private.lock_is_held(13))
            self.assertEqual(state.calls,[(13,1,1)])
            private.unlock(13)
            self.assertEqual(state.closed,[201])
            self.assertFalse(private.lock_is_held(13))

    def test_host_proof_uses_receipt_after_blocked_probe_without_a_lock_gap(self):
        with self.fake_windows() as state:
            self.assertTrue(private.try_lock(13,record_ownership=True))
            folder=SimpleNamespace(open=lambda *args,**kwargs:77)
            def probe(fd):
                self.assertEqual(fd,99,'the caller lock must not be acquired a second time')
                return False
            with patch.object(private,'file_identity',return_value=(1,2,0,0,0)), \
                 patch.object(private,'open_private_rw',return_value=99), \
                 patch.object(private,'try_lock',side_effect=probe), \
                 patch.object(private,'close_lock') as close, patch.object(os,'close'):
                storage._host_lock_proof(folder,'fictional',13)
                close.assert_called_once_with(99)
                private._WINDOWS_LOCK_RECEIPTS.clear()
                with self.assertRaises(storage.StorageError):
                    storage._host_lock_proof(folder,'fictional',13)
            self.assertEqual(state.calls,[(13,1,1)])

    def test_foreign_lock_without_a_receipt_is_not_owned(self):
        with self.fake_windows() as state:
            state.held=True
            self.assertFalse(private.try_lock(13,record_ownership=True))
            self.assertFalse(private.lock_is_held(13))
            self.assertEqual(state.closed,[])

    def test_recycled_descriptor_handle_cannot_reuse_an_old_receipt(self):
        with self.fake_windows() as state:
            self.assertTrue(private.try_lock(13,record_ownership=True))
            state.handle=102
            self.assertFalse(private.lock_is_held(13))
            self.assertEqual(state.calls,[(13,1,1)])
            private._forget_windows_lock(13)
            self.assertEqual(state.closed,[201])

    def test_close_releases_the_duplicate_receipt(self):
        with self.fake_windows() as state, patch.object(os,'close') as close:
            self.assertTrue(private.try_lock(13,record_ownership=True))
            private.close_lock(13)
            self.assertEqual(state.closed,[201])
            close.assert_called_once_with(13)
            self.assertFalse(private.lock_is_held(13))

    def test_unavailable_native_object_comparison_fails_closed(self):
        with patch.object(private.ctypes,'WinDLL',return_value=SimpleNamespace(),create=True):
            self.assertFalse(private._same_windows_object(101,201))


if __name__ == '__main__': unittest.main()
