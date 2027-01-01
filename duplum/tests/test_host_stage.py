"""The bridge's client for Motet's stage (D1.2, cut B): closed, open and not answering, on every platform.

A fake Motet on loopback only, signing and checking with its own HMAC, not the client's helper; synthetic state
folders; each child process is started and ended through its handle, with a bounded wait.
"""
import ast
import asyncio
from contextlib import nullcontext
import copy
import hashlib
import hmac
import http.client
import http.server
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import host_stage as stage
from duplum import private_storage as storage
from duplum import service_owner
from duplum import claude_delivery
from duplum import peer_bridge
from duplum.chat_directory import DirectoryError
from duplum.claude_delivery import ClaudeMod, eligible, local_parent, recorded_parent
from duplum.claude_receipts import ModError
from duplum.peer_bridge import digest
from duplum.service_owner import HEADERS

SRC = str(Path(stage.__file__).resolve().parents[1])
ROOT = Path(stage.__file__).resolve().parents[3]
ONE, TWO, GONE = 'c:' + str(uuid.UUID(int=0xabc1)), 'x:' + str(uuid.UUID(int=0xabc2)), 'c:' + str(uuid.UUID(int=0xabc3))
HOLDER = ('import sys; sys.path.insert(0, sys.argv[1]); from duplum import private_storage as s\n'
          'fd = s.open_lock_file(sys.argv[2]); assert s.try_lock(fd); print("held", flush=True); sys.stdin.read()')


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def independent(credential, domain, port, *parts):
    """The stage signature computed here, without the product's signer: HMAC-SHA256 over newline-joined parts."""
    text = '\n'.join(map(str, ('motet-stage-%s-v1' % domain, port, credential.ident) + parts))
    return hmac.new(bytes.fromhex(credential.key), text.encode(), hashlib.sha256).hexdigest()


class FakeMotet(http.server.ThreadingHTTPServer):
    """Answers as Motet's stage route does; ``behaviour`` bends one part of it."""
    daemon_threads = True

    def __init__(self, credential, stage_rows, behaviour='ok'):
        self.credential, self.rows, self.behaviour = credential, stage_rows, behaviour
        self.boot, self.calls, self.refused, self.stalled = str(uuid.uuid4()), [], [], threading.Event()
        self.asked = []                                 # each signed request's IDs, as sent
        super().__init__(('127.0.0.1', 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def reply(self, status, body, extra=(), declared=None):
        self.send_response(status)
        if declared != 'none':
            self.send_header('Content-Length', str(len(body) if declared is None else declared))
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        motet, port = self.server, self.server.server_address[1]
        raw = self.rfile.read(int(self.headers['Content-Length']))
        route, behaviour, key = self.path[len(stage.PREFIX):], motet.behaviour, motet.credential
        motet.calls.append(route)
        if behaviour in ('403', '404'):
            return self.reply(int(behaviour), b'{"error":"refused"}')
        if behaviour == 'unrelated':
            return self.reply(200, b'<html>fictional page</html>')
        if route == 'challenge':
            if behaviour == 'drop_after_connect':
                self.close_connection = True
                return None
            asked = json.loads(raw)
            if asked.get('credential_id') != key.ident:   # Motet's own check of the client's key ID
                motet.refused.append('credential_id')
                return self.reply(403, b'{"error":"refused"}')
            nonce = asked['nonce']
            protocol = stage.PROTOCOL + 1 if behaviour == 'wrong_protocol' else stage.PROTOCOL
            proof = independent(key, 'server', port + (behaviour == 'other_port'), nonce, motet.boot, protocol)
            if behaviour == 'origin_in_proof':          # signed over a records origin as well
                proof = independent(key, 'server', port, nonce, motet.boot, 0, protocol)
            if behaviour == 'bad_proof':
                proof = proof[::-1]
            self.nonce = nonce
            fields = dict(boot=motet.boot, protocol=protocol, proof=proof)
            if behaviour == 'origin_field':
                fields['origin'] = 0
            return self.reply(200, stage._encode(fields))
        # Motet's own check of the signed request: key ID, fresh stamp, this connection's nonce, the boot, the body.
        ident, stamp, nonce, boot, signature = (self.headers.get(name) for name in HEADERS)
        if (ident != key.ident or nonce != getattr(self, 'nonce', None) or boot != motet.boot or not stamp
                or not stamp.isdigit() or abs(int(stamp) - time.time()) > 60 or signature != independent(
                    key, 'request', port, self.path, stamp, nonce, boot, digest(raw))):
            motet.refused.append('request')
            return self.reply(403, b'{"error":"refused"}')
        body = json.loads(raw)
        motet.asked.append(list(body['ids']))
        rows = stage.narrow(motet.rows, body['ids'], stage.READS[route])
        if behaviour == 'extra_field':
            rows = {item: dict(row, extra=1) for item, row in rows.items()}
        if behaviour == 'none_row':                 # a present row that is not a dict, correctly signed
            rows = {item: None for item in rows}
        if behaviour == 'big':
            rows = {item: dict(row, cwd='x' * 200) for item, row in rows.items()}
        digits = {'digits_20': 20, 'digits_21': 21, 'digits_5000': 5000}.get(behaviour)
        if digits:                                      # an allowed field holding an integer of that many digits
            rows = {item: dict(row, soft=123456789) for item, row in rows.items()}
        wire = stage._encode({'boot': motet.boot, 'rows': rows})
        if digits:
            wire = wire.replace(b'123456789', b'9' * digits)
        signature = independent(key, 'response', port, motet.boot, self.nonce, 200, digest(wire))
        if behaviour == 'bad_signature':
            signature = signature[::-1]
        if behaviour == 'new_boot_each_call':
            motet.boot = str(uuid.uuid4())
        self.close_connection = True
        declared = {'short_body': len(wire) + 10, 'no_length': 'none', 'signed_length': '+%d' % len(wire)}.get(behaviour)
        if behaviour == 'two_lengths':              # the same length twice
            return self.reply(200, wire, ((HEADERS[-1], signature), ('Content-Length', str(len(wire)))))
        if behaviour == 'trickle_headers':          # each header line on time for a socket timeout, all late
            lines = [b'HTTP/1.1 200 OK\r\n', b'Content-Length: %d\r\n' % len(wire),
                     HEADERS[-1].encode() + b': ' + signature.encode() + b'\r\n',
                     b'X-Fictional-One: 1\r\n', b'X-Fictional-Two: 2\r\n', b'X-Fictional-Three: 3\r\n', b'\r\n']
            for line in lines:
                self.wfile.write(line)
                self.wfile.flush()
                time.sleep(0.06)
            self.wfile.write(wire)
            return None
        if behaviour == 'trickle_body':             # every piece on time for a socket timeout, the whole late
            self.send_response(200)
            self.send_header('Content-Length', str(len(wire)))
            self.send_header(HEADERS[-1], signature)
            self.end_headers()
            self.wfile.flush()
            step = -(-len(wire) // 6)
            for at in range(0, len(wire), step):
                time.sleep(0.1)
                self.wfile.write(wire[at:at + step])
                self.wfile.flush()
            return None
        if behaviour == 'stall_body':               # declares its length, sends half, then nothing
            self.send_response(200)
            self.send_header('Content-Length', str(len(wire)))
            self.send_header(HEADERS[-1], signature)
            self.send_header('Connection', 'close')     # the client's connection no longer holds this reply
            self.end_headers()
            self.wfile.write(wire[:len(wire) // 2])
            self.wfile.flush()
            motet.stalled.wait(5)
            return None
        return self.reply(200, wire, ((HEADERS[-1], signature),), declared)


class State:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = os.path.realpath(temp.name)
        self.project = os.path.join(self.state, 'fictional project')     # absolute on every platform
        os.mkdir(self.project)
        storage.make_private_folder(os.path.join(self.state, 'duplum'))
        self.credential = self.publish()
        self.rows = {ONE: dict(runtime='Claude', cwd=self.project, name='Fictional Orchard', soft=False),
                     TWO: dict(capability='reachable', reason='', readiness_cause='ready', unread='dropped')}
        self.logged = []

    def publish(self):
        path = os.path.join(self.state, 'duplum', service_owner.CREDENTIAL)
        if os.path.exists(path):
            os.unlink(path)
        with storage.open_folder(os.path.join(self.state, 'duplum'), private=True, writable=True, listing=True) as f:
            return service_owner.owner_credential(f, create=True)

    def motet(self, behaviour='ok', credential=None):
        server = FakeMotet(credential or self.credential, self.rows, behaviour)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()

        def stop():
            server.stalled.set()
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.addCleanup(stop)
        return server

    def client(self, port, **kwargs):
        kwargs.setdefault('presence', stage.Presence())  # each its own: the process-wide one is tested on its own
        return stage.HostStage(self.state, port, log=self.logged.append, **kwargs)

    def presence(self):
        return os.path.join(self.state, stage.PRESENCE)

    def hold_here(self):
        """Hold the presence lock in this process; the caller lets it go with storage.close_lock."""
        fd = storage.open_lock_file(self.presence())
        self.assertTrue(storage.try_lock(fd))
        return fd

    def holder(self):
        child = subprocess.Popen([sys.executable, '-I', '-c', HOLDER, SRC, self.presence()], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (child.poll() is None and child.kill(), child.wait(10)))
        self.assertEqual(child.stdout.readline().strip(), 'held')
        return child


class Classification(State, unittest.TestCase):
    def read(self, port, **kwargs):
        return self.client(port, **kwargs).stage_agents(stage.HostDecision(), [ONE])

    def test_duplicate_ids_are_sent_once_and_more_than_the_limit_is_never_sent(self):
        """Second review M1 and ruling cut-c-3, point 1, on the real client."""
        motet = self.motet()
        answer = self.client(motet.server_address[1]).stage_agents(stage.HostDecision(), [ONE, GONE, ONE])
        self.assertEqual(motet.asked, [[ONE, GONE]])
        self.assertEqual(set(answer['rows']), {ONE})
        calls = len(motet.calls)
        with self.assertRaises(stage.HostNotAnswering):
            self.client(motet.server_address[1]).stage_agents(
                stage.HostDecision(), ['c:' + str(uuid.UUID(int=n)) for n in range(stage.HostStage.limit + 1)])
        self.assertEqual(len(motet.calls), calls)           # refused here, never sent

    def test_an_answer_from_motet_is_the_host_s_narrowed_rows(self):
        motet = self.motet()
        answer = self.read(motet.server_address[1])
        self.assertEqual(motet.refused, [])                 # the fake checked the client's key ID and signed request
        self.assertEqual(answer, {'source': 'host', 'boot': motet.boot, 'rows': {
            ONE: {'runtime': 'Claude', 'cwd': self.project, 'soft': False}}})
        answer = self.client(motet.server_address[1]).stage_readiness(stage.HostDecision(), [TWO, GONE])
        self.assertEqual(answer['rows'], {TWO: dict(capability='reachable', reason='', readiness_cause='ready')})

    def test_closed_is_the_presence_lock_free_and_the_address_free_without_connecting(self):
        made = []
        answer = self.read(free_port(), connection=lambda timeout: made.append(timeout))
        self.assertEqual(answer, {'source': 'native', 'boot': None, 'rows': {}})
        self.assertEqual(made, [])
        self.assertTrue(os.path.exists(self.presence()))   # an absent file was made, privately, to be checked

    def test_a_refusal_with_the_lock_held_is_not_answering_here_or_by_another_process(self):
        port = free_port()
        fd = self.hold_here()
        with self.assertRaises(stage.HostNotAnswering):
            self.read(port)
        storage.close_lock(fd)
        self.holder()
        with self.assertRaises(stage.HostNotAnswering):
            self.read(port)

    def test_everything_else_is_not_answering(self):
        other = service_owner.Credential(str(uuid.uuid4()), secrets.token_hex(32))
        for behaviour in ('403', '404', 'unrelated', 'wrong_protocol', 'origin_in_proof', 'origin_field', 'bad_proof',
                          'other_port', 'bad_signature', 'extra_field', 'short_body', 'no_length', 'two_lengths',
                          'signed_length',
                          'drop_after_connect', 'changed_credential'):
            with self.subTest(behaviour=behaviour):
                motet = self.motet(behaviour, credential=other if behaviour == 'changed_credential' else None)
                with self.assertRaises(stage.HostNotAnswering):
                    self.read(motet.server_address[1])
        motet = self.motet()
        os.unlink(os.path.join(self.state, 'duplum', service_owner.CREDENTIAL))
        with self.assertRaises(stage.HostNotAnswering):
            self.read(motet.server_address[1])

    def test_a_listener_that_never_answers_or_resets_is_not_answering(self):
        silent = socket.socket()
        self.addCleanup(silent.close)
        silent.bind(('127.0.0.1', 0))
        silent.listen(8)
        started = time.monotonic()
        with self.assertRaises(stage.HostNotAnswering):
            self.read(silent.getsockname()[1])
        self.assertLess(time.monotonic() - started, 1.0)
        reset = socket.socket()
        self.addCleanup(reset.close)
        reset.bind(('127.0.0.1', 0))
        reset.listen(8)

        def accept_and_reset():
            connection, _ = reset.accept()
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0))
            connection.close()
        threading.Thread(target=accept_and_reset, daemon=True).start()
        with self.assertRaises(stage.HostNotAnswering):
            self.read(reset.getsockname()[1])

    def test_a_probe_that_cannot_be_made_is_not_answering(self):
        for target in ('open_lock_file', 'try_lock'):
            with self.subTest(target=target), patch.object(storage, target, side_effect=OSError('fictional')):
                with self.assertRaises(stage.HostNotAnswering):
                    self.read(free_port())

    def test_an_answer_over_the_cap_is_not_answering_and_logged(self):
        motet = self.motet('big')
        with patch.object(stage, 'ANSWER_LIMIT', 200):
            with self.assertRaises(stage.HostNotAnswering):
                self.read(motet.server_address[1])
        self.assertEqual(self.logged, [stage.OVER_LIMIT])

    def test_every_failure_is_not_answering_and_nothing_else_leaves_the_client(self):
        real = storage.close_lock

        def failing(fd):
            real(fd)
            raise OSError('fictional release failure')
        with patch.object(storage, 'close_lock', failing):
            with self.assertRaises(stage.HostNotAnswering):
                self.read(free_port())

        def ids():
            yield ONE
            raise OSError('fictional failure reading the IDs')
        made = []
        with self.assertRaises(stage.HostNotAnswering):
            self.client(1, connection=lambda timeout: made.append(timeout)).stage_agents(stage.HostDecision(), ids())
        self.assertEqual(made, [])
        motet = self.motet()
        port = motet.server_address[1]
        # One rule for a failing close: it is a failure, so the answer is not answering, whatever came before.
        for failure, behaviour in ((OSError('fictional close failure'), 'ok'),
                                   (RuntimeError('fictional close failure'), 'ok'),
                                   (RuntimeError('fictional close failure'), 'bad_signature')):
            motet.behaviour = behaviour

            class Closing(http.client.HTTPConnection):
                def close(self):
                    super().close()
                    raise failure
            decision = stage.HostDecision()
            with self.subTest(failure=type(failure).__name__, behaviour=behaviour):
                with self.assertRaises(stage.HostNotAnswering) as caught:
                    self.client(port, connection=lambda timeout: Closing('127.0.0.1', port, timeout=timeout)
                                ).stage_agents(decision, [ONE])
                self.assertIs(type(caught.exception), stage.HostNotAnswering)
                self.assertIsNone(decision.source)      # nothing recorded for a call that did not answer

    def test_a_failing_budget_or_clock_is_not_answering(self):
        made = []
        client = self.client(1, connection=lambda timeout: made.append(timeout))
        decision = stage.HostDecision()
        with patch.object(decision, 'budget', side_effect=RuntimeError('fictional budget failure')):
            with self.assertRaises(stage.HostNotAnswering) as caught:
                client.stage_agents(decision, [ONE])
        self.assertIs(type(caught.exception), stage.HostNotAnswering)
        for fails_at in (1, 2):         # the call's first clock read (after the decision's own), and the next
            reads = []

            def clock():
                reads.append(1)
                if len(reads) > fails_at:
                    raise ValueError('fictional clock failure')
                return 0.0
            with self.subTest(fails_at=fails_at), self.assertRaises(stage.HostNotAnswering) as caught:
                client.stage_agents(stage.HostDecision(clock=clock), [ONE])
            self.assertIs(type(caught.exception), stage.HostNotAnswering)
        self.assertEqual(made, [])

    def test_an_interruption_that_is_not_an_exception_goes_on_up_with_nothing_left_open(self):
        motet = self.motet()
        port, replies, connections = motet.server_address[1], [], []
        real = http.client.HTTPConnection.getresponse

        def getresponse(connection):
            replies.append(real(connection))
            return replies[-1]

        class Cancelled(http.client.HTTPConnection):
            def close(self):
                super().close()
                raise asyncio.CancelledError()
        make = lambda timeout: connections.append(Cancelled('127.0.0.1', port, timeout=timeout)) or connections[-1]
        decision = stage.HostDecision()
        with patch.object(http.client.HTTPConnection, 'getresponse', getresponse):
            with self.assertRaises(asyncio.CancelledError):
                self.client(port, connection=make).stage_agents(decision, [ONE])
        self.assertEqual([reply.fp for reply in replies], [None, None])
        self.assertEqual([connection.sock for connection in connections], [None])
        self.assertIsNone(decision.source)
        fd = storage.open_lock_file(self.presence())        # the presence check let its lock go
        try:
            self.assertTrue(storage.try_lock(fd))
        finally:
            storage.close_lock(fd)

        def interrupted():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            stage.InProcessStage(interrupted, interrupted).stage_agents(stage.HostDecision(), [ONE])

    def test_integers_are_bounded_before_decoding_the_same_on_every_python(self):
        self.assertEqual(self.read(self.motet('digits_20').server_address[1])['rows'][ONE]['soft'], int('9' * 20))
        for behaviour in ('digits_21', 'digits_5000'):
            with self.subTest(behaviour=behaviour, python=sys.version.split()[0]):
                with self.assertRaises(stage.HostNotAnswering):
                    self.read(self.motet(behaviour).server_address[1])

    def test_a_body_that_trickles_past_the_deadline_is_cut_at_the_deadline(self):
        motet = self.motet('trickle_body')
        started = time.monotonic()
        with self.assertRaises(stage.HostNotAnswering):
            self.read(motet.server_address[1])
        self.assertLess(time.monotonic() - started, 0.35)   # each read gets only what remains of 200 ms; 0.6 s whole

    def test_headers_that_trickle_past_the_deadline_are_cut_at_the_deadline(self):
        motet = self.motet('trickle_headers')
        started = time.monotonic()
        with self.assertRaises(stage.HostNotAnswering):
            self.read(motet.server_address[1])
        self.assertLess(time.monotonic() - started, 0.3)    # every header read gets only what remains; 0.42 s whole

    def test_a_body_that_stops_is_not_answering_by_the_deadline_and_its_reply_is_closed(self):
        motet, replies = self.motet('stall_body'), []
        real = http.client.HTTPConnection.getresponse

        def getresponse(connection):
            replies.append(real(connection))            # held here, so only the client can have closed it
            return replies[-1]
        started = time.monotonic()
        with patch.object(http.client.HTTPConnection, 'getresponse', getresponse):
            with self.assertRaises(stage.HostNotAnswering):
                self.read(motet.server_address[1])
        self.assertLess(time.monotonic() - started, 0.2 + 0.1)   # the call's 200 ms, with scheduling room
        self.assertEqual(len(replies), 2)                         # the challenge's reply and the stalled one
        self.assertEqual([reply.fp for reply in replies], [None, None])

    def test_the_new_types_are_never_refusals(self):
        self.assertEqual(stage.HostNotAnswering.__mro__[1:], (Exception, BaseException, object))
        self.assertTrue(issubclass(stage.HostSwitched, stage.HostNotAnswering))
        for refusal in (DirectoryError, ModError):
            self.assertFalse(issubclass(stage.HostNotAnswering, refusal))


class Presence(State, unittest.TestCase):
    """The closed check (ruling 2) and G2, on every hosted platform."""

    def closed(self, port=None):
        return stage.Presence().closed(self.state, port or free_port())[0]

    def listener(self, *options):
        test = socket.socket()
        self.addCleanup(test.close)
        for option in options:
            test.setsockopt(socket.SOL_SOCKET, option, 1)
        test.bind(('127.0.0.1', 0))
        test.listen(8)
        return test.getsockname()[1]

    def test_nothing_bound_and_the_lock_free_is_closed_within_10_ms(self):
        port, costs = free_port(), []
        for _ in range(5):
            started = time.perf_counter()
            self.assertTrue(stage.Presence().closed(self.state, port)[0])
            costs.append(time.perf_counter() - started)
        self.assertLess(min(costs), 0.010, costs)          # the check's own cost, not the scheduler's worst

    def test_a_listener_with_or_without_address_options_is_open(self):
        options = [(), (socket.SO_REUSEADDR,)]
        if os.name == 'nt':
            options.append((socket.SO_EXCLUSIVEADDRUSE,))
        for chosen in options:
            with self.subTest(options=chosen):
                self.assertFalse(self.closed(self.listener(*chosen)))

    def test_a_lock_held_by_another_process_is_open_with_no_bind(self):
        self.holder()
        port = free_port()
        with patch.object(stage.socket, 'socket', side_effect=AssertionError('bound while the lock was held')):
            self.assertFalse(self.closed(port))

    def test_a_bind_refused_for_any_other_reason_is_open(self):
        port = free_port()
        with patch.object(stage.socket.socket, 'bind', side_effect=PermissionError('fictional reserved range')):
            self.assertFalse(self.closed(port))

    def test_a_recreated_presence_file_beside_a_listener_is_open(self):
        port = self.listener()
        os.unlink(self.presence()) if os.path.exists(self.presence()) else None
        storage.close_lock(storage.open_lock_file(self.presence()))
        self.assertFalse(self.closed(port))
        os.unlink(self.presence())
        self.assertFalse(self.closed(port))

    def test_the_check_never_listens_and_leaves_no_socket_open(self):
        made = []

        class Audited(socket.socket):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                made.append(self)

            def listen(self, *args):
                raise AssertionError('the check called listen()')
        free, held = free_port(), self.listener()
        with patch.object(stage.socket, 'socket', Audited):
            self.assertTrue(self.closed(free))
            self.assertFalse(self.closed(held))
        self.assertEqual(len(made), 2)
        self.assertEqual([test.fileno() for test in made], [-1, -1])

    def test_held_released_and_a_killed_holder(self):
        port = free_port()
        child = self.holder()
        self.assertFalse(self.closed(port))
        child.stdin.close()
        child.wait(10)
        self.assertTrue(self.closed(port))
        child = self.holder()
        self.assertFalse(self.closed(port))
        child.kill()
        child.wait(10)
        # The system lets a killed holder's lock go as the process ends; Windows may take a moment longer.
        deadline = time.monotonic() + 2
        while not self.closed(port) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.closed(port))

    def test_a_check_never_disturbs_the_holder(self):
        self.holder()
        for _ in range(20):
            self.assertFalse(self.closed())
        fd = storage.open_lock_file(self.presence())
        try:
            self.assertFalse(storage.try_lock(fd))
        finally:
            storage.close_lock(fd)

    def fake(self):
        clock, made = [0.0], []
        presence = stage.Presence(clock=lambda: clock[0])
        real = presence._check
        presence._check = lambda path, port, now: made.append((clock[0], port)) or real(path, port, now)
        return presence, clock, made

    def test_closed_is_reused_under_10_ms_from_its_proof_and_open_up_to_1_s(self):
        presence, clock, made = self.fake()
        port = free_port()
        self.assertTrue(presence.closed(self.state, port)[0])
        clock[0] = 0.0099
        presence.closed(self.state, port)
        clock[0] = 0.010
        presence.closed(self.state, port)
        self.assertEqual([at for at, _ in made], [0.0, 0.010])
        fd = self.hold_here()
        clock[0] = 0.020
        self.assertFalse(presence.closed(self.state, port)[0])
        storage.close_lock(fd)
        for clock[0] in (0.5, 1.0199):
            self.assertFalse(presence.closed(self.state, port)[0])   # a reused "open" only makes the bridge ask Motet
        clock[0] = 1.020
        self.assertTrue(presence.closed(self.state, port)[0])
        self.assertEqual([at for at, _ in made], [0.0, 0.010, 0.020, 1.020])

    def test_reuse_is_measured_from_the_proof_not_from_the_return(self):
        presence, clock, made = self.fake()
        port, real = free_port(), storage.close_lock

        def slow_release(fd):
            real(fd)
            clock[0] += 0.002                           # the check returns 2 ms after its proof
        with patch.object(storage, 'close_lock', slow_release):
            self.assertEqual(presence.closed(self.state, port), (True, 0.0))
        clock[0] = 0.011                                # 11 ms after the proof, 9 ms after the return
        presence.closed(self.state, port)
        self.assertEqual([at for at, _ in made], [0.0, 0.011])

    def test_a_clock_that_goes_back_reuses_nothing(self):
        presence, clock, made = self.fake()
        port = free_port()
        clock[0] = 5.0
        presence.closed(self.state, port)
        clock[0] = 4.999
        presence.closed(self.state, port)
        self.assertEqual([at for at, _ in made], [5.0, 4.999])

    def test_a_clock_that_goes_back_drops_every_answer_kept_for_every_folder_and_port(self):
        presence, clock, made = self.fake()
        first, second = free_port(), free_port()
        clock[0] = 5.0
        self.assertTrue(presence.closed(self.state, first)[0])
        clock[0] = 4.0                                  # back: ask for the other port
        presence.closed(self.state, second)
        clock[0] = 5.005                                # the first port's old proof would be 5 ms old again
        presence.closed(self.state, first)
        self.assertEqual(made, [(5.0, first), (4.0, second), (5.005, first)])

    def test_one_check_per_10_ms_in_the_process_whatever_the_folder_spelling_or_port(self):
        presence, clock, made = self.fake()
        first, second = free_port(), free_port()
        self.assertTrue(presence.closed(self.state, first)[0])
        clock[0] = 0.002
        with self.assertRaises(stage.HostNotAnswering):
            presence.closed(self.state, second)         # another port within 10 ms: no second check
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        with self.assertRaises(stage.HostNotAnswering):
            presence.closed(other.name, first)          # another folder within 10 ms
        spellings = [self.state + os.sep, os.path.join(self.state, '.')]
        if os.name != 'nt':
            os.symlink(self.state, os.path.join(other.name, 'alias'))
            spellings.append(os.path.join(other.name, 'alias'))
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                self.assertTrue(presence.closed(spelling, first)[0])  # the same folder: its answer, reused
        self.assertEqual(made, [(0.0, first)])
        clock[0] = 0.010
        self.assertTrue(presence.closed(self.state, second)[0])
        self.assertEqual(made, [(0.0, first), (0.010, second)])
        self.assertIsInstance(stage.PRESENCE_CHECK, stage.Presence)
        self.assertIs(stage.HostStage(self.state, first).presence, stage.PRESENCE_CHECK)

    def test_a_bound_reuse_address_socket_that_does_not_listen(self):
        """Ruling ask-4, HIGH 3: on Linux it reads closed (the accepted instant of an older Motet's start);
        macOS and Windows read open. Once it listens, every platform reads open."""
        test = socket.socket()
        self.addCleanup(test.close)
        test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        test.bind(('127.0.0.1', 0))
        port = test.getsockname()[1]
        self.assertEqual(self.closed(port), sys.platform.startswith('linux'))
        test.listen(8)
        self.assertFalse(self.closed(port))


class Limits(State, unittest.TestCase):
    def test_each_call_and_each_decision_has_its_limit(self):
        clock = [0.0]
        decision = stage.HostDecision(clock=lambda: clock[0])
        self.assertEqual(decision.budget(False, clock[0]), 0.2)
        clock[0] = 0.9
        self.assertAlmostEqual(decision.budget(False, clock[0]), 0.1)
        clock[0] = 1.0
        with self.assertRaises(stage.HostNotAnswering):
            decision.budget(False, clock[0])

    def test_inside_a_writer_one_call_of_100_ms_and_a_second_is_refused_without_calling(self):
        motet, timeouts = self.motet(), []
        port = motet.server_address[1]
        connect = lambda timeout: timeouts.append(timeout) or http.client.HTTPConnection('127.0.0.1', port,
                                                                                         timeout=timeout)
        client, decision = self.client(port, connection=connect), stage.HostDecision()
        self.assertEqual(client.stage_agents(decision, [ONE], in_writer=True)['source'], 'host')
        self.assertEqual(len(timeouts), 1)
        self.assertTrue(0.05 < timeouts[0] <= 0.1, timeouts)   # connect gets what remains of the 100 ms
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_readiness(decision, [TWO], in_writer=True)
        self.assertEqual(len(timeouts), 1)
        self.assertEqual(client.stage_readiness(decision, [TWO])['source'], 'host')
        self.assertTrue(0.15 < timeouts[1] <= 0.2, timeouts)

    def test_a_spent_decision_is_not_answering_without_calling(self):
        clock, made = [0.0], []
        decision = stage.HostDecision(clock=lambda: clock[0])
        client = self.client(1, connection=lambda timeout: made.append(timeout))
        clock[0] = 1.5
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_agents(decision, [ONE])
        self.assertEqual(made, [])

    def test_one_deadline_for_the_whole_call_at_every_stage_closed_or_open(self):
        """A reply, or a closed proof, that comes after the call's deadline is not answering (ruling ask-4)."""
        motet = self.motet()
        port = motet.server_address[1]
        for where in ('closed', 'connect', 'headers', 'body', 'verified'):
            clock = [0.0]
            late = lambda: clock.__setitem__(0, clock[0] + 0.25)

            class Connection(http.client.HTTPConnection):
                def connect(self):
                    super().connect()
                    if where == 'connect':
                        late()

                def request(self, *args, **kwargs):
                    super().request(*args, **kwargs)
                    if where == 'headers':
                        late()

                def getresponse(self):
                    reply = super().getresponse()
                    if where == 'body':
                        late()
                    return reply
            client = self.client(free_port() if where == 'closed' else port,
                                 connection=lambda timeout: Connection('127.0.0.1', port, timeout=timeout))
            real_exchange, real_close = client._exchange, storage.close_lock

            def exchange(*args):
                answer = real_exchange(*args)
                if where == 'verified':
                    late()                              # a valid, verified reply, but after the deadline
                return answer

            def close_lock(fd):
                real_close(fd)
                if where == 'closed':
                    late()                              # paused after the lock is let go
            client._exchange = exchange
            decision = stage.HostDecision(clock=lambda: clock[0])
            with self.subTest(where=where), patch.object(storage, 'close_lock', close_lock):
                with self.assertRaises(stage.HostNotAnswering):
                    client.stage_agents(decision, [ONE])
                self.assertIsNone(decision.source)
        self.assertIn('agents', motet.calls)                # the open cases did reach Motet

    def test_the_deadline_starts_before_the_ids_are_read(self):
        clock, made = [0.0], []

        def slow():
            clock[0] += 0.15                            # reading the IDs takes longer than the writer's 100 ms
            yield ONE
        motet = self.motet()
        client = self.client(motet.server_address[1], connection=lambda timeout: made.append(timeout))
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_agents(stage.HostDecision(clock=lambda: clock[0]), slow(), in_writer=True)
        self.assertEqual((made, motet.calls), ([], []))

    def test_a_last_body_read_past_the_deadline_is_refused_before_verification(self):
        motet, clock, checked = self.motet(), [0.0], []
        real_read, real_matches = http.client.HTTPResponse.read1, stage._matches

        def read1(reply, *args):
            piece = real_read(reply, *args)
            if reply.headers.get(HEADERS[-1]):
                clock[0] += 0.25                        # the stage answer's last read ends past the deadline
            return piece

        def matches(*args):
            checked.append(args)
            return real_matches(*args)
        with patch.object(http.client.HTTPResponse, 'read1', read1), patch.object(stage, '_matches', matches):
            with self.assertRaises(stage.HostNotAnswering):
                self.client(motet.server_address[1]).stage_agents(stage.HostDecision(clock=lambda: clock[0]), [ONE])
        self.assertEqual(len(checked), 1)               # the server proof only: the late answer was never verified

    def test_a_cached_closed_proof_past_10_ms_at_the_final_check_is_never_closed(self):
        for then in (0.050, -0.005):                    # a pause past 10 ms, or a clock gone back
            clock = [0.0]
            presence = stage.Presence(clock=lambda: clock[0])
            client = self.client(free_port(), presence=presence)
            self.assertEqual(client.stage_agents(stage.HostDecision(), [ONE])['source'], 'native')   # proof at 0
            real = presence.closed

            def paused(*args):
                answer = real(*args)                    # the cached proof, chosen at 1 ms
                clock[0] = then                         # then the clock moves before the call's final check
                return answer
            clock[0] = 0.001
            presence.closed = paused
            with self.subTest(then=then), self.assertRaises(stage.HostNotAnswering):
                client.stage_agents(stage.HostDecision(), [ONE])

    def test_connect_gets_only_what_the_presence_check_left(self):
        motet, clock, timeouts = self.motet(), [0.0], []
        port, real_close = motet.server_address[1], storage.close_lock

        def close_lock(fd):
            real_close(fd)
            clock[0] += 0.15                            # the open check took 150 ms of the call's 200
        client = self.client(port, connection=lambda timeout: timeouts.append(timeout) or http.client.HTTPConnection(
            '127.0.0.1', port, timeout=timeout))
        with patch.object(storage, 'close_lock', close_lock):
            self.assertEqual(client.stage_agents(stage.HostDecision(clock=lambda: clock[0]), [ONE])['source'], 'host')
        self.assertEqual(len(timeouts), 1)
        self.assertAlmostEqual(timeouts[0], 0.05)


class Answering:
    """A presence check with a fixed answer; ``closed=None`` raises from the check itself."""

    def __init__(self, closed):
        self.answer, self.clock = closed, lambda: 0.0

    def closed(self, state, port):
        if self.answer is None:
            raise OSError('fictional presence failure')
        if self.answer == 'limit':
            raise stage.HostNotAnswering()              # the process-wide limit
        return self.answer, 0.0


class Lasting(State, unittest.TestCase):
    """A lasting "not answering" (cut C, section 2 as corrected): the client's own clock, read at status time."""

    def stage(self, closed=False):
        clock = [0.0]
        failing = lambda timeout: (_ for _ in ()).throw(OSError('fictional connection failure'))
        client = stage.HostStage(self.state, free_port(), presence=Answering(closed), connection=failing,
                                 log=self.logged.append, clock=lambda: clock[0])
        return client, clock

    def fail(self, client, clock, *times):
        for clock[0] in times:
            with self.assertRaises(stage.HostNotAnswering):
                client.stage_agents(stage.HostDecision(), [ONE])

    def test_a_minute_of_counted_failures_is_lasting_and_59_seconds_is_not(self):
        client, clock = self.stage()
        self.fail(client, clock, 0.0, 30.0, 59.0)
        self.assertFalse(client.lasting())
        self.fail(client, clock, 60.0)
        self.assertTrue(client.lasting())               # exactly 60 s
        self.fail(client, clock, 61.0)
        self.assertTrue(client.lasting())
        clock[0] = 120.999
        self.assertTrue(client.lasting())               # the latest under a minute ago
        clock[0] = 121.0
        self.assertFalse(client.lasting())              # a quiet minute clears it with no call

    def test_after_a_quiet_minute_a_fresh_failure_is_not_lasting_until_its_own_minute(self):
        client, clock = self.stage()
        self.fail(client, clock, 0.0, 61.0)             # lasting at 61, nobody reads the status
        self.fail(client, clock, 130.0)                 # 69 s after the latest: a new streak
        self.assertFalse(client.lasting())
        self.fail(client, clock, 189.0)
        self.assertFalse(client.lasting())
        self.fail(client, clock, 190.0)
        self.assertTrue(client.lasting())

    def test_a_clean_answer_a_switched_motet_and_a_restart_each_clear_it(self):
        # Each recovery starts from a live, lasting streak (correction MEDIUM 6): failures under a minute apart.
        client, clock = self.stage()
        self.fail(client, clock, 0.0, 30.0, 61.0)
        self.assertTrue(client.lasting())
        client.presence.answer = True                   # a clean "closed"
        self.assertEqual(client.stage_agents(stage.HostDecision(), [ONE])['source'], 'native')
        self.assertFalse(client.lasting())
        client.presence.answer = False
        self.fail(client, clock, 100.0, 130.0, 161.0)
        self.assertTrue(client.lasting())
        decision = stage.HostDecision()
        decision.record('host', str(uuid.uuid4()), {})  # this decision already heard one Motet start
        client.presence.answer = True
        with self.assertRaises(stage.HostSwitched):
            client.stage_agents(decision, [ONE])
        self.assertFalse(client.lasting())
        client.presence.answer = False
        self.fail(client, clock, 200.0, 230.0, 261.0)
        self.assertTrue(client.lasting())
        self.assertFalse(self.stage()[0].lasting())     # a new client, as after a restart
        motet = self.motet()
        answering = stage.HostStage(self.state, motet.server_address[1], presence=stage.Presence(),
                                    log=self.logged.append, clock=lambda: clock[0])
        answering._first, answering._latest = 200.0, 261.0
        self.assertTrue(answering.lasting())
        self.assertEqual(answering.stage_agents(stage.HostDecision(), [ONE])['source'], 'host')
        self.assertFalse(answering.lasting())           # a clean answer from Motet

    def test_what_asked_motet_nothing_starts_no_streak(self):
        cases = {
            'the process-wide limit': lambda client: client.stage_agents(stage.HostDecision(), [ONE]),
            'a presence check that raises': lambda client: client.stage_agents(stage.HostDecision(), [ONE]),
            'a decision spent on entry': lambda client: client.stage_agents(spent(), [ONE]),
            'a second call inside a writer': lambda client: client.stage_agents(written(), [ONE], in_writer=True),
            'a decision from another thread': lambda client: elsewhere(client),
            'a late closed answer': lambda client: client.stage_agents(late(), [ONE]),
        }
        presences = {'the process-wide limit': 'limit', 'a presence check that raises': None, 'a late closed answer': True}

        def spent():
            times = iter([0.0] + [5.0] * 10)
            return stage.HostDecision(clock=lambda: next(times))

        def written():
            decision = stage.HostDecision()
            decision.writer_calls = 1
            return decision

        def late():
            times = iter([0.0, 0.0] + [5.0] * 10)       # made, the call's start, then past its deadline
            return stage.HostDecision(clock=lambda: next(times))

        def elsewhere(client):
            made, errors = [], []
            thread = threading.Thread(target=lambda: made.append(stage.HostDecision(log=lambda text: None)))
            thread.start()
            thread.join(5)
            return client.stage_agents(made[0], [ONE])
        for name, call in cases.items():
            with self.subTest(case=name):
                client, clock = self.stage(presences.get(name, False))
                for clock[0] in (0.0, 61.0):
                    with self.assertRaises(stage.HostNotAnswering):
                        call(client)
                self.assertEqual((client._first, client.lasting()), (None, False))
        client, clock = self.stage(True)                # a stale closed proof: the presence clock moves on
        client.presence.clock = lambda: 1.0
        for clock[0] in (0.0, 61.0):
            with self.assertRaises(stage.HostNotAnswering):
                client.stage_agents(stage.HostDecision(), [ONE])
        self.assertEqual((client._first, client.lasting()), (None, False))


class WriterAnswer(State, unittest.TestCase):
    """One stage answer per writer transaction (ruling cut-c-1, point 3, as amended by its second opinion)."""

    def test_later_reads_in_the_writer_are_served_from_its_one_answer(self):
        motet = self.motet()
        client, decision = self.client(motet.server_address[1]), stage.HostDecision()
        first = client.stage_agents(decision, [ONE, GONE], in_writer=True)
        calls = list(motet.calls)
        self.assertEqual(client.stage_agents(decision, [ONE], in_writer=True), first)
        self.assertEqual(client.stage_agents(decision, [GONE], in_writer=True)['rows'], {})   # asked, and absent
        other = 'c:' + str(uuid.UUID(int=0xabc7))
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_agents(decision, [ONE, other], in_writer=True)                  # never asked for
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_readiness(decision, [TWO], in_writer=True)                      # another read kind
        self.assertEqual(motet.calls, calls)            # no call after the first
        self.assertEqual(client.stage_agents(stage.HostDecision(), [other])['source'], 'host')   # a new decision asks

    def test_a_kept_closed_answer_is_served_only_while_its_proof_is_under_10_ms(self):
        clock = [0.0]
        presence = stage.Presence(clock=lambda: clock[0])
        client, decision = self.client(free_port(), presence=presence), stage.HostDecision()
        self.assertEqual(client.stage_agents(decision, [ONE], in_writer=True)['source'], 'native')
        clock[0] = 0.009
        self.assertEqual(client.stage_agents(decision, [ONE], in_writer=True)['source'], 'native')
        clock[0] = 0.010
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_agents(decision, [ONE], in_writer=True)


class Threads(State, unittest.TestCase):
    def test_a_decision_used_from_another_thread_is_refused_before_anything(self):
        motet, logged, made, errors = self.motet(), [], [], []
        decision = stage.HostDecision(site='fictional site', log=logged.append)
        port = motet.server_address[1]
        client = self.client(port, connection=lambda timeout: made.append(timeout))

        def other():
            for in_writer in (True, False, True):
                try:
                    client.stage_agents(decision, [ONE], in_writer=in_writer)
                except stage.HostNotAnswering as error:
                    errors.append(type(error))
            try:
                decision.record('host', motet.boot, {})
            except stage.HostNotAnswering as error:
                errors.append(type(error))
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(5)
        self.assertEqual(errors, [stage.DecisionThreadError] * 4)
        self.assertEqual((made, decision.writer_calls, decision.source, decision.boot, motet.calls),
                         ([], 0, None, None, []))
        self.assertEqual(logged, [stage.THREAD_ERROR % 'fictional site'])   # a programming error, said once
        self.assertTrue(issubclass(stage.DecisionThreadError, stage.HostNotAnswering))
        self.assertEqual(self.client(port).stage_agents(decision, [ONE])['source'], 'host')   # its own thread

    def test_the_in_process_providers_keep_the_same_thread_rule(self):
        called, errors = [], []
        provider = stage.InProcessStage(lambda: called.append(1) or self.rows, lambda: called.append(1) or {})
        decision = stage.HostDecision(site='fictional site', log=lambda text: None)

        def other():
            for read in (provider.stage_agents, provider.stage_readiness):
                try:
                    read(decision, [ONE])
                except stage.HostNotAnswering as error:
                    errors.append(type(error))
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(5)
        self.assertEqual((errors, called), ([stage.DecisionThreadError] * 2, []))
        self.assertEqual(provider.stage_agents(decision, [ONE])['source'], 'host')


class Switched(State, unittest.TestCase):
    def test_a_second_boot_closed_after_open_and_open_after_closed(self):
        motet = self.motet('new_boot_each_call')
        client, decision = self.client(motet.server_address[1]), stage.HostDecision()
        client.stage_agents(decision, [ONE])
        with self.assertRaises(stage.HostSwitched):
            client.stage_agents(decision, [ONE])
        steady = self.motet()
        decision = stage.HostDecision()
        self.client(steady.server_address[1]).stage_agents(decision, [ONE])
        with self.assertRaises(stage.HostSwitched):
            self.client(free_port()).stage_agents(decision, [ONE])
        decision = stage.HostDecision()
        self.client(free_port()).stage_agents(decision, [ONE])
        with self.assertRaises(stage.HostSwitched):
            self.client(steady.server_address[1]).stage_agents(decision, [ONE])


class Providers(State, unittest.TestCase):
    def test_today_s_in_process_providers_have_the_same_shape_and_pass_failures_out_unchanged(self):
        live = {TWO: self.rows[TWO]}
        provider, clock = stage.InProcessStage(lambda: self.rows, lambda: live), [0.0]
        decision = stage.HostDecision(clock=lambda: clock[0])
        clock[0] = 99.0                                     # spent: the in-process read never consults it
        # Today's rows as the base read them: whole, absent stays absent (correction H1).
        self.assertEqual(provider.stage_agents(decision, [ONE, GONE], in_writer=True), {
            'source': 'host', 'boot': None, 'rows': {ONE: self.rows[ONE]}})
        self.assertIsNot(provider.stage_agents(decision, [ONE])['rows'][ONE], self.rows[ONE])   # a copy
        self.assertEqual(provider.stage_readiness(decision, [TWO])['rows'], {TWO: self.rows[TWO]})
        self.assertEqual(stage.InProcessStage(lambda: None, lambda: {}).stage_agents(decision, [ONE])['rows'], {})
        # A present row that is not a dict stays present, with empty facts, as the base's sites read it.
        odd = stage.InProcessStage(lambda: {ONE: None, TWO: 'fictional'}, None)
        self.assertEqual(odd.stage_agents(decision, [ONE, TWO, GONE])['rows'], {ONE: {}, TWO: {}})

        def failing():
            raise OSError('fictional provider failure')

        def ids():
            yield ONE
            raise OSError('fictional failure reading the IDs')
        # A pass-through: whatever today's provider raises passes out unchanged (ruling cut-c-1, point 1).
        for read, kind in ((lambda: stage.InProcessStage(failing, failing).stage_agents(decision, [ONE]), OSError),
                           (lambda: stage.InProcessStage(lambda: 1 / 0, failing).stage_agents(decision, [ONE]),
                            ZeroDivisionError),
                           (lambda: provider.stage_readiness(decision, ids()), OSError)):
            with self.assertRaises(kind) as caught:
                read()
            self.assertNotIsInstance(caught.exception, stage.HostNotAnswering)

    def test_no_reader_writes_into_an_answer_and_each_is_really_reached(self):
        motet = self.motet()
        self.rows[ONE].update(observed=False, sub=False, how='reported', via='desk',
                              parent='c:' + str(uuid.UUID(int=0xabc9)))
        answer = self.client(motet.server_address[1]).stage_agents(stage.HostDecision(), [ONE])
        frozen = copy.deepcopy(answer)
        item, reached = answer['rows'][ONE], []
        real = claude_delivery.within_project

        def within(cwd, root):
            reached.append((cwd, root))
            return real(cwd, root)
        with patch.object(claude_delivery, 'within_project', within):
            self.assertTrue(recorded_parent(item))
            self.assertTrue(local_parent(ONE, item))
            self.assertTrue(eligible(ONE, item))
            mod = ClaudeMod.__new__(ClaudeMod)          # the veto's own attributes only, no store
            mod.room_snapshot, mod.stage, mod._scopes = (lambda: answer['rows']), None, threading.local()
            self.assertFalse(mod.room_veto(ONE, self.project))
        self.assertEqual(reached, [(self.project, self.project)])
        self.assertEqual(answer, frozen)


class RealReaders(State, unittest.TestCase):
    """Registration and the attachment recheck run on the row the client returned, in a real ClaudeMod over an
    in-memory store."""

    def test_registration_and_the_attachment_recheck_use_the_returned_row(self):
        native = str(uuid.UUID(int=0xabc1))
        self.rows[ONE].update(observed=False, sub=False, how='launched', via='desk')
        answer = self.client(self.motet().server_address[1]).stage_agents(stage.HostDecision(), [ONE])
        frozen, agents = copy.deepcopy(answer), answer['rows']
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        peer_bridge.shared_schema(db)
        mount = []
        attachments = SimpleNamespace(mount=lambda: mount[0] if mount else None, bind=mount.append,
                                      busy=lambda agent: False)
        store = SimpleNamespace(db=db, lock=threading.RLock(), requests=SimpleNamespace(rows=lambda: [], put=None, mode='shared'),
                                worker_failed=False, attachments=attachments,
                                reservation=SimpleNamespace(host_scope=nullcontext))
        mod = ClaudeMod(store)
        setup = mod.setup_code(1234, peer_receive=True)
        grant = mod.call('setup', dict(code=setup['pair_code']), port=1234)
        data = dict(native_id=native, project=self.project, client_id=str(uuid.uuid4()), connection_seq=1,
                    peer_protocol=1, lifecycle_protocol=2, peer_envelope_limit=100000, reply_notice_protocol=1,
                    release_protocol=1)
        registered = mod.call('register', data, grant['grant'], agents=agents)
        entry = mod.get(registered['enrollment_id'])
        self.assertEqual((entry['agent'], entry['project']), (ONE, self.project))
        self.assertEqual(mod.attachment_entry(ONE, agents[ONE]), entry)          # the recheck, on the returned row
        moved = dict(agents[ONE], cwd=os.path.join(self.project, 'elsewhere'))
        self.assertIsNone(mod.attachment_entry(ONE, moved))                     # it reads the row's folder
        self.assertEqual(answer, frozen)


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
    """The fields the client asks for are exactly those today's checks read (G7), registration and the
    attachment recheck included."""

    def test_the_agent_fields_are_what_the_checks_read(self):
        path = ROOT / 'duplum' / 'src' / 'duplum' / 'claude_delivery.py'
        found = reads(path, {'item'}, (*AGENT_READERS, 'register', 'attachment_claim_entry'))
        found |= reads(path, set(), ('room_veto',), containers={'current'})
        self.assertEqual(found, set(stage.AGENT_FIELDS))

    def test_the_readiness_fields_are_what_the_directory_entry_reads(self):
        found = reads(ROOT / 'duplum' / 'src' / 'duplum' / 'chat_directory.py', {'facts'},
                      ('_entry', '_antigravity_entry'))
        self.assertEqual(found, set(stage.READINESS_FIELDS))


if __name__ == '__main__':
    unittest.main()
