#!/usr/bin/env python3
"""Motet's stage route and presence lock (D1.2, cut A): dormant by default, proved when enabled.

Synthetic homes and loopback listeners only; every child process is started and ended through its handle.
"""
import ast
from contextlib import ExitStack
import email.parser
import hashlib
import hmac
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import select
import socket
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
ONE, TWO, GONE = 'c:' + str(uuid.UUID(int=1)), 'x:' + str(uuid.UUID(int=2)), 'c:' + str(uuid.UUID(int=3))
PROBE = ('import sys; sys.path.insert(0, sys.argv[1]); from duplum import private_storage as s\n'
         'fd = s.open_lock_file(sys.argv[2]); print("free" if s.try_lock(fd) else "held"); s.close_lock(fd)')


def encode(value):
    return json.dumps(value, separators=(',', ':')).encode()


def independent(credential, domain, port, *parts):
    """The stage signature computed here, without the product's signer: HMAC-SHA256 over newline-joined parts."""
    text = '\n'.join(map(str, ('motet-stage-%s-v1' % domain, port, credential.ident) + parts))
    return hmac.new(bytes.fromhex(credential.key), text.encode(), hashlib.sha256).hexdigest()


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

    def publish(self, folder='duplum'):
        path = self.state / folder / service_owner.CREDENTIAL
        if path.exists():
            path.unlink()
        with storage.open_folder(str(self.state / folder), private=True, writable=True, listing=True) as held:
            return service_owner.owner_credential(held, create=True)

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

    def held_elsewhere(self):
        done = subprocess.run([sys.executable, '-I', '-c', PROBE, str(ROOT / 'duplum' / 'src'),
                               str(self.state / motet_stage.PRESENCE)], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip() == 'held'

    def serve(self, listener):
        thread = threading.Thread(target=listener.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()

        def stop():
            listener.shutdown()
            thread.join(5)
        self.addCleanup(stop)
        return listener.server_address[1]


def ask(port, credential, read, ids, *, edit=None, nonce=None, challenge=True):
    """One signed exchange, as the bridge makes it. ``edit(parts)`` changes one part after signing."""
    nonce = nonce or secrets.token_hex(32)
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        boot = str(uuid.uuid4())
        if challenge:
            connection.request('POST', PREFIX + 'challenge',
                               encode({'credential_id': credential.ident, 'nonce': nonce}))
            reply = connection.getresponse()
            proof = json.loads(reply.read())
            if reply.status != 200:
                return reply.status, proof, None
            boot = proof['boot']
        path, body, stamp = PREFIX + read, encode({'ids': ids}), str(int(time.time()))
        parts = dict(path=path, body=body, ident=credential.ident, stamp=stamp, nonce=nonce, boot=boot)
        sign = lambda: independent(credential, 'request', port, parts['path'], parts['stamp'], nonce, boot,
                                   digest(parts['body']))
        parts['signature'] = sign()
        if edit:
            edit(parts, sign)
        headers = dict(zip(service_owner.HEADERS, (parts['ident'], parts['stamp'], parts['nonce'], parts['boot'],
                                                   parts['signature'])))
        connection.request('POST', parts['path'], parts['body'], headers)
        reply = connection.getresponse()
        raw = reply.read()
        expected = independent(credential, 'response', port, boot, nonce, reply.status, digest(raw))
        return reply.status, json.loads(raw), (boot, reply.getheader(service_owner.HEADERS[-1]) == expected)
    finally:
        connection.close()


def fake_handler(port, headers, body=b'', *, peer='127.0.0.1', address=None):
    parsed = email.parser.BytesParser(_class=http.client.HTTPMessage).parsebytes(headers + b'\r\n')
    sent = []
    handler = SimpleNamespace(
        path=PREFIX + 'challenge', command='POST', headers=parsed, client_address=(peer, 40000),
        server=SimpleNamespace(server_address=address or ('127.0.0.1', port)), rfile=io.BytesIO(body),
        connection=SimpleNamespace(settimeout=lambda _: None), close_connection=False,
        send=lambda status, data, *args, **kwargs: sent.append((status, data)))
    return sent, handler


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

    def test_any_other_path_never_reads_the_server(self):
        class StandIn:                   # as the way-back contract drives the handler: it has no server
            path = '/officer/fixes'
            def officer_fix_http(self, method):
                return 'answered ' + method
        with patch.object(server.FAULT_CAPTURE, 'set_request'):
            self.assertEqual(server.H.do_POST(StandIn()), 'answered POST')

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
        self.stage = {ONE: dict(runtime='Claude', cwd='/fictional/project', name='Fictional Orchard',
                                observed=False, sub=False, parent=None, soft=False, how='launched', via='desk'),
                      TWO: dict(runtime='Codex', cwd='/fictional/other', model='fictional-model')}
        self.live = {TWO: dict(capability='reachable', reason='', readiness_cause='ready', extra='dropped'),
                     '__claude_transport__': dict(capability='unavailable', reason='Fictional reason.')}
        self.logged, self.copies = [], 0
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(server, 'AGENTS', self.stage))
        stack.enter_context(patch.object(server, 'MESSAGING', SimpleNamespace(
            shared=SimpleNamespace(readiness_snapshot={'snapshot': self.live}))))
        real = server.stage_agents

        def counted():
            self.copies += 1
            return real()
        stack.enter_context(patch.object(server, 'stage_agents', counted))
        self.listener, self.lock, self.presence = server.prepare_server(stage_route=True)
        self.addCleanup(motet_stage.close, self.listener, self.lock, self.presence, stop_messaging=lambda: None)
        self.port = self.serve(self.listener)
        self.route = self.listener.stage
        self.route.log = self.logged.append

    def ok(self, credential=None, read='agents', ids=(ONE,)):
        return ask(self.port, credential or self.credential, read, list(ids))[0]

    def test_each_read_answers_only_the_named_rows_narrowed_and_absent_ids_stay_absent(self):
        status, answer, (boot, verified) = ask(self.port, self.credential, 'agents', [ONE, TWO, GONE])
        self.assertEqual((status, verified), (200, True))
        self.assertEqual(answer['boot'], boot)
        self.assertEqual(answer['rows'], {ONE: {key: self.stage[ONE][key] for key in motet_stage.AGENT_FIELDS},
                                          TWO: {'runtime': 'Codex', 'cwd': '/fictional/other'}})
        status, answer, (_, verified) = ask(self.port, self.credential, 'readiness', [TWO, '__claude_transport__'])
        self.assertEqual((status, verified), (200, True))
        self.assertEqual(answer['rows'], {TWO: dict(capability='reachable', reason='', readiness_cause='ready'),
                                          '__claude_transport__': self.live['__claude_transport__']})
        status, answer, _ = ask(self.port, self.credential, 'readiness', [ONE])
        self.assertEqual((status, answer['rows']), (200, {}))

    def test_the_server_proof_is_this_start_s_in_its_own_domain_without_an_origin(self):
        nonce = secrets.token_hex(32)
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        connection.request('POST', PREFIX + 'challenge', encode({'credential_id': self.credential.ident, 'nonce': nonce}))
        proof = json.loads(connection.getresponse().read())
        connection.close()
        self.assertEqual(set(proof), {'boot', 'protocol', 'proof'})
        self.assertEqual((proof['boot'], proof['protocol']), (self.route.boot, 1))
        uuid.UUID(proof['boot'])
        parts = (self.port, nonce, proof['boot'], proof['protocol'])
        self.assertEqual(proof['proof'], independent(self.credential, 'server', *parts))
        self.assertNotEqual(proof['proof'], service_owner._signed(self.credential, 'server', *parts))
        for origin in (0, 1):           # a proof that includes an origin does not verify
            self.assertNotEqual(proof['proof'], independent(
                self.credential, 'server', self.port, nonce, proof['boot'], origin, proof['protocol']))
        other = motet_stage.StageRoute(str(self.state), self.port, dict, dict)
        self.assertNotEqual(other.boot, self.route.boot)            # every start has its own

    def test_each_request_field_wrong_in_turn_is_refused(self):
        owner_domain = lambda p, sign: p.update(signature=service_owner._signed(
            self.credential, 'request', self.port, p['path'], p['stamp'], p['nonce'], p['boot'], digest(p['body'])))
        edits = {
            'ident': lambda p, sign: p.update(ident=str(uuid.uuid4())),
            'stamp': lambda p, sign: p.update(stamp=str(int(p['stamp']) - 31)),
            'stamp out of the window, signed': lambda p, sign: (p.update(stamp=str(int(p['stamp']) - 31)),
                                                                p.update(signature=sign())),
            'nonce': lambda p, sign: p.update(nonce=secrets.token_hex(32)),
            'boot': lambda p, sign: p.update(boot=str(uuid.uuid4())),
            'signature': lambda p, sign: p.update(signature=p['signature'][::-1]),
            'body': lambda p, sign: p.update(body=encode({'ids': [GONE]})),
            'route': lambda p, sign: p.update(path=PREFIX + 'readiness'),
            'domain': owner_domain,
        }
        for name, edit in edits.items():
            with self.subTest(field=name):
                status, answer, _ = ask(self.port, self.credential, 'agents', [ONE], edit=edit)
                self.assertEqual((status, answer), (403, {'error': service_owner.AUTH}))
        wrong = service_owner.Credential(str(uuid.uuid4()), secrets.token_hex(32))
        self.assertEqual(self.ok(wrong), 403)
        self.assertEqual(self.ok(), 200)

    def test_a_request_needs_this_connection_s_challenge_within_its_1_s(self):
        self.assertEqual(ask(self.port, self.credential, 'agents', [ONE], challenge=False)[0], 403)
        ticks = [time.monotonic()]
        self.route.monotonic = lambda: ticks[0]
        jump = lambda p, sign: ticks.__setitem__(0, ticks[0] + 1)        # the challenge exchange counts too
        with self.assertRaises(http.client.HTTPException):
            ask(self.port, self.credential, 'agents', [ONE], edit=jump)
        self.assertEqual(self.route.cut, 1)

    def test_a_nonce_is_used_once_until_it_expires_and_the_table_is_bounded(self):
        ticks = [1000.0]
        self.route.monotonic = lambda: ticks[0]
        nonce = secrets.token_hex(32)
        self.assertEqual(ask(self.port, self.credential, 'agents', [ONE], nonce=nonce)[0], 200)
        self.assertEqual(ask(self.port, self.credential, 'agents', [ONE], nonce=nonce)[0], 403)
        ticks[0] += 120
        self.assertEqual(ask(self.port, self.credential, 'agents', [ONE], nonce=nonce)[0], 200)
        self.route._nonces = {secrets.token_hex(32): ticks[0] + 60 for _ in range(4096)}
        self.assertEqual(self.ok(), 403)

    def test_peer_host_address_and_extra_headers_are_refused(self):
        body = encode({'credential_id': self.credential.ident, 'nonce': secrets.token_hex(32)})
        host = b'Host: 127.0.0.1:%d\r\n' % self.port
        length = b'Content-Length: %d\r\n' % len(body)
        cases = {
            'not loopback': (host + length, dict(peer='192.0.2.7')),
            'bound address': (host + length, dict(address=('0.0.0.0', self.port))),
            'wrong host': (b'Host: localhost:%d\r\n' % self.port + length, {}),
            'two hosts': (host + host + length, {}),
            'origin': (host + length + b'Origin: http://127.0.0.1\r\n', {}),
            'transfer encoding': (host + length + b'Transfer-Encoding: chunked\r\n', {}),
            'room key': (host + length + b'X-Live-Room-Key: fictional\r\n', {}),
            'auth headers at the challenge': (host + length + b'X-Duplum-Nonce: 00\r\n', {}),
        }
        for name, (headers, where) in cases.items():
            with self.subTest(case=name):
                sent, fake = fake_handler(self.port, headers, body, **where)
                self.route.handle(fake)
                self.assertEqual(sent, [(403, encode({'error': service_owner.AUTH}))])
        sent, fake = fake_handler(self.port, host + length, body)          # the same challenge, as it should be
        self.route.handle(fake)
        self.assertEqual(sent[0][0], 200)

    def test_a_missing_bad_or_oversized_length_is_closed_unread(self):
        host = b'Host: 127.0.0.1:%d\r\n' % self.port
        for name, headers, path in (
                ('none', host, 'challenge'), ('not a number', host + b'Content-Length: x\r\n', 'challenge'),
                ('two', host + b'Content-Length: 2\r\nContent-Length: 2\r\n', 'challenge'),
                ('zero', host + b'Content-Length: 0\r\n', 'challenge'),
                ('challenge over 1 KiB', host + b'Content-Length: 1025\r\n', 'challenge'),
                ('read over 256 KiB', host + b'Content-Length: %d\r\n' % (256 * 1024 + 1), 'agents')):
            with self.subTest(case=name):
                sent, fake = fake_handler(self.port, headers, b'{}' * 600)
                fake.path = PREFIX + path
                self.route.handle(fake)
                self.assertEqual((sent, fake.close_connection, fake.rfile.tell()), ([], True, 0))
        sent, fake = fake_handler(self.port, host + b'Content-Length: 10\r\n', b'{}')     # short: ends early
        self.route.handle(fake)
        self.assertEqual((sent, fake.close_connection), ([], True))

    def test_a_slow_body_is_cut_at_1_s_and_the_thread_is_free_again(self):
        slow = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        self.addCleanup(slow.close)
        started = time.monotonic()
        slow.sendall(b'POST %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: 100\r\n\r\n'
                     % ((PREFIX + 'challenge').encode(), self.port))
        closed = None
        for _ in range(30):
            try:
                slow.sendall(b' ')
                if select.select([slow], [], [], 0)[0] and slow.recv(1) == b'':
                    closed = time.monotonic() - started
                    break
            except OSError:
                closed = time.monotonic() - started
                break
            time.sleep(0.1)
        self.assertIsNotNone(closed, 'the slow body was never cut')
        self.assertTrue(0.9 <= closed <= 1.6, closed)
        self.assertEqual(self.route.cut, 1)
        started = time.monotonic()
        self.assertEqual(self.ok(), 200)
        self.assertLess(time.monotonic() - started, 0.2)       # a normal request completes well inside 200 ms

    def test_invalid_duplicate_or_too_many_ids_are_refused_before_any_copy(self):
        upper = 'c:' + str(uuid.UUID(int=0xabcdef)).upper()
        for ids in (['fictional'], [upper], [ONE, ONE], [''], [1], ['__claude_transport__'],
                    ['c:' + str(uuid.UUID(int=n)) for n in range(4097)]):
            with self.subTest(ids=ids[:2], count=len(ids)):
                status, answer, (_, verified) = ask(self.port, self.credential, 'agents', ids)
                self.assertEqual((status, answer, verified), (400, {'error': service_owner.INVALID}, True))
        self.assertEqual(self.copies, 0)
        self.assertEqual(self.ok(ids=['c:' + str(uuid.UUID(int=n)) for n in range(4096)]), 200)
        self.assertEqual(self.copies, 1)

    def test_an_answer_over_the_cap_or_holding_a_nested_value_is_not_sent_and_logged(self):
        self.stage[ONE]['cwd'] = 'x' * 64
        with patch.object(motet_stage, 'ANSWER_LIMIT', 64):
            with self.assertRaises(http.client.HTTPException):
                ask(self.port, self.credential, 'agents', [ONE])
        self.stage[ONE]['cwd'] = {'hidden': 'fictional'}
        with self.assertRaises(http.client.HTTPException):
            ask(self.port, self.credential, 'agents', [ONE])
        self.assertEqual(self.logged, [motet_stage.WITHHELD, motet_stage.WITHHELD])
        for text in ('x' * 64, 'hidden', self.credential.key, self.credential.ident):
            self.assertNotIn(text, motet_stage.WITHHELD)
        self.stage[ONE]['cwd'] = '/fictional/project'
        self.assertEqual(self.ok(), 200)

    def test_a_failed_write_records_no_fault_report(self):
        faults = []
        real = server.H.send

        def broken(handler, status, *args, **kwargs):
            raise OSError('fictional write failure')      # neither excluded by fault capture nor caught early
        with patch.object(server, 'FIX_SERVICE', SimpleNamespace(record_fault=faults.append)), \
                patch.object(server.H, 'send', broken):
            with self.assertRaises((http.client.HTTPException, OSError)):
                ask(self.port, self.credential, 'agents', [ONE])
            time.sleep(0.2)
            self.assertEqual(faults, [])
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)  # a labelled route does
            with self.assertRaises((http.client.HTTPException, OSError)):
                connection.request('POST', '/officer/validate', b'{}')
                connection.getresponse()
            connection.close()
            for _ in range(40):
                if faults:
                    break
                time.sleep(0.05)
        self.assertEqual(len(faults), 1)
        self.assertIs(server.H.send, real)

    def test_the_route_is_dispatched_before_fault_capture_is_labelled(self):
        labelled = []
        with patch.object(server.FAULT_CAPTURE, 'set_request', lambda method, path: labelled.append(path)):
            self.assertEqual(self.ok(), 200)
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            connection.request('POST', '/officer/validate', b'{}')
            connection.getresponse().read()
            connection.close()
        self.assertEqual(labelled, ['/officer/validate'])

    def test_the_route_contains_its_own_failures(self):
        body = encode({'credential_id': self.credential.ident, 'nonce': secrets.token_hex(32)})
        sent, fake = fake_handler(self.port, b'Host: 127.0.0.1:%d\r\nContent-Length: %d\r\n' % (self.port, len(body)),
                                  body)
        fake.send = lambda *args, **kwargs: (_ for _ in ()).throw(OSError('fictional write failure'))
        self.assertIsNone(self.route.handle(fake))
        self.assertTrue(fake.close_connection)

    # The credential (ruling 3): looked at on every call.
    def test_a_credential_removed_while_warm_gives_no_proof(self):
        self.assertEqual(self.ok(), 200)
        (self.state / 'duplum' / service_owner.CREDENTIAL).unlink()
        status, answer, signed = ask(self.port, self.credential, 'agents', [ONE])
        self.assertEqual((status, answer, signed), (403, {'error': service_owner.AUTH}, None))
        self.assertFalse((self.state / 'duplum' / service_owner.CREDENTIAL).exists())     # never made

    def test_a_credential_replaced_by_rename_or_rewritten_in_place_is_read_again(self):
        self.assertEqual(self.ok(), 200)
        storage.make_private_folder(str(self.state / 'staged'))
        renamed = self.publish('staged')
        os.replace(self.state / 'staged' / service_owner.CREDENTIAL, self.state / 'duplum' / service_owner.CREDENTIAL)
        self.assertEqual(self.ok(renamed), 200)                   # the very next call proves with the new key
        time.sleep(0.02)                                          # past the file system's time tick
        rewritten = service_owner.Credential(str(uuid.uuid4()), secrets.token_hex(32))
        path = self.state / 'duplum' / service_owner.CREDENTIAL
        with open(path, 'r+b') as target:
            target.truncate(0)
            target.write(json.dumps({'version': 1, 'id': rewritten.ident, 'key': rewritten.key},
                                    separators=(',', ':')).encode('ascii'))
        self.assertEqual(self.ok(rewritten), 200)

    @unittest.skipIf(os.name == 'nt', 'POSIX file modes')
    def test_a_credential_made_non_private_gives_no_proof(self):
        self.assertEqual(self.ok(), 200)
        os.chmod(self.state / 'duplum' / service_owner.CREDENTIAL, 0o644)
        parsed, real = [], motet_stage.owner_credential
        with patch.object(motet_stage, 'owner_credential', lambda folder: parsed.append(1) or real(folder)):
            self.assertEqual(ask(self.port, self.credential, 'agents', [ONE])[0], 403)
        self.assertEqual(parsed, [])                    # the checked private open refused it: nothing was read
        self.assertEqual((self.route._credential, self.route._seen), (None, None))

    @unittest.skipIf(os.name == 'nt', 'POSIX file modes')
    def test_a_warm_credential_made_read_only_gives_no_proof_and_is_forgotten(self):
        self.assertEqual(self.ok(), 200)
        os.chmod(self.state / 'duplum' / service_owner.CREDENTIAL, 0o400)   # still private: the open accepts it
        status, answer, signed = ask(self.port, self.credential, 'agents', [ONE])
        self.assertEqual((status, answer, signed), (403, {'error': service_owner.AUTH}, None))
        self.assertEqual((self.route._credential, self.route._seen), (None, None))

    def test_an_unchanged_credential_is_parsed_once_across_100_calls(self):
        parsed = []
        real = motet_stage.owner_credential
        with patch.object(motet_stage, 'owner_credential', lambda folder: parsed.append(1) or real(folder)):
            self.route.forget()
            for _ in range(100):
                self.assertEqual(self.route.credential(), self.credential)
        self.assertEqual(len(parsed), 1)


class Presence(Home, unittest.TestCase):
    def fake_wait(self, release_at=None, jump=None):
        clock, holder, events = [0.0], self.holder(), []
        self.assertTrue(storage.try_lock(holder))

        def sleep(seconds):
            events.append(('sleep', seconds))
            clock[0] = jump if jump is not None else clock[0] + seconds
            if release_at is not None and clock[0] >= release_at:
                storage.unlock(holder)
        log = lambda text: events.append(('log', clock[0], text))
        return clock, events, dict(clock=lambda: clock[0], sleep=sleep, log=log)

    def test_a_held_lock_is_retried_every_50_ms_said_at_10_s_and_taken_once_free(self):
        clock, events, fakes = self.fake_wait(release_at=30)
        fd = motet_stage.take_presence(str(self.state), **fakes)
        self.addCleanup(storage.close_lock, fd)
        self.assertEqual({event[1] for event in events if event[0] == 'sleep'}, {0.05})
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

    def test_a_wake_up_past_60_s_never_tries_again_even_once_the_lock_is_free(self):
        clock, events, fakes = self.fake_wait(release_at=60, jump=60.0)
        with self.assertRaisesRegex(OSError, motet_stage.LOCKED):
            motet_stage.take_presence(str(self.state), **fakes)
        self.assertFalse(self.held())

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

    def test_the_lock_is_held_before_the_bind(self):
        seen, real = {}, server.Server

        def bind(*args):
            seen['at_bind'] = self.held()
            return real(*args)
        with patch.object(server, 'Server', bind):
            listener, lock, presence = server.prepare_server(stage_route=True)
        self.assertTrue(seen['at_bind'])
        motet_stage.close(listener, lock, presence, stop_messaging=lambda: None)
        self.assertFalse(self.held())

    def test_the_way_out_closes_the_listener_stops_messaging_then_both_locks_in_order(self):
        listener, lock, presence = server.prepare_server(stage_route=True)
        steps, closed, real = [], listener.server_close, storage.close_lock
        listener.server_close = lambda: (steps.append('listener'), closed())
        names = {lock: 'motet.lock', presence: 'presence'}
        with patch.object(storage, 'close_lock', lambda fd: (steps.append(names.get(fd, fd)), real(fd))):
            motet_stage.close(listener, lock, presence, stop_messaging=lambda: steps.append('messaging'))
        self.assertEqual(steps, ['listener', 'messaging', 'motet.lock', 'presence'])
        with self.assertRaises(TypeError):
            motet_stage.close(listener, lock, presence)

    def test_a_messaging_stop_that_fails_keeps_the_presence_lock(self):
        listener, lock, presence = server.prepare_server(stage_route=True)
        failed = lambda: (_ for _ in ()).throw(RuntimeError('fictional messaging still running'))
        with self.assertRaisesRegex(RuntimeError, 'still running'):
            motet_stage.close(listener, lock, presence, stop_messaging=failed)
        self.assertTrue(self.held_elsewhere())
        storage.close_lock(lock)
        storage.close_lock(presence)                       # the caller's final clean-up
        self.assertFalse(self.held_elsewhere())

    def test_earlier_releases_that_fail_still_release_the_presence_lock_last(self):
        real_close, real_server = storage.close_lock, server.Server
        steps, held = [], {}

        class Failing(real_server):
            def server_close(self):
                super().server_close()
                steps.append('listener')
                raise OSError('fictional listener close failure')

        def close_lock(fd):
            real_close(fd)
            name = 'presence' if fd == held.get('presence') else 'motet.lock'
            steps.append(name)
            if name == 'motet.lock':
                raise OSError('fictional lifetime lock failure')
        take = motet_stage.take_presence
        with patch.object(server, 'Server', Failing), patch.object(server, 'load_key', side_effect=ValueError('x')), \
                patch.object(motet_stage, 'take_presence', lambda d: held.setdefault('presence', take(d))), \
                patch.object(storage, 'close_lock', close_lock):
            with self.assertRaises(OSError):
                server.prepare_server(stage_route=True)
        self.assertEqual(steps, ['listener', 'motet.lock', 'presence'])
        self.assertFalse(self.held())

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
        motet_stage.close(listener, lock, presence, stop_messaging=lambda: None)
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


AGENT_READERS = ('recorded_parent', 'local_parent', 'eligible', 'attachment_entry')


def reads(path, names, functions, containers=()):
    """Every field the named functions read from a stage row (fails on a read it cannot name). A row may only be
    read by key, checked, or handed to a function that is itself in the census."""
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name not in functions:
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
            callee = getattr(getattr(above, 'func', None), 'id', getattr(getattr(above, 'func', None), 'attr', ''))
            if isinstance(above, ast.Attribute) and above.attr == 'get' and isinstance(parent[above], ast.Call):
                found.update(named(parent[above].args[0]))
            elif isinstance(above, ast.Subscript) and above.value is use:
                found.update(named(above.slice))
            elif not (isinstance(above, ast.Call) and callee in ('isinstance', *functions, *AGENT_READERS)
                      or isinstance(above, (ast.BoolOp, ast.UnaryOp, ast.IfExp, ast.Assign))):
                if not (isinstance(use, ast.Subscript) and isinstance(above, (ast.Attribute, ast.Subscript))):
                    raise AssertionError('%s uses a stage row in a way this test cannot read: %s'
                                         % (node.name, ast.dump(above)))
    return found


class Fields(unittest.TestCase):
    def test_stage_agents_carries_exactly_the_fields_today_s_checks_read(self):
        path = ROOT / 'duplum' / 'src' / 'duplum' / 'claude_delivery.py'
        found = reads(path, {'item'}, (*AGENT_READERS, 'register', 'attachment_claim_entry'))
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
                stack.enter_context(patch.object(server, 'MESSAGING', SimpleNamespace(
                    shared=SimpleNamespace(readiness_snapshot={'snapshot': f.capture}))))
                route = motet_stage.StageRoute(str(f.home), 1, server.stage_agents, server.stage_readiness)
                for read, current, fields in (('agents', f.stage, motet_stage.AGENT_FIELDS),
                                              ('readiness', f.capture, motet_stage.READINESS_FIELDS)):
                    for key in current:      # every key today's reads use is one the bridge can ask for
                        self.assertTrue(motet_stage.CHAT_ID.fullmatch(key) or read == 'readiness'
                                        and key in motet_stage.FALLBACKS, key)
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
