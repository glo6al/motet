"""The portable backup facts match the host's native namespace facts."""
from contextlib import ExitStack, closing, contextmanager
import ast
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'duplum/src')]
import attachments_native_namespace as host
import claude_managed
import officer_messaging
from duplum import backup, backup_files as files, backup_layout as layout
from duplum import backup_namespace as capture, private_storage as private, storage

Fixture = runpy.run_path(str(ROOT / 'duplum/tests/test_backup_cohort.py'))['CohortTests']


class NamespaceTests(unittest.TestCase):
    setUp = Fixture.setUp
    mkdir = Fixture.mkdir
    write = Fixture.write
    database = Fixture.database

    def test_manifest_identities_match_host_on_the_same_held_descriptors(self):
        sessions = self.root.parent / 'fictional-sessions'
        self.mkdir(sessions)
        fence = host.NativeNamespaceFence(str(self.root))
        with closing(officer_messaging.MessagingStore(str(self.root), str(sessions))) as store:
            fence.initialize_owner(store.db, store.lock)
        manager = claude_managed.ManagedClaude(str(self.root), enabled=True, home=str(self.root.parent))
        try:
            with manager._registry(create=True) as db:
                self.assertIsNotNone(db)
        finally:
            manager.close()
        identities = {'files': {}, 'directories': {}, 'locks': {}}
        original_copy, original_directory, original_cohort = files.copy, files.open_directory, storage.check_pair_offline
        def compare(fd):
            observed = host.descriptor_identity(fd)
            self.assertEqual(list(private.file_identity(fd)[:2]), observed)
            return observed
        def copy_file(fd, folder, name):
            parts = Path(folder.path).parts
            index = next(i for i, part in enumerate(parts) if part.endswith('.partial'))
            relative = '/'.join(parts[index + 1:] + (name,))
            identities['files'][relative] = compare(fd)
            return original_copy(fd, folder, name)
        @contextmanager
        def directory(reference):
            with original_directory(reference) as held:
                if private.WIN:
                    fd = private._win_fd(private._win_duplicate(held._handles[-1]), os.O_RDONLY)
                else:
                    fd = os.dup(held._fd)
                try:
                    relative = Path(held.path).relative_to(self.root).as_posix()
                    identities['directories']['' if relative == '.' else relative] = compare(fd)
                    self.assertEqual(list(held.identity()[:2]), compare(fd))
                finally:
                    os.close(fd)
                yield held
        @contextmanager
        def cohort(*args, **kwargs):
            with original_cohort(*args, **kwargs) as source:
                identities['locks'] = {name: compare(fd) for name, fd in source['locks'].items()}
                yield source
        with patch.object(files, 'copy', copy_file), patch.object(files, 'open_directory', directory), patch.object(storage, 'check_pair_offline', cohort):
            path = backup.make_backup(self.root)
        manifest = backup.verify_backup(path)
        self.assertEqual({name: value['identity'] for name, value in manifest['files'].items()}, identities['files'])
        self.assertEqual(manifest['directories'], identities['directories'])
        self.assertEqual(manifest['locks'], identities['locks'])
        self.assertIn(layout.MANAGED_LOCK, manifest['locks'])
        self.assertIn(layout.AUTHORITY, manifest['files'])

    def test_measurements_keep_held_authority_when_identical_names_are_replaced(self):
        payload, lock_path, managed = self.root / 'payload', self.root / layout.MANAGED_LOCK, self.root / layout.MANAGED
        self.write(payload, b'fictional identical bytes')
        self.write(lock_path, b'')
        self.mkdir(managed)
        with ExitStack() as stack:
            root = stack.enter_context(private.open_folder(str(self.root), private=True, listing=True, writable=True))
            folder = stack.enter_context(root.folder(layout.MANAGED, private=True, listing=True))
            fd = root.open('payload', private=True, single_link=True)
            stack.callback(os.close, fd)
            lock = private.open_private_rw(str(lock_path))
            stack.callback(private.close_lock, lock)
            self.assertTrue(private.try_lock(lock))
            if private.WIN:
                folder_fd = private._win_fd(private._win_duplicate(folder._handles[-1]), os.O_RDONLY)
            else:
                folder_fd = os.dup(folder._fd)
            stack.callback(os.close, folder_fd)
            expected = [host.descriptor_identity(value) for value in (fd, lock, folder_fd)]
            try:
                for path in (payload, lock_path, managed):
                    path.rename(path.with_name('kept-' + path.name))
                self.write(payload, b'fictional identical bytes')
                self.write(lock_path, b'')
                self.mkdir(managed)
            except OSError:
                if private.WIN:
                    self.skipTest('Windows denies replacement while the original handles are held; same-held parity is tested separately.')
                raise
            fresh = [list(private.path_identity(str(path))) for path in (payload, lock_path, managed)]
            self.assertTrue(all(old != new for old, new in zip(expected, fresh)))
            source = dict(folder=root, databases=set(), locks={layout.MANAGED_LOCK: lock}, directories={layout.MANAGED: folder})
            identities, metadata, formats = backup._source_metadata(source, {'payload': fd})
            self.assertEqual(list(identities['payload'][:2]), expected[0])
            self.assertEqual(metadata['payload']['identity'], expected[0])
            self.assertEqual(formats, {})
            self.assertEqual(backup._lock_identities(source), {layout.MANAGED_LOCK: expected[1]})
            self.assertEqual(backup._directory_identities(source), {layout.MANAGED: expected[2]})

    def test_authority_chain_parser_matches_host_canonical_validator(self):
        owner, nonce = 'a' * 64, 'b' * 64
        first = dict(v=1, state='never_created', owner=owner)
        second = dict(state='creating', nonce=nonce)
        third = dict(state='initialized', nonce=nonce, files={name: [1, 2] for name in
                     (host.MANAGED, host.REGISTRY, host.REGISTRY_LOCK, host.REGISTRY_EXPECTED, host.MANAGED_EXPECTED)})
        variants = [[first], [first, second], [first, second, third], [],
                    [dict(first, v=True)], [first, dict(second, nonce='wrong')],
                    [first, second, dict(third, nonce='c' * 64)], [first, second, dict(third, files={})]]
        for index, values in enumerate(variants):
            raw = b''.join(host._line(value) for value in values)
            path = self.root / ('authority-' + str(index))
            self.write(path, raw)
            with host._open(path) as (fd, _):
                try:
                    parsed = host._records(fd)
                    host.NativeNamespaceFence._authority_values(parsed, owner)
                    expected = parsed[-1]['state']
                except (host.NamespaceError, ValueError, KeyError, TypeError):
                    expected = None
                os.lseek(fd, 0, os.SEEK_SET)
                if expected is None:
                    with self.assertRaises(capture.CaptureError):
                        capture.authority_state(fd)
                else:
                    self.assertEqual(capture.authority_state(fd), expected)

    def test_table_decisions_and_detected_signal_are_distinct(self):
        base = dict(anchor=False, authority=False, lock=False, managed=False,
                    expected=False, installed=False, state=None, complete=False)
        rows = [(dict(), 'absent', False), (dict(managed=True), 'legacy', False),
                (dict(anchor=True, authority=True, lock=True, state='never_created'), 'never_created', True),
                (dict(anchor=True, authority=True, lock=True, state='creating', managed=True), 'creating', True),
                (dict(anchor=True, authority=True, lock=True, state='initialized', managed=True, expected=True, complete=True), 'initialized', True),
                (dict(anchor=True), None, True),
                (dict(anchor=True, authority=True, state='never_created'), None, True),
                (dict(anchor=True, authority=True, lock=True, state='initialized'), None, True),
                (dict(anchor=True, authority=True, lock=True, state='never_created', managed=True), None, True),
                (dict(installed=True), None, True),
                (dict(anchor=True, authority=True, lock=True, state='invalid'), None, True)]
        for index, (changes, expected, detected) in enumerate(rows, 1):
            with self.subTest(row=index):
                facts = dict(base, **changes)
                folder = self.root / ('row-' + str(index))
                self.mkdir(folder)
                for present, name in ((facts['anchor'], host.ANCHOR), (facts['authority'], host.AUTHORITY)):
                    if present:
                        self.write(folder / name, b'fictional witness')
                db_path = folder / host.OWNER_DB
                self.database(db_path)
                with closing(sqlite3.connect(db_path)) as db:
                    if facts['installed']:
                        db.execute('CREATE TABLE ' + host.OWNER_IDENTITY + '(fictional TEXT)')
                        db.commit()
                    self.assertEqual(host.NativeNamespaceFence(str(folder)).detected(owner_db=db), detected)
                    self.assertIsNone(host.OwnerAttachmentGuard.probe(db))
                if expected is None:
                    with self.assertRaises(capture.CaptureError) as caught:
                        capture.classify(**facts)
                    self.assertEqual(caught.exception.kind, 'attachments_incomplete')
                else:
                    self.assertEqual(capture.classify(**facts), expected)

    def test_guard_alone_is_installed_even_when_detected_is_false(self):
        sessions = self.root.parent / 'guard-sessions'
        self.mkdir(sessions)
        fence = host.NativeNamespaceFence(str(self.root))
        with closing(officer_messaging.MessagingStore(str(self.root), str(sessions))) as store:
            fence.initialize_owner(store.db, store.lock)
            store.db.execute('DROP TABLE ' + host.OWNER_IDENTITY)
            store.db.commit()
            (self.root / host.ANCHOR).unlink()
            (self.root / host.AUTHORITY).unlink()
            self.assertFalse(fence.detected(owner_db=store.db))
            self.assertIsNotNone(host.OwnerAttachmentGuard.probe(store.db))
            with self.assertRaises(capture.CaptureError) as caught:
                capture.classify(anchor=False, authority=False, lock=True, managed=False,
                                 expected=False, installed=True, state=None, complete=False)
            self.assertEqual(caught.exception.kind, 'attachments_incomplete')

    def test_managed_bound_tracks_host_run_limit_and_fixed_file_names(self):
        runner = (ROOT / 'src/claude_managed_runner.py').read_text()
        managed = (ROOT / 'src/claude_managed.py').read_text()
        trees = [ast.parse(managed), ast.parse(runner)]
        symbols = {target.id: node.value.value for tree in trees for node in ast.walk(tree)
                   if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                   for target in node.targets if isinstance(target, ast.Name)}
        def string(node):
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.Name):
                return symbols.get(node.id)
            if isinstance(node, ast.Attribute):
                return symbols.get(node.attr)
        actual = set()
        for tree in trees:
            for function in ast.walk(tree):
                if not isinstance(function, ast.FunctionDef):
                    continue
                for call in ast.walk(function):
                    if not isinstance(call, ast.Call):
                        continue
                    if function.name in ('launch_once', '_not_started') and isinstance(call.func, ast.Name) and call.func.id == '_write_private':
                        self.assertIsInstance(call.args[0], ast.BinOp)
                        actual.add(string(call.args[0].right))
                    if function.name == '_db_open' and isinstance(call.func, ast.Name) and call.func.id == '_file':
                        actual.add(string(call.args[1]))
                    if function.name == '_record_endpoint' and isinstance(call.func, ast.Attribute) and call.func.attr == 'create':
                        actual.add(string(call.args[0]))
        self.assertIn('PRAGMA journal_mode=DELETE', runner)
        self.assertIn("'-journal'", runner)
        actual.add('ledger.sqlite3-journal')
        self.assertEqual(layout.RUN_FILES, actual)
        self.assertEqual(layout.MAX_MANAGED_INVENTORY, claude_managed.MAX_RUNS * (1 + len(actual)) + 4)
        self.assertEqual(layout.MAX_MANAGED_INVENTORY, 32772)


del Fixture

if __name__ == '__main__':
    unittest.main()
