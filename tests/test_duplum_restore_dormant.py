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


def writer_references(source, path=None):
    """Inspect static imports and literal/concatenated dynamic names, not general dataflow."""
    found = []
    tree=ast.parse(source)
    parents={child:node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    wrapper=ast.parse('def _require_restore_scope(held):\n from duplum.restore_locks import _require_held\n _require_held(held)\n').body[0]
    imports = {'__import__'}
    modules = {'importlib'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == 'importlib')
        elif isinstance(node, ast.ImportFrom) and node.module == 'importlib':
            imports.update(alias.asname or alias.name for alias in node.names if alias.name == 'import_module')

    def literal_string(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = literal_string(node.left), literal_string(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ''] + [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.Call):
            names = [node.func.attr] if isinstance(node.func, ast.Attribute) else (
                [node.func.id] if isinstance(node.func, ast.Name) else [])
            dynamic = (isinstance(node.func, ast.Name) and node.func.id in imports or
                isinstance(node.func, ast.Attribute) and node.func.attr == 'import_module'
                and isinstance(node.func.value, ast.Name) and node.func.value.id in modules)
            if dynamic and node.args:
                imported = literal_string(node.args[0])
                if imported is not None:
                    names.append(imported)
        else:
            continue
        forbidden=('restore_journal','restore_locks','hold_restore_locks','restore_engine')
        matches=[name for name in names if name.rsplit('.',1)[-1] in forbidden]
        if path=='duplum/src/duplum/restore_engine.py':
            matches=[name for name in matches if name.rsplit('.',1)[-1]=='restore_engine']
        owner=parents.get(node)
        if (path=='duplum/src/duplum/storage.py' and isinstance(node,ast.ImportFrom)
                and owner in tree.body and ast.dump(owner)==ast.dump(wrapper)):
            matches=[]
        found.extend(matches)
    return found


class RestoreDormancyTests(unittest.TestCase):
    def test_dynamic_literal_and_concatenated_imports_are_writer_references(self):
        for source in (
                "import importlib\nimportlib.import_module('duplum.restore_engine')",
                "import importlib\nimportlib.import_module('duplum.restore_' + 'engine')",
                "import importlib as loader\nloader.import_module('duplum.restore_locks')",
                "from importlib import import_module as load\nload('duplum.restore_journal')",
                "__import__('duplum.restore_engine')"):
            with self.subTest(source=source):
                self.assertTrue(writer_references(source))
        self.assertEqual(writer_references("import importlib\nimportlib.import_module('duplum.storage')"), [])

    def test_no_product_caller_or_import(self):
        found = []
        for folder in ('src', 'scripts', 'duplum/src'):
            for path in (ROOT / folder).rglob('*.py'):
                if writer_references(path.read_text(encoding='utf-8'),path.relative_to(ROOT).as_posix()):
                    found.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [])
        for source in ('from duplum import restore_journal',
                       'from duplum import restore_locks',
                       'from duplum.restore_locks import hold_restore_locks',
                       'from duplum import restore_engine',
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

    def test_only_exact_private_validator_import_is_allowed(self):
        source=(ROOT/'duplum/src/duplum/storage.py').read_text(encoding='utf-8')
        path='duplum/src/duplum/storage.py'
        self.assertEqual(writer_references(source,path),[])
        self.assertTrue(writer_references(source,'duplum/src/duplum/fictional.py'))
        for extra in ('\nfrom duplum import restore_locks\n',
                      '\ndef other():\n from duplum.restore_locks import _require_held\n'):
            with self.subTest(extra=extra):self.assertTrue(writer_references(source+extra,path))


if __name__ == '__main__':
    unittest.main()
