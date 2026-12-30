"""Real setup policy writes on disposable files; no helper thread or child."""
import ast
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import test_antigravity_ordered_regions as fixture
from duplum import owner_api, peer_bridge
from duplum.owner_records import OwnerOperations


def policy(db):
    return db.execute('SELECT policy FROM shared_bridge_service WHERE singleton=1').fetchone()[0]


class AntigravitySetupSplitTests(unittest.TestCase):
    def test_setup_policy_is_one_settled_delivery_write_and_preserves_the_host_file(self):
        with fixture.antigravity_fixture(True, 'U5') as f:
            with f.h, f.d, f.db:
                peer_bridge.initialize_service(f.db, {'providers': ['codex'], 'history_days': 'all'})
            before_host = tuple(f.store.db.iterdump()), f.store.db.total_changes
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            with closing(sqlite3.connect(path, timeout=.02)) as observer:
                before = policy(observer)
                commits = []
                commit = OwnerOperations.commit_transaction
                def observed(operations):
                    if operations.db is f.db:
                        self.assertTrue(f.h._is_owned() and f.d._is_owned())
                        self.assertFalse(f.store.db.in_transaction)
                        self.assertTrue(f.db.in_transaction)
                        self.assertEqual(policy(observer), before, 'Setup policy committed before its writer exit.')
                        commits.append(True)
                    return commit(operations)
                with patch.object(OwnerOperations, 'commit_transaction', observed):
                    fixture.region_action(f)()
                self.assertEqual(commits, [True])
                self.assertEqual(json.loads(policy(observer))['providers'], ['codex', 'antigravity'])
                self.assertEqual((tuple(f.store.db.iterdump()), f.store.db.total_changes), before_host)
                self.assertFalse(f.store.db.in_transaction or f.db.in_transaction)
                self.assertIsNone(f.store.shared.directory)
                fixture.region_action(f)()
                self.assertEqual(json.loads(policy(observer))['providers'], ['codex', 'antigravity'])

    def test_failed_setup_update_preserves_policy_and_releases_the_delivery_writer(self):
        with fixture.antigravity_fixture(True, 'U5') as f:
            with f.h, f.d, f.db:
                peer_bridge.initialize_service(f.db, {'providers': ['codex'], 'history_days': 'all'})
            before = policy(f.db)
            operations = owner_api.DeliveryRecords
            write = operations.shared_update_policy
            failure = sqlite3.OperationalError('Fictional setup update failure.')
            def interrupted(records, value):
                write(records, value)
                raise failure
            with patch.object(operations, 'shared_update_policy', interrupted):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    fixture.region_action(f)()
            self.assertIs(caught.exception, failure)
            self.assertEqual(policy(f.db), before)
            self.assertFalse(f.store.db.in_transaction or f.db.in_transaction)
            fixture.region_action(f)()
            self.assertEqual(json.loads(policy(f.db))['providers'], ['codex', 'antigravity'])

    def test_live_setup_route_passes_the_lifetime_endpoint(self):
        source = Path(__file__).resolve().parents[1] / 'src' / 'server.py'
        calls = [node for node in ast.walk(ast.parse(source.read_text()))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and ast.unparse(node.func) == 'peer_admin.enable_antigravity']
        self.assertEqual(len(calls), 1)
        self.assertEqual(ast.unparse(calls[0].args[0]), 'MESSAGING.bridge_host')


if __name__ == '__main__':
    unittest.main()
