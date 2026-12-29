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


class DormantPreparationTests(unittest.TestCase):
    def test_no_product_caller_or_test_fixture_import(self):
        forbidden = {'prepare_production', 'discard_stale_preparation', 'split_fixture'}
        found = []
        for folder in ('src', 'scripts', 'duplum/src'):
            for path in (ROOT / folder).rglob('*.py'):
                tree = ast.parse(path.read_text(encoding='utf-8'))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        names = [node.module or ''] + [a.name for a in node.names]
                    elif isinstance(node, ast.Import):
                        names = [a.name for a in node.names]
                    elif isinstance(node, ast.Call):
                        names = [node.func.attr] if isinstance(node.func, ast.Attribute) else (
                            [node.func.id] if isinstance(node.func, ast.Name) else [])
                    else:
                        continue
                    if any(name.rsplit('.', 1)[-1] in forbidden for name in names):
                        found.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [])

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
