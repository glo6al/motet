#!/usr/bin/env python3
"""Motet's stage route and presence lock (D1.2, cut A): dormant by default, proved when enabled.

Synthetic homes and loopback listeners only; every child process is started and ended through its handle.
"""
import ast
from contextlib import ExitStack
import email.parser
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT / 'src')]
import server
import motet_stage
from duplum import private_storage as storage
from duplum import service_owner
from duplum.peer_bridge import digest

PREFIX = motet_stage.PREFIX


def encode(value):
    return json.dumps(value, separators=(',', ':')).encode()


class Home:
    """A synthetic home with Motet's state folder and, unless told otherwise, an owner credential in it."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(os.path.realpath(self.temp.name))
        patcher = patch.multiple(server, HOME=str(self.home), KEY='', HOOK_KEY='', PORT=0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state = Path(server.key_directory())
        storage.make_private_folder(str(self.state / 'duplum'))
        self.credential = self.publish()

    def publish(self):
        path = self.state / 'duplum' / service_owner.CREDENTIAL
        if path.exists():
            path.unlink()
        with storage.open_folder(str(self.state / 'duplum'), private=True, writable=True, listing=True) as folder:
            return service_owner.owner_credential(folder, create=True)

    def holder(self):
        """A second, separate hold on the presence file: busy while anyone else holds the lock."""
        fd = storage.open_lock_file(str(self.state / motet_stage.PRESENCE))
        self.addCleanup(lambda: storage.close_lock(fd))
        return fd

    def held(self):
        probe = storage.open_lock_file(str(self.state / motet_stage.PRESENCE))
        try:
            return not storage.try_lock(probe)
        finally:
            storage.close_lock(probe)

    def serve(self, listener):
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()

        def stop():
            listener.shutdown()
            thread.join(5)
        self.addCleanup(stop)
        return listener.server_address[1]


def ask(port, credential, read, ids, *, edit=None, nonce=None):
    """One signed exchange, as the bridge makes it. ``edit(parts)`` changes one part after signing."""
    nonce = nonce or secrets.token_hex(32)
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request('POST', PREFIX + 'challenge',
                           encode({'credential_id': credential.ident, 'nonce': nonce}))
        reply = connection.getresponse()
        proof = json.loads(reply.read())
        if reply.status != 200:
            return reply.status, proof, None
        path, body, stamp = PREFIX + read, encode({'ids': ids}), str(int(time.time()))
        parts = dict(path=path, body=body, ident=credential.ident, stamp=stamp, nonce=nonce, boot=proof['boot'],
                     signature=motet_stage.signed(credential, 'request', port, path, stamp, nonce, proof['boot'],
                                                  digest(body)))
        if edit:
            edit(parts)
        headers = dict(zip(service_owner.HEADERS, (parts['ident'], parts['stamp'], parts['nonce'], parts['boot'],
                                                   parts['signature'])))
        connection.request('POST', parts['path'], parts['body'], headers)
        reply = connection.getresponse()
        raw = reply.read()
        expected = motet_stage.signed(credential, 'response', port, proof['boot'], nonce, reply.status, digest(raw))
        return reply.status, json.loads(raw), (proof, reply.getheader(service_owner.HEADERS[-1]) == expected)
    finally:
        connection.close()


class DormantStart(Home, unittest.TestCase):
    def test_a_default_start_is_today_s_start(self):
        listener, lock = server.prepare_server()
        try:
            self.assertIsNone(getattr(listener, 'stage', None))
            self.assertFalse((self.state / motet_stage.PRESENCE).exists())
            port = self.serve(listener)
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            for read in ('challenge', 'agents', 'readiness'):
                connection.request('POST', PREFIX + read, b'{}')
                reply = connection.getresponse()
                self.assertEqual((reply.status, reply.read()), (403, b'forbidden'))   # as today, unsigned
            connection.close()
        finally:
            listener.server_close()
            storage.close_lock(lock)

    def test_a_default_start_in_its_own_process_touches_and_imports_nothing_new(self):
        script = ('import json, os, sys; sys.path[:0] = [%r]; import server; server.PORT = 0; '
                  'listener, lock = server.prepare_server(); '
                  'print(json.dumps([sorted(os.listdir(server.key_directory())), "motet_stage" in sys.modules]))'
                  % str(ROOT / 'src'))
        env = dict(os.environ, HOME=str(self.home / 'child'), USERPROFILE=str(self.home / 'child'))
        (self.home / 'child').mkdir()
        done = subprocess.run([sys.executable, '-c', script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [['header', 'hook-key', 'key', 'motet.lock'], False])


class Route(Home, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.stage = {'c:one': dict(runtime='Claude', cwd='/fictional/project', name='Fictional Orchard',
                                    observed=False, sub=False, parent=None, soft=False, how='launched', via='desk'),
                      'x:two': dict(runtime='Codex', cwd='/fictional/other', model='fictional-model')}
        self.live = {'x:two': dict(capability='reachable', reason='', readiness_cause='ready', extra='dropped'),
                     '__claude_transport__': dict(capability='unavailable', reason='Fictional reason.')}
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(server, 'AGENTS', self.stage))
        stack.enter_context(patch.object(server, 'MESSAGING', SimpleNamespace(
            shared=SimpleNamespace(readiness_snapshot={'snapshot': self.live}))))
        self.listener, self.lock, self.presence = server.prepare_server(stage_route=True)
        self.addCleanup(motet_stage.close, self.listener, self.lock, self.presence)
        self.port = self.serve(self.listener)
        self.route = self.listener.stage

    def test_each_read_answers_only_the_named_rows_narrowed_and_absent_ids_stay_absent(self):
        status, answer, (proof, verified) = ask(self.port, self.credential, 'agents', ['c:one', 'x:two', 'c:gone'])
        self.assertEqual((status, verified), (200, True))
        self.assertEqual(answer['boot'], proof['boot'])
        self.assertEqual(answer['rows'], {
            'c:one': {key: self.stage['c:one'][key] for key in motet_stage.AGENT_FIELDS},
            'x:two': {'runtime': 'Codex', 'cwd': '/fictional/other'}})
        status, answer, (_, verified) = ask(self.port, self.credential, 'readiness', ['x:two', '__claude_transport__'])
        self.assertEqual((status, verified), (200, True))
        self.assertEqual(answer['rows'], {'x:two': dict(capability='reachable', reason='', readiness_cause='ready'),
                                          '__claude_transport__': self.live['__claude_transport__']})
        status, answer, _ = ask(self.port, self.credential, 'readiness', ['c:one'])
        self.assertEqual((status, answer['rows']), (200, {}))

    def test_the_server_proof_is_this_start_s_and_in_its_own_domain(self):
        nonce = secrets.token_hex(32)
        _, _, (proof, _) = ask(self.port, self.credential, 'agents', [], nonce=nonce)
        self.assertEqual(proof['boot'], self.route.boot)
        uuid.UUID(proof['boot'])
        self.assertEqual(set(proof), {'boot', 'protocol', 'proof'})
        parts = (self.port, nonce, proof['boot'], proof['protocol'])
        self.assertEqual(proof['proof'], motet_stage.signed(self.credential, 'server', *parts))
        self.assertNotEqual(proof['proof'], service_owner._signed(self.credential, 'server', *parts))
        for origin in (0, 1):           # a proof that includes an origin does not verify
            self.assertNotEqual(proof['proof'], motet_stage.signed(
                self.credential, 'server', self.port, nonce, proof['boot'], origin, proof['protocol']))

    def test_without_a_credential_nothing_is_signed_and_none_is_made(self):
        path = self.state / 'duplum' / service_owner.CREDENTIAL
        path.unlink()
        self.route.forget()
        status, answer, signed = ask(self.port, self.credential, 'agents', ['c:one'])
        self.assertEqual((status, answer, signed), (403, {'error': service_owner.AUTH}, None))
        self.assertFalse(path.exists())

    def test_each_request_field_wrong_in_turn_is_refused(self):
        owner_domain = lambda p: p.update(signature=service_owner._signed(
            self.credential, 'request', self.port, p['path'], p['stamp'], p['nonce'], p['boot'], digest(p['body'])))
        edits = {
            'ident': lambda p: p.update(ident=str(uuid.uuid4())),
            'stamp': lambda p: p.update(stamp=str(int(p['stamp']) - 31)),
            'nonce': lambda p: p.update(nonce=secrets.token_hex(32)),
            'boot': lambda p: p.update(boot=str(uuid.uuid4())),
            'signature': lambda p: p.update(signature=p['signature'][::-1]),
            'body': lambda p: p.update(body=encode({'ids': ['c:other']})),
            'route': lambda p: p.update(path=PREFIX + 'readiness'),
            'domain': owner_domain,
        }
        for name, edit in edits.items():
            with self.subTest(field=name):
                status, answer, _ = ask(self.port, self.credential, 'agents', ['c:one'], edit=edit)
                self.assertEqual((status, answer), (403, {'error': service_owner.AUTH}))
        wrong = service_owner.Credential(str(uuid.uuid4()), secrets.token_hex(32))
        self.assertEqual(ask(self.port, wrong, 'agents', ['c:one'])[0], 403)
        self.assertEqual(ask(self.port, self.credential, 'agents', ['c:one'])[0], 200)

    def test_a_nonce_is_used_once(self):
        nonce = secrets.token_hex(32)
        self.assertEqual(ask(self.port, self.credential, 'agents', ['c:one'], nonce=nonce)[0], 200)
        self.assertEqual(ask(self.port, self.credential, 'agents', ['c:one'], nonce=nonce)[0], 403)

    def test_a_peer_that_is_not_loopback_and_a_wrong_host_are_refused(self):
        body = encode({'credential_id': self.credential.ident, 'nonce': secrets.token_hex(32)})

        def handler(peer, host):
            headers = email.parser.BytesParser(_class=http.client.HTTPMessage).parsebytes(
                b'Host: %s\r\nContent-Length: %d\r\n\r\n' % (host.encode(), len(body)))
            sent = []
            return sent, SimpleNamespace(
                path=PREFIX + 'challenge', command='POST', headers=headers, client_address=(peer, 40000),
                server=SimpleNamespace(server_address=('127.0.0.1', self.port)), rfile=io.BytesIO(body),
                connection=SimpleNamespace(settimeout=lambda _: None), close_connection=False,
                send=lambda status, body, *args, **kwargs: sent.append((status, body)))
        for peer, host in (('192.0.2.7', '127.0.0.1:%d' % self.port), ('127.0.0.1', 'localhost:%d' % self.port)):
            with self.subTest(peer=peer, host=host):
                sent, fake = handler(peer, host)
                self.route.handle(fake)
                self.assertEqual(sent, [(403, encode({'error': service_owner.AUTH}))])
        sent, fake = handler('127.0.0.1', '127.0.0.1:%d' % self.port)      # the same challenge from loopback
        self.route.handle(fake)
        self.assertEqual(sent[0][0], 200)

    def test_a_re_pointed_or_missing_credential_needs_no_restart(self):
        self.assertEqual(ask(self.port, self.credential, 'agents', ['c:one'])[0], 200)
        replaced = self.publish()
        self.assertEqual(ask(self.port, replaced, 'agents', ['c:one'])[0], 403)   # the old one was held
        self.assertEqual(ask(self.port, replaced, 'agents', ['c:one'])[0], 200)
        (self.state / 'duplum' / service_owner.CREDENTIAL).unlink()
        self.assertEqual(ask(self.port, replaced, 'agents', ['c:one'])[0], 200)   # held until a proof fails
        self.assertEqual(ask(self.port, self.credential, 'agents', ['c:one'])[0], 403)
        self.assertEqual(ask(self.port, replaced, 'agents', ['c:one'])[0], 403)   # read again: gone

    def test_an_answer_over_the_cap_is_no_answer(self):
        self.stage['c:one']['cwd'] = 'x' * 64
        with patch.object(motet_stage, 'ANSWER_LIMIT', 64):
            with self.assertRaises(http.client.HTTPException):
                ask(self.port, self.credential, 'agents', ['c:one'])
        self.assertEqual(ask(self.port, self.credential, 'agents', ['c:one'])[0], 200)


class Presence(Home, unittest.TestCase):
    def fake_wait(self, release_at=None):
        clock, holder, events = [0.0], self.holder(), []
        self.assertTrue(storage.try_lock(holder))

        def sleep(seconds):
            events.append(('sleep', seconds))
            clock[0] += seconds
            if release_at is not None and clock[0] >= release_at:
                storage.unlock(holder)
        log = lambda text, **_: events.append(('log', clock[0], text))
        return clock, events, dict(clock=lambda: clock[0], sleep=sleep, log=log)

    def test_a_held_lock_is_retried_every_50_ms_said_at_10_s_and_taken_once_free(self):
        clock, events, fakes = self.fake_wait(release_at=30)
        fd = motet_stage.take_presence(str(self.state), **fakes)
        self.addCleanup(storage.close_lock, fd)
        self.assertEqual({event[1] for event in events if event[0] == 'sleep'}, {motet_stage.WAIT_STEP})
        [said] = [event for event in events if event[0] == 'log']
        self.assertTrue(10 <= said[1] < 10.05, said)
        self.assertEqual(said[2], motet_stage.WAITING)
        self.assertTrue(30 <= clock[0] < 30.05)
        self.assertTrue(self.held())

    def test_a_lock_still_held_at_60_s_gives_the_lock_failure(self):
        clock, events, fakes = self.fake_wait()
        with self.assertRaisesRegex(OSError, 'Another Motet is running; stop it before starting this build'):
            motet_stage.take_presence(str(self.state), **fakes)
        self.assertTrue(60 <= clock[0] < 60.05)
        self.assertEqual(len([event for event in events if event[0] == 'log']), 1)

    def test_an_error_opening_or_locking_gives_the_same_failure(self):
        for target in ('open_lock_file', 'try_lock'):
            with self.subTest(target=target), patch.object(storage, target, side_effect=OSError('fictional')):
                with self.assertRaisesRegex(OSError, motet_stage.LOCKED):
                    motet_stage.take_presence(str(self.state))
        self.assertFalse(self.held())

    def test_its_descriptor_is_not_inherited(self):
        fd = motet_stage.take_presence(str(self.state))
        self.assertFalse(os.get_inheritable(fd))
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(25)'], close_fds=False)
        try:
            storage.close_lock(fd)
            self.assertFalse(self.held(), 'a child started by Motet must not keep the presence lock')
        finally:
            child.kill()
            child.wait(10)

    def test_the_lock_is_held_before_the_bind_and_released_after_the_listener_and_motet_lock(self):
        seen, real = {}, server.Server

        def bind(*args):
            seen['at_bind'] = self.held()
            return real(*args)
        with patch.object(server, 'Server', bind):
            listener, lock, presence = server.prepare_server(stage_route=True)
        self.assertTrue(seen['at_bind'])
        closed = listener.server_close

        def server_close():
            seen['at_close'] = self.held()
            closed()
        listener.server_close = server_close
        motet_stage.close(listener, lock, presence)
        self.assertTrue(seen['at_close'])
        self.assertFalse(self.held())
        listener, lock = server.prepare_server()       # motet.lock was released too
        listener.server_close()
        storage.close_lock(lock)

    def test_a_held_lock_delays_the_bind_and_never_skips_it(self):
        holder = self.holder()
        self.assertTrue(storage.try_lock(holder))
        released, real = [], server.Server
        timer = threading.Timer(0.3, lambda: (released.append(time.monotonic()), storage.unlock(holder)))
        timer.start()
        self.addCleanup(timer.cancel)

        def bind(*args):
            self.assertTrue(released, 'Motet bound while another program held the presence lock')
            return real(*args)
        with patch.object(server, 'Server', bind):
            listener, lock, presence = server.prepare_server(stage_route=True)
        motet_stage.close(listener, lock, presence)
        with patch.object(motet_stage, 'WAIT_LIMIT', 0.2), patch.object(server, 'Server', side_effect=AssertionError):
            self.assertTrue(storage.try_lock(holder))
            with self.assertRaisesRegex(OSError, motet_stage.LOCKED):
                server.prepare_server(stage_route=True)
        listener, lock = server.prepare_server()       # the failed start let motet.lock go
        listener.server_close()
        storage.close_lock(lock)

    def test_a_start_that_fails_after_taking_it_lets_it_go(self):
        with patch.object(server, 'load_key', side_effect=ValueError('fictional')):
            with self.assertRaises(ValueError):
                server.prepare_server(stage_route=True)
        self.assertFalse(self.held())
        listener, lock = server.prepare_server()
        listener.server_close()
        storage.close_lock(lock)


AGENT_READERS = ('recorded_parent', 'local_parent', 'eligible')


def reads(path, names, functions, containers=()):
    """Every field the named functions read from a stage row (fails on a read it cannot name). A row may only be
    read by key, checked, or handed to a function that is itself in the census."""
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found, wanted = set(), set(functions)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.ClassDef)) or node.name not in wanted:
            continue
        if isinstance(node, ast.ClassDef):
            wanted.update(item.name for item in node.body if isinstance(item, ast.FunctionDef))
            continue
        loops = {c.target.id: [e.value for e in c.iter.elts] for c in ast.walk(node) if isinstance(c, ast.comprehension)
                 and isinstance(c.target, ast.Name) and isinstance(c.iter, ast.Tuple)}

        def named(key):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                return [key.value]
            if isinstance(key, ast.Name) and key.id in loops:
                return loops[key.id]
            raise AssertionError('%s reads a row field this test cannot name: %s' % (node.name, ast.dump(key)))
        for use in ast.walk(node):
            row = (isinstance(use, ast.Name) and use.id in names
                   or isinstance(use, ast.Subscript) and isinstance(use.value, ast.Name) and use.value.id in containers)
            if not row or isinstance(getattr(use, 'ctx', None), ast.Store):
                continue
            above = parent[use]
            if isinstance(above, ast.Attribute) and above.attr == 'get' and isinstance(parent[above], ast.Call):
                found.update(named(parent[above].args[0]))
            elif isinstance(above, ast.Subscript) and above.value is use:
                found.update(named(above.slice))
            elif not (isinstance(above, ast.Call) and getattr(above.func, 'id', '') in (
                    'isinstance', *functions, *AGENT_READERS) or isinstance(above, (ast.BoolOp, ast.UnaryOp, ast.IfExp, ast.Assign))):
                if not (isinstance(use, ast.Subscript) and isinstance(above, (ast.Attribute, ast.Subscript))):
                    raise AssertionError('%s uses a stage row in a way this test cannot read: %s'
                                         % (node.name, ast.dump(above)))
    return found


class Fields(unittest.TestCase):
    def test_stage_agents_carries_exactly_the_fields_today_s_checks_read(self):
        path = ROOT / 'duplum' / 'src' / 'duplum' / 'claude_delivery.py'
        found = reads(path, {'item'}, (*AGENT_READERS, 'register'))
        found |= reads(path, set(), ('room_veto',), containers={'current'})
        self.assertEqual(found, set(motet_stage.AGENT_FIELDS))

    def test_stage_readiness_carries_exactly_the_fields_the_directory_entry_reads(self):
        found = reads(ROOT / 'duplum' / 'src' / 'duplum' / 'chat_directory.py', {'facts'},
                      ('_entry', '_antigravity_entry'))
        self.assertEqual(found, set(motet_stage.READINESS_FIELDS))


class EveryD0Fixture(unittest.TestCase):
    def test_the_narrowed_answer_equals_the_narrowed_in_process_copy(self):
        import test_duplum_discovery_comparison as d0
        matrix, answered = d0.DiscoveryComparison('test_matrix'), set()
        for case in (*d0.ROWS, *d0.VARIANTS):
            with self.subTest(row=case.id), ExitStack() as stack:
                f = d0.Fixture(case, stack)
                matrix.baseline(case, f)
                route = motet_stage.StageRoute(str(f.home), 1, server.stage_agents, lambda: f.capture)
                for read, current, fields in (('agents', f.stage, motet_stage.AGENT_FIELDS),
                                              ('readiness', f.capture, motet_stage.READINESS_FIELDS)):
                    ids = sorted(current) + ['c:' + str(uuid.uuid4())]
                    expected = {key: {name: row[name] for name in fields if name in row}
                                for key, row in json.loads(json.dumps(current)).items() if isinstance(row, dict)}
                    status, answer = route._rows(read, {'ids': ids})
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(motet_stage.encode(answer)), {'boot': route.boot, 'rows': expected})
                    answered.update(read for _ in expected)
        self.assertEqual(answered, {'agents', 'readiness'})


if __name__ == '__main__':
    unittest.main()
