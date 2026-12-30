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
                 'bridge_trigger_definitions', 'drop_shared_request_namespace_guards', 'probe_split'}
    if path != 'duplum/src/duplum/move_import.py':
        forbidden |= {'MoveHostOperations', 'MoveBridgeOperations', 'import_snapshot',
                      'plan_import', 'apply_import', 'verify_import'}
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    wrapper = ast.parse('def check_split_schema(db, schema="main", *, host_schema=None):\n'
        '    from duplum.production_schema import check_split_schema as check\n'
        '    return check(db, schema, host_schema=host_schema)\n').body[0]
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
        else:
            continue
        if not any(name.rsplit('.', 1)[-1] in forbidden for name in names):
            continue
        owner = parents.get(node)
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
