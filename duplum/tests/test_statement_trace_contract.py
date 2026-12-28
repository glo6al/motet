"""Product code must never capture SQL statement text through a trace callback.

This bounded source check covers direct references, literal reflection and
import aliases. It does not claim general Python data-flow analysis. Test
fixtures may trace statements; only the two product source trees are scanned.
"""
import ast
from pathlib import Path
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
TRACE = 'set_trace_callback'


def trace_references(source):
    tree = ast.parse(source)
    builtins = {'builtins'}
    reflection = {'getattr', 'hasattr'}
    namespaces = {'vars'}
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'builtins':
                    builtins.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == 'builtins':
            for alias in node.names:
                if alias.name in ('getattr', 'hasattr'):
                    reflection.add(alias.asname or alias.name)
                elif alias.name == 'vars':
                    namespaces.add(alias.asname or alias.name)

    def named(function, names):
        return (isinstance(function, ast.Name) and function.id in names
                or isinstance(function, ast.Attribute) and function.attr in names
                and isinstance(function.value, ast.Name) and function.value.id in builtins)

    def namespace(value):
        return (isinstance(value, ast.Attribute) and value.attr == '__dict__'
                or isinstance(value, ast.Call) and named(value.func, namespaces))

    def literal(value):
        return isinstance(value, ast.Constant) and value.value == TRACE

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == TRACE:
            failures.append((node.lineno, 'attribute'))
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == TRACE for alias in node.names):
                failures.append((node.lineno, 'import'))
        elif isinstance(node, ast.Call):
            if named(node.func, reflection) and len(node.args) >= 2 and literal(node.args[1]):
                failures.append((node.lineno, 'reflection'))
            elif (isinstance(node.func, ast.Attribute) and node.func.attr == 'get'
                  and namespace(node.func.value) and node.args and literal(node.args[0])):
                failures.append((node.lineno, 'namespace'))
        elif isinstance(node, ast.Subscript) and namespace(node.value) and literal(node.slice):
            failures.append((node.lineno, 'namespace'))
    return sorted(failures)


def product_sources(root, package=None):
    # A package-only export legitimately has no host source tree.
    package = root / 'duplum' if package is None else package
    for folder, prefix in ((root / 'src', 'src/'), (package / 'src', 'duplum/src/')):
        if folder.is_dir():
            for path in sorted(folder.rglob('*.py')):
                yield prefix + path.relative_to(folder).as_posix(), path.read_text(encoding='utf-8')


def violations(sources):
    return [(path, line, kind) for path, source in sources
            for line, kind in trace_references(source)]


class StatementTraceContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Each real module is parsed once for the complete product scan.
        cls.sources = tuple(product_sources(ROOT, PACKAGE))
        cls.failures = violations(cls.sources)

    def test_product_modules_do_not_capture_sql_statements(self):
        self.assertTrue(any(path.startswith('duplum/src/') for path, _ in self.sources))
        self.assertEqual(self.failures, [])

    def test_direct_and_literal_captures_are_refused(self):
        samples = (
            ('db.set_trace_callback(lambda text: None)', 'attribute'),
            ('capture = db.set_trace_callback', 'attribute'),
            ("getattr(db, 'set_trace_callback')(capture)", 'reflection'),
            ("capture = getattr(db, 'set_trace_callback')", 'reflection'),
            ("hasattr(db, 'set_trace_callback')", 'reflection'),
            ("db.__dict__['set_trace_callback'](capture)", 'namespace'),
            ("capture = db.__dict__['set_trace_callback']", 'namespace'),
            ("vars(db)['set_trace_callback'](capture)", 'namespace'),
            ("capture = vars(db)['set_trace_callback']", 'namespace'),
            ("db.__dict__.get('set_trace_callback')", 'namespace'),
            ("vars(db).get('set_trace_callback')", 'namespace'),
            ("import builtins as lookup\nlookup.getattr(db, 'set_trace_callback')", 'reflection'),
            ("from builtins import getattr as lookup\nlookup(db, 'set_trace_callback')", 'reflection'),
            ("from builtins import hasattr as lookup\nlookup(db, 'set_trace_callback')", 'reflection'),
            ("from builtins import vars as lookup\nlookup(db)['set_trace_callback']", 'namespace'),
            ('from sqlite3.Connection import set_trace_callback as capture', 'import'),
        )
        for source, kind in samples:
            with self.subTest(source=source):
                self.assertEqual([found for _, found in trace_references(source)], [kind])

    def test_injected_trace_calls_in_either_product_tree_are_caught(self):
        for relative in ('src/fictional.py', 'duplum/src/duplum/fictional.py'):
            with self.subTest(path=relative), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / relative
                path.parent.mkdir(parents=True)
                path.write_text('def save(db):\n    return db.total_changes\n', encoding='utf-8')
                self.assertEqual(violations(product_sources(root)), [])
                path.write_text('def save(db):\n    db.set_trace_callback(lambda text: None)\n', encoding='utf-8')
                self.assertEqual(violations(product_sources(root)), [(relative, 2, 'attribute')])

    def test_scan_is_product_only_and_accepts_a_package_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative in ('duplum/src/duplum/fictional.py', 'tests/fictional.py',
                             'duplum/tests/fictional.py'):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('db.set_trace_callback(capture)\n', encoding='utf-8')
            self.assertEqual(violations(product_sources(root)),
                             [('duplum/src/duplum/fictional.py', 1, 'attribute')])
            renamed = root / 'standalone'
            (root / 'duplum').rename(renamed)
            self.assertEqual(violations(product_sources(root, renamed)),
                             [('duplum/src/duplum/fictional.py', 1, 'attribute')])


if __name__ == '__main__':
    unittest.main()
