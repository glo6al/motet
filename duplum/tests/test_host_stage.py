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
        kwargs.setdefault('presence', stage.Presence(self.state, port))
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

    def test_a_failure_letting_the_lock_go_is_not_answering_and_a_failed_close_changes_nothing(self):
        real = storage.close_lock

        def failing(fd):
            real(fd)
            raise OSError('fictional release failure')
        with patch.object(storage, 'close_lock', failing):
            with self.assertRaises(stage.HostNotAnswering):
                self.read(free_port())

        class Closing(http.client.HTTPConnection):
            def close(self):
                super().close()
                raise OSError('fictional close failure')
        motet = self.motet()
        port = motet.server_address[1]
        answer = self.read(port, connection=lambda timeout: Closing('127.0.0.1', port, timeout=timeout))
        self.assertEqual(answer['source'], 'host')

    def test_the_new_types_are_never_refusals(self):
        self.assertEqual(stage.HostNotAnswering.__mro__[1:], (Exception, BaseException, object))
        self.assertTrue(issubclass(stage.HostSwitched, stage.HostNotAnswering))
        for refusal in (DirectoryError, ModError):
            self.assertFalse(issubclass(stage.HostNotAnswering, refusal))


class Presence(State, unittest.TestCase):
    """The closed check (ruling 2) and G2, on every hosted platform."""

    def closed(self, port=None):
        return stage.Presence(self.state, port or free_port()).closed()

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
            self.assertTrue(stage.Presence(self.state, port).closed())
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

    def test_closed_is_reused_under_10_ms_and_open_up_to_1_s(self):
        clock, made = [0.0], []
        presence = stage.Presence(self.state, free_port(), clock=lambda: clock[0])
        real = presence._check
        presence._check = lambda: made.append(clock[0]) or real()
        self.assertTrue(presence.closed())
        clock[0] = 0.0099
        presence.closed()
        clock[0] = 0.010
        presence.closed()
        self.assertEqual(made, [0.0, 0.010])
        fd = self.hold_here()
        clock[0] = 0.020
        self.assertFalse(presence.closed())
        storage.close_lock(fd)
        for clock[0] in (0.5, 1.0199):
            self.assertFalse(presence.closed())             # a reused "open" only makes the bridge ask Motet
        clock[0] = 1.020
        self.assertTrue(presence.closed())
        self.assertEqual(made, [0.0, 0.010, 0.020, 1.020])

    def test_one_check_per_process_folder_and_port(self):
        self.assertIs(stage.presence_for(self.state, 1), stage.presence_for(self.state + os.sep, 1))
        self.assertIsNot(stage.presence_for(self.state, 1), stage.presence_for(self.state, 2))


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
