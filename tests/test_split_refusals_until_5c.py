"""Real split bindings refuse unfinished owner ingress without touching either file.

Preparation uses the ordinary store's writers before the explicit split views
are bound. The two-file copies qualify these dormant refusal edges only; they
are not an activated move or a claim that copied delivery rows have been routed.
The shared-path comparison is performed separately against the unchanged base.
"""
from contextlib import ExitStack, closing, contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

import officer_messaging as messaging
import server
import managed_claude_http
import test_managed_claude_http as managed_fixture
import test_new_chat_http as http_fixture
import test_peer_ordered_regions as peers
import test_worker_wake_ordered_regions as worker
from duplum import owner_protocol, row_import
from split_fixture_support import split_partition, admit_fixture_owner_row
from duplum.split_requests import SplitNotReady
from duplum.storage_views import StorageViews


def new_id():
    return str(uuid.uuid4())


@contextmanager
def refusal_fixture(*, region='W02', prepare=None):
    """Actual started host, two real files, real ranked H-before-D bindings.

    All existing bridge components borrow D, including cached adapters. Fixture
    preparation is completed while the descriptor still selects shared mode.
    No worker, provider, HTTP server or native program is started.
    """
    with worker.worker_fixture(False, region) as f, ExitStack() as stack:
        stack.enter_context(patch.object(server, 'MESSAGING', f.store))
        stack.enter_context(patch.object(server, 'HISTORY', None))
        if prepare is not None:
            prepare(f)
        assert not f.store.db.in_transaction, 'Refusal preparation left H in a transaction.'
        path = f.root / 'refusal-delivery.sqlite3'
        d = stack.enter_context(closing(sqlite3.connect(str(path), timeout=.05, check_same_thread=False)))
        f.store.db.backup(d)
        f.db = d
        f.d = peers.RankedLock('D-refusal', 2, f.held, f.events)
        f.views = StorageViews.split(f.store.db, f.h, d, f.d)
        owner_protocol.initialize(d)
        with d:
            d.execute(row_import.HISTORICAL_SQL)
        with f.h, f.d:
            split_partition(f.store.db, d)
            for ident, raw in d.execute('SELECT id,data FROM requests').fetchall():
                retained = json.loads(raw)
                prepared = dict(retained, state='sending', launched=False)
                with d:
                    d.execute('DELETE FROM requests WHERE id=?', (ident,))
                identity = admit_fixture_owner_row(
                    type(f)(views=f.views, now=prepared['created']), prepared)
                owner_protocol.BridgeAdmissions(d, f.d).save(identity.id, identity.digest, retained)
        original = type(f.store)._storage_views
        stack.enter_context(patch.object(type(f.store), '_storage_views', property(
            lambda owner: f.views if owner is f.store else original.__get__(owner, type(owner)))))
        for component in (f.store.mods, f.store.reply_delivery, f.store.shared.inbox):
            stack.enter_context(patch.object(component, 'db', d))
        for component in f.bridge_components.values():
            assert component.store.db is d, 'A bridge component retained H.'
            assert component.store.lock is f.d, 'A bridge component retained the H lock.'
        try:
            yield f
        finally:
            try:
                assert not f.store.db.in_transaction, 'Refusal fixture left H in a transaction.'
                assert not d.in_transaction, 'Refusal fixture left D in a transaction.'
            finally:
                # Cleanup never conceals the assertion above.
                if d.in_transaction:
                    d.rollback()
                if f.store.db.in_transaction:
                    f.store.db.rollback()


def state(f):
    """Only fixture SQLite files are read, never the store's held lock file."""
    result = []
    for db in (f.store.db, f.db):
        path = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
        result.append((Path(path).read_bytes(), tuple(db.iterdump()), db.total_changes, db.in_transaction))
    return tuple(result)


@contextmanager
def statements(f):
    observed = []
    for side, db in (('H', f.store.db), ('D', f.db)):
        db.set_trace_callback(lambda sql, side=side: observed.append((side, sql)))
    try:
        yield observed
    finally:
        f.store.db.set_trace_callback(None)
        f.db.set_trace_callback(None)


class SplitRefusalsTests(unittest.TestCase):
    def refused(self, action, expected=SplitNotReady):
        with self.assertRaises(expected) as caught:
            action()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(str(caught.exception), str(SplitNotReady()))
        return caught.exception

    def unchanged(self, f, before):
        self.assertEqual(state(f), before,
                         'A split refusal changed fixture bytes, records, counters or transaction ownership.')

    def test_submit_refuses_before_the_real_receipt_and_id_reads(self):
        with refusal_fixture() as f:
            before = state(f)
            with statements(f) as seen:
                self.refused(lambda: f.store.submit(f.row['agent'], 'A distinct fictional owner request.',
                    new_id(), f.agents, author='motet',
                    failure=dict(name='Fictional delivery', reason='A fictional not-submitted outcome.')),
                    messaging.MessagingError)
            self.assertEqual(seen, [], 'submit reached its real ID checks before refusing split mode.')
            self.unchanged(f, before)

    def test_save_without_commit_refuses_inside_the_callers_real_host_writer(self):
        with refusal_fixture() as f:
            row = copy.deepcopy(f.row)
            row.update(state='answered', reply='A distinct fictional answer.')
            with f.h:
                f.store.db.execute('BEGIN IMMEDIATE')
                try:
                    before = state(f)
                    with statements(f) as seen:
                        self.refused(lambda: f.store._save(row, commit=False))
                    self.assertEqual(seen, [], 'commit=False reached an actual row operation.')
                    self.unchanged(f, before)
                    self.assertTrue(f.store.db.in_transaction, 'The caller lost its H writer.')
                finally:
                    f.store.db.rollback()

    def test_owner_slots_refuses_before_entering_a_real_ordinary_row_write(self):
        with refusal_fixture() as f:
            row = copy.deepcopy(f.row)
            row.update(request_id=new_id(), question='A separately reserved fictional request.')
            before = state(f)
            entered = []
            def action():
                with f.store.reservation.owner_slots(f.now) as (_, proof):
                    entered.append(True)
                    f.store._write_request(row, proof)
            self.refused(action)
            self.assertEqual(entered, [], 'Split capacity reservation admitted an actual host write.')
            self.unchanged(f, before)

    def test_submit_control_refuses_before_the_real_control_lookup(self):
        with refusal_fixture() as f:
            before = state(f)
            with statements(f) as seen:
                self.refused(lambda: f.store.submit_control('interrupt', f.row['agent'], '',
                    new_id(), f.agents, author='owner'), messaging.MessagingError)
            self.assertEqual(seen, [], 'submit_control reached its actual retained-control lookup.')
            self.unchanged(f, before)

    def test_existing_control_keeps_replay_but_refuses_the_absence_check(self):
        def prepare(f):
            f.replay = f.store._existing_control('interrupt', f.row['agent'], '', f.control_id, 'owner')
        with refusal_fixture(region='U6-rows', prepare=prepare) as f:
            before = state(f)
            replay = f.store._existing_control('interrupt', f.row['agent'], '', f.control_id, 'owner')
            self.assertEqual(replay, f.replay, 'A retained control stopped replaying in split mode.')
            self.unchanged(f, before)
            with statements(f) as seen:
                self.refused(lambda: f.store._existing_control('interrupt', f.row['agent'], '', new_id(), 'owner'))
            self.assertTrue(any('SELECT data FROM controls WHERE id=' in sql for _, sql in seen),
                            'The actual retained-control lookup did not run.')
            self.assertFalse(any(sql.startswith('SELECT 1 FROM requests WHERE id=') for _, sql in seen),
                             'The unqualified request-absence read ran in split mode.')
            self.unchanged(f, before)

    def test_reconcile_keeps_its_real_reads_but_refuses_the_fulfilment_insert(self):
        with refusal_fixture(region='U6-rows') as f:
            self.assertEqual(f.store.db.execute('SELECT * FROM request_fulfillments').fetchall(), [])
            before = state(f)
            with f.h, f.d, statements(f) as seen:
                self.refused(f.store._reconcile_fulfillments)
            self.assertTrue(any('SELECT data FROM controls WHERE' in sql for _, sql in seen),
                            'The fulfilment read side was accidentally disabled.')
            self.assertFalse(any(sql.startswith('INSERT OR IGNORE INTO request_fulfillments') for _, sql in seen))
            self.unchanged(f, before)

    def managed_post(self, path, body):
        raw = json.dumps(body).encode('utf-8')
        return http_fixture.Handler(path, 'POST', raw,
            [('Content-Type', 'application/json'), ('Content-Length', str(len(raw)))])

    def check_managed_refusal(self, path, body):
        with refusal_fixture() as f:
            before = state(f)
            handler, manager = self.managed_post(path, body), managed_fixture.Manager()
            with statements(f) as seen:
                managed_claude_http.handle_http(handler, manager, 'fictional-key', 18801, f.store)
            self.assertEqual(handler.result[0], 503)
            self.assertEqual(handler.result[1]['error'],
                             dict(code='unavailable', message=str(SplitNotReady())))
            self.assertEqual(manager.calls, [])
            self.assertEqual(seen, [], 'The HTTP refusal reached its real owner-ID scans.')
            self.unchanged(f, before)

    def test_managed_permission_refuses_before_the_real_owner_id_check(self):
        self.check_managed_refusal(managed_fixture.RUN + '/permissions/' + managed_fixture.PERMISSION,
                                  dict(requestId=new_id(), decision='allow'))

    def test_managed_stop_refuses_before_the_real_owner_id_check(self):
        self.check_managed_refusal(managed_fixture.RUN + '/stop',
                                  dict(requestId=new_id(), agent='c:' + http_fixture.NATIVE))

    def prepare_unsent(self, f, *, record):
        f.unsent_id = new_id()
        f.unsent_decision = dict(kind='relay', agent=f.row['agent'], name='Fictional delivery',
                                 question='A fictional send that has not been submitted.', ordinary_send=True)
        f.store.claim_ask(f.unsent_id, 'Tell Fictional delivery to inspect the fictional parser.')
        f.store.decide_ask(f.unsent_id, f.unsent_decision)
        if record:
            server.officer_record_unsent(f.unsent_id, f.unsent_decision,
                                        messaging.MessageNotSubmitted(503, 'A fictional not-submitted outcome.'))
            f.retry_id = new_id()
            f.retry_decision = dict(f.unsent_decision, retry_from=f.unsent_id)
            f.store.claim_ask(f.retry_id, 'Try that fictional message again.')
            f.store.decide_ask(f.retry_id, f.retry_decision)
            self.assertEqual(server.officer_last_unsent(exclude=f.retry_id)['request_id'], f.unsent_id)

    def test_record_unsent_refuses_before_the_real_ask_read_and_write(self):
        with refusal_fixture(prepare=lambda f: self.prepare_unsent(f, record=False)) as f:
            before = state(f)
            with statements(f) as seen:
                self.refused(lambda: server.officer_record_unsent(f.unsent_id, f.unsent_decision,
                    messaging.MessageNotSubmitted(503, 'Another fictional not-submitted outcome.')),
                    messaging.MessagingError)
            self.assertEqual(seen, [], 'record_unsent reached the actual persisted ask.')
            self.unchanged(f, before)

    def test_retry_refuses_before_its_real_writer_or_source_consumption(self):
        with refusal_fixture(prepare=lambda f: self.prepare_unsent(f, record=True)) as f:
            before = state(f)
            entered = []
            def action():
                with server.officer_retry_admission(f.retry_id, f.retry_decision):
                    entered.append(True)
            with statements(f) as seen:
                self.refused(action, messaging.MessagingError)
            self.assertEqual(entered, [], 'The split retry entered its real source-consumption scope.')
            self.assertEqual(seen, [], 'The split retry opened its real host writer before refusal.')
            self.unchanged(f, before)


if __name__ == '__main__':
    unittest.main()
