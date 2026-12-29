"""Named delivery reads through real host consumers and compatibility names."""
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging
import peer_admin
import peer_bridge
import peer_lifecycle
import test_officer_fulfillment as fulfillment_fixture
from duplum import delivery_records, owner_api


@contextmanager
def fixture(case):
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(case.__unittest_skip_why__)
    value = case(methodName='runTest')
    value.setUp()
    try:
        yield value
    finally:
        try:
            value.tearDown()
        finally:
            value.doCleanups()


class HostReadCases(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)

    def test_old_peer_id_patch_decides_the_real_ordinary_row_check(self):
        ident = str(uuid.uuid4())
        row = dict(request_id=ident, origin='owner')
        with patch.object(peer_admin, 'peer_ids', return_value={}) as read:
            self.assertTrue(self.store._ordinary_row(row))
            read.assert_called_once_with(self.store.bridge_host, (ident,))
        with patch.object(peer_admin, 'peer_ids', return_value={ident: {}}):
            self.assertFalse(self.store._ordinary_row(row))
        error = peer_admin.ReadUnavailable('Fictional admission read unavailable.')
        with patch.object(peer_admin, 'peer_ids', side_effect=error):
            with self.assertRaises(peer_admin.ReadUnavailable) as caught:
                self.store._ordinary_row(row)
            self.assertIs(caught.exception, error)

    def test_old_transport_metadata_patch_reaches_real_host_row_ownership(self):
        ident = str(uuid.uuid4())
        row = dict(request_id=ident, origin='owner')
        self.assertTrue(self.store._ordinary_row(row))
        with patch.object(peer_bridge, 'transport_metadata', return_value={ident: {}}) as read:
            self.assertFalse(self.store._ordinary_row(row))
            read.assert_called_once_with(self.store.db, transport_ids=(ident,))

    def test_old_lifecycle_metadata_patch_reaches_actual_admission_consumers(self):
        ident = str(uuid.uuid4())
        metadata = {ident: ('x:' + str(uuid.uuid4()), 100.0, None, 2)}
        with self.store.lock, patch.object(peer_lifecycle, 'metadata', return_value=metadata) as read:
            self.assertTrue(peer_lifecycle.has_admission(self.store.db, ident))
            self.assertEqual(peer_lifecycle.exact_admission(self.store.db, ident), metadata[ident])
            self.assertEqual(read.call_args_list[0].args, (self.store.db, ident))
        error = sqlite3.OperationalError('database is locked')
        with patch.object(peer_lifecycle, 'metadata', side_effect=error):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                peer_lifecycle.has_admission(self.store.db, ident)
            self.assertIs(caught.exception, error)

    def test_new_object_method_reaches_real_host_row_ownership(self):
        ident = str(uuid.uuid4())
        with patch.object(delivery_records.DeliveryRecords, 'transport_metadata', return_value={ident: {}}) as read:
            self.assertFalse(self.store._ordinary_row(dict(request_id=ident, origin='owner')))
            self.assertGreater(read.call_count, 0)
        error = sqlite3.OperationalError('database is locked')
        with patch.object(delivery_records.DeliveryRecords, 'require_admission_reads', side_effect=error):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.store._ordinary_row(dict(request_id=ident, origin='owner'))
            self.assertIs(caught.exception, error)

    def test_old_launch_patch_blocks_real_fulfillment_until_the_read_recovers(self):
        with fixture(fulfillment_fixture.FulfillmentTests) as current:
            current.source()
            with patch.object(peer_admin, 'launches', side_effect=peer_admin.ReadUnavailable('Fictional read unavailable.')) as read:
                current.interrupt()
                self.assertGreater(read.call_count, 0)
                with current.store.lock:
                    self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (0,))
            current.reconcile()
            with current.store.lock:
                self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (1,))

    def test_new_transport_method_reaches_the_real_fulfillment_launch_check(self):
        original = delivery_records.DeliveryRecords.transport_metadata
        seen = []
        def unavailable_launch(view, **selection):
            if selection.get('agent_id') is not None and selection.get('launched_since') is not None:
                seen.append(selection)
                raise owner_api.ReadUnavailable('Fictional launch read unavailable.')
            return original(view, **selection)
        with fixture(fulfillment_fixture.FulfillmentTests) as current:
            current.source()
            with patch.object(delivery_records.DeliveryRecords, 'transport_metadata', autospec=True,
                              side_effect=unavailable_launch):
                current.interrupt()
                self.assertTrue(seen)
                with current.store.lock:
                    self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (0,))
            current.reconcile()
            with current.store.lock:
                self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (1,))

    def test_storage_contract_also_checks_the_real_host_sources(self):
        path = ROOT / 'duplum/tests/test_delivery_storage_contract.py'
        spec = importlib.util.spec_from_file_location('host_delivery_storage_contract', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sources, host = module.current_sources()
        self.assertTrue(host)
        self.assertEqual(module.check_storage_access(sources, include_host=host), [])


if __name__ == '__main__':
    unittest.main()
