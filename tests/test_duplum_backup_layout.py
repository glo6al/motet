"""Backup paths match real attachment storage; ordinary startup remains dormant."""
import ast
import builtins
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging
from attachments_files import PrivateFiles
from duplum import backup_layout as layout, private_storage


class Worker:
    def start(self): pass
    def join(self, *args): pass
    def is_alive(self): return False


class BackupLayoutTests(unittest.TestCase):
    def test_paths_equal_the_real_host_attachment_store(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary).resolve() / 'fictional-state'
            private_storage.make_private_folder(str(state))
            files = PrivateFiles(str(state))
            try:
                database = files.database()
                self.assertEqual(Path(database).relative_to(state).as_posix(), layout.ATTACHMENT_DATABASE)
                self.assertEqual(Path(files._objects.path).relative_to(state).as_posix(), layout.ATTACHMENT_OBJECTS)
                self.assertEqual(private_storage.file_identity(files.lock_fd)[:2],
                                 private_storage.path_identity(str(state / layout.ATTACHMENT_LOCK)))
                self.assertEqual((layout.ATTACHMENT_DATABASE, layout.ATTACHMENT_LOCK, layout.ATTACHMENT_OBJECTS),
                                 ('attachments/ledger.sqlite3', 'attachments/writer.lock', 'attachments/objects'))
            finally:
                files.close()

    def test_no_host_import_or_call_and_real_start_loads_no_backup(self):
        dormant = {'backup', 'backup_files', 'backup_manifest', 'backup_namespace', 'storage_backup'}
        forbidden = dormant | {'make_backup'}
        found = []
        for folder in ('src', 'scripts'):
            for path in (ROOT / folder).rglob('*.py'):
                for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                    if isinstance(node, ast.ImportFrom):
                        names = [node.module or ''] + [alias.name for alias in node.names]
                    elif isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.Call):
                        names = [node.func.attr] if isinstance(node.func, ast.Attribute) else (
                            [node.func.id] if isinstance(node.func, ast.Name) else [])
                    else:
                        continue
                    if any(name.rsplit('.', 1)[-1] in forbidden for name in names):
                        found.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [])
        native_import = builtins.__import__
        def checked_import(name, globals=None, locals=None, fromlist=(), level=0):
            if (name.startswith('duplum.') and name.split('.')[1] in dormant or
                    name == 'duplum' and dormant.intersection(fromlist or ())):
                raise AssertionError('Ordinary startup imported an offline backup helper')
            return native_import(name, globals, locals, fromlist, level)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            sessions = root / 'fictional-sessions'
            sessions.mkdir(mode=0o700)
            state = root / 'fictional-state'
            with patch.object(builtins, '__import__', checked_import):
                store = messaging.MessagingStore(str(state), str(sessions))
                try:
                    with patch.object(store, 'probe', return_value=(True, '')), \
                            patch.object(messaging.threading, 'Thread', return_value=Worker()):
                        store.start()
                    self.assertTrue(store.available)
                finally:
                    store.close()
            self.assertFalse((state / 'backups').exists())


if __name__ == '__main__':
    unittest.main()
