"""Real worker callers over explicit fixture views; no provider is launched.

The uninstrumented shared worker fixture retains the production descriptor,
factories and constructed adapters. The separately labelled W01 regression
reuses the explicit legacy-adapter Antigravity fixture. Split mode qualifies caller order and refusals, not physical delivery
routing or an independently accepted delivery commit.
"""
from contextlib import ExitStack, closing, contextmanager
import copy
import inspect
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
import officer_wake as wake
import server
import test_antigravity_ordered_regions as ag
import test_peer_ordered_regions as peers
from duplum.storage_views import StorageViews

WORKER_REGIONS = ('W02', 'W03', 'W04', 'W05', 'W07', 'W08', 'W11', 'W12', 'W13', 'U1', 'U2', 'U4', 'U6-rows', 'U6-launches')


@contextmanager
def worker_fixture(split=False, region='W02', *, instrument=True, enrollment=False, known_unsafe=False):
    """The shared oracle may set instrument=False for the actual RLock.

    Detached send/poll are declared transport seams; the row is built and saved
    by the real store. No patch changes a default storage descriptor or factory.
    """
    with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
        root = Path(os.path.realpath(folder)); sessions = root / 'sessions'; sessions.mkdir(exist_ok=True)
        now = 2_000_000_000.25
        stack.enter_context(patch('time.time', return_value=now))
        store = stack.enter_context(closing(messaging.MessagingStore(str(root / 'host'), str(sessions))))
        store.available, store.codex_available = True, True
        ident, native_id = str(uuid.uuid4()), str(uuid.uuid4())
        path = sessions / ('rollout-' + native_id + '.jsonl')
        path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': native_id, 'cwd': str(root), 'source': 'vscode'}}) + '\n', encoding='utf-8')
        st = path.stat(); agent = 'x:' + native_id
        agents = {agent: dict(runtime='Codex', name='Fictional delivery', cwd=str(root))}
        question = 'Pause your work.' if region.startswith('U6') else 'Describe the fictional parser.'
        row = store._queue_row(agent, agents, ident, question, 'Fictional delivery',
            now - 2, [], 'owner', transport=dict(runtime='codex', path=str(path), inode=st.st_ino,
            device=st.st_dev, cursor=st.st_size, current_turn='', bound_turn='', final=''))
        if region not in ('W03', 'W04'):
            row.update(state='queued', launched=True)
        if region == 'W03':
            row['directory_revision'] = 'fictional-pin'
        store._save(row)
        enrolled_agents, registration = {}, None
        if enrollment:
            # These are the real current plugin writers, before the fixture
            # copies H into D. No HTTP helper or hand-written enrollment row.
            claude_id = str(uuid.uuid4()); claude_agent = 'c:' + claude_id
            enrolled_agents[claude_agent] = dict(runtime='Claude', name='Fictional local chat', cwd=str(root))
            setup = store.mods.setup_code(19001, True)
            grant = store.mods.call('setup', dict(code=setup['pair_code']), port=19001)
            client_id = str(uuid.uuid4())
            registration = store.mods.call('register', dict(native_id=claude_id, project=str(root),
                client_id=client_id, connection_seq=1, peer_protocol=1,
                lifecycle_protocol=2), grant['grant'], enrolled_agents)
        raw = store.db; d = raw
        if split:
            d = stack.enter_context(closing(sqlite3.connect(str(root / 'delivery.sqlite3'), timeout=.05, check_same_thread=False)))
            raw.backup(d)
        f = SimpleNamespace(root=root, store=store, db=d, row=copy.deepcopy(row), agents=agents,
            ident=ident, region=region, events=[], held={}, detached=[], restore_lock=store.lock,
            now=now, enrolled_agents=enrolled_agents, registration=registration,
            claude_client=client_id if enrollment else None)
        if instrument:
            f.h = peers.RankedLock('H' if split else 'L', 1, f.held, f.events, store.lock)
            f.d = peers.RankedLock('D', 2, f.held, f.events) if split else f.h
            stack.enter_context(patch.object(store, 'lock', f.h))
        else:
            f.h, f.d = store.lock, store.lock
        if split:
            if not instrument:
                raise ValueError('Split order fixtures require ranked locks.')
            f.views = StorageViews.split(raw, f.h, d, f.d)
            stack.enter_context(patch.object(type(store), '_storage_views', property(lambda owner: f.views)))
            # These three objects cache the connection at construction. Every
            # other listed bridge object resolves it through BridgeHost. These
            # are fixture bindings, never activated product request routing.
            for component in (store.mods, store.reply_delivery, store.shared.inbox):
                stack.enter_context(patch.object(component, 'db', d))
        components = dict(mods=store.mods, reply_delivery=store.reply_delivery,
            inbox=store.shared.inbox, codex=store.codex, peers=store.peers,
            shared=store.shared, antigravity=store.antigravity)
        cached = {name for name, component in components.items()
                  if any(key in vars(component) for key in ('db', 'conn', 'connection'))}
        assert cached == {'mods', 'reply_delivery', 'inbox'}, 'Bridge connection-cache census changed.'
        for name, component in components.items():
            assert component.store is store.bridge_host, name
            assert component.store.db is d, name
            assert component.store.lock is f.d, name
            if name in cached:
                assert component.db is d, name
        f.bridge_components = components
        f.service = SimpleNamespace()
        if instrument:
            f.service._delivery_scope = store._worker_delivery_scope
        stack.enter_context(patch.object(messaging, 'codex_records_checkable', return_value=True))
        def depths():
            return (f.h.depth, f.d.depth) if instrument else (None, None)
        def send(value, **kwargs):
            f.detached.append(('send', depths()))
            return 'queued', ''
        def poll(value):
            f.detached.append(('poll', depths()))
            if region == 'W07':
                value.update(state='answered', reply='The fictional parser passed.', error='')
        def target(*args, **kwargs):
            f.detached.append(('target', depths()))
            raise messaging.MessagingError(409, 'The fictional target changed.')
        stack.enter_context(patch.object(store, '_send', send))
        stack.enter_context(patch.object(store, '_poll', poll))
        if region == 'W03':
            stack.enter_context(patch.object(store, 'directory_owner_target', target))
        initial = raw.execute('SELECT id,data FROM requests').fetchall()
        def restore():
            for db, lock in ((raw, f.h), (d, f.d)) if split else ((raw, f.h),):
                with lock, db:
                    db.execute('DELETE FROM requests'); db.executemany('INSERT INTO requests VALUES (?,?)', initial)
            f.detached.clear(); f.events.clear()
        f.restore = restore
        if region == 'W11':
            f.action = lambda: store._worker_current(copy.deepcopy(f.row))
        elif region == 'U1':
            stack.enter_context(patch.object(server, 'AGENTS', enrolled_agents))
            stack.enter_context(patch.object(server, 'codex_desktop_running', return_value=False))
            f.action = lambda: server.shared_directory_snapshot(store)
        elif region == 'U2':
            f.action = lambda: store.submit(agent, 'A distinct fictional refusal.', str(uuid.uuid4()), agents,
                author='motet', failure=dict(name='Fictional delivery', reason='Fictional not-submitted refusal.'))
        elif region == 'U4':
            store.available, store.codex_available, store.reason = False, False, messaging.CODEX_NEEDS_MAC
            f.action = store.snapshot
        else:
            f.action = store.tick
        if region.startswith('U6'):
            if split:
                # Build the kept control with today's shared writer before the
                # explicit split binding exercises its until-5c refusal.
                with patch.object(type(store), '_storage_views',
                        property(lambda owner: StorageViews.shared(raw, f.h))):
                    seed_fulfillment(f, now)
            else:
                seed_fulfillment(f, now)
        try:
            yield f
        finally:
            try:
                # A normal qualification may not hide an unsettled connection.
                # Only the explicit 5b known-unsafe regression permits H here.
                assert known_unsafe or not raw.in_transaction, 'The worker fixture left H in a transaction.'
                assert d is raw or not d.in_transaction, 'The worker fixture left D in a transaction.'
            finally:
                if d.in_transaction: d.rollback()
                if raw.in_transaction: raw.rollback()


def plugin_request(f, *, state='sending', launched=False):
    """Real row builder/writer, deliberately retaining today's H request owner."""
    if not f.registration or len(f.enrolled_agents) != 1:
        raise AssertionError('The real plugin fixture has no unique enrollment.')
    agent, item = next(iter(f.enrolled_agents.items()))
    with f.h, f.d:
        entry = f.store.mods.active_entry(agent)
        ident = str(uuid.uuid4())
        row = f.store._queue_row(agent, f.enrolled_agents, ident, 'Describe the fictional plugin result.',
            item['name'], f.now - 5, [], 'owner', transport=dict(runtime='claude',
            transport=messaging.claude_mod.TRANSPORT, mod_enrollment=entry['id'], mod_project=str(f.root)))
        row.update(state=state, launched=launched)
        f.store._save(row)
    def claim():
        return f.store.mods.poll_call(dict(generation=f.registration['generation'], native_id=agent[2:],
            project=str(f.root), accept=True, client_id=f.claude_client),
            f.registration['token'], f.enrolled_agents)['claim']
    return SimpleNamespace(ident=ident, row=row, entry=entry, claim=claim)


def committed_plugin_row(f, ident):
    path = Path(f.store.state_dir) / 'officer-messages.sqlite3'
    with closing(sqlite3.connect(str(path), timeout=.05)) as other:
        return json.loads(other.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])


def seed_fulfillment(f, now):
    """Actual ask/control builders with a declared local desktop-result seam."""
    store, agent = f.store, f.row['agent']
    with patch.object(messaging.time, 'time', return_value=now - 4):
        store.claim_ask(f.ident, 'tell Fictional delivery to pause its work')
    store.decide_ask(f.ident, dict(kind='relay', agent=agent, question=f.row['question']))
    turn = str(uuid.uuid4()); path = Path(f.row['path'])
    with path.open('a', encoding='utf-8') as output:
        output.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': turn}}) + '\n')
    st = path.stat()
    transcript = dict(path=str(path), inode=st.st_ino, device=st.st_dev, size=st.st_size, mtime_ns=st.st_mtime_ns)
    def prepared(*args, **kwargs):
        return turn, str(f.root), dict(transcript)
    def metadata(*args, **kwargs):
        return path.stat()
    with patch.object(messaging.sys, 'platform', 'darwin'), \
            patch.object(store, '_control_target', prepared), patch.object(store, '_metadata', metadata), \
            patch.object(messaging.time, 'time', return_value=now - 1):
        control = store.submit_control('interrupt', agent, '', str(uuid.uuid4()), f.agents,
                                       author='owner', execute=lambda *args, **kwargs: {'state': 'interrupted'})
    f.control_id, f.control_transcript, f.control_turn = control['request_id'], transcript, turn
    with store.db:
        store.db.execute('DELETE FROM request_fulfillments')
    restore = f.restore
    def restore_all():
        restore()
        with store.lock, store.db:
            store.db.execute('DELETE FROM request_fulfillments')
    f.restore = restore_all
    def reconcile():
        with store.lock, store.db:
            store._reconcile_fulfillments()
    f.action = reconcile



@contextmanager
def worker_probe(f, callback):
    direct = None
    if f.region in ('W02', 'U1'):
        target, name = f.store.mods, 'maintain'
    elif f.region in ('W03', 'W04', 'W07'):
        target, name = f.store, '_save'
    elif f.region in ('W05', 'W11'):
        target, name = f.store, '_attachment_reserved'
        if f.region == 'W05':
            direct = type(f.store).tick.__code__
    elif f.region == 'W08':
        target, name = f.store.peers, 'reconcile'
    elif f.region == 'W12':
        target, name = f.store, '_hold_pruned_codex'
    elif f.region == 'W13':
        target, name = f.store, '_peer_capture_safe'
    elif f.region == 'U2':
        target, name = f.store, '_prune'
    elif f.region == 'U4':
        target, name = messaging.peer_admin, 'claude_setup_present'
    elif f.region == 'U6-rows':
        target, name = f.store, '_rows'
    elif f.region == 'U6-launches':
        target, name = messaging.peer_admin, 'launches'
    else:
        raise AssertionError(f.region)
    original, seen = getattr(target, name), []
    def observed(*args, **kwargs):
        caller = inspect.currentframe().f_back
        selected = direct is None or caller.f_code is direct
        if selected:
            seen.append(True)
            if len(seen) == 1:
                callback()
        return original(*args, **kwargs)
    with patch.object(target, name, observed):
        yield seen
    if not seen:
        raise AssertionError('The selected real worker region was not reached.')


class WorkerOrderTests(unittest.TestCase):
    locked = ag.AntigravityOrderTests.locked
    clean = ag.AntigravityOrderTests.clean
    require_factory = ag.AntigravityOrderTests.require_factory
    def host_first(self, f):
        return ag.AntigravityOrderTests.host_first(self, f, worker_probe)
    def actor_first(self, f, probe=worker_probe):
        return ag.AntigravityOrderTests.actor_first(self, f, probe)

    def test_all_split_fixture_delivery_objects_use_the_delivery_connection(self):
        for name, make in (('worker', lambda: worker_fixture(True)),
                           ('peer', lambda: peers.peer_fixture(True)),
                           ('antigravity', lambda: ag.antigravity_fixture(True))):
            with self.subTest(fixture=name), make() as f:
                for component in (f.store.mods, f.store.reply_delivery, f.store.shared.inbox):
                    self.assertIs(component.db, f.db)
                    self.assertIs(component.store, f.store.bridge_host)
                    self.assertIs(component.store.db, f.db)
                    self.assertIs(component.store.lock, f.d)
                self.clean(f)

    def test_worker_fixture_rejects_unfinished_transactions_before_cleanup(self):
        for side in ('H', 'D'):
            with self.subTest(side=side), self.assertRaisesRegex(
                    AssertionError, 'The worker fixture left ' + side + ' in a transaction'):
                with worker_fixture(True) as f:
                    db = f.store.db if side == 'H' else f.db
                    db.execute('CREATE TABLE fictional_unfinished_probe (value INTEGER)')
                    db.execute('INSERT INTO fictional_unfinished_probe VALUES (1)')
                    self.assertTrue(db.in_transaction)

    def test_shared_fixture_exit_check_reports_and_then_undoes_unfinished_writes(self):
        for side in ('H', 'D', 'A'):
            with self.subTest(side=side), closing(sqlite3.connect(':memory:')) as db:
                db.execute('CREATE TABLE fictional_unfinished_probe (value INTEGER)')
                with self.assertRaisesRegex(AssertionError, 'Fixture left a transaction open: ' + side):
                    with peers.require_idle_fixture_connections((side, db)):
                        db.execute('INSERT INTO fictional_unfinished_probe VALUES (1)')
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute('SELECT value FROM fictional_unfinished_probe').fetchall(), [])

    def test_known_split_claim_leaves_host_pending_and_can_be_handed_out_twice_until_5b(self):
        # Deliberately pins an unsafe state, not an expectedFailure that could
        # silently pass. Slice 5b must replace these assertions with its repair.
        for split in (False, True):
            with self.subTest(split=split), worker_fixture(split, enrollment=True,
                                                          known_unsafe=split) as f:
                request = plugin_request(f)
                first = request.claim()
                self.assertEqual(first['request_id'], request.ident)
                self.assertEqual(f.store.db.in_transaction, split,
                                 'The known pending-H claim state changed; qualify the 5b repair deliberately.')
                self.assertFalse(f.db.in_transaction)
                disk = committed_plugin_row(f, request.ident)
                self.assertEqual(disk['launched'], not split)
                if split:
                    with patch.object(wake.sys, 'platform', 'darwin'), \
                            self.assertRaisesRegex(RuntimeError, 'Unexpected existing peer transaction'):
                        wake.tick(f.store)
                with f.h:
                    f.store.db.rollback()
                second = request.claim()
                if split:
                    self.assertEqual(second['request_id'], request.ident,
                                     'The known second handout changed; qualify the 5b repair deliberately.')
                    self.assertTrue(f.store.db.in_transaction)
                else:
                    self.assertIsNone(second)
                    self.clean(f)

    def test_known_split_maintenance_loses_host_update_after_delivery_commit_until_5b(self):
        # Both real fault sites leave D's generation retired but undo H's row.
        # This is an activation blocker, not a qualified two-file maintenance.
        for split in (False, True):
            for site in ('cleanup', 'readiness'):
                with self.subTest(split=split, site=site), worker_fixture(split, enrollment=True) as f:
                    request = plugin_request(f, state='queued', launched=True)
                    with f.h, f.d, f.db:
                        f.db.execute('UPDATE claude_mod_enrollments SET last_seen=? WHERE id=?',
                                     (f.now - messaging.claude_mod.LEASE - 60, request.entry['id']))
                    fault = sqlite3.OperationalError('Fictional transient maintenance interruption.')
                    if site == 'cleanup':
                        action = f.store.tick
                        with patch.object(messaging.peer_inbox, 'cleanup', side_effect=fault):
                            action()
                    else:
                        action = lambda: server.shared_directory_snapshot(f.store)
                        with patch.object(server, 'AGENTS', f.enrolled_agents), \
                                patch.object(server, 'codex_desktop_running', return_value=False), \
                                patch.object(f.store.mods, 'get', side_effect=fault), \
                                self.assertRaises(sqlite3.OperationalError) as caught:
                            action()
                        self.assertIs(caught.exception, fault)
                    self.assertEqual(committed_plugin_row(f, request.ident)['state'], 'queued')
                    generation = f.db.execute('SELECT generation FROM claude_mod_enrollments WHERE id=?',
                                              (request.entry['id'],)).fetchone()[0]
                    self.assertEqual(generation is None, split)
                    self.clean(f)
                    with patch.object(server, 'AGENTS', f.enrolled_agents), \
                            patch.object(server, 'codex_desktop_running', return_value=False):
                        action()
                        action()
                    saved = committed_plugin_row(f, request.ident)
                    self.assertEqual(saved['state'], 'queued' if split else 'unknown',
                                     'The known half-applied maintenance changed; qualify the 5b repair deliberately.')
                    self.assertEqual(saved['error'], '' if split else
                                     'The Claude mod disconnected. Delivery is unknown; nothing was resubmitted.')
                    with patch('time.time', return_value=f.now + messaging.claude_mod.TTL + 10):
                        f.store.tick()
                    saved = committed_plugin_row(f, request.ident)
                    self.assertEqual(saved['state'], 'expired' if split else 'unknown')
                    self.assertEqual(saved['error'],
                                     'No matching reply yet. Native input may still run; Motet will not resubmit.'
                                     if split else 'The Claude mod disconnected. Delivery is unknown; nothing was resubmitted.')
                    self.clean(f)

    def assert_split_refused_until_5c(self, f):
        connections = (f.store.db, f.db)
        before = [(tuple(db.iterdump()), db.total_changes, db.in_transaction) for db in connections]
        with self.assertRaises((messaging.MessagingError, messaging.SplitNotReady)) as refusal:
            f.action()
        self.assertEqual(refusal.exception.status, 503)
        self.assertEqual(str(refusal.exception), str(messaging.SplitNotReady()))
        self.assertEqual([(tuple(db.iterdump()), db.total_changes, db.in_transaction) for db in connections], before)

    def test_each_real_worker_region_keeps_the_declared_order(self):
        for split in (False, True):
            for region in WORKER_REGIONS:
                with self.subTest(split=split, region=region), worker_fixture(split, region) as f:
                    if split and region in ('U2', 'U6-rows', 'U6-launches'):
                        self.assert_split_refused_until_5c(f)
                        self.clean(f)
                        continue
                    seen = []
                    with worker_probe(f, lambda: (self.locked(f), seen.append(True))):
                        f.action()
                    self.assertEqual(seen, [True])
                    self.assertTrue(all(depth == (0, 0) for _, depth in f.detached), f.detached)
                    self.clean(f)

    def test_every_worker_region_has_twenty_trials_in_both_barrier_schedules(self):
        for region in WORKER_REGIONS:
            with self.subTest(region=region), worker_fixture(True, region) as f:
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        if region in ('U2', 'U6-rows', 'U6-launches'):
                            f.restore(); self.assert_split_refused_until_5c(f)
                        else:
                            f.restore(); self.host_first(f)
                            f.restore(); self.actor_first(f)
                self.clean(f)

    def test_actual_worker_calls_antigravity_without_an_outer_scope(self):
        with ag.antigravity_fixture(True, 'AG07') as f:
            original, entry = f.service.tick, []
            def tick():
                entry.append((f.h.depth, f.d.depth))
                if entry[-1] != (0, 0):
                    raise messaging.RequestStorageError('Fictional forbidden outer worker scope.')
                return original()
            with patch.object(f.service, 'tick', tick):
                f.store.tick()
            self.assertEqual(entry, [(0, 0)], 'W01 must not lock the whole Antigravity tick.')
            self.clean(f)

    def test_split_maintenance_settles_only_delivery_and_shared_scope_is_inert(self):
        for split in (False, True):
            for failure in (False, True):
                with self.subTest(split=split, failure=failure), worker_fixture(split) as f:
                    for db in (f.store.db, f.db) if split else (f.db,):
                        db.execute('CREATE TABLE fictional_maintenance_probe (value TEXT)'); db.commit()
                    hpath = Path(f.store.state_dir) / 'officer-messages.sqlite3'
                    dpath = f.root / 'delivery.sqlite3' if split else hpath
                    def read(path):
                        with closing(sqlite3.connect(str(path), timeout=.05)) as observer:
                            return observer.execute('SELECT value FROM fictional_maintenance_probe').fetchall()
                    error = RuntimeError('Fictional maintenance boundary interruption.')
                    with f.store._worker_delivery_scope(), f.store.lock:
                        f.store.db.execute("INSERT INTO fictional_maintenance_probe VALUES ('host pending')")
                        if split:
                            self.assertEqual(read(hpath), [])
                        try:
                            with f.store._worker_maintenance_scope():
                                f.db.execute("INSERT INTO fictional_maintenance_probe VALUES ('delivery pending')")
                                self.assertEqual(read(dpath), [])
                                if failure:
                                    raise error
                        except RuntimeError as caught:
                            self.assertIs(caught, error)
                        if split:
                            self.assertEqual(read(dpath), [] if failure else [('delivery pending',)])
                            self.assertTrue(f.store.db.in_transaction)
                            self.assertEqual(read(hpath), [])
                            self.assertFalse(f.db.in_transaction)
                        else:
                            # Shared helper must neither commit nor roll back
                            # the original caller's still-pending transaction.
                            self.assertTrue(f.store.db.in_transaction)
                            self.assertEqual(read(hpath), [])
                        f.store.db.rollback()
                    self.clean(f)

    def test_shared_worker_factories_add_no_acquisition_statement_or_connection_context(self):
        with worker_fixture(False) as f:
            statements = []
            f.store.db.set_trace_callback(statements.append)
            try:
                before = list(f.events)
                with f.store._worker_delivery_scope(), f.store._worker_maintenance_scope():
                    self.assertEqual((f.events, statements), (before, []))
                self.assertEqual((f.events, statements), (before, []))
            finally:
                f.store.db.set_trace_callback(None)
            self.clean(f)


    def test_transient_worker_rollbacks_touch_only_the_real_host_connection(self):
        for region in ('W06', 'W09'):
            with self.subTest(region=region), worker_fixture(True, 'W05') as f:
                raw = f.store.db
                for db in (raw, f.db):
                    db.execute('CREATE TABLE fictional_rollback_probe (value TEXT)'); db.commit()
                observed, waits = [], []
                class EndRollback(RuntimeError):
                    pass
                class HostConnection:
                    def __getattr__(self, name):
                        return getattr(raw, name)
                    def __enter__(self):
                        raw.__enter__(); return self
                    def __exit__(self, *error):
                        return raw.__exit__(*error)
                    def rollback(self):
                        raw.rollback()
                        observed.append((f.h.depth > 0, f.d.depth, raw.in_transaction,
                                         f.db.in_transaction,
                                         f.db.execute('SELECT value FROM fictional_rollback_probe').fetchall()))
                        if region == 'W06':
                            raise EndRollback('The real H rollback was observed.')
                        f.store.stop.set()
                def fail(*args, **kwargs):
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                    with f.h:
                        raw.execute("INSERT INTO fictional_rollback_probe VALUES ('host pending')")
                    with f.d:
                        f.db.execute("INSERT INTO fictional_rollback_probe VALUES ('delivery pending')")
                    raise sqlite3.OperationalError('Fictional transient transport failure.')
                original_wait = f.store.stop.wait
                def wait(timeout):
                    waits.append((timeout, f.h.depth, f.d.depth))
                    f.store.stop.set()
                    self.assertEqual(len(observed), 1, 'W09 did not call the H rollback before its bounded wait.')
                    return original_wait(0)
                try:
                    with patch.object(f.store, 'db', HostConnection()):
                        if region == 'W06':
                            with patch.object(f.store, '_poll', fail), self.assertRaises(EndRollback, msg='W06 did not call the H rollback.'):
                                f.store.tick()
                        else:
                            with patch.object(f.store, 'tick', fail), patch.object(f.store.stop, 'wait', wait):
                                f.store._run()
                    self.assertEqual(observed, [(True, 0, False, True, [('delivery pending',)])])
                    self.assertEqual(raw.execute('SELECT value FROM fictional_rollback_probe').fetchall(), [])
                    self.assertEqual(waits, [(1, 0, 0)] if region == 'W09' else [])
                    self.assertFalse(f.store.worker_failed)
                    f.db.rollback()
                    self.clean(f)
                finally:
                    raw.rollback()
                    f.db.rollback()


    def test_concrete_delivery_operations_execute_on_delivery_under_both_locks(self):
        from duplum import peer_bridge as bridge, peer_lifecycle as lifecycle
        for region in ('W02', 'W07', 'W08', 'U1', 'U4'):
            with self.subTest(region=region), worker_fixture(True, region) as f:
                if region in ('W02', 'U1'):
                    target, name = f.store.mods, 'maintain'
                elif region == 'W07':
                    target, name = bridge, 'transport_metadata'
                elif region == 'W08':
                    target, name = lifecycle, 'project_terminal'
                else:
                    target, name = messaging.peer_admin, 'claude_setup_present'
                original, active, statements = getattr(target, name), [], []
                def observed(*args, **kwargs):
                    selected = region not in ('W07', 'W08') or args[0] is f.db
                    if region == 'U4':
                        self.assertIs(args[0].db, f.db)
                    if not selected:
                        return original(*args, **kwargs)
                    active.append(True)
                    try:
                        return original(*args, **kwargs)
                    finally:
                        active.pop()
                def statement(sql):
                    if active:
                        statements.append((sql, f.h.depth > 0, f.d.depth > 0))
                f.db.set_trace_callback(statement)
                try:
                    with patch.object(target, name, observed):
                        f.action()
                finally:
                    f.db.set_trace_callback(None)
                self.assertTrue(statements, 'The named actual D operation executed no D statement.')
                self.assertTrue(all(host and delivery for _, host, delivery in statements), statements)
                self.clean(f)

    def test_directory_kept_enrollment_drives_real_get_and_readiness_under_both_locks(self):
        with worker_fixture(True, 'U1', enrollment=True) as f:
            observed, statements, active = [], [], []
            def wrap(name):
                original = getattr(f.store.mods, name)
                def call(*args, **kwargs):
                    self.assertIs(f.store.mods.db, f.db)
                    self.locked(f)
                    observed.append(name); active.append(name)
                    try:
                        return original(*args, **kwargs)
                    finally:
                        active.pop()
                return call
            def statement(sql):
                if active:
                    statements.append((active[-1], f.h.depth > 0, f.d.depth > 0))
            f.db.set_trace_callback(statement)
            try:
                with patch.object(f.store.mods, 'get', wrap('get')), \
                        patch.object(f.store.mods, 'readiness_cause', wrap('readiness_cause')):
                    result = f.action()
            finally:
                f.db.set_trace_callback(None)
            self.assertEqual(observed, ['get', 'readiness_cause'])
            self.assertEqual(set(name for name, _, _ in statements), {'get', 'readiness_cause'})
            self.assertTrue(all(host and delivery for _, host, delivery in statements), statements)
            entries = [value for key, value in result.items() if key.startswith('c:')]
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]['capability'], 'reachable')
            self.clean(f)

    @unittest.skipIf(os.name == 'nt', 'The retained Codex transcript reader is POSIX-only.')
    def test_fulfillment_legacy_transcript_completion_is_outside_delivery_scope(self):
        from datetime import datetime, timezone
        for split in (False, True):
            with self.subTest(split=split), worker_fixture(split, 'U6-launches') as f:
                row = json.loads(f.store.db.execute('SELECT data FROM controls WHERE id=?', (f.control_id,)).fetchone()[0])
                row.pop('completed_at')
                with f.store.db:
                    f.store.db.execute('UPDATE controls SET data=? WHERE id=?', (json.dumps(row), f.control_id))
                with Path(f.row['path']).open('a', encoding='utf-8') as output:
                    output.write(json.dumps(dict(type='event_msg', timestamp=datetime.fromtimestamp(2_000_000_000.25, timezone.utc).isoformat(),
                        payload=dict(type='turn_aborted', turn_id=f.control_turn))) + '\n')
                original, seen = f.store._legacy_control_completion, []
                def completion(*args, **kwargs):
                    seen.append((f.h.depth > 0, f.d.depth))
                    return original(*args, **kwargs)
                with patch.object(f.store, '_legacy_control_completion', completion), worker_probe(f, lambda: self.locked(f)):
                    if split:
                        self.assert_split_refused_until_5c(f)
                    else:
                        f.action()
                self.assertEqual(seen, [(True, 0)] if split else [(True, 1)])
                if split:
                    self.assertEqual(f.store.db.execute('SELECT control_request_id FROM request_fulfillments WHERE request_id=?',
                                                       (f.ident,)).fetchall(), [])
                else:
                    self.assertEqual(f.store.db.execute('SELECT control_request_id FROM request_fulfillments WHERE request_id=?',
                                                       (f.ident,)).fetchall(), [(f.control_id,)])
                self.clean(f)


    def test_actual_worker_history_write_holds_both_locks_after_host_commit(self):
        from deck_log import DeckLog
        with worker_fixture(True, 'W07') as f, closing(DeckLog(str(f.root / 'history'), clock=lambda: 2_000_000_000.25)) as history:
            state = history.configure(enabled=True); history.activate(state['capture_epoch'])
            self.assertEqual(history.officer_begin(f.ident, f.row['question'], {'scope': 'room'})['status'], 'recorded')
            f.store.history_observer = history.officer_outcome
            original = history.db
            before = original.execute('SELECT payload FROM officer_entries WHERE request_id=?', (f.ident,)).fetchone()[0]
            paused, release, attempted, entered = (threading.Event() for _ in range(4))
            facts, callback_errors, actor_errors = [], [], []
            class Connection:
                def __getattr__(self, name):
                    return getattr(original, name)
                def __enter__(self):
                    original.__enter__(); return self
                def __exit__(self, *error):
                    return original.__exit__(*error)
                def execute(self, sql, params=()):
                    result = original.execute(sql, params)
                    if sql.startswith('UPDATE officer_entries SET updated='):
                        try:
                            with closing(sqlite3.connect(str(Path(f.store.state_dir) / 'officer-messages.sqlite3'), timeout=.05)) as observer:
                                saved = json.loads(observer.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()[0])
                            with closing(sqlite3.connect(history.path, timeout=.05)) as observer:
                                retained = observer.execute('SELECT payload FROM officer_entries WHERE request_id=?', (f.ident,)).fetchone()[0]
                            facts.append((f.h.depth > 0, f.d.depth > 0, f.store.db.in_transaction,
                                          original.in_transaction, saved['state'], retained))
                        except BaseException as error:
                            callback_errors.append(error)
                        finally:
                            paused.set()
                        if not release.wait(3):
                            callback_errors.append(AssertionError('The history pause was not released.'))
                    return result
            def actor_run():
                try:
                    f.action()
                except BaseException as error:
                    actor_errors.append(error)
                finally:
                    paused.set()
            def contender_run():
                try:
                    with f.h:
                        entered.set()
                        with f.d:
                            if f.store.db.in_transaction or f.db.in_transaction:
                                actor_errors.append(AssertionError('Original writer transaction outlived its locks.'))
                except BaseException as error:
                    actor_errors.append(error)
            actor = threading.Thread(target=actor_run, daemon=True)
            contender = threading.Thread(target=contender_run, daemon=True)
            f.h.attempt = lambda: attempted.set() if threading.current_thread() is contender else None
            with patch.object(history, 'db', Connection()):
                try:
                    actor.start(); self.assertTrue(paused.wait(3), 'The history operation did not report completion or its pause.')
                    self.assertEqual(actor_errors, [], repr(actor_errors))
                    self.assertEqual(callback_errors, [], repr(callback_errors))
                    self.assertEqual(facts, [(True, True, False, True, 'answered', before)])
                    contender.start(); self.assertTrue(attempted.wait(3))
                    self.assertFalse(entered.is_set())
                    release.set(); actor.join(3); contender.join(3)
                finally:
                    release.set(); f.h.attempt = None
                    if actor.ident is not None: actor.join(3)
                    if contender.ident is not None: contender.join(3)
            self.assertFalse(actor.is_alive() or contender.is_alive())
            self.assertEqual(actor_errors + callback_errors, [], repr(actor_errors + callback_errors))
            self.assertTrue(entered.is_set())
            self.assertNotEqual(original.execute('SELECT payload FROM officer_entries WHERE request_id=?', (f.ident,)).fetchone()[0], before)
            self.clean(f)



@contextmanager
def wake_fixture(split=False, region='OP02', *, instrument=True, real_ready=False):
    """Real wake selection/journal; portable readiness is an explicit seam.

    The separate real-ready proof runs native index/pin/readiness code with only
    the existing bounded system probes replaced by fictional process results.
    """
    with worker_fixture(split, 'W05', instrument=instrument) as f, ExitStack() as stack:
        f.region, f.opened, f.readiness, f.idle = region, [], [], []
        f.row.update(created=2_000_000_000.25 - 902, codex_accepted_at=2_000_000_000.25 - 901)
        f.store._save(f.row)
        if split:
            with f.d, f.db:
                f.db.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(f.row), f.ident))
        stack.enter_context(patch.object(wake.sys, 'platform', 'darwin'))
        wake.initialize(f.store)
        def idle():
            f.idle.append((f.h.depth, f.d.depth) if instrument else (None, None))
            return 900
        if not real_ready:
            stack.enter_context(patch.object(wake, 'idle_seconds', idle))
            def ready(*args, **kwargs):
                f.readiness.append((f.h.depth, f.d.depth, f.store.db.in_transaction) if instrument else (None, None, f.store.db.in_transaction))
                return True
            stack.enter_context(patch.object(wake, '_ready', ready))
        def opened(uri):
            f.opened.append(uri)
            return True
        stack.enter_context(patch.object(f.store, 'codex_wake_open', opened, create=True))
        def restore():
            for db, lock in ((f.store.db, f.h), (f.db, f.d)) if split else ((f.store.db, f.h),):
                with lock, db:
                    db.execute('DELETE FROM requests')
                    db.execute('INSERT INTO requests VALUES (?,?)', (f.ident, json.dumps(f.row)))
                    if db is f.store.db:
                        db.execute('DELETE FROM motet_codex_opens')
            f.events.clear(); f.opened.clear(); f.readiness.clear(); f.idle.clear()
        f.restore = restore
        f.action = lambda: wake.tick(f.store)
        yield f


@contextmanager
def wake_probe(f, callback):
    original, seen = f.store._rows, []
    wanted = {'OP02': 1, 'OP03': 2, 'OP04': 3}[f.region]
    def rows():
        seen.append(True)
        if len(seen) == wanted:
            callback()
        return original()
    with patch.object(f.store, '_rows', rows):
        yield seen
    if len(seen) < wanted:
        raise AssertionError('The selected real wake region was not reached.')


class WakeOrderTests(unittest.TestCase):
    locked = WorkerOrderTests.locked
    clean = WorkerOrderTests.clean
    require_factory = WorkerOrderTests.require_factory
    def host_first(self, f):
        return ag.AntigravityOrderTests.host_first(self, f, wake_probe)
    def actor_first(self, f):
        return ag.AntigravityOrderTests.actor_first(self, f, wake_probe)

    def test_real_wake_regions_keep_order_and_original_host_journal(self):
        for split in (False, True):
            for region in ('OP02', 'OP03', 'OP04'):
                with self.subTest(split=split, region=region), wake_fixture(split, region) as f:
                    calls = []
                    with wake_probe(f, lambda: (self.locked(f), calls.append(True))):
                        f.action()
                    self.assertEqual(calls, [True])
                    self.assertEqual(f.opened, ['codex://threads/' + f.row['agent'][2:]])
                    self.assertEqual(f.idle, [(0, 0)])
                    self.assertEqual([transaction for _, _, transaction in f.readiness], [True, False])
                    self.assertEqual(f.store.db.execute('SELECT outcome FROM motet_codex_opens WHERE request_id=?',
                                                       (f.ident,)).fetchall(), [('opened',)])
                    self.clean(f)

    def test_each_wake_region_has_twenty_trials_in_both_barrier_schedules(self):
        for region in ('OP02', 'OP03', 'OP04'):
            with self.subTest(region=region), wake_fixture(True, region) as f:
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        f.restore(); self.host_first(f)
                        f.restore(); self.actor_first(f)
                self.clean(f)


    def test_reservation_gap_is_unlocked_and_a_changed_row_cannot_open(self):
        with wake_fixture(True, 'OP04') as f:
            original, exited, gap = f.store._worker_delivery_scope, [], []
            later_entries = []
            @contextmanager
            def scope():
                if len(exited) >= 2:
                    later_entries.append((f.h.depth, f.d.depth, f.store.db.in_transaction))
                with original():
                    yield
                exited.append(True)
                if len(exited) == 2:
                    gap.append((f.h.depth, f.d.depth, f.store.db.in_transaction))
                    changed = dict(f.row, tracking_stopped=True)
                    with f.h:
                        f.store._save(changed)
            with patch.object(f.store, '_worker_delivery_scope', scope):
                f.action()
            self.assertEqual(gap, [(0, 0, False)])
            self.assertEqual(later_entries, [(0, 0, False)],
                'A worker scope was added or remained held across the reservation-to-open gap.')
            self.assertEqual(f.opened, [])
            self.assertEqual(f.store.db.execute('SELECT outcome FROM motet_codex_opens WHERE request_id=?',
                                               (f.ident,)).fetchall(), [('attempted',)])
            self.clean(f)

    @unittest.skipIf(os.name == 'nt', 'The real retained Codex index/pin reader is POSIX-only.')
    def test_real_readiness_keeps_bounded_probes_and_native_read_inside_the_old_writer(self):
        from duplum.codex_delivery import codex_desktop_running
        from duplum import owner_api
        with wake_fixture(True, 'OP03', real_ready=True) as f:
            path = Path(f.row['path'])
            with path.open('a', encoding='utf-8') as output:
                output.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'fictional-old-turn'}}) + '\n')
            f.row['cursor'] = path.stat().st_size
            f.store._save(f.row)
            with closing(sqlite3.connect(str(f.root / 'state_5.sqlite'))) as index:
                index.execute('CREATE TABLE threads (id TEXT PRIMARY KEY,rollout_path TEXT,cwd TEXT,archived INTEGER,source TEXT)')
                index.execute('INSERT INTO threads VALUES (?,?,?,?,?)', (f.row['agent'][2:], str(path), str(f.root), 0, 'vscode'))
                index.commit()
            f.store.codex.app_running = codex_desktop_running
            paused, release, h_attempt, d_attempt, h_enter, d_enter = (threading.Event() for _ in range(6))
            facts, errors = [], []
            def process(args, **kwargs):
                kind = Path(args[0]).name
                facts.append((kind, kwargs.get('timeout'), f.h.depth > 0, f.d.depth > 0, f.store.db.in_transaction))
                if kind == 'ioreg' and f.store.db.in_transaction:
                    paused.set()
                    if not release.wait(3):
                        errors.append(AssertionError('The readiness pause was not released.'))
                if kind not in ('ioreg', 'pgrep'):
                    errors.append(AssertionError('Unexpected native readiness probe.'))
                return SimpleNamespace(stdout='"HIDIdleTime" = 900000000000', returncode=0)
            def actor_run():
                try:
                    f.action()
                except BaseException as error:
                    errors.append(error)
                finally:
                    paused.set()
            def hold(lock, entered):
                try:
                    with lock:
                        entered.set()
                except BaseException as error:
                    errors.append(error)
            actor = threading.Thread(target=actor_run, daemon=True)
            host = threading.Thread(target=hold, args=(f.h, h_enter), daemon=True)
            delivery = threading.Thread(target=hold, args=(f.d, d_enter), daemon=True)
            f.h.attempt = lambda: h_attempt.set() if threading.current_thread() is host else None
            f.d.attempt = lambda: d_attempt.set() if threading.current_thread() is delivery else None
            with patch.object(wake.subprocess, 'run', process):
                try:
                    actor.start(); self.assertTrue(paused.wait(3))
                    self.assertEqual(errors, [], repr(errors))
                    self.assertIn(('ioreg', 1, True, True, True), facts)
                    host.start(); delivery.start()
                    self.assertTrue(h_attempt.wait(3)); self.assertTrue(d_attempt.wait(3))
                    self.assertFalse(h_enter.is_set() or d_enter.is_set())
                    release.set()
                    actor.join(3); host.join(3); delivery.join(3)
                finally:
                    release.set(); f.h.attempt = f.d.attempt = None
                    for thread in (actor, host, delivery):
                        if thread.ident is not None: thread.join(3)
            self.assertFalse(any(thread.is_alive() for thread in (actor, host, delivery)))
            self.assertEqual(errors, [], repr(errors))
            self.assertEqual(facts, [('ioreg', 1, False, False, False), ('ioreg', 1, True, True, True),
                                    ('pgrep', 1, True, True, True), ('ioreg', 1, True, True, False),
                                    ('pgrep', 1, True, True, False)])
            self.assertEqual(owner_api.WAITING_READ, 1024 * 1024)
            self.assertEqual(f.opened, ['codex://threads/' + f.row['agent'][2:]])
            self.assertTrue(h_enter.is_set() and d_enter.is_set())
            self.clean(f)



if __name__ == '__main__':
    unittest.main()
