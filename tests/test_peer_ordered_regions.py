"""Real bridge callers over fixture records; no provider program is launched."""
from contextlib import ExitStack, closing, contextmanager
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
from duplum import peer_bridge as bridge, delivery_records, owner_api, peer_lifecycle, owner_protocol, row_import
from split_fixture_support import split_partition
from duplum.storage_views import StorageViews

REGIONS = (
    ('R01', 'shared_get', 'shared'), ('R02', 'shared_list', 'shared'),
    ('R03', 'shared_duplicate', 'shared'), ('R04', 'shared_admit', None),
    ('R05', 'legacy_get', 'legacy'), ('R06', 'legacy_list', 'legacy'),
    ('R07', 'legacy_duplicate', 'legacy'), ('R08', 'legacy_final_duplicate', None),
    ('R09', 'legacy_admit', None),
)


@contextmanager
def bind_bridge_fixture_connections(store, db):
    """Rebind all three construction-time DB caches in split fixtures only."""
    cached = (store.mods, store.reply_delivery, store.shared.inbox)
    with ExitStack() as stack:
        for service in cached:
            stack.enter_context(patch.object(service, 'db', db))
            assert service.db is db, 'A cached bridge connection was not rebound.'
            assert service.store is store.bridge_host, 'A bridge fixture changed its host.'
        yield


@contextmanager
def require_idle_fixture_connections(*connections):
    """Fail before cleanup can conceal a pending H, D or attachment write."""
    failure = None
    try:
        yield
    except BaseException as error:
        failure = error
        raise
    finally:
        pending = [(name, db) for name, db in connections if db.in_transaction]
        try:
            if pending:
                raise AssertionError('Fixture left a transaction open: ' +
                                     ', '.join(name for name, _ in pending)) from failure
        finally:
            # Release handles even on failure; the assertion above stays visible.
            seen = set()
            for _, db in pending:
                if id(db) not in seen:
                    seen.add(id(db))
                    db.rollback()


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

    def current_thread_is_owned(self):
        return bool(self.depth)

    def _is_owned(self):
        return self.current_thread_is_owned()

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
            if not blocking:
                return False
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
                    owner_protocol.initialize(separate)
                    with separate:
                        separate.execute(row_import.HISTORICAL_SQL)
                    split_partition(store.db, separate)
                f.db = separate if split else store.db
                f.db_path = root / 'delivery.sqlite3' if split else root / 'host' / 'officer-messages.sqlite3'
                f.h = RankedLock('H' if split else 'L', 1, f.held, f.events, store.lock)
                f.d = RankedLock('D', 2, f.held, f.events) if split else f.h
                f.views = (StorageViews.split(store.db, f.h, f.db, f.d) if split else
                           StorageViews.shared(store.db, f.h))
                with patch.object(store, 'lock', f.h), \
                        patch.object(type(store), '_storage_views', property(lambda instance: f.views)), \
                        ExitStack() as bindings:
                    if split:
                        bindings.enter_context(bind_bridge_fixture_connections(store, f.db))
                    with require_idle_fixture_connections(('H', store.db), ('D', f.db)):
                        yield f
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
    def capacity_action(self, f, family):
        """A fresh real send to the seeded recipient must be refused, not replayed."""
        def invoke():
            ident = str(uuid.uuid4())
            try:
                if family == 'shared':
                    f.shared.send(f.auth, f.target['agent_id'], f.target['identity_revision'], f.text, ident)
                else:
                    f.legacy.send(f.sender, f.recipient['id'], f.text, ident)
            except bridge.PeerError as error:
                self.assertEqual(error.status, 429)
                self.assertTrue(str(error).endswith('The new request was not accepted.'))
                return {'status': error.status, 'reason': str(error)}
            self.fail('A fresh send bypassed the existing recipient reservation.')
        return invoke

    def test_real_capacity_refusals_and_nested_owner_reads_hold_both_locks_on_two_files(self):
        expected = {
            'shared': {'reserved': [], 'submitted': ['held'], 'uncertain': ['held', 'release']},
            'legacy': {'reserved': ['held'], 'submitted': ['held'], 'uncertain': ['release', 'held']},
        }
        for family in ('shared', 'legacy'):
            with self.subTest(family=family), peer_fixture(True, family) as f:
                table, client = (('shared_bridge_requests', f.shared_id) if family == 'shared'
                                 else ('peer_requests', f.legacy_id))
                tid = f.db.execute('SELECT transport_id FROM ' + table + ' WHERE client_id=?', (client,)).fetchone()[0]
                row = json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone()[0])
                operations = delivery_records.DeliveryRecords._borrowed(f.db)
                for state in ('reserved', 'submitted', 'uncertain'):
                    with self.subTest(state=state):
                        if state != 'reserved':
                            # Named writers and the real reducer preserve the
                            # original admission and its recipient identity.
                            with f.h, f.d, f.db:
                                launch = operations.shared_set_launched if family == 'shared' else operations.peer_set_launched
                                launch(row['created'], tid)
                                row.update(launched=True, state='queued' if state == 'submitted' else 'unknown')
                                operations.update_delivery_request(json.dumps(row), tid)
                                peer_lifecycle.reconcile(f.db, row)
                        self.assertEqual(peer_lifecycle.get(f.db, tid)['execution'], state)
                        before = f.store.db.total_changes, f.db.total_changes
                        original_payload = f.store._peer_payload
                        original_held, original_release = owner_api.held_acceptance, owner_api.release_eligible
                        nested, bodies = [], []
                        def locked():
                            self.assertGreater(f.h.depth, 0, 'Capacity inspection lacks H.')
                            self.assertGreater(f.d.depth, 0, 'Capacity inspection lacks D.')
                            self.assertTrue(f.db.in_transaction, 'Capacity inspection left the admission transaction.')
                        def payload(ident):
                            locked()
                            bodies.append(ident)
                            return original_payload(ident)
                        def held(store, ident):
                            locked()
                            self.assertEqual(ident, tid)
                            nested.append('held')
                            start = len(bodies)
                            result = original_held(store, ident)
                            self.assertEqual(bodies[start:], [tid], 'R11 skipped its real protected row read.')
                            return result
                        def release(store, ident):
                            locked()
                            self.assertEqual(ident, tid)
                            nested.append('release')
                            start = len(bodies)
                            result = original_release(store, ident)
                            self.assertEqual(bodies[start:], [tid], 'R12 skipped its real protected row read.')
                            return result
                        with patch.object(f.store, '_peer_payload', side_effect=payload), \
                                patch.object(owner_api, 'held_acceptance', side_effect=held), \
                                patch.object(owner_api, 'release_eligible', side_effect=release):
                            result = self.capacity_action(f, family)()
                        self.assertEqual(result['status'], 429)
                        self.assertEqual(nested, expected[family][state])
                        self.assertIn(tid, bodies)
                        self.assertEqual((f.store.db.total_changes, f.db.total_changes), before)
                        self.assertEqual(f.db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], 1)
                        self.assertEqual(f.db.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 1)
                        self.assertFalse(f.db.in_transaction or f.store.db.in_transaction)
                        self.assertEqual((f.h.depth, f.d.depth), (0, 0))

    def test_every_region_completes_the_exact_host_first_interleaving_twenty_times(self):
        scenarios = (
            ('R01', 'shared_get', 'shared', 'first'), ('R02', 'shared_list', 'shared', 'first'),
            ('R03', 'shared_duplicate', 'shared', 'first'), ('R04', 'capacity', 'shared', 'shared_preflight'),
            ('R05', 'legacy_get', 'legacy', 'first'), ('R06', 'legacy_list', 'legacy', 'first'),
            ('R07', 'legacy_duplicate', 'legacy', 'first'), ('R08', 'capacity', 'legacy', 'legacy_preflight'),
            ('R09', 'legacy_admit', None, 'after_legacy_commit'),
        )
        for region, action, seed, stage in scenarios:
            with self.subTest(region=region), peer_fixture(True, seed) as f:
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        if region == 'R09':
                            # Each trial reaches the short post-commit entrance,
                            # rather than replaying the preceding admission.
                            with f.h, f.d, f.db:
                                for table in ('peer_execution_events', 'peer_execution', 'peer_requests', 'requests'):
                                    f.db.execute('DELETE FROM ' + table)
                            f.legacy_id = str(uuid.uuid4())
                        invoke = self.capacity_action(f, seed) if action == 'capacity' else peer_action(f, action)
                        self.targeted_waiting_parent(f, invoke, stage)

    def targeted_waiting_parent(self, f, invoke, stage):
        ready, proceed, attempted, finished = (threading.Event() for _ in range(4))
        armed = threading.Event()
        errors, results, actor, exits = [], [], [None], []
        service = type(f.store.reservation)
        original_scope = service.host_scope
        adapter = f.shared if stage == 'shared_preflight' else f.legacy
        original_preflight = adapter._preflight
        def pause():
            self.assertEqual((f.h.depth, f.d.depth), (0, 0), 'The target pause still holds a region lock.')
            self.assertFalse(f.db.in_transaction, 'The target pause still holds a transaction.')
            ready.set()
            self.assertTrue(proceed.wait(3), 'Target region did not receive its bounded start signal.')
        @contextmanager
        def observed_scope(reservation):
            with original_scope(reservation):
                yield
            if threading.current_thread() is actor[0] and stage == 'after_legacy_commit':
                exits.append(len(exits) + 1)
                if len(exits) == 2:
                    # The original R08 transaction and H context have both
                    # exited. The next region is R09's result read.
                    pause()
        def preflight(value, **kwargs):
            result = original_preflight(value, **kwargs)
            target = (stage == 'shared_preflight' and value.get('agent_id') == f.target['agent_id']
                      or stage == 'legacy_preflight' and value.get('id') == f.recipient['id'])
            if target and threading.current_thread() is actor[0]:
                # Pause after the real off-lock preparation, independently of
                # whether the final writer's entrance is present.
                pause()
            return result
        def before_host():
            if threading.current_thread() is actor[0] and armed.is_set() and not attempted.is_set():
                self.assertEqual(f.d.depth, 0, 'Target region kept D while asking for its first H.')
                attempted.set()
        def run():
            try:
                if stage == 'first':
                    pause()
                results.append(invoke())
            except BaseException as error:
                errors.append(error)
                ready.set()
                attempted.set()
            finally:
                finished.set()
        thread = threading.Thread(target=run, daemon=True)
        actor[0] = thread
        f.h.attempt = before_host
        with patch.object(service, 'host_scope', observed_scope), \
                patch.object(adapter, '_preflight', side_effect=preflight):
            try:
                thread.start()
                self.assertTrue(ready.wait(3), 'Target region did not reach its bounded entrance.')
                with f.h:
                    armed.set()
                    proceed.set()
                    self.assertTrue(attempted.wait(3), 'Target region did not reach its bounded H wait.')
                    self.assertFalse(finished.is_set())
                    # Exact former hang: H is held, the target waits for H,
                    # and this holder must still be able to acquire D.
                    with f.d:
                        self.assertGreater(f.d.depth, 0)
                thread.join(3)
            finally:
                proceed.set()
                f.h.attempt = None
                if thread.ident is not None:
                    thread.join(3)
        self.assertFalse(thread.is_alive(), 'Target region did not finish after H was released.')
        self.assertEqual(errors, [], repr(errors))
        self.assertEqual(len(results), 1)
        if stage == 'after_legacy_commit':
            self.assertEqual(exits, [1, 2, 3])
        self.assertEqual((f.h.depth, f.d.depth), (0, 0))
        self.assertFalse(f.db.in_transaction or f.store.db.in_transaction)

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
