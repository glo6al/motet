"""The restore foundation is unreachable from ordinary product paths."""
import ast
import builtins
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'duplum/src'))
from duplum import private_storage, storage


def writer_references(source):
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ''] + [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.Call):
            names = [node.func.attr] if isinstance(node.func, ast.Attribute) else (
                [node.func.id] if isinstance(node.func, ast.Name) else [])
        else:
            continue
        found.extend(name for name in names if name.rsplit('.', 1)[-1] in
                     ('restore_journal', 'restore_locks', 'hold_restore_locks'))
    return found


class RestoreDormancyTests(unittest.TestCase):
    def test_no_product_caller_or_import(self):
        found = []
        for folder in ('src', 'scripts', 'duplum/src'):
            for path in (ROOT / folder).rglob('*.py'):
                if writer_references(path.read_text(encoding='utf-8')):
                    found.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [])
        for source in ('from duplum import restore_journal',
                       'from duplum import restore_locks',
                       'from duplum.restore_locks import hold_restore_locks',
                       'def start():\n    storage.hold_restore_locks(folder)'):
            self.assertTrue(writer_references(source))

    def test_pending_reader_opens_no_records_and_imports_no_writer(self):
        native = builtins.__import__
        def guarded(name, globals=None, locals=None, fromlist=(), level=0):
            if (name.rsplit('.', 1)[-1] in ('restore_journal', 'restore_locks') or
                    {'restore_journal', 'restore_locks'} & set(fromlist or ())):
                raise AssertionError('Pending reader imported a writer')
            return native(name, globals, locals, fromlist, level)
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary).resolve() / 'fictional-state'
            private_storage.make_private_folder(str(state))
            record = state / storage.HOST_DATABASE
            record.write_bytes(b'fictional damaged records')
            native_open = private_storage.NoLinkFolder.open
            def journal_only(folder, name, *args, **kwargs):
                if name != 'restore.json':
                    raise AssertionError('Reader opened a record file')
                return native_open(folder, name, *args, **kwargs)
            with patch.object(builtins, '__import__', guarded), patch.object(
                    sqlite3, 'connect', side_effect=AssertionError('Reader opened records')), patch.object(
                    private_storage.NoLinkFolder, 'open', journal_only):
                self.assertIsNone(storage.restore_pending(str(state)))
            self.assertEqual(record.read_bytes(), b'fictional damaged records')
            self.assertEqual(list(state.iterdir()), [record])


if __name__ == '__main__':
    unittest.main()
