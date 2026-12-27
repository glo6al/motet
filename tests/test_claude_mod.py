"""Official-mod owner HTTP/outbox contract, fictional service identities only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
import os
import sqlite3
import socket
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import claude_mod as mod
import officer_messaging as messaging
import peer_lifecycle
import server
from duplum.host import RequestStorageError

# How long a test request may wait for the server. Windows CI runners are slow at times (on one Python 3.9 run a
# whole unchanged suite took twice its usual time), and twelve concurrent polls queue there on the store's lock;
# 3 seconds is kept elsewhere. No test here relies on a request timing out.
CLIENT_TIMEOUT = 30 if os.name == 'nt' else 3

# The product's Claude plugin lease (12 s). A live plugin renews it every 2 s, but these tests send no heartbeat
# between steps, and a slow runner can spend more than 12 s between setup and a poll. The fixture therefore runs
# with a lease far longer than any run, so no test depends on wall-clock speed. Tests that expire a lease do so
# explicitly (last_seen=0, or LEASE + 1 seconds ago), never by waiting. The product constant is not changed.
# Suites that run the real plugin (it heartbeats every 2 s, and requires the 12-second lease on the wire) set
# fixture_lease = None and keep the product lease.
PRODUCT_LEASE = mod.LEASE
TEST_LEASE = 3600


def uid():
    return str(uuid.uuid4())


class WithinProjectTests(unittest.TestCase):
    """A Claude chat that changes directory inside its own project is still that project's chat."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.project = os.path.join(os.path.realpath(temp.name), 'project')
        self.inside = os.path.join(self.project, 'archive', 'notes')
        os.makedirs(self.inside)
        elsewhere = tempfile.TemporaryDirectory(); self.addCleanup(elsewhere.cleanup)
        self.elsewhere = os.path.realpath(elsewhere.name)

    def resolved(self, cwd):
        mod.within_project(cwd, self.project)
        self.assertTrue(mod.RESOLVER.settle())
        return mod.within_project(cwd, self.project)

    def test_project_and_folders_inside_it_are_accepted(self):
        for cwd in (self.project, self.inside, os.path.join(self.inside, '..')):
            self.assertTrue(mod.folder_inside(cwd, self.project), cwd)
            self.assertTrue(self.resolved(cwd), cwd)

    def test_sibling_parent_relative_and_malformed_folders_are_outside(self):
        for cwd in (self.project + '-sibling', os.path.dirname(self.project), os.path.join(self.project, '..', 'other'),
                    self.elsewhere, 'project/archive', '', None, 7, self.inside + '\x00', '/' + 'x' * 5000,
                    os.path.join(self.project, 'not-created-yet')):           # a missing folder is not a usable one
            self.assertFalse(mod.folder_inside(cwd, self.project), cwd)
            self.assertFalse(mod.within_project(cwd, self.project), cwd)
        self.assertFalse(mod.within_project(self.inside, None))
        self.assertFalse(mod.within_project(self.inside, 'project'))

    @unittest.skipIf(os.name == 'nt', 'POSIX symbolic links; Windows forms are simulated below')
    def test_links_are_resolved_before_the_comparison(self):
        escape = os.path.join(self.project, 'escape'); os.symlink(self.elsewhere, escape, target_is_directory=True)
        alias = os.path.join(self.project, 'alias'); os.symlink(self.inside, alias, target_is_directory=True)
        outside_alias = os.path.join(self.elsewhere, 'into-project')
        os.symlink(self.inside, outside_alias, target_is_directory=True)
        for cwd in (escape, os.path.join(escape, 'deeper'), os.path.join(escape, '..')):
            self.assertFalse(mod.folder_inside(cwd, self.project), cwd)
            self.assertFalse(self.resolved(cwd), cwd)
        self.assertTrue(self.resolved(alias))
        # Not inside by name: refused before any link is read.
        self.assertFalse(mod.folder_inside(outside_alias, self.project))

    def test_checks_under_the_lock_never_touch_the_disk(self):
        # Any disk access on the calling thread fails the test. The resolver is held, so "not resolved yet" is
        # the real state when it is checked, however fast the runner is.
        caller, real_path, real_dir = threading.current_thread(), os.path.realpath, os.path.isdir
        def guarded(real):
            def call(path):
                if threading.current_thread() is caller:
                    raise AssertionError('the disk was read on the calling thread')
                return real(path)
            return call
        gate = threading.Event(); self.addCleanup(gate.set)
        def held(cwd, root):
            gate.wait(10)
            return mod.folder_inside(cwd, root)
        resolver = mod.FolderResolver(resolve=held)
        fresh = os.path.join(self.inside, 'fresh-' + uid()); os.mkdir(fresh)
        with patch.object(mod, 'RESOLVER', resolver), \
                patch.object(mod.PATH, 'realpath', side_effect=guarded(real_path)), \
                patch.object(mod.PATH, 'isdir', side_effect=guarded(real_dir)):
            for cwd in (self.project, self.project + '-sibling', self.elsewhere, fresh):
                mod.within_project(cwd, self.project)
            self.assertFalse(mod.within_project(fresh, self.project))      # held, so not resolved yet: outside
            gate.set()
            self.assertTrue(resolver.settle())
            self.assertTrue(mod.within_project(fresh, self.project))      # resolved off the calling thread

    def test_a_bare_slash_is_not_a_windows_project_simulated(self):
        # On Windows '/' alone names no drive, so it is never a canonical project; a drive root is.
        import ntpath
        with patch.object(sys, 'platform', 'win32'), patch.object(mod, 'PATH', ntpath), \
                patch.object(ntpath, 'realpath', side_effect=ntpath.normpath):
            self.assertFalse(mod.project('/'))
            self.assertTrue(mod.project('D:\\'))
            self.assertTrue(mod.project('D:\\Work\\Project'))

    def hanging_resolver(self, stuck):
        gate, entered = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        def resolve(cwd, root):
            if cwd in stuck:
                entered.set(); gate.wait(30)
            return True
        resolver = mod.FolderResolver(resolve=resolve)
        resolver.DEADLINE = 0.3
        return resolver, gate, entered

    def test_a_hung_folder_does_not_hold_up_other_folders(self):
        hung, other = os.path.join(self.inside, 'hung'), os.path.join(self.inside, 'other')
        resolver, gate, entered = self.hanging_resolver({hung})
        with patch.object(mod, 'RESOLVER', resolver):
            started = time.monotonic()
            self.assertFalse(mod.within_project(hung, self.project))
            self.assertTrue(entered.wait(5))
            self.assertFalse(mod.within_project(other, self.project))
            self.assertTrue(resolver.prime(other, self.project))          # B settles while A still hangs
            self.assertTrue(mod.within_project(other, self.project))
            self.assertFalse(mod.within_project(hung, self.project))
            self.assertLess(time.monotonic() - started, 2)
            self.assertTrue(resolver.settle())                            # A has passed its deadline
            self.assertFalse(mod.within_project(hung, self.project))      # and counts as outside
            gate.set()
            deadline = time.monotonic() + 30
            while not mod.within_project(hung, self.project) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(mod.within_project(hung, self.project))       # its own late answer is used

    def test_hung_folders_past_their_deadline_free_their_slots(self):
        stuck = {os.path.join(self.inside, 'hung-%d' % n) for n in range(mod.FolderResolver.MAX_ACTIVE + 2)}
        resolver, gate, entered = self.hanging_resolver(stuck)
        later = os.path.join(self.inside, 'later')
        with patch.object(mod, 'RESOLVER', resolver):
            for cwd in stuck:
                self.assertFalse(mod.within_project(cwd, self.project))
            self.assertTrue(entered.wait(5))
            self.assertFalse(mod.within_project(later, self.project))     # queued behind the stuck ones
            self.assertTrue(resolver.settle(5))
            self.assertTrue(mod.within_project(later, self.project))
            self.assertTrue(all(not mod.within_project(cwd, self.project) for cwd in stuck))
            self.assertLessEqual(len(resolver.running), resolver.MAX_THREADS)

    def test_a_thread_that_cannot_start_counts_as_outside_and_is_retried(self):
        now = [100.0]
        resolver = mod.FolderResolver(resolve=lambda cwd, root: True, clock=lambda: now[0])
        class NoThread:
            def __init__(self, **kwargs): pass
            def start(self): raise RuntimeError("can't start new thread")
        resolver.thread = NoThread
        with patch.object(mod, 'RESOLVER', resolver):
            self.assertFalse(mod.within_project(self.inside, self.project))       # no exception reaches the caller
            self.assertEqual((resolver.running, list(resolver.queue)), ({}, []))
            self.assertFalse(mod.within_project(self.inside, self.project))
            del resolver.thread                                                  # threads can start again
            now[0] += resolver.FRESH + 1
            self.assertFalse(mod.within_project(self.inside, self.project))
            self.assertTrue(resolver.settle())
            self.assertTrue(mod.within_project(self.inside, self.project))

    @unittest.skipIf(os.name == 'nt', 'POSIX symbolic links')
    def test_revalidation_needs_its_own_resolution_even_on_a_still_clock(self):
        # The clock never advances, so an earlier answer carries the same time as this request. Only a resolution
        # started for this request may answer it.
        alias = os.path.join(self.project, 'alias'); os.symlink(self.inside, alias, target_is_directory=True)
        gate, calls = threading.Event(), []
        self.addCleanup(gate.set)
        def resolve(cwd, root):
            calls.append(cwd)
            if len(calls) > 1:
                gate.wait(10)
            return mod.folder_inside(cwd, root)
        resolver = mod.FolderResolver(resolve=resolve, clock=lambda: 100.0)
        resolver.REVALIDATE = 0.3
        self.assertTrue(resolver.revalidate(alias, self.project))         # warmed: inside
        os.unlink(alias); os.symlink(self.elsewhere, alias, target_is_directory=True)
        self.assertFalse(mod.folder_inside(alias, self.project))
        self.assertFalse(resolver.revalidate(alias, self.project))        # its resolution is held: not the old hit
        self.assertTrue(resolver.lookup(alias, self.project))             # the cache still holds the old answer
        gate.set()
        self.assertFalse(resolver.revalidate(alias, self.project))        # a resolution of its own: outside

    def test_results_expire(self):
        now = [100.0]
        calls = []
        resolver = mod.FolderResolver(resolve=lambda cwd, root: calls.append(cwd) or True, clock=lambda: now[0])
        with patch.object(mod, 'RESOLVER', resolver):
            mod.within_project(self.inside, self.project); self.assertTrue(resolver.settle())
            self.assertTrue(mod.within_project(self.inside, self.project))
            self.assertEqual(len(calls), 1)
            now[0] += resolver.FRESH + 1
            self.assertTrue(mod.within_project(self.inside, self.project))    # kept while it refreshes
            self.assertTrue(resolver.settle()); self.assertEqual(len(calls), 2)
            now[0] += resolver.KEEP + 1
            resolver.resolve = lambda cwd, root: (_ for _ in ()).throw(OSError('fictional'))
            self.assertFalse(mod.within_project(self.inside, self.project))   # too old: outside until resolved
            self.assertTrue(resolver.settle())
            self.assertFalse(mod.within_project(self.inside, self.project))   # a failed resolution is outside

    def test_windows_path_forms_simulated(self):
        import ntpath
        root = 'C:\\Work\\Project'
        links = {'C:\\Work\\Project\\escape': 'E:\\Elsewhere', 'C:\\Work\\Project\\inner': 'C:\\Work\\Project\\src'}
        def resolve(path):          # a link anywhere along the path is followed, as Windows realpath does
            path = ntpath.normpath(path)
            for link, target in links.items():
                if path.lower() == link.lower() or path.lower().startswith(link.lower() + '\\'):
                    return target + path[len(link):]
            return path
        touched = []
        with patch.object(sys, 'platform', 'win32'), patch.object(mod, 'PATH', ntpath), \
                patch.object(ntpath, 'isdir', return_value=True), \
                patch.object(ntpath, 'realpath', side_effect=lambda p: touched.append(p) or resolve(p)):
            for cwd in (root, 'C:\\Work\\Project\\archive', 'c:\\work\\project\\Archive', 'C:/Work/Project/archive',
                        'C:\\Work\\Project\\inner'):
                self.assertTrue(mod.folder_inside(cwd, root), cwd)
            for cwd in ('C:\\Work\\Project\\escape', 'C:\\Work\\Project\\escape\\deeper'):
                self.assertFalse(mod.folder_inside(cwd, root), cwd)
            touched.clear()
            for cwd in ('C:\\Work\\Project2', 'C:\\Work\\Project-sibling\\sub', 'C:\\Work\\Project\\..\\Other',
                        'D:\\Work\\Project\\archive', '\\\\server\\share\\Project', 'Work\\Project\\archive',
                        'C:Project\\archive'):
                self.assertFalse(mod.folder_inside(cwd, root), cwd)
                self.assertFalse(mod.within_project(cwd, root), cwd)
            share = '\\\\server\\share\\Project'
            for cwd in (share + '\\sub', '\\\\server\\other\\Project\\sub', '\\\\?\\C:\\Work\\Project\\sub'):
                self.assertFalse(mod.folder_inside(cwd, share if cwd.startswith(share) else root), cwd)
            self.assertTrue(mod.within_project(share, share))     # the exact project needs no disk
            self.assertEqual(touched, [])                         # outside by name or on a share: never resolved
            with patch.object(mod_windows(), 'drive_type', return_value=4):
                self.assertFalse(mod.folder_inside('Z:\\Work\\Project\\sub', 'Z:\\Work\\Project'))
            self.assertEqual(touched, [])


def mod_windows():
    import new_chat_folder_chooser_windows
    return new_chat_folder_chooser_windows


class ClaudeModTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        legacy_host = patch.multiple(server, HOME=str(self.base), CLAUDE_MANAGED=None,
                                     CLAUDE_MANAGED_ENABLED=False, CLAUDE_MANAGED_FAILED=False)
        legacy_host.start()
        self.addCleanup(legacy_host.stop)
        if getattr(self, 'fixture_lease', TEST_LEASE):
            lease = patch.object(mod, 'LEASE', getattr(self, 'fixture_lease', TEST_LEASE))
            lease.start()
            self.addCleanup(lease.stop)
        self.project = os.path.realpath(self.temp.name)
        # A sibling folder (outside the project, sharing its name as a prefix); canonical on every system. A folder
        # inside the project is the same chat's project after a `cd`, so it is not a wrong project.
        self.wrong_project = self.project + '-fictional-wrong'
        self.sid, self.aid = uid(), None
        self.aid = 'c:'+self.sid
        self.agents = {self.aid: {'runtime': 'Claude', 'name': 'Fictional', 'cwd': self.project}}
        self.store = messaging.MessagingStore(str(self.base/'state'), str(self.base/'sessions'))
        self.store.codex_available = False
        self.previous = server.MESSAGING, server.KEY, server.PORT, dict(server.AGENTS)
        server.MESSAGING, server.KEY = self.store, 'fictional-owner-key'
        server.AGENTS.clear(); server.AGENTS.update(self.agents)
        self.httpd = server.Server(('127.0.0.1', 0), server.H)
        server.PORT = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.token = ''
        self.generation = ''

    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close(); self.thread.join()
        server.MESSAGING, server.KEY, server.PORT = self.previous[:3]
        server.AGENTS.clear(); server.AGENTS.update(self.previous[3])
        self.store.close(); self.temp.cleanup()

    def http(self, path, data, owner=False, token=None, **headers):
        headers = dict(headers)
        if owner:
            headers['X-Live-Room-Key'] = server.KEY
        if token is not None:
            headers['Authorization'] = 'Bearer '+token
        conn = http.client.HTTPConnection('127.0.0.1', server.PORT, timeout=CLIENT_TIMEOUT)
        conn.request('POST', path, json.dumps(data), headers)
        response = conn.getresponse()
        raw = response.read(); status = response.status
        conn.close()
        try: return status, json.loads(raw)
        except ValueError: return status, raw.decode()

    def test_mod_close_is_advertised_before_socket_eof(self):
        self.enroll()
        payload = json.dumps(dict(generation=self.generation, native_id=self.sid,
                                  project=self.project, accept=False)).encode()
        for token, success in ((self.token, True), ('fictional-invalid-token', False)):
            with self.subTest(success=success):
                with socket.create_connection(('127.0.0.1', server.PORT), timeout=3) as transport:
                    transport.sendall((f'POST /claude-mod/poll HTTP/1.1\r\nHost: 127.0.0.1:{server.PORT}\r\n'
                        f'Authorization: Bearer {token}\r\nContent-Type: application/json\r\n'
                        f'Content-Length: {len(payload)}\r\n\r\n').encode() + payload)
                    response = http.client.HTTPResponse(transport)
                    response.begin()
                    self.assertEqual(response.status == 200, success)
                    self.assertEqual(response.getheader('Connection'), 'close')
                    self.assertTrue(response.will_close)
                    response.read()
                    self.assertEqual(transport.recv(1), b'', 'server closed the advertised connection')

    def test_owner_keep_alive_and_explicit_client_close_remain_truthful(self):
        conn = http.client.HTTPConnection('127.0.0.1', server.PORT, timeout=3)
        try:
            first_socket = None
            for number in range(3):
                headers = {'X-Live-Room-Key': server.KEY, 'Content-Type': 'application/json'}
                if number == 2:
                    headers['Connection'] = 'close'
                conn.request('POST', '/claude-mod-setup-status', '{}', headers)
                active_socket = conn.sock
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.will_close, number == 2)
                if number == 2:
                    self.assertEqual(response.getheader('Connection'), 'close')
                else:
                    self.assertNotEqual(response.getheader('Connection'), 'close')
                response.read()
                if number == 0:
                    first_socket = active_socket
                else:
                    self.assertIs(active_socket, first_socket, 'ordinary owner reads reuse the connection')
        finally:
            conn.close()

    def test_existing_explicit_close_header_is_not_duplicated(self):
        with patch.object(server, 'ATTACHMENTS', None):
            conn = http.client.HTTPConnection('127.0.0.1', server.PORT, timeout=3)
            try:
                conn.request('GET', '/api/attachments/status', headers={'X-Live-Room-Key': server.KEY})
                response = conn.getresponse()
                self.assertGreaterEqual(response.status, 400)
                self.assertEqual(response.headers.get_all('Connection'), ['close'])
                self.assertTrue(response.will_close)
                response.read()
            finally:
                conn.close()

    def enroll(self):
        status, pair = self.http('/claude-mod-pair', {'agent': self.aid}, owner=True)
        self.assertEqual(status, 200, pair)
        self.assertEqual(pair['command'], f"/watch-connect {server.PORT}:"+pair['pair_code'])
        status, enrollment = self.http('/claude-mod/enroll', {'code': pair['pair_code'], 'native_id': self.sid, 'project': self.project})
        self.assertEqual(status, 200, enrollment)
        self.token, self.generation = enrollment['token'], enrollment['generation']
        return pair, enrollment

    def request(self, question='How is the fictional work going?', request_id=None):
        payload = dict(agent=self.aid, question=question, request_id=request_id or uid())
        status, row = self.http('/agent-message', payload, owner=True)
        self.assertEqual(status, 200, row)
        return payload, row

    def poll(self, accept=True, **override):
        return self.http('/claude-mod/poll', dict(generation=self.generation, native_id=self.sid, project=self.project, accept=accept, **override), token=self.token)

    def event(self, claim, kind, **extra):
        return self.http('/claude-mod/event', dict(generation=self.generation, native_id=self.sid, request_id=claim['request_id'], attempt_id=claim['attempt_id'], kind=kind, **extra), token=self.token)

    def answer(self, claim, turn=None, text='Fictional completion.'):
        return self.event(claim, 'answered', turn_id=turn or uid(), answer='WATCH_REPLY '+claim['request_id']+'\n'+text)

    def row(self, rid):
        return next(r for r in self.store.snapshot()['requests'] if r['request_id'] == rid)

    def reconnect(self):
        status, value = self.http('/claude-mod/connect', {'native_id': self.sid, 'project': self.project}, token=self.token)
        self.assertEqual(status, 200, value)
        self.generation = value['generation']
        return value

    def test_pair_auth_schema_native_project_expiry_and_single_use(self):
        self.assertEqual(self.http('/claude-mod-pair', {'agent':self.aid})[0], 403)
        self.assertEqual(self.http('/claude-mod-pair', {'agent':self.aid,'token':'forged'},owner=True)[0],400)
        self.assertEqual(self.http('/claude-mod-pair', {'agent':'x:'+uid()},owner=True)[0],400)
        pair, enrollment = self.enroll()
        self.assertNotIn('token', pair)
        body = dict(code=pair['pair_code'],native_id=self.sid,project=self.project)
        self.assertEqual(self.http('/claude-mod/enroll',body)[0],403)
        self.assertNotIn(enrollment['token'],json.dumps(self.store.snapshot()))
        stored = self.store.db.execute('SELECT token_hash FROM claude_mod_enrollments').fetchone()[0]
        self.assertNotEqual(stored,enrollment['token'])
        pair = self.store.mods.pair(self.aid,self.agents,server.PORT)
        self.assertEqual(self.http('/claude-mod/enroll',dict(body,code=pair['pair_code'],native_id=uid()))[0],403)
        self.assertEqual(self.http('/claude-mod/enroll',dict(body,code=pair['pair_code'],project=self.wrong_project))[0],403)
        self.store.db.execute('UPDATE claude_mod_pairs SET expires=0');self.store.db.commit()
        self.assertEqual(self.http('/claude-mod/enroll',dict(body,code=pair['pair_code']))[0],403)

    def test_owner_http_to_claim_to_exact_ordinary_reply_without_codex(self):
        self.enroll()
        self.assertTrue(self.store.owner_capabilities(self.aid,self.agents)['actions']['queue']['available'])
        self.assertTrue(self.store.snapshot()['capabilities']['claude'])
        payload, row = self.request()
        self.assertEqual(row['state'],'sending')
        status, poll = self.poll();self.assertEqual(status,200,poll)
        claim = poll['claim']
        self.assertEqual(claim['native_id'],self.sid)
        self.assertEqual(claim['envelope'],messaging.envelope(payload['request_id'],payload['question'],version=3,author='owner'))
        self.assertNotIn('reply tool',claim['envelope'])
        turn = uid()
        self.assertEqual(self.event(claim,'started',turn_id=turn)[1]['state'],'awaiting_reply')
        self.assertEqual(self.answer(claim,turn)[1]['state'],'answered')
        row = self.row(payload['request_id'])
        self.assertEqual((row['state'],row['reply']),('answered','Fictional completion.'))
        self.assertIsNone(self.poll()[1]['claim'])
        self.assertIsNone(peer_lifecycle.get(self.store.db, payload['request_id']))

    def test_tick_never_dispatches_polls_or_overwrites_mod_rows(self):
        self.enroll();payload,_=self.request()
        with patch.object(self.store,'_send',side_effect=AssertionError('legacy send')), patch.object(self.store,'_poll',side_effect=AssertionError('legacy poll')):
            self.store.tick()
            self.assertEqual(self.row(payload['request_id'])['state'],'sending')
            claim=self.poll()[1]['claim'];self.answer(claim)
            self.store.tick()
        self.assertEqual(self.row(payload['request_id'])['state'],'answered')

    def test_transient_guarded_rows_refusal_retries_the_claude_maintenance_path(self):
        self.enroll()
        payload, _ = self.request()
        request_id = payload['request_id']
        before = next(row for row in self.store._rows() if row['request_id'] == request_id)
        with patch.object(self.store.antigravity, 'tick'), \
                patch.object(self.store, '_rows', side_effect=messaging.OwnerGuardError('Fictional row protection.')):
            self.store.tick()
        self.assertFalse(self.store.worker_failed)
        self.assertEqual(next(row for row in self.store._rows() if row['request_id'] == request_id), before)
        status, polled = self.poll()
        self.assertEqual(status, 200, polled)
        self.assertEqual(polled['claim']['request_id'], request_id)

    def test_owner_pin_preparation_preserves_a_transient_capability_refusal(self):
        request_id, _ = self.pinned_owner_request()
        row = next(row for row in self.store._rows() if row['request_id'] == request_id)
        directory = self.store.shared.directory
        target = directory.resolve(row['agent'], row['directory_revision'], require_reachable=False)
        # Keep this already verified pin stable so the injected failure belongs to the owner capability check.
        with patch.object(directory, 'resolve', return_value=target), \
                patch.object(self.store.mods, 'capability',
                             side_effect=RequestStorageError('Fictional capability protection.')):
            with self.assertRaises(RequestStorageError):
                self.store.owner_pin.prepare(row)
        self.assertFalse(next(row for row in self.store._rows() if row['request_id'] == request_id)['launched'])

    def test_busy_pipeline_waits_distinct_rows_and_duplicate_clicks_do_not_reclaim(self):
        self.enroll();payload,_=self.request()
        self.assertEqual(self.http('/agent-message',payload,owner=True)[0],200)
        self.assertEqual(self.http('/agent-message',dict(payload,question='Conflict'),owner=True)[0],409)
        second,_=self.request('A distinct later instruction')
        self.assertIsNone(self.poll(False)[1]['claim'])
        first=self.poll()[1]['claim']
        self.assertEqual(first['request_id'],payload['request_id'])
        self.assertIsNone(self.poll()[1]['claim'])
        self.assertIsNone(self.poll(False)[1]['claim'])
        self.answer(first)
        self.assertEqual(self.poll()[1]['claim']['request_id'],second['request_id'])

    def test_atomic_concurrent_claim_and_owner_duplicate(self):
        self.enroll();payload,_=self.request()
        with ThreadPoolExecutor(6) as pool:
            results=list(pool.map(lambda _:self.poll(),range(12)))
        claims=[v['claim'] for status,v in results if status==200 and v['claim']]
        self.assertEqual(len(claims),1)
        self.assertEqual(len(self.store._rows()),1)
        self.assertEqual(self.http('/agent-message',payload,owner=True)[1]['request_id'],payload['request_id'])

    def test_unknown_after_started_releases_next_distinct_message_without_resubmit(self):
        self.enroll()
        first,_=self.request()
        second,_=self.request('Distinct instruction after the earlier turn ends without a reply')
        claim=self.poll()[1]['claim']
        turn=uid()
        self.assertEqual(self.event(claim,'started',turn_id=turn)[1]['state'],'awaiting_reply')
        self.assertEqual(self.event(claim,'unknown')[1]['state'],'unknown')
        self.assertEqual(self.row(first['request_id'])['state'],'unknown')
        self.assertEqual(self.row(first['request_id']).get('reply',''),'')
        self.assertEqual(self.poll()[1]['claim']['request_id'],second['request_id'])
        self.assertEqual(self.answer(claim,turn)[1]['state'],'answered','late matching reply remains recoverable')

    def test_completion_beats_start_and_settlement_monotonic_idempotent_conflict(self):
        self.enroll();payload,_=self.request();claim=self.poll()[1]['claim'];turn=uid()
        complete=self.answer(claim,turn)
        self.assertEqual(complete[0],200)
        self.assertEqual(self.answer(claim,turn),complete)
        for kind,extra in [('submitted',{}),('started',{'turn_id':turn}),('dropped',{}),('unknown',{})]:
            self.assertEqual(self.event(claim,kind,**extra)[1]['state'],'answered')
        self.assertEqual(self.answer(claim,uid())[0],409)
        self.assertEqual(self.answer(claim,turn,text='Changed answer')[0],409)
        self.assertEqual(self.row(payload['request_id'])['reply'],'Fictional completion.')

    def test_wrong_claim_origin_reply_marker_and_turn_do_not_bind(self):
        self.enroll();payload,_=self.request();claim=self.poll()[1]['claim'];turn=uid()
        wrong=dict(claim,attempt_id=uid())
        self.assertEqual(self.event(wrong,'started',turn_id=turn)[0],409)
        self.assertEqual(self.event(claim,'answered',turn_id=turn,answer='Unrelated answer')[0],409)
        bad='WATCH_REPLY '+payload['request_id']+'\nWATCH_REPLY '+uid()
        self.assertEqual(self.event(claim,'answered',turn_id=turn,answer=bad)[0],409)
        self.event(claim,'started',turn_id=turn)
        self.assertEqual(self.event(claim,'submitted')[1]['state'],'awaiting_reply')
        self.assertEqual(self.event(claim,'unknown')[1]['state'],'unknown')
        self.assertEqual(self.answer(claim,uid())[0],409)
        self.assertEqual(self.row(payload['request_id'])['state'],'unknown')
        self.assertEqual(self.event(claim,'answered',turn_id=turn,answer='x'*16001)[0],400)

    def test_legacy_marker_only_completion_acknowledges_original_bound_turn(self):
        self.enroll()
        for question, suffix in (('Fictional first question.', ''), ('Fictional second question.', '\n \t\x1f\u00a0\u3000')):
            payload, _ = self.request(question)
            claim = self.poll()[1]['claim']
            turn = uid()
            answer = 'WATCH_REPLY ' + claim['request_id'] + suffix
            self.assertEqual(self.event(claim, 'answered', turn_id=turn, answer=answer)[0], 409)
            self.assertEqual(self.event(claim, 'started', turn_id=turn)[0], 200)
            self.assertEqual(self.event(claim, 'answered', turn_id=uid(), answer=answer)[0], 409)
            self.assertEqual(self.event(dict(claim, attempt_id=uid()), 'answered', turn_id=turn, answer=answer)[0], 409)
            self.assertEqual(self.row(payload['request_id'])['state'], 'awaiting_reply')
            completed = self.event(claim, 'answered', turn_id=turn, answer=answer)
            self.assertEqual(completed, (200, dict(request_id=claim['request_id'], state='unknown', turn_id=turn)))
            self.assertEqual(self.event(claim, 'answered', turn_id=turn, answer=answer), completed)
            result = self.row(payload['request_id'])
            self.assertEqual(result['reply'], '')
            self.assertIn('turn completed', result['error'])
            with self.store.lock:
                retained = next(r for r in self.store.mods.rows() if r['request_id'] == claim['request_id'])
            self.assertEqual((retained['execution_outcome'], retained['capture_disposition'], retained['settled']),
                             ('completed', 'unusable', True))

    def test_locked_storage_returns_503_then_accepts_original_completion(self):
        self.enroll()
        payload, _ = self.request()
        claim = self.poll()[1]['claim']
        turn = uid()
        self.assertEqual(self.event(claim, 'started', turn_id=turn)[0], 200)
        locker = sqlite3.connect(self.base/'state'/'officer-messages.sqlite3')
        try:
            locker.execute('BEGIN IMMEDIATE')
            failed_status, failure = self.answer(claim, turn)
        finally:
            locker.rollback()
            locker.close()
        self.assertEqual(failed_status, 503, failure)
        self.assertNotIn('locked', json.dumps(failure))
        self.assertEqual(self.row(payload['request_id'])['state'], 'awaiting_reply')
        self.assertEqual(self.answer(claim, turn)[0], 200)
        self.assertEqual(self.row(payload['request_id'])['reply'], 'Fictional completion.')

    def test_malformed_request_stays_400_and_store_value_error_is_503(self):
        self.enroll()
        with patch.object(self.store.mods, 'call', side_effect=ValueError('Fictional internal storage detail')) as call:
            malformed = [(b'{"unfinished":', {}), (b'{"text":"\xff"}', {}), (b'{}', {'Content-Length': 'invalid'})]
            for body, extra_headers in malformed:
                with self.subTest(body=body, extra_headers=extra_headers):
                    conn = http.client.HTTPConnection('127.0.0.1', server.PORT, timeout=3)
                    try:
                        conn.request('POST', '/claude-mod/event', body,
                                     {'Authorization': 'Bearer '+self.token, **extra_headers})
                        response = conn.getresponse()
                        self.assertEqual(response.status, 400)
                        self.assertEqual(json.loads(response.read())['error_code'], 'invalid_request')
                    finally:
                        conn.close()
            call.assert_not_called()
            status, failure = self.http('/claude-mod/event', {}, token=self.token)
            self.assertEqual(status, 503, failure)
            self.assertNotIn('Fictional internal storage detail', json.dumps(failure))

    def test_peer_row_never_claimed_or_exposed_as_owner_mod_history(self):
        self.enroll();payload,_=self.request()
        with self.store.lock,self.store.db:
            row=next(r for r in self.store._rows() if r['request_id']==payload['request_id'])
            row['origin']='peer';row['created']=time.time();self.store.mods.put(row)
        result=self.poll()[1]
        self.assertIsNone(result['claim'])
        self.assertEqual(result['requests'],[])
        self.assertEqual(self.store.snapshot()['requests'],[])

    def test_service_auth_host_origin_generation_target_and_scope(self):
        self.enroll()
        body=dict(generation=self.generation,native_id=self.sid,project=self.project,accept=True)
        for token in ('bad',server.KEY):
            self.assertEqual(self.http('/claude-mod/poll',body,token=token)[0],403)
        self.assertEqual(self.http('/claude-mod/poll',body,owner=True)[0],403)
        for headers in ({'Host':'localhost:'+str(server.PORT)},{'Origin':'http://127.0.0.1:'+str(server.PORT)}):
            self.assertEqual(self.http('/claude-mod/poll',body,token=self.token,**headers)[0],403)
        self.assertEqual(self.http('/claude-mod/poll',dict(body,generation=uid()),token=self.token)[0],409)
        self.assertEqual(self.http('/claude-mod/poll',dict(body,native_id=uid()),token=self.token)[0],409)
        self.assertEqual(self.http('/claude-mod/poll',dict(body,origin='owner'),token=self.token)[0],400)
        self.assertEqual(self.http('/claude-mod/send_message',body,token=self.token)[0],403)

    def test_disconnect_reconnect_status_and_late_reply_replay_no_resubmit(self):
        self.enroll();payload,_=self.request();claim=self.poll()[1]['claim'];old_generation=self.generation
        self.assertEqual(self.http('/claude-mod/disconnect',dict(generation=self.generation,native_id=self.sid),token=self.token)[0],200)
        self.assertFalse(self.store.owner_capabilities(self.aid,self.agents)['actions']['queue']['available'])
        self.assertEqual(self.row(payload['request_id'])['state'],'unknown')
        self.reconnect();self.assertNotEqual(old_generation,self.generation)
        result=self.poll()[1]
        self.assertIsNone(result['claim'])
        self.assertEqual(result['requests'][0]['attempt_id'],claim['attempt_id'])
        self.assertNotIn('envelope',result['requests'][0])
        self.assertEqual(self.answer(claim)[1]['state'],'answered')
        later,_=self.request('Distinct new explicit request after reconnect')
        self.assertEqual(self.poll()[1]['claim']['request_id'],later['request_id'])

    def test_lost_claim_response_reconnect_never_returns_same_payload(self):
        self.enroll();payload,_=self.request();claim=self.poll()[1]['claim']
        self.assertIsNone(self.poll()[1]['claim'])
        self.reconnect()
        status,result=self.poll()
        self.assertEqual(status,200)
        self.assertIsNone(result['claim'])
        self.assertEqual(result['requests'][0]['state'],'unknown')
        self.assertEqual(result['requests'][0]['request_id'],claim['request_id'])

    def test_watch_restart_preserves_waiting_but_attempted_unknown_no_reclaim(self):
        self.enroll();first,_=self.request();claim=self.poll()[1]['claim'];second,_=self.request('Wait through restart')
        self.store.close()
        self.store=messaging.MessagingStore(str(self.base/'state'),str(self.base/'sessions'))
        self.store.codex_available=False;server.MESSAGING=self.store
        self.assertEqual(self.row(first['request_id'])['state'],'unknown')
        self.assertEqual(self.row(second['request_id'])['state'],'sending')
        self.assertFalse(self.store.owner_capabilities(self.aid,self.agents)['actions']['queue']['available'])
        self.reconnect()
        self.assertEqual(self.poll()[1]['claim']['request_id'],second['request_id'])
        self.assertEqual(self.row(first['request_id'])['state'],'unknown')
        self.answer(claim)
        self.assertEqual(self.row(first['request_id'])['state'],'answered')

    def test_unclaimed_expiry_is_terminal_but_attempted_expiry_can_reply(self):
        self.enroll();first,_=self.request();claim=self.poll()[1]['claim'];second,_=self.request('Never claimed')
        with self.store.lock,self.store.db:
            for row in self.store._rows():
                row['created']=time.time()-mod.TTL-1;self.store.mods.put(row)
        self.assertIsNone(self.poll()[1]['claim'])
        self.assertEqual(self.row(second['request_id'])['state'],'failed')
        self.assertIn('Nothing was submitted',self.row(second['request_id'])['error'])
        self.assertEqual(self.row(first['request_id'])['state'],'expired')
        self.assertEqual(self.answer(claim)[1]['state'],'answered')

    def test_lease_lapse_requires_reconnect_never_retries_pending(self):
        self.enroll();payload,_=self.request();self.poll()
        self.store.db.execute('UPDATE claude_mod_enrollments SET last_seen=0');self.store.db.commit()
        self.assertFalse(self.store.owner_capabilities(self.aid,self.agents)['actions']['queue']['available'])
        self.assertEqual(self.row(payload['request_id'])['state'],'unknown')
        self.assertEqual(self.poll()[0],409)
        self.reconnect();self.assertIsNone(self.poll()[1]['claim'])

    def test_repair_revokes_old_token_without_redirecting_old_waiting_request(self):
        self.enroll();payload,_=self.request();oldtoken=self.token
        self.enroll()
        self.assertEqual(self.http('/claude-mod/connect',dict(native_id=self.sid,project=self.project),token=oldtoken)[0],403)
        self.assertIsNone(self.poll()[1]['claim'])
        self.assertEqual(self.row(payload['request_id'])['state'],'sending')

    def global_setup(self):
        status, pair = self.http('/claude-mod-setup', {}, owner=True)
        self.assertEqual(status, 200, pair)
        self.assertEqual(pair['command'], f'/watch-setup {server.PORT}:'+pair['pair_code'])
        status, grant = self.http('/claude-mod/setup', {'code':pair['pair_code']})
        self.assertEqual(status, 200, grant)
        return pair, grant

    def register_global(self, grant, client=None, seq=0, **overrides):
        body = dict(native_id=self.sid, project=self.project, client_id=client or uid(), connection_seq=seq)
        body.update(overrides)
        status, value = self.http('/claude-mod/register', body, token=grant['grant'])
        if status == 200:
            self.token, self.generation = value['token'], value['generation']
        return status, value, body

    def global_poll(self, client, accept=True):
        return self.http('/claude-mod/poll', dict(generation=self.generation,native_id=self.sid,
            project=self.project,accept=accept,client_id=client),token=self.token)

    def shared_progress_request(self):
        import chat_directory
        import peer_bridge
        root = self.base/'claude'/'fictional'
        root.mkdir(parents=True)
        (root/(self.sid+'.jsonl')).write_text(json.dumps(dict(type='custom-title', customTitle='Fictional',
            sessionId=self.sid, cwd=self.project))+'\n')
        codex = self.base/'codex'
        (codex/'sessions').mkdir(parents=True)
        directory = chat_directory.ChatDirectory(str(codex), str(root.parent), policy={'history_days':'all'},
            codex_sessions=str(codex/'sessions'), live_snapshot=lambda: server.shared_directory_snapshot(self.store))
        self.store.shared.directory = directory
        with self.store.lock:
            service = peer_bridge.initialize_service(self.store.db, {'history_days':'all'})
            credential = peer_bridge.service_credential(self.store.db, service['credential_id'])
        status, setup = self.http('/claude-mod-setup', {'peer_receive':True}, owner=True)
        self.assertEqual(status, 200, setup)
        status, grant = self.http('/claude-mod/setup', {'code':setup['pair_code']})
        self.assertEqual(status, 200, grant)
        status, registration, body = self.register_global(grant, peer_protocol=1, lifecycle_protocol=2)
        self.assertEqual(status, 200, registration)
        for _ in range(30):
            if directory.refresh(force=True)['complete']:
                break
        target = directory.list_agents()['agents'][0]
        sent = self.store.shared.send(credential, target['agent_id'], target['identity_revision'],
                                      'Report fictional progress.', uid(), 'Fictional requester')
        tid = self.store.db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                                    (sent['request_id'],)).fetchone()[0]
        return tid, sent['request_id'], body['client_id']

    def pinned_owner_request(self):
        import chat_directory
        _, grant = self.global_setup()
        status, _, body = self.register_global(grant, lifecycle_protocol=2)
        self.assertEqual(status, 200)
        root = self.base.resolve() / 'pinned-claude' / 'fictional'
        root.mkdir(parents=True)
        (root / (self.sid + '.jsonl')).write_text(json.dumps(dict(type='custom-title', customTitle='Fictional',
            sessionId=self.sid, cwd=self.project)) + '\n', encoding='utf-8')
        codex = self.base.resolve() / 'pinned-codex'
        (codex / 'sessions').mkdir(parents=True)
        directory = chat_directory.ChatDirectory(str(codex), str(root.parent),
            policy={'providers': ['claude'], 'history_days': 'all'}, cache_seconds=0,
            live_snapshot=lambda: server.shared_directory_snapshot(self.store))
        self.store.shared.directory = directory
        for _ in range(30):
            if directory.refresh(force=True)['complete']:
                break
        self.assertTrue(directory.status()['complete'])
        target = directory.list_agents(provider='claude')['agents'][0]
        request_id = uid()
        self.store.owner_action('queue', self.aid, 'Fictional pinned owner request.', request_id,
                                self.agents, directory_revision=target['identity_revision'])
        return request_id, body['client_id']

    def test_owner_pin_preparation_is_off_lock_and_cached_check_is_inside_the_claim_transaction(self):
        request_id, client = self.pinned_owner_request()
        pin_type = type(self.store.owner_pin)
        prepare, check = pin_type.prepare, pin_type.check
        calls = []

        def preparing(pin, row):
            self.assertFalse(self.store.lock._is_owned())
            self.assertFalse(self.store.db.in_transaction)
            calls.append('prepare')
            return prepare(pin, row)

        def checking(pin, agent, revision):
            self.assertTrue(self.store.lock._is_owned())
            self.assertTrue(self.store.db.in_transaction)
            calls.append('check')
            return check(pin, agent, revision)

        with patch.object(pin_type, 'prepare', preparing), patch.object(pin_type, 'check', checking):
            status, polled = self.global_poll(client)
        self.assertEqual(status, 200, polled)
        self.assertEqual(polled['claim']['request_id'], request_id)
        self.assertEqual(calls, ['prepare', 'check'])

    def test_owner_pin_transient_preparation_keeps_the_same_request_for_a_later_poll(self):
        request_id, client = self.pinned_owner_request()
        with patch.object(type(self.store.owner_pin), 'prepare',
                          side_effect=RequestStorageError('Fictional temporary pin refusal.')):
            status, polled = self.global_poll(client)
        self.assertEqual(status, 200, polled)
        self.assertIsNone(polled['claim'])
        raw = next(row for row in self.store._rows() if row['request_id'] == request_id)
        self.assertEqual((raw['state'], raw['launched']), ('sending', False))
        status, polled = self.global_poll(client)
        self.assertEqual(status, 200, polled)
        self.assertEqual(polled['claim']['request_id'], request_id)

    def test_cached_owner_pin_refusal_keeps_the_existing_failed_wording(self):
        request_id, client = self.pinned_owner_request()
        with patch.object(type(self.store.owner_pin), 'check',
                          side_effect=RequestStorageError('Fictional changed pin.')):
            status, polled = self.global_poll(client)
        self.assertEqual(status, 200, polled)
        self.assertIsNone(polled['claim'])
        self.assertEqual((self.row(request_id)['state'], self.row(request_id)['error']),
                         ('failed', 'The selected chat changed, so nothing was sent.'))

    def test_real_cached_owner_pin_change_after_preparation_prevents_the_claim(self):
        request_id, client = self.pinned_owner_request()
        directory = self.store.shared.directory
        pin_type = type(self.store.owner_pin)
        prepare = pin_type.prepare
        revisions = []

        def prepare_then_change_title(pin, row):
            ready = prepare(pin, row)
            self.assertTrue(ready)
            self.assertFalse(self.store.lock._is_owned())
            self.assertFalse(self.store.db.in_transaction)
            path = self.base.resolve() / 'pinned-claude/fictional' / (self.sid + '.jsonl')
            with path.open('a', encoding='utf-8') as transcript:
                transcript.write(json.dumps(dict(type='custom-title', customTitle='Changed fictional title',
                                                 sessionId=self.sid, cwd=self.project)) + '\n')
            for _ in range(30):
                if directory.refresh(force=True)['complete']:
                    break
            self.assertTrue(directory.status()['complete'])
            current = directory.list_agents(provider='claude')['agents'][0]
            self.assertNotEqual(current['identity_revision'], row['directory_revision'])
            revisions.append((row['directory_revision'], current['identity_revision']))
            return ready

        with patch.object(pin_type, 'prepare', prepare_then_change_title):
            status, polled = self.global_poll(client)
        self.assertEqual(status, 200, polled)
        self.assertEqual(len(revisions), 1)
        self.assertIsNone(polled['claim'])
        raw = next(row for row in self.store._rows() if row['request_id'] == request_id)
        self.assertEqual((raw['state'], raw['error']),
                         ('failed', 'The selected chat changed, so nothing was sent.'))
        self.assertFalse(raw['launched'])
        self.assertFalse(raw.get('mod_attempt_id'))

    def test_shared_claim_put_keeps_direct_storage_and_progress_order_without_save(self):
        tid, _, client = self.shared_progress_request()
        ensure, observe = mod.peer_progress.ensure, mod.peer_progress.observe
        calls = []

        def checked_ensure(host, row):
            if row['request_id'] == tid:
                self.assertTrue(self.store.lock._is_owned())
                self.assertTrue(self.store.db.in_transaction)
                current = json.loads(self.store.db.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone()[0])
                self.assertTrue(current['launched'])
                calls.append('ensure')
                with closing(sqlite3.connect(str(self.base / 'state/officer-messages.sqlite3'))) as observer:
                    previous = json.loads(observer.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone()[0])
                    self.assertFalse(previous['launched'])
            return ensure(host, row)

        def checked_observe(host, row, kind):
            if row['request_id'] == tid:
                self.assertTrue(self.store.lock._is_owned())
                self.assertTrue(self.store.db.in_transaction)
                self.assertEqual(calls, ['ensure'])
                calls.append(kind)
            return observe(host, row, kind)

        with patch.object(self.store, '_save', side_effect=AssertionError('Claude put must not use ordinary save.')), \
                patch.object(mod.peer_progress, 'ensure', checked_ensure), \
                patch.object(mod.peer_progress, 'observe', checked_observe):
            status, polled = self.global_poll(client)
        self.assertEqual(status, 200, polled)
        self.assertEqual(polled['claim']['request_id'], tid)
        self.assertEqual(calls, ['ensure', 'claim_issued'])
        self.assertFalse(self.store.db.in_transaction)
        self.assertIsNotNone(peer_lifecycle.get(self.store.db, tid)['evidence']['progress']['claim_issued_at'])

    def progress_event(self, claim, client, kind, **extra):
        return self.http('/claude-mod/event', dict(generation=self.generation, native_id=self.sid,
            client_id=client, request_id=claim['request_id'], attempt_id=claim['attempt_id'],
            kind=kind, **extra), token=self.token)

    def peer_age_with_live_enrollment(self, clock, tid, age):
        now = peer_lifecycle.get(self.store.db, tid)['created'] + age
        clock.time.return_value = now
        # Simulate intervening successful heartbeats; age alone is under test.
        with self.store.lock, self.store.db:
            cursor = self.store.db.execute(
                'UPDATE claude_mod_enrollments SET last_seen=? WHERE agent=? AND generation=?',
                (now - 1, self.aid, self.generation))
        self.assertEqual(cursor.rowcount, 1)
        return now

    def test_started_shared_mod_remains_open_and_can_answer_before_content_cutoff(self):
        import peer_bridge
        tid, request_id, client = self.shared_progress_request()
        status, poll = self.global_poll(client)
        self.assertEqual(status, 200, poll)
        claim = poll['claim']
        turn = 'fictional-long-turn'
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id=turn)[0], 200)
        with patch.object(mod, 'time', wraps=time) as clock, patch.object(peer_bridge, 'time', wraps=time) as result_clock:
            for age in (600, mod.TTL + 1, 6 * 3600, messaging.RETENTION - 1):
                with self.subTest(age=age):
                    result_clock.time.return_value = self.peer_age_with_live_enrollment(clock, tid, age)
                    status, poll = self.global_poll(client)
                    self.assertEqual(status, 200, poll)
                    self.assertIsNone(poll['claim'])
                    self.assertEqual(poll['requests'][0]['state'], 'awaiting_reply')
                    self.assertEqual(self.store.shared.result(request_id)['state'], 'awaiting_reply')
                    self.assertEqual(peer_lifecycle.blockers(self.store.db, self.aid)[0][:2], (tid, 'running'))
            completed = dict(turn_id=turn, outcome='answered', answer='WATCH_REPLY '+tid+'\nFictional late reply.',
                             event_id=uid(), occurred_at=1)
            self.assertEqual(self.progress_event(claim, client, 'completed', **dict(completed, turn_id='wrong-turn'))[0], 409)
            self.assertEqual(peer_lifecycle.blockers(self.store.db, self.aid)[0][:2], (tid, 'running'))
            self.assertEqual(self.progress_event(claim, client, 'completed', **completed)[0], 200)
            result = self.store.shared.result(request_id)
            self.assertEqual((result['state'], result['reply']), ('answered', 'Fictional late reply.'))
            self.assertEqual(peer_lifecycle.blockers(self.store.db, self.aid), [])

    def test_shared_mod_claim_without_start_keeps_fence_until_real_disconnect(self):
        tid, _, client = self.shared_progress_request()
        status, poll = self.global_poll(client)
        self.assertEqual(status, 200, poll)
        claim = poll['claim']
        with patch.object(mod, 'time', wraps=time) as clock:
            for age in (600, mod.TTL + 1, 6 * 3600):
                with self.subTest(age=age):
                    self.peer_age_with_live_enrollment(clock, tid, age)
                    status, poll = self.global_poll(client)
                    self.assertEqual(status, 200, poll)
                    self.assertIsNone(poll['claim'])
                    self.assertEqual(poll['requests'][0]['state'], 'queued')
                    self.assertEqual(peer_lifecycle.blockers(self.store.db, self.aid)[0][:2], (tid, 'submitted'))
            self.assertEqual(self.progress_event(claim, client, 'submitted')[0], 200)
            progress = peer_lifecycle.get(self.store.db, tid)['evidence']['progress']
            self.assertIsNone(progress['accepted_at'])
            self.assertIsNone(progress['started_at'])
            self.assertEqual(self.http('/claude-mod/disconnect', dict(generation=self.generation,
                native_id=self.sid, client_id=client), token=self.token)[0], 200)
        self.assertEqual(peer_lifecycle.blockers(self.store.db, self.aid)[0][:2], (tid, 'uncertain'))

    def test_shared_mod_live_disconnect_stamps_one_hold_and_restart_preserves_it(self):
        tid, _, client = self.shared_progress_request()
        claim = self.global_poll(client)[1]['claim']
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        observed = time.time() + 2
        with patch.object(peer_lifecycle, 'time', wraps=time) as clock:
            clock.time.return_value = observed
            status, result = self.http('/claude-mod/disconnect', dict(generation=self.generation,
                native_id=self.sid, client_id=client), token=self.token)
        self.assertEqual(status, 200, result)
        first = peer_lifecycle.hold_episode(peer_lifecycle.get(self.store.db, tid))
        self.assertIsNotNone(first)
        self.assertEqual((first['since'], first['due_at']), (observed, observed + 300))
        self.store.close()
        self.store = messaging.MessagingStore(str(self.base/'state'), str(self.base/'sessions'))
        self.store.codex_available = False
        server.MESSAGING = self.store
        self.assertEqual(peer_lifecycle.hold_episode(peer_lifecycle.get(self.store.db, tid)), first)

    def test_shared_mod_restart_does_not_invent_a_hold_start(self):
        tid, _, client = self.shared_progress_request()
        claim = self.global_poll(client)[1]['claim']
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        self.assertIsNone(peer_lifecycle.hold_episode(peer_lifecycle.get(self.store.db, tid)))
        self.store.close()
        self.store = messaging.MessagingStore(str(self.base/'state'), str(self.base/'sessions'))
        self.store.codex_available = False
        server.MESSAGING = self.store
        record = peer_lifecycle.get(self.store.db, tid)
        self.assertEqual(record['execution'], 'uncertain')
        self.assertIsNone(peer_lifecycle.hold_episode(record))

    def test_shared_mod_put_without_live_observation_does_not_date_hold(self):
        tid, _, client = self.shared_progress_request()
        claim = self.global_poll(client)[1]['claim']
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        self.assertEqual(peer_lifecycle.get(self.store.db, tid)['execution'], 'running')
        with self.store.lock, self.store.db:
            row = next(row for row in self.store.mods.rows() if row['request_id'] == tid)
            self.store.mods.put(dict(row, state='unknown'))
        record = peer_lifecycle.get(self.store.db, tid)
        self.assertEqual(record['execution'], 'uncertain')
        self.assertIsNone(peer_lifecycle.hold_episode(record))

    def test_shared_mod_live_unknown_receipt_dates_its_first_genuine_hold(self):
        tid, _, client = self.shared_progress_request()
        claim = self.global_poll(client)[1]['claim']
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        observed = peer_lifecycle.get(self.store.db, tid)['created'] + 10
        with patch.object(peer_lifecycle, 'time', wraps=time) as clock:
            clock.time.return_value = observed
            status, result = self.progress_event(claim, client, 'unknown')
        self.assertEqual(status, 200, result)
        record = peer_lifecycle.get(self.store.db, tid)
        self.assertEqual(record['execution'], 'uncertain')
        episode = peer_lifecycle.hold_episode(record)
        self.assertIsNotNone(episode)
        self.assertEqual((episode['since'], episode['due_at']), (observed, observed + 300))

    def test_pruned_shared_mod_unknown_receipt_dates_its_first_genuine_hold(self):
        tid, _, client = self.shared_progress_request()
        claim = self.global_poll(client)[1]['claim']
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        observed = peer_lifecycle.get(self.store.db, tid)['created'] + messaging.RETENTION + 1
        with self.store.lock, self.store.db:
            self.store._prune(self.store._rows(), observed)
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (tid,)).fetchone())
        self.assertEqual(peer_lifecycle.get(self.store.db, tid)['execution'], 'running')
        with patch.object(peer_lifecycle, 'time', wraps=time) as clock:
            clock.time.return_value = observed
            status, result = self.progress_event(claim, client, 'unknown')
        self.assertEqual(status, 200, result)
        record = peer_lifecycle.get(self.store.db, tid)
        self.assertEqual(record['execution'], 'uncertain')
        episode = peer_lifecycle.hold_episode(record)
        self.assertIsNotNone(episode)
        self.assertEqual((episode['since'], episode['due_at']), (observed, observed + 300))
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (tid,)).fetchone())

    def test_pruned_submitted_receipt_does_not_date_a_synthesized_unknown(self):
        tid, _, client = self.shared_progress_request()
        claim = self.global_poll(client)[1]['claim']
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        observed = peer_lifecycle.get(self.store.db, tid)['created'] + messaging.RETENTION + 1
        with self.store.lock, self.store.db:
            self.store._prune(self.store._rows(), observed)
        with patch.object(peer_lifecycle, 'time', wraps=time) as clock:
            clock.time.return_value = observed
            status, result = self.progress_event(claim, client, 'submitted')
        self.assertEqual(status, 200, result)
        self.assertIsNone(peer_lifecycle.hold_episode(peer_lifecycle.get(self.store.db, tid)))

    def assert_shared_mod_unsent(self, tid, request_id, poll):
        self.assertIsNone(poll['claim'])
        result = self.store.shared.result(request_id)
        self.assertEqual(result['state'], 'failed')
        self.assertIn('Nothing was submitted', result['error'])
        record = peer_lifecycle.get(self.store.db, tid)
        self.assertEqual(record['execution'], 'dropped')
        self.assertIsNone(record['evidence']['progress']['claim_issued_at'])
        self.assertIsNone(self.store.db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?',
                                               (tid,)).fetchone()[0])
        self.assertEqual(peer_lifecycle.blockers(self.store.db, self.aid), [])

    def test_shared_mod_unclaimed_expires_and_releases_recipient(self):
        tid, request_id, client = self.shared_progress_request()
        with patch.object(mod, 'time', wraps=time) as clock:
            self.peer_age_with_live_enrollment(clock, tid, 600)
            status, poll = self.global_poll(client, accept=False)
            self.assertEqual(status, 200, poll)
            self.assertEqual(poll['requests'], [])
            self.assertEqual(peer_lifecycle.get(self.store.db, tid)['execution'], 'reserved')
            self.peer_age_with_live_enrollment(clock, tid, mod.TTL + 1)
            status, poll = self.global_poll(client)
            self.assertEqual(status, 200, poll)
            self.assert_shared_mod_unsent(tid, request_id, poll)

    def test_shared_mod_rechecks_pin_after_continuation_check_times_out(self):
        import chat_directory
        from contextlib import contextmanager

        tid, request_id, client = self.shared_progress_request()
        later, _ = self.request()
        directory = self.store.shared.directory
        iter_names = chat_directory.private_storage.NoLinkFolder.iter_names
        delayed = []
        folder = os.path.join(directory.claude_root, 'fictional')
        with patch.object(chat_directory, 'time', wraps=time) as clock:
            started = time.monotonic()
            clock.monotonic.return_value = started

            @contextmanager
            def delayed_inventory(held):
                if held.path == folder and directory._claude_pinned_lock.locked():
                    delayed.append(True)
                    clock.monotonic.return_value = started + directory.max_scan_seconds + 1
                with iter_names(held) as names:
                    yield names

            with patch.object(chat_directory.private_storage.NoLinkFolder, 'iter_names', delayed_inventory):
                status, poll = self.global_poll(client)

        self.assertTrue(delayed, 'The held-folder inventory timeout hook must fire')
        self.assertEqual(status, 200, poll)
        self.assertIsNone(poll['claim'])
        self.assertEqual(self.store.shared.result(request_id)['state'], 'sending')
        self.assertEqual(self.row(later['request_id'])['state'], 'sending')
        self.assertEqual(peer_lifecycle.get(self.store.db, tid)['execution'], 'reserved')
        self.assertIsNone(self.store.db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?',
                                               (tid,)).fetchone()[0])
        status, poll = self.global_poll(client)
        self.assertEqual(status, 200, poll)
        self.assertEqual(poll['claim']['request_id'], tid)
        self.assertIsNone(self.global_poll(client)[1]['claim'])

    def test_shared_mod_claim_deadline_rechecked_at_serialized_boundary(self):
        tid, request_id, client = self.shared_progress_request()
        original_poll = self.store.mods.poll
        with patch.object(mod, 'time', wraps=time) as clock:
            before_deadline = self.peer_age_with_live_enrollment(clock, tid, mod.TTL - 1)
            def at_boundary(*args, **kwargs):
                clock.time.return_value = before_deadline + 1
                return original_poll(*args, **kwargs)
            with patch.object(self.store.mods, 'poll', side_effect=at_boundary), \
                    patch.object(self.store.shared, 'authorize_mod_claim_in_transaction',
                                 wraps=self.store.shared.authorize_mod_claim_in_transaction) as authorize:
                status, poll = self.global_poll(client)
            self.assertEqual(status, 200, poll)
            authorize.assert_not_called()
            self.assert_shared_mod_unsent(tid, request_id, poll)

    def test_shared_mod_claim_deadline_rechecked_after_final_blocker_lookup(self):
        import peer_bridge
        tid, request_id, client = self.shared_progress_request()
        blockers = peer_lifecycle.blockers
        checked_at = []
        with patch.object(mod, 'time', wraps=time) as clock, patch.object(peer_bridge, 'time', wraps=time) as bridge_clock:
            before_deadline = self.peer_age_with_live_enrollment(clock, tid, mod.TTL - 1)
            bridge_clock.time.return_value = before_deadline
            def cross_deadline(db, agent, *, excluding=None):
                result = blockers(db, agent, excluding=excluding)
                if excluding == tid:
                    checked_at.append(bridge_clock.time())
                    bridge_clock.time.return_value = before_deadline + 1
                return result
            with patch.object(peer_lifecycle, 'blockers', side_effect=cross_deadline):
                status, poll = self.global_poll(client)
            self.assertEqual(status, 200, poll)
            self.assertEqual(checked_at, [before_deadline])
            self.assert_shared_mod_unsent(tid, request_id, poll)

    def test_shared_mod_progress_tracks_claim_start_and_exact_end_only(self):
        tid, request_id, client = self.shared_progress_request()
        observed = time.time() + 60
        with patch.object(self.store, '_peer_progress_clock', lambda: observed, create=True):
            status, poll = self.global_poll(client)
            self.assertEqual(status, 200, poll)
            claim = poll['claim']
            self.assertEqual(claim['request_id'], tid)
            def progress():
                return peer_lifecycle.get(self.store.db, tid)['evidence']['progress']
            reserved = dict(version=1, claim_issued_at=observed, accepted_at=None, started_at=None,
                            last_checked_at=None, ended_at=None)
            self.assertEqual(progress(), reserved)
            observed += 1
            self.assertEqual(self.global_poll(client, accept=False)[0], 200)
            self.assertEqual(self.progress_event(claim, client, 'submitted')[0], 200)
            self.assertEqual(progress(), reserved)
            observed += 1
            self.assertEqual(self.progress_event(dict(claim, attempt_id=uid()), client, 'started', turn_id='fictional-turn')[0], 409)
            self.assertEqual(progress(), reserved)
            self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
            started = dict(reserved, started_at=observed, last_checked_at=observed)
            self.assertEqual(progress(), started)
            observed += 1
            self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
            self.assertEqual(progress(), started)
            completed = dict(turn_id='fictional-turn', outcome='answered', answer='WATCH_REPLY '+tid+'\nFictional reply.',
                             event_id=uid(), occurred_at=1)
            self.assertEqual(self.progress_event(claim, client, 'completed', **completed)[0], 200)
            ended = dict(started, last_checked_at=observed, ended_at=observed)
            self.assertEqual(progress(), ended)
            observed += 1
            self.assertEqual(self.progress_event(claim, client, 'completed', **completed)[0], 200)
            self.assertEqual(progress(), ended)
            self.assertEqual(self.store.shared.result(request_id)['reply'], 'Fictional reply.')

    def test_shared_mod_old_replays_and_bad_clock_do_not_invent_progress(self):
        tid, request_id, client = self.shared_progress_request()
        status, poll = self.global_poll(client)
        self.assertEqual(status, 200, poll)
        claim = poll['claim']
        turn = 'fictional-old-turn'
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id=turn)[0], 200)
        with self.store.lock, self.store.db:
            old = peer_lifecycle.get(self.store.db, tid)['evidence']
            old.pop('progress', None)
            self.store.db.execute('UPDATE peer_execution SET evidence=? WHERE request_id=?', (json.dumps(old), tid))
        with patch.object(self.store, '_peer_progress_clock', lambda: time.time()+60, create=True):
            self.assertEqual(self.progress_event(claim, client, 'started', turn_id=turn)[0], 200)
        empty = dict(version=1, claim_issued_at=None, accepted_at=None, started_at=None,
                     last_checked_at=None, ended_at=None)
        self.assertEqual(peer_lifecycle.get(self.store.db, tid)['evidence']['progress'], empty)
        completed = dict(turn_id=turn, outcome='answered', answer='WATCH_REPLY '+tid+'\nFictional reply.',
                         event_id=uid(), occurred_at=1)
        with patch.object(self.store, '_peer_progress_clock', lambda: float('nan'), create=True):
            self.assertEqual(self.progress_event(claim, client, 'completed', **completed)[0], 200)
        self.assertEqual(self.store.shared.result(request_id)['reply'], 'Fictional reply.')
        self.assertEqual(peer_lifecycle.get(self.store.db, tid)['execution'], 'completed')
        with patch.object(self.store, '_peer_progress_clock', lambda: time.time()+60, create=True):
            self.assertEqual(self.progress_event(claim, client, 'completed', **completed)[0], 200)
        self.assertEqual(peer_lifecycle.get(self.store.db, tid)['evidence']['progress'], empty)

    def test_mod_pruned_payload_completion_settles_without_new_progress_or_body(self):
        import peer_bridge
        tid, request_id, client = self.shared_progress_request()
        observed = time.time() + 60
        with patch.object(self.store, '_peer_progress_clock', lambda: observed, create=True):
            status, poll = self.global_poll(client)
            self.assertEqual(status, 200, poll)
            claim = poll['claim']
            self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
            previous = peer_lifecycle.get(self.store.db, tid)['evidence']['progress']
            with self.store.lock:
                self.store._prune(self.store._rows(), observed + messaging.RETENTION)
            self.assertIsNone(self.store.db.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone())
            observed += 1
            completed = dict(turn_id='fictional-turn', outcome='answered', answer='WATCH_REPLY '+tid+'\nFictional late reply.',
                             event_id=uid(), occurred_at=1)
            self.assertEqual(self.progress_event(claim, client, 'completed', **completed)[0], 200)
            settled = peer_lifecycle.get(self.store.db, tid)
            self.assertEqual(settled['execution'], 'completed')
            self.assertEqual(settled['evidence']['progress'], previous)
            self.assertIsNone(self.store.db.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone())
            with patch.object(peer_bridge, 'time', wraps=time) as clock:
                clock.time.return_value = observed + messaging.RETENTION
                result = self.store.shared.result(request_id)
            self.assertEqual((result['state'], result['reply'], result['text_preview']), ('expired', '', ''))

    def test_global_setup_auth_single_use_status_and_secret_classes(self):
        for path in ('/claude-mod-setup','/claude-mod-setup-status','/claude-mod-revoke'):
            self.assertEqual(self.http(path,{})[0],403)
            self.assertEqual(self.http(path,{'forged':True},owner=True)[0],400)
        pair, grant = self.global_setup()
        self.assertEqual(self.http('/claude-mod/setup',{'code':pair['pair_code']})[0],403)
        status, enrollment, body = self.register_global(grant)
        self.assertEqual(status,200,enrollment)
        for token in (server.KEY,grant['grant']):
            self.assertEqual(self.http('/claude-mod/poll',dict(generation=self.generation,native_id=self.sid,
                project=self.project,accept=True,client_id=body['client_id']),token=token)[0],403)
        self.assertEqual(self.http('/claude-mod/register',body,token=self.token)[0],403)
        self.assertEqual(self.http('/claude-mod/connect',dict(native_id=self.sid,project=self.project),token=self.token)[0],409)
        self.assertEqual(self.poll()[0],400,'Derived poll requires client membership')
        snapshot=json.dumps(self.store.snapshot())
        for secret in (pair['pair_code'],grant['grant'],self.token):
            self.assertNotIn(secret,snapshot)
        self.assertEqual(self.http('/claude-mod-setup-status',{},owner=True)[1],
            {'version':1,'authorized':True,'connected_chats':1,'peer_receive':False})
        self.assertEqual(self.store.owner_capabilities(self.aid,self.agents)['claude_setup'],
            {'authorized':True,'state':'connected','peer_receive':False})
        self.assertEqual(self.http('/agent-message',dict(agent=self.aid,question='Forbidden',request_id=uid()),token=grant['grant'])[0],403)
        for path, data in (('/claude-mod/setup',{'code':pair['pair_code']}),('/claude-mod/register',body)):
            for headers in ({'Origin':'http://127.0.0.1:'+str(server.PORT)}, {'Host':'localhost:'+str(server.PORT)}):
                self.assertEqual(self.http(path,data,token=grant['grant'] if path.endswith('register') else None,**headers)[0],403)
        stored=json.dumps(list(self.store.db.execute('SELECT * FROM claude_mod_grants'))+
                          list(self.store.db.execute('SELECT * FROM claude_mod_enrollments')))
        self.assertNotIn(grant['grant'],stored)
        self.assertNotIn(self.token,stored)

    def test_global_registration_sequence_retry_host_handover_and_receipts(self):
        _,grant=self.global_setup()
        status,first,body=self.register_global(grant)
        self.assertEqual(status,200,first)
        payload,_=self.request();claim=self.global_poll(body['client_id'])[1]['claim']
        second,_=self.request('A distinct instruction after an ambiguous claim')
        with ThreadPoolExecutor(4) as pool:
            retries=list(pool.map(lambda _:self.http('/claude-mod/register',body,token=grant['grant']),range(8)))
        self.assertTrue(all(status==200 and value==first for status,value in retries))
        self.assertEqual(self.row(payload['request_id'])['state'],'queued')
        before=self.store.mods.authenticate(self.token)['last_seen']
        self.http('/claude-mod/register',body,token=grant['grant'])
        self.assertEqual(self.store.mods.authenticate(self.token)['last_seen'],before,'Lost-response retries do not extend readiness')
        self.assertEqual(self.register_global(grant)[1]['error_code'],'host_conflict')
        status,new,seqbody=self.register_global(grant,body['client_id'],1)
        self.assertEqual(status,200,new)
        self.assertEqual(new['enrollment_id'],first['enrollment_id'])
        self.assertEqual(new['token'],first['token'])
        self.assertNotEqual(new['generation'],first['generation'])
        self.assertEqual(self.row(payload['request_id'])['state'],'unknown')
        self.assertEqual(self.http('/claude-mod/register',body,token=grant['grant'])[1]['error_code'],'stale_connection')
        self.assertEqual(self.http('/claude-mod/register',seqbody,token=grant['grant'])[1],new)
        self.store.db.execute('UPDATE claude_mod_enrollments SET last_seen=0');self.store.db.commit()
        status,handoff,other=self.register_global(grant,seq=4)
        self.assertEqual(status,200,handoff)
        self.assertEqual(handoff['enrollment_id'],first['enrollment_id'])
        self.assertEqual(self.global_poll(body['client_id'])[0],409)
        nextclaim=self.global_poll(other['client_id'])[1]['claim']
        self.assertEqual(nextclaim['request_id'],second['request_id'])
        self.assertNotEqual(nextclaim['request_id'],claim['request_id'])
        late=dict(generation=self.generation,native_id=self.sid,client_id=other['client_id'],
            request_id=claim['request_id'],attempt_id=claim['attempt_id'],kind='answered',turn_id=uid(),
            answer='WATCH_REPLY '+claim['request_id']+'\nLate exact completion')
        self.assertEqual(self.http('/claude-mod/event',late,token=self.token)[1]['state'],'answered')

    def test_global_eligibility_drift_stops_claims_preserves_event_recovery(self):
        _,grant=self.global_setup()
        for flags in ({'runtime':'Codex'},{'sub':True},{'parent':'c:'+uid()},{'observed':True},{'cwd':self.wrong_project}):
            server.AGENTS[self.aid]=dict(self.agents[self.aid],**flags)
            status,value,_=self.register_global(grant)
            self.assertEqual((status,value['error_code']),(409,'identity_rejected'))
        server.AGENTS.pop(self.aid)
        self.assertEqual(self.register_global(grant)[1]['error_code'],'not_observed')
        server.AGENTS.update(self.agents)
        _,_,body=self.register_global(grant)
        first,_=self.request('A completion remains recoverable after eligibility changes')
        claim=self.global_poll(body['client_id'])[1]['claim']
        payload,_=self.request()
        server.AGENTS[self.aid]['parent']='c:'+uid()
        self.assertIsNone(self.global_poll(body['client_id'])[1]['claim'])
        self.assertFalse(self.store.owner_capabilities(self.aid,dict(server.AGENTS))['actions']['queue']['available'])
        self.assertEqual(self.row(payload['request_id'])['state'],'sending')
        completed=dict(generation=self.generation,native_id=self.sid,client_id=body['client_id'],kind='answered',
            request_id=first['request_id'],attempt_id=claim['attempt_id'],turn_id=uid(),
            answer='WATCH_REPLY '+first['request_id']+'\nExact completion after eligibility drift')
        self.assertEqual(self.http('/claude-mod/event',completed,token=self.token)[1]['state'],'answered')
        self.assertIsNone(self.global_poll(body['client_id'])[1]['claim'])

    def test_global_revoke_replacement_manual_compatibility_and_no_redirect(self):
        self.enroll();manual_token=self.token
        _,grant=self.global_setup()
        self.assertEqual(self.register_global(grant)[1]['error_code'],'manual_conflict')
        self.assertEqual(self.http('/claude-mod-revoke',{},owner=True)[0],200)
        self.assertEqual(self.http('/claude-mod/connect',dict(native_id=self.sid,project=self.project),token=manual_token)[0],200)
        self.store.db.execute('UPDATE claude_mod_enrollments SET active=0,generation=NULL');self.store.db.commit()
        _,grant=self.global_setup();_,enrollment,body=self.register_global(grant)
        payload,_=self.request();claim=self.global_poll(body['client_id'])[1]['claim']
        queued,_=self.request('Unclaimed on revoke')
        _,newgrant=self.global_setup()
        self.assertEqual(self.register_global(grant)[0],403)
        self.assertEqual(self.global_poll(body['client_id'])[0],403)
        self.assertEqual(self.row(payload['request_id'])['state'],'unknown')
        self.assertEqual(self.row(queued['request_id'])['state'],'failed')
        self.assertEqual(self.register_global(newgrant)[0],200)
        self.assertIsNone(self.global_poll(self.store.mods.authenticate(self.token)['client_id'])[1]['claim'])
        self.assertNotEqual(self.store.mods.authenticate(self.token)['id'],enrollment['enrollment_id'])

    def test_global_setup_expiry_mint_without_revocation_and_lost_response_recovery(self):
        _,grant=self.global_setup();self.register_global(grant)
        _,pending=self.http('/claude-mod-setup',{},owner=True)
        self.assertEqual(self.http('/claude-mod-setup-status',{},owner=True)[1]['connected_chats'],1)
        self.store.db.execute('UPDATE claude_mod_setup_codes SET expires=0');self.store.db.commit()
        self.assertEqual(self.http('/claude-mod/setup',{'code':pending['pair_code']})[0],403)
        _,pending=self.http('/claude-mod-setup',{},owner=True)
        _,lost=self.http('/claude-mod/setup',{'code':pending['pair_code']})
        self.assertEqual(self.http('/claude-mod/setup',{'code':pending['pair_code']})[0],403)
        _,replacement=self.global_setup()
        self.assertEqual(self.register_global(lost)[0],403)
        self.assertEqual(self.register_global(replacement)[0],200)

    # --- Owner decisions: Motet orders connect and disconnect decisions for every plugin copy and window ---

    def decide(self, opted_out, token=None):
        return self.http('/claude-mod/decision', dict(native_id=self.sid, opted_out=opted_out), token=token or self.token)

    def ready(self):
        return self.store.owner_capabilities(self.aid, self.agents)['actions']['queue']['available']

    def test_decision_tickets_increase_and_the_newest_decision_wins(self):
        self.enroll()   # pairing is itself the owner's reconnect: ticket 1
        status, first = self.decide(False)
        self.assertEqual(status, 200, first)
        self.assertEqual((first['decision_seq'], first['opted_out'], first['decision_protocol']), (2, False, 1))
        status, out = self.decide(True)
        self.assertEqual((status, out['decision_seq'], out['opted_out']), (200, 3, True))
        self.assertFalse(self.ready())
        status, back = self.decide(False)
        self.assertEqual((status, back['decision_seq'], back['opted_out']), (200, 4, False))
        # The newest decision (4) is a reconnect, so even a connect carrying the older ticket 2 is the owner's wish.
        status, older = self.http('/claude-mod/connect', dict(native_id=self.sid, project=self.project, decision_seq=2), token=self.token)
        self.assertEqual(status, 200, older)
        # After a newer opt-out (5), the connect with ticket 4 is refused; one with a newer reconnect ticket is not.
        self.assertEqual(self.decide(True)[1]['decision_seq'], 5)
        status, refused = self.http('/claude-mod/connect', dict(native_id=self.sid, project=self.project, decision_seq=4), token=self.token)
        self.assertEqual((status, refused['error_code']), (409, 'decision_superseded'))
        self.assertEqual(self.decide(False)[1]['decision_seq'], 6)
        status, value = self.http('/claude-mod/connect', dict(native_id=self.sid, project=self.project, decision_seq=6), token=self.token)
        self.assertEqual(status, 200, value)
        self.assertEqual(value['decision_protocol'], 1)

    def test_a_stale_connect_is_refused_before_any_lease_and_admits_no_owner_work(self):
        self.enroll()
        status, ticket = self.decide(False)
        payload, _ = self.request()
        status, out = self.decide(True)
        self.assertEqual(status, 200, out)
        # The opt-out ended the lease at once, and the unclaimed message failed without being submitted.
        self.assertFalse(self.ready())
        row = self.row(payload['request_id'])
        self.assertEqual(row['state'], 'failed')
        self.assertIn('Nothing was submitted', row['error'])
        for seq in (ticket['decision_seq'], None):
            body = dict(native_id=self.sid, project=self.project, **({} if seq is None else {'decision_seq': seq}))
            status, refused = self.http('/claude-mod/connect', body, token=self.token)
            self.assertEqual((status, refused['error_code']), (409, 'decision_superseded'))
            entry = self.store.mods.authenticate(self.token)
            self.assertIsNone(entry['generation']); self.assertEqual(entry['last_seen'], 0)
            self.assertFalse(self.ready())
        self.assertEqual(self.http('/agent-message', dict(agent=self.aid, question='Fictional', request_id=uid()), owner=True)[0] != 200, True)
        # A ticket that was never issued is not accepted either.
        status, bad = self.http('/claude-mod/connect', dict(native_id=self.sid, project=self.project, decision_seq=99), token=self.token)
        self.assertEqual(status, 400)

    def test_automatic_registration_is_refused_while_the_chat_is_opted_out(self):
        _, grant = self.global_setup()
        status, registration, body = self.register_global(grant)
        self.assertEqual(status, 200, registration)
        self.assertEqual(registration['decision_protocol'], 1)
        self.assertEqual(self.decide(True, token=grant['grant'])[0], 200)
        self.assertFalse(self.ready())
        self.assertEqual(self.global_poll(body['client_id'])[0], 409)
        status, refused, _ = self.register_global(grant, client=body['client_id'], seq=1)
        self.assertEqual((status, refused['error_code']), (409, 'decision_superseded'))
        self.assertEqual(self.decide(False, token=grant['grant'])[0], 200)
        status, again, _ = self.register_global(grant, client=body['client_id'], seq=2)
        self.assertEqual(status, 200, again)
        self.assertEqual(self.global_poll(body['client_id'])[0], 200)

    def test_a_connection_older_than_the_opt_out_cannot_poll(self):
        self.enroll()
        self.assertEqual(self.decide(True)[0], 200)
        # Even if a lease were left behind, its polls are refused by the newer opt-out.
        self.store.db.execute('UPDATE claude_mod_enrollments SET generation=?,last_seen=? WHERE agent=?', (self.generation, time.time(), self.aid))
        self.store.db.commit()
        status, refused = self.poll()
        self.assertEqual((status, refused['error_code']), (409, 'decision_superseded'))

    def test_decision_access_needs_this_chats_credential(self):
        self.enroll()
        self.assertEqual(self.decide(True, token='0'*64)[1]['error_code'], 'access_denied')
        other = uid()
        status, value = self.http('/claude-mod/decision', dict(native_id=other, opted_out=True), token=self.token)
        self.assertEqual((status, value['error_code']), (403, 'access_denied'))
        self.assertEqual(self.http('/claude-mod/decision', dict(native_id=self.sid), token=self.token)[0], 400)
        self.assertEqual(self.http('/claude-mod/decision', dict(native_id=self.sid, opted_out='yes'), token=self.token)[0], 400)

    def test_concurrent_decisions_get_distinct_ordered_tickets(self):
        _, grant = self.global_setup()
        choices = [i % 2 == 0 for i in range(24)]
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda out: self.decide(out, token=grant['grant']), choices))
        self.assertTrue(all(status == 200 for status, _ in results))
        seqs = sorted(value['decision_seq'] for _, value in results)
        self.assertEqual(seqs, list(range(1, 25)))
        newest = max((value for _, value in results), key=lambda value: value['decision_seq'])
        row = self.store.db.execute('SELECT latest_seq,opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone()
        self.assertEqual(row, (24, int(newest['opted_out'])))

    def reserve(self, token=None):
        status, value = self.http('/claude-mod/decision', dict(native_id=self.sid, reserve=True), token=token or self.token)
        self.assertEqual(status, 200, value)
        self.assertTrue(value['reserved'])
        return value['decision_seq']

    def commit(self, seq, opted_out, token=None):
        return self.http('/claude-mod/decision', dict(native_id=self.sid, opted_out=opted_out, decision_seq=seq), token=token or self.token)

    def test_a_command_that_reserved_first_cannot_overrule_a_later_decision_committed_before_it(self):
        _, grant = self.global_setup(); token = grant['grant']
        status, registration, body = self.register_global(grant)
        self.assertEqual(status, 200, registration)
        early = self.reserve(token)                 # an old copy's setup or connect reserves, then waits
        self.assertTrue(self.ready())               # reserving changes nothing
        later = self.reserve(token)                 # the owner's later disconnect, in the live copy
        self.assertEqual(self.commit(later, True, token)[0], 200)
        status, refused = self.commit(early, False, token)
        self.assertEqual((status, refused['error_code']), (409, 'decision_superseded'))
        self.assertEqual(self.store.db.execute('SELECT opted_out,latest_seq FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone(), (1, later))
        status, again, _ = self.register_global(grant, client=body['client_id'], seq=1)
        self.assertEqual((status, again['error_code']), (409, 'decision_superseded'))
        # A ticket never reserved, or a commit without one that comes later, behaves as before.
        self.assertEqual(self.commit(later + 5, False, token)[0], 400)
        status, back = self.decide(False, token=token)
        self.assertEqual((status, back['opted_out']), (200, False))
        self.assertEqual(self.register_global(grant, client=body['client_id'], seq=2)[0], 200)

    def test_a_pairing_code_made_before_an_opt_out_cannot_lift_it(self):
        _, enrollment = self.enroll()
        status, pair = self.http('/claude-mod-pair', {'agent': self.aid}, owner=True)
        self.assertEqual(status, 200, pair)
        self.assertEqual(self.decide(True)[0], 200)   # the owner disconnects after making the code
        status, refused = self.http('/claude-mod/enroll', {'code': pair['pair_code'], 'native_id': self.sid, 'project': self.project})
        self.assertEqual((status, refused['error_code']), (409, 'decision_superseded'))
        # Nothing changed: the earlier pairing is still the chat's, and the chat is still opted out.
        self.assertEqual(self.store.mods.authenticate(self.token)['id'], enrollment['enrollment_id'])
        self.assertEqual(self.store.db.execute('SELECT opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone()[0], 1)
        # A code the owner makes after the opt-out is a newer reconnect.
        status, fresh = self.http('/claude-mod-pair', {'agent': self.aid}, owner=True)
        status, paired = self.http('/claude-mod/enroll', {'code': fresh['pair_code'], 'native_id': self.sid, 'project': self.project})
        self.assertEqual(status, 200, paired)
        self.assertEqual(self.store.db.execute('SELECT opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone()[0], 0)

    def test_tickets_come_from_one_counter_and_a_reservation_needs_no_chat(self):
        _, grant = self.global_setup(); token = grant['grant']
        status, value = self.http('/claude-mod/decision', dict(reserve=True), token=token)
        self.assertEqual((status, value['reserved']), (200, True))
        first = value['decision_seq']
        other = uid()
        status, theirs = self.http('/claude-mod/decision', dict(native_id=other, reserve=True), token=token)
        self.assertEqual(theirs['decision_seq'], first + 1)     # another chat's reservation takes the next number
        # A ticket reserved before the command knew its chat commits for the chat it then names.
        self.assertEqual(self.commit(first, True, token)[0], 200)
        self.assertEqual(self.store.db.execute('SELECT latest_seq,opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone(), (first, 1))
        # Decisions are still compared per chat: the other chat's newer number does not affect this one's.
        status, _ = self.http('/claude-mod/decision', dict(native_id=other, opted_out=False, decision_seq=first + 1), token=token)
        self.assertEqual(status, 200)
        self.assertEqual(self.store.db.execute('SELECT opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone()[0], 1)
        # A manual pairing's own token may reserve without naming a chat; an unknown credential may not.
        self.enroll()
        status, manual = self.http('/claude-mod/decision', dict(reserve=True), token=self.token)
        self.assertEqual((status, manual['decision_seq']), (200, self._issued_now()))
        self.assertEqual(self.http('/claude-mod/decision', dict(reserve=True), token='0'*64)[1]['error_code'], 'access_denied')

    def _issued_now(self):
        return self.store.db.execute('SELECT issued FROM claude_mod_decision_counter').fetchone()[0]

    def test_the_global_counter_starts_above_every_per_chat_ticket(self):
        self.enroll()
        status, pair = self.http('/claude-mod-pair', {'agent': self.aid}, owner=True)
        self.store.close()
        db = sqlite3.connect(self.base/'state'/'officer-messages.sqlite3')
        db.execute('DROP TABLE claude_mod_decision_counter')
        db.execute("INSERT OR REPLACE INTO claude_mod_decisions (agent,latest_seq,opted_out,opted_out_seq,issued_seq) VALUES ('c:x',7,1,7,40)")
        db.execute("INSERT OR REPLACE INTO claude_mod_decisions (agent,latest_seq,opted_out,opted_out_seq,issued_seq) VALUES ('c:y',55,0,0,9)")
        db.execute('UPDATE claude_mod_pairs SET decision_seq=61')
        db.commit(); db.close()
        self.store = messaging.MessagingStore(str(self.base/'state'), str(self.base/'sessions'))
        self.store.codex_available = False; server.MESSAGING = self.store
        self.assertEqual(self._issued_now(), 61)
        self.assertEqual(self.reserve(), 62)

    def test_decision_migration_adds_the_ledger_and_keeps_existing_connections(self):
        _, enrollment = self.enroll(); payload, _ = self.request()
        old_token = self.token
        self.store.close()
        db = sqlite3.connect(self.base/'state'/'officer-messages.sqlite3')
        columns = [r[1] for r in db.execute('PRAGMA table_info(claude_mod_enrollments)') if r[1] != 'decision_seq']
        legacy = list(db.execute('SELECT ' + ','.join(columns) + ' FROM claude_mod_enrollments'))
        create = db.execute("SELECT sql FROM sqlite_master WHERE name='claude_mod_enrollments'").fetchone()[0]
        db.execute('DROP TABLE claude_mod_enrollments')
        db.execute(create.replace(', decision_seq INTEGER NOT NULL DEFAULT 0', ''))
        db.executemany('INSERT INTO claude_mod_enrollments (' + ','.join(columns) + ') VALUES (' + ','.join('?' * len(columns)) + ')', legacy)
        db.execute('DROP TABLE claude_mod_decisions')
        db.execute('DROP TABLE claude_mod_decision_counter')
        pairs = [r[1] for r in db.execute('PRAGMA table_info(claude_mod_pairs)') if r[1] != 'decision_seq']
        db.execute('DROP TABLE claude_mod_pairs')
        db.execute('CREATE TABLE claude_mod_pairs (code_hash TEXT PRIMARY KEY, agent TEXT NOT NULL, project TEXT NOT NULL, expires REAL NOT NULL)')
        self.assertEqual(pairs, ['code_hash', 'agent', 'project', 'expires'])
        db.commit(); db.close()
        self.store = messaging.MessagingStore(str(self.base/'state'), str(self.base/'sessions'))
        self.store.codex_available = False; server.MESSAGING = self.store
        db_columns = {r[1] for r in self.store.db.execute('PRAGMA table_info(claude_mod_enrollments)')}
        self.assertIn('decision_seq', db_columns)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM claude_mod_decisions').fetchone()[0], 0)
        entry = self.store.mods.authenticate(old_token)
        self.assertEqual((entry['id'], entry['decision_seq']), (enrollment['enrollment_id'], 0))
        # Never opted out: the existing pairing reconnects and receives, as before.
        self.reconnect()
        self.assertEqual(self.poll()[1]['claim']['request_id'], payload['request_id'])
        self.assertEqual(self.decide(True)[1]['decision_seq'], 1)
        self.assertEqual(self.poll()[0], 409)
        self.assertIn('decision_seq', {r[1] for r in self.store.db.execute('PRAGMA table_info(claude_mod_pairs)')})

    def test_a_decision_ledger_from_before_two_phase_tickets_upgrades_and_the_next_ticket_follows_it(self):
        self.enroll(); self.assertEqual(self.decide(True)[0], 200)
        self.store.close()
        # The database as it stood before two-phase tickets: a ledger without issued_seq, no shared counter, no
        # repeatable reservations, and pairing codes without tickets.
        db = sqlite3.connect(self.base/'state'/'officer-messages.sqlite3')
        rows = list(db.execute('SELECT agent,latest_seq,opted_out,opted_out_seq FROM claude_mod_decisions'))
        for table in ('claude_mod_decisions', 'claude_mod_decision_counter', 'claude_mod_reservations'):
            db.execute('DROP TABLE ' + table)
        db.execute('CREATE TABLE claude_mod_decisions (agent TEXT PRIMARY KEY, latest_seq INTEGER NOT NULL, opted_out INTEGER NOT NULL, opted_out_seq INTEGER NOT NULL)')
        db.executemany('INSERT INTO claude_mod_decisions VALUES (?,?,?,?)', rows)
        db.execute('UPDATE claude_mod_pairs SET decision_seq=0')
        db.commit(); db.close()
        self.store = messaging.MessagingStore(str(self.base/'state'), str(self.base/'sessions'))
        self.store.codex_available = False; server.MESSAGING = self.store
        self.assertEqual(self.store.db.execute('SELECT opted_out,issued_seq FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone(), (1, 0))
        # The next reserved ticket follows the last committed one.
        self.assertEqual(self.reserve(), rows[0][1] + 1)

    def test_a_reservation_is_repeatable_for_one_command(self):
        _, grant = self.global_setup(); token = grant['grant']
        command = uid() + ':7'
        ask = lambda body: self.http('/claude-mod/decision', body, token=token)
        status, first = ask(dict(reserve=True, command_id=command))
        self.assertEqual(status, 200, first)
        # A lost answer and a retry: the same command gets the same ticket, never a newer one.
        status, again = ask(dict(reserve=True, command_id=command, native_id=self.sid))
        self.assertEqual((status, again['decision_seq']), (200, first['decision_seq']))
        status, other = ask(dict(reserve=True, command_id=uid() + ':7'))
        self.assertEqual(other['decision_seq'], first['decision_seq'] + 1)
        # Recover asks only for the ticket the command already holds.
        status, recovered = ask(dict(reserve=True, command_id=command, recover=True))
        self.assertEqual((status, recovered['decision_seq']), (200, first['decision_seq']))
        status, missing = ask(dict(reserve=True, command_id=uid() + ':1', recover=True))
        self.assertEqual((status, missing['error_code']), (409, 'not_reserved'))
        self.assertEqual(self._issued_now(), other['decision_seq'])          # recovery issued nothing
        for bad in ('not-a-command', uid(), uid() + ':x'):
            self.assertEqual(ask(dict(reserve=True, command_id=bad))[0], 400)
        self.assertEqual(ask(dict(reserve=True, recover=True))[0], 400)
        # Reservations are kept for a day, then forgotten.
        self.store.db.execute('UPDATE claude_mod_reservations SET created=0 WHERE command_id=?', (command,)); self.store.db.commit()
        self.assertEqual(ask(dict(reserve=True, command_id=uid() + ':2'))[0], 200)
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM claude_mod_reservations WHERE command_id=?', (command,)).fetchone())

    def test_reservations_are_capped_and_the_oldest_go_first(self):
        _, grant = self.global_setup(); token = grant['grant']
        with patch.object(mod, 'RESERVATION_LIMIT', 5):
            commands = [uid() + ':%d' % n for n in range(8)]
            seqs = []
            for command in commands:
                status, value = self.http('/claude-mod/decision', dict(reserve=True, command_id=command), token=token)
                self.assertEqual(status, 200, value); seqs.append(value['decision_seq'])
            kept = [r[0] for r in self.store.db.execute('SELECT command_id FROM claude_mod_reservations ORDER BY seq')]
            self.assertEqual(kept, commands[-5:])
            # The newest still answer with their own ticket; the forgotten ones can only be recovered no more.
            status, again = self.http('/claude-mod/decision', dict(reserve=True, command_id=commands[-1]), token=token)
            self.assertEqual(again['decision_seq'], seqs[-1])
            status, gone = self.http('/claude-mod/decision', dict(reserve=True, command_id=commands[0], recover=True), token=token)
            self.assertEqual((status, gone['error_code']), (409, 'not_reserved'))

    def test_a_lost_reservation_answer_cannot_win_a_later_place_once_its_record_is_gone(self):
        # The plugin retries an unclear reservation as recover-only. Across the real cap and the day's expiry, an old
        # command whose record is gone gets no new, later place, so it cannot overtake a newer committed opt-out.
        _, grant = self.global_setup(); token = grant['grant']
        status, registration, body = self.register_global(grant)
        self.assertEqual(status, 200, registration)
        ask = lambda payload: self.http('/claude-mod/decision', payload, token=token)
        for round, gone in enumerate(('evicted', 'expired')):
            old = uid() + ':1'
            status, first = ask(dict(reserve=True, command_id=old))   # an old reconnect; its answer is lost
            self.assertEqual(status, 200, first)
            if gone == 'evicted':
                for n in range(mod.RESERVATION_LIMIT):
                    self.store.mods.reserve(uid() + ':%d' % n)
            else:
                self.store.db.execute('UPDATE claude_mod_reservations SET created=0 WHERE command_id=?', (old,))
            self.store.db.commit()
            status, later = ask(dict(reserve=True, command_id=uid() + ':2', native_id=self.sid))   # a newer disconnect
            self.assertEqual(self.commit(later['decision_seq'], True, token)[0], 200)
            self.assertIsNone(self.store.db.execute('SELECT 1 FROM claude_mod_reservations WHERE command_id=?', (old,)).fetchone(), gone)
            issued = self._issued_now()
            status, refused = ask(dict(reserve=True, command_id=old, native_id=self.sid, recover=True))
            self.assertEqual((status, refused['error_code']), (409, 'not_reserved'), gone)
            self.assertEqual(self._issued_now(), issued, gone)             # no later place was made for it
            self.assertLessEqual(self.store.db.execute('SELECT COUNT(*) FROM claude_mod_reservations').fetchone()[0], mod.RESERVATION_LIMIT)
            status, again, _ = self.register_global(grant, client=body['client_id'], seq=2 * round + 1)
            self.assertEqual((status, again['error_code']), (409, 'decision_superseded'), gone)
            self.assertFalse(self.ready())
            self.assertEqual(self.decide(False, token=token)[0], 200)       # the owner reconnects for the next round
            self.assertEqual(self.register_global(grant, client=body['client_id'], seq=2 * round + 2)[0], 200)

    def test_a_ticket_this_motet_never_issued_is_refused_with_its_own_code(self):
        # After Motet's data is reset, a plugin may still hold a ticket from before. Motet refuses it with a code of its
        # own on every route that takes a ticket, so the plugin can stop offering it; a malformed one stays a plain
        # invalid request. Both stay 400, which an older plugin already treats as a refusal.
        _, grant = self.global_setup(); token = grant['grant']
        status, registration, _ = self.register_global(grant)
        self.assertEqual(status, 200, registration)
        old = self.reserve(token)
        self.assertEqual(self.commit(old, True, token)[0], 200)
        self.store.db.execute('DELETE FROM claude_mod_decisions')
        self.store.db.execute('DELETE FROM claude_mod_reservations')
        self.store.db.execute('UPDATE claude_mod_decision_counter SET issued=0')
        self.store.db.commit()
        status, refused = self.commit(old, True, token)
        self.assertEqual((status, refused['error_code']), (400, 'unknown_ticket'), refused)
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone())
        status, pair = self.http('/claude-mod-pair', {'agent': self.aid}, owner=True)
        status, paired = self.http('/claude-mod/enroll', {'code': pair['pair_code'], 'native_id': self.sid,
                                                          'project': self.project, 'decision_seq': old + 5})
        self.assertEqual((status, paired['error_code']), (400, 'unknown_ticket'), paired)
        for bad in (0, -1, '1', True, 1.0):
            status, value = self.commit(bad, True, token)
            self.assertEqual((status, value['error_code']), (400, 'invalid_request'), bad)
        # The same command placed afresh after the reset gets a ticket this Motet accepts.
        status, fresh = self.http('/claude-mod/decision', dict(reserve=True, native_id=self.sid, command_id=uid() + ':1'), token=token)
        self.assertEqual(status, 200, fresh)
        status, committed = self.commit(fresh['decision_seq'], True, token)
        self.assertEqual((status, committed['opted_out']), (200, True), committed)

    def test_a_chat_s_latest_decision_can_be_read(self):
        _, grant = self.global_setup(); token = grant['grant']
        status, value = self.http('/claude-mod/decision', dict(native_id=self.sid, query=True), token=token)
        self.assertEqual((status, value['decision_seq'], value['opted_out'], value['query']), (200, 0, False, True))
        self.assertEqual(self.decide(True, token=token)[0], 200)
        status, value = self.http('/claude-mod/decision', dict(native_id=self.sid, query=True), token=token)
        self.assertEqual((value['opted_out'], value['decision_seq']), (True, self._issued_now()))
        self.assertEqual(self.http('/claude-mod/decision', dict(native_id=self.sid, query=True), token='0'*64)[1]['error_code'], 'access_denied')

    def test_a_refused_pairing_code_leaves_the_chat_s_decision_as_it_was(self):
        _, grant = self.global_setup(); token = grant['grant']
        self.assertEqual(self.decide(True, token=token)[0], 200)
        before = self.store.db.execute('SELECT latest_seq,opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone()
        ticket = self.reserve(token)
        status, refused = self.http('/claude-mod/enroll', {'code': 'fictional_wrong_code_123456', 'native_id': self.sid,
                                                           'project': self.project, 'decision_seq': ticket})
        self.assertEqual(status, 403, refused)
        self.assertEqual(self.store.db.execute('SELECT latest_seq,opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone(), before)
        # A code Motet accepts commits the reconnect under the command's ticket.
        status, pair = self.http('/claude-mod-pair', {'agent': self.aid}, owner=True)
        status, paired = self.http('/claude-mod/enroll', {'code': pair['pair_code'], 'native_id': self.sid,
                                                          'project': self.project, 'decision_seq': ticket})
        self.assertEqual(status, 200, paired)
        latest, opted_out = self.store.db.execute('SELECT latest_seq,opted_out FROM claude_mod_decisions WHERE agent=?', (self.aid,)).fetchone()
        self.assertEqual(opted_out, 0)
        self.assertGreaterEqual(latest, ticket)

    def test_additive_legacy_database_migration_preserves_manual_token_and_requests(self):
        _,enrollment=self.enroll();payload,_=self.request()
        old_token=self.token
        self.store.close()
        db=sqlite3.connect(self.base/'state'/'officer-messages.sqlite3')
        legacy=list(db.execute('SELECT id,token_hash,agent,project,generation,last_seen,active FROM claude_mod_enrollments'))
        db.execute('DROP TABLE claude_mod_enrollments')
        db.execute('''CREATE TABLE claude_mod_enrollments (id TEXT PRIMARY KEY,token_hash TEXT NOT NULL UNIQUE,
            agent TEXT NOT NULL,project TEXT NOT NULL,generation TEXT,last_seen REAL NOT NULL,active INTEGER NOT NULL)''')
        db.executemany('INSERT INTO claude_mod_enrollments VALUES (?,?,?,?,?,?,?)',legacy)
        db.commit();db.close()
        self.store=messaging.MessagingStore(str(self.base/'state'),str(self.base/'sessions'))
        self.store.codex_available=False;server.MESSAGING=self.store
        entry=self.store.mods.authenticate(old_token)
        self.assertIsNone(entry['grant_id'])
        self.assertEqual(entry['id'],enrollment['enrollment_id'])
        self.reconnect()
        self.assertEqual(self.poll()[1]['claim']['request_id'],payload['request_id'])

    def test_global_two_chats_same_project_restart_and_stable_registration(self):
        _,grant=self.global_setup();_,first,body=self.register_global(grant)
        firstpayload,_=self.request();self.global_poll(body['client_id'])
        waiting,_=self.request('Survive restart unclaimed')
        other=uid();server.AGENTS['c:'+other]=dict(self.agents[self.aid])
        status,second=self.http('/claude-mod/register',dict(body,native_id=other,client_id=uid()),token=grant['grant'])
        self.assertEqual(status,200,second)
        self.assertNotEqual(second['token'],first['token'])
        self.assertNotEqual(second['enrollment_id'],first['enrollment_id'])
        self.store.close();self.store=messaging.MessagingStore(str(self.base/'state'),str(self.base/'sessions'))
        self.store.codex_available=False;server.MESSAGING=self.store
        status,restarted=self.http('/claude-mod/register',body,token=grant['grant'])
        self.assertEqual(status,200,restarted)
        self.assertEqual(restarted['enrollment_id'],first['enrollment_id'])
        self.assertNotEqual(restarted['generation'],first['generation'])
        self.token,self.generation=restarted['token'],restarted['generation']
        self.assertEqual(self.row(firstpayload['request_id'])['state'],'unknown')
        self.assertEqual(self.global_poll(body['client_id'])[1]['claim']['request_id'],waiting['request_id'])

    def test_global_concurrent_membership_and_bounded_strict_identity(self):
        _,grant=self.global_setup()
        bodies=[dict(native_id=self.sid,project=self.project,client_id=uid(),connection_seq=0) for _ in range(8)]
        with ThreadPoolExecutor(4) as pool:
            results=list(pool.map(lambda body:self.http('/claude-mod/register',body,token=grant['grant']),bodies))
        self.assertEqual(sum(status==200 for status,_ in results),1)
        self.assertTrue(all(status==200 or status==409 and value['error_code']=='host_conflict' for status,value in results))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM claude_mod_enrollments WHERE active=1').fetchone()[0],1)
        for seq in (-1,True,1.5,9007199254740992):
            self.assertEqual(self.http('/claude-mod/register',dict(bodies[0],connection_seq=seq),token=grant['grant'])[0],400)
        other=uid();server.AGENTS['c:'+other]=dict(self.agents[self.aid])
        with patch.object(mod,'MAX_ENROLLMENTS',1):
            self.assertEqual(self.http('/claude-mod/register',dict(bodies[0],native_id=other),token=grant['grant'])[0],429)


    def test_registration_missing_project_remains_retryable_same_episode(self):
        _,grant=self.global_setup()
        server.AGENTS[self.aid].pop('cwd')
        status,value,body=self.register_global(grant)
        self.assertEqual((status,value['error_code']),(409,'not_observed'))
        server.AGENTS[self.aid]['cwd']=self.project
        status,value=self.http('/claude-mod/register',body,token=grant['grant'])
        self.assertEqual(status,200,value)
        self.assertEqual(value['client_id'],body['client_id'])

    def test_owner_invalid_target_keeps_existing_validation_and_conflict_order(self):
        status,value=self.http('/agent-message',dict(agent={},question='Fictional question',request_id=uid()),owner=True)
        self.assertEqual(status,400,value)
        self.enroll();payload,_=self.request()
        status,value=self.http('/agent-message',dict(payload,agent={}),owner=True)
        self.assertEqual(status,409,value)


if __name__=='__main__':unittest.main()
