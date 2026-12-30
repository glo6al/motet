"""Disposable released-reader child. It imports no current product code."""
from contextlib import contextmanager
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import sqlite3
import stat
import sys
import threading
import time
from types import SimpleNamespace
import uuid
from unittest.mock import patch

RELEASED_COMMIT = '86e51dd266cd477db656cff76f1ff9d74f27d730'
PROJECT_PREFIXES = ('officer_', 'attachments_', 'peer_', 'claude_', 'codex_', 'antigravity_', 'duplum')


def private_folder(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def bootstrap(config):
    released = os.environ.get('DUPLUM_RELEASED_TREE')
    if not released:
        raise ValueError('DUPLUM_RELEASED_TREE must name the exact released export.')
    released = Path(released).resolve(strict=True)
    if not (released / 'src' / 'officer_messaging.py').is_file():
        raise ValueError('The released source export is incomplete.')
    root = Path(config['fixture_root']).resolve(strict=True)
    marker = root / '.downgrade-fixture.json'
    identity = marker.lstat()
    if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1:
        raise ValueError('The disposable fixture marker is unavailable.')
    expected = dict(version=1, nonce=config['fixture_nonce'], cohort=config['cohort'], root=str(root))
    if type(expected['nonce']) is not str or len(expected['nonce']) < 16 or json.loads(marker.read_text(encoding='utf-8')) != expected:
        raise ValueError('The disposable fixture marker does not match this command.')
    for key in ('state_dir', 'sessions_dir'):
        Path(config[key]).resolve().relative_to(root)
    home = private_folder(root / 'released-home')
    for key in ('HOME', 'USERPROFILE'):
        os.environ[key] = str(home)
    os.environ['CODEX_HOME'] = str(home / '.codex')
    os.environ['CLAUDE_CONFIG_DIR'] = str(home / '.claude')
    os.environ['GEMINI_CLI_HOME'] = str(home / '.gemini')
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    sys.dont_write_bytecode = True
    # -I -S supplies only interpreter paths here; never add this test tree.
    interpreter_paths = [entry for entry in sys.path if entry and 'site-packages' not in Path(entry).parts]
    sys.path[:] = [str(released / 'src')] + interpreter_paths
    def no_programs(event, args):
        if event in ('subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn', 'pty.spawn'):
            raise RuntimeError('The released-reader fixture cannot execute provider programs.')
        if event in ('socket.connect', 'socket.bind', 'socket.sendto'):
            raise RuntimeError('The released-reader fixture cannot make network calls.')
    sys.addaudithook(no_programs)
    import officer_messaging
    import server
    import officer_actions
    import officer_conversation
    import attachments_owner_guards
    import attachments_owner_transport
    return SimpleNamespace(root=root, released=released, m=officer_messaging, server=server,
        actions=officer_actions, conversation=officer_conversation, guards=attachments_owner_guards,
        owner=attachments_owner_transport)


def module_origins(env):
    origins = {}
    for name, module in tuple(sys.modules.items()):
        if name != 'server' and not name.startswith(PROJECT_PREFIXES):
            continue
        filename = getattr(module, '__file__', None)
        if filename:
            origin = Path(filename).resolve()
            try:
                # One form on every system: relative to the export, forward slashes.
                origins[name] = origin.relative_to(env.released).as_posix()
            except ValueError:
                raise AssertionError('A project module came from outside the released export.') from None
    return origins


def archive_api(config):
    path = Path(config['archive_helper']).resolve(strict=True)
    return SimpleNamespace(**{name: value for name, value in runpy.run_path(str(path)).items()
                              if not name.startswith('__')})


def guard_predicate(env):
    expression = env.guards._protected('expired_controls', ('id',), 'candidate')
    def protected(conn, ident):
        return bool(conn.execute('SELECT ' + expression + ' FROM (SELECT ? AS id) AS candidate', (ident,)).fetchone()[0])
    return protected


@contextmanager
def opened(env, config, *, bind=True):
    store = env.m.MessagingStore(config['state_dir'], config['sessions_dir'])
    try:
        if bind and store._attachment_guard is not None:
            ledger = env.owner.OwnerAttachmentLedger(store.db, store.lock,
                guard=store._attachment_guard)
            store._native_owner_runtime = SimpleNamespace(ledger=ledger, stop=lambda: None)
        yield store
    finally:
        store.close()


def facts(store):
    """Every row of every table: a repeat may change nothing at all."""
    with store.lock:
        names = sorted(row[0] for row in store.db.execute(
            "SELECT name FROM main.sqlite_master WHERE type='table'"))
        return {name: store.db.execute('SELECT * FROM main."' + name.replace('"', '""') + '"').fetchall()
                for name in names}


def outcome(call):
    try:
        value = call()
        return dict(status=200, body=value, result_kind='return')
    except Exception as error:
        return dict(status=getattr(error, 'status', None), body={'error': str(error)},
                    result_kind=type(error).__name__)


def page_call(env, store, agent, question, ident):
    class Handler:
        path = '/agent-message'
        def host_ok(self): return True
        def owner_keyed(self): return True
        def body(self): return dict(agent=agent, question=question, request_id=ident)
        def send(self, status, body, *args, **kwargs):
            try:
                value = json.loads(body)
            except ValueError:
                value = {'error': body.decode('utf-8', 'replace')}  # the handler's plain-text answer
            self.result = dict(status=status, body=value, result_kind='http')
    handler = Handler()
    env.server.H.do_POST(handler)
    return handler.result


def session_call(env, ident, name, arguments, text='Repeat the fictional saved request.'):
    scope = {'scope': 'room'}
    snapshot = env.conversation.read_snapshot(env.server.HISTORY, scope, ident)
    session = env.actions.Session(env.server, ident, text, scope, snapshot, authorized=True)
    # Session tools return an ordinary result, not an HTTP status.
    value = session.call(name, arguments)
    return dict(status=None, body=value, result_kind='session_tool')


def seed_unsent(env, store, agent, number):
    """A genuinely eligible retry source, written by the release's own session in this process.

    The chat's queue is reported unavailable for this one send, so the release
    refuses it as not sent and records it as the message a "try again" resends.
    """
    source = str(uuid.uuid4())
    original = store.owner_capabilities
    store.owner_capabilities = lambda *args, **kwargs: {'actions': {'queue': {
        'available': False, 'reason': 'The fictional chat cannot take a queued message right now.'}}}
    try:
        result = session_call(env, source, 'relay_question',
                              dict(agent=agent, question='Motet: Fictional unsent item ' + str(number) + '.'),
                              text='Ask the fictional chat about item ' + str(number) + '.')
    finally:
        store.owner_capabilities = original
    offered = env.server.officer_last_unsent()
    if result['body'].get('delivery') != 'not_submitted' or not offered or offered['request_id'] != source:
        raise AssertionError('The release did not record an eligible unsent source.')
    return source


def retry_offer(env):
    offered = env.server.officer_last_unsent()
    return offered['request_id'] if offered else None


def started(store):
    """What the release's start() sets after a successful provider probe.

    start() itself would run the provider program and a worker thread; here the
    result is set directly, so a repeat that the release did not refuse would
    really be taken as a send.
    """
    store.available, store.codex_available, store.reason = True, True, ''


def exercise(env, config):
    results = []
    with opened(env, config) as store:
        started(store)
        if config.get('compare_put_back'):
            refresh_capacity(store)
        runtime = env.server
        runtime.MESSAGING, runtime.HISTORY = store, None
        runtime.AGENTS.clear()
        launches = []
        original = env.m.subprocess.Popen
        def forbidden(*args, **kwargs):
            launches.append(True)
            raise AssertionError('An old bound-ID repeat attempted a provider launch.')
        env.m.subprocess.Popen = forbidden
        try:
            for ident in config['ids']:
                target = config.get('repeat_rows', {}).get(ident, {})
                agent = target.get('agent', 'x:11111111-1111-4111-8111-111111111111')
                question = target.get('question', 'Repeat the fictional saved request.')
                runtime.AGENTS[agent] = dict(runtime='Claude' if agent.startswith('c:') else 'Codex', name='Fictional chat')
                calls = (
                    # The page's send action, through the real HTTP handler.
                    ('page', lambda: page_call(env, store, agent, question, ident)),
                    # The retry action ("try again"), as a Motet request carrying the old ID,
                    # with a genuinely eligible unsent message waiting to be resent.
                    ('retry', lambda: session_call(env, ident, 'retry_unsent', {}, text='try again')),
                    # A direct resubmission to the store, as an owner.
                    ('direct', lambda: outcome(lambda: store.submit(agent, question, ident, dict(runtime.AGENTS), author='owner'))),
                    # The same ID offered as a live control, the other owner ID space.
                    ('control', lambda: outcome(lambda: store.submit_control(
                        'steer', agent, 'A fictional control.', ident, dict(runtime.AGENTS)))),
                )
                if config.get('compare_put_back'):
                    calls += (('changed_words', lambda: outcome(lambda: store.submit(
                        agent, 'Different fictional words.', ident, dict(runtime.AGENTS), author='owner'))),)
                for route, call in calls:
                    source = seed_unsent(env, store, agent, len(results)) if route == 'retry' else None
                    before = facts(store)
                    with store.lock:
                        reservation = store._attachment_reservation(ident)
                        protected = guard_predicate(env)(store.db, ident) if store._attachment_guard is not None else None
                    result = call()
                    after = facts(store)
                    with store.lock:
                        expired = store.db.execute('SELECT 1 FROM expired_controls WHERE id=?',
                                                   (ident,)).fetchone() is not None
                    results.append(dict(request_id=ident, route=route, result=result,
                                        changed=sorted(name for name in set(before) | set(after)
                                                       if before.get(name) != after.get(name)),
                                        rows_with_id={name: sum(ident in row for row in rows)
                                                      for name, rows in after.items()},
                                        launches=len(launches), expired_entry=expired,
                                        retry_source=source, retry_offered_after=retry_offer(env) if source else None,
                                        reservation_state=reservation, native_guard_predicate=protected))
            control = retry_control(env, store, agent)
            if config.get('compare_put_back'):
                fresh_id = config['fresh_id']
                control['fresh'] = outcome(lambda: store.submit(agent, 'A fresh fictional request.', fresh_id,
                                                               dict(runtime.AGENTS), author='owner'))
        finally:
            env.m.subprocess.Popen = original
        return dict(repeats=results, launches=len(launches), guard=store._attachment_guard is not None,
                    retry_control=control, retry_sources=retry_sources(env, store, config))


def retry_control(env, store, agent):
    """The same seeded source, retried under a fresh ID, reaches the release's resend branch."""
    source = seed_unsent(env, store, agent, 'control')
    fresh = str(uuid.uuid4())
    before = facts(store)
    result = session_call(env, fresh, 'retry_unsent', {}, text='try again')
    after = facts(store)
    with store.lock:
        row = store.db.execute('SELECT data FROM requests WHERE id=?', (fresh,)).fetchone()
        decision = json.loads(store.db.execute('SELECT decision FROM asks WHERE id=?', (source,)).fetchone()[0])
    return dict(source=source, request_id=fresh, result=result, delivered=json.loads(row[0]) if row else None,
                source_state=decision['unsent']['state'], retried_by=decision['unsent'].get('retried_by'),
                changed=sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name)))


def retry_sources(env, store, config):
    """Would the release ever offer a bound ID's own message as the one to resend?

    It offers only the newest relay ask. Each bound ID's ask is made the only
    candidate in a transaction that is rolled back, and the release's own
    selection is asked. Every relay decision is fenced to the boot of the
    process that wrote it, so the same is asked again with the fence rewritten
    to this process's boot, which no real fold-back can produce.
    """
    answers = {}
    fence = env.server.officer_context_fence()
    with store.lock:
        for ident in config['ids']:
            raw = store.db.execute('SELECT decision FROM asks WHERE id=?', (ident,)).fetchone()
            if raw is None or raw[0] is None:
                answers[ident] = dict(ask=False)
                continue
            decision = json.loads(raw[0])
            store.db.execute('BEGIN IMMEDIATE')
            try:
                store.db.execute('DELETE FROM main.asks WHERE id != ? AND ' + store._unreserved('asks.id'), (ident,))
                offered = retry_offer(env)
                if isinstance(decision, dict) and decision.get('context_fence') is not None:
                    store.db.execute('UPDATE main.asks SET decision=? WHERE id=?',
                                     (json.dumps(dict(decision, context_fence=fence), sort_keys=True), ident))
                same_boot = retry_offer(env)
            finally:
                store.db.rollback()
            unsent = decision.get('unsent') if isinstance(decision, dict) else None
            answers[ident] = dict(ask=True, kind=decision.get('kind') if isinstance(decision, dict) else None,
                                  unsent_state=unsent.get('state') if isinstance(unsent, dict) else None,
                                  fenced=isinstance(decision, dict) and decision.get('context_fence') is not None,
                                  offered=offered, offered_if_same_boot=same_boot)
    return answers


def inspect_store(env, config, *, prune=False):
    with opened(env, config) as store:
        with store.lock:
            if prune:
                store._prune(store._rows(), config['now'])
            snapshot = store.snapshot()
            expiry = store.db.execute('SELECT id FROM expired_controls ORDER BY id').fetchall()
            checked = archive_api(config).check(store.db, config['expected_anchor'], config['cohort'],
                                               released_guard_predicate=guard_predicate(env))
            return dict(snapshot=snapshot, expiry_ids=[row[0] for row in expiry], manifest=checked,
                        guard=store._attachment_guard is not None, facts=facts(store))


def put_back_parity(env, config):
    """Observe the carried IDs and genuine fresh-send controls."""
    if config['observation'] == 'routes':
        nonce = iter(range(1, 1000))
        with patch.object(uuid, 'uuid4', side_effect=lambda: uuid.UUID(int=(5 << 124) + next(nonce), version=4)):
            value = exercise(env, config)
        for row in value['repeats']:
            # Already qualified independently; the never-moved current file has no archive.
            row['rows_with_id'].pop('duplum_downgrade_archive', None)
        return value
    with opened(env, config) as store, store.lock:
        snapshots = []
        for now in config['retention_times']:
            with patch('time.time', return_value=now):
                store._prune(store._rows(), now)
                snapshots.append(dict(snapshot=store.snapshot(),
                    requests=dict(store.db.execute('SELECT id,data FROM requests')),
                    conflicts=store.db.execute('SELECT * FROM peer_reply_admissions ORDER BY request_id').fetchall(),
                    protection=store.db.execute('SELECT * FROM owner_attachment_outcomes ORDER BY owner_request_id').fetchall()))
        return dict(retention=snapshots)


def prepare(env, config):
    with opened(env, config, bind=False) as store:
        helper = archive_api(config)
        data = helper.snapshot(store.db)
        manifest = helper.prepare(store.db, data, config['cohort'], guard_predicate(env))
        return dict(manifest=manifest, guard=store._attachment_guard is not None)


def forward(env, config):
    with opened(env, config, bind=False) as store:
        helper = archive_api(config)
        restored = helper.restore(store.db, config['expected_anchor'], config['cohort'],
                                   released_guard_predicate=guard_predicate(env))
        return dict(restored=restored, data=helper.snapshot(store.db))


def blocked_expiry(env, config):
    messages = {
        'native_message': 'owner request storage protection conflict',
        'unrelated': 'fictional unrelated expiry refusal',
    }
    case = config.get('expiry_failure')
    if case not in messages:
        raise ValueError('Choose one fixed expiry-refusal fixture.')
    with opened(env, config, bind=False) as store:
        helper = archive_api(config)
        data = helper.snapshot(store.db)
        # TEMP state is intentionally installed after the released opener has
        # validated the real guard. Neither caller SQL nor a durable guard edit
        # is accepted by this negative fixture command.
        message = messages[case]
        with store.lock:
            store.db.execute('CREATE TEMP TRIGGER downgrade_fixture_expiry_refusal '
                'BEFORE INSERT ON main.expired_controls BEGIN SELECT RAISE(ABORT, '
                + "'" + message + "'); END")
            before = {ident: guard_predicate(env)(store.db, ident) if store._attachment_guard is not None else None
                      for ident in config['ids']}
        result = outcome(lambda: helper.prepare(store.db, data, config['cohort'], guard_predicate(env)))
        return dict(result=result, native_guard_predicates=before, facts=facts(store))


def lose_native_protection(env, config):
    with opened(env, config, bind=False) as store:
        predicate = guard_predicate(env)
        with store.lock, store.db:
            store.db.execute('BEGIN IMMEDIATE')
            for ident in config['ids']:
                store.db.execute('DELETE FROM owner_attachment_links WHERE owner_request_id=?', (ident,))
                store.db.execute('DELETE FROM owner_attachment_outcomes WHERE owner_request_id=?', (ident,))
        with store.lock:
            remaining = {ident: predicate(store.db, ident) for ident in config['ids']}
        before = facts(store)
        result = outcome(lambda: archive_api(config).restore(store.db, config['expected_anchor'],
            config['cohort'], released_guard_predicate=predicate))
        after = facts(store)
        return dict(result=result, native_guard_predicates=remaining, facts=after, unchanged=after == before)


def transcript(env, config, native):
    path = Path(config['sessions_dir']) / ('rollout-' + native + '.jsonl')
    private_folder(path.parent)
    project = private_folder(env.root / 'released-project')
    record = dict(type='session_meta', payload=dict(id=native, cwd=str(project), source='vscode', originator='Codex Desktop'))
    path.write_text(json.dumps(record) + '\n', encoding='utf-8')
    if os.name != 'nt':
        path.chmod(0o600)
    return path, project


def claude_owner(env, store, project):
    native = str(uuid.uuid4())
    agent = 'c:' + native
    agents = {agent: dict(runtime='Claude', name='Fictional plugin chat', cwd=str(project))}
    paired = store.mods.pair(agent, agents, 49153)
    session = store.mods.call('enroll', dict(code=paired['pair_code'], native_id=native, project=str(project)),
                              agents=agents, port=49153)
    refresh_capacity(store)
    identity = str(uuid.uuid4())
    sent = store.owner_action('queue', agent, 'A fresh fictional owner instruction.', identity, agents, author='owner')
    retained = next(row for row in store._rows() if row['request_id'] == identity)
    return dict(request_id=identity, state=sent['state'], transport=retained.get('transport'))


def refresh_capacity(store):
    runtime = getattr(store, '_native_owner_runtime', None)
    if runtime is not None:
        runtime.ledger.rebuild_directory()


def claude_peer_smoke(env, store, config):
    import peer_bridge
    native, client = str(uuid.uuid4()), str(uuid.uuid4())
    project = private_folder(env.root / 'released-plugin-project')
    agent = 'c:' + native
    agents = {agent: dict(runtime='Claude', name='Fictional plugin recipient', cwd=str(project))}
    setup = store.mods.setup_code(49153, peer_receive=True)
    grant = store.mods.call('setup', {'code': setup['pair_code']}, port=49153)
    registration = store.mods.call('register', dict(native_id=native, project=str(project),
        client_id=client, connection_seq=1, peer_protocol=1, lifecycle_protocol=2),
        token=grant['grant'], agents=agents)
    with store.lock, store.db:
        service = (peer_bridge.issue_service_credential(store.db) if store.shared.enabled else
                   peer_bridge.initialize_service(store.db, {'history_days': 'all'}))
        auth = peer_bridge.service_credential(store.db, service['credential_id'])
        entry = store.mods.active_entry(agent)
    target = dict(agent_id=agent, native_id=native, provider='claude', name='Fictional plugin recipient',
        project=str(project), project_id=peer_bridge.digest(str(project).encode()), project_label=project.name,
        identity_revision=peer_bridge.digest(native.encode()), capability='reachable', reason='',
        supported_transport='claude_mod', identity=dict(mod_enrollment=entry['id']))
    class Directory:
        lock = threading.RLock()
        _entries = {agent: target}
        def resolve(self, ident, revision, require_reachable=True):
            if ident != agent or revision != target['identity_revision']:
                raise peer_bridge.PeerError(409, 'The fictional plugin target changed.')
            return copy.deepcopy(target)
    store.shared.directory = Directory()
    request_id = str(uuid.uuid4())
    refresh_capacity(store)
    sent = store.shared.send(auth, agent, target['identity_revision'], 'A fictional plugin peer question.', request_id)
    refresh_capacity(store)
    poll = store.mods.call('poll', dict(generation=registration['generation'], native_id=native,
        project=str(project), accept=True, client_id=client), token=registration['token'], agents=agents)
    claim = poll['claim']
    if not claim:
        raise AssertionError('The released plugin did not claim its fresh peer request.')
    completed = store.mods.call('event', dict(generation=registration['generation'], native_id=native,
        client_id=client, request_id=claim['request_id'], attempt_id=claim['attempt_id'], kind='completed',
        turn_id='fictional-plugin-turn', outcome='answered',
        answer='WATCH_REPLY ' + claim['request_id'] + '\nFictional answer.',
        event_id=str(uuid.uuid4()), occurred_at=int(time.time() * 1000)), token=registration['token'], agents=agents)
    answer = store.shared.result(request_id)
    return dict(status='ran', route='claude_plugin', initial=sent['state'], state=answer['state'],
                reply=answer['reply'], launches=0, receipt=completed,
                codex_subset='Released Codex transcript checking is unavailable on this platform.')


def peer_smoke(env, store, config):
    if not env.m.codex_records_checkable():
        return claude_peer_smoke(env, store, config)
    import peer_bridge
    natives = [str(uuid.uuid4()), str(uuid.uuid4())]
    prepared = [transcript(env, config, native) for native in natives]
    client_id = str(uuid.uuid4())
    if store.shared.enabled:
        class Directory:
            def __init__(self):
                self._entries = {}
                self.lock = threading.RLock()
            def resolve(self, ident, revision, require_reachable=True):
                target = self._entries[ident]
                if target['identity_revision'] != revision or (require_reachable and target['capability'] != 'reachable'):
                    raise peer_bridge.PeerError(409, 'The fictional target changed.')
                return copy.deepcopy(target)
        directory = Directory()
        for number, (native, (path, project)) in enumerate(zip(natives, prepared)):
            st = path.stat()
            target = dict(agent_id='x:' + native, native_id=native, provider='codex',
                name='Fictional endpoint ' + str(number), project=str(project),
                project_id=peer_bridge.digest(str(project).encode()), project_label=project.name,
                identity_revision=peer_bridge.digest(native.encode()), capability='reachable', reason='',
                identity=dict(path=str(path), device=st.st_dev, inode=st.st_ino))
            directory._entries[target['agent_id']] = target
        store.shared.directory = directory
        target = directory._entries['x:' + natives[1]]
        with store.lock, store.db:
            credential = peer_bridge.issue_service_credential(store.db)
            auth = peer_bridge.service_credential(store.db, credential['credential_id'])
        refresh_capacity(store)
        sent = store.shared.send(auth, target['agent_id'], target['identity_revision'],
                                 'A fictional agent question.', client_id)
        with store.lock:
            transport_id = store.db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                                           (client_id,)).fetchone()[0]
        answer_for = lambda: store.shared.result(client_id)
        route = 'shared'
    else:
        endpoints = []
        for number, (native, (path, project)) in enumerate(zip(natives, prepared)):
            st = path.stat()
            identity = dict(path=str(path), device=st.st_dev, inode=st.st_ino)
            with store.lock:
                enrolled = peer_bridge.enroll(store.db, 'Fictional endpoint ' + str(number),
                                               'codex', native, str(project), identity)
                endpoints.append(store.peers._endpoint(enrolled['endpoint_id']))
        sent = store.peers.send(endpoints[0], endpoints[1]['id'], 'A fictional agent question.', client_id)
        with store.lock:
            transport_id = store.db.execute('SELECT transport_id FROM peer_requests WHERE sender=? AND client_id=?',
                                           (endpoints[0]['id'], client_id)).fetchone()[0]
        answer_for = lambda: store.peers.result(endpoints[0]['id'], client_id)
        route = 'legacy'
    with store.lock:
        row = next(row for row in store._rows() if row['request_id'] == transport_id)
    launches = []
    original = env.m.subprocess.Popen
    class Standin:
        def wait(self, timeout=None): return 0
    def launched(*args, **kwargs):
        launches.append(True)
        return Standin()
    env.m.subprocess.Popen = launched
    try:
        refresh_capacity(store)
        store.tick()
        with Path(row['path']).open('a', encoding='utf-8') as output:
            for kind, payload in (
                ('event_msg', dict(type='task_started', turn_id='fictional-turn')),
                ('response_item', dict(type='message', role='user', content=[dict(text=row['envelope'])])),
                ('event_msg', dict(type='task_complete', turn_id='fictional-turn',
                                  last_agent_message='WATCH_REPLY ' + transport_id + '\nFictional answer.'))):
                output.write(json.dumps(dict(type=kind, payload=payload)) + '\n')
        store.tick()
        answer = answer_for()
        store.tick()
    finally:
        env.m.subprocess.Popen = original
    return dict(status='ran', route=route, initial=sent['state'], state=answer['state'], reply=answer['reply'], launches=len(launches))


def attachment_smoke(env, store):
    if store._attachment_guard is None:
        with store.lock, store.db:
            store.db.execute('BEGIN IMMEDIATE')
            guard = env.guards.OwnerAttachmentGuard.install(store.db, store.lock)
        store._attachment_guard = guard
        ledger = env.owner.OwnerAttachmentLedger(store.db, store.lock, guard=guard)
        store._native_owner_runtime = SimpleNamespace(ledger=ledger, stop=lambda: None)
    else:
        ledger = store._native_owner_runtime.ledger
    message = 'Fictional attachment envelope; no provider invocation.'
    identity = str(uuid.uuid4())
    admission = env.owner.Admission(identity, 'attachment-fictional', 'claim-fictional', 'e' * 64,
        'f' * 64, hashlib.sha256(message.encode()).hexdigest(), 'codex', 'fictional-profile',
        'v1', 'b' * 64, 'x:' + str(uuid.uuid4()), 'Review the fictional note.', message, 'Fictional chat')
    ledger.rebuild_directory()
    result = ledger.admit(admission, now_ms=int(time.time() * 1000))
    return dict(request_id=identity, new_admission=result['new_admission'], state=result['outcome']['state'])


def smoke(env, config):
    with opened(env, config) as store:
        started(store)
        _, project = transcript(env, config, str(uuid.uuid4()))
        owner = claude_owner(env, store, project)
        # The peer-only tick must not accidentally dispatch the owner's plugin row.
        peer = peer_smoke(env, store, config)
        attachment = attachment_smoke(env, store)
        return dict(owner=owner, peer=peer, attachment=attachment,
                    guard=store._attachment_guard is not None)


def serializable(value):
    if isinstance(value, bytes):
        import base64
        return {'bytes_base64': base64.b64encode(value).decode('ascii')}
    if isinstance(value, (list, tuple)):
        return [serializable(item) for item in value]
    if isinstance(value, dict):
        return {key: serializable(item) for key, item in value.items()}
    return value


def prepare_and_exercise(env, config):
    """Repeat before any archive check, so the release alone decides each answer."""
    prepared = prepare(env, config)
    config['expected_anchor'] = prepared['manifest']['anchor']
    config['ids'] = prepared['manifest']['ids']
    return dict(prepare=prepared, exercise=exercise(env, config))


def qualify(env, config):
    result = prepare_and_exercise(env, config)
    result['inspect'] = inspect_store(env, config)
    result['smoke'] = smoke(env, config)
    result['after_smoke'] = inspect_store(env, config)
    config['now'] += env.m.RETENTION + 1
    result['prune'] = inspect_store(env, config, prune=True)
    result['forward'] = forward(env, config)
    return result


def retry_same_boot(env, config):
    """Drive the resend for every bound ID the release would offer if its fence matched.

    Not reachable after a real fold-back (the release always starts in a later
    boot); this shows what the resend would then do: send the saved words once
    under the new request's ID, and never write the bound ID itself.
    """
    with opened(env, config) as store:
        started(store)
        runtime = env.server
        runtime.MESSAGING, runtime.HISTORY = store, None
        runtime.AGENTS.clear()
        original = env.m.subprocess.Popen
        def forbidden(*args, **kwargs):
            raise AssertionError('A retry attempted a provider launch.')
        env.m.subprocess.Popen = forbidden
        results = []
        try:
            fence = env.server.officer_context_fence()
            for number, ident in enumerate(config['ids']):
                with store.lock:
                    raw = store.db.execute('SELECT decision FROM asks WHERE id=?', (ident,)).fetchone()
                decision = json.loads(raw[0]) if raw and raw[0] else None
                if not isinstance(decision, dict) or decision.get('context_fence') is None:
                    continue
                runtime.AGENTS[decision.get('agent')] = dict(runtime='Codex', name='Fictional chat')
                with store.lock, store.db:
                    store.db.execute('UPDATE main.asks SET decision=?,created=? WHERE id=?',
                                     (json.dumps(dict(decision, context_fence=fence), sort_keys=True),
                                      config['now'] + 1 + number, ident))
                if retry_offer(env) != ident:
                    continue
                fresh = str(uuid.uuid4())
                before = facts(store)
                result = session_call(env, fresh, 'retry_unsent', {}, text='try again')
                after = facts(store)
                with store.lock:
                    row = store.db.execute('SELECT data FROM requests WHERE id=?', (fresh,)).fetchone()
                    expired = store.db.execute('SELECT 1 FROM expired_controls WHERE id=?', (ident,)).fetchone() is not None
                results.append(dict(request_id=ident, retry_id=fresh, result=result,
                                    delivered=json.loads(row[0]) if row else None,
                                    saved_question=decision['unsent']['question'], expired_entry=expired,
                                    rows_with_id={name: sum(ident in item for item in rows) for name, rows in after.items()},
                                    changed=sorted(name for name in set(before) | set(after)
                                                   if before.get(name) != after.get(name))))
        finally:
            env.m.subprocess.Popen = original
        return dict(retries=results)


def forward_with_fault(env, config):
    """Going forward with a fault forced at one of its later steps.

    'expiry': the removal of an owned expired entry is refused by a temporary
    trigger, after the bindings were restored. 'drop': retiring the archive, the
    very last step, is refused by an authorizer.
    """
    with opened(env, config, bind=False) as store:
        with store.lock:
            if config['fault'] == 'expiry':
                store.db.execute('CREATE TEMP TRIGGER downgrade_fixture_forward_fault BEFORE DELETE ON '
                                 "main.expired_controls BEGIN SELECT RAISE(ABORT, 'fictional forced fault'); END")
            else:
                def refuse_drop(action, table, *rest):
                    if action == sqlite3.SQLITE_DROP_TABLE and table == 'duplum_downgrade_archive':
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                store.db.set_authorizer(refuse_drop)
        result = outcome(lambda: archive_api(config).restore(store.db, config['expected_anchor'], config['cohort'],
                                                             released_guard_predicate=guard_predicate(env)))
        with store.lock:
            store.db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)  # None clears it only from 3.11
            store.db.execute('DROP TRIGGER IF EXISTS temp.downgrade_fixture_forward_fault')
        return dict(result=result)


def expire_controls(env, config):
    """The release's own control retention while back: a later control, past retention."""
    if sys.platform != 'darwin':
        return dict(status='unsupported')
    config['now'] += env.m.RETENTION + 1
    with opened(env, config) as store:
        agent = config['agent']
        agents = {agent: dict(runtime='Codex', name='Fictional control target')}
        later = outcome(lambda: store.submit_control('steer', agent, 'A later fictional control.',
                                                     str(uuid.uuid4()), agents))
        with store.lock:
            return dict(status='ran', later=later, now=config['now'],
                        expired=[row[0] for row in store.db.execute('SELECT id FROM expired_controls ORDER BY id')],
                        controls=[row[0] for row in store.db.execute('SELECT id FROM controls ORDER BY id')])


def open_once(env, config):
    """Let the release open the file and do its own start-up writes, then close it."""
    with opened(env, config, bind=False):
        return {}


def stop_at(env, config):
    """Fold back or go forward, ending the process abruptly before statement number stop_at.

    A run with fewer statements than stop_at finishes and reports its count.
    """
    with opened(env, config, bind=False) as store:
        helper = archive_api(config)
        count = [0]

        def traced(statement):
            count[0] += 1
            if count[0] == config['stop_at']:
                os._exit(77)  # no rollback, no close: as a crash or a power cut
        predicate = guard_predicate(env)
        store.db.set_trace_callback(traced)
        if config['stage'] == 'prepare':
            result = helper.prepare(store.db, helper.snapshot(store.db), config['cohort'], predicate)
        else:
            result = helper.restore(store.db, config['expected_anchor'], config['cohort'],
                                    released_guard_predicate=predicate)
        store.db.set_trace_callback(None)
        return dict(statements=count[0], manifest=result)


def remove_expiry(env, config):
    """Remove one recorded expiry entry, as a later damaged file might."""
    with opened(env, config, bind=False) as store:
        with store.lock, store.db:
            removed = store.db.execute('DELETE FROM expired_controls WHERE id=?', (config['remove_id'],)).rowcount
        before = facts(store)
        result = outcome(lambda: archive_api(config).check(store.db, config['expected_anchor'],
            config['cohort'], released_guard_predicate=guard_predicate(env)))
        return dict(removed=removed, result=result, unchanged=facts(store) == before)


def control_expiry(env, config):
    if sys.platform != 'darwin':
        return dict(status='unsupported', reason='Released live-control retention requires macOS.')
    with opened(env, config) as store:
        native = str(uuid.uuid4())
        agent = 'x:' + native
        agents = {agent: dict(runtime='Codex', name='Fictional control target')}
        ident = config.get('control_id', str(uuid.uuid4()))
        # There is deliberately no transcript for this target: the real control
        # writer records a preflight refusal, without invoking the desktop bridge.
        first = store.submit_control('steer', agent, 'A fictional control.', ident, agents)
        config['now'] += env.m.RETENTION + 1
        second = store.submit_control('steer', agent, 'A later fictional control.', str(uuid.uuid4()), agents)
        with store.lock:
            present = store.db.execute('SELECT 1 FROM expired_controls WHERE id=?', (ident,)).fetchone() is not None
        return dict(status='ran', request_id=ident, first=first, later=second, expired=present)


def main():
    if len(sys.argv) != 2:
        raise ValueError('Choose one released-reader fixture command.')
    config = json.load(sys.stdin)
    if type(config) is not dict:
        raise ValueError('A fixture configuration is required.')
    env = bootstrap(config)
    if type(config.get('now')) not in (int, float) or not math.isfinite(config['now']):
        raise ValueError('A finite fixture clock is required.')
    time.time = lambda: config['now']
    commands = dict(prepare=prepare, exercise=exercise, inspect=inspect_store,
                    prune=lambda e, c: inspect_store(e, c, prune=True), forward=forward, smoke=smoke,
                    qualify=qualify, control_expiry=control_expiry, blocked_expiry=blocked_expiry,
                    lose_native_protection=lose_native_protection, remove_expiry=remove_expiry,
                    prepare_and_exercise=prepare_and_exercise, retry_same_boot=retry_same_boot,
                    forward_with_fault=forward_with_fault, expire_controls=expire_controls, stop_at=stop_at,
                    put_back_parity=put_back_parity,
                    open=open_once)
    if sys.argv[1] not in commands:
        raise ValueError('Unknown released-reader fixture command.')
    result = commands[sys.argv[1]](env, config)
    result.update(released_commit=RELEASED_COMMIT, module_origins=module_origins(env))
    print(json.dumps(serializable(result), sort_keys=True, allow_nan=False))


if __name__ == '__main__':
    main()
