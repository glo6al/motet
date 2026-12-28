"""Raw connection methods and contexts cannot bypass closed owners."""
import importlib.util
from pathlib import Path
import sys
import unittest
from duplum import storage_access as access

path = Path(__file__).with_name('test_delivery_storage_contract.py')
spec = importlib.util.spec_from_file_location('_call_registry_checker', path)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)


class CallRegistryTests(unittest.TestCase):
    def check(self, source, key, calls=()):
        return checker.check_storage_access({key[0]: source}, remaining={}, implementation=set(),
            closed={key}, allowed_calls={key: frozenset(calls)})

    def test_whole_live_registry_contains_no_raw_connection_method_permission(self):
        self.assertEqual(checker._raw_call_contract_failures(access.CLOSED_CALLS), [])

    def test_checker_rejects_every_raw_name_bare_qualified_or_nested(self):
        key = ('duplum/src/duplum/fictional.py', 'read')
        source = 'def read(db):\n    return 1\n'
        for operation in sorted(access.RAW_OPERATIONS):
            for callee in (operation, 'connection.' + operation,
                           'connection.' + operation + '().fetchone', "methods['" + operation + "']"):
                with self.subTest(operation=operation, callee=callee):
                    self.assertIn(('raw_call_permission', (key, callee)), self.check(source, key, [callee]))
        for invalid in (None, '', 'invalid('):
            with self.subTest(invalid=invalid):
                self.assertIn(('raw_call_permission', (key, invalid)), self.check(source, key, [invalid]))

    def test_whole_registry_check_includes_a_module_absent_from_the_trial(self):
        here = ('duplum/src/duplum/fictional.py', 'read')
        absent = ('src/officer_actions.py', 'other')
        failures = checker.check_storage_access({here[0]: 'def read():\n    return 1\n'},
            remaining={}, implementation=set(), closed={here, absent},
            allowed_calls={here: frozenset(), absent: frozenset({'execute'})}, include_host=False)
        self.assertIn(('raw_call_permission', (absent, 'execute')), failures)

    def test_all_common_and_scoped_connection_contexts_are_rejected(self):
        key = ('duplum/src/duplum/fictional.py', 'read')
        expressions = ('db', 'conn', 'connection', 'self.db', 'self.conn', 'self.connection',
                       'connection if enabled else other', 'conn or other')
        for expression in expressions:
            with self.subTest(expression=expression):
                source = 'def read(self, db, conn, connection, enabled, other):\n    with ' + expression + ':\n        pass\n'
                self.assertIn(('closed_connection_context', key), self.check(source, key))
        for key, names in access.CONNECTION_LOCAL_NAMES.items():
            for name in names:
                with self.subTest(owner=key, name=name):
                    source = 'def ' + key[1] + '(' + name + '):\n    with ' + name + ':\n        pass\n'
                    self.assertIn(('closed_connection_context', key), self.check(source, key))

    def test_native_file_context_and_declared_connection_boundary_stay_allowed(self):
        key = ('duplum/src/duplum/codex_transcript.py', 'index')
        self.assertEqual(self.check('def index(source):\n    with source:\n        pass\n', key), [])
        key = ('duplum/src/duplum/fictional.py', 'read')
        source = 'def read(db):\n    with DeliveryRecords._borrowed(db).claude_connection_context():\n        pass\n'
        calls = {'DeliveryRecords._borrowed', 'DeliveryRecords._borrowed().claude_connection_context'}
        self.assertEqual(self.check(source, key, calls), [])
        self.assertEqual(access.CONNECTION_LOCAL_NAMES, {
            ('duplum/src/duplum/cli/watch_bridge_preflight.py', 'inspect'): frozenset({'source', 'snapshot'}),
            ('duplum/src/duplum/peer_recovery.py', 'recover'): frozenset({'memory'}),
        })


if __name__ == '__main__':
    unittest.main()
