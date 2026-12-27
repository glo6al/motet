"""Gated production owner HTTP and Claude mod routes on disposable local stores."""
from contextlib import ExitStack, closing
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout   # a separate class before Python 3.11
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode
import uuid

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

import server
import claude_attachment_adapter
import claude_mod
import peer_lifecycle
import private_storage as ps
from attachments_native_namespace import NativeNamespaceFence
from attachments_owner_transport import CLAUDE_CLAIMS
from attachments_types import AttachmentError
from loopback_http_fixture import LoopbackHTTPServer
from officer_messaging import MessagingStore
from test_attachments_owner_startup import ManualWorker

OWNER_KEY = 'fictional-owner-key'
PREFIX = '/api/attachments'
PDF = b'%PDF-1.4\nFictional orchard attachment.\n%%EOF'
QUESTION = 'Review the fictional orchard attachment.'
ANSWER = 'Fictional orchard answer.'


class QuietHandler(server.H):
    def log_message(self, *_):
        pass


def uid():
    return str(uuid.uuid4())


GIT_REFUSED = None


def _git_program():
    """The Git the product uses: /usr/bin/git on POSIX; on Windows Git for Windows installed for all users. On
    Windows a refusal is kept with what the lookup saw, so the tests fail with it instead of skipping."""
    global GIT_REFUSED
    if os.name != 'nt':
        return '/usr/bin/git' if os.path.exists('/usr/bin/git') else None
    import attachments_windows_git
    try:
        return attachments_windows_git.find()
    except attachments_windows_git.GitUnavailable as error:
        from windows_git_diagnosis import diagnosis
        GIT_REFUSED = 'Git for Windows was not accepted (%s).\n%s' % (error.code, diagnosis())
        return None


GIT = _git_program()


def _git_environment(home):
    if os.name != 'nt':
        return {'PATH': '/usr/bin:/bin', 'HOME': str(home), 'GIT_CONFIG_NOSYSTEM': '1',
                'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_TERMINAL_PROMPT': '0'}
    import attachments_windows_git
    return attachments_windows_git.environment(GIT)


@unittest.skipUnless((GIT or GIT_REFUSED) and (os.name == 'posix' or ps.folder_walk_available()),
                     'Requires the Git Motet uses (/usr/bin/git, or Git for Windows installed for all users) and private storage.')
class ClaudeAttachmentIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if GIT_REFUSED is not None:
            # Windows CI has Git for Windows installed for all users: not accepting it is a failure, not a skip.
            raise AssertionError(GIT_REFUSED)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory(prefix='claude-native-integration-'))
        self.home = Path(temp).resolve()
        self.project = self.home / 'orchard'
        if os.name == 'nt':
            ps.make_private_folder(str(self.project))
        else:
            self.project.mkdir(mode=0o700)
        self.stack.enter_context(patch.dict(os.environ, WATCH_DEMO='0'))
        # The fictional host never sends idle heartbeats while the test runs.
        self.stack.enter_context(patch.object(claude_mod, 'LEASE', 3600))
        self.stack.enter_context(patch.object(claude_attachment_adapter, 'SESSION_LEASE', 3600))
        subprocess.run([GIT, '-c', 'init.templateDir=', 'init', '-q', str(self.project)],
                       env=_git_environment(self.home), check=True, capture_output=True, timeout=30)
        (self.project / '.git/info').mkdir(exist_ok=True)
        (self.project / '.git/info/exclude').touch(mode=0o600)
        if os.name == 'nt':
            # The runner is elevated, so what Git and Python just made belongs to Administrators; a checkout made from
            # an ordinary window belongs to its user, which is what Motet asks for.
            subprocess.run('icacls "%s" /setowner "%%USERDOMAIN%%\\%%USERNAME%%" /T /C /Q' % self.project, shell=True,
                           check=True, capture_output=True, timeout=60)
        self.destination = 'c:' + uid()
        self.room = {self.destination: {'runtime': 'Claude', 'cwd': str(self.project), 'name': 'Fictional orchard'}}
        state = self.home / '.live-room'
        self.messaging = self.stack.enter_context(closing(MessagingStore(str(state), str(self.home / 'sessions'))))
        self.messaging.codex_available = False
        self.stack.enter_context(patch.multiple(server, HOME=str(self.home), KEY=OWNER_KEY, AGENTS=self.room,
            ATTACHMENTS_ENABLED=True, NATIVE_AGENT_ATTACHMENTS_ENABLED=True, OFFICER_DOCUMENTS_ENABLED=False,
            MESSAGING=self.messaging, CLAUDE_MANAGED=None, CLAUDE_MANAGED_ENABLED=False, CLAUDE_MANAGED_FAILED=False))
        self.attachments = self.stack.enter_context(closing(server.start_attachments()))
        self.stack.enter_context(patch.object(server, 'ATTACHMENTS', self.attachments))
        self.stack.callback(self.messaging.stop_native_attachment_runtime)
        self.httpd = LoopbackHTTPServer(('127.0.0.1', 0), QuietHandler)
        self.httpd.daemon_threads = False
        port = self.httpd.server_port
        self.stack.enter_context(patch.object(server, 'PORT', port))
        actual_connect = socket.socket.connect

        def loopback_only(sock, address):
            self.assertEqual(address, ('127.0.0.1', port))
            return actual_connect(sock, address)

        self.stack.enter_context(patch.object(socket.socket, 'connect', loopback_only))
        self.thread = threading.Thread(target=self.httpd.serve_forever, name='fictional-claude-http')
        self.thread.start()

        def close_http():
            self.httpd.shutdown()
            self.httpd.server_close()
            self.thread.join(30)
            self.assertFalse(self.thread.is_alive())

        self.stack.callback(close_http)

    def http(self, method, path, data=None, *, status=200, token=None, owner=True, headers=None):
        headers = dict(headers or {})
        if owner:
            headers['X-Live-Room-Key'] = OWNER_KEY
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        if isinstance(data, dict):
            headers['Content-Type'] = 'application/json'
            data = json.dumps(data).encode()
        with closing(HTTPConnection('127.0.0.1', self.httpd.server_port, timeout=12)) as client:
            client.request(method, path, data, headers)
            reply = client.getresponse()
            payload = reply.read()
            self.assertEqual(reply.status, status, payload)
            if path.startswith(PREFIX):
                self.assertEqual(set(reply.getheader('Cache-Control').split(', ')), {'no-store'})
        return json.loads(payload)

    def attach(self, method, path, data=None, **opts):
        return self.http(method, PREFIX + path, data, **opts)

    def start(self, *, manual=True):
        from attachments_native_composition import bind_native_composition

        if manual:
            # Advance checkpoints at explicit boundaries in tests that control worker state.
            def bind(*args, **kwargs):
                return bind_native_composition(*args, scheduler=ManualWorker, **kwargs)

            with patch('attachments_native_composition.bind_native_composition', side_effect=bind):
                runtime = server.start_native_attachment_maintenance(self.messaging, self.attachments)
            self.assertIsNotNone(runtime)
            self.assertIsInstance(runtime._worker, ManualWorker)
            self.assertEqual(runtime._worker.starts, 1)
        else:
            runtime = server.start_native_attachment_maintenance(self.messaging, self.attachments)
            self.assertIsNotNone(runtime)
            self.assertIsInstance(runtime._worker, threading.Thread)
        self.comp = self.messaging._native_composition
        self.assertIsNotNone(self.comp, self.messaging._native_composition_error)
        self.assertIsNotNone(self.comp.claude, self.messaging._native_composition_error)
        self.wait_for_directory()
        return runtime

    def wait_for_directory(self):
        runtime = self.comp.owner_runtime
        directory = runtime.ledger.directory
        deadline = time.monotonic() + 30
        while True:
            if isinstance(runtime._worker, ManualWorker):
                runtime.checkpoint()
            with self.messaging.lock:
                if runtime.state == 'ready' and directory.matches(directory.epoch()):
                    return
            if time.monotonic() >= deadline:
                self.fail('Native attachment directory did not publish its current epoch: ' + runtime.state)
            time.sleep(.01)

    def register(self, *, destination=None, lifecycle=2, client=None, seq=0, grant=None):
        destination = destination or self.destination
        if grant is None:
            setup = self.http('POST', '/claude-mod-setup', {})
            grant = self.http('POST', '/claude-mod/setup', {'code': setup['pair_code']}, owner=False)['grant']
        args = dict(native_id=destination[2:], project=str(self.project), client_id=client or uid(),
                    connection_seq=seq, lifecycle_protocol=lifecycle)
        result = self.http('POST', '/claude-mod/register', args, token=grant, owner=False)
        self.wait_for_directory()
        return {**args, **result, 'grant': grant}

    def selection(self, destination=None, **opts):
        return self.attach('GET', '/native/selection?' + urlencode(dict(destinationId=destination or self.destination)), **opts)

    def poll(self, session, accept=True):
        data = {k: session[k] for k in ('native_id', 'generation', 'client_id', 'project')}
        return self.http('POST', '/claude-mod/poll', dict(data, accept=accept), token=session['token'], owner=False)['claim']

    def event(self, session, claim, kind, *, status=200, **fields):
        data = {k: session[k] for k in ('native_id', 'generation', 'client_id')}
        data.update({k: claim[k] for k in ('request_id', 'attempt_id')}, kind=kind, **fields)
        return self.http('POST', '/claude-mod/event', data, token=session['token'], owner=False, status=status)

    @staticmethod
    def context(selection):
        return {k: selection['context'][k] for k in ('destinationId', 'scopeId')}

    def build(self, selection):
        context = self.context(selection)
        capability = self.attach('GET', '/capabilities?' + urlencode(dict(context, modelId='')))
        self.assertTrue(capability['available'], capability)
        chosen = {**context, 'modelId': None, 'conversationId': None, 'capabilityRevision': capability['capabilityRevision']}
        draft = self.attach('POST', '/drafts', chosen, status=201, headers={'Idempotency-Key': uid()})
        path = '/drafts/' + draft['id']
        caps = {'X-Attachment-Draft-Capability': draft['capability']}
        fence = dict(revision=draft['revision'], writerGeneration=draft['writerGeneration'], writerNonce=draft['writerNonce'])
        edited = self.attach('PATCH', path, dict(fence, text=QUESTION), headers=caps)
        fence['revision'] = edited['revision']
        meta = dict(name='fictional.pdf', mediaType='application/pdf', bytes=len(PDF), digest=hashlib.sha256(PDF).hexdigest())
        upload = self.attach('POST', path+'/upload-intents', {**fence, **meta}, status=201,
                             headers={**caps, 'Idempotency-Key': uid()})
        received = self.attach('PUT', path+'/uploads/'+upload['id'], PDF, headers={
            **caps, 'Content-Type': 'application/octet-stream',
            'X-Attachment-Writer-Nonce': fence['writerNonce'], 'X-Attachment-Writer-Generation': str(fence['writerGeneration']),
            'X-Attachment-Draft-Revision': str(upload['draftRevision']), 'X-Attachment-Upload-Fingerprint': upload['fingerprint'],
        })
        self.assertEqual(received['state'], 'ready')
        fence['revision'] = received['draftRevision']
        return draft, fence, caps

    def prepare(self, selection):
        draft, fence, caps = self.build(selection)
        key = uid()
        path = '/native/drafts/' + draft['id'] + '/send-intent'
        intent = self.attach('POST', path, fence, status=201, headers={**caps, 'Idempotency-Key': key})
        self.assertEqual(intent['observation']['request']['delivery'], 'not_started')
        self.attach('POST', path, fence, status=409, headers={**caps, 'Idempotency-Key': key})
        digest = hashlib.sha256(key.encode()).hexdigest()
        query = urlencode({**self.context(selection), 'draftId': draft['id'], 'commandDigest': digest})
        receipt = self.attach('GET', '/native/receipts/send_prepare?' + query)
        self.assertEqual(receipt['match'], {'draftId': draft['id'], 'requestId': intent['observation']['request']['id']})
        self.assertNotIn(intent['requestCapability'], json.dumps(receipt))
        return intent

    def send(self, intent, *, status=200):
        req = intent['observation']['request']
        return self.attach('POST', '/native/requests/' + req['id'] + '/send',
                           dict(revision=req['revision'], fingerprint=intent['fingerprint']), status=status,
                           headers={'X-Attachment-Request-Capability': intent['requestCapability'], 'Idempotency-Key': uid()})

    def status(self, selection, intent, **opts):
        request = intent['observation']['request']
        return self.attach('GET', '/native/requests/' + request['id'] + '?' + urlencode(self.context(selection)), **opts)

    def test_real_http_one_claim_terminal_only_and_conflict_withdraws_current_reply(self):
        self.start()
        self.assertIsNone(self.selection()['context'])
        session = self.register()
        selection = self.selection()
        self.assertEqual(selection['features'], dict(drafts=True, send=True, files=False, deletion=False))
        self.assertTrue(selection['completionOnly'])
        intent = self.prepare(selection)
        self.assertIsNone(self.poll(session, False))
        sending = self.send(intent)['observation']['request']
        self.assertFalse(sending['accepted'])
        self.assertEqual(sending['execution'], 'unobserved')
        self.send(intent, status=409)
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = [item for item in pool.map(lambda _: self.poll(session), range(4)) if item]
        self.assertEqual(len(claims), 1)
        claim = claims[0]
        self.assertEqual(set(claim), {'native_id','request_id','attempt_id','generation','expires_at','envelope','lifecycle_protocol'})
        self.assertIn('Attachment relay version: 3', claim['envelope'])
        self.assertIn(QUESTION, claim['envelope'])
        self.assertNotIn(str(self.project), claim['envelope'])
        saved = list((self.project / '.watch-attachments').glob('*/*.pdf'))
        self.assertEqual([path.read_bytes() for path in saved], [PDF])
        turn = uid()
        self.event(session, claim, 'submitted')
        self.event(session, claim, 'started', turn_id=turn)
        current = self.status(selection, intent)['observation']['request']
        self.assertEqual((current['delivery'], current['accepted'], current['execution']), ('unknown', False, 'unobserved'))
        self.assertEqual(self.messaging.db.execute('SELECT COUNT(*) FROM peer_execution_events WHERE request_id=?',
                                                  (claim['request_id'],)).fetchone(), (0,))
        completed = dict(turn_id=turn, outcome='answered', event_id=uid(), occurred_at=4000,
                         answer='WATCH_REPLY ' + claim['request_id'] + '\n' + ANSWER)
        self.event(session, claim, 'completed', **completed)
        terminal = self.status(selection, intent)['observation']['request']
        self.assertEqual((terminal['delivery'], terminal['accepted'], terminal['execution']), ('completed', True, 'ended'))
        self.assertEqual(terminal['reply'], {'state': 'available', 'text': ANSWER})
        self.event(session, claim, 'completed', **completed)
        replay = self.status(selection, intent)['observation']['request']
        self.assertEqual(replay, terminal)
        changed = dict(completed, event_id=uid())
        ack = self.event(session, claim, 'completed', **changed)
        self.assertEqual((ack['state'], ack['turn_id']), ('unknown', ''))
        conflict = self.status(selection, intent)['observation']['request']
        self.assertEqual((conflict['delivery'], conflict['execution']), ('completed', 'ended'))
        self.assertEqual(conflict['reply'], {'state': 'withheld', 'text': None})
        self.assertGreater(conflict['revision'], terminal['revision'])
        self.assertNotIn(ANSWER, json.dumps(self.attach('GET', '/native/requests?' + urlencode(self.context(selection)))))
        self.assertIsNone(self.poll(session))

    def folder_poll(self, session, cwd):
        data = {k: session[k] for k in ('native_id', 'generation', 'client_id', 'project')}
        return self.http('POST', '/claude-mod/poll', dict(data, accept=True, cwd=cwd), token=session['token'], owner=False)['claim']

    def test_attachments_go_only_to_the_project_folder_the_host_reports(self):
        # The stage still shows the project folder. A chat that reports another folder, even one inside the
        # project, never receives an attachment; an older plugin that reports none keeps the stage's exact rule.
        self.start()
        session = self.register()
        selection = self.selection()
        intent = self.prepare(selection)
        self.send(intent)
        child = self.project / 'notes'; child.mkdir()
        reported = [str(child)]
        if os.name != 'nt':
            outside = self.home / 'elsewhere'; outside.mkdir()
            alias = self.project / 'alias'; alias.symlink_to(outside, target_is_directory=True)
            reported.append(str(alias))
        for cwd in reported:
            self.assertIsNone(self.folder_poll(session, cwd), cwd)
        # Not handed over: the one claim this request can have is still available, to an older plugin at the root.
        claim = self.poll(session)
        self.assertIsNotNone(claim)
        self.assertIn('Attachment relay version: 3', claim['envelope'])

    def test_an_attachment_claim_follows_the_reported_project_folder(self):
        self.start()
        session = self.register()
        selection = self.selection()
        intent = self.prepare(selection)
        self.send(intent)
        claim = self.folder_poll(session, str(self.project))
        self.assertIsNotNone(claim)
        self.assertIn('Attachment relay version: 3', claim['envelope'])

    def test_off_gates_inert_and_retained_busy_orphan_checks_are_target_specific(self):
        state = self.home / '.live-room'
        fence = NativeNamespaceFence(state)
        self.assertFalse(fence.detected())
        with patch.object(server, 'NATIVE_AGENT_ATTACHMENTS_ENABLED', False):
            self.assertIsNone(server.start_native_attachment_maintenance(self.messaging, self.attachments))
            self.selection(status=503)
        self.assertFalse(fence.detected())
        self.assertIsNone(self.messaging.mods.attachment_mount)
        self.assertFalse(fence.host.exists())
        self.start()
        session = self.register()
        other = 'c:' + uid()
        self.room[other] = {**self.room[self.destination]}
        neighboring_session = self.register(destination=other, grant=session['grant'])
        selection = self.selection()
        intent = self.prepare(selection)
        self.send(intent)
        claim = self.poll(session)
        self.assertIsNotNone(claim)
        # Stock heartbeat writes invalidate the old directory epoch. Run its
        # normal bounded checkpoint before creating the plain control message.
        self.comp.owner_runtime.refresh_directory()
        pending_agent_message = uid()
        self.http('POST', '/agent-message', dict(agent=self.destination, question='Fictional later instruction.', request_id=pending_agent_message))
        unrelated = uid()
        self.http('POST', '/agent-message', dict(agent=other, question='Fictional neighboring instruction.', request_id=unrelated))
        self.messaging.stop_native_attachment_runtime()
        self.messaging.mods.attachment_mount = None
        with patch.object(server, 'NATIVE_AGENT_ATTACHMENTS_ENABLED', False):
            self.selection(status=503)
            self.assertIsNone(self.poll(session))
            self.assertEqual(self.poll(neighboring_session)['request_id'], unrelated)
            self.event(session, claim, 'unknown', status=409)
            with self.messaging.lock, self.messaging.db:
                self.messaging.db.execute(f'DELETE FROM main.{CLAUDE_CLAIMS} WHERE owner_request_id=?', (claim['request_id'],))
            self.assertIsNone(self.poll(session))
        self.assertEqual(self.messaging.db.execute('SELECT COUNT(*) FROM peer_execution_events WHERE request_id=?',
                                                  (claim['request_id'],)).fetchone(), (0,))

    def test_legacy_unknown_namespace_never_adopted(self):
        state = self.home / '.live-room'
        legacy = state / 'managed-claude'
        legacy.mkdir(mode=0o700)
        server.start_native_attachment_maintenance(self.messaging, self.attachments)
        self.assertIsNone(self.messaging._native_composition)
        self.assertEqual(self.messaging._native_composition_error, 'legacy_managed_storage')
        self.assertIsNone(self.messaging._native_owner_runtime)
        self.assertIsNone(self.messaging._attachment_guard)
        self.assertFalse((state / 'native-attachment-namespace.expected').exists())
        self.assertFalse((state / 'native-attachment-namespace.authority').exists())
        self.assertFalse((state / 'managed-claude.lock').exists())

    def test_initialized_namespace_excludes_the_exact_managed_uuid(self):
        from native_managed_namespace_fixture import MANAGED_WHY, ManagedFixture, fixture_files
        if MANAGED_WHY:
            self.skipTest(MANAGED_WHY)
        self.start()
        state = self.home / '.live-room'
        fixture_files(state)
        managed = ManagedFixture(state, None)
        self.addCleanup(managed.manager.close)
        run_id = managed.manager.reserve(managed.folder, uid())
        with managed.manager._registry() as db:
            native_id = db.execute('SELECT native FROM runs WHERE id=?', (run_id,)).fetchone()[0]
        managed_target = 'c:' + native_id
        self.room[managed_target] = {**self.room[self.destination]}
        first = self.register()
        self.register(destination=managed_target, grant=first['grant'])
        selected = self.selection()
        self.assertTrue(selected['features']['send'])
        self.assertIsNone(self.selection(managed_target)['context'])
        self.assertEqual(managed.calls, [])

    def seed_uncertain_peer(self, session):
        request_id, created = uid(), time.time() - 1800
        row = dict(request_id=request_id, agent=self.destination, created=created, launched=True,
                   state='unknown', origin='peer', runtime='claude', transport='claude_mod', bridge_version=2,
                   mod_enrollment=session['enrollment_id'], mod_attempt_id=uid(), mod_generation=session['generation'],
                   mod_turn='fictional-turn', lifecycle_protocol=2, mod_project=str(self.project),
                   target_project=str(self.project))
        db = self.messaging.db
        with self.messaging.lock, db:
            db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                       (uid(), self.destination, '{}', 'fictional-digest', request_id, 'fictional-credential',
                        created, created, 'Fictional earlier request'))
            db.execute('INSERT INTO requests VALUES (?,?)', (request_id, json.dumps(row)))
            peer_lifecycle.reconcile(db, row)
            self.assertEqual(peer_lifecycle.get(db, request_id)['execution'], 'uncertain')
        self.wait_for_directory()
        return request_id

    def queued_peer_for_attachment_race(self):
        import chat_directory
        import peer_bridge
        setup = self.http('POST', '/claude-mod-setup', {'peer_receive': True})
        grant = self.http('POST', '/claude-mod/setup', {'code': setup['pair_code']}, owner=False)
        body = dict(native_id=self.destination[2:], project=str(self.project), client_id=uid(),
                    connection_seq=0, lifecycle_protocol=2, peer_protocol=1)
        registered = self.http('POST', '/claude-mod/register', body, token=grant['grant'], owner=False)
        session = {**body, **registered}
        self.wait_for_directory()
        intent = self.prepare(self.selection())
        self.send(intent)
        projects = self.home / 'fictional-native-chats'
        native = projects / 'project'
        native.mkdir(parents=True)
        (native / (self.destination[2:] + '.jsonl')).write_text(json.dumps(dict(
            type='custom-title', customTitle='Fictional orchard', sessionId=self.destination[2:],
            cwd=str(self.project))) + '\n', encoding='utf-8')
        codex = self.home / 'fictional-codex'
        (codex / 'sessions').mkdir(parents=True)
        directory = chat_directory.ChatDirectory(str(codex), str(projects),
            policy={'providers': ['claude'], 'history_days': 'all'}, cache_seconds=0,
            live_snapshot=lambda: server.shared_directory_snapshot(self.messaging))
        self.messaging.shared.directory = directory
        credential = peer_bridge.initialize_service(self.messaging.db, {'providers': ['claude'], 'history_days': 'all'})
        credential = peer_bridge.service_credential(self.messaging.db, credential['credential_id'])
        for _ in range(30):
            if directory.refresh(force=True)['complete']:
                break
        self.assertTrue(directory.status()['complete'])
        target = directory.list_agents(provider='claude')['agents'][0]
        result = self.messaging.shared.send(credential, self.destination, target['identity_revision'],
                                           'Report the fictional agent result.', uid())
        transport_id = self.messaging.db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                                                 (result['request_id'],)).fetchone()[0]
        self.wait_for_directory()
        return session, transport_id

    def test_attachment_and_agent_claims_share_the_busy_check_claim_transaction(self):
        self.start()
        session, transport_id = self.queued_peer_for_attachment_race()
        mods = self.messaging.mods
        mount = mods.attachment_mount
        owner = self.comp.owner_runtime.ledger
        self.assertIs(owner.lock, self.messaging.lock)
        underlying = self.messaging.lock
        busy_entered, attachment_attempted, release = threading.Event(), threading.Event(), threading.Event()
        transactions, active, busy_tokens, put_tokens = {}, {}, [], []
        results, errors = {}, {}
        data = {key: session[key] for key in ('native_id', 'generation', 'client_id', 'project')}
        data['accept'] = True
        with underlying:
            entry = mods.active_entry(self.destination)
        self.assertIsNotNone(entry)

        class ObservedLock:
            # Both fields still acquire the same original mutex; this observes an acquire attempt, not a new lock.
            def acquire(self, *args, **kwargs):
                if threading.current_thread().name == 'fictional-attachment-claim':
                    attachment_attempted.set()
                return underlying.acquire(*args, **kwargs)

            def release(self):
                return underlying.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *_):
                self.release()

            def __getattr__(self, name):
                return getattr(underlying, name)

        observed_lock = ObservedLock()

        def trace(statement):
            thread = threading.get_ident()
            statement = statement.strip().upper()
            if statement.startswith('BEGIN'):
                transactions[thread] = transactions.get(thread, 0) + 1
                active[thread] = (thread, transactions[thread])
            elif statement in ('COMMIT', 'ROLLBACK'):
                active.pop(thread, None)

        attachment_type = type(self.messaging.attachments)
        busy = attachment_type.busy
        put = mods.put

        def checked_busy(attachments, agent):
            if threading.current_thread().name != 'fictional-agent-claim':
                return busy(attachments, agent)
            self.assertTrue(underlying._is_owned(), 'The attachment busy check must hold the claim lock.')
            self.assertTrue(self.messaging.db.in_transaction, 'The attachment busy check needs the claim transaction.')
            token = active.get(threading.get_ident())
            self.assertIsNotNone(token)
            busy_tokens.append(token)
            result = busy(attachments, agent)
            self.assertFalse(result)
            busy_entered.set()
            self.assertTrue(release.wait(15), 'The claim writer was not released.')
            return result

        def checked_put(row, **kwargs):
            if row['request_id'] == transport_id:
                token = active.get(threading.get_ident())
                self.assertEqual(busy_tokens, [token], 'Busy evidence and the agent claim must share one transaction.')
                put_tokens.append(token)
            return put(row, **kwargs)

        def agent_claim():
            try:
                results['agent'] = mods.poll_call(data, session['token'], lambda: self.room)
            except BaseException as error:
                errors['agent'] = error

        def attachment_claim():
            try:
                results['attachment'] = self.messaging.attachments.poll(mount, entry,
                    recheck=lambda: mods.attachment_claim_entry(mount, session['token'], data, lambda: self.room))
            except BaseException as error:
                errors['attachment'] = error

        agent_thread = threading.Thread(target=agent_claim, name='fictional-agent-claim')
        attachment_thread = threading.Thread(target=attachment_claim, name='fictional-attachment-claim')
        self.messaging.db.set_trace_callback(trace)
        try:
            with patch.object(self.messaging, 'lock', observed_lock), patch.object(owner, 'lock', observed_lock), \
                    patch.object(attachment_type, 'busy', checked_busy), patch.object(mods, 'put', checked_put):
                try:
                    agent_thread.start()
                    self.assertTrue(busy_entered.wait(15), repr(errors))
                    attachment_thread.start()
                    self.assertTrue(attachment_attempted.wait(15), 'The attachment writer never attempted the shared lock.')
                finally:
                    release.set()
                    agent_thread.join(20)
                    if attachment_thread.ident is not None:
                        attachment_thread.join(20)
                self.assertFalse(agent_thread.is_alive())
                self.assertFalse(attachment_thread.is_alive())
        finally:
            self.messaging.db.set_trace_callback(None)
        self.assertEqual(errors, {})
        self.assertEqual(results['agent']['claim']['request_id'], transport_id)
        self.assertIsNone(results['attachment'])
        self.assertEqual(len(busy_tokens), 1)
        self.assertEqual(put_tokens, busy_tokens)
        self.assertEqual(self.messaging.db.execute('SELECT COUNT(*) FROM ' + CLAUDE_CLAIMS).fetchone()[0], 0)
        row = next(row for row in self.messaging._rows() if row['request_id'] == transport_id)
        self.assertTrue(row['launched'])
        self.assertIsNotNone(self.messaging.db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?',
                                                      (transport_id,)).fetchone()[0])

    def retire_fixture_peer(self, request_id):
        with self.messaging.lock, self.messaging.db:
            peer_lifecycle.retire(self.messaging.db, request_id, peer_lifecycle.RETIRE_REASON,
                                  expected_agent=self.destination)
        self.wait_for_directory()

    def test_uncertain_peer_refuses_before_copy_and_cannot_replay_after_recovery(self):
        self.start()
        session = self.register()
        selection = self.selection()
        draft, fence, caps = self.build(selection)
        prepare_path = '/native/drafts/' + draft['id'] + '/send-intent'

        def prepare():
            return self.attach('POST', prepare_path, fence, status=201,
                               headers={**caps, 'Idempotency-Key': uid()})

        first = prepare()
        earlier = self.seed_uncertain_peer(session)
        self.send({**first, 'requestCapability': '0' * 64}, status=403)
        self.assertIsNone(self.status(selection, first)['observation']['request']['reason'])
        refusal = self.send(first)['observation']
        self.assertEqual(refusal['draftAdmission'], 'unadmitted')
        self.assertEqual(refusal['request']['delivery'], 'not_started')
        self.assertEqual(refusal['request']['reason'], 'earlier_delivery_unresolved')
        self.assertEqual([f['savedCopyState'] for f in refusal['request']['files']], ['not_saved'])
        self.assertEqual(self.status(selection, first)['observation'], refusal)
        self.assertFalse((self.project / '.watch-attachments').exists())
        self.assertIsNone(self.poll(session))
        self.assertIsNone(self.attachments.store.db.execute(
            'SELECT authorized_at FROM attachment_requests').fetchone()[0])
        self.assertEqual(self.messaging.db.execute('SELECT COUNT(*) FROM owner_attachment_links').fetchone()[0], 0)
        saved = self.attach('GET', '/drafts/' + draft['id'], headers=caps)
        self.assertEqual((saved['text'], saved['files'][0]['state']), (QUESTION, 'ready'))

        self.retire_fixture_peer(earlier)
        self.send(first, status=403)
        self.assertEqual(self.status(selection, first)['observation'], refusal)
        self.assertFalse((self.project / '.watch-attachments').exists())

        second = prepare()
        self.assertEqual(self.send(second)['observation']['draftAdmission'], 'matched')
        self.assertIsNotNone(self.poll(session))
        self.assertIsNone(self.poll(session))
        self.assertEqual(len(list(self.project.glob('.watch-attachments/*/*.pdf'))), 1)

    def test_pruned_peer_becoming_uncertain_after_admission_still_blocks_the_claim(self):
        runtime = self.start()
        session = self.register()
        selection = self.selection()
        intent = self.prepare(selection)
        result = self.send(intent)['observation']
        self.assertEqual(result['draftAdmission'], 'matched')

        earlier = self.seed_uncertain_peer(session)
        # Retention can remove a message body while its execution still occupies the recipient.
        with self.messaging.lock, self.messaging.db:
            self.messaging.db.execute('DELETE FROM requests WHERE id=?', (earlier,))
            self.assertEqual(peer_lifecycle.get(self.messaging.db, earlier)['execution'], 'uncertain')
        runtime.refresh_directory()
        self.assertIsNone(self.poll(session))
        status = self.status(selection, intent)['observation']['request']
        self.assertFalse(status['accepted'])
        self.assertEqual(status['delivery'], 'unknown')
        self.assertEqual(len(list(self.project.glob('.watch-attachments/*/*.pdf'))), 1)

    def test_ordinary_pending_and_unknown_claims_take_precedence(self):
        runtime = self.start()
        session = self.register()
        selected = self.selection()
        intent = self.prepare(selected)
        self.send(intent)
        message_id = uid()
        runtime.refresh_directory()
        self.http('POST', '/agent-message', dict(agent=self.destination, question='Fictional ordinary work.', request_id=message_id))
        ordinary = self.poll(session)
        self.assertEqual(ordinary['request_id'], message_id)
        self.event(session, ordinary, 'unknown')
        self.assertIsNone(self.poll(session))
        self.event(session, ordinary, 'completed', turn_id=uid(), outcome='unusable', answer='',
                   event_id=uid(), occurred_at=4000)
        protected = self.poll(session)
        self.assertIsNotNone(protected)
        self.assertNotEqual(protected['request_id'], message_id)
        self.assertIn('Attachment relay version: 3', protected['envelope'])

    def test_scheduled_directory_refresh_allows_send_after_owner_write(self):
        runtime = self.start(manual=False)
        session = self.register()
        intent = self.prepare(self.selection())
        directory = runtime.ledger.directory
        acquired, send_arrived, release = threading.Event(), threading.Event(), threading.Event()
        lock_owned = []
        gate = runtime._running_step

        def acquire(*args, **kwargs):
            held = gate.acquire(*args, **kwargs)
            if held and threading.current_thread() is runtime._worker and not acquired.is_set():
                lock_owned.append(self.messaging.lock._is_owned())
                acquired.set()
                release.wait(30)
            return held

        do_post = QuietHandler.do_POST

        def observe_send(handler):
            if handler.path.endswith('/send'):
                send_arrived.set()
            return do_post(handler)

        observed_gate = Mock(wraps=gate)
        observed_gate.acquire.side_effect = acquire
        self.wait_for_directory()
        with ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as observing:
            try:
                with self.messaging.lock:
                    self.assertTrue(directory.matches(directory.epoch()))
                    self.messaging.db.execute('UPDATE claude_mod_enrollments SET last_seen=? WHERE agent=?',
                                              (time.time(), self.destination))
                    self.messaging.db.commit()
                    self.assertFalse(directory.matches(directory.epoch()))
                    observing.enter_context(patch.object(runtime, '_running_step', observed_gate))
                    observing.enter_context(patch.object(QuietHandler, 'do_POST', observe_send))
                self.assertTrue(acquired.wait(30), 'The production scheduler never attempted a refresh.')
                send = pool.submit(self.send, intent)
                self.assertTrue(send_arrived.wait(30), 'Send never reached the HTTP handler.')
            finally:
                release.set()
            result = send.result(30)
        self.assertEqual(lock_owned, [True])
        self.assertFalse(result['observation']['request']['accepted'])
        self.assertIsNotNone(self.poll(session))

    def test_busy_directory_worker_is_not_waited_on_and_preserves_intent(self):
        runtime = self.start()
        self.register()
        selection = self.selection()
        intent = self.prepare(selection)
        # Reproduce the worker already holding its step gate. The request
        # cannot wait on that worker while holding the shared owner lock.
        gate = runtime._running_step
        occupied_gate = Mock(wraps=gate)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with gate, patch.object(runtime, '_running_step', occupied_gate):
                with self.messaging.lock:
                    runtime.ledger.directory.invalidate()
                pool.submit(self.send, intent, status=503).result(30)
                occupied_gate.acquire.assert_called_once_with(blocking=False)
                self.assertIsNone(self.attachments.store.db.execute(
                    'SELECT authorized_at FROM attachment_requests').fetchone()[0])
        self.assertEqual(list(self.project.glob('.watch-attachments/*')), [])
        self.assertEqual(self.messaging.db.execute('SELECT count(*) FROM owner_attachment_links').fetchone()[0], 0)

    def test_stale_connection_refuses_terminal_then_exact_reconnect_can_report(self):
        self.start()
        session = self.register()
        selection = self.selection()
        intent = self.prepare(selection)
        self.send(intent)
        claim = self.poll(session)
        self.assertIsNotNone(claim)
        with self.messaging.lock, self.messaging.db:
            self.messaging.db.execute('UPDATE claude_mod_enrollments SET last_seen=0 WHERE id=?', (session['enrollment_id'],))
        completed = dict(turn_id=uid(), outcome='answered', event_id=uid(), occurred_at=4000,
                         answer='WATCH_REPLY ' + claim['request_id'] + '\n' + ANSWER)
        self.event(session, claim, 'completed', status=409, **completed)
        self.assertFalse(self.status(selection, intent)['observation']['request']['accepted'])
        current = self.register(grant=session['grant'], client=session['client_id'], seq=1)
        self.assertEqual(current['enrollment_id'], session['enrollment_id'])
        self.assertNotEqual(current['generation'], session['generation'])
        self.assertIsNone(self.poll(current))
        self.event(current, claim, 'completed', **completed)
        self.assertEqual(self.status(selection, intent)['observation']['request']['reply'], {'state':'available', 'text':ANSWER})

    def test_real_status_and_history_are_read_only_while_terminal_mirror_lags(self):
        runtime = self.start()
        self.assertIsInstance(runtime._worker, ManualWorker)
        session = self.register()
        selection = self.selection()
        intent = self.prepare(selection)
        self.send(intent)
        claim = self.poll(session)
        self.assertIsNotNone(claim)
        turn = uid()
        event = dict(turn_id=turn, outcome='answered', event_id=uid(), occurred_at=4000,
                     answer='WATCH_REPLY ' + claim['request_id'] + '\n' + ANSWER)
        with patch.object(self.comp.mirror, 'reconcile',
                 side_effect=AttachmentError('mirror_unavailable', 'Fictional mirror outage.', 503)) as failed:
            self.event(session, claim, 'completed', **event)
            self.assertEqual(failed.call_count, 1)
            before = (self.messaging.db.total_changes, self.attachments.store.db.total_changes)
            self.assertNotIn(ANSWER, json.dumps(self.status(selection, intent)))
            self.assertNotIn(ANSWER, json.dumps(self.attach('GET', '/native/requests?' + urlencode(self.context(selection)))))
            self.assertEqual((self.messaging.db.total_changes, self.attachments.store.db.total_changes), before)
            self.assertEqual(failed.call_count, 1)
        # Recovery is an explicit maintenance step, outside the read-only
        # measurement above, rather than a race with a background checkpoint.
        runtime.checkpoint()
        current = self.status(selection, intent)['observation']['request']
        self.assertEqual(current['reply'], {'state': 'available', 'text': ANSWER})
        self.assertIsNone(self.poll(session))

    def assert_activity_drains(self, obj, name, work):
        entered, release, closing_activity = threading.Event(), threading.Event(), threading.Event()
        original = getattr(obj, name)
        close_reads = self.comp._reads.close

        def pause(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise AssertionError('The paused fictional activity did not get released.')
            return original(*args, **kwargs)

        def close(*args, **kwargs):
            closing_activity.set()
            return close_reads(*args, **kwargs)

        with (patch.object(obj, name, pause), patch.object(self.comp._reads, 'close', close),
              ThreadPoolExecutor(max_workers=2) as pool):
            active = pool.submit(work)
            try:
                self.assertTrue(entered.wait(30))
                shutdown = pool.submit(self.messaging.stop_native_attachment_runtime)
                self.assertTrue(closing_activity.wait(30))
                with self.assertRaises(FutureTimeout):
                    shutdown.result(.2)
                self.assertFalse(self.comp.claude.resources._closed)
            finally:
                release.set()
            result = active.result(30)
            shutdown.result(30)
        self.assertTrue(self.comp.claude.resources._closed)
        return result

    def test_shutdown_drains_verification_lease_before_resources_close(self):
        self.start()
        session = self.register()
        self.send(self.prepare(self.selection()))
        adapter = self.comp.claude.adapter
        self.assertIsNone(self.assert_activity_drains(adapter, '_verify_files', lambda: self.poll(session)))
        self.assertIsNone(self.poll(session))
        self.assertEqual(self.messaging.db.execute(f'SELECT COUNT(*) FROM main.{CLAUDE_CLAIMS}').fetchone()[0], 0)

    def test_shutdown_drains_duplicate_ack_before_attachment_reads_close(self):
        runtime = self.start()
        self.assertIsInstance(runtime._worker, ManualWorker)
        session = self.register()
        self.send(self.prepare(self.selection()))
        claim = self.poll(session)
        self.assertIsNotNone(claim)
        completion = dict(turn_id=uid(), outcome='answered', event_id=uid(), occurred_at=4000,
                          answer='WATCH_REPLY ' + claim['request_id'] + '\n' + ANSWER)
        first = self.event(session, claim, 'completed', **completion)
        # No separately scheduled mirror reconciliation may write inside this
        # measurement of the duplicate receipt's read-only activity.
        before = (self.messaging.db.total_changes, self.attachments.store.db.total_changes)
        replay = self.assert_activity_drains(self.comp.claude.adapter, '_attachment_record',
                                             lambda: self.event(session, claim, 'completed', **completion))
        self.assertEqual(before, (self.messaging.db.total_changes, self.attachments.store.db.total_changes))
        self.assertEqual(replay, first)
        self.event(session, claim, 'completed', status=503, **completion)

    def test_shutdown_drains_the_on_only_maintenance_checkpoint(self):
        runtime = self.start()
        checkpoint = runtime.native_checkpoint
        with patch.object(runtime, 'native_checkpoint', None):
            self.assert_activity_drains(self.comp.claude.adapter, 'reconcile_pending', checkpoint)
        before = (self.messaging.db.total_changes, self.attachments.store.db.total_changes)
        checkpoint()
        self.assertEqual(before, (self.messaging.db.total_changes, self.attachments.store.db.total_changes))

    def test_prepare_rejects_an_unrecognized_transaction_callback(self):
        self.start()

        class Unbound:
            store = self.attachments.store

            def record(self, *_):
                self.fail('An arbitrary prepare callback ran.')

        with self.assertRaises(AttachmentError) as refused:
            self.comp.mirror.requests.prepare_request('unused', None, None, None, None, None, _prepare_index=Unbound())
        self.assertEqual(refused.exception.code, 'profile_unavailable')
        self.assertEqual(self.attachments.store.db.execute('SELECT COUNT(*) FROM attachment_requests').fetchone()[0], 0)


def browser_client_fixture():
    """Real route authorities. Stdin provides the fictional official-mod boundary."""
    import sys
    fixture = ClaudeAttachmentIntegration()
    try:
        fixture.setUp()
        fixture.start()
        session = fixture.register()
        print(json.dumps({'origin': f'http://127.0.0.1:{fixture.httpd.server_port}',
                          'destinationId': fixture.destination}), flush=True)
        claim, first, blocked = None, None, None
        for line in sys.stdin:
            mode = json.loads(line)
            if mode == 'block' and blocked is None:
                blocked = fixture.seed_uncertain_peer(session)
                value = {'blocked': True}
            elif mode == 'retire' and blocked is not None:
                fixture.retire_fixture_peer(blocked)
                blocked = None
                value = {'retired': True}
            elif mode == 'claim':
                if claim is not None:
                    raise ValueError('This fictional fixture already granted its attempt.')
                claim = fixture.poll(session)
                if claim is None:
                    raise ValueError('The real gated route produced no claim.')
                value = {'claimed': True}
            elif mode in ('complete', 'conflict') and claim is not None:
                if mode == 'complete':
                    if first is not None:
                        raise ValueError('The fictional completion already ran.')
                    first = dict(turn_id=uid(), outcome='answered', event_id=uid(), occurred_at=4000,
                                 answer='WATCH_REPLY ' + claim['request_id'] + '\n' + ANSWER)
                    args = first
                elif first is not None:
                    args = {**first, 'event_id': uid()}
                else:
                    raise ValueError('The fictional completion has not run.')
                receipt = fixture.event(session, claim, 'completed', **args)
                value = {'state': receipt['state']}
            elif mode == 'stop':
                return
            else:
                raise ValueError('Invalid fictional fixture command.')
            print(json.dumps(value), flush=True)
    finally:
        if not fixture.doCleanups():
            raise RuntimeError('The fictional fixture could not be closed.')


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--browser-client-fixture']:
        browser_client_fixture()
    elif not sys.argv[1:]:
        unittest.main()
    else:
        raise SystemExit('Unknown fictional fixture option.')
