"""Synthetic journal-only proofs; no records or provider folders are opened."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock
from duplum import private_storage as private, restore_journal as writer, restore_state as state, storage
from duplum.restore_locks import hold_restore_locks

INTENT = dict(restore_id='a' * 32, created='2026-12-30T12:00:00Z',
              backup_name='20261229T120000Z-manual-11111111', backup_generation='1' * 32,
              backup_manifest_sha256='2' * 64)


class JournalTests(unittest.TestCase):
    def test_backup_name_validation_matches_the_offline_manifest(self):
        from duplum.backup_manifest import NAME
        self.assertEqual(state.NAME.pattern, NAME.pattern)
        self.assertEqual(state.NAME.flags, NAME.flags)
        good = ('20261229T120000Z-manual-11111111', '20261229T120000Z-pre-move-abcdef09')
        bad = ('', '../20261229T120000Z-manual-11111111',
               '20261229T120000Z-manual-11111111\n', '20261229T120000Z-manual-11111111/extra',
               '20261229T120000Z-manual-ABCDEF09', '20261229T120000Z-automatic-11111111',
               '20261229T120000Z-manual-1111111', '２０２６1229T120000Z-manual-11111111')
        for name in good + bad:
            with self.subTest(name=name):
                self.assertEqual(bool(state.NAME.fullmatch(name)), name in good)
                self.assertEqual(bool(state.NAME.fullmatch(name)), bool(NAME.fullmatch(name)))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fresh()

    def fresh(self, name='state'):
        self.path = Path(self.temp.name).resolve(strict=True) / name
        with private.open_folder(self.path.parent, writable=True) as parent:
            parent.mkdir(name)
        with private.open_folder(self.path, private=True, writable=True) as root:
            os.close(root.create('officer-messages.lock'))
            root.mkdir('attachments')
            with root.folder('attachments', private=True, writable=True) as child:
                os.close(child.create('writer.lock'))

    def start(self):
        with hold_restore_locks(self.path) as held:
            return writer.begin(held, INTENT)

    def test_fixture_resolves_a_linked_temp_parent_and_product_still_refuses_it(self):
        real = Path(self.temp.name).resolve(strict=True) / 'real-temp-parent'
        private.make_private_folder(str(real))
        alias = real.with_name('linked-temp-parent')
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest('Creating a directory link is unavailable.')
        with tempfile.TemporaryDirectory(dir=str(alias)) as temporary:
            probe = SimpleNamespace(temp=SimpleNamespace(name=temporary))
            JournalTests.fresh(probe, 'canonical-state')
            unresolved = Path(temporary) / 'canonical-state'
            self.assertEqual(probe.path, Path(temporary).resolve(strict=True) / 'canonical-state')
            self.assertNotEqual(probe.path, unresolved)
            with private.open_folder(probe.path, private=True):
                pass
            with self.assertRaises(OSError):
                with private.open_folder(unresolved, private=True):
                    self.fail('The product followed the fixture parent link.')

    def test_absence_immutable_pending_and_no_update_api(self):
        self.assertIsNone(state.read_pending(self.path))
        self.assertIsNone(state.read_pending(self.path / 'absent'))
        first = self.start()
        self.assertEqual(first.digest, hashlib.sha256((self.path / state.JOURNAL).read_bytes()).hexdigest())
        self.assertEqual(state.read_pending(self.path), first.pending)
        self.assertFalse(hasattr(writer, 'checkpoint'))
        with hold_restore_locks(self.path) as held, self.assertRaises(state.RestoreError):
            writer.begin(held, INTENT)
        with self.assertRaises(AttributeError):
            first.pending.stage = 'fenced'
        with self.assertRaises(TypeError):
            state.RestoreError('journal').details['content'] = 'forbidden'

    def test_strict_decoder_rejects_unsafe_or_future_fields(self):
        pending = self.start().pending
        original = pending._asdict()
        changes = [
            ('version', True),
            ('version', 3),
            ('version', 1),
            ('version', 1.0),
            ('revision', True),
            ('revision', 0),
            ('revision', 2),
            ('stage', 'placed'),
            ('stage', 'fenced'),
            ('created', '٢٠٢٦-12-30T12:00:00Z'),
            ('set_aside', '../elsewhere'),
            ('restore_id', 'A' * 32),
            ('created', '2026-02-30T12:00:00Z'),
            ('backup_name', '../backup'),
            ('backup_generation', []),
            ('backup_manifest_sha256', 'z' * 64),
            ('backup_name', '20260230T120000Z-manual-11111111'),
            ('backup_name', '20261229T120000Z-manual-99999999'),
        ]
        invalid = [b'[]', b'null', b'\xff', b' ' * (state.LIMIT + 1), b'{"version":1,"version":1}']
        invalid += [json.dumps(dict(original, **{key: value})).encode() for key, value in changes]
        invalid += [json.dumps(dict(original, extra=1)).encode(), json.dumps({}).encode()]
        invalid += [state.encode(pending) + b' ' * state.LIMIT]
        invalid += [state.encode(pending).replace(b'{', b'{"version":1,', 1)]
        unpadded='2026-1-1T1:1:1Z'
        invalid += [state.encode(dict(original,created=unpadded,set_aside=unpadded.replace('-','').replace(':','')+'-'+original['restore_id']))]
        for raw in invalid:
            with self.subTest(raw=raw[:80]), self.assertRaises(state.RestoreError):
                state.decode(raw)
        self.assertEqual(state.decode(state.encode(pending)), pending)
        with hold_restore_locks(self.path) as held:
            for bad in (None, {}, dict(INTENT, stage='fenced')):
                with self.assertRaises(state.RestoreError) as caught:
                    writer.begin(held, bad)
                self.assertEqual(caught.exception.code, 'journal')

    def session(self,held):
        return writer.begin(held,dict(INTENT,original={'officer-messages.sqlite3':None},planned={}))

    def undo_receipts(self,held,session):
        metadata=dict(source='officer-messages.sqlite3',target=session.progress+'/original/officer-messages.sqlite3',kind='absent',identity=None,size=0,sha256=None)
        writer.append_receipt(held,session,'undo.begin','',{})
        for operation in ('park.prepare','park.done','undo.prepare','undo.done'):
            writer.append_receipt(held,session,operation,'officer-messages.sqlite3',metadata)
        writer.append_receipt(held,session,'undone','',{})

    def test_marker_absence_discovers_and_republishes_owned_intent(self):
        with hold_restore_locks(self.path) as held:
            session=self.session(held)
            (self.path/state.JOURNAL).unlink()
            self.assertEqual(state.read_pending(self.path).restore_id,session.intent['restore_id'])
            self.assertEqual(writer.load(held).digest,session.digest)
            self.assertTrue((self.path/state.JOURNAL).exists())

    def test_missing_progress_folder_after_enumeration_fails_closed(self):
        with hold_restore_locks(self.path) as held:session=self.session(held)
        original=private.NoLinkFolder.folder
        def removed(folder,name,*args,**kwargs):
            if name==session.intent['set_aside']:raise FileNotFoundError('fictional removal after enumeration')
            return original(folder,name,*args,**kwargs)
        with mock.patch.object(private.NoLinkFolder,'folder',removed),self.assertRaises(state.RestoreError):state.read_pending(self.path)

    def test_undone_stays_gated_until_verified_retirement(self):
        with hold_restore_locks(self.path) as held:
            session=self.session(held);self.undo_receipts(held,session)
            self.assertEqual(state.read_pending(self.path).stage,'undone')
            writer.retire(held,session)
            self.assertIsNone(state.read_pending(self.path))
            self.assertEqual((self.path/session.progress/'retired.json').read_bytes(),state.encode(session.intent))

    def test_retirement_preserves_a_last_moment_foreign_edit_and_gates(self):
        with hold_restore_locks(self.path) as held:
            session=self.session(held);self.undo_receipts(held,session)
            original=private.publish_no_replace
            def edited(*args):
                (self.path/state.JOURNAL).write_bytes(b'fictional owner edit')
                return original(*args)
            with mock.patch.object(private,'publish_no_replace',edited),self.assertRaises(state.RestoreError):writer.retire(held,session)
            self.assertEqual((self.path/session.progress/'retired.json').read_bytes(),b'fictional owner edit')
            with self.assertRaises(state.RestoreError):state.read_pending(self.path)

    def test_retirement_flushes_both_parents_before_attesting_the_retired_marker(self):
        with hold_restore_locks(self.path) as held:
            session = self.session(held)
            self.undo_receipts(held, session)
            rename, sync, read = private.publish_no_replace, private.NoLinkFolder.sync, state._read
            renamed, flushed, checked = [], set(), []

            def retired(source, old, destination, new):
                result = rename(source, old, destination, new)
                if old == state.JOURNAL and new == 'retired.json':
                    renamed.extend((source.identity()[:2], destination.identity()[:2]))
                return result

            def synced(folder):
                result = sync(folder)
                if renamed:
                    flushed.add(folder.identity()[:2])
                return result

            def attested(folder, name):
                if name == 'retired.json' and renamed:
                    self.assertEqual(set(renamed) - flushed, set(), 'Retirement was attested before both parent flushes.')
                    checked.append(True)
                return read(folder, name)

            with mock.patch.object(private, 'publish_no_replace', retired), \
                    mock.patch.object(private.NoLinkFolder, 'sync', synced), mock.patch.object(state, '_read', attested):
                writer.retire(held, session)
            self.assertEqual(len(renamed), 2)
            self.assertTrue(checked)

    def test_file_reader_enforces_its_own_exact_byte_limit_before_decoding(self):
        path = self.path / 'intent.json'
        with os.fdopen(private.create_private_file(str(path)), 'wb') as output:
            output.write(b' ' * state.LIMIT)
        with private.open_folder(self.path, private=True) as root:
            self.assertEqual(len(state._read(root, 'intent.json')[0]), state.LIMIT)
            with path.open('ab') as output:
                output.write(b' ')
            with self.assertRaises(state.RestoreError) as caught:
                state._read(root, 'intent.json')
        self.assertEqual(caught.exception.code, 'changed')
        self.assertEqual(path.stat().st_size, state.LIMIT + 1)

    def test_receipts_are_immutable_and_done_requires_prepare(self):
        with hold_restore_locks(self.path) as held:
            session=self.session(held)
            metadata=dict(source='officer-messages.sqlite3',target=session.progress+'/original/officer-messages.sqlite3',kind='absent',identity=None,size=0,sha256=None)
            with self.assertRaises(state.RestoreError):writer.append_receipt(held,session,'aside.done','officer-messages.sqlite3',metadata)
            first=writer.append_receipt(held,session,'aside.prepare','officer-messages.sqlite3',metadata)
            self.assertEqual(writer.append_receipt(held,session,'aside.prepare','officer-messages.sqlite3',metadata),first)
            with self.assertRaises(state.RestoreError):writer.append_receipt(held,session,'aside.prepare','officer-messages.sqlite3',dict(metadata,target='elsewhere'))
            with self.assertRaises(state.RestoreError):writer.append_receipt(held,session,'fenced','',{})

    def test_inventory_decoder_at_limit_and_limit_plus_one(self):
        pending=self.start().pending._asdict()
        pending['original']={str(number):None for number in range(state.MAX_INVENTORY)}
        self.assertEqual(len(state.decode(state.encode(pending)).original),state.MAX_INVENTORY)
        pending['original']['extra']=None
        with self.assertRaises(state.RestoreError):state.decode(state.encode(pending))

    def test_no_marker_missing_or_insecure_root_preserves_absence(self):
        self.assertIsNone(state.read_pending(self.path/'absent'))
        if os.name!='nt':
            self.path.chmod(0o755)
            try:self.assertIsNone(state.read_pending(self.path))
            finally:self.path.chmod(0o700)

    def test_existing_foreign_journal_and_orphan_are_never_removed(self):
        foreign = self.path / state.JOURNAL
        with os.fdopen(private.create_private_file(str(foreign)), 'wb') as output:
            output.write(b'owner data')
        orphan = self.path / '.restore-journal-foreign'
        orphan.write_bytes(b'keep')
        with hold_restore_locks(self.path) as held, self.assertRaises(state.RestoreError):
            writer.begin(held, INTENT)
        with self.assertRaises(state.RestoreError):
            state.read_pending(self.path)
        self.assertEqual(foreign.read_bytes(), b'owner data')
        self.assertEqual(orphan.read_bytes(), b'keep')

    def test_begin_preserves_a_foreign_entry_created_just_before_publication(self):
        publish = private.publish_no_replace
        def race(*args):
            (self.path / state.JOURNAL).write_bytes(b'owner edit')
            return publish(*args)
        with hold_restore_locks(self.path) as held, mock.patch.object(private, 'publish_no_replace', race):
            with self.assertRaises(state.RestoreError):
                writer.begin(held, INTENT)
        self.assertEqual((self.path / state.JOURNAL).read_bytes(), b'owner edit')

    def test_begin_refuses_expired_scope_without_writes(self):
        with hold_restore_locks(self.path) as held:
            pass
        with self.assertRaises(state.RestoreError) as caught:
            writer.begin(held, INTENT)
        self.assertEqual(caught.exception.code, 'held')
        self.assertIsNone(state.read_pending(self.path))
        self.assertFalse(list(self.path.glob('.restore-journal-*')))

    def test_private_creation_and_unsafe_links(self):
        create = private.create_temp
        def checked_create(*args):
            mask = os.umask(0o077)
            os.umask(mask)
            if os.name != 'nt':
                self.assertEqual(mask, 0o077)
            return create(*args)
        previous = os.umask(0o022)
        effective = os.umask(0o022)
        try:
            with mock.patch.object(private, 'create_temp', checked_create):
                self.start()
            self.assertEqual(os.umask(effective), effective)
        finally:
            os.umask(previous)
        path = self.path / state.JOURNAL
        if not private.WIN:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.chmod(0o644)
            with self.assertRaises(state.RestoreError):
                state.read_pending(self.path)
            path.chmod(0o600)
        target = self.path / 'kept'
        path.rename(target)
        for link in ('hard', 'symbolic'):
            try:
                os.link(target, path) if link == 'hard' else os.symlink(target, path)
            except OSError:
                continue
            try:
                with self.assertRaises(state.RestoreError):
                    state.read_pending(self.path)
            finally:
                path.unlink()
        self.assertEqual(state.decode(target.read_bytes()).stage, 'begun')

    def test_flush_order_and_short_write_failure(self):
        events = []
        fsync, publish, sync = os.fsync, private.publish_no_replace, private.NoLinkFolder.sync
        def flush(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                events.append('file')
            return fsync(fd)
        def renamed(*args):
            events.append('rename')
            return publish(*args)
        def parent(folder):
            events.append('parent')
            return sync(folder)
        with hold_restore_locks(self.path) as held:
            with mock.patch.object(os, 'fsync', flush), mock.patch.object(private, 'publish_no_replace', renamed), mock.patch.object(private.NoLinkFolder, 'sync', parent):
                writer.begin(held, INTENT)
        self.assertEqual(events.count('rename'), 2)
        for index,event in enumerate(events):
            if event=='rename':self.assertEqual(events[index-1:index+2], ['file','rename','parent'])
        self.fresh('short-state')
        previous = os.umask(0o022)
        effective = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        with hold_restore_locks(self.path) as held, mock.patch.object(os, 'write', return_value=0):
            with self.assertRaises(state.RestoreError):
                writer.begin(held, INTENT)
        self.assertEqual(os.umask(effective), effective)
        self.assertIsNone(state.read_pending(self.path))
        self.assertTrue(any(self.path.rglob('.intent-*')))

    def test_windows_effective_mask_keeps_both_creation_checks(self):
        real_os = os
        masks = [0]
        def effective_umask(requested):
            previous = masks[0]
            masks[0] = requested & 0o600
            return previous
        class Platform:
            name = 'nt'
            def __getattr__(self, name):
                return getattr(real_os, name)
            def __setattr__(self, name, value):
                setattr(real_os, name, value)
            def __delattr__(self, name):
                delattr(real_os, name)
        for name in ('test_private_creation_and_unsafe_links',
                     'test_flush_order_and_short_write_failure'):
            with self.subTest(name=name):
                case = JournalTests(name)
                result = unittest.TestResult()
                with mock.patch.dict(case.__class__.__dict__[name].__globals__, {'os': Platform()}), \
                        mock.patch.object(real_os, 'umask', effective_umask):
                    case.run(result)
                self.assertEqual(result.errors, [])
                self.assertEqual(result.failures, [])
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(masks, [0])

    def test_concurrent_begin_and_reader_preserve_one_complete_intent(self):
        stopped, published, ready = threading.Event(), threading.Event(), threading.Barrier(3, timeout=20)
        errors, results, seen = [], [], []
        first_held, second_finished = threading.Event(), threading.Event()
        begin_started, begin_finished = threading.Event(), threading.Event()
        transient = []
        def read():
            try:
                while not stopped.is_set():
                    finished_before_read = begin_finished.is_set()
                    try:
                        pending = state.read_pending(self.path)
                    except state.RestoreError as error:
                        if error.code != 'journal' or finished_before_read or not begin_started.is_set():
                            raise
                        transient.append(error.code)
                        continue
                    if pending is not None:
                        self.assertEqual((pending.revision, pending.stage), (1, 'begun'))
                        seen.append(pending)
                        published.set()
            except BaseException as error:
                errors.append(error)
        def begin(letter):
            ready.wait()
            try:
                if letter == 'b':
                    self.assertTrue(first_held.wait(20))
                with hold_restore_locks(self.path) as held:
                    if letter == 'a':
                        first_held.set()
                        self.assertTrue(second_finished.wait(20))
                    begin_started.set()
                    try:
                        results.append(writer.begin(held, dict(INTENT, restore_id=letter * 32)))
                    finally:
                        begin_finished.set()
            except state.RestoreError as error:
                errors.append(error.code)
            except BaseException as error:
                errors.append(error)
            finally:
                if letter == 'b':
                    second_finished.set()
        reader = threading.Thread(target=read)
        writers = [threading.Thread(target=begin, args=(letter,)) for letter in ('a', 'b')]
        reader.start()
        for thread in writers:
            thread.start()
        try:
            ready.wait()
            for thread in writers:
                thread.join(5)
            self.assertTrue(published.wait(5), (repr(errors), len(results), [thread.is_alive() for thread in writers]))
        finally:
            stopped.set()
            reader.join(5)
        self.assertFalse(reader.is_alive() or any(thread.is_alive() for thread in writers))
        self.assertEqual(len(results), 1)
        self.assertEqual(state.read_pending(self.path), results[0].pending)
        self.assertEqual(len(errors), 1)
        self.assertIn(errors[0], ('running', 'changed'))
        self.assertTrue(seen)
        self.assertTrue(all(pending == results[0].pending for pending in seen))

    def test_pending_reader_during_private_folder_creation(self):
        entered, release = threading.Event(), threading.Event()
        failures, results = [], []
        def pause():
            entered.set()
            self.assertTrue(release.wait(10), 'The creation-window reader did not finish.')
        if private.WIN:
            original = private._win_private
            creator = private._win_mkdir.__code__
            def paused(*args, **kwargs):
                answer = original(*args, **kwargs)
                if (threading.current_thread() is child
                        and sys._getframe(1).f_code is creator and not entered.is_set()):
                    pause()
                return answer
            target, attribute = private, '_win_private'
        else:
            original = private.NoLinkFolder.mkdir
            def paused(folder, name):
                answer = original(folder, name)
                if name == 'restore-set-aside':
                    pause()
                return answer
            target, attribute = private.NoLinkFolder, 'mkdir'
        with hold_restore_locks(self.path) as held:
            def begin():
                try:results.append(writer.begin(held, INTENT))
                except BaseException as error:failures.append(error)
            child = threading.Thread(target=begin)
            with mock.patch.object(target, attribute, paused):
                child.start()
                try:
                    self.assertTrue(entered.wait(10), repr(failures))
                    if private.WIN:
                        with self.assertRaises(state.RestoreError) as caught:
                            state.read_pending(self.path)
                        self.assertEqual(caught.exception.code, 'journal')
                        with self.assertRaises(storage.StorageError) as caught:
                            storage.restore_gate(self.path)
                        self.assertEqual(str(caught.exception), storage.RESTORE_UNFINISHED)
                    else:
                        self.assertIsNone(state.read_pending(self.path))
                        self.assertIsNone(storage.restore_gate(self.path))
                finally:
                    release.set()
                    child.join(10)
            self.assertFalse(child.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(len(results), 1)
            self.assertEqual(state.read_pending(self.path), results[0].pending)

        # Exercise the same refused-open path on systems without Windows sharing rules.
        original = private.NoLinkFolder.folder
        def refused(folder, name, *args, **kwargs):
            if name == 'restore-set-aside':
                raise OSError('fictional folder still held by its creator')
            return original(folder, name, *args, **kwargs)
        with mock.patch.object(private.NoLinkFolder, 'folder', refused):
            with self.assertRaises(state.RestoreError) as caught:
                state.read_pending(self.path)
            self.assertEqual(caught.exception.code, 'journal')
            with self.assertRaises(storage.StorageError) as caught:
                storage.restore_gate(self.path)
            self.assertEqual(str(caught.exception), storage.RESTORE_UNFINISHED)

    def test_simultaneous_nonblocking_attempts_can_both_refuse_without_writes(self):
        identities = {}
        for label, path in (('host', self.path / 'officer-messages.lock'),
                            ('attachment', self.path / 'attachments' / 'writer.lock')):
            fd = private.open_private_rw(str(path))
            try:
                identities[label] = private.file_identity(fd)[:2]
            finally:
                os.close(fd)
        before = {str(path.relative_to(self.path)): path.read_bytes()
                  for path in self.path.rglob('*') if path.is_file()}
        host_held, attachment_held, first_finished = (threading.Event() for _ in range(3))
        failures = []
        native = private.try_lock

        def controlled(fd):
            held = native(fd)
            identity = private.file_identity(fd)[:2]
            name = threading.current_thread().name
            if name == 'first-attempt' and identity == identities['host'] and held:
                host_held.set()
                self.assertTrue(attachment_held.wait(20))
            if name == 'second-attempt' and identity == identities['attachment'] and held:
                attachment_held.set()
                self.assertTrue(first_finished.wait(20))
            return held

        def attempt(first):
            try:
                if not first:
                    self.assertTrue(host_held.wait(20))
                with hold_restore_locks(self.path):
                    self.fail('A split lock set was accepted')
            except state.RestoreError as error:
                failures.append(error.code)
            except BaseException as error:
                failures.append(error)
            finally:
                if first:
                    first_finished.set()

        threads = [threading.Thread(target=attempt, args=(True,), name='first-attempt'),
                   threading.Thread(target=attempt, args=(False,), name='second-attempt')]
        with mock.patch.object(private, 'try_lock', controlled):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertFalse(any(thread.is_alive() for thread in threads), repr(failures))
        self.assertEqual(failures, ['running', 'running'])
        self.assertIsNone(state.read_pending(self.path))
        self.assertEqual(before, {str(path.relative_to(self.path)): path.read_bytes()
                                 for path in self.path.rglob('*') if path.is_file()})
        with hold_restore_locks(self.path) as held:
            held.verify()

    def test_process_death_before_and_after_publication(self):
        child = """import json,os,sys
sys.path.insert(0,sys.argv[1])
from duplum import private_storage as p,restore_journal as w
from duplum.restore_locks import hold_restore_locks
path,cut=sys.argv[2:]
intent=json.loads(os.environ['FICTIONAL_RESTORE_INTENT'])
with hold_restore_locks(path) as h:
 target=os if cut=='file' else p if cut=='rename' else p.NoLinkFolder
 name='fsync' if cut=='file' else 'publish_no_replace' if cut=='rename' else 'sync'
 original=getattr(target,name)
 def die(*args):
  answer=original(*args)
  if cut=='parent' and not os.path.exists(os.path.join(path,'restore.json')):return answer
  os._exit(61)
 setattr(target,name,die)
 w.begin(h,intent)
"""
        source = str(Path(__file__).resolve().parents[1] / 'src')
        env = dict(os.environ, FICTIONAL_RESTORE_INTENT=json.dumps(INTENT))
        for cut in ('file', 'rename', 'parent'):
            with self.subTest(cut=cut):
                self.fresh('death-'+cut)
                journal = self.path / state.JOURNAL
                if journal.exists():
                    journal.unlink()
                result = subprocess.run([sys.executable, '-I', '-S', '-c', child, source, str(self.path), cut],
                                        env=env, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 61, result.stderr)
                pending = state.read_pending(self.path)
                self.assertEqual(pending.revision if pending else None, None if cut == 'file' else 1)

    def test_intent_published_between_absent_read_and_listing_is_accepted(self):
        ready, missing, published = threading.Event(), threading.Event(), threading.Event()
        deadline = 60 if os.name == 'nt' else 30
        writer_errors, reader_errors = [], []
        hits = {'absent': False, 'published': False}
        reader_id = threading.get_ident()
        original_publish, original_read = writer._publish, state._read

        def publication(folder, name, raw, prefix):
            if name == 'intent.json':
                ready.set()
                self.assertTrue(missing.wait(deadline))
            result = original_publish(folder, name, raw, prefix)
            if name == 'intent.json':
                hits['published'] = True
                published.set()
            return result

        def read(folder, name):
            result = original_read(folder, name)
            if name == 'intent.json' and threading.get_ident() == reader_id and result is None:
                hits['absent'] = True
                missing.set()
                self.assertTrue(published.wait(deadline))
            return result

        def begin():
            try:
                with hold_restore_locks(self.path) as held:
                    writer.begin(held, INTENT)
            except BaseException as error:
                writer_errors.append(error)

        pending = None
        with mock.patch.object(writer, '_publish', publication), mock.patch.object(state, '_read', read):
            thread = threading.Thread(target=begin)
            thread.start()
            try:
                self.assertTrue(ready.wait(deadline))
                try:
                    pending = state.read_pending(self.path)
                except state.RestoreError as error:
                    reader_errors.append(error)
            finally:
                missing.set()
                published.set()
                thread.join(deadline)
        self.assertFalse(thread.is_alive())
        self.assertEqual(writer_errors, [])
        self.assertEqual(hits, {'absent': True, 'published': True})
        self.assertEqual(reader_errors, [])
        self.assertEqual(pending.stage, 'begun')

    def authority_folder_identities(self, pending):
        folders = [self.path, self.path / 'restore-set-aside',
                   self.path / 'restore-set-aside' / pending.set_aside]
        receipts = folders[-1] / 'receipts'
        if receipts.exists():
            folders.append(receipts)
        identities = []
        for path in folders:
            with private.open_folder(path, private=True) as folder:
                identities.append(folder.identity()[:2])
        return identities

    def test_load_flushes_visible_intent_after_publication_parent_flush_failure(self):
        for final_name in ('intent.json', state.JOURNAL):
            with self.subTest(final_name=final_name):
                self.fresh('flush-' + final_name.replace('.', '-'))
                published, failed = [], []
                publish, sync = private.publish_no_replace, private.NoLinkFolder.sync

                def renamed(source, temporary, target, name):
                    result = publish(source, temporary, target, name)
                    if name == final_name:
                        published.append(target.identity()[:2])
                    return result

                def interrupted(folder):
                    if published and not failed and folder.identity()[:2] == published[-1]:
                        failed.append(folder.identity()[:2])
                        raise OSError('fictional parent flush failure')
                    return sync(folder)

                with hold_restore_locks(self.path) as held:
                    with mock.patch.object(private, 'publish_no_replace', renamed), mock.patch.object(private.NoLinkFolder, 'sync', interrupted):
                        with self.assertRaises(state.RestoreError):
                            writer.begin(held, INTENT)
                    self.assertEqual(len(published), 1)
                    self.assertEqual(failed, published)
                    with mock.patch.object(private.NoLinkFolder, 'sync', side_effect=AssertionError('Reader wrote a directory')):
                        pending = state.read_pending(self.path)
                    self.assertIsNotNone(pending)
                    expected = self.authority_folder_identities(pending)
                    flushed = []

                    def successful(folder):
                        result = sync(folder)
                        flushed.append(folder.identity()[:2])
                        return result

                    with mock.patch.object(private.NoLinkFolder, 'sync', successful):
                        recovered = writer.load(held)
                    self.assertEqual(recovered.pending.restore_id, pending.restore_id)
                    self.assertEqual(flushed[:len(expected)], expected)

    def test_visible_prepare_replays_flush_all_parent_names_before_returning(self):
        for operation in ('load', 'receipts', 'append_receipt'):
            with self.subTest(operation=operation):
                self.fresh('prepare-' + operation)
                with hold_restore_locks(self.path) as held:
                    session = self.session(held)
                    metadata = self.receipt_metadata(session)
                    path = 'officer-messages.sqlite3'
                    name = hashlib.sha256(('aside.prepare\0' + path).encode()).hexdigest() + '.json'
                    publish, sync = private.publish_no_replace, private.NoLinkFolder.sync
                    published, failed = [], []

                    def renamed(source, temporary, target, final):
                        result = publish(source, temporary, target, final)
                        if final == name:
                            published.append(target.identity()[:2])
                        return result

                    def interrupted(folder):
                        if published and not failed and folder.identity()[:2] == published[-1]:
                            failed.append(folder.identity()[:2])
                            raise OSError('fictional receipt parent flush failure')
                        return sync(folder)

                    with mock.patch.object(private, 'publish_no_replace', renamed), mock.patch.object(private.NoLinkFolder, 'sync', interrupted):
                        with self.assertRaises(state.RestoreError):
                            writer.append_receipt(held, session, 'aside.prepare', path, metadata)
                    self.assertEqual(len(published), 1)
                    self.assertEqual(failed, published)
                    expected = self.authority_folder_identities(session.pending)
                    flushed = []

                    def successful(folder):
                        result = sync(folder)
                        flushed.append(folder.identity()[:2])
                        return result

                    with mock.patch.object(private.NoLinkFolder, 'sync', successful), mock.patch.object(private, 'publish_no_replace', side_effect=AssertionError('Existing receipt was replaced')):
                        if operation == 'load':
                            self.assertEqual(writer.load(held).digest, session.digest)
                        elif operation == 'receipts':
                            self.assertEqual(writer.receipts(held, session), ({'operation': 'aside.prepare', 'relative': path, 'metadata': metadata},))
                        else:
                            self.assertEqual(writer.append_receipt(held, session, 'aside.prepare', path, metadata), {'operation': 'aside.prepare', 'relative': path, 'metadata': metadata})
                    self.assertEqual(flushed[:len(expected)], expected)

    def receipt_metadata(self, session):
        return dict(source='officer-messages.sqlite3', target=session.progress + '/original/officer-messages.sqlite3', kind='absent', identity=None, size=0, sha256=None)

    def write_forged_receipt(self, session, operation, path, metadata):
        raw = state.encode(dict(intent=session.digest, operation=operation, relative=path, metadata=metadata))
        name = hashlib.sha256((operation + '\x00' + path).encode()).hexdigest() + '.json'
        folder = self.path / session.progress / 'receipts'
        with private.open_folder(folder, private=True, writable=True) as held:
            with os.fdopen(held.create(name), 'wb') as stream:
                stream.write(raw)

    def test_markerless_undone_remains_pending_until_retirement(self):
        with hold_restore_locks(self.path) as held:
            session = self.session(held)
            self.undo_receipts(held, session)
        (self.path / state.JOURNAL).unlink()
        pending = state.read_pending(self.path)
        self.assertIsNotNone(pending)
        self.assertEqual(pending.stage, 'undone')

    def test_forged_done_without_prepare_is_refused_by_reader(self):
        with hold_restore_locks(self.path) as held:
            session = self.session(held)
        self.write_forged_receipt(session, 'aside.done', 'officer-messages.sqlite3', self.receipt_metadata(session))
        with self.assertRaises(state.RestoreError):
            state.read_pending(self.path)

    def test_changed_root_identity_is_refused(self):
        with hold_restore_locks(self.path) as held:
            session = self.session(held)
        altered = dict(session.intent, root_identity=[0, 0])
        raw = state.encode(altered)
        (self.path / state.JOURNAL).write_bytes(raw)
        (self.path / session.progress / 'intent.json').write_bytes(raw)
        with self.assertRaises(state.RestoreError):
            state.read_pending(self.path)

    def test_forged_placed_without_all_completion_receipts_is_refused(self):
        with hold_restore_locks(self.path) as held:
            session = self.session(held)
        self.write_forged_receipt(session, 'placed', '', {})
        with self.assertRaises(state.RestoreError):
            state.read_pending(self.path)

    def test_markerless_progress_root_disappearing_after_observation_is_refused(self):
        with hold_restore_locks(self.path) as held:
            self.session(held)
        (self.path / state.JOURNAL).unlink()
        original = private.NoLinkFolder.folder

        def disappear(folder, name, *args, **kwargs):
            if name == 'restore-set-aside':
                raise FileNotFoundError('synthetic race')
            return original(folder, name, *args, **kwargs)
        with mock.patch.object(private.NoLinkFolder, 'folder', disappear), self.assertRaises(state.RestoreError):
            state.read_pending(self.path)

    def test_last_moment_foreign_receipt_is_preserved_and_gates(self):
        with hold_restore_locks(self.path) as held:
            session = self.session(held)
            path = 'officer-messages.sqlite3'
            metadata = self.receipt_metadata(session)
            name = hashlib.sha256(('aside.prepare\x00' + path).encode()).hexdigest() + '.json'
            hit = []

            def intercept(original):

                def race(source, temporary, target, final):
                    if final == name:
                        hit.append(final)
                        with os.fdopen(target.create(final), 'wb') as stream:
                            stream.write(b'fictional owner receipt edit')
                    return original(source, temporary, target, final)
                return race
            with mock.patch.object(private, 'publish_no_replace', intercept(private.publish_no_replace)), mock.patch.object(private, 'replace_child', intercept(private.replace_child)):
                try:
                    with self.assertRaises(state.RestoreError):
                        writer.append_receipt(held, session, 'aside.prepare', path, metadata)
                finally:
                    self.assertEqual(hit, [name])
            self.assertEqual((self.path / session.progress / 'receipts' / name).read_bytes(), b'fictional owner receipt edit')
            with self.assertRaises(state.RestoreError):
                state.read_pending(self.path)


if __name__ == '__main__':
    unittest.main()
