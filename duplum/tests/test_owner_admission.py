"""Owner policy is host-independent and not imported by an agent entrance."""
import ast
from pathlib import Path
import sqlite3
import unittest

from duplum import owner_admission as admission


def owner_admission_imports(source):
    """Return explicit or literal dynamic imports of the owner-only policy."""
    found = []
    for node in ast.walk(ast.parse(source)):
        modules = []
        if isinstance(node, ast.Import):
            modules = [name.name for name in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or '']
            if node.module == 'duplum' or node.level and node.module is None:
                modules.extend('duplum.' + name.name for name in node.names)
        elif isinstance(node, ast.Call) and node.args:
            function = node.func
            if ((isinstance(function, ast.Name) and function.id == '__import__') or
                    (isinstance(function, ast.Attribute) and function.attr == 'import_module')):
                if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    modules = [node.args[0].value]
        found.extend((node.lineno, name) for name in modules
                     if name in ('owner_admission', 'duplum.owner_admission', 'duplum.*')
                     or name.startswith('duplum.owner_admission.'))
    return found


class OwnerAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
        self.row = dict(request_id='fictional-request', question='Fictional owner instruction.')

    def test_peer_row_is_refused_before_any_admission_or_write(self):
        calls = []
        with self.assertRaises(admission.OwnerAdmissionError) as caught:
            admission.admit(self.db, dict(self.row, origin='peer', author='owner'), (0, 0, 0),
                            check_slots=lambda *args: calls.append('slots'),
                            before_write=(lambda: calls.append('hook'),), write=lambda row: calls.append('write'))
        self.assertEqual((caught.exception.status, str(caught.exception)),
                         (400, 'Only owner requests use owner admission.'))
        self.assertEqual(calls, [])
        self.assertEqual(self.db.execute('SELECT * FROM requests').fetchall(), [])

    def test_guarded_duplicate_precedes_supplied_slots_hooks_and_write(self):
        self.db.execute('INSERT INTO requests VALUES (?,?)', (self.row['request_id'], 'Fictional earlier row.'))
        self.db.commit()
        def forbidden(*args):
            self.fail('A duplicate cannot reach another admission step')
        with self.assertRaises(admission.OwnerAdmissionError) as caught:
            admission.admit(self.db, self.row, (256, 8, 10), check_slots=forbidden,
                            before_write=(forbidden,), write=forbidden, guarded=True)
        self.assertEqual((caught.exception.status, str(caught.exception)),
                         (409, 'That identifier is reserved for a different operation.'))
        self.assertFalse(self.db.in_transaction)

    def test_supplied_slot_checker_remains_the_authority(self):
        refusal = RuntimeError('Fictional supplied admission refusal.')
        seen = []
        def check(*counts):
            seen.append(counts)
            raise refusal
        with self.assertRaises(RuntimeError) as caught:
            admission.admit(self.db, self.row, (2, 3, 4), check_slots=check,
                            before_write=(lambda: self.fail('Refusal must precede hooks'),),
                            write=lambda row: self.fail('Refusal must precede writes'))
        self.assertIs(caught.exception, refusal)
        self.assertEqual(seen, [(2, 3, 4)])

    def test_hooks_then_writer_run_inside_the_callers_transaction(self):
        calls = []
        self.db.execute('BEGIN IMMEDIATE')
        def first():
            calls.append('prepare')
            self.row['question'] = 'Fictional prepared owner instruction.'
        def second():
            calls.append('hook')
            self.assertEqual(self.db.execute('SELECT * FROM requests').fetchall(), [])
        def write(row):
            calls.append('write')
            self.assertIs(row, self.row)
            self.assertEqual(row['question'], 'Fictional prepared owner instruction.')
            self.db.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], row['question']))
        result = admission.admit(self.db, self.row, (0, 0, 0),
                                 check_slots=lambda *args: calls.append('slots'),
                                 before_write=(first, second), write=write)
        self.assertIs(result, self.row)
        self.assertEqual(calls, ['slots', 'prepare', 'hook', 'write'])
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.db.execute('SELECT * FROM requests').fetchall(), [])

    def test_plain_admission_keeps_the_hosts_existing_early_duplicate_check(self):
        self.db.execute('INSERT INTO requests VALUES (?,?)', (self.row['request_id'], 'Fictional earlier row.'))
        self.db.commit()
        admission.admit(self.db, self.row, (0, 0, 0), check_slots=lambda *args: None,
                        write=lambda row: self.db.execute('UPDATE requests SET data=? WHERE id=?',
                                                         (row['question'], row['request_id'])))
        self.assertEqual(self.db.execute('SELECT data FROM requests').fetchone()[0], self.row['question'])
        self.assertTrue(self.db.in_transaction)

    def test_slot_limits_keep_the_existing_priority_and_words(self):
        for counts, expected in (((256, 8, 10), 'Too many unresolved message deliveries are being tracked. Older messages may still run; no new message was sent.'),
                                 ((256, 0, 10), 'Message history is at its storage limit. No new message was sent.'),
                                 ((0, 0, 10), 'Too many messages were submitted in the last minute. No new message was sent.')):
            with self.subTest(counts=counts), self.assertRaises(admission.OwnerAdmissionError) as caught:
                admission.check_slots(*counts, max_pending=8, max_records=256)
            self.assertEqual((caught.exception.status, str(caught.exception)), (429, expected))
        admission.check_slots(255, 7, 9, max_pending=8, max_records=256)

    def test_agent_package_modules_do_not_import_owner_admission(self):
        package = Path(__file__).resolve().parents[1] / 'src' / 'duplum'
        failures = []
        for path in sorted(package.rglob('*.py')):
            if path.name != 'owner_admission.py':
                failures.extend((str(path.relative_to(package)), line, name)
                                for line, name in owner_admission_imports(path.read_text(encoding='utf-8')))
        self.assertEqual(failures, [])

    def test_owner_admission_import_guard_detects_the_supported_import_forms(self):
        for source in ('import duplum.owner_admission', 'from duplum import owner_admission',
                       'from . import owner_admission', 'from .owner_admission import admit',
                       'from duplum import *', 'from . import *',
                       'from duplum.owner_admission import admit', '__import__("duplum.owner_admission")',
                       'importlib.import_module("duplum.owner_admission")'):
            with self.subTest(source=source):
                self.assertTrue(owner_admission_imports(source))


if __name__ == '__main__':
    unittest.main()
