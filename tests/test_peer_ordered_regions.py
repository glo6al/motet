"""Real bridge callers over fixture records; no provider program is launched."""
from contextlib import closing, contextmanager
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from duplum import peer_bridge as bridge, delivery_records
from duplum.storage_views import StorageViews

REGIONS = (
    ('R01', 'shared_get', 'shared'), ('R02', 'shared_list', 'shared'),
    ('R03', 'shared_duplicate', 'shared'), ('R04', 'shared_admit', None),
    ('R05', 'legacy_get', 'legacy'), ('R06', 'legacy_list', 'legacy'),
    ('R07', 'legacy_duplicate', 'legacy'), ('R08', 'legacy_final_duplicate', None),
    ('R09', 'legacy_admit', None),
)


class RankedLock:
    """Bounded fixture RLock; pure-D entries are allowed, D→first-H is not."""
    def __init__(self, name, rank, held, events, inner=None):
        self.name, self.rank, self.held, self.events = name, rank, held, events
        self.inner = threading.RLock() if inner is None else inner
        self.depths = {}
        self.attempt = None

    @property
    def depth(self):
        return self.depths.get(threading.get_ident(), 0)

    def acquire(self, blocking=True, timeout=-1):
        ident = threading.get_ident()
        current = self.held.setdefault(ident, {})
        if not self.depth and any(rank > self.rank for rank in current.values()):
            raise AssertionError('First H acquisition attempted beneath D.')
        if self.attempt is not None:
            self.attempt()
        bound = 3 if timeout < 0 else min(timeout, 3)
        acquired = self.inner.acquire(blocking, bound) if blocking else self.inner.acquire(False)
        if not acquired:
            raise AssertionError('Bounded peer-region lock wait expired.')
        self.depths[ident] = self.depth + 1
        current[self.name] = self.rank
        self.events.append(('enter', self.name))
        return True

    def release(self):
        ident = threading.get_ident()
        self.events.append(('exit', self.name))
        self.depths[ident] -= 1
        if not self.depths[ident]:
            del self.depths[ident]
            self.held[ident].pop(self.name)
        self.inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *error):
        self.release()
        return False


class Directory:
    """Prepared directory evidence; native preflight is a separate fixture seam."""
    def __init__(self, target):
        self.target = target

    def resolve(self, ident, revision, require_reachable=True):
        if (ident, revision) != (self.target['agent_id'], self.target['identity_revision']):
            raise bridge.PeerError(409, 'Fictional target changed.')
        return copy.deepcopy(self.target)


@contextmanager
def peer_fixture(split=False, seed=None):
    """Real schemas/writers, fictional off-lock native readiness evidence.

    Split fixtures clone the shared schema to isolate ordering and masked
    observations. They do not qualify the production layout or native namespace
    binding, nor an actual provider launch or two-file delivery completion.
    """
    with tempfile.TemporaryDirectory() as folder:
        root = Path(os.path.realpath(folder))
        sessions = root / 'sessions'
        sessions.mkdir()
        store = messaging.MessagingStore(str(root / 'host'), str(sessions))
        separate = None
        try:
            store.available = True
            store.codex_available = True
            project = str(root)
            def identity(name):
                return dict(path=str(root / (name + '.jsonl')), inode=1, device=1)
            principals = []
            with store.lock:
                for name in ('source', 'target'):
                    enrolled = bridge.enroll(store.db, 'Fictional ' + name, 'codex', str(uuid.uuid4()),
                                             project, identity(name))
                    principals.append(bridge.principal(store.db, enrolled['endpoint_id']))
                configured = bridge.initialize_service(store.db, {'providers': ['codex'], 'history_days': 'all'})
                auth = bridge.service_credential(store.db, configured['credential_id'])
            native = str(uuid.uuid4())
            target = dict(agent_id='x:' + native, native_id=native, provider='codex', name='Fictional target',
                project=project, project_id=bridge.digest(project.encode()), project_label='Fictional project',
                identity_revision=bridge.digest(native.encode()), capability='reachable', reason='',
                identity=identity('shared'))
            shared, legacy = store.shared, store.peers
            shared.directory = Directory(target)
            f = SimpleNamespace(root=root, store=store, shared=shared, legacy=legacy, auth=auth,
                sender=principals[0], recipient=principals[1], target=target,
                shared_id=str(uuid.uuid4()), legacy_id=str(uuid.uuid4()), text='Fictional question.',
                preflights=[], events=[], held={})
            def transport(value):
                item = value['identity']
                return dict(runtime='codex', path=item['path'], inode=item['inode'], device=item['device'],
                            cursor=0, current_turn='', bound_turn='', final='')
            def preflight(value, **kwargs):
                if hasattr(f, 'h'):
                    assert not f.h.depth and not f.d.depth, 'Native preparation moved under a region lock.'
                f.preflights.append(value.get('agent_id', value.get('id')))
                return transport(value)
            with patch.object(shared, '_preflight', side_effect=preflight), \
                    patch.object(legacy, '_preflight', side_effect=preflight):
                if seed == 'shared':
                    shared.send(auth, target['agent_id'], target['identity_revision'], f.text, f.shared_id)
                elif seed == 'legacy':
                    legacy.send(f.sender, f.recipient['id'], f.text, f.legacy_id)
                if split:
                    separate = sqlite3.connect(str(root / 'delivery.sqlite3'), timeout=.05, check_same_thread=False)
                    store.db.backup(separate)
                    with store.lock, store.db:
                        store.db.execute('DELETE FROM requests')
                f.db = separate if split else store.db
                f.db_path = root / 'delivery.sqlite3' if split else root / 'host' / 'officer-messages.sqlite3'
                f.h = RankedLock('H' if split else 'L', 1, f.held, f.events, store.lock)
                f.d = RankedLock('D', 2, f.held, f.events) if split else f.h
                f.views = (StorageViews.split(store.db, f.h, f.db, f.d) if split else
                           StorageViews.shared(store.db, f.h))
                with patch.object(store, 'lock', f.h), \
                        patch.object(type(store), '_storage_views', property(lambda instance: f.views)):
                    yield f
                    if f.db.in_transaction:
                        f.db.rollback()
                    if store.db.in_transaction:
                        store.db.rollback()
        finally:
            if separate is not None:
                separate.close()
            store.close()


def peer_action(f, name):
    """The same nine actual entry actions are reusable by private A/B oracles."""
    if name == 'shared_get':
        return lambda: f.shared.rpc(f.auth['id'], {'method': 'get_reply', 'params': {'request_id': f.shared_id}})
    if name == 'shared_list':
        return lambda: f.shared.rpc(f.auth['id'], {'method': 'list_requests', 'params': {}})
    if name in ('shared_duplicate', 'shared_admit'):
        return lambda: f.shared.send(f.auth, f.target['agent_id'], f.target['identity_revision'], f.text, f.shared_id)
    if name == 'legacy_get':
        return lambda: f.legacy.rpc(f.sender['id'], {'method': 'get_reply', 'params': {'request_id': f.legacy_id}})
    if name == 'legacy_list':
        return lambda: f.legacy.rpc(f.sender['id'], {'method': 'list_sent', 'params': {}})
    if name in ('legacy_duplicate', 'legacy_admit'):
        return lambda: f.legacy.send(f.sender, f.recipient['id'], f.text, f.legacy_id)
    if name == 'legacy_final_duplicate':
        def invoke():
            real = f.legacy._preflight
            inserted = []
            def competing(value, **kwargs):
                if not inserted:
                    inserted.append(True)
                    # A real admission in the existing off-lock interval,
                    # between the outer early lookup and its final writer.
                    with patch.object(f.legacy, '_preflight', side_effect=real):
                        f.legacy.send(f.sender, f.recipient['id'], f.text, f.legacy_id)
                return real(value, **kwargs)
            with patch.object(f.legacy, '_preflight', side_effect=competing):
                return f.legacy.send(f.sender, f.recipient['id'], f.text, f.legacy_id)
        return invoke
    raise ValueError(name)


class PeerOrderedRegionTests(unittest.TestCase):
    def test_all_nine_real_region_callbacks_are_host_first_on_two_files(self):
        for region, action, seed in REGIONS:
            with self.subTest(region=region), peer_fixture(True, seed) as f:
                payload = f.store._peer_payload
                callbacks = []
                def checked(ident):
                    self.assertGreater(f.h.depth, 0, region + ' callback lacks H.')
                    self.assertGreater(f.d.depth, 0, region + ' callback lacks D.')
                    callbacks.append((ident, f.db.in_transaction))
                    return payload(ident)
                with patch.object(f.store, '_peer_payload', side_effect=checked):
                    result = peer_action(f, action)()
                self.assertTrue(callbacks, region)
                if region in ('R04', 'R08'):
                    self.assertTrue(any(active for _, active in callbacks), region + ' did not reach the writer callback.')
                if region == 'R09':
                    self.assertTrue(all(not active for _, active in callbacks), 'Post-commit result moved into the writer.')
                self.assertIsInstance(result, (dict, list))
                self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                self.assertFalse(f.db.in_transaction or f.store.db.in_transaction)

    def test_shared_entrances_add_no_lock_acquisition_or_sql(self):
        for region, action, seed in REGIONS:
            with self.subTest(region=region), peer_fixture(False, seed) as f:
                kind = type(f.store.reservation)
                original = kind.host_scope
                entered = []
                statements = []
                f.db.set_trace_callback(statements.append)
                @contextmanager
                def observed(reservation):
                    before = list(f.events)
                    before_sql = list(statements)
                    with original(reservation):
                        self.assertEqual(f.events, before, 'The shared entrance acquired a lock.')
                        self.assertEqual(statements, before_sql, 'The shared entrance ran SQL.')
                        entered.append(region)
                        try:
                            yield
                        finally:
                            at_exit = list(f.events)
                            exit_sql = list(statements)
                    self.assertEqual(f.events, at_exit, 'The shared exit acquired or released a lock.')
                    self.assertEqual(statements, exit_sql, 'The shared exit ran SQL.')
                try:
                    with patch.object(kind, 'host_scope', observed):
                        peer_action(f, action)()
                finally:
                    f.db.set_trace_callback(None)
                self.assertTrue(entered)
                self.assertEqual(f.h.depth, 0)

    def test_split_rpc_masks_protected_delivery_body_and_releases_locks_on_original_error(self):
        for family, region in (('shared', 'shared_get'), ('legacy', 'legacy_get')):
            with self.subTest(family=family), peer_fixture(True, family) as f:
                table, column, ident = (('shared_bridge_requests', 'client_id', f.shared_id) if family == 'shared'
                                        else ('peer_requests', 'client_id', f.legacy_id))
                transport = f.db.execute('SELECT transport_id FROM ' + table + ' WHERE ' + column + '=?', (ident,)).fetchone()[0]
                hidden = '{"attachment_owner_version":1,"private":"Fictional protected body"}'
                with f.db:
                    f.db.execute('UPDATE requests SET data=? WHERE id=?', (hidden, transport))
                answer = peer_action(f, region)()
                self.assertEqual(answer['state'], 'unknown')
                self.assertNotIn('Fictional protected body', json.dumps(answer))
                self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                failure = sqlite3.OperationalError('Fictional protected reader failure.')
                with patch.object(f.store, '_peer_payload', side_effect=failure):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        peer_action(f, region)()
                self.assertIs(caught.exception, failure)
                self.assertEqual((f.h.depth, f.d.depth), (0, 0))

    def test_writer_regions_hold_host_through_actual_commit_rollback_and_lost_return(self):
        for family, action, table in (('shared', 'shared_admit', 'shared_bridge_requests'),
                                       ('legacy', 'legacy_admit', 'peer_requests')):
            for fault in ('normal', 'body', 'commit-before', 'commit-after'):
                with self.subTest(family=family, fault=fault), peer_fixture(True) as f:
                    failure = sqlite3.OperationalError('Fictional admission boundary failure.')
                    original_tx = bridge.transaction
                    operations = delivery_records.DeliveryRecords
                    real_commit, real_rollback = operations.peer_commit, operations.peer_rollback
                    real_insert = operations.insert_delivery_request
                    boundaries, exits = [], []
                    def locked():
                        self.assertGreater(f.h.depth, 0, 'H was released before the delivery boundary.')
                        self.assertGreater(f.d.depth, 0, 'D was released before its own boundary.')
                    @contextmanager
                    def transaction(db, lock=None):
                        self.assertIs(db, f.db)
                        self.assertGreater(f.h.depth, 0)
                        try:
                            with original_tx(db, lock):
                                yield
                        finally:
                            self.assertGreater(f.h.depth, 0, 'H did not span the original transaction exit.')
                            exits.append(db.in_transaction)
                    def commit(view):
                        locked()
                        boundaries.append('commit')
                        if fault == 'commit-before':
                            raise failure
                        result = real_commit(view)
                        if fault == 'commit-after':
                            raise failure
                        return result
                    def rollback(view):
                        locked()
                        boundaries.append('rollback')
                        return real_rollback(view)
                    def insert(view, ident, raw):
                        result = real_insert(view, ident, raw)
                        if fault == 'body':
                            raise failure
                        return result
                    with patch.object(bridge, 'transaction', transaction), \
                            patch.object(operations, 'peer_commit', commit), \
                            patch.object(operations, 'peer_rollback', rollback), \
                            patch.object(operations, 'insert_delivery_request', insert):
                        if fault == 'normal':
                            peer_action(f, action)()
                        else:
                            with self.assertRaises(sqlite3.OperationalError) as caught:
                                peer_action(f, action)()
                            self.assertIs(caught.exception, failure)
                    expected = ['commit'] if fault == 'normal' else (
                        ['rollback'] if fault == 'body' else ['commit', 'rollback'])
                    self.assertEqual(boundaries, expected)
                    self.assertEqual(exits, [False])
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                    with closing(sqlite3.connect(str(f.db_path), timeout=.05)) as observer:
                        retained = fault in ('normal', 'commit-after')
                        self.assertEqual(observer.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], int(retained))
                        self.assertEqual(observer.execute('SELECT COUNT(*) FROM requests').fetchone()[0], int(retained))
                    if fault == 'commit-after':
                        # A lost return resolves the original ID, not another admission.
                        duplicate = 'shared_duplicate' if family == 'shared' else 'legacy_duplicate'
                        peer_action(f, duplicate)()
                        self.assertEqual(f.db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], 1)

    def test_rpc_and_duplicate_send_parents_release_delivery_before_waiting_for_host(self):
        for family, actions in (('shared', ('shared_get', 'shared_duplicate')),
                                ('legacy', ('legacy_get', 'legacy_duplicate'))):
            with self.subTest(family=family), peer_fixture(True, family) as f:
                for action in actions:
                    for iteration in range(20):
                        with self.subTest(action=action, iteration=iteration):
                            self.waiting_parent(f, action)

    def waiting_parent(self, f, action):
        attempted, finished = threading.Event(), threading.Event()
        errors, results = [], []
        actor = [None]
        def before_host():
            if threading.current_thread() is actor[0] and not attempted.is_set():
                self.assertEqual(f.d.depth, 0, 'RPC kept D while asking for its first H.')
                attempted.set()
        def run():
            try:
                results.append(peer_action(f, action)())
            except BaseException as error:
                errors.append(error)
                attempted.set()
            finally:
                finished.set()
        thread = threading.Thread(target=run, daemon=True)
        actor[0] = thread
        f.h.attempt = before_host
        try:
            with f.h:
                thread.start()
                self.assertTrue(attempted.wait(3), 'RPC did not reach its bounded H wait.')
                self.assertFalse(finished.is_set())
                # Exact old deadlock shape: the host holder can still
                # take D while the RPC is waiting to enter H.
                with f.d:
                    self.assertGreater(f.d.depth, 0)
            thread.join(3)
        finally:
            f.h.attempt = None
            if thread.ident is not None:
                thread.join(3)
        self.assertFalse(thread.is_alive(), 'RPC did not finish after H was released.')
        self.assertEqual(errors, [], repr(errors))
        self.assertEqual(len(results), 1)

if __name__ == '__main__':
    unittest.main()
