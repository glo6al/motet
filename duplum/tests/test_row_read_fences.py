"""Read-only storage fences use package schemas and never import a host app."""
import importlib.util
from pathlib import Path
import sqlite3
import sys
import unittest

from duplum import storage_access as access


def _sibling_test_module(stem):
    """Load only the named package test fixture, without changing import paths."""
    path = Path(__file__).with_name(stem + '.py')
    spec = importlib.util.spec_from_file_location('_row_read_fence_' + stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fixtures = _sibling_test_module('test_delivery_records')
check_storage_access = _sibling_test_module('test_delivery_storage_contract').check_storage_access


class RowReadRegistryTests(unittest.TestCase):
    def test_blob_dump_and_backup_are_raw_even_when_the_method_is_only_captured(self):
        for operation in ('blobopen', 'iterdump', 'backup'):
            for expression in ('alias.' + operation, 'getattr(alias, ' + repr(operation) + ')'):
                with self.subTest(operation=operation, expression=expression):
                    source = 'def hidden(alias):\n    return ' + expression + '\n'
                    failures = check_storage_access({'duplum/src/duplum/fictional.py': source},
                        remaining={}, implementation=set(), closed=set(), allowed_calls={})
                    self.assertIn('unclassified_raw_access', {kind for kind, _ in failures})

    def test_the_two_existing_backup_owners_remain_in_their_open_family(self):
        members = set(access.REMAINING_FAMILIES['preflight_tools_and_offline_recovery'])
        self.assertIn(('duplum/src/duplum/peer_recovery.py', 'recover'), members)
        self.assertIn(('duplum/src/duplum/cli/watch_bridge_preflight.py', 'inspect'), members)
        self.assertIn('backup', access.RAW_OPERATIONS)

    def test_only_the_two_routed_mixed_wrappers_leave_the_remaining_list(self):
        closed = {('src/officer_messaging.py', 'MessagingStore._peer_payload'),
                  ('duplum/src/duplum/namespace.py', 'Namespace.lookup')}
        remaining = {item for members in access.REMAINING_FAMILIES.values() for item in members}
        self.assertTrue(closed <= access.CLOSED_READERS)
        self.assertIn(('duplum/src/duplum/namespace.py', 'Namespace.delivery_membership'), access.CLOSED_READERS)
        self.assertFalse(closed & remaining)
        # Persistence and the progress recorder remain outside this read cut.
        for item in (('src/officer_messaging.py', 'MessagingStore._write_request'),
                     ('src/officer_messaging.py', 'MessagingStore._prune_rows'),
                     ('duplum/src/duplum/namespace.py', 'Namespace._reserve')):
            self.assertIn(item, remaining)

    def test_joint_implementations_are_declared_separately_from_delivery_only_reads(self):
        self.assertEqual(access.JOINT_IMPLEMENTATION_READERS, {
            ('duplum/src/duplum/joint_records.py', 'JointRecords.lifecycle_protocol_payloads'),
            ('duplum/src/duplum/joint_records.py', 'JointRecords.protected_payload'),
            ('duplum/src/duplum/joint_records.py', 'JointRecords.namespace_membership')})
        self.assertIn(('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.delivery_membership'),
                      access.DELIVERY_IMPLEMENTATION_READERS)
        self.assertFalse(access.DELIVERY_IMPLEMENTATION_READERS & access.JOINT_IMPLEMENTATION_READERS)
        self.assertEqual(access.IMPLEMENTATION_READERS,
                         access.DELIVERY_IMPLEMENTATION_READERS | access.JOINT_IMPLEMENTATION_READERS | access.PRIVILEGED_IMPLEMENTATION_READERS)


class DeliveryColumnFenceTests(unittest.TestCase):
    setUp = fixtures.ReadCases.setUp

    # Only named metadata/namespace fields are permitted. Calling their table a
    # delivery table does not permit its sign-in material, snapshot or preview.
    ALLOWED_COLUMNS = {
        'sqlite_master': {'name', 'type'},
        'peer_principals': {'id', 'runtime', 'session'},
        'peer_requests': {'transport_id', 'target', 'created', 'launched'},
        'shared_bridge_requests': {'transport_id', 'target', 'created', 'launched'},
        'foreign_ids': {'id', 'class'},
        'peer_execution': {'request_id'},
        'peer_execution_events': {'request_id'},
        'peer_reply_admissions': {'request_id'},
        'owner_admissions': {'id'},
    }
    FORBIDDEN = (
        ('requests', 'data'),
        ('peer_principals', 'secret'),
        ('peer_principals', 'identity'),
        ('shared_bridge_credentials', 'secret'),
        ('shared_bridge_service', 'ledger_key'),
        ('shared_bridge_requests', 'credential_id'),
        ('shared_bridge_requests', 'target_snapshot'),
        ('shared_bridge_requests', 'preview'),
    )

    def fence(self, denied):
        def authorize(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ:
                columns = self.ALLOWED_COLUMNS.get(table)
                # An empty column denotes table existence/count, not body access.
                if columns is None or column and column not in columns:
                    denied.append((table, column))
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        return authorize

    def test_all_delivery_only_named_reads_pass_the_column_fence(self):
        fixtures.ReadCases.shared(self, 'shared-kept')
        fixtures.ReadCases.legacy(self, 'legacy-kept')
        self.db.commit()
        denied, trace = [], []
        self.db.set_authorizer(self.fence(denied))
        self.db.set_trace_callback(trace.append)
        try:
            self.assertEqual(set(self.reads.admission_metadata()), {'shared-kept', 'legacy-kept'})
            self.assertIsNone(self.reads.other_admission('shared-kept', 2))
            self.assertEqual(set(self.reads.transport_metadata()), {'shared-kept', 'legacy-kept'})
            self.reads.require_admission_reads()
            self.assertIsNone(self.reads.foreign_class('unreserved'))
            self.reads.delivery_membership(('shared-kept', 'legacy-kept', 'unreserved'))
            self.assertEqual(denied, [])
            self.assertTrue(trace)
            self.assertTrue(all(sql.lstrip().upper().startswith(('SELECT ', 'WITH ')) for sql in trace), trace)
            self.assertFalse(self.db.in_transaction)
        except sqlite3.DatabaseError as error:
            self.fail('A named delivery-only read crossed its column fence: ' + type(error).__name__)
        finally:
            self.db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
            self.db.set_trace_callback(None)

    def test_the_same_runtime_fence_refuses_each_body_credential_snapshot_and_preview_column(self):
        for table, column in self.FORBIDDEN:
            with self.subTest(table=table, column=column):
                denied = []
                self.db.set_authorizer(self.fence(denied))
                try:
                    with self.assertRaises(sqlite3.DatabaseError):
                        self.db.execute('SELECT ' + column + ' FROM ' + table).fetchall()
                    self.assertIn((table, column), denied)
                finally:
                    self.db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)


if __name__ == '__main__':
    unittest.main()
