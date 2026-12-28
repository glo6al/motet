"""Where product code writes the binding tables and identity companions, and which refusals it builds.

Found by running it, not by reading SQL text. SQLite's authorizer reports every
insert, update and delete on a table, however the statement was written
(quotes, case, lines, pieces, executemany, INSERT ... SELECT, a trigger body);
the statement cache is off, so identical SQL run from a second place is seen
too. Each write is keyed by the innermost product function that caused it.

As a script, it runs one product test file under the recorder and writes what
it saw: python tests/ledger_write_trace.py <out.json> <test file>
"""
import ast
import importlib.util
import io
import json
import linecache
import os
from pathlib import Path
import sqlite3
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
# The three binding tables, and the identity companions archived beside them.
LEDGER = ('owner_admissions', 'owner_refusals', 'owner_historical_bindings', 'owner_record_identity')
WRITES = {sqlite3.SQLITE_INSERT: 'insert', sqlite3.SQLITE_UPDATE: 'update', sqlite3.SQLITE_DELETE: 'delete'}
_RELATIVE = {}


def product_file(filename):
    """The repository-relative path of a product source file, else None."""
    if filename not in _RELATIVE:
        try:
            relative = Path(filename).resolve().relative_to(ROOT)
        except (ValueError, OSError):
            relative = None
        if relative is not None and relative.suffix == '.py' and (
                relative.parts[0] == 'src' or relative.parts[:2] == ('duplum', 'src')):
            _RELATIVE[filename] = relative.as_posix()
        else:
            _RELATIVE[filename] = None
    return _RELATIVE[filename]


def operation_module(relative):
    """A named storage operation module: one statement per method, called by the code that owns the write."""
    name = relative.rsplit('/', 1)[-1]
    return relative.startswith('duplum/src/duplum/') and (name.endswith('_records.py') or name == 'storage_access.py')


def product_site(frame):
    """(file, function, source line) of the innermost product frame, else None.

    When that frame is a named storage operation, the first product frame outside
    its module follows it, so two callers of one operation stay two sites.
    """
    site = None
    while frame is not None:
        relative = product_file(frame.f_code.co_filename)
        if relative is not None:
            here = (relative, frame.f_code.co_name, linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip())
            if site is None:
                site = here
                if not operation_module(relative):
                    return site
            elif relative != site[0]:
                return site + here
        frame = frame.f_back
    return site


class Recorder:
    def __init__(self):
        self.writes, self.refusals, self._undo = set(), set(), []

    def _authorizer(self, action, table, column, database, source):
        if action in WRITES and table and table.lower() in LEDGER:
            site = product_site(sys._getframe().f_back)
            if site is not None:
                self.writes.add((WRITES[action], table.lower(), source or '') + site)
        return sqlite3.SQLITE_OK

    def install(self):
        original = sqlite3.connect

        def connect(*args, **kwargs):
            kwargs['cached_statements'] = 0
            connection = original(*args, **kwargs)
            connection.set_authorizer(self._authorizer)
            return connection
        sqlite3.connect = connect
        self._undo.append(lambda: setattr(sqlite3, 'connect', original))
        from duplum import owner_protocol
        refusal = owner_protocol.Refusal
        init = refusal.__init__
        recorder = self

        def built(self, kind, status, message):
            init(self, kind, status, message)
            site = product_site(sys._getframe().f_back)
            if site is not None:
                recorder.refusals.add((kind, status, message) + site[:2])
        refusal.__init__ = built
        self._undo.append(lambda: setattr(refusal, '__init__', init))
        return self

    def remove(self):
        while self._undo:
            self._undo.pop()()

    def dump(self):
        return dict(writes=sorted(self.writes), refusals=sorted(self.refusals))


class _Sites(ast.NodeVisitor):
    """Attribute each string literal and call to its innermost function."""
    def __init__(self, relative, literal=None, call=None):
        self.relative, self.literal, self.call, self.stack, self.sites = relative, literal, call, ['<module>'], set()

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Constant(self, node):
        if self.literal and isinstance(node.value, str) and self.literal(node.value):
            self.sites.add((self.relative, self.stack[-1]))

    def visit_Call(self, node):
        if self.call and self.call(node):
            self.sites.add((self.relative, self.stack[-1]))
        self.generic_visit(node)


def _scan(marker, **kwargs):
    sites = set()
    for folder in (ROOT / 'duplum' / 'src', ROOT / 'src'):
        for path in sorted(folder.rglob('*.py')):
            text = path.read_text(encoding='utf-8')
            if not marker(text):
                continue
            visitor = _Sites(path.relative_to(ROOT).as_posix(), **kwargs)
            visitor.visit(ast.parse(text))
            sites |= visitor.sites
    return sites


def mention_sites():
    """Every product function (or module body) naming a binding table in any string, any case."""
    named = lambda text: any(table in text.lower() for table in LEDGER)
    return _scan(named, literal=named)


def refusal_call_sites():
    """Every product function that calls something named Refusal, in any form."""
    return _scan(lambda text: 'Refusal' in text, call=lambda node: (
        getattr(node.func, 'id', None) == 'Refusal' or getattr(node.func, 'attr', None) == 'Refusal'))


EXCLUDED = frozenset(('tests/test_duplum_downgrade_contract.py', 'tests/test_claude_global_integration.py',
                      'tests/test_claude_peer_integration.py', 'tests/test_claude_proven_end_integration.py'))
_SUITE_MARKS = ('owner_protocol', 'BridgeAdmissions', 'row_import') + LEDGER


def product_suites():
    """The product's own test files for these modules: every one that names them."""
    found = []
    for folder in (ROOT / 'duplum' / 'tests', ROOT / 'tests'):
        for path in sorted(folder.glob('test_*.py')):
            relative = path.relative_to(ROOT).as_posix()
            if relative not in EXCLUDED and any(mark in path.read_text(encoding='utf-8') for mark in _SUITE_MARKS):
                found.append(relative)
    return found


def run_suite(relative):
    """Run one product test file under the recorder, in this process."""
    path = ROOT / relative
    if relative.startswith('duplum/'):
        sys.path[:0] = [str(path.parent), str(ROOT / 'duplum' / 'src')]
    else:
        sys.path[:0] = [str(path.parent), str(ROOT / 'src')]
    recorder = Recorder()
    sys.path.insert(0, str(ROOT / 'duplum' / 'src'))
    recorder.install()
    try:
        spec = importlib.util.spec_from_file_location(path.stem, str(path))
        module = importlib.util.module_from_spec(spec)
        sys.modules[path.stem] = module
        spec.loader.exec_module(module)
        suite = unittest.defaultTestLoader.loadTestsFromModule(module)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
    finally:
        recorder.remove()
    return dict(recorder.dump(), suite=relative, tests=result.testsRun,
                failures=len(result.failures) + len(result.errors), skipped=len(result.skipped))


if __name__ == '__main__':
    out, relative = sys.argv[1], sys.argv[2]
    os.chdir(str(ROOT))
    Path(out).write_text(json.dumps(run_suite(relative)), encoding='utf-8')
