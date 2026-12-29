"""Bounded native caller order on fixture H/D files; shared behavior stays inert."""
from contextlib import closing, contextmanager, nullcontext
import ast
import inspect
import textwrap
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from duplum.storage_views import StorageViews, _host_scope, _crossing_scope
from claude_delivery_host import Attachments
from attachments_native_composition import NativeAttachmentComposition
import test_claude_attachment_adapter as fixture_adapter


class RankedLock:
    """Portable fixture ownership; a bad order or wait is a named failure."""
    def __init__(self, name, rank, held, events, inner=None):
        self.name, self.rank, self.held, self.events = name, rank, held, events
        self.inner = threading.RLock() if inner is None else inner
        self.depth = {}

    def acquire(self, blocking=True, timeout=-1):
        ident = threading.get_ident()
        current = self.held.setdefault(ident, {})
        if not self.depth.get(ident) and any(rank > self.rank for rank in current.values()):
            raise AssertionError('First host acquisition below delivery: ' + self.name)
        bound = 2 if timeout < 0 else min(timeout, 2)
        acquired = self.inner.acquire(blocking, bound) if blocking else self.inner.acquire(False)
        if not acquired:
            raise AssertionError('Bounded lock wait expired: ' + self.name)
        self.depth[ident] = self.depth.get(ident, 0) + 1
        current[self.name] = self.rank
        self.events.append(('enter', self.name))
        return True

    def release(self):
        ident = threading.get_ident()
        self.events.append(('exit', self.name))
        self.depth[ident] -= 1
        if not self.depth[ident]:
            del self.depth[ident]
            self.held[ident].pop(self.name)
        self.inner.release()

    def _is_owned(self):
        # Compatibility with the borrowed test permission, never used by product.
        return bool(self.depth.get(threading.get_ident()))

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class EntranceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(cls.temp.name))
        cls.store = messaging.MessagingStore(str(root / 'host'), str(root / 'sessions'))
        cls.delivery = sqlite3.connect(str(root / 'delivery.sqlite3'))
        cls.delivery.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
        cls.delivery.commit()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.delivery.close()
            cls.store.close()
        finally:
            cls.temp.cleanup()

    def setUp(self):
        self.events, self.held = [], {}
        self.h = RankedLock('H', 1, self.held, self.events)
        self.d = RankedLock('D', 2, self.held, self.events)

    def test_registered_reservation_shared_entrance_acquires_nothing_and_does_no_sql(self):
        views = StorageViews.shared(self.store.db, self.h)
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            with patch.object(messaging.MessagingStore, '_storage_views', property(lambda store: views)):
                with self.store.reservation.host_scope():
                    self.assertEqual(self.events, [])
                self.assertEqual(self.events, [])
                with _crossing_scope(views):
                    self.assertEqual(self.events, [])
            self.assertEqual(statements, [])
        finally:
            self.store.db.set_trace_callback(None)

    def test_registered_reservation_split_enters_host_before_existing_delivery_region(self):
        views = StorageViews.split(self.store.db, self.h, self.delivery, self.d)
        with patch.object(messaging.MessagingStore, '_storage_views', property(lambda store: views)):
            before = self.store.db.total_changes, self.delivery.total_changes
            with self.store.reservation.host_scope(), self.d:
                self.assertTrue(self.h._is_owned() and self.d._is_owned())
                self.assertFalse(self.store.db.in_transaction or self.delivery.in_transaction)
            self.assertEqual(self.events, [('enter', 'H'), ('enter', 'D'), ('exit', 'D'), ('exit', 'H')])
            self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), before)
            self.assertFalse(self.store.db.in_transaction or self.delivery.in_transaction)

    def test_exact_binding_only_no_caller_argument_and_recursive_host_is_allowed(self):
        class Derived(StorageViews):
            pass
        invalid = Derived.shared(self.store.db, self.h)
        for factory in (_host_scope, _crossing_scope):
            with self.subTest(factory=factory.__name__), self.assertRaisesRegex(ValueError, 'exact storage binding'):
                with factory(invalid):
                    self.fail('Invalid binding reached its body.')
        self.assertEqual(self.events, [])
        with self.assertRaises(TypeError):
            self.store.reservation.host_scope(object())
        split = StorageViews.split(self.store.db, self.h, self.delivery, self.d)
        with self.h, self.d, _host_scope(split):
            self.assertTrue(self.h._is_owned())
        with self.d, self.assertRaisesRegex(AssertionError, 'First host acquisition below delivery'):
            with _host_scope(split):
                self.fail('An inverted caller reached its body.')

    def test_native_composition_passes_its_bound_factory_to_the_adapter(self):
        tree = ast.parse(textwrap.dedent(inspect.getsource(NativeAttachmentComposition.bind_claude)))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == 'ClaudeAttachmentAdapter']
        self.assertEqual(len(calls), 1)
        factories = [item.value for item in calls[0].keywords if item.arg == 'delivery_scope']
        self.assertEqual(len(factories), 1)
        self.assertEqual(ast.dump(factories[0]),
                         ast.dump(ast.parse('self._claude_delivery_scope', mode='eval').body))

    def test_real_alone_reservation_shared_entrance_is_inert(self):
        from duplum import alone
        with tempfile.TemporaryDirectory() as folder:
            root = Path(os.path.realpath(folder))
            sessions = root / 'sessions'
            sessions.mkdir()
            alone.initialize(str(root / 'proof'))
            with closing(alone.AloneStore(str(root / 'proof'), str(sessions))) as proof:
                statements = []
                proof.db.set_trace_callback(statements.append)
                try:
                    with patch.object(proof, 'lock', self.h):
                        with proof.reservation.host_scope():
                            self.assertEqual(self.events, [])
                        self.assertEqual(self.events, [])
                    self.assertEqual(statements, [])
                    self.assertFalse(proof.db.in_transaction)
                finally:
                    proof.db.set_trace_callback(None)

    def test_native_dispatch_releases_both_locks_before_detached_event(self):
        views = StorageViews.split(self.store.db, self.h, self.delivery, self.d)
        checks = []
        def recheck(*, native):
            self.assertFalse(native)
            self.assertTrue(self.h._is_owned() and self.d._is_owned())
            checks.append('recheck')
            return 'entry'
        class Adapter:
            def handles(adapter, ident):
                self.assertTrue(self.h._is_owned() and self.d._is_owned())
                checks.append('handles')
                return True
            def event(adapter, entry, data, *, recheck):
                self.assertFalse(self.h._is_owned() or self.d._is_owned())
                self.assertEqual(entry, 'entry')
                checks.append('detached')
                return 'receipt'
        with patch.object(messaging.MessagingStore, '_storage_views', property(lambda store: views)), \
                patch.object(self.store, 'lock', self.h):
            result = Attachments(self.store).event((Adapter(), nullcontext), {'request_id': 'fictional'}, recheck=recheck)
        self.assertEqual(result, 'receipt')
        self.assertEqual(checks, ['recheck', 'handles', 'detached'])


@unittest.skipUnless(os.name == 'posix' and fixture_adapter.GIT, 'Requires private POSIX SQLite fixtures and Git.')
class NativeRegionTests(unittest.TestCase):
    """Real H claims/receipts; D is a distinct ordering fixture, not a split commit proof."""
    def setUp(self):
        self.case = fixture_adapter.ClaudeAttachmentAdapterTests('runTest')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.f = self.case.f
        self.events, self.held = [], {}
        original = self.f.messaging.lock
        self.h = RankedLock('H', 1, self.held, self.events, original)
        self.d = RankedLock('D', 2, self.held, self.events)
        self.delivery = sqlite3.connect(str(self.f.root / 'ordering-delivery.sqlite3'))
        self.addCleanup(self.delivery.close)
        self.delivery.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
        self.delivery.commit()
        self.views = StorageViews.split(self.f.owner_db, self.h, self.delivery, self.d)
        self.stack = self.enterContext(patch.object(messaging.MessagingStore, '_storage_views', property(lambda store: self.views)))
        self.enterContext(patch.object(self.f.messaging, 'lock', self.h))
        self.enterContext(patch.object(self.f.owner, 'lock', self.h))
        composition = SimpleNamespace(messaging=self.f.messaging)
        self.case.adapter._delivery_scope = lambda: NativeAttachmentComposition._claude_delivery_scope(composition)

    # addCleanup is used rather than TestCase.enterContext (Python 3.9).
    def enterContext(self, context):
        result = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        return result

    def checked_entry(self):
        self.assertTrue(self.h._is_owned(), 'Native callback lacks H.')
        self.assertTrue(self.d._is_owned(), 'Native callback lacks D.')
        return self.case.entry

    def test_claim_and_receipt_regions_hold_order_through_rechecks_and_release_for_attachment_reads(self):
        request = self.case.offer()
        original_verify = self.case.adapter._verify_files
        def verify(*args, **kwargs):
            self.assertFalse(self.h._is_owned() or self.d._is_owned())
            return original_verify(*args, **kwargs)
        original_transaction = self.f.owner._transaction
        commits, in_adapter_writer = [], [True]
        @contextmanager
        def ordered_transaction(*args, **kwargs):
            protected = in_adapter_writer[0] and kwargs.get('native') is not None
            if protected:
                self.checked_entry()
            try:
                with original_transaction(*args, **kwargs):
                    yield
            finally:
                # Only the adapter's claim/terminal writers own a D interval;
                # detached mirror snapshots and ACKs remain host-only.
                if protected:
                    self.checked_entry()
                    commits.append('settled')
        with patch.object(self.case.adapter, '_verify_files', side_effect=verify), \
                patch.object(self.f.owner, '_transaction', ordered_transaction):
            claim = self.case.poll(recheck=self.checked_entry)
        self.assertIsNotNone(claim)
        self.assertEqual(commits, ['settled'])
        original_record, original_reconcile = self.case.adapter._attachment_record, self.case.adapter._try_reconcile
        def detached_record(*args):
            self.assertFalse(self.h._is_owned() or self.d._is_owned())
            return original_record(*args)
        def detached_reconcile(*args):
            self.assertFalse(self.h._is_owned() or self.d._is_owned())
            # The mirror's later H-only ACK has its own native permission.
            # It is outside the adapter claim/terminal writer interval.
            in_adapter_writer[0] = False
            try:
                return original_reconcile(*args)
            finally:
                in_adapter_writer[0] = True
        receipt = self.case.receipt(claim)
        original_event, original_ack = self.case.adapter._event, self.case.adapter._ack
        def checked_event(*args):
            self.checked_entry()
            return original_event(*args)
        def checked_ack(*args):
            self.checked_entry()
            return original_ack(*args)
        with patch.object(self.case.adapter, '_attachment_record', side_effect=detached_record), \
                patch.object(self.case.adapter, '_try_reconcile', side_effect=detached_reconcile), \
                patch.object(self.case.adapter, '_event', side_effect=checked_event), \
                patch.object(self.case.adapter, '_ack', side_effect=checked_ack), \
                patch.object(self.f.owner, '_transaction', ordered_transaction):
            first = self.case.emit(receipt, recheck=self.checked_entry)
            replay = self.case.emit(receipt, recheck=self.checked_entry)
        self.assertEqual(commits, ['settled', 'settled'])
        self.assertEqual(first, replay)
        self.assertEqual(first['state'], 'answered')
        self.assertFalse(self.h._is_owned() or self.d._is_owned())
        self.assertFalse(self.f.owner_db.in_transaction or self.delivery.in_transaction)
        self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))

    def test_native_context_factory_must_be_callable_before_any_layout_write(self):
        f = self.f
        before = f.owner_db.total_changes
        from attachments_types import AttachmentError
        with self.assertRaises(AttachmentError):
            fixture_adapter.ClaudeAttachmentAdapter(f.requests, f.owner, f.mirror, f.resources, f.materializer,
                owner_scope=self.case.permission.operation, allow_install=False, enabled=True,
                delivery_scope=object())
        self.assertEqual(f.owner_db.total_changes, before)

    def test_claim_recheck_refusal_keeps_native_attempt_uncommitted_and_releases_delivery(self):
        request = self.case.offer()
        def vanished():
            self.checked_entry()
            return None
        self.assertIsNone(self.case.poll(recheck=vanished))
        self.assertEqual(self.case.state(request)['outcome']['state'], 'owner_recorded')
        self.assertFalse(self.h._is_owned() or self.d._is_owned())
        self.assertFalse(self.f.owner_db.in_transaction or self.delivery.in_transaction)
        with self.d:
            self.assertTrue(self.d._is_owned())


if __name__ == '__main__':
    unittest.main()
