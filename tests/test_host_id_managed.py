"""Managed owner routes reserve D before their existing manager boundary.

Real fixture files and HTTP parsing are used; no server, provider, helper
thread or native command is started. Ranked fixture locks have bounded waits.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import _duplum_path
import managed_claude_http
from duplum.namespace import Namespace, NamespaceError
from duplum.split_requests import SplitNotReady
from test_new_chat_http import Handler, NATIVE
from test_managed_claude_http import Manager, RUN, PERMISSION
from test_split_refusals_until_5c import refusal_fixture
from test_worker_wake_ordered_regions import worker_fixture


def uid():
    return str(uuid.uuid4())


def snapshot(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


class ManagedHostIdTests(unittest.TestCase):
    def post(self, store, manager, operation, ident):
        if operation == 'permission':
            path = RUN + '/permissions/' + PERMISSION
            body = dict(requestId=ident, decision='allow')
        else:
            path = RUN + '/stop'
            body = dict(requestId=ident, agent='c:' + NATIVE)
        raw = json.dumps(body).encode()
        handler = Handler(path, 'POST', raw,
                          [('Content-Type', 'application/json'), ('Content-Length', str(len(raw)))])
        managed_claude_http.handle_http(handler, manager, 'fictional-key', 18801, store)
        return handler.result

    def test_real_routes_reserve_managed_before_callback_and_same_class_can_replay(self):
        with refusal_fixture() as f:
            before_h = snapshot(f.store.db)
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            for operation in ('permission', 'stop'):
                with self.subTest(operation=operation):
                    manager, ident = Manager(), uid()
                    method = 'decide' if operation == 'permission' else 'stop'
                    original = getattr(manager, method)
                    entered = []
                    def checked(*args):
                        self.assertFalse(f.store.db.in_transaction)
                        self.assertFalse(f.db.in_transaction)
                        self.assertEqual(f.d.depth, 0, 'The D lock spans a manager callback.')
                        with closing(sqlite3.connect(path, timeout=.02)) as observer:
                            self.assertEqual(observer.execute('SELECT class FROM foreign_ids WHERE id=?', (ident,)).fetchone(),
                                             ('managed',), 'The callback preceded the durable reservation.')
                        entered.append(True)
                        return original(*args)
                    setattr(manager, method, checked)
                    self.assertEqual(self.post(f.store, manager, operation, ident)[0], 200)
                    after_d = snapshot(f.db)
                    self.assertEqual(self.post(f.store, manager, operation, ident)[0], 200)
                    self.assertEqual(snapshot(f.db), after_d, 'A same-class replay wrote the reservation again.')
                    self.assertEqual(len(entered), 2)
                    self.assertEqual(snapshot(f.store.db), before_h)

    def test_both_routes_refuse_delivery_and_other_reservation_classes_without_host_write(self):
        with refusal_fixture() as f:
            taken = [f.ident]
            with f.h:
                for category in ('attachment', 'control'):
                    ident = uid()
                    Namespace(f.db, f.d).reserve(ident, category)
                    taken.append(ident)
            before_h, before_d = snapshot(f.store.db), snapshot(f.db)
            for operation in ('permission', 'stop'):
                for ident in taken:
                    with self.subTest(operation=operation, ident_kind=taken.index(ident)):
                        manager = Manager()
                        code, result = self.post(f.store, manager, operation, ident)
                        self.assertEqual(code, 409)
                        self.assertEqual(result['error'], dict(code='request_conflict',
                            message='That identifier belongs to another owner or peer operation.'))
                        self.assertEqual(manager.calls, [])
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertEqual(snapshot(f.db), before_d)

    def test_busy_or_unavailable_bridge_never_calls_the_manager_or_writes_h(self):
        with refusal_fixture() as f:
            before_h = snapshot(f.store.db)
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            for operation in ('permission', 'stop'):
                with closing(sqlite3.connect(path, timeout=.02)) as other:
                    other.execute('BEGIN EXCLUSIVE')
                    try:
                        manager = Manager()
                        code, result = self.post(f.store, manager, operation, uid())
                    finally:
                        other.rollback()
                self.assertEqual(code, 503)
                self.assertEqual(result['error'], dict(code='unavailable', message=str(SplitNotReady())))
                self.assertEqual(manager.calls, [])
                with patch.object(Namespace, 'reserve', side_effect=NamespaceError('unavailable')):
                    manager = Manager()
                    code, result = self.post(f.store, manager, operation, uid())
                self.assertEqual(code, 503)
                self.assertEqual(result['error'], dict(code='unavailable', message=str(SplitNotReady())))
                self.assertEqual(manager.calls, [])
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertFalse(f.db.in_transaction)

    def test_existing_host_transaction_is_not_committed_or_rolled_back_by_either_route(self):
        with refusal_fixture() as f:
            for operation in ('permission', 'stop'):
                f.store.db.execute('BEGIN IMMEDIATE')
                before = snapshot(f.store.db)
                try:
                    manager = Manager()
                    code, result = self.post(f.store, manager, operation, uid())
                    self.assertEqual(code, 503)
                    self.assertEqual(result['error'], dict(code='unavailable', message=str(SplitNotReady())))
                    self.assertEqual(manager.calls, [])
                    self.assertEqual(snapshot(f.store.db), before)
                finally:
                    f.store.db.rollback()

    def test_shared_routes_do_not_enter_the_split_id_rule(self):
        with worker_fixture(False, 'W02') as f:
            before_h = snapshot(f.store.db)
            with patch.object(f.store, '_host_id', side_effect=AssertionError('Shared ID rule entered.'), create=True):
                for operation in ('permission', 'stop'):
                    self.assertEqual(self.post(f.store, Manager(), operation, uid())[0], 200)
            self.assertEqual(snapshot(f.store.db), before_h)


if __name__ == '__main__':
    unittest.main()
