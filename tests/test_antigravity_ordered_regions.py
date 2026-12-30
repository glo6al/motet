"""Real fictional crossings; two-file cases qualify order and refusals only."""
from contextlib import ExitStack, closing, contextmanager, nullcontext
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import test_antigravity_messages as native
import test_peer_ordered_regions as peers
from duplum import antigravity_delivery as delivery, delivery_records, owner_api, owner_protocol, row_import
from duplum.storage_views import StorageViews
from split_fixture_support import split_partition, admit_fixture_owner_row

REGIONS = ('AG01', 'AG02', 'AG03', 'AG04', 'AG05', 'AG06', 'AG07', 'U5')

@contextmanager
def antigravity_fixture(split=False, region='AG01'):
    case = native.AntigravityMessagesTests()
    try:
        case.setUp()
        ident = case.queue()
        # Capture the real queue builder's unlaunched input before a claimed
        # fixture advances it. Only the split fixture needs admission evidence.
        prepared = case.row(ident) if split else None
        claim = None
        if region in ('AG04', 'AG07'):
            claim = case.claim(ident)
            case.bound(claim)
        if region == 'AG06':
            case.now += 901
        with ExitStack() as stack:
            separate = None
            if split:
                separate = stack.enter_context(closing(sqlite3.connect(str(case.f.home / 'delivery.sqlite3'),
                    timeout=.05, check_same_thread=False)))
                case.store.db.backup(separate)
                owner_protocol.initialize(separate)
                with separate:
                    separate.execute(row_import.HISTORICAL_SQL)
                split_partition(case.store.db, separate)
            f = SimpleNamespace(case=case, store=case.store, service=case.service, root=case.f.home,
                ident=ident, claim=claim, db=separate or case.store.db, events=[], held={}, region=region)
            f.h = peers.RankedLock('H' if split else 'L', 1, f.held, f.events, case.store.lock)
            f.d = peers.RankedLock('D', 2, f.held, f.events) if split else f.h
            f.views = StorageViews.split(case.store.db, f.h, f.db, f.d) if split else StorageViews.shared(case.store.db, f.h)
            stack.enter_context(patch.object(case.store, 'lock', f.h))
            stack.enter_context(patch.object(type(case.store), '_storage_views', property(lambda store: f.views)))
            if split:
                stack.enter_context(peers.bind_bridge_fixture_connections(case.store, f.db))
                # The existing row's bytes and mutable state are retained. Its
                # original prepared identity is admitted by the real protocol,
                # rather than accepted merely because the fixture copied it.
                current = json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])
                with f.h, f.d:
                    with f.db:
                        f.db.execute('DELETE FROM requests WHERE id=?', (ident,))
                    identity = admit_fixture_owner_row(
                        SimpleNamespace(views=f.views, now=prepared['created']), prepared)
                    owner_protocol.BridgeAdmissions(f.db, f.d).save(identity.id, identity.digest, current)
            # Legacy test setup uses a standalone adapter. Bind the real host
            # factory here; the separately tested composition supplies it itself.
            stack.enter_context(patch.object(f.service, '_delivery_scope', case.store._antigravity_delivery_scope))
            initial = [(db, lock, db.execute('SELECT id,data FROM requests').fetchall())
                       for db, lock in (((case.store.db, f.h), (f.db, f.d)) if split else ((case.store.db, f.h),))]
            def restore():
                for db, lock, rows in initial:
                    with lock, db:
                        db.execute('DELETE FROM requests')
                        db.executemany('INSERT INTO requests VALUES (?,?)', rows)
                f.events.clear()
            f.restore = restore
            if region in ('AG01', 'AG02'):
                stack.enter_context(patch.object(f.service, 'tick', return_value=None))
            if region == 'AG01':
                stack.enter_context(patch.object(f.service, '_quiet', return_value=None))
            if region == 'AG02':
                quiet = f.service._quiet
                def changed(row):
                    result = quiet(row)
                    if result is not None:
                        with case.f.path.open('a', encoding='utf-8') as output:
                            output.write('\n')
                        case.age_log()
                    return result
                stack.enter_context(patch.object(f.service, '_quiet', side_effect=changed))
            with peers.require_idle_fixture_connections(('H', case.store.db), ('D', f.db)):
                yield f
    finally:
        case.doCleanups()


def region_action(f):
    if hasattr(f, 'action'):
        return f.action
    if f.region in ('AG01', 'AG02'):
        return f.service.poll
    if f.region == 'AG03':
        def refused():
            try:
                f.service.report(f.ident, 'b' * 64, 'accepted')
            except delivery.peer_bridge.PeerError as error:
                if error.status != 403:
                    raise
                return error.status
            raise AssertionError('An absent claim was accepted.')
        return refused
    if f.region == 'AG04':
        return lambda: f.service.capture(f.case.row(f.ident))
    if f.region in ('AG05', 'AG06', 'AG07'):
        return f.service.tick
    if f.region == 'U5':
        return lambda: owner_api.enable_antigravity(f.store.bridge_host, f.store.shared, delivery.writer,
            delivery_scope=f.store._antigravity_delivery_scope)
    raise AssertionError(f.region)

@contextmanager
def region_probe(f, callback):
    if hasattr(f, 'probe_target'):
        target, name, wanted = f.probe_target
    elif f.region == 'AG03':
        target, name, wanted = delivery_records.DeliveryRecords, 'antigravity_claim_result', 1
    elif f.region == 'U5':
        target, name, wanted = delivery_records.DeliveryRecords, 'shared_service_policy', 1
    else:
        target, name = f.service, '_rows'
        wanted = {'AG01': 1, 'AG02': 2, 'AG04': 1, 'AG05': 1, 'AG06': 2, 'AG07': 3}[f.region]
    original, seen = getattr(target, name), []
    def observed(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(True)
        if len(seen) == wanted:
            callback()
        return result
    with patch.object(target, name, observed):
        yield seen
    if len(seen) < wanted:
        raise AssertionError('The selected real region was not reached.')

class AntigravityOrderTests(unittest.TestCase):
    def locked(self, f):
        self.assertGreater(f.h.depth, 0, 'The crossing lacks H.')
        self.assertGreater(f.d.depth, 0, 'The crossing lacks D.')

    def clean(self, f):
        self.assertEqual((f.h.depth, f.d.depth), (0, 0))
        self.assertFalse(f.store.db.in_transaction or f.db.in_transaction)

    def test_real_regions_reach_their_reads_under_both_locks_without_split_delivery_writes(self):
        for split in (False, True):
            for region in REGIONS:
                with self.subTest(split=split, region=region), antigravity_fixture(split, region) as f:
                    calls = []
                    def observed():
                        self.locked(f)
                        calls.append(True)
                    before = f.db.execute('SELECT * FROM antigravity_message_claims').fetchall()
                    with region_probe(f, observed):
                        result = region_action(f)()
                    self.assertEqual(calls, [True])
                    if region == 'AG03':
                        self.assertEqual(result, 403)
                    if region == 'AG02':
                        self.assertIsNone(result)
                        self.assertFalse(f.case.row(f.ident)['launched'])
                    self.assertEqual(f.db.execute('SELECT * FROM antigravity_message_claims').fetchall(), before)
                    self.clean(f)

    def test_real_composition_factory_is_lazy_shared_inert_and_invalid_factory_precedes_storage(self):
        with peers.peer_fixture() as f:
            self.assertIs(f.store.antigravity._delivery_scope.__self__, f.store)
            self.assertIs(f.store.antigravity._delivery_scope.__func__, type(f.store)._antigravity_delivery_scope)
            statements = []
            f.store.db.set_trace_callback(statements.append)
            try:
                before = list(f.events)
                with f.store._antigravity_delivery_scope():
                    self.assertEqual((f.events, statements), (before, []))
                self.assertEqual((f.events, statements), (before, []))
            finally:
                f.store.db.set_trace_callback(None)
        class NoStorage:
            def __getattribute__(self, name):
                raise AssertionError('Invalid factory reached storage: ' + name)
        for invalid in (False, 1, object()):
            with self.subTest(factory=type(invalid).__name__), self.assertRaises(ValueError):
                delivery.Messages(NoStorage(), '.', delivery_scope=invalid)

    def test_native_preparation_and_capture_read_remain_outside_the_crossing(self):
        for region in ('AG02', 'AG04'):
            with self.subTest(region=region), antigravity_fixture(True, region) as f:
                target, name = ((f.service, 'owner_target') if region == 'AG02' else
                                (delivery.private_storage, 'open_no_links'))
                original, seen = getattr(target, name), []
                def detached(*args, **kwargs):
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                    seen.append(True)
                    return original(*args, **kwargs)
                with patch.object(target, name, side_effect=detached):
                    region_action(f)()
                self.assertTrue(seen)
                self.clean(f)

    def require_factory(self, f):
        factory = getattr(f.service, '_delivery_scope', None)
        if factory is not None:
            # Fail before creating any waiter when the issued factory is inert
            # in split mode; repeated schedules must never amplify a timeout.
            with factory():
                self.locked(f)

    def host_first(self, f, probe=region_probe):
        self.require_factory(f)
        entered, release, attempted = (threading.Event() for _ in range(3))
        errors, calls = [], []
        def holder():
            try:
                with f.h:
                    entered.set()
                    self.assertTrue(release.wait(3))
                    with f.d:
                        self.locked(f)
            except BaseException as error:
                errors.append(error)
        def run():
            try:
                with probe(f, lambda: (self.locked(f), calls.append(True))):
                    region_action(f)()
            except BaseException as error:
                errors.append(error)
                attempted.set()
        actor = threading.Thread(target=run, daemon=True)
        def before_host():
            if threading.current_thread() is actor and not f.h.depth:
                self.assertEqual(f.d.depth, 0)
                attempted.set()
        f.h.attempt = before_host
        thread = threading.Thread(target=holder, daemon=True)
        try:
            thread.start(); self.assertTrue(entered.wait(3))
            actor.start(); self.assertTrue(attempted.wait(3))
            self.assertEqual(errors, [], repr(errors))
            self.assertEqual(calls, [])
            release.set(); actor.join(3); thread.join(3)
        finally:
            release.set(); f.h.attempt = None
            if actor.ident is not None:
                actor.join(3)
            if thread.ident is not None:
                thread.join(3)
        self.assertFalse(actor.is_alive() or thread.is_alive())
        self.assertEqual(errors, [], repr(errors))
        self.assertEqual(calls, [True])

    def actor_first(self, f, probe=region_probe):
        self.require_factory(f)
        paused, release, attempted, entered = (threading.Event() for _ in range(4))
        errors, calls = [], []
        def body():
            self.locked(f)
            calls.append(True); paused.set()
            self.assertTrue(release.wait(3))
        def run():
            try:
                with probe(f, body):
                    region_action(f)()
            except BaseException as error:
                errors.append(error); paused.set()
        def contender():
            try:
                with f.h:
                    entered.set()
                    with f.d:
                        self.locked(f)
                        self.assertFalse(f.store.db.in_transaction or f.db.in_transaction)
            except BaseException as error:
                errors.append(error)
        other = threading.Thread(target=contender, daemon=True)
        def before_host():
            if threading.current_thread() is other:
                self.assertEqual(f.d.depth, 0)
                attempted.set()
        f.h.attempt = before_host
        actor = threading.Thread(target=run, daemon=True)
        try:
            actor.start(); self.assertTrue(paused.wait(3))
            self.assertEqual(errors, [], repr(errors))
            other.start(); self.assertTrue(attempted.wait(3))
            self.assertFalse(entered.is_set())
            release.set(); actor.join(3); other.join(3)
        finally:
            release.set(); f.h.attempt = None
            if actor.ident is not None:
                actor.join(3)
            if other.ident is not None:
                other.join(3)
        self.assertFalse(actor.is_alive() or other.is_alive())
        self.assertEqual(errors, [], repr(errors))
        self.assertEqual(calls, [True]); self.assertTrue(entered.is_set())

    def test_every_region_has_twenty_bounded_trials_in_both_barrier_schedules(self):
        for region in REGIONS:
            with self.subTest(region=region), antigravity_fixture(True, region) as f:
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        f.restore(); self.host_first(f)
                        f.restore(); self.actor_first(f)
                self.clean(f)

    def test_noop_split_factory_fails_before_a_waiter_is_created(self):
        with antigravity_fixture(True, 'AG01') as f:
            with patch.object(f.service, '_delivery_scope', nullcontext), \
                    patch.object(threading, 'Thread', side_effect=AssertionError('No waiter may start.')):
                with self.assertRaisesRegex(AssertionError, 'The crossing lacks H'):
                    self.host_first(f)
                with self.assertRaisesRegex(AssertionError, 'The crossing lacks H'):
                    self.actor_first(f)

    def test_http_poll_report_and_owner_setup_use_the_original_real_paths(self):
        with antigravity_fixture(False) as f:
            with patch.object(f.service, 'tick', delivery.Messages.tick.__get__(f.service)), \
                    patch.object(f.service, '_quiet', delivery.Messages._quiet.__get__(f.service)):
                with f.case.http_fixture() as (port, install):
                    auth = (('Authorization', 'Bearer ' + 'a' * 64),)
                    status, value = f.case.http(port, '/antigravity-messages/poll', headers=auth)
                    self.assertEqual(status, 200)
                    claim = value['claim']
                    self.assertEqual(claim['request_id'], f.ident)
                    body = dict(request_id=f.ident, token=claim['token'], result='accepted')
                    self.assertEqual(f.case.http(port, '/antigravity-messages/report', headers=auth,
                                                body=body), (200, {'ok': True}))
                    def installing(*args, **kwargs):
                        self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                    install.side_effect = installing
                    self.assertEqual(f.case.http(port, '/antigravity-messages/setup',
                        headers=(('X-Live-Room-Key', 'fictional-owner-key'),))[0], 200)
                    self.assertEqual(install.call_count, 1)
            self.clean(f)

    def test_two_file_http_authentication_body_and_poll_report_dispatch_are_detached(self):
        with antigravity_fixture(True, 'AG02') as f:
            authentication, bodies, entries, configuration_reads, digests = [], [], [], [], []
            installer = native.antigravity_messages_install
            with installer._folder(f.case.f.home, ('.live-room', 'antigravity-messages'), True) as folder:
                installer._write(folder, 'connection.json', json.dumps(dict(version=1, port=19001, key='a' * 64)).encode(), None)
            read, digest = installer._read, delivery.hmac.compare_digest
            setup = native.server.H.setup
            authenticate, poll, report = f.service.authenticate, f.service.poll, f.service.report
            def depths():
                return f.h.depth, f.d.depth
            def checked_setup(handler):
                setup(handler)
                original = handler.rfile
                class BodyReader:
                    def __getattr__(self, name):
                        return getattr(original, name)
                    def read(self, *args, **kwargs):
                        bodies.append((handler.path, depths()))
                        return original.read(*args, **kwargs)
                handler.rfile = BodyReader()
            def config_read(*args, **kwargs):
                configuration_reads.append(depths())
                return read(*args, **kwargs)
            def compared(*args, **kwargs):
                digests.append(depths())
                return digest(*args, **kwargs)
            def authenticated(*args, **kwargs):
                authentication.append(depths())
                result = authenticate(*args, **kwargs)
                authentication.append(depths())
                return result
            def detached_poll():
                observed = depths()
                entries.append(('poll', observed))
                # Fail outside the HTTP thread before a planted outer D lock
                # can enter the real H-first body and turn a failure into a hang.
                return None if observed != (0, 0) else poll()
            def detached_report(*args, **kwargs):
                observed = depths()
                entries.append(('report', observed))
                return None if observed != (0, 0) else report(*args, **kwargs)
            with patch.object(native.server.H, 'setup', checked_setup), \
                    patch.object(installer, 'configuration', f.case.read_configuration), \
                    patch.object(installer, '_read', side_effect=config_read), \
                    patch.object(delivery.hmac, 'compare_digest', side_effect=compared), \
                    patch.object(f.service, 'authenticate', side_effect=authenticated), \
                    patch.object(f.service, 'poll', side_effect=detached_poll), \
                    patch.object(f.service, 'report', side_effect=detached_report), \
                    f.case.http_fixture() as (port, _):
                auth = (('Authorization', 'Bearer ' + 'a' * 64),)
                self.assertEqual(f.case.http(port, '/antigravity-messages/poll', headers=auth),
                                 (200, {'claim': None}))
                self.assertEqual(f.case.http(port, '/antigravity-messages/report', headers=auth,
                    body=dict(request_id=f.ident, token='b' * 64, result='accepted'))[0], 403)
            self.assertEqual(authentication, [(0, 0)] * 4)
            self.assertEqual(configuration_reads, [(0, 0)] * 2)
            self.assertEqual(digests, [(0, 0)] * 2)
            self.assertEqual(bodies, [('/antigravity-messages/poll', (0, 0)),
                                      ('/antigravity-messages/report', (0, 0))])
            self.assertEqual(entries, [('poll', (0, 0)), ('report', (0, 0))])
            self.assertFalse(f.case.row(f.ident)['launched'])
            self.assertEqual(f.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone(), (0,))
            self.clean(f)

    def test_http_setup_binds_the_real_live_host_factory_to_the_policy_writer(self):
        with antigravity_fixture(True, 'U5') as f:
            calls = []
            def policy_read():
                self.locked(f)
                calls.append(True)
            with f.case.http_fixture() as (port, install), region_probe(f, policy_read):
                def installing(*args, **kwargs):
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                install.side_effect = installing
                self.assertEqual(f.case.http(port, '/antigravity-messages/setup',
                    headers=(('X-Live-Room-Key', 'fictional-owner-key'),))[0], 200)
            self.assertEqual(calls, [True])
            self.assertEqual(install.call_count, 1)
            self.clean(f)

    def test_locked_native_file_recheck_excludes_a_contender_until_the_refusal_finishes(self):
        with antigravity_fixture(True, 'AG02') as f:
            @contextmanager
            def recheck(fixture, callback):
                original, seen = delivery.antigravity.messaging_metadata, []
                def metadata(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if fixture.h.depth and fixture.d.depth:
                        seen.append(True)
                        callback()
                    return result
                with patch.object(delivery.antigravity, 'messaging_metadata', side_effect=metadata):
                    yield seen
                self.assertEqual(seen, [True])
            self.actor_first(f, recheck)
            self.assertFalse(f.case.row(f.ident)['launched'])
            self.assertEqual(f.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone(), (0,))
            self.clean(f)

    def test_real_history_leaf_write_follows_delivery_commit_while_both_locks_are_held(self):
        from deck_log import DeckLog
        for region in ('AG06', 'AG07'):
            with self.subTest(region=region), antigravity_fixture(True, region) as f:
                with closing(DeckLog(str(f.root / 'history'), clock=lambda: f.case.now)) as history:
                    state = history.configure(enabled=True)
                    history.activate(state['capture_epoch'])
                    token = history.officer_begin(f.ident, 'Describe the fictional parser.', {'scope': 'room'})
                    self.assertEqual(token['status'], 'recorded')
                    f.store.history_observer = history.officer_outcome
                    original = history.db
                    before = original.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                              (f.ident,)).fetchone()[0]
                    @contextmanager
                    def history_write(fixture, callback):
                        writes = []
                        outer = self
                        class HistoryConnection:
                            def __getattr__(self, name):
                                return getattr(original, name)
                            def __enter__(self):
                                original.__enter__()
                                return self
                            def __exit__(self, *error):
                                return original.__exit__(*error)
                            def execute(self, sql, params=()):
                                cursor = original.execute(sql, params)
                                if sql.startswith('UPDATE officer_entries SET updated='):
                                    outer.locked(fixture)
                                    outer.assertFalse(fixture.store.db.in_transaction)
                                    outer.assertTrue(original.in_transaction)
                                    path = fixture.root / 'delivery.sqlite3'
                                    with closing(sqlite3.connect(str(path), timeout=.05)) as observer:
                                        saved = json.loads(observer.execute('SELECT data FROM requests WHERE id=?',
                                                                           (fixture.ident,)).fetchone()[0])
                                    outer.assertEqual(saved['state'], 'failed' if region == 'AG06' else 'awaiting_reply')
                                    with closing(sqlite3.connect(history.path, timeout=.05)) as observer:
                                        retained = observer.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                                                    (fixture.ident,)).fetchone()[0]
                                    outer.assertEqual(retained, before)
                                    writes.append(True)
                                    callback()
                                return cursor
                        with patch.object(history, 'db', HistoryConnection()):
                            yield writes
                        self.assertEqual(writes, [True])
                    self.actor_first(f, history_write)
                    self.assertNotEqual(original.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                                         (f.ident,)).fetchone()[0], before)
                self.clean(f)


@contextmanager
def attachment_fixture(test, split=False):
    """Real native namespace, enrollment, prepared A intent and uncertain peer.

    The frozen workspace is prepared by the product before binding the two
    fixture views. Reusing it keeps the repeated lock schedules free of Git.
    """
    import attachments_claude_service as service_module
    import test_claude_attachment_integration as attachments
    if attachments.GIT is None:
        test.skipTest(attachments.GIT_REFUSED or 'The native workspace requires the supported Git.')
    case = attachments.ClaudeAttachmentIntegration()
    try:
        case.setUp()
        case.start()
        session = case.register()
        selection = case.selection()
        intent = case.prepare(selection)
        service = case.comp.claude
        workspace = service._current(case.destination)[1]
        case.seed_uncertain_peer(session)
        with ExitStack() as stack:
            db = case.messaging.db
            if split:
                db = stack.enter_context(closing(sqlite3.connect(str(case.home / 'delivery.sqlite3'),
                    timeout=.05, check_same_thread=False)))
                case.messaging.db.backup(db)
                owner_protocol.initialize(db)
                with db:
                    db.execute(row_import.HISTORICAL_SQL)
                split_partition(case.messaging.db, db)
            f = SimpleNamespace(case=case, store=case.messaging, service=service, db=db,
                                held={}, events=[], region='U3_current')
            f.h = peers.RankedLock('H' if split else 'L', 1, f.held, f.events, case.messaging.lock)
            f.d = peers.RankedLock('D', 2, f.held, f.events) if split else f.h
            f.views = StorageViews.split(case.messaging.db, f.h, db, f.d) if split else StorageViews.shared(db, f.h)
            stack.enter_context(patch.object(case.messaging, 'lock', f.h))
            stack.enter_context(patch.object(type(case.messaging), '_storage_views', property(lambda store: f.views)))
            if split:
                stack.enter_context(peers.bind_bridge_fixture_connections(case.messaging, db))
            stack.enter_context(patch.object(service_module, '_workspace', return_value=workspace))
            row = intent['observation']['request']
            f.request_id, f.capability = row['id'], intent['requestCapability']
            f.body = dict(revision=row['revision'], fingerprint=intent['fingerprint'])
            saved = service.store.db.execute('SELECT cap_hash,error FROM attachment_requests WHERE id=?',
                                            (f.request_id,)).fetchone()
            partitions = [(connection, lock, connection.execute('SELECT id,data FROM requests').fetchall())
                          for connection, lock in (((case.messaging.db, f.h), (db, f.d)) if split
                                                   else ((case.messaging.db, f.h),))]
            def restore():
                with service.store._gate(), service.store._transaction(reclaim=True):
                    service.store.db.execute('UPDATE attachment_requests SET cap_hash=?,error=? WHERE id=?',
                                             (saved[0], saved[1], f.request_id))
                if split:
                    for connection, lock, rows in partitions:
                        with lock, connection:
                            connection.execute('DELETE FROM requests')
                            connection.executemany('INSERT INTO requests VALUES (?,?)', rows)
                f.events.clear()
            f.restore = restore
            def select(region):
                f.region = region
                if region == 'U3_current':
                    f.action = lambda: service._current(case.destination)
                    f.probe_target = (case.messaging.mods, 'attachment_entry', 1)
                else:
                    f.action = lambda: service._refuse_blocked_send(f.request_id, f.capability, f.body, case.destination)
                    f.probe_target = (service_module.peer_lifecycle, 'blockers', 1)
            f.select = select
            with peers.require_idle_fixture_connections(('H', case.messaging.db), ('D', db),
                                                        ('A', service.store.db)):
                yield f
    finally:
        case.doCleanups()


class AttachmentTargetOrderTests(unittest.TestCase):
    locked = AntigravityOrderTests.locked
    require_factory = AntigravityOrderTests.require_factory
    clean = AntigravityOrderTests.clean
    host_first = AntigravityOrderTests.host_first
    actor_first = AntigravityOrderTests.actor_first

    def test_real_namespace_precedes_delivery_entry_and_refusal_releases_before_attachment_write(self):
        for split in (False, True):
            with self.subTest(split=split), attachment_fixture(self, split) as f:
                namespace = f.service.composition._permission.namespace
                admission, calls = namespace.admission, []
                @contextmanager
                def checked(*args, **kwargs):
                    self.assertGreater(f.h.depth, 0)
                    if split:
                        self.assertEqual(f.d.depth, 0)
                    with admission(*args, **kwargs):
                        calls.append('namespace')
                        yield
                f.select('U3_current')
                with patch.object(namespace, 'admission', checked), region_probe(f, lambda: self.locked(f)):
                    current = f.action()
                self.assertIsNotNone(current)
                self.assertEqual(calls, ['namespace'])
                f.select('U3_blocked')
                authorize = f.service.requests._authorize
                def authorized(*args, **kwargs):
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                    calls.append('attachment_write')
                    return authorize(*args, **kwargs)
                with patch.object(f.service.requests, '_authorize', side_effect=authorized), \
                        region_probe(f, lambda: self.locked(f)):
                    self.assertTrue(f.action())
                self.assertEqual(calls, ['namespace', 'attachment_write'])
                self.assertEqual(f.service.store.db.execute('SELECT cap_hash FROM attachment_requests WHERE id=?',
                                                            (f.request_id,)).fetchone()[0], '')
                self.clean(f)

    def test_each_attachment_target_region_has_twenty_trials_in_both_barrier_schedules(self):
        with attachment_fixture(self, True) as f:
            for region in ('U3_current', 'U3_blocked'):
                f.select(region)
                for iteration in range(20):
                    with self.subTest(region=region, iteration=iteration):
                        f.restore(); self.host_first(f)
                        f.restore(); self.actor_first(f)
                self.clean(f)


if __name__ == '__main__':
    unittest.main()
