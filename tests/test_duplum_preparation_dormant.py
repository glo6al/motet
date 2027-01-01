"""Prepared partner files cannot affect ordinary host startup."""
import ast
from contextlib import ExitStack
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging
from duplum import private_storage, storage


class Worker:
    def start(self): pass
    def join(self, *args): pass
    def is_alive(self): return False


def preparation_references(source, path):
    forbidden = {'prepare_production', 'discard_stale_preparation', 'split_fixture',
                 'check_split_schema', 'production_schema', 'move_import', 'split_guards',
                 'bridge_trigger_definitions', 'drop_shared_request_namespace_guards', 'probe_split',
                 'move_storage', 'move_journals', 'move_coordinator', 'hold_move_locks', 'recover_move_records',
                 'prepare_move', 'open_move_writer', '_prepare_locked'}
    if path != 'duplum/src/duplum/move_import.py':
        forbidden |= {'MoveHostOperations', 'MoveBridgeOperations', 'import_snapshot',
                      'plan_import', 'apply_import', 'verify_import'}
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    wrapper = ast.parse('def check_split_schema(db, schema="main", *, host_schema=None, host_rows=None):\n'
        '    from duplum.production_schema import check_split_schema as check\n'
        '    return check(db, schema, host_schema=host_schema, host_rows=host_rows)\n').body[0]
    found = []
    for node in ast.walk(tree):
        if path != 'src/attachments_owner_guards.py' and (
                isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == 'SPLIT_HOST_KEYS'
                or isinstance(node, ast.Attribute) and node.attr == 'SPLIT_HOST_KEYS'
                or isinstance(node, ast.keyword) and node.arg == 'keys_by_table'):
            found.append(path)
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ''] + [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.Call):
            names = [node.func.attr] if isinstance(node.func, ast.Attribute) else (
                [node.func.id] if isinstance(node.func, ast.Name) else [])
            if (names and names[0] in ('__import__', 'import_module') and node.args
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                names = [node.args[0].value]
        else:
            continue
        if not any(name.rsplit('.', 1)[-1] in forbidden for name in names):
            continue
        owner = parents.get(node)
        while owner is not None and not isinstance(owner, ast.FunctionDef):
            owner = parents.get(owner)
        if path == 'src/officer_move_start.py':
            # The start's test argument is the only route to these references until build 9.
            if isinstance(node, ast.ImportFrom) and owner is None and not any(alias.asname for alias in node.names):
                if names in (['attachments_owner_guards', 'OwnerAttachmentGuard', 'OwnerGuardError',
                              'drop_shared_request_namespace_guards'],
                             ['duplum', 'move_coordinator', 'move_storage', 'private_storage', 'storage']):
                    continue
            if isinstance(node, ast.Call) and owner is not None:
                calls = {
                    '_check_host_guards': 'OwnerAttachmentGuard.probe_split(db)',
                    '_recover_after_error': (
                        'move_storage.recover_move_records(state_dir, host_lock_fd=host_lock_fd, reader=reader)'),
                }
                expected = calls.get(owner.name)
                if expected and ast.dump(node) == ast.dump(ast.parse(expected, mode='eval').body):
                    continue
        if path == 'duplum/src/duplum/move_coordinator.py':
            if (isinstance(node, ast.ImportFrom) and node.module == 'duplum'
                    and names == ['duplum', 'move_digest', 'move_import', 'move_journals', 'move_preflight',
                                  'move_stop', 'move_storage', 'private_storage', 'split_guards', 'storage']):
                continue
            if isinstance(node, ast.Call) and owner is not None and (owner.name, names[0]) in {
                    ('_build_partner', 'check_split_schema'), ('_build_partner', 'bridge_trigger_definitions'),
                    ('_plan', 'plan_import'), ('_finish_partner', 'check_split_schema'),
                    ('_move_records', 'hold_move_locks'), ('_move_records', 'prepare_move'),
                    ('_move_records', 'recover_move_records'), ('_recheck_switch', 'recover_move_records')}:
                continue
        if path == 'duplum/src/duplum/move_storage.py':
            if isinstance(node, ast.ImportFrom):
                if names in (['duplum', 'move_journals', 'move_stop', 'private_storage', 'storage'],
                             ['duplum.move_records', 'MoveBridgeOperations']):
                    continue
            if isinstance(node, ast.Call) and owner is not None and (owner.name, names[0]) in {
                    ('recover_move_records', 'hold_move_locks'), ('prepare_move', '_prepare_locked'),
                    ('_recover_locked', 'check_split_schema'),
                    ('open_move_writer', 'MoveBridgeOperations')}:
                continue
        if (path == 'duplum/src/duplum/storage.py' and isinstance(node, ast.Call)
                and owner is not None and owner.name == 'prepare_production' and names == ['_prepare_locked']):
            continue
        if (path == 'duplum/src/duplum/storage.py' and isinstance(node, ast.ImportFrom)
                and isinstance(owner, ast.FunctionDef) and owner.name == '_status_partner'
                and names == ['duplum', 'move_journals', 'move_storage']):
            continue
        if path == 'duplum/src/duplum/production_schema.py':
            if (isinstance(node, ast.ImportFrom) and node.module == 'duplum'
                    and names == ['duplum', 'namespace', 'split_guards']):
                continue
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == 'split_guards'
                    and node.func.attr == 'bridge_trigger_definitions'):
                continue
        if path == 'duplum/src/duplum/storage.py' and isinstance(node, ast.ImportFrom) and isinstance(owner, ast.FunctionDef):
            body = owner.body[1:] if (owner.body and isinstance(owner.body[0], ast.Expr)
                and isinstance(owner.body[0].value, ast.Constant) and isinstance(owner.body[0].value.value, str)) else owner.body
            if (owner in tree.body and owner.name == wrapper.name and not owner.decorator_list and owner.returns is None
                    and ast.dump(owner.args) == ast.dump(wrapper.args)
                    and [ast.dump(statement) for statement in body] == [ast.dump(statement) for statement in wrapper.body]):
                continue
        found.append(path)
    return found


class DormantPreparationTests(unittest.TestCase):
    def test_empty_host_before_recovery_still_opens_in_todays_host(self):
        from duplum.move_storage import recover_move_records

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state, sessions = root / 'state', root / 'sessions'
            for path in (state, sessions):
                private_storage.make_private_folder(str(path))
            for name in (storage.HOST_LOCK, storage.HOST_DATABASE):
                os.close(private_storage.create_private_file(str(state / name)))
            host = state / storage.HOST_DATABASE
            self.assertEqual(recover_move_records(str(state)).action, 'prepare')
            self.assertEqual(host.read_bytes(), b'')
            self.assertFalse((state / 'duplum').exists())
            store = messaging.MessagingStore(str(state), str(sessions))
            try:
                self.assertGreater(host.stat().st_size, 0)
            finally:
                store.close()

    def test_move_recovery_still_refuses_a_nonempty_short_host_file(self):
        from duplum.move_storage import recover_move_records

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary).resolve()
            os.close(private_storage.create_private_file(str(state / storage.HOST_LOCK)))
            with os.fdopen(private_storage.create_private_file(str(state / storage.HOST_DATABASE)), 'wb') as file:
                file.write(b'fictional truncated records')
            with self.assertRaises(storage.StorageError) as refused:
                recover_move_records(str(state))
            self.assertEqual(refused.exception.kind, 'host_header')

    def test_no_product_caller_or_test_fixture_import(self):
        found = []
        for folder in ('src', 'scripts', 'duplum/src'):
            for path in (ROOT / folder).rglob('*.py'):
                found.extend(preparation_references(path.read_text(encoding='utf-8'), path.relative_to(ROOT).as_posix()))
        self.assertEqual(found, [])

    def test_only_the_exact_lazy_owning_wrapper_is_allowed(self):
        source = (ROOT / 'duplum/src/duplum/storage.py').read_text(encoding='utf-8')
        path = 'duplum/src/duplum/storage.py'
        self.assertEqual(preparation_references(source, path), [])
        self.assertTrue(preparation_references(source, 'duplum/src/duplum/fictional.py'))
        for extra in ('\nfrom duplum import production_schema\n',
                      '\ndef other(db):\n    return check_split_schema(db)\n',
                      '\ndef other(db):\n    from duplum.production_schema import check_split_schema as check\n    return check(db)\n',
                      '\ndef other():\n    def check_split_schema(db, schema="main", *, host_schema=None):\n        from duplum.production_schema import check_split_schema as check\n        return check(db, schema, host_schema=host_schema)\n    return check_split_schema\n'):
            with self.subTest(extra=extra):
                self.assertTrue(preparation_references(source + extra, path))

    def test_split_guard_installation_and_probe_are_dormant(self):
        for source in ('from duplum import split_guards', 'guards.bridge_trigger_definitions(db)',
                       'guards.drop_shared_request_namespace_guards(db)', 'OwnerAttachmentGuard.probe_split(db)',
                       'OwnerAttachmentGuard._probe(db, lock, SPLIT_HOST_KEYS)',
                       'OwnerAttachmentGuard._probe(db, lock, guards.SPLIT_HOST_KEYS)',
                       'OwnerAttachmentGuard(db, lock, keys_by_table=other)'):
            for path in ('src/officer_messaging.py', 'duplum/src/duplum/__main__.py', 'duplum/src/duplum/worker.py'):
                with self.subTest(source=source, path=path):
                    self.assertEqual(preparation_references(source, path), [path])

    def test_move_recovery_cannot_be_wired_into_startup_worker_or_command(self):
        for path, source in (
            ('src/officer_messaging.py', 'from duplum import move_storage'),
            ('duplum/src/duplum/worker.py', 'move.recover_move_records(folder)'),
            ('duplum/src/duplum/__main__.py', 'move.open_move_writer(scope, backup)'),
            ('duplum/src/duplum/storage.py', 'move._prepare_locked(folder)'),
            ('duplum/src/duplum/__main__.py', 'importlib.import_module("duplum.move_storage")'),
        ):
            with self.subTest(path=path):
                self.assertEqual(preparation_references(source, path), [path])

    def test_real_start_never_touches_partner_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state, sessions = root / 'state', root / 'sessions'
            sessions.mkdir(mode=0o700)
            partner = str(state / 'duplum')
            touches = []
            def guarded(original):
                def call(path, *args, **kwargs):
                    if isinstance(path, (str, bytes, os.PathLike)):
                        name = os.fsdecode(path)
                        if name == 'duplum' or name == partner or name.startswith(partner + os.sep):
                            touches.append(name)
                            raise AssertionError('Ordinary startup touched prepared storage')
                    return original(path, *args, **kwargs)
                return call
            with ExitStack() as stack:
                stack.enter_context(patch.dict(sys.modules, {'duplum.move_storage': None, 'duplum.move_journals': None}))
                for name in ('open', 'stat', 'lstat', 'listdir', 'scandir', 'mkdir'):
                    stack.enter_context(patch.object(os, name, guarded(getattr(os, name))))
                stack.enter_context(patch.object(sqlite3, 'connect', guarded(sqlite3.connect)))
                stack.enter_context(patch.object(private_storage, 'open_folder', guarded(private_storage.open_folder)))
                native_folder = private_storage.NoLinkFolder.folder
                def child_folder(folder, name, *args, **kwargs):
                    if name == 'duplum':
                        touches.append(name)
                        raise AssertionError('Ordinary startup opened prepared storage through its folder handle')
                    return native_folder(folder, name, *args, **kwargs)
                stack.enter_context(patch.object(private_storage.NoLinkFolder, 'folder', child_folder))
                store = messaging.MessagingStore(str(state), str(sessions))
                try:
                    with patch.object(store, 'probe', return_value=(True, '')), \
                            patch.object(messaging.threading, 'Thread', return_value=Worker()):
                        store.start()
                    self.assertTrue(store.available)
                finally:
                    store.close()
            self.assertEqual(touches, [])
            self.assertFalse(Path(partner).exists())
            before = storage.status(str(state))
            with private_storage.open_folder(str(state), private=True, writable=True) as folder:
                folder.mkdir('duplum')
            for name in (storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN):
                with os.fdopen(private_storage.create_private_file(str(Path(partner) / name)), 'wb') as f:
                    f.write(b'fictional stale temporary contents')
            def refuse_temporary(original):
                def call(path, *args, **kwargs):
                    if isinstance(path, (str, bytes, os.PathLike)) and any(
                            name in os.fsdecode(path) for name in
                            (storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN)):
                        raise AssertionError('Unmarked status or recovery opened preparation')
                    return original(path, *args, **kwargs)
                return call
            with patch.object(os, 'open', refuse_temporary(os.open)), \
                    patch.object(sqlite3, 'connect', refuse_temporary(sqlite3.connect)):
                self.assertEqual(storage.status(str(state)), before)
                self.assertEqual(storage.recover(str(state)), before)
            for name in (storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN):
                self.assertEqual((Path(partner) / name).read_bytes(), b'fictional stale temporary contents')


if __name__ == '__main__':
    unittest.main()
