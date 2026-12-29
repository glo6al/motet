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
from unittest import mock
from duplum import private_storage as private, restore_journal as writer, restore_state as state
from duplum.restore_locks import hold_restore_locks

INTENT = dict(restore_id='a' * 32, created='2026-12-30T12:00:00Z',
              backup_name='20261229T120000Z-manual-11111111', backup_generation='1' * 32,
              backup_manifest_sha256='2' * 64)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fresh()

    def fresh(self, name='state'):
        self.path = Path(self.temp.name) / name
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
        foreign.write_bytes(b'owner data')
        foreign.chmod(0o600)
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
            self.assertEqual(os.umask(0o077), 0o077)
            return create(*args)
        previous = os.umask(0o022)
        try:
            with mock.patch.object(private, 'create_temp', checked_create):
                self.start()
            self.assertEqual(os.umask(0o022), 0o022)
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
        self.addCleanup(os.umask, previous)
        with hold_restore_locks(self.path) as held, mock.patch.object(os, 'write', return_value=0):
            with self.assertRaises(state.RestoreError):
                writer.begin(held, INTENT)
        self.assertEqual(os.umask(0o022), 0o022)
        self.assertIsNone(state.read_pending(self.path))
        self.assertTrue(any(self.path.rglob('.intent-*')))

    def test_concurrent_begin_and_reader_preserve_one_complete_intent(self):
        stopped, published, ready = threading.Event(), threading.Event(), threading.Barrier(3, timeout=20)
        errors, results, seen = [], [], []
        def read():
            try:
                while not stopped.is_set():
                    pending = state.read_pending(self.path)
                    if pending is not None:
                        self.assertEqual((pending.revision, pending.stage), (1, 'begun'))
                        seen.append(pending)
                        published.set()
            except BaseException as error:
                errors.append(error)
        def begin(letter):
            ready.wait()
            try:
                with hold_restore_locks(self.path) as held:
                    results.append(writer.begin(held, dict(INTENT, restore_id=letter * 32)))
            except state.RestoreError as error:
                errors.append(error.code)
        reader = threading.Thread(target=read)
        writers = [threading.Thread(target=begin, args=(letter,)) for letter in ('a', 'b')]
        reader.start()
        for thread in writers:
            thread.start()
        try:
            ready.wait()
            for thread in writers:
                thread.join(5)
            self.assertTrue(published.wait(5))
        finally:
            stopped.set()
            reader.join(5)
        self.assertFalse(reader.is_alive() or any(thread.is_alive() for thread in writers))
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn(errors[0], ('running', 'changed'))
        self.assertTrue(seen)
        self.assertTrue(all(pending == results[0].pending for pending in seen))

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


if __name__ == '__main__':
    unittest.main()
