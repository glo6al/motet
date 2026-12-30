"""Host-class reservations stay permanent without pinning ordinary H history.

The real retention entry uses two explicit fixture files. No helper thread,
provider, subprocess, live store or production split start is used.
"""
import sqlite3
import unittest
from unittest.mock import patch
import test_split_retention_flow as flow
import test_split_retention as unit
from duplum.namespace import Namespace
from duplum.storage_views import StorageViews


class HostReservationRetentionTests(unittest.TestCase):
    setUpClass = classmethod(flow.SplitRetentionFlowTests.setUpClass.__func__)
    tearDownClass = classmethod(flow.SplitRetentionFlowTests.tearDownClass.__func__)
    setUp = flow.SplitRetentionFlowTests.setUp
    tearDown = flow.SplitRetentionFlowTests.tearDown
    bound_store = flow.SplitRetentionFlowTests.bound_store
    watch_d = flow.SplitRetentionFlowTests.watch_d
    host_unsent = flow.SplitRetentionFlowTests.host_unsent
    fulfillment = flow.SplitRetentionFlowTests.fulfillment
    fulfilled = flow.SplitRetentionFlowTests.fulfilled
    prune = flow.SplitRetentionFlowTests.prune

    def kept(self, ident):
        return (self.store.db.execute('SELECT id,data FROM requests WHERE id=?', (ident,)).fetchall(),
                self.store.db.execute('SELECT request_id,control_request_id,confirmed_at '
                                      'FROM request_fulfillments WHERE request_id=?', (ident,)).fetchall())

    def test_control_and_managed_reservations_do_not_keep_expired_host_history_or_fulfilment(self):
        for category in ('control', 'managed'):
            with self.subTest(category=category):
                row = self.host_unsent()
                ident, control = row['request_id'], unit.uid()
                self.fulfillment(ident, unit.OLD, control)
                ns = Namespace(self.delivery, self.d)
                ns.reserve(ident, category)
                ns.reserve(control, category)
                original = self.kept(ident)
                with self.h, self.bound_store(self.store, StorageViews.shared(self.store.db, self.h)), \
                        patch('time.time', return_value=unit.NOW):
                    shared_retained = self.store._prune([row], unit.NOW)
                shared_rows = self.kept(ident)
                self.assertEqual(shared_retained, [])
                self.assertEqual(shared_rows, ([], []))
                # Restore this fixture's exact two H records, then exercise the
                # same real entry on two files; D's reservations never change.
                with self.h, self.store.db:
                    self.store.db.executemany('INSERT INTO requests VALUES (?,?)', original[0])
                    self.store.db.executemany('INSERT INTO request_fulfillments VALUES (?,?,?)', original[1])
                self.assertEqual(self.prune([row]), shared_retained)
                self.assertEqual(self.kept(ident), shared_rows)
                self.assertEqual(self.delivery.execute('SELECT id,class FROM foreign_ids WHERE id IN (?,?) '
                                                      'ORDER BY id', (ident, control)).fetchall(),
                                 sorted([(ident, category), (control, category)]))
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'owner request storage protection conflict'):
                    with self.d, self.delivery:
                        self.delivery.execute('INSERT INTO requests VALUES (?,?)', (ident, original[0][0][1]))
                self.assertFalse(self.store.db.in_transaction or self.delivery.in_transaction)

    def test_attachment_reservation_still_protects_an_expired_fulfilment(self):
        for side in ('request', 'control'):
            with self.subTest(side=side):
                ident, control = unit.uid(), unit.uid()
                self.fulfillment(ident, unit.OLD, control)
                protected = ident if side == 'request' else control
                Namespace(self.delivery, self.d).reserve(protected, 'attachment')
                original = self.fulfilled(ident)
                self.assertEqual(self.prune([]), [])
                self.assertEqual(self.fulfilled(ident), original)
                self.assertEqual(Namespace(self.delivery, self.d).foreign_class(protected), 'attachment')
                self.assertFalse(self.store.db.in_transaction or self.delivery.in_transaction)


if __name__ == '__main__':
    unittest.main()
