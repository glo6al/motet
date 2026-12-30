"""Ordered real Claude entrances; separate files qualify order, not delivery commits."""
from contextlib import ExitStack, closing, contextmanager
import ast
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import claude_attachment_adapter as native_adapter
from claude_attachment_adapter import ClaudeAttachmentAdapter, VERSION
import chat_directory
from duplum import claude_delivery as adapter, delivery_records, peer_bridge, owner_protocol, row_import, namespace
from duplum.storage_views import StorageViews, _crossing_scope

NOW = 1_700_000_000.25
NATIVE = '11111111-1111-4111-8111-111111111111'
CLIENT = '22222222-2222-4222-8222-222222222222'
AGENT = 'c:' + NATIVE
CASES = (
    ('C01', 'pair', 1), ('C02', 'setup_code', 1), ('C03', 'setup_status', 1),
    ('C04', 'revoke', 1), ('C05', 'capability', 1), ('C06', 'peer_capability', 1),
    ('C07', 'any_ready', 1), ('C08', 'poll', 1), ('C09', 'poll', 2),
    ('C10', 'decision', 1), ('C11', 'register', 1), ('C12', 'register', 2),
    ('C13', 'connect', 1), ('C14', 'enroll', 1), ('C15', 'setup', 1),
)


class RankedLock:
    """Portable bounded fixture lock; an inversion fails instead of hanging."""
    def __init__(self, name, events, held):
        self.name, self.events, self.held = name, events, held
        self.inner = threading.RLock()
        self.enforce = True
        self.construction_exemption = False
        self.attempt_hook = None

    @property
    def depth(self):
        return self.held.get((threading.get_ident(), self.name), 0)

    def current_thread_is_owned(self):
        return bool(self.depth)

    def _is_owned(self):
        return self.current_thread_is_owned()

    def __enter__(self):
        thread = threading.get_ident()
        if self.enforce and not self.construction_exemption and self.name == 'D' and not self.held.get((thread, 'H'), 0):
            raise AssertionError('D entered before the real H scope.')
        if self.enforce and not self.construction_exemption and self.name == 'H' and not self.depth and self.held.get((thread, 'D'), 0):
            raise AssertionError('A first H acquisition was attempted beneath D.')
        if self.attempt_hook is not None:
            self.attempt_hook()
        if not self.inner.acquire(timeout=3):
            raise AssertionError('The bounded ordered-region lock wait expired.')
        self.held[thread, self.name] = self.depth + 1
        self.events.append(('enter', self.name))
        return self

    def __exit__(self, *error):
        self.events.append(('exit', self.name))
        self.held[threading.get_ident(), self.name] = self.depth - 1
        self.inner.release()
        return False

    def acquire(self):
        self.__enter__()
        return True

    def release(self):
        self.__exit__(None, None, None)


class ClaudeOrderedRegionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(os.path.realpath(cls.temporary.name))
        cls.project = cls.root / 'project'
        cls.project.mkdir()
        (cls.project / 'child').mkdir()
        sessions = cls.root / 'sessions'
        sessions.mkdir()
        cls.host = messaging.MessagingStore(str(cls.root / 'host'), str(sessions))

    @classmethod
    def tearDownClass(cls):
        try:
            cls.host.close()
        finally:
            cls.temporary.cleanup()

    @contextmanager
    def bound(self, split, *, child=False):
        events, held = [], {}
        h = RankedLock('H' if split else 'L', events, held)
        d = RankedLock('D', events, held) if split else h
        with self.host.lock, self.host.db:
            self.host.db.execute('DELETE FROM requests')
            # The admitted-peer proof leaves an open execution on this shared
            # class fixture. Each later case starts without that unrelated hold.
            self.host.db.execute('DELETE FROM peer_execution')
            names = [row[0] for row in self.host.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'claude_mod_%'")]
            for name in names:
                self.host.db.execute('DELETE FROM ' + name)
        with patch.object(self.host, 'lock', h), patch.object(adapter.time, 'time', return_value=NOW):
            # Today's shared construction runs before fixture-only split binding,
            # with the recording lock already installed for its no-acquisition proof.
            service = adapter.ClaudeMod(self.host.bridge_host)
        self.assertFalse(h.construction_exemption)
        self.assertFalse(d.construction_exemption)
        self.assertEqual(events, [], 'Construction unexpectedly acquired a live region lock.')
        with closing(sqlite3.connect(str(self.root / ('delivery-' + str(uuid.uuid4()) + '.sqlite3')),
                                     timeout=.05, check_same_thread=False)) as separate, ExitStack() as stack:
            db = separate if split else self.host.db
            if split:
                self.host.db.backup(db)
                owner_protocol.initialize(db)
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    db.execute(row_import.HISTORICAL_SQL)
                    namespace.schema(db)
            views = (StorageViews.split(self.host.db, h, db, d) if split else
                     StorageViews.shared(self.host.db, h))
            stack.enter_context(patch.object(self.host, 'lock', h))
            stack.enter_context(patch.object(type(self.host), '_storage_views', property(lambda instance: views)))
            stack.enter_context(patch.object(adapter.time, 'time', return_value=NOW))
            stack.enter_context(patch.object(self.host, 'mods', service))
            stack.enter_context(patch.object(service, 'db', db))
            if split:
                stack.enter_context(patch.object(self.host.reply_delivery, 'db', db))
                stack.enter_context(patch.object(self.host.shared.inbox, 'db', db))
                stack.enter_context(patch.object(self.host, '_split_requests_entry', None))
                # Bind the real participant before the named region trials.
                self.host._split_requests
                events.clear()
            project = str(self.project / 'child' if child else self.project)
            agents = {AGENT: dict(runtime='Claude', cwd=project, name='Fictional chat')}
            yield service, db, h, d, events, agents, project
            assert not db.in_transaction, 'The Claude fixture left D in a transaction.'
            assert not self.host.db.in_transaction, 'The Claude fixture left H in a transaction.'
            self.host.attachments.bind(None)

    def test_split_constructor_routes_its_request_read_under_host_then_delivery_without_writing(self):
        with self.bound(True) as (service, db, h, d, events, agents, project):
            original = self.host._rows
            observations = []
            def rows():
                before = (self.host.db.total_changes, db.total_changes,
                          self.host.db.in_transaction, db.in_transaction)
                events.clear()
                value = original()
                observations.append((tuple(events), before,
                    (self.host.db.total_changes, db.total_changes,
                     self.host.db.in_transaction, db.in_transaction)))
                return value
            with patch.object(self.host, '_rows', rows):
                adapter.ClaudeMod(self.host.bridge_host)
            self.assertEqual(len(observations), 1)
            acquisitions, before, after = observations[0]
            self.assertEqual(before, after, 'The constructor request read wrote or began a transaction.')
            entered = [name for kind, name in acquisitions if kind == 'enter']
            self.assertEqual(set(entered), {'H', 'D'})
            self.assertEqual(entered[:2], ['H', 'D'])
            balance = {'H': 0, 'D': 0}
            for kind, name in acquisitions:
                if kind == 'enter':
                    if name == 'D':
                        self.assertGreater(balance['H'], 0)
                    balance[name] += 1
                else:
                    balance[name] -= 1
            self.assertEqual(balance, {'H': 0, 'D': 0})

    def prepare(self, service, agents, project, action):
        if action in ('connect', 'enroll'):
            pair = service.pair(AGENT, agents, 12345)
            data = dict(code=pair['pair_code'], native_id=NATIVE, project=project)
            if action == 'enroll':
                return lambda: service.call('enroll', data, agents=agents)
            enrollment = service.call('enroll', data, agents=agents)
            return lambda: service.call('connect', dict(native_id=NATIVE, project=project),
                                        enrollment['token'], agents)
        setup = service.setup_code(12345, True)
        grant = service.call('setup', dict(code=setup['pair_code']), port=12345)
        registration = dict(native_id=NATIVE, project=project, client_id=CLIENT, connection_seq=1,
                            peer_protocol=1, lifecycle_protocol=2)
        enrollment = service.call('register', registration, grant['grant'], agents)
        calls = {
            'pair': lambda: service.pair(AGENT, agents, 12345),
            'setup_code': lambda: service.setup_code(12345),
            'setup_status': lambda: service.setup_status(agents),
            'revoke': service.revoke,
            'capability': lambda: service.capability(AGENT, agents[AGENT]),
            'peer_capability': lambda: service.peer_capability(AGENT, agents[AGENT]),
            'any_ready': service.any_ready,
            'poll': lambda: service.poll_call(dict(generation=enrollment['generation'], native_id=NATIVE,
                project=project, accept=False, client_id=CLIENT), enrollment['token'], agents),
            'decision': lambda: service.call('decision', dict(native_id=NATIVE, query=True),
                                            enrollment['token'], agents),
            'register': lambda: service.call('register', dict(registration, connection_seq=2), grant['grant'], agents),
        }
        if action == 'setup':
            fresh = service.setup_code(12345, True)
            return lambda: service.call('setup', dict(code=fresh['pair_code']), port=12345)
        return calls[action]

    def test_all_fifteen_real_contexts_enter_host_before_delivery_on_two_files(self):
        for label, action, target in CASES:
            with self.subTest(region=label), self.bound(True) as fixture:
                service, db, h, d, events, agents, project = fixture
                # Seed independently of the rule under proof. A removed scope
                # must fail at the named action, not during its enrollment setup.
                h.enforce = d.enforce = False
                invoke = self.prepare(service, agents, project, action)
                h.enforce = d.enforce = True
                events.clear()
                original = delivery_records.DeliveryRecords.claude_connection_context
                visits = []
                @contextmanager
                def checked(view, mode='shared'):
                    self.assertIs(view.db, db)
                    self.assertGreater(h.depth, 0, label)
                    self.assertGreater(d.depth, 0, label)
                    visits.append(label)
                    with original(view, mode):
                        yield
                    self.assertGreater(h.depth, 0, 'H must span the original context exit.')
                with patch.object(delivery_records.DeliveryRecords, 'claude_connection_context', checked):
                    invoke()
                expected = 2 if action in ('poll', 'register', 'connect', 'enroll') else 1
                self.assertEqual(len(visits), expected)
                self.assertGreaterEqual(len(visits), target)
                # A depth-zero acquisition/release defines the outer trace.
                # Every re-entry is still validated; none is ignored by name.
                depth = {'H': 0, 'D': 0}
                outer = []
                for kind, name in events:
                    self.assertIn(name, depth)
                    if kind == 'enter':
                        if name == 'H' and depth['H'] == 0:
                            self.assertEqual(depth['D'], 0, 'A first H acquisition occurred under D.')
                        if name == 'D':
                            self.assertGreater(depth['H'], 0, 'D was acquired without H.')
                        if depth[name] == 0:
                            outer.append((kind, name))
                        depth[name] += 1
                    else:
                        self.assertEqual(kind, 'exit')
                        self.assertGreater(depth[name], 0, 'An unmatched release occurred.')
                        depth[name] -= 1
                        if depth[name] == 0:
                            if name == 'H':
                                self.assertEqual(depth['D'], 0, 'H was released while D remained held.')
                            outer.append((kind, name))
                self.assertEqual(depth, {'H': 0, 'D': 0})
                self.assertEqual(outer, [('enter', 'H'), ('enter', 'D'), ('exit', 'D'), ('exit', 'H')] * expected)
                self.assertFalse(db.in_transaction)
                self.assertFalse(self.host.db.in_transaction)

    def test_shared_regions_keep_exactly_the_original_single_lock_acquisitions(self):
        for label, action, _ in CASES:
            with self.subTest(region=label), self.bound(False) as fixture:
                service, _, _, _, events, agents, project = fixture
                invoke = self.prepare(service, agents, project, action)
                events.clear()
                invoke()
                expected = 2 if action in ('poll', 'register', 'connect', 'enroll') else 1
                self.assertEqual(events, [('enter', 'L'), ('exit', 'L')] * expected)

    def test_c10_decision_reaches_real_put_inside_the_shared_context(self):
        with self.bound(False) as fixture:
            service, db, lock, _, _, agents, project = fixture
            self.prepare(service, agents, project, 'decision')
            entry = service.active_entry(AGENT)
            ident = str(uuid.uuid4())
            row = dict(request_id=ident, agent=AGENT, created=NOW, state='queued', launched=True,
                       runtime='claude', transport=adapter.TRANSPORT, origin='owner', question='Fictional request.',
                       reply='', error='', mod_enrollment=entry['id'], mod_project=project)
            with db:
                db.execute('INSERT INTO requests VALUES (?,?)', (ident, json.dumps(row)))
            real_put, calls = service.put, []
            def checked(current, **kwargs):
                self.assertGreater(lock.depth, 0)
                self.assertTrue(db.in_transaction)
                calls.append(current['state'])
                return real_put(current, **kwargs)
            with patch.object(service, 'put', checked), \
                    patch.object(service, 'decision_access', return_value=AGENT):
                service.call('decision', dict(native_id=NATIVE, opted_out=True),
                             # Access is supplied as fixture evidence; the real
                             # decision, uncertainty and put route run unchanged.
                             agents=agents)
            self.assertEqual(calls, ['unknown'])
            self.assertEqual(json.loads(db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])['state'], 'unknown')

    def test_c09_real_admitted_peer_authorization_runs_in_the_final_ordered_claim(self):
        with self.bound(False) as fixture:
            service, db, lock, _, _, agents, project = fixture
            self.prepare(service, agents, project, 'poll')
            enrollment = service.active_entry(AGENT)
            with tempfile.TemporaryDirectory(prefix='admitted-peer-', dir=str(self.root)) as folder:
                root = Path(folder)
                transcripts = root / 'claude' / 'fictional'
                transcripts.mkdir(parents=True)
                (transcripts / (NATIVE + '.jsonl')).write_text(json.dumps(dict(
                    type='custom-title', customTitle='Fictional', sessionId=NATIVE, cwd=project)) + '\n', encoding='utf-8')
                codex = root / 'codex'
                (codex / 'sessions').mkdir(parents=True)
                facts = {AGENT: dict(capability='reachable', reason='', supported_transport='claude_mod',
                                    mod_enrollment=enrollment['id'], project=project)}
                directory = chat_directory.ChatDirectory(str(codex), str(transcripts.parent),
                    policy={'history_days': 'all'}, codex_sessions=str(codex / 'sessions'),
                    live_snapshot=lambda: facts)
                bridge = peer_bridge.SharedBridge(self.host.bridge_host, directory,
                                                   peers=self.host.peers, mods=service)
                service.bind_bridges(shared=bridge, peers=self.host.peers, reply_delivery=None)
                with lock, db:
                    initialized = peer_bridge.initialize_service(db, {'history_days': 'all'})
                    credential = peer_bridge.service_credential(db, initialized['credential_id'])
                for _ in range(30):
                    if directory.refresh(force=True)['complete']:
                        break
                self.assertTrue(directory.status()['complete'])
                target = next(row for row in directory.list_agents()['agents'] if row['agent_id'] == AGENT)
                sent = bridge.send(credential, AGENT, target['identity_revision'], 'Fictional admitted question.',
                                   str(uuid.uuid4()), 'Fictional requester')
                ident = db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                                   (sent['request_id'],)).fetchone()[0]
                real_authorize, calls = bridge.authorize_mod_claim_in_transaction, []
                def authorize(row, entry, prepared, item):
                    self.assertGreater(lock.depth, 0)
                    self.assertTrue(db.in_transaction)
                    calls.append(row['request_id'])
                    return real_authorize(row, entry, prepared, item)
                # This credential is supplied as fixture evidence; admission,
                # preparation, final authorization and the actual put are real.
                entry = service.active_entry(AGENT)
                with patch.object(service, 'authenticate', return_value=entry), \
                        patch.object(bridge, 'authorize_mod_claim_in_transaction', authorize):
                    result = service.poll_call(dict(native_id=NATIVE, generation=entry['generation'],
                        client_id=CLIENT, project=project, accept=True), 'fixture-access', agents)
                self.assertEqual(calls, [ident])
                self.assertEqual(result['claim']['request_id'], ident)
                self.assertTrue(json.loads(db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])['launched'])
                self.assertFalse(db.in_transaction)
        source = Path(adapter.__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        callers = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                       and call.func.attr == 'authorize_mod_claim_in_transaction' for call in ast.walk(node)):
                    callers.append(node.name)
        self.assertEqual(callers, ['poll'])

    def test_c09_mounted_native_busy_statement_runs_under_the_final_ordered_claim(self):
        for split in (False, True):
            with self.subTest(split=split), self.bound(split) as fixture:
                service, db, h, d, _, agents, project = fixture
                invoke = self.prepare(service, agents, project, 'poll')
                native = object.__new__(ClaudeAttachmentAdapter)
                native._mounted = True
                native._owner = type('Owner', (), {'lock': h})()
                native._db = self.host.db
                # The actual mounted busy reader over its native schema. This
                # does not qualify a handout or an attachment-store commit.
                with self.host.db:
                    for statement in native_adapter.DDL.values():
                        self.host.db.execute(statement)
                    self.host.db.execute('INSERT INTO ' + VERSION + ' VALUES (1,1)')
                self.host.attachments.bind((native, None))
                real_busy, observations = native.busy, []
                statement = ('SELECT owner_request_id,agent_id,busy,record\n'
                    '            FROM main.' + native_adapter.CLAUDE_CLAIMS + ' INDEXED BY '
                    + native_adapter.BUSY_INDEX + ' WHERE agent_id=? AND busy=1 LIMIT 2')
                original_context = delivery_records.DeliveryRecords.claude_connection_context
                visits = []
                @contextmanager
                def context(view, mode='shared'):
                    visits.append(view.db)
                    with original_context(view, mode):
                        yield
                def busy(agent):
                    self.assertGreater(h.depth, 0, 'C09 busy read lost H.')
                    if split:
                        self.assertGreater(d.depth, 0, 'C09 busy read lost D.')
                    self.assertTrue(db.in_transaction, 'C09 busy read left the claim transaction.')
                    traced = []
                    self.host.db.set_trace_callback(traced.append)
                    try:
                        result = real_busy(agent)
                    finally:
                        self.host.db.set_trace_callback(None)
                    expected = statement.replace('?', "'" + agent + "'")
                    self.assertIn(expected, traced, 'The mounted native indexed busy statement did not run.')
                    observations.append((agent, result, len(visits)))
                    return result
                try:
                    with patch.object(native, 'busy', busy), patch.object(
                            delivery_records.DeliveryRecords, 'claude_connection_context', context):
                        result = invoke()
                    self.assertIsNone(result['claim'])
                    self.assertEqual(observations, [(AGENT, False, 2)])
                    self.assertEqual(visits, [db, db])
                    self.assertFalse(db.in_transaction or self.host.db.in_transaction)
                finally:
                    self.host.attachments.bind(None)
                    with self.host.db:
                        self.host.db.execute('DROP INDEX ' + native_adapter.BUSY_INDEX)
                        self.host.db.execute('DROP TABLE ' + native_adapter.CLAUDE_CLAIMS)
                        self.host.db.execute('DROP TABLE ' + VERSION)

    def test_c12_and_c15_real_attachment_busy_refusal_keeps_the_original_binding(self):
        for split in (False, True):
            for action in ('register', 'connect'):
                with self.subTest(split=split, action=action), self.bound(split, child=True) as fixture:
                    service, db, h, d, _, agents, project = fixture
                    self.prepare(service, agents, project, action)
                    native = object.__new__(ClaudeAttachmentAdapter)
                    native._mounted, native._owner, native._db = True, type('Owner', (), {'lock': h})(), self.host.db
                    # This storage-only fixture exercises the real busy method
                    # and SQL; it is not a mounted native handout producer.
                    self.host.attachments.bind((native, None))
                    real_busy, calls = native.busy, []
                    def busy(agent):
                        self.assertGreater(h.depth, 0)
                        self.assertGreater(d.depth, 0)
                        calls.append(agent)
                        return real_busy(agent)
                    root = str(self.project)
                    moved_agents = {AGENT: dict(agents[AGENT], cwd=root)}
                    before = db.execute('SELECT * FROM claude_mod_enrollments ORDER BY id').fetchall()
                    # A shadowed authority is a real unavailable/busy result.
                    # The existing host service fails closed; no pretend busy
                    # return or native claim is supplied by this fixture.
                    self.host.db.execute('CREATE TEMP TABLE ' + VERSION + '(fixture INTEGER)')
                    try:
                        with patch.object(native, 'busy', busy), \
                                patch.object(service, '_launch_proof', return_value={'fictional': True}), \
                                patch.object(service, '_launch_proven', return_value=True), \
                                self.assertRaises(adapter.ModError) as refused:
                            if action == 'register':
                                grant_id = service.active_entry(AGENT)['grant_id']
                                grant = db.execute('SELECT token_hash FROM claude_mod_grants WHERE id=?', (grant_id,)).fetchone()
                                self.assertIsNotNone(grant)
                                with patch.object(service, 'registration_access', return_value=(grant_id, True)):
                                    service.call('register', dict(native_id=NATIVE, project=root, client_id=CLIENT,
                                        connection_seq=2, peer_protocol=1, lifecycle_protocol=2), 'fixture-access', moved_agents)
                            else:
                                entry = service.active_entry(AGENT)
                                with patch.object(service, 'authenticate', return_value=entry):
                                    service.call('connect', dict(native_id=NATIVE, project=root), 'fixture-access', moved_agents)
                        self.assertEqual((refused.exception.status, refused.exception.code), (409, 'move_pending'))
                        self.assertEqual(str(refused.exception),
                            'This chat has an earlier Motet request still open. It moves to its project folder '
                            "once the plugin has reported that request's outcome from its earlier folder.")
                    finally:
                        self.host.db.execute('DROP TABLE temp.' + VERSION)
                    self.assertEqual(calls, [AGENT])
                    self.assertEqual(db.execute('SELECT * FROM claude_mod_enrollments ORDER BY id').fetchall(), before)
                    self.assertFalse(db.in_transaction)
                    self.assertFalse(self.host.db.in_transaction)

    def test_two_file_real_poll_and_native_scope_exclude_each_other_in_both_orders(self):
        # Mutex spans on two files, not accepted two-file delivery persistence.
        with self.bound(True) as fixture:
            service, db, h, d, _, agents, project = fixture
            invoke = self.prepare(service, agents, project, 'poll')
            views = StorageViews.split(self.host.db, h, db, d)
            original_context = delivery_records.DeliveryRecords.claude_connection_context
            real_maintain = service.maintain
            for direction in ('poll_first', 'native_first'):
                phases = (1, 2) if direction == 'poll_first' else (1,)
                for phase in phases:
                    for iteration in range(20):
                        with self.subTest(direction=direction, poll_context=phase, iteration=iteration):
                            held, attempted = threading.Event(), threading.Event()
                            release, entered = threading.Event(), threading.Event()
                            errors, order, visits = [], [], []
                            target = [None]

                            def wait(event, label):
                                if not event.wait(3):
                                    raise AssertionError('Bounded ordered-region wait expired: ' + label)

                            def first_host_attempt():
                                if threading.current_thread() is not target[0] or attempted.is_set():
                                    return
                                # Check the actual competing mutex before
                                # reporting its attempt; no ownership API.
                                acquired = h.inner.acquire(blocking=False)
                                if acquired:
                                    h.inner.release()
                                    raise AssertionError('The other real region did not retain H.')
                                order.append('attempt')
                                attempted.set()

                            def maintain():
                                real_maintain()
                                visits.append('maintain')
                                if direction == 'poll_first' and len(visits) == phase:
                                    order.append('poll-paused')
                                    held.set()
                                    wait(release, 'release the paused poll')

                            @contextmanager
                            def context(view, mode='shared'):
                                number = len(visits) + 1
                                with original_context(view, mode):
                                    yield
                                order.append(('poll-context-exit', number))

                            def guarded(operation):
                                try:
                                    operation()
                                except BaseException as error:
                                    errors.append(error)
                                    # A regression wakes the harness instead of
                                    # spending its wait budget on every trial.
                                    held.set()
                                    attempted.set()
                                    release.set()

                            def native():
                                with _crossing_scope(views):
                                    entered.set()
                                    if direction == 'native_first':
                                        order.append('native-paused')
                                        held.set()
                                        wait(release, 'release the native scope')
                                        order.append('native-ending')
                                    else:
                                        order.append('native-entered')

                            poll = threading.Thread(target=lambda: guarded(invoke), daemon=True)
                            native_thread = threading.Thread(target=lambda: guarded(native), daemon=True)
                            first, second = ((poll, native_thread) if direction == 'poll_first'
                                             else (native_thread, poll))
                            target[0] = second
                            h.attempt_hook = first_host_attempt
                            try:
                                with patch.object(service, 'maintain', maintain), \
                                        patch.object(delivery_records.DeliveryRecords,
                                                     'claude_connection_context', context):
                                    first.start()
                                    wait(held, 'the first real region reached its pause')
                                    second.start()
                                    wait(attempted, 'the competing H acquisition was attempted')
                                    if direction == 'poll_first':
                                        self.assertFalse(entered.is_set())
                                    else:
                                        self.assertEqual(visits, [])
                                    release.set()
                                    first.join(3)
                                    second.join(3)
                            finally:
                                release.set()
                                h.attempt_hook = None
                                for thread in (first, second):
                                    if thread.ident is not None:
                                        thread.join(3)
                            self.assertFalse(first.is_alive(), 'The first ordered-region thread did not stop.')
                            self.assertFalse(second.is_alive(), 'The second ordered-region thread did not stop.')
                            self.assertEqual(errors, [], repr(errors))
                            self.assertEqual(visits, ['maintain', 'maintain'])
                            if direction == 'poll_first':
                                self.assertLess(order.index(('poll-context-exit', phase)),
                                                order.index('native-entered'))
                            else:
                                self.assertLess(order.index('attempt'), order.index('native-ending'))
                                self.assertLess(order.index('native-ending'),
                                                order.index(('poll-context-exit', 1)))
                            self.assertFalse(db.in_transaction)
                            self.assertFalse(self.host.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
