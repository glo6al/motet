"""Dormant typed host-ID calls on real, explicitly split fixture files.

No provider, worker, network server or auxiliary thread is started. The ranked
fixture locks have bounded waits; a D-first call must refuse before asking H.
"""
from contextlib import closing
import sqlite3
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import _duplum_path
from duplum.host_ids import HostIdReservation, HostIdState, HostIdStatus
from duplum.namespace import Namespace, NamespaceError
from test_split_refusals_until_5c import refusal_fixture
from test_worker_wake_ordered_regions import worker_fixture


def uid():
    return str(uuid.uuid4())


def saved(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


class HostIdEndpointTests(unittest.TestCase):
    def unavailable(self, endpoint, ident):
        self.assertIs(endpoint.reserve_host_id(ident, 'control'), HostIdReservation.UNAVAILABLE)
        value = endpoint.host_id_status(ident)
        self.assertIs(type(value), HostIdStatus)
        self.assertIs(value.state, HostIdState.UNAVAILABLE)

    def test_real_reservation_commits_only_d_and_replays_its_class_under_h_then_d(self):
        with refusal_fixture() as f:
            endpoint = f.store.bridge_host
            before_h = saved(f.store.db)
            ident = uid()
            original = Namespace.reserve
            entered = []

            def reserve(namespace, *args, **kwargs):
                entered.append((f.h.depth, f.d.depth, f.store.db.in_transaction))
                return original(namespace, *args, **kwargs)

            f.events.clear()
            with patch.object(Namespace, 'reserve', reserve):
                self.assertIs(endpoint.reserve_host_id(ident, 'control'), HostIdReservation.RESERVED)
            self.assertTrue(entered and all(h and d and not transaction for h, d, transaction in entered))
            self.assertEqual(f.events[:2], [('enter', f.h.name), ('enter', f.d.name)])
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            with closing(sqlite3.connect(path, timeout=.02)) as observer:
                self.assertEqual(observer.execute('SELECT class FROM foreign_ids WHERE id=?', (ident,)).fetchone(),
                                 ('control',))
            after_d = saved(f.db)
            self.assertIs(endpoint.reserve_host_id(ident, 'control'), HostIdReservation.RESERVED)
            self.assertEqual(saved(f.db), after_d, 'The same class was written again.')
            self.assertIs(endpoint.reserve_host_id(ident, 'managed'), HostIdReservation.TAKEN)
            self.assertIs(endpoint.reserve_host_id(f.ident, 'control'), HostIdReservation.TAKEN)
            self.assertEqual(saved(f.db), after_d)
            self.assertEqual(saved(f.store.db), before_h)
            self.assertFalse(f.db.in_transaction)

    def test_status_distinguishes_free_delivery_and_reservation_without_retaining_a_writer(self):
        with refusal_fixture() as f:
            endpoint = f.store.bridge_host
            before_h = saved(f.store.db)
            self.assertEqual(endpoint.host_id_status(uid()), HostIdStatus(HostIdState.FREE))
            self.assertEqual(endpoint.host_id_status(f.ident), HostIdStatus(HostIdState.DELIVERY))
            ident = uid()
            self.assertIs(endpoint.reserve_host_id(ident, 'managed'), HostIdReservation.RESERVED)
            before_d = saved(f.db)
            self.assertEqual(endpoint.host_id_status(ident), HostIdStatus(HostIdState.RESERVED, 'managed'))
            self.assertEqual(saved(f.db), before_d)
            self.assertEqual(saved(f.store.db), before_h)
            self.assertFalse(f.db.in_transaction)

    def test_d_first_and_existing_h_or_d_transactions_refuse_before_any_namespace_call(self):
        with refusal_fixture() as f:
            endpoint = f.store.bridge_host
            with patch.object(Namespace, 'reserve', side_effect=AssertionError('Reservation reached.')), \
                    patch.object(Namespace, 'host_id_status', side_effect=AssertionError('Status reached.')):
                with f.d:
                    self.unavailable(endpoint, uid())
                for db in (f.store.db, f.db):
                    with self.subTest(side='H' if db is f.store.db else 'D'):
                        db.execute('BEGIN IMMEDIATE')
                        before_h, before_d = saved(f.store.db), saved(f.db)
                        try:
                            self.unavailable(endpoint, uid())
                            self.assertEqual(saved(f.store.db), before_h)
                            self.assertEqual(saved(f.db), before_d)
                            self.assertTrue(db.in_transaction, 'The endpoint settled a foreign writer.')
                        finally:
                            db.rollback()

    def test_real_busy_delivery_file_and_missing_namespace_never_answer_free_or_reserve(self):
        with refusal_fixture() as f:
            endpoint = f.store.bridge_host
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            before_h = saved(f.store.db)
            with closing(sqlite3.connect(path, timeout=.02)) as other:
                other.execute('BEGIN EXCLUSIVE')
                try:
                    self.unavailable(endpoint, uid())
                finally:
                    other.rollback()
            self.assertEqual(saved(f.store.db), before_h)
            self.assertFalse(f.db.in_transaction)
            with f.db:
                f.db.execute('DROP TABLE foreign_ids')
            before_d = saved(f.db)
            self.unavailable(endpoint, uid())
            self.assertEqual(saved(f.db), before_d)
            self.assertEqual(saved(f.store.db), before_h)

    def test_invalid_reservation_class_and_unknown_status_are_unavailable(self):
        with refusal_fixture() as f:
            endpoint = f.store.bridge_host
            with patch.object(Namespace, 'reserve', side_effect=AssertionError('Invalid class reached namespace.')):
                for category in ('attachment', 'unsent', '', 'fictional'):
                    with self.subTest(category=category):
                        self.assertIs(endpoint.reserve_host_id(uid(), category), HostIdReservation.UNAVAILABLE)
            with patch.object(Namespace, 'host_id_status', return_value='not-a-status'):
                self.assertEqual(endpoint.host_id_status(uid()), HostIdStatus(HostIdState.UNAVAILABLE))
            with patch.object(Namespace, 'host_id_status', side_effect=NamespaceError('unavailable')):
                self.assertEqual(endpoint.host_id_status(uid()), HostIdStatus(HostIdState.UNAVAILABLE))

    def test_missing_or_inexact_storage_binding_refuses_before_namespace_work(self):
        from types import SimpleNamespace
        with refusal_fixture() as f:
            endpoint = f.store.bridge_host
            fake = SimpleNamespace(mode='split', host=f.views.host, bridge=f.views.bridge)
            with patch.object(type(f.store), '_storage_views', property(lambda owner: fake)):
                self.unavailable(endpoint, uid())
            def unavailable(owner):
                raise AttributeError('Storage is not open.')
            with patch.object(type(f.store), '_storage_views', property(unavailable)):
                self.unavailable(endpoint, uid())

    def test_shared_calls_refuse_without_a_statement_or_change(self):
        with worker_fixture(False, 'W02') as f:
            before = saved(f.store.db)
            statements = []
            f.store.db.set_trace_callback(statements.append)
            try:
                self.unavailable(f.store.bridge_host, uid())
            finally:
                f.store.db.set_trace_callback(None)
            self.assertEqual(statements, [])
            self.assertEqual(saved(f.store.db), before)


if __name__ == '__main__':
    unittest.main()
