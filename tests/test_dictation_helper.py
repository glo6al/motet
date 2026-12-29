"""Optional helper boundary and in-memory sessions; no native runtime or microphone."""
import base64
import hashlib
from email.message import Message
import http.client
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from integrations.dictation.helper import HelperHandler, HelperServer, main, probe
from dictation_auth import HEADER_NAMES, REQUEST_CAPACITY, request_headers, sign, wire_json
from integrations.dictation.service import COMMAND_WAIT_SECONDS, DictationService, ServiceError
from integrations.dictation.state import PrivateState, StateError


class Engine:
    load_ms = 1
    ready = True

    def __init__(self):
        self.calls = []
        self.epoch = 1
        self.failure = False
        self.closed = False

    def start(self):
        pass

    def call(self, action, **payload):
        self.calls.append((action, payload))
        if self.failure:
            raise RuntimeError('fictional private diagnostic must not escape')
        events = []
        if action == 'start':
            self.epoch = 1
        if action == 'reset':
            self.epoch += 1
            events = [{'type': 'line', 'epoch': self.epoch - 1, 'lineId': 'old',
                       'text': 'retired text', 'complete': True}]
        if action in ('audio', 'stop'):
            events = [{'type': 'line', 'epoch': self.epoch, 'lineId': 'line-1',
                       'text': 'A local draft.', 'complete': action == 'stop', 'decodeMs': 1}]
        return {'epoch': self.epoch, 'events': events, 'commandMs': 1}

    def close(self):
        self.closed = True


class ControlledCommandLock:
    """Observe admission while using a real lock, without a scheduler race.

    A handoff waits for the holder's explicit release acknowledgement before
    forwarding the caller's unchanged acquire arguments. The five-second event
    waits are deadlock watchdogs, not a substitute command-admission budget.
    Without a handoff, a real nonblocking probe models an exhausted budget.
    """
    def __init__(self, lock, waiting=None, released=None):
        self.lock, self.waiting, self.released = lock, waiting, released
        self.attempts = []
        self.releases = 0

    def acquire(self, blocking=True, timeout=-1):
        self.attempts.append((blocking, timeout, self.lock.locked()))
        if self.waiting is None and len(self.attempts) > 1:
            raise AssertionError('An exhausted admission was retried instead of reported busy')
        if self.waiting is None or not blocking or timeout == 0:
            # The holder remains in place for this probe, so a command that
            # declines to wait cannot accidentally win a release race.
            return self.lock.acquire(blocking=False)
        self.waiting.set()
        if not self.released.wait(5):
            raise AssertionError('The controlled lock holder did not release')
        return self.lock.acquire(blocking, timeout)

    def release(self):
        self.releases += 1
        self.lock.release()


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()
        self.now = 100
        self.service = DictationService(lambda: self.engine, lambda: None, clock=lambda: self.now)
        self.service.load()
        self.service.loading_thread.join(2)
        self.assertEqual(self.service.status()['state'], 'ready')

    def tearDown(self):
        self.service.close()

    def test_partial_final_events_and_exact_audio_level(self):
        session = self.service.start(.25)['sessionId']
        packet = struct.pack('<ff', .5, -.5)
        result = self.service.audio(session, 0, packet)
        self.assertEqual(result['level'], {'peak': .5, 'rms': .5})
        self.assertEqual(base64.b64decode(self.engine.calls[-1][1]['pcm']), packet)
        events = self.service.events(session, 0)['events']
        self.assertFalse(events[-1]['complete'])
        self.service.control(session, 'stop')
        ended = self.service.events(session, events[-1]['id'])
        self.assertTrue(ended['ended'])
        self.assertEqual([event['type'] for event in ended['events']], ['line', 'ended'])
        self.assertTrue(ended['events'][0]['complete'])

    def test_duplicate_start_late_audio_and_wrong_sequence_rejected(self):
        ident = self.service.start(.5)['sessionId']
        for action in (lambda: self.service.start(.25), lambda: self.service.audio(ident, 1, b'\0' * 4)):
            with self.assertRaises(ServiceError) as result:
                action()
            self.assertEqual(result.exception.status, 409)
        self.service.control(ident, 'cancel')
        with self.assertRaises(ServiceError):
            self.service.audio(ident, 0, b'\0' * 4)
        self.assertNotIn('stop', [action for action, _ in self.engine.calls])

    def test_reset_rejects_retired_epoch_and_keeps_audio_sequence(self):
        ident = self.service.start(.25)['sessionId']
        self.service.audio(ident, 0, b'\0' * 4)
        result = self.service.control(ident, 'reset')
        self.assertEqual(result['epoch'], 2)
        self.service.audio(ident, 1, b'\0' * 4)
        events = self.service.events(ident, 0)['events']
        self.assertFalse(any(event.get('text') == 'retired text' for event in events))
        self.assertEqual(events[-1]['epoch'], 2)

    def test_worker_failure_is_generic_and_retires_take(self):
        ident = self.service.start(.25)['sessionId']
        self.engine.failure = True
        with self.assertRaises(ServiceError) as result:
            self.service.control(ident, 'stop')
        self.assertNotIn('private diagnostic', str(result.exception))
        self.assertEqual(self.service.status()['state'], 'failed')
        self.assertTrue(self.engine.closed)
        events = self.service.events(ident, 0)
        self.assertTrue(events['ended'])
        self.assertEqual(events['events'][0]['code'], 'worker_failed')

    def test_pcm_validation_before_runtime(self):
        ident = self.service.start(.25)['sessionId']
        before = len(self.engine.calls)
        for data in (b'', b'x', b'\0' * 64004, struct.pack('<f', float('nan')),
                     struct.pack('<f', float('inf')), struct.pack('<f', 1.1)):
            with self.assertRaises(ServiceError):
                self.service.audio(ident, 0, data)
        self.assertEqual(len(self.engine.calls), before)

    def test_disconnected_take_and_retained_events_expire(self):
        ident = self.service.start(.25)['sessionId']
        self.now += 21
        self.service.expire()
        events = self.service.events(ident, 0)
        self.assertTrue(events['ended'])
        self.assertEqual(events['events'][0]['code'], 'disconnected')
        self.now += 61
        self.service.expire()
        with self.assertRaises(ServiceError):
            self.service.events(ident, 0)

    def test_take_limit_closes_stream(self):
        ident = self.service.start(.25)['sessionId']
        self.now += 181
        with self.assertRaises(ServiceError) as error:
            self.service.audio(ident, 0, b'\0' * 4)
        self.assertEqual(error.exception.code, 'take_limit')
        self.assertTrue(self.service.events(ident, 0)['ended'])

    def test_polling_cannot_extend_take_deadline(self):
        ident = self.service.start(.25)['sessionId']
        self.service.audio(ident, 0, b'\0' * 4)
        self.now += 181
        self.service.events(ident, 0)  # A polling heartbeat refreshes inactivity only.
        self.service.expire()
        self.assertTrue(self.service.events(ident, 0)['ended'])
        self.assertEqual(self.engine.calls[-1][0], 'cancel')

    def test_shutdown_rejects_a_successful_late_native_result(self):
        ident = self.service.start(.25)['sessionId']
        entered, release = threading.Event(), threading.Event()
        original = self.engine.call
        def delayed(action, **payload):
            entered.set()
            self.assertTrue(release.wait(2))
            return original(action, **payload)
        self.engine.call = delayed
        errors = []
        def audio():
            try:
                self.service.audio(ident, 0, b'\0' * 4)
            except ServiceError as exc:
                errors.append(exc.code)
        thread = threading.Thread(target=audio)
        thread.start()
        self.assertTrue(entered.wait(2))
        self.service.close()
        release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, ['ended'])
        self.assertEqual([event['type'] for event in self.service.events(ident, 0)['events']], ['ended'])
        self.assertEqual(self.service.status()['state'], 'not_running')

    def test_event_buffer_has_explicit_loss_signal(self):
        ident = self.service.start(.25)['sessionId']
        for sequence in range(513):
            self.service.audio(ident, sequence, b'\0' * 4)
        self.assertLessEqual(len(self.service.sessions[ident]['events']), 512)
        with self.assertRaises(ServiceError) as error:
            self.service.events(ident, 0)
        self.assertEqual(error.exception.code, 'events_expired')

    def test_command_admission_wait_is_exactly_100_milliseconds(self):
        self.assertEqual(COMMAND_WAIT_SECONDS, .1)

    def test_real_held_lock_refuses_terminal_commands_without_ending_the_take(self):
        # Pin first: a 30-second policy mutant must fail before a real wait.
        self.assertEqual(COMMAND_WAIT_SECONDS, .1)
        for action in ('stop', 'cancel'):
            ident = self.service.start(.25)['sessionId']
            before = list(self.engine.calls)
            command = self.service.command
            outcomes = []
            def control():
                try:
                    outcomes.append(self.service.control(ident, action))
                except BaseException as error:
                    outcomes.append(error)
            # Daemon is a last safety net, not permission to leak: cleanup below
            # must join the worker after releasing the real, unwrapped lock.
            worker = threading.Thread(target=control, name='held-lock-' + action, daemon=True)
            self.assertTrue(command.acquire(blocking=False), 'Start left the command lock held')
            try:
                worker.start()
                # This is a deadlock watchdog, not a 100 ms success margin.
                # The holder cannot release before the refusal is observed.
                worker.join(5)
                self.assertFalse(worker.is_alive(),
                                 action + ' did not refuse the real held lock; command acquire may be unbounded')
                self.assertEqual(len(outcomes), 1)
                error = outcomes[0]
                self.assertIsInstance(error, ServiceError)
                self.assertEqual((error.status, error.code), (409, 'busy'))
                self.assertEqual(self.engine.calls, before)
                self.assertFalse(self.service.sessions[ident]['ended'])
                self.assertEqual(self.service.status()['state'], 'listening')
            finally:
                command.release()
                if worker.ident is not None:
                    worker.join(5)
                self.assertFalse(worker.is_alive(), action + ' worker leaked after the held lock was released')
            self.assertTrue(self.service.control(ident, action)['ended'])
            self.assertEqual(self.service.status()['state'], 'ready')

    def test_concurrent_command_is_rejected_instead_of_queued(self):
        for action in ('stop', 'cancel'):
            with self.subTest(action=action):
                ident = self.service.start(.25)['sessionId']
                original = self.service.command
                lock = ControlledCommandLock(original)
                before = list(self.engine.calls)
                self.service.command = lock
                try:
                    with original:
                        with self.assertRaises(ServiceError) as error:
                            self.service.control(ident, action)
                        self.assertEqual(error.exception.code, 'busy')
                        self.assertEqual(self.engine.calls, before)
                        self.assertIs(self.service.current, self.service.sessions[ident])
                        self.assertFalse(self.service.sessions[ident]['ended'])
                        self.assertEqual(self.service.status()['state'], 'listening')
                    self.assertEqual(len(lock.attempts), 1)
                    blocking, timeout, contended = lock.attempts[0]
                    self.assertTrue(blocking)
                    self.assertEqual(timeout, COMMAND_WAIT_SECONDS)
                    self.assertTrue(type(timeout) in (int, float) and 0 < timeout < float('inf'))
                    self.assertTrue(contended)
                    self.assertEqual(lock.releases, 0, 'A rejected command must not release another holder')
                finally:
                    self.service.command = original
                self.assertTrue(self.service.control(ident, action)['ended'])
                self.assertTrue(self.service.sessions[ident]['ended'])
                self.assertEqual(self.service.status()['state'], 'ready')
                self.assertEqual(self.engine.calls[len(before):], [(action, {})])

    def test_healthy_expiry_never_takes_the_command_lock(self):
        self.service.start(.25)
        original = self.service.command
        class ForbiddenLock:
            def acquire(self, *args, **kwargs):
                raise AssertionError('Healthy expiry competed with an audio command')
        self.service.command = ForbiddenLock()
        try:
            self.service.expire()
        finally:
            self.service.command = original

    def test_brief_housekeeping_contention_does_not_break_a_take(self):
        ident = self.service.start(.25)['sessionId']
        original = self.service.command
        held, waiting, released = threading.Event(), threading.Event(), threading.Event()
        holder_errors = []
        lock = ControlledCommandLock(original, waiting, released)
        def hold():
            try:
                with original:
                    held.set()
                    if not waiting.wait(5):
                        holder_errors.append('The command never attempted admission')
            finally:
                released.set()
        self.service.command = lock
        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(held.wait(5), 'The controlled holder did not acquire the real lock')
            self.assertTrue(self.service.control(ident, 'cancel')['ended'])
            self.assertEqual(len(lock.attempts), 1)
            blocking, timeout, contended = lock.attempts[0]
            self.assertTrue(blocking)
            self.assertEqual(timeout, COMMAND_WAIT_SECONDS)
            self.assertTrue(type(timeout) in (int, float) and 0 < timeout < float('inf'))
            self.assertTrue(contended, 'Admission must begin while the real lock is held')
            self.assertTrue(released.is_set())
            self.assertEqual(lock.releases, 1)
            self.assertEqual([action for action, _ in self.engine.calls], ['start', 'cancel'])
            self.assertEqual(self.service.status()['state'], 'ready')
        finally:
            waiting.set()
            thread.join(5)
            self.service.command = original
        self.assertFalse(thread.is_alive(), 'The controlled holder did not finish')
        self.assertEqual(holder_errors, [])

    def test_failed_worker_reloads_only_on_the_next_explicit_start(self):
        engines = [Engine(), Engine()]
        created = []
        def factory():
            engine = engines[len(created)];created.append(engine);return engine
        service = DictationService(factory, lambda: None)
        try:
            service.load();service.loading_thread.join(2)
            ident = service.start(.25)['sessionId'];engines[0].failure=True
            with self.assertRaises(ServiceError):service.control(ident, 'stop')
            self.assertEqual(service.status()['state'], 'failed');self.assertEqual(len(created),1)
            with self.assertRaises(ServiceError) as caught:service.start(.25)
            self.assertEqual(caught.exception.code, 'loading')
            service.loading_thread.join(2)
            self.assertEqual(service.status()['state'], 'ready');self.assertEqual(len(created),2)
            self.assertTrue(engines[0].closed)
            self.assertNotEqual(service.start(.25)['sessionId'],ident)
        finally:service.close()

    def test_wrong_runtime_version_is_a_setup_state(self):
        class VersionError(Exception):code='runtime_version'
        class WrongEngine(Engine):
            def start(self):raise VersionError()
        service=DictationService(WrongEngine,lambda:None)
        try:
            service.load();service.loading_thread.join(2)
            self.assertEqual((service.status()['state'],service.status()['code']),('not_installed','runtime_version'))
        finally:service.close()

    def test_missing_runtime_status_and_load_do_not_invoke_factory(self):
        factory = mock.Mock(side_effect=AssertionError('optional runtime was started'))
        service = DictationService(factory, lambda: 'dependency_missing')
        service.load()
        service.loading_thread.join(2)
        self.assertEqual(service.status()['state'], 'not_installed')
        factory.assert_not_called()
        service.close()


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()
        self.service = DictationService(lambda: self.engine, lambda: None)
        self.service.load()
        self.service.loading_thread.join(2)
        self.key = 'a' * 64  # Fictional capability, never loaded from a user's home.
        self.server = HelperServer(0, self.key, self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port
        self.assertNotEqual(self.port, 8793)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, path='/v1/status', data=None, method=None, headers=(), key=True):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        verb = method or ('POST' if data is not None else 'GET')
        connection.putrequest(verb, path, skip_host=True)
        connection.putheader('Host', '127.0.0.1:%d' % self.port)
        if key:
            semantic = dict(headers)
            if data is not None:
                semantic.setdefault('Content-Type', 'application/json')
                semantic.setdefault('Content-Length', str(len(data)))
            proof = request_headers(self.key, self.port, verb, path, data, extra_headers=semantic)
            for name, value in proof.items():
                connection.putheader(name, value)
        if data is not None:
            connection.putheader('Content-Length', str(len(data)))
            connection.putheader('Content-Type', 'application/json')
        for name, value in headers:
            connection.putheader(name, value)
        connection.endheaders(data)
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        self.assertIsNone(response.getheader('Access-Control-Allow-Origin'))
        connection.close()
        return result

    def test_all_routes_need_capability_and_no_read_before_auth(self):
        for path in ('/v1/status', '/v1/start', '/v1/audio', '/v1/events', '/v1/stop', '/v1/cancel', '/v1/reset'):
            self.assertEqual(self.request(path, key=False)[0], 403)
        self.assertEqual(self.engine.calls, [])
        # Announce a body but never send it: auth must reject without waiting for it.
        self.assertEqual(self.request('/v1/start', method='POST', key=False,
                                      headers=[('Content-Length', '64000')])[0], 403)

    def test_duplicate_sensitive_headers_and_hostile_origin(self):
        for header in [('Host', 'localhost:%d' % self.port), ('X-Dictation-Key', self.key),
                       ('Origin', 'https://fictional.invalid'), ('Sec-Fetch-Site', 'cross-site')]:
            self.assertEqual(self.request(headers=[header])[0], 403)
        own = 'http://127.0.0.1:%d' % self.port
        self.assertEqual(self.request(headers=[('Origin', own), ('Origin', own)])[0], 403)
        self.assertEqual(self.request(headers=[('Origin', own)])[0], 200)

    def test_strict_json_routes_and_framing(self):
        for raw in (b'null', b'[]', b'{"intervalSeconds":NaN}', b'{"intervalSeconds":1e999}',
                    b'{"intervalSeconds":.25}', b'{"x":1,"x":2}', b'{"unexpected":1}'):
            self.assertEqual(self.request('/v1/start', raw)[0], 400)
        for path in ('/v1/status?x=1', '/v1/status?', '/v1/%73tatus', 'http://localhost/v1/status', '/v1/status#x'):
            self.assertEqual(self.request(path)[0], 400)
        for headers in ([('Content-Length', '2')], [('Transfer-Encoding', 'chunked')], [('Content-Type', 'text/plain')]):
            self.assertIn(self.request('/v1/start', b'{}', headers=headers)[0], (400, 403))
        self.assertEqual(self.request('/v1/start', b'x' * 4097)[0], 413)

    def test_stop_and_events_flow_without_any_messaging_route(self):
        code, data = self.request('/v1/start', {'intervalSeconds': .25})
        self.assertEqual(code, 200)
        ident = data['sessionId']
        self.assertEqual(self.request('/v1/reset', {'sessionId': ident})[1]['epoch'], 2)
        self.assertEqual(self.request('/v1/stop', {'sessionId': ident})[0], 200)
        code, events = self.request('/v1/events', {'sessionId': ident, 'after': 0})
        self.assertTrue(events['ended'])
        self.assertTrue(any(e.get('complete') for e in events['events']))
        for route in ('/ask', '/send', '/api/start', '/', '/v1/model-download'):
            self.assertEqual(self.request(route)[0], 404)

    def test_get_bodies_and_future_cursors_are_rejected(self):
        self.assertEqual(self.request(headers=[('Content-Length', '1')])[0], 400)
        ident = self.request('/v1/start', {})[1]['sessionId']
        self.assertEqual(self.request('/v1/events', {'sessionId': ident, 'after': 123})[0], 409)

    def signed(self,path,body=None,proof=None,headers=None):
        verb='POST' if body is not None else 'GET'
        extra=dict(headers or {})
        if body is not None:extra.setdefault('Content-Type','application/octet-stream')
        values=request_headers(self.key,self.port,verb,path,body,extra_headers=extra) if proof is None else proof
        connection=http.client.HTTPConnection('127.0.0.1',self.port,timeout=2)
        try:
            connection.request(verb,path,body,{**values,**extra})
            response=connection.getresponse();return response.status,json.loads(response.read())
        finally:connection.close()

    def test_challenge_capacity_matches_proxy_and_saturation_is_retryable(self):
        from dictation_auth import BusyError, REQUEST_CAPACITY
        held = []
        try:
            for _ in range(REQUEST_CAPACITY):
                held.append(self.server.public_slots.acquire(blocking=False))
            self.assertTrue(all(held), 'challenge capacity must cover every proxy request')
            with self.assertRaises(BusyError):
                request_headers(self.key, self.port, 'GET', '/v1/status')
        finally:
            for acquired in held:
                if acquired: self.server.public_slots.release()
        self.assertEqual(self.request()[0], 200)

    def test_probe_authenticated_pool_pressure_is_retryable_busy(self):
        from integrations.dictation import helper
        from dictation_auth import REQUEST_CAPACITY
        from unittest import mock
        for _ in range(REQUEST_CAPACITY): self.server.slots.acquire()
        try:
            with mock.patch.object(helper.PrivateState, 'key', return_value=self.key):
                value = helper.probe('fictional-home', self.port)
            self.assertEqual((value['state'], value['code']), ('busy', 'busy'))
        finally:
            for _ in range(REQUEST_CAPACITY): self.server.slots.release()
        self.assertEqual(self.request()[0], 200)

    def test_slow_headers_have_absolute_deadline_and_cannot_occupy_authenticated_workers(self):
        self.server.HEADER_SECONDS=.25
        slow=[]
        try:
            for _ in range(8):
                connection=socket.create_connection(('127.0.0.1',self.port),timeout=1)
                connection.sendall(b'G');slow.append(connection)
            self.assertEqual(self.request()[0],200)
            for _ in range(6):
                for connection in slow:
                    try:connection.sendall(b'x')
                    except OSError:pass
                time.sleep(.06)
            for connection in slow:
                connection.settimeout(1)
                try:self.assertEqual(connection.recv(1),b'')
                except OSError:pass
            self.assertTrue(self.server.admission_thread.is_alive())
            self.assertEqual(self.request()[0],200)
        finally:
            for connection in slow:connection.close()

    def test_bad_header_bytes_are_contained_per_connection(self):
        from dictation_auth import HEADER_NAMES
        cases=[('/v1/challenge',{'X-Dictation-Client-Nonce':b'\xff'})]
        proof=request_headers(self.key,self.port,'GET','/v1/status')
        for name in HEADER_NAMES:cases.append(('/v1/status',{**proof,name:b'\xff'}))
        for route,headers in cases:
            connection=http.client.HTTPConnection('127.0.0.1',self.port,timeout=2)
            try:
                connection.request('GET',route,headers=headers)
                response=connection.getresponse();self.assertEqual(response.status,403);response.read()
            finally:connection.close()
            self.assertTrue(self.server.admission_thread.is_alive())
            self.assertEqual(self.request()[0],200)

    def test_replay_body_session_and_sequence_tampering_never_reaches_recognition(self):
        proof=request_headers(self.key,self.port,'GET','/v1/status')
        self.assertEqual(self.signed('/v1/status',proof=proof)[0],200)
        self.assertEqual(self.signed('/v1/status',proof=proof)[0],403)
        ident=self.request('/v1/start',{})[1]['sessionId']
        body=b'\0'*16
        base={'Content-Type':'application/octet-stream','X-Dictation-Session':ident,'X-Dictation-Sequence':'0'}
        before=len(self.engine.calls)
        for changes,actual in [({'X-Dictation-Sequence':'1'},body),({'X-Dictation-Session':'f'*48},body),({},struct.pack('<f',.5)*4),({'Content-Type':'application/json'},body)]:
            proof=request_headers(self.key,self.port,'POST','/v1/audio',body,extra_headers=base)
            self.assertEqual(self.signed('/v1/audio',actual,proof,{**base,**changes})[0],403)
        self.assertEqual(len(self.engine.calls),before)

    def test_busy_port_constructor_closes_safely_before_admission_start(self):
        other=DictationService(Engine,lambda:None)
        with self.assertRaises(OSError):HelperServer(self.port,self.key,other)
        self.assertTrue(other.closed)
        self.assertEqual(self.request()[0],200)

    def test_windows_bind_uses_exclusive_authority_instead_of_reuse(self):
        from integrations.dictation import helper
        from unittest import mock
        fake = mock.Mock()
        fake.server_address = ('127.0.0.1', 18879)
        with mock.patch.object(helper, 'WIN', True), \
                mock.patch.object(helper.socket, 'SO_EXCLUSIVEADDRUSE', 12345, create=True), \
                mock.patch.object(helper.TCPServer, 'server_bind') as bind:
            helper.HelperServer.server_bind(fake)
        fake.socket.setsockopt.assert_called_once_with(socket.SOL_SOCKET, 12345, 1)
        bind.assert_called_once_with(fake)
        self.assertEqual(fake.server_port, 18879)

    def test_eight_simultaneous_authenticated_clients_do_not_misreport_credentials(self):
        from concurrent.futures import ThreadPoolExecutor
        from dictation_auth import REQUEST_CAPACITY
        barrier = threading.Barrier(REQUEST_CAPACITY)
        def request():
            barrier.wait(timeout=5)
            return self.request()[0]
        with ThreadPoolExecutor(max_workers=REQUEST_CAPACITY) as workers:
            results = list(workers.map(lambda _: request(), range(REQUEST_CAPACITY)))
        self.assertEqual(results, [200] * REQUEST_CAPACITY)

    def test_core_port_is_refused_before_binding(self):
        with self.assertRaises(ValueError):
            HelperServer(8793, self.key, self.service)


class FixtureClock:
    """Discard deadlines move only when a test moves this clock, so a slow runner cannot reach one by accident."""
    def __init__(self):
        self.now, self.lock = time.monotonic(), threading.Lock()

    def __call__(self):
        with self.lock:
            return self.now

    def advance(self, seconds):
        with self.lock:
            self.now += seconds


class RefusalCloseTests(unittest.TestCase):
    """After a refusal the helper stops sending and discards what still arrives, so the answer is not lost to a reset
    (WinError 10053 on Windows) when the body arrives after it. Assertions read the helper's own outcome counts."""
    request = HttpTests.request
    JSON = {'Content-Type': 'application/json'}

    def setUp(self):
        self.key = 'a' * 64  # Fictional capability, never loaded from a user's home.
        self.server, _ = self.start_server()
        self.port = self.server.server_port

    def start_server(self, **limits):
        service = DictationService(lambda: Engine(), lambda: None)
        service.load(); service.loading_thread.join(2)
        server = HelperServer(0, self.key, service)
        server.clock = FixtureClock()
        for name, value in limits.items():
            setattr(server, name, value)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
        thread.start()
        self.addCleanup(self.stop, server, thread)
        self.assertNotEqual(server.server_port, 8793)
        return server, thread

    def stop(self, server, thread):
        if getattr(server, 'fixture_stopped', False):
            return
        server.fixture_stopped = True
        stopper = threading.Thread(target=server.shutdown, daemon=True)
        stopper.start(); stopper.join(5)
        self.assertFalse(stopper.is_alive(), 'The helper did not stop serving within 5 s.')
        server.server_close(); thread.join(5)
        self.wait_for(lambda: not server.admission_thread.is_alive(), 'The admission thread did not exit within 5 s.', 5)

    def count(self, name, server=None):
        server = server or self.server
        with server.linger_lock:
            return server.linger_counts[name]

    def wait_for(self, check, message, seconds=10):
        give_up = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), give_up, message)
            time.sleep(.005)

    def wait_count(self, name, target, server=None):
        self.wait_for(lambda: self.count(name, server) >= target, 'The helper did not record %s %d within 10 s.' % (name, target))

    def proof(self, method, path, body, extra, key=None, port=None):
        port = port or self.port
        if key is None:
            return request_headers(self.key, port, method, path, body, extra_headers=extra)
        # A proof signed with a fictional wrong key; the product client would already stop at the challenge.
        client = secrets.token_hex(32)
        status, raw = wire_json(port, 'GET', '/v1/challenge', headers={'X-Dictation-Client-Nonce': client})
        self.assertEqual(status, 200)
        nonce, digest = json.loads(raw)['serverNonce'], hashlib.sha256(body or b'').hexdigest()
        lower = {name.lower(): str(value) for name, value in extra.items()}
        semantic = [lower.get('content-type', '').lower().replace(' ', ''), lower.get('content-length', str(len(body or b''))),
                    lower.get('x-dictation-session', ''), lower.get('x-dictation-sequence', '')]
        return dict(zip(HEADER_NAMES, (client, nonce, digest, sign(key, 'request', '127.0.0.1:%d' % port, client, nonce,
                                                                     method, path, digest, *semantic))))

    def head(self, method, path, headers, length=None, port=None):
        lines = ['%s %s HTTP/1.1' % (method, path), 'Host: 127.0.0.1:%d' % (port or self.port)]
        lines += [] if length is None else ['Content-Length: %d' % length]
        return ('\r\n'.join(lines + ['%s: %s' % item for item in headers]) + '\r\n\r\n').encode()

    def signed(self, method, path, body, extra, sent=None, key=None, lines=(), port=None):
        proof = self.proof(method, path, body, extra, key, port)
        return self.head(method, path, [*{**proof, **(extra if sent is None else sent)}.items(), *lines], len(body), port), body

    def unauthenticated(self, length):
        return self.head('POST', '/v1/start', list(self.JSON.items()), length)

    def connect(self, port=None):
        connection = socket.create_connection(('127.0.0.1', port or self.port), timeout=10)
        self.addCleanup(connection.close)
        return connection

    def read_answer(self, connection, seconds=10):
        """Read to the end of stream within an absolute deadline; a reset raises instead of ending cleanly."""
        give_up, answer = time.monotonic() + seconds, b''
        while True:
            left = give_up - time.monotonic()
            self.assertGreater(left, 0, 'The answer did not end within %s s.' % seconds)
            connection.settimeout(left)
            try:
                chunk = connection.recv(65536)
            except socket.timeout:
                self.fail('The answer did not end within %s s.' % seconds)
            if not chunk:
                break
            answer += chunk
        head, _, body = answer.partition(b'\r\n\r\n')
        length = re.search(rb'\r\nContent-Length: ([0-9]+)\r', head + b'\r', re.I)
        self.assertIsNotNone(length, answer[:200])
        self.assertEqual(len(body), int(length.group(1)), answer[:200])
        return answer

    def exchange(self, head, body, split):
        """One request: in one write, or with the body sent only once the helper has refused and waits, unread."""
        lingered, closed, discarded = self.count('lingered'), self.count('peer_closed'), self.count('discarded_bytes')
        connection = self.connect()
        if split:
            connection.sendall(head)
            self.wait_count('lingered', lingered + 1)
            connection.sendall(body)
        else:
            connection.sendall(head + body)
        answer = self.read_answer(connection)
        connection.close()
        self.wait_count('peer_closed', closed + 1)
        self.assertEqual(self.count('lingered') - lingered, 1)
        if split:
            self.assertEqual(self.count('discarded_bytes') - discarded, len(body))
        return re.sub(rb'\r\nDate: [^\r]*', b'', answer)

    def audio(self):
        ident = self.request('/v1/start', {})[1]['sessionId']
        return {'Content-Type': 'application/octet-stream', 'X-Dictation-Session': ident, 'X-Dictation-Sequence': '0'}

    def test_every_refusal_before_the_body_ends_cleanly_when_the_body_comes_late(self):
        audio, packet = self.audio(), b'\0' * 16
        folded = [('X-Fictional-%d' % n, 'a\r\n b') for n in range(50)]
        cases = [
            ('wrong key', 403, lambda: self.signed('POST', '/v1/audio', packet, audio, key='b' * 64)),
            ('changed sequence', 403, lambda: self.signed('POST', '/v1/audio', packet, audio, {**audio, 'X-Dictation-Sequence': '1'})),
            ('changed session', 403, lambda: self.signed('POST', '/v1/audio', packet, audio, {**audio, 'X-Dictation-Session': 'f' * 48})),
            ('changed type', 403, lambda: self.signed('POST', '/v1/audio', packet, audio, {**audio, **self.JSON})),
            ('too large', 413, lambda: self.signed('POST', '/v1/start', b'x' * 4097, self.JSON)),
            ('wrong type', 400, lambda: self.signed('POST', '/v1/start', b'{}', {'Content-Type': 'text/plain'})),
            ('chunked framing', 400, lambda: self.signed('POST', '/v1/start', b'{}', {**self.JSON, 'Transfer-Encoding': 'chunked'})),
            ('unknown route', 404, lambda: self.signed('POST', '/v1/unknown', b'{}', self.JSON)),
            ('noncanonical route', 400, lambda: self.signed('POST', '/v1/start?x=1', b'{}', self.JSON)),
            ('bad address', 400, lambda: self.signed('POST', 'http://[fictional/v1/start', b'{}', self.JSON)),
            ('unknown method', 501, lambda: self.signed('CONNECT', '/v1/start', b'{}', self.JSON)),
            ('too many header lines', 431, lambda: self.signed('POST', '/v1/start', b'{}', self.JSON, lines=folded)),
        ]
        for name, status, build in cases:
            with self.subTest(name):
                together = self.exchange(*build(), split=False)
                self.assertTrue(together.startswith(b'HTTP/1.1 %d ' % status), together[:80])
                self.assertEqual(self.exchange(*build(), split=True), together)
        self.assertEqual(self.count('failed') + self.count('expired') + self.count('refused_full'), 0)

    def test_a_body_stalled_past_the_read_deadline_is_refused_and_its_remainder_discarded(self):
        head, body = self.signed('POST', '/v1/start', b'{"intervalSeconds":0.25}', self.JSON)
        lingered, closed, discarded = self.count('lingered'), self.count('peer_closed'), self.count('discarded_bytes')
        connection = self.connect()
        connection.sendall(head + body[:4])
        self.wait_count('lingered', lingered + 1)  # After the worker's own two-second body deadline.
        connection.sendall(body[4:])
        self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 400 '))
        connection.close()
        self.wait_count('peer_closed', closed + 1)
        self.assertEqual(self.count('discarded_bytes') - discarded, len(body) - 4)

    def test_wrong_key_changed_sequence_and_replay_end_the_same_way(self):
        audio, packet = self.audio(), b'\0' * 16
        events = json.dumps({'sessionId': audio['X-Dictation-Session'], 'after': 0}).encode()
        replay = self.signed('POST', '/v1/events', events, self.JSON)
        connection = self.connect()
        connection.sendall(replay[0] + replay[1])  # The proof's one valid use.
        self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 200 '))
        answers = {
            'wrong key': self.exchange(*self.signed('POST', '/v1/audio', packet, audio, key='b' * 64), split=True),
            'changed sequence': self.exchange(*self.signed('POST', '/v1/audio', packet, audio,
                                                           {**audio, 'X-Dictation-Sequence': '1'}), split=True),
            'replay': self.exchange(*replay, split=True),
        }
        self.assertEqual(len(set(answers.values())), 1, answers)
        self.assertTrue(answers['replay'].startswith(b'HTTP/1.1 403 '))

    def test_a_client_that_closes_its_side_before_the_answer_still_reads_all_of_it(self):
        entered, release = threading.Event(), threading.Event()
        original = HelperHandler.error
        def held(handler, *args):
            entered.set(); release.wait(10)
            return original(handler, *args)
        head, body = self.signed('POST', '/v1/unknown', b'{}', self.JSON)
        closed = self.count('peer_closed')
        with mock.patch.object(HelperHandler, 'error', held):
            try:
                connection = self.connect()
                connection.sendall(head + body)
                self.assertTrue(entered.wait(10), 'The worker did not reach its refusal within 10 s.')
                connection.shutdown(socket.SHUT_WR)  # Before the helper answers.
            finally:
                release.set()
            self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 404 '))
        self.wait_count('peer_closed', closed + 1)

    def test_busy_refusals_end_cleanly_and_the_product_client_still_sees_busy(self):
        held = [self.server.slots.acquire(blocking=False) for _ in range(REQUEST_CAPACITY)]
        try:
            self.assertTrue(all(held))
            answer = self.exchange(*self.signed('POST', '/v1/start', b'{}', self.JSON), split=True)
            self.assertTrue(answer.startswith(b'HTTP/1.1 503 '), answer[:80])
            proof = request_headers(self.key, self.port, 'POST', '/v1/start', b'{}', extra_headers=self.JSON)
            status, raw = wire_json(self.port, 'POST', '/v1/start', b'{}', {**proof, **self.JSON})
            self.assertEqual((status, json.loads(raw)['error']['code']), (503, 'busy'))
        finally:
            for acquired in held:
                if acquired: self.server.slots.release()
        held = [self.server.public_slots.acquire(blocking=False) for _ in range(REQUEST_CAPACITY)]
        try:
            head = self.head('GET', '/v1/challenge', [('X-Dictation-Client-Nonce', secrets.token_hex(32))], 0)
            self.assertTrue(self.exchange(head, b'', split=False).startswith(b'HTTP/1.1 503 '))
        finally:
            for acquired in held:
                if acquired: self.server.public_slots.release()
        self.assertEqual(self.request()[0], 200)

    def test_a_client_that_never_sends_its_body_waits_until_the_discard_deadline(self):
        lingered, expired = self.count('lingered'), self.count('expired')
        connection = self.connect()
        connection.sendall(self.unauthenticated(64000))
        self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 403 '))
        self.wait_count('lingered', lingered + 1)
        self.server.clock.advance(self.server.LINGER_SECONDS - .01)
        time.sleep(.2)  # Several admission passes; a slow runner only makes this check weaker.
        self.assertEqual((self.count('expired') - expired, len(self.server.lingering)), (0, 1))
        self.server.clock.advance(.02)
        self.wait_count('expired', expired + 1)
        self.assertEqual(len(self.server.lingering), 0)

    def test_a_client_that_sends_without_end_is_cut_at_the_exact_byte_cap(self):
        lingered, capped, discarded = self.count('lingered'), self.count('byte_cap'), self.count('discarded_bytes')
        connection = self.connect()
        connection.sendall(self.unauthenticated(300000))
        self.wait_count('lingered', lingered + 1)
        def flood():
            try:
                connection.sendall(b'\0' * 300000)
            except OSError:
                pass
        sender = threading.Thread(target=flood, daemon=True); sender.start()
        self.wait_count('byte_cap', capped + 1)
        sender.join(10); self.assertFalse(sender.is_alive(), 'The sending client did not stop within 10 s.')
        self.assertEqual(self.count('discarded_bytes') - discarded, self.server.LINGER_BYTES)

    def test_receive_attempts_are_capped_whatever_they_return(self):
        self.server.LINGER_READS = 3
        lingered, capped, discarded = self.count('lingered'), self.count('read_cap'), self.count('discarded_bytes')
        connection = self.connect()
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        connection.sendall(self.unauthenticated(64))
        self.wait_count('lingered', lingered + 1)
        for _ in range(3):
            seen = self.count('discarded_bytes') + self.count('read_cap')
            connection.sendall(b'x')
            self.wait_for(lambda: self.count('discarded_bytes') + self.count('read_cap') > seen,
                          'The helper did not read the next byte within 10 s.')
            if self.count('read_cap') > capped:
                break
        self.wait_count('read_cap', capped + 1)
        self.assertLessEqual(self.count('discarded_bytes') - discarded, 3)

    def test_a_full_set_closes_the_newcomer_and_keeps_the_others(self):
        self.server.LINGER_SOCKETS = 2
        lingered, full, expired = self.count('lingered'), self.count('refused_full'), self.count('expired')
        for _ in range(3):
            connection = self.connect()
            connection.sendall(self.unauthenticated(64000))
            self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 403 '))
        self.wait_count('refused_full', full + 1)
        self.assertEqual((self.count('lingered') - lingered, len(self.server.lingering)), (2, 2))
        self.server.clock.advance(self.server.LINGER_SECONDS)
        self.wait_count('expired', expired + 2)
        self.assertEqual(len(self.server.lingering), 0)

    def test_many_refused_clients_do_not_hold_the_admission_thread(self):
        lingered, full, expired = self.count('lingered'), self.count('refused_full'), self.count('expired')
        answered = lambda: self.count('lingered') - lingered + self.count('refused_full') - full
        for batch in range(1, 5):  # 25 at once, so no batch outgrows the 64 places for pending headers.
            for _ in range(25):
                self.connect().sendall(self.unauthenticated(64000))
            self.wait_for(lambda: answered() >= 25 * batch, 'Not every refused client was answered within 10 s.')
        self.assertEqual((self.count('lingered') - lingered, self.count('refused_full') - full), (64, 36))
        self.assertEqual(len(self.server.lingering), self.server.LINGER_SOCKETS)
        self.assertEqual(self.request()[0], 200)  # Served while the set is full.
        self.assertTrue(self.server.admission_thread.is_alive())
        self.server.clock.advance(self.server.LINGER_SECONDS)
        self.wait_count('expired', expired + 64)
        self.assertEqual(len(self.server.lingering), 0)

    def assert_stopped(self, server):
        self.assertEqual((len(server.lingering), server.handoffs.qsize(), server.incoming.qsize(), server.admission_open),
                         (0, 0, 0, False))

    def test_shutdown_closes_lingering_and_queued_sockets(self):
        for queued in (False, True):
            with self.subTest(queued=queued):
                server, thread = self.start_server(**({'HANDOFFS_PER_PASS': 0} if queued else {}))
                for _ in range(2):
                    connection = self.connect(server.server_port)
                    if queued:  # A worker refusal waits in the queue: this server takes none from it.
                        connection.sendall(self.signed('GET', '/v1/unknown', b'', {}, port=server.server_port)[0])
                    else:
                        connection.sendall(self.head('POST', '/v1/start', [], 64000, server.server_port))
                    self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 40'))
                if queued:
                    self.wait_for(lambda: server.handoffs.qsize() == 2, 'The handovers were not queued within 10 s.')
                else:
                    self.wait_count('lingered', 2, server)
                self.stop(server, thread)
                self.assertEqual(self.count('shutdown', server), 2)
                self.assert_stopped(server)

    def test_a_worker_that_hands_over_after_the_admission_thread_has_left_closes_its_own_socket(self):
        server, thread = self.start_server()
        head = self.signed('GET', '/v1/unknown', b'', {}, port=server.server_port)[0]
        entered, release = threading.Event(), threading.Event()
        original = HelperHandler.error
        def held(handler, *args):
            entered.set(); release.wait(10)
            return original(handler, *args)
        with mock.patch.object(HelperHandler, 'error', held):
            connection = self.connect(server.server_port)
            connection.sendall(head)
            self.assertTrue(entered.wait(10), 'The worker did not reach its refusal within 10 s.')
            try:
                self.stop(server, thread)
            finally:
                release.set()
            self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 404 '))
        self.wait_count('handover_refused', 1, server)
        self.assert_stopped(server)

    def test_a_connection_accepted_after_the_admission_thread_has_left_is_closed(self):
        server, _ = self.start_server()
        server.stopped.set()
        try:
            server.wake_write.send(b'x')
        except OSError:
            pass
        self.wait_for(lambda: not server.admission_thread.is_alive(), 'The admission thread did not exit within 10 s.')
        connection = self.connect(server.server_port)
        connection.settimeout(10)
        try:
            self.assertEqual(connection.recv(1), b'')  # Closed on the accept thread, not left open with no deadline.
        except socket.timeout:
            self.fail('A connection accepted after the admission thread left stayed open for 10 s.')
        self.assertEqual(server.incoming.qsize(), 0)

    def test_bytes_after_the_blank_line_never_reach_the_header_parser(self):
        from integrations.dictation import helper
        seen, sentinel = [], b'fictional-unauthenticated-body'
        class Recording(helper.BytesHeaderParser):
            def parsebytes(self, text, *args, **kwargs):
                seen.append(bytes(text))
                return super().parsebytes(text, *args, **kwargs)
        with mock.patch.object(helper, 'BytesHeaderParser', Recording):
            for request in (b'POST /v1/start HTTP/1.1\r\n\r\n' + sentinel,
                            self.unauthenticated(len(sentinel)) + sentinel):
                connection = self.connect()
                connection.sendall(request)
                self.assertTrue(self.read_answer(connection).startswith(b'HTTP/1.1 403 '))
        self.assertEqual(len(seen), 2)
        self.assertEqual([text for text in seen if sentinel in text], [])


@unittest.skipUnless(os.name == 'posix', 'Private native helper state requires POSIX')
class StateTests(unittest.TestCase):
    def test_empty_home_creates_private_dedicated_key_and_probe_maps_absent_service(self):
        with tempfile.TemporaryDirectory() as home:
            state = PrivateState(home)
            key = state.key(create=True)
            self.assertEqual(len(key), 64)
            self.assertEqual(state.key(), key)
            self.assertEqual(state.root.stat().st_mode & 0o777, 0o700)
            self.assertEqual((state.root / 'header').stat().st_mode & 0o777, 0o600)
            self.assertEqual(probe(home, 1)['state'], 'not_running')
            self.assertEqual([p.name for p in state.root.iterdir()], ['header'])

    def test_probe_wrong_or_malformed_listener_is_safe_and_never_sends_the_file_key(self):
        with tempfile.TemporaryDirectory() as home:
            key=PrivateState(home).key(create=True)
            for response in (b'not-http\r\n\r\n',b''):
                listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(1)
                received=[]
                def answer():
                    connection,_=listener.accept()
                    with connection:
                        received.append(connection.recv(4096))
                        if response:connection.sendall(response)
                thread=threading.Thread(target=answer);thread.start()
                result=probe(home,listener.getsockname()[1]);thread.join(2);listener.close()
                self.assertIn(result['state'],('failed','not_running'))
                self.assertNotIn(key.encode(),b''.join(received))
                self.assertNotIn(b'X-Dictation-Key:',b''.join(received))

    def test_status_without_state_creates_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(probe(home, 1)['state'], 'not_installed')
            self.assertEqual(list(Path(home).iterdir()), [])

    def test_symlink_public_and_hardlinked_credentials_are_refused(self):
        with tempfile.TemporaryDirectory() as home:
            state = PrivateState(home)
            state.key(create=True)
            header = state.root / 'header'
            saved = state.root / 'saved'
            header.rename(saved)
            header.symlink_to(saved)
            with self.assertRaises(StateError):
                state.key()
            header.unlink()
            saved.rename(header)
            os.chmod(header, 0o644)
            with self.assertRaises(StateError):
                state.key()
            os.chmod(header, 0o600)
            os.link(header, state.root / 'linked')
            with self.assertRaises(StateError):
                state.key()

    def test_linked_state_directory_does_not_create_outside_state(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as elsewhere:
            (Path(home) / '.live-room').symlink_to(elsewhere, target_is_directory=True)
            with self.assertRaises(StateError):
                PrivateState(home).key(create=True)
            self.assertEqual(list(Path(elsewhere).iterdir()), [])


class IsolationTests(unittest.TestCase):
    def test_demo_and_import_do_not_load_optional_runtime_or_touch_home(self):
        source = ("import sys, tempfile; from pathlib import Path; "
                  "from integrations.dictation.helper import main; "
                  "assert 'moonshine_voice' not in sys.modules; "
                  "d=tempfile.TemporaryDirectory(); "
                  "assert main(['serve','--home',d.name,'--demo']) == 0; "
                  "assert not list(Path(d.name).iterdir()); d.cleanup()")
        completed = subprocess.run([sys.executable, '-B', '-c', source], cwd=ROOT,
                                   capture_output=True, text=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)['state'], 'disabled')


if __name__ == '__main__':
    unittest.main()
