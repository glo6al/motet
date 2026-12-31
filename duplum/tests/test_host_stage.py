"""The bridge's client for Motet's stage (D1.2, cut B): closed, open and not answering, on every platform.

A fake Motet built from the same signing helpers, on loopback only; synthetic state folders; each child process is
started and ended through its handle, with a bounded wait.
"""
import copy
import http.client
import http.server
import json
import os
from pathlib import Path
import secrets
import socket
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
from duplum.chat_directory import DirectoryError
from duplum.claude_delivery import ClaudeMod, eligible, local_parent, recorded_parent
from duplum.claude_receipts import ModError
from duplum.peer_bridge import digest
from duplum.service_owner import HEADERS

SRC = str(Path(stage.__file__).resolve().parents[1])
HOLDER = ('import sys; sys.path.insert(0, sys.argv[1]); from duplum import private_storage as s\n'
          'fd = s.open_lock_file(sys.argv[2]); assert s.try_lock(fd); print("held", flush=True); sys.stdin.read()')


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class FakeMotet(http.server.ThreadingHTTPServer):
    """Answers as Motet's stage route does; ``behaviour`` bends one part of it."""
    daemon_threads = True

    def __init__(self, credential, stage_rows, behaviour='ok'):
        self.credential, self.rows, self.behaviour = credential, stage_rows, behaviour
        self.boot, self.calls = str(uuid.uuid4()), []
        super().__init__(('127.0.0.1', 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def reply(self, status, body, extra=()):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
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
            nonce = json.loads(raw)['nonce']
            protocol = stage.PROTOCOL + 1 if behaviour == 'wrong_protocol' else stage.PROTOCOL
            proof = stage.signed(key, 'server', port, nonce, motet.boot, protocol)
            if behaviour == 'origin_in_proof':          # signed over a records origin as well
                proof = stage.signed(key, 'server', port, nonce, motet.boot, 0, protocol)
            if behaviour == 'bad_proof':
                proof = proof[::-1]
            self.nonce = nonce
            fields = dict(boot=motet.boot, protocol=protocol, proof=proof)
            if behaviour == 'origin_field':
                fields['origin'] = 0
            return self.reply(200, stage._encode(fields))
        body = json.loads(raw)
        rows = stage.narrow(motet.rows, body['ids'], stage.READS[route])
        if behaviour == 'extra_field':
            rows = {item: dict(row, extra=1) for item, row in rows.items()}
        if behaviour == 'big':
            rows = {item: dict(row, cwd='x' * 200) for item, row in rows.items()}
        wire = stage._encode({'boot': motet.boot, 'rows': rows})
        signature = stage.signed(key, 'response', port, motet.boot, self.nonce, 200, digest(wire))
        if behaviour == 'bad_signature':
            signature = signature[::-1]
        if behaviour == 'new_boot_each_call':
            motet.boot = str(uuid.uuid4())
        self.close_connection = True
        return self.reply(200, wire, ((HEADERS[-1], signature),))


class State:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = os.path.realpath(temp.name)
        storage.make_private_folder(os.path.join(self.state, 'duplum'))
        self.credential = self.publish()
        self.rows = {'c:one': dict(runtime='Claude', cwd='/fictional/project', name='Fictional Orchard', soft=False),
                     'x:two': dict(capability='reachable', reason='', readiness_cause='ready', unread='dropped')}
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
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.addCleanup(stop)
        return server

    def client(self, port, **kwargs):
        kwargs.setdefault('probe', stage.PresenceProbe(self.state))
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
        return self.client(port, **kwargs).stage_agents(stage.HostDecision(), ['c:one'])

    def test_an_answer_from_motet_is_the_host_s_narrowed_rows(self):
        motet = self.motet()
        answer = self.read(motet.server_address[1])
        self.assertEqual(answer, {'source': 'host', 'boot': motet.boot, 'rows': {
            'c:one': {'runtime': 'Claude', 'cwd': '/fictional/project', 'soft': False}}})
        answer = self.client(motet.server_address[1]).stage_readiness(stage.HostDecision(), ['x:two', 'c:gone'])
        self.assertEqual(answer['rows'], {'x:two': dict(capability='reachable', reason='', readiness_cause='ready')})

    def test_closed_is_a_refused_connection_with_the_presence_lock_free(self):
        port = free_port()
        started = time.monotonic()
        answer = self.read(port)
        self.assertEqual(answer, {'source': 'native', 'boot': None, 'rows': {}},
                         'refused after %.3f s' % (time.monotonic() - started))
        self.assertTrue(os.path.exists(self.presence()))   # an absent file was made, privately, to be probed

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
                          'bad_signature', 'extra_field',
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

    def test_the_new_types_are_never_refusals(self):
        self.assertEqual(stage.HostNotAnswering.__mro__[1:], (Exception, BaseException, object))
        self.assertTrue(issubclass(stage.HostSwitched, stage.HostNotAnswering))
        for refusal in (DirectoryError, ModError):
            self.assertFalse(issubclass(stage.HostNotAnswering, refusal))


class Presence(State, unittest.TestCase):
    """G2 on every hosted platform."""

    def fresh(self):
        return stage.PresenceProbe(self.state).free()

    def test_held_released_and_a_killed_holder(self):
        child = self.holder()
        self.assertFalse(self.fresh())
        child.stdin.close()
        child.wait(10)
        self.assertTrue(self.fresh())
        child = self.holder()
        self.assertFalse(self.fresh())
        child.kill()
        child.wait(10)
        # The system lets a killed holder's lock go as the process ends; Windows may take a moment longer.
        deadline = time.monotonic() + 2
        while not self.fresh() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.fresh())

    def test_a_probe_never_disturbs_the_holder(self):
        self.holder()
        for _ in range(20):
            self.assertFalse(self.fresh())
        fd = storage.open_lock_file(self.presence())
        try:
            self.assertFalse(storage.try_lock(fd))
        finally:
            storage.close_lock(fd)

    def test_at_most_once_a_second_with_jitter_reusing_the_last_answer(self):
        clock, jitter, made = [0.0], [0.5], []
        probe = stage.PresenceProbe(self.state, clock=lambda: clock[0], jitter=lambda: jitter[0])
        real = probe._probe
        probe._probe = lambda: made.append(clock[0]) or real()
        fd = self.hold_here()
        self.assertFalse(probe.free())
        storage.close_lock(fd)
        for clock[0] in (0.5, 1.0, 1.049):
            self.assertFalse(probe.free())          # reused: the lock was let go at 0.0; next probe at 1.05
        jitter[0], clock[0] = 0.0, 1.05
        self.assertTrue(probe.free())               # next probe at 2.05
        jitter[0], clock[0] = 1.0, 2.049
        probe.free()
        clock[0] = 2.05
        probe.free()                                # next probe at 3.15
        clock[0] = 3.149
        probe.free()
        clock[0] = 3.15
        probe.free()
        self.assertEqual(made, [0.0, 1.05, 2.05, 3.15])

    def test_one_probe_per_process_and_folder(self):
        self.assertIs(stage.presence_probe(self.state), stage.presence_probe(self.state + os.sep))


class Limits(State, unittest.TestCase):
    def test_each_call_and_each_decision_has_its_limit(self):
        clock = [0.0]
        decision = stage.HostDecision(clock=lambda: clock[0])
        self.assertEqual(decision.budget(False), 0.2)
        clock[0] = 0.9
        self.assertAlmostEqual(decision.budget(False), 0.1)
        clock[0] = 1.0
        with self.assertRaises(stage.HostNotAnswering):
            decision.budget(False)

    def test_inside_a_writer_one_call_of_100_ms_and_a_second_is_refused_without_calling(self):
        motet, timeouts = self.motet(), []
        port = motet.server_address[1]
        connect = lambda timeout: timeouts.append(timeout) or http.client.HTTPConnection('127.0.0.1', port,
                                                                                         timeout=timeout)
        client, decision = self.client(port, connection=connect), stage.HostDecision()
        self.assertEqual(client.stage_agents(decision, ['c:one'], in_writer=True)['source'], 'host')
        self.assertEqual(timeouts, [0.1])
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_readiness(decision, ['x:two'], in_writer=True)
        self.assertEqual(timeouts, [0.1])
        self.assertEqual(client.stage_readiness(decision, ['x:two'])['source'], 'host')
        self.assertEqual(timeouts, [0.1, 0.2])

    def test_a_spent_decision_is_not_answering_without_calling(self):
        clock, made = [0.0], []
        decision = stage.HostDecision(clock=lambda: clock[0])
        client = self.client(1, connection=lambda timeout: made.append(timeout))
        clock[0] = 1.5
        with self.assertRaises(stage.HostNotAnswering):
            client.stage_agents(decision, ['c:one'])
        self.assertEqual(made, [])


class Switched(State, unittest.TestCase):
    def test_a_second_boot_closed_after_open_and_open_after_closed(self):
        motet = self.motet('new_boot_each_call')
        client, decision = self.client(motet.server_address[1]), stage.HostDecision()
        client.stage_agents(decision, ['c:one'])
        with self.assertRaises(stage.HostSwitched):
            client.stage_agents(decision, ['c:one'])
        steady = self.motet()
        decision = stage.HostDecision()
        self.client(steady.server_address[1]).stage_agents(decision, ['c:one'])
        with self.assertRaises(stage.HostSwitched):
            self.client(free_port()).stage_agents(decision, ['c:one'])
        decision = stage.HostDecision()
        self.client(free_port()).stage_agents(decision, ['c:one'])
        with self.assertRaises(stage.HostSwitched):
            self.client(steady.server_address[1]).stage_agents(decision, ['c:one'])


class Providers(State, unittest.TestCase):
    def test_today_s_in_process_providers_have_the_same_shape_and_never_raise(self):
        live = {'x:two': self.rows['x:two']}
        provider = stage.InProcessStage(lambda: self.rows, lambda: live)
        decision = stage.HostDecision(clock=lambda: 99.0)       # spent: the in-process read never consults it
        self.assertEqual(provider.stage_agents(decision, ['c:one', 'c:gone'], in_writer=True), {
            'source': 'host', 'boot': None,
            'rows': {'c:one': {'runtime': 'Claude', 'cwd': '/fictional/project', 'soft': False}}})
        self.assertEqual(provider.stage_readiness(decision, ['x:two'])['rows'],
                         {'x:two': dict(capability='reachable', reason='', readiness_cause='ready')})
        self.assertEqual(stage.InProcessStage(lambda: None, lambda: {}).stage_agents(decision, ['c:one'])['rows'], {})

    def test_no_reader_writes_into_an_answer(self):
        motet = self.motet()
        self.rows['c:one'].update(observed=False, sub=False, how='launched', via='desk', parent='c:' + 'f' * 8)
        answer = self.client(motet.server_address[1]).stage_agents(stage.HostDecision(), ['c:one'])
        frozen = copy.deepcopy(answer)
        item = answer['rows']['c:one']
        for read in (lambda: recorded_parent(item), lambda: local_parent('c:one', item),
                     lambda: eligible('c:one', item),
                     lambda: ClaudeMod.room_veto(SimpleNamespace(room_snapshot=lambda: answer['rows']), 'c:one',
                                                 '/fictional/project')):
            read()
            self.assertEqual(answer, frozen)


if __name__ == '__main__':
    unittest.main()
