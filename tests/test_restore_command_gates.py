"""Shipped record commands refuse unfinished restores without opening SQLite."""
from contextlib import closing, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'duplum/src'), str(ROOT / 'scripts')]
from duplum import backup, peer_bridge, peer_recovery, private_storage as private, restore_journal, restore_state, storage
from duplum.restore_engine import Engine
from duplum.cli.backup_wording import I25
import attachments_native_namespace as native_namespace
import attachments_native_deletion as native_deletion
from duplum.cli import watch_bridge_preflight as preflight, watch_bridge_recover as recover_cli, watch_peer

spec = importlib.util.spec_from_file_location('fictional_install_reply_hook', ROOT / 'scripts/install_reply_hook.py')
hook_cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook_cli)
FIXTURE = runpy.run_path(str(ROOT / 'duplum/tests/test_backup_cohort.py'))
IDENTIFIER = '11111111-1111-4111-8111-111111111111'


class CommandGateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve() / 'fictional-home'
        private.make_private_folder(self.home)
        self.project = self.home / 'fictional-project'
        self.project.mkdir(mode=0o700)
        fixture = FIXTURE['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.state = self.home / '.live-room'
        fixture.root.rename(self.state)
        fixture.root = self.state
        self.image = Path(backup.make_backup(self.state))
        for name in (backup.HOST, backup.LEDGER):
            with closing(sqlite3.connect(self.state / name)) as db, db:
                db.execute('UPDATE fictional SET value=?', ('newer fictional records',))
        self.original = self.records()
        self.mechanic = Engine(self.state, fixture=True)

    def records(self):
        return {name: (self.state / name).read_bytes() for name in (backup.HOST, backup.LEDGER)}

    def snapshot(self):
        return {path.relative_to(self.state).as_posix(): None if path.is_dir() else path.read_bytes()
                for path in self.state.rglob('*')}

    def prepare(self, stage):
        if stage == 'placed':
            self.mechanic.restore(self.image)
        elif stage == 'begun':
            native = restore_journal.append_receipt
            def before_aside(held, session, operation, relative, metadata):
                if operation == 'aside.prepare':
                    raise OSError('fictional stop before any original is set aside')
                return native(held, session, operation, relative, metadata)
            with patch.object(restore_journal, 'append_receipt', before_aside), self.assertRaises(restore_state.RestoreError):
                self.mechanic.restore(self.image)
        else:
            native = private.publish_no_replace
            def after_aside(source, temporary, destination, final):
                result = native(source, temporary, destination, final)
                if temporary == backup.HOST and Path(source.path) == self.state:
                    raise OSError('fictional stop after host set-aside')
                return result
            with patch.object(private, 'publish_no_replace', after_aside), self.assertRaises(restore_state.RestoreError):
                self.mechanic.restore(self.image)
            self.assertFalse((self.state / backup.HOST).exists())
        self.assertIsNotNone(restore_state.read_pending(self.state))

    def finish(self):
        self.assertEqual(self.mechanic.restore(self.image)['stage'], 'placed')
        self.assertEqual(self.mechanic.undo()['stage'], 'undone')
        self.assertEqual(self.records(), self.original)
        self.assertIsNone(restore_state.read_pending(self.state))

    def assert_watch(self, arguments):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['watch_peer.py', '--state-dir', str(self.state)] + arguments), \
                redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
            watch_peer.entrypoint()
        self.assertEqual((stopped.exception.code, out.getvalue(), err.getvalue()),
                         (1, '', (storage.RESTORE_STATUS if arguments[0] == 'status' else I25) + '\n'))

    def commands(self):
        return (['status'], ['init', '--providers', 'codex'], ['policy', '--history', '14'],
                ['rotate', IDENTIFIER], ['revoke', IDENTIFIER], ['receive', IDENTIFIER, 'on'], ['prune'],
                ['enroll', '--label', 'Fictional agent', '--session', IDENTIFIER, '--project', str(self.project)])

    def check_shipped_commands(self, stage):
        self.prepare(stage)
        before = self.snapshot()
        with patch.object(Path, 'home', return_value=self.home), patch.object(sqlite3, 'connect',
                side_effect=AssertionError('record command opened SQLite')):
            for arguments in self.commands():
                with self.subTest(command=arguments[0]):
                    self.assert_watch(arguments)
                    self.assertEqual(self.snapshot(), before)
            for apply in (False, True):
                arguments = ['watch_bridge_recover.py', '--state-dir', str(self.state)]
                if apply: arguments += ['--apply', '--client-id', IDENTIFIER]
                out, err = io.StringIO(), io.StringIO()
                with patch.object(sys, 'argv', arguments), redirect_stdout(out), redirect_stderr(err):
                    result = recover_cli.main()
                self.assertEqual((result, err.getvalue()), (1, ''))
                self.assertEqual(json.loads(out.getvalue()), {'applied': False, 'error': I25})
                self.assertEqual(self.snapshot(), before)
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, 'argv', ['watch_bridge_preflight.py', '--state-dir', str(self.state)]), \
                    redirect_stdout(out), redirect_stderr(err):
                result = preflight.main()
            self.assertEqual((result, out.getvalue(), err.getvalue()), (1, '', storage.RESTORE_STATUS + '\n'))
            self.assertEqual(self.snapshot(), before)
            with patch.object(sys, 'argv', ['install_reply_hook.py', '--provider', 'both', '--remove', '--revoke']), \
                    self.assertRaises(SystemExit) as stopped:
                hook_cli.entrypoint()
            self.assertEqual(str(stopped.exception), I25)
            self.assertEqual(self.snapshot(), before)
        self.finish()

    def test_shipped_commands_refuse_after_host_set_aside(self):
        self.check_shipped_commands('gap')

    def test_shipped_commands_refuse_after_placement(self):
        self.check_shipped_commands('placed')

    def test_each_direct_opener_refuses_before_any_database_creation_or_read(self):
        self.prepare('gap')
        before = self.snapshot()
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('opener reached SQLite')):
            with self.assertRaises(storage.StorageError) as stopped:
                peer_bridge.open_database(str(self.state))
            self.assertEqual(stopped.exception.kind, 'restore')
            with self.assertRaises(peer_recovery.RecoveryError) as stopped:
                peer_recovery.recover(str(self.state))
            self.assertEqual(str(stopped.exception), I25)
            with self.assertRaises(storage.StorageError) as stopped:
                preflight.inspect(str(self.state))
            self.assertEqual(stopped.exception.kind, 'restore')
        self.assertEqual(self.snapshot(), before)
        self.finish()

    @unittest.skipUnless(peer_recovery.recovery_available(), 'Offline bridge apply is unavailable on this platform')
    def test_apply_rechecks_after_its_lifetime_lock(self):
        self.prepare('gap')
        before = self.snapshot()
        native, calls = storage.restore_gate, []
        def later(path):
            calls.append(path)
            if len(calls) > 1: return native(path)
        with patch.object(storage, 'restore_gate', later), patch.object(sqlite3, 'connect',
                side_effect=AssertionError('apply opened records before its locked gate')):
            with self.assertRaises(peer_recovery.RecoveryError) as stopped:
                peer_recovery.recover(str(self.state), selected=[IDENTIFIER], apply=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(str(stopped.exception), I25)
        self.assertEqual(self.snapshot(), before)
        self.finish()

    def test_native_owner_reads_refuse_at_both_pending_stages(self):
        for stage in ('gap', 'placed'):
            with self.subTest(stage=stage):
                self.prepare(stage)
                before = self.snapshot()
                with patch.object(sqlite3, 'connect', side_effect=AssertionError('native owner reader opened SQLite')):
                    with self.assertRaises(native_namespace.NamespaceError):
                        with native_namespace._qualified(), native_namespace._reader(self.state / backup.HOST):
                            self.fail('Pending owner reader was accepted')
                    if stage == 'placed':
                        with self.assertRaises(native_namespace.NamespaceError):
                            native_namespace.NativeNamespaceFence(self.state).detected()
                self.assertEqual(self.snapshot(), before)
                self.finish()

    @unittest.skipIf(os.name == 'nt', 'Retained native deletion uses its existing POSIX launcher')
    def test_retained_ledger_reader_checks_pending_after_its_writer_lock(self):
        for stage in ('begun', 'gap', 'placed'):
            with self.subTest(stage=stage):
                identities = native_deletion._path_ids(self.state)
                self.prepare(stage)
                before = self.snapshot()
                if stage != 'gap':
                    identities = native_deletion._path_ids(self.state)
                binding = SimpleNamespace(identities=identities, marker=None)
                checked = []
                native = storage.restore_gate
                def gate(path):
                    fd = private.open_private_rw(str(self.state / 'attachments/writer.lock'))
                    try:
                        self.assertFalse(private.try_lock(fd))
                    finally:
                        private.close_lock(fd)
                    checked.append(path)
                    return native(path)
                with patch.object(storage, 'restore_gate', gate), patch.object(sqlite3, 'connect',
                        side_effect=AssertionError('retained ledger reader opened SQLite')):
                    with self.assertRaises(storage.StorageError) as stopped:
                        native_deletion._retained_layout(self.state, binding)
                self.assertEqual(stopped.exception.kind, 'restore')
                self.assertEqual(checked, [str(self.state)])
                self.assertEqual(self.snapshot(), before)
                self.finish()

    def test_unrelated_managed_registry_reads_keep_their_prior_scope(self):
        managed = self.state / 'managed-claude'
        private.make_private_folder(str(managed))
        registries = (self.state / 'registry.sqlite3', managed / 'registry.sqlite3')
        for registry in registries:
            os.close(private.create_private_file(str(registry)))
            with closing(sqlite3.connect(registry)) as db, db:
                db.execute('CREATE TABLE fictional(value TEXT)')
                db.execute("INSERT INTO fictional VALUES ('unrelated registry')")
        self.prepare('placed')
        for registry in registries:
            with native_namespace._qualified(), native_namespace._reader(registry) as db:
                self.assertEqual(db.execute('SELECT value FROM fictional').fetchone(), ('unrelated registry',))
        self.finish()

    def test_changing_connector_commands_use_I25_not_the_read_only_row(self):
        self.assertEqual(I25, 'A restore is not finished, so nothing was changed. Run that restore again to finish it, or undo it.')
        self.assertNotEqual(I25, storage.RESTORE_STATUS)
        self.prepare('placed')
        before = self.snapshot()
        with patch.object(Path, 'home', return_value=self.home), patch.object(sqlite3, 'connect',
                side_effect=AssertionError('changing command opened records')):
            for arguments in (['policy', '--allow-project', 'status'], ['rotate', IDENTIFIER], ['revoke', IDENTIFIER]):
                with self.subTest(command=arguments[0]):
                    self.assert_watch(arguments)
                    self.assertEqual(self.snapshot(), before)
        self.finish()


if __name__ == '__main__':
    unittest.main()
