"""Restore gates precede record opens; ordinary startup retains its prior trace."""
from contextlib import ExitStack
import hashlib
import io
import json
from contextlib import redirect_stdout,redirect_stderr
from types import SimpleNamespace
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'src'),str(ROOT/'duplum/src')]
from duplum import backup,private_storage as private,restore_journal,storage
from duplum.restore_locks import hold_restore_locks
from duplum.cli import serve
from duplum import __main__ as cli
from duplum.cli import storage_backup,backup_wording
import attachments_files
import attachments_store
import officer_messaging as messaging
import server
INTENT=dict(restore_id='a'*32,created='2026-12-30T12:00:00Z',backup_name='20261229T120000Z-manual-11111111',backup_generation='1'*32,backup_manifest_sha256='2'*64)


class Worker:
    def start(self):pass
    def join(self,*args):pass
    def is_alive(self):return False


class StartupGateTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve();self.state=self.root/'fictional-state'
        private.make_private_folder(str(self.state));private.make_private_folder(str(self.state/'attachments'))
        self.sessions=self.root/'sessions';self.sessions.mkdir(mode=0o700)
        for name in ('officer-messages.lock','attachments/writer.lock'):os.close(private.create_private_file(str(self.state/name)))
    def pending(self):
        with hold_restore_locks(self.state) as held:return restore_journal.begin(held,INTENT)
    def snapshot(self):
        return {p.relative_to(self.state).as_posix():p.read_bytes() if p.is_file() else None for p in self.state.rglob('*')}
    def test_pending_blocks_host_before_database_or_worker(self):
        self.pending();before=self.snapshot()
        with patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')),patch.object(messaging.threading,'Thread',side_effect=AssertionError('started worker')):
            with self.assertRaises(messaging.MessagingStorageUnavailable) as caught:messaging.MessagingStore(str(self.state),str(self.sessions))
        self.assertEqual(str(caught.exception),storage.RESTORE_UNFINISHED);self.assertEqual(self.snapshot(),before)
    def test_real_server_start_preserves_restore_reason(self):
        self.pending();destination=self.root/'.live-room';self.state.rename(destination);self.state=destination
        with patch.multiple(server,HOME=str(self.root),CLAUDE_MANAGED=None,ATTACHMENTS=None),patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            store,reason=server.start_messaging()
        self.assertIsNone(store);self.assertEqual(reason,storage.RESTORE_UNFINISHED)
    def test_host_checks_again_after_its_lifetime_lock(self):
        self.pending();native=messaging._restore_gate;calls=[]
        def gate(path):
            calls.append(path)
            if len(calls)>1:return native(path)
        with patch.object(messaging,'_restore_gate',gate),patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            with self.assertRaises(messaging.MessagingStorageUnavailable):messaging.MessagingStore(str(self.state),str(self.sessions))
        self.assertEqual(len(calls),2)
    def test_pending_blocks_attachments_before_objects_creation_and_database(self):
        self.pending();before=self.snapshot()
        with patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            with self.assertRaises(attachments_files.AttachmentError):attachments_files.PrivateFiles(self.state)
            with self.assertRaises(attachments_files.AttachmentError):attachments_store.AttachmentStore(self.state,enabled=True,owner_epoch='a'*64)
        self.assertFalse((self.state/'attachments/objects').exists());self.assertEqual(self.snapshot(),before)
    def test_attachment_checks_again_after_its_lifetime_lock(self):
        self.pending();native=attachments_files._restore_gate;calls=[]
        def gate(path):
            calls.append(path)
            if len(calls)>1:return native(path)
        with patch.object(attachments_files,'_restore_gate',gate),patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            with self.assertRaises(attachments_files.AttachmentError):attachments_files.PrivateFiles(self.state)
        self.assertEqual(len(calls),2);self.assertFalse((self.state/'attachments/objects').exists())
    def test_pending_status_and_backup_never_open_records(self):
        self.pending();before=self.snapshot()
        with patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            report=storage.status(str(self.state));self.assertEqual((report['state'],report['stage']),('restore_pending','begun'))
            with self.assertRaises(backup.BackupError) as caught:backup.make_backup(str(self.state))
            self.assertEqual(caught.exception.kind,'restore_pending')
            with self.assertRaises(backup.BackupError):backup.remove_backup(str(self.state/'backups'),INTENT['backup_name'],state_dir=str(self.state))
            with self.assertRaises(storage.StorageError) as caught:storage.recover(str(self.state))
            self.assertEqual(caught.exception.kind,'restore')
        self.assertEqual(self.snapshot(),before)
    def test_cli_pending_and_malformed_status_use_approved_reasons(self):
        self.pending();output=io.StringIO();errors=io.StringIO()
        with redirect_stdout(output),redirect_stderr(errors),patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            self.assertEqual(cli.main(['storage','status','--state-dir',str(self.state)]),0)
        self.assertEqual(json.loads(output.getvalue())['reason'],storage.RESTORE_STATUS)
        args=SimpleNamespace(state_dir=str(self.state),to=None,list=False,remove=None,json=False)
        with redirect_stderr(errors),patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            self.assertEqual(storage_backup.run(args),1)
        self.assertEqual(errors.getvalue().strip(),backup_wording.I25)
        (self.state/'restore.json').write_bytes(b'fictional edited intent');errors=io.StringIO()
        with redirect_stderr(errors),patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            self.assertEqual(cli.main(['storage','status','--state-dir',str(self.state)]),1)
        self.assertEqual(errors.getvalue().strip(),storage.RESTORE_STATUS)
    def test_pending_blocks_duplum_before_origin_record_or_port_probe(self):
        self.pending()
        with patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')),patch.object(serve.socket,'create_connection',side_effect=AssertionError('probed port')):
            with self.assertRaises(storage.StorageError) as caught:storage.open_checked(str(self.state),layout=storage.PROOF_LAYOUT)
            self.assertEqual(caught.exception.kind,'restore')
            with self.assertRaises(storage.StorageError):serve._host_lock(str(self.state),12345)
    def test_duplum_checks_again_after_its_lifetime_lock(self):
        self.pending();native=storage.restore_gate;calls=[]
        with os.fdopen(private.create_private_file(str(self.state/storage.ORIGIN_FILE)),'wb') as marker:marker.write(b'{"version":1,"origin":173117}\n')
        def gate(path):
            calls.append(path)
            if len(calls)>1:return native(path)
        with patch.object(storage,'restore_gate',gate),patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            with self.assertRaises(storage.StorageError) as caught:storage.open_checked(str(self.state),layout=storage.PROOF_LAYOUT)
        self.assertEqual(caught.exception.kind,'restore');self.assertEqual(len(calls),2)
    def test_malformed_journal_also_blocks_all_record_opens(self):
        (self.state/'restore.json').write_bytes(b'fictional edited intent')
        with patch.object(sqlite3,'connect',side_effect=AssertionError('opened records')):
            with self.assertRaises(messaging.MessagingStorageUnavailable):messaging.MessagingStore(str(self.state),str(self.sessions))
            with self.assertRaises(attachments_files.AttachmentError):attachments_files.PrivateFiles(self.state)
            with self.assertRaises(backup.BackupError):backup.make_backup(str(self.state))
    def test_no_journal_missing_and_insecure_root_keep_status_errors(self):
        paths=[self.root/'absent']
        if os.name!='nt':self.state.chmod(0o755);paths.append(self.state)
        for path in paths:
            def error():
                try:storage.status(str(path))
                except OSError as caught:return type(caught),str(caught)
                self.fail('ordinary unavailable state accepted')
            expected=error()
            with patch.object(storage,'restore_pending',return_value=None):self.assertEqual(error(),expected)
    def test_no_journal_host_startup_trace_and_bytes_equal_disabled_gate(self):
        native=sqlite3.connect
        def run(label,disabled):
            state=self.root/label;traces=[]
            def connect(*args,**kwargs):
                db=native(*args,**kwargs);db.set_trace_callback(traces.append);return db
            with ExitStack() as stack:
                stack.enter_context(patch.object(sqlite3,'connect',connect));stack.enter_context(patch.object(messaging.threading,'Thread',return_value=Worker()))
                stack.enter_context(patch.object(messaging.time,'time',return_value=1800000000))
                if disabled:stack.enter_context(patch.object(storage,'restore_gate',return_value=None))
                store=messaging.MessagingStore(str(state),str(self.sessions))
                try:
                    with patch.object(store,'probe',return_value=(True,'')):store.start()
                finally:store.close()
            files={p.relative_to(state).as_posix():p.read_bytes() for p in state.rglob('*') if p.is_file()}
            return traces,files
        baseline,candidate=run('baseline',True),run('candidate',False)
        self.assertEqual(baseline[0],candidate[0])
        self.assertEqual(set(baseline[1]),set(candidate[1]))
        for name in baseline[1]:self.assertEqual(hashlib.sha256(baseline[1][name]).hexdigest(),hashlib.sha256(candidate[1][name]).hexdigest(),name)


if __name__=='__main__':unittest.main()
