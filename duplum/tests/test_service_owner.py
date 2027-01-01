"""The owner client and listener share the signed in-process fixture wire."""
from contextlib import contextmanager
from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import uuid4

from duplum import private_storage
from duplum.service_owner import (
    AUTH, INVALID, NOT_READY, CREDENTIAL, HEADERS, PREFIX, REPLY_LIMIT, Credential, OwnerChannel, OwnerClient,
    OwnerIncompatible, OwnerUnavailable, owner_credential,
)
ORIGIN = 4711
FIXTURES = runpy.run_path(str(Path(__file__).with_name('test_service_runtime.py')))
PORT, request_connection = FIXTURES['PORT'], FIXTURES['request_connection']


class OwnerServiceTests(unittest.TestCase):
    def setUp(self):
        self.key = Credential(str(uuid4()), '1' * 64)
        self.snapshot = dict(release='2.3.4', ready=False, state='starting', format=1, min_reader=1, host=None,
                             records=dict(state='split', origin=ORIGIN, reader=1, origin_match=None,
                                          host_reader=None, duplum_reader=1))
        self.rpc = Mock(return_value={'done': True})
        self.channel = OwnerChannel(self.key, PORT, ORIGIN, lambda: self.snapshot,
                                    lambda: self.snapshot['ready'], {'fixture.read': self.rpc})

    def client(self, *, origin=ORIGIN, connect=None, key=None, clock=None):
        return OwnerClient(key or self.key, PORT, origin, connect or request_connection(self.channel),
                           format_version=1, reader=1, clock=clock or self.channel.clock)

    def test_private_first_start_key_publishes_once_and_does_not_replace_invalid_file(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch).resolve() / 'fixture'
            private_storage.make_private_folder(str(path))
            with private_storage.open_folder(str(path), private=True, writable=True) as folder:
                with self.assertRaises(OwnerUnavailable):
                    owner_credential(folder)
                key = owner_credential(folder, create=True)
                first = (path / CREDENTIAL).read_bytes()
                self.assertNotIn(key.key, repr(key))
                self.assertEqual(owner_credential(folder), key)
                self.assertEqual(owner_credential(folder, create=True), key)
                self.assertEqual(list(path.iterdir()), [path / CREDENTIAL])
                if os.name != 'nt':
                    self.assertEqual(stat.S_IMODE((path / CREDENTIAL).stat().st_mode), 0o600)
                self.assertEqual((path / CREDENTIAL).read_bytes(), first)
                (path / CREDENTIAL).write_bytes(b'unknown credential format')
                with self.assertRaises(OwnerUnavailable):
                    owner_credential(folder, create=True)
                self.assertEqual((path / CREDENTIAL).read_bytes(), b'unknown credential format')

    def test_replay_and_wrong_authority_get_the_same_refusal(self):
        calls = []
        underlying = request_connection(self.channel)

        @contextmanager
        def record():
            with underlying() as exchange:
                def call(*args):
                    calls.append(args)
                    return exchange(*args)
                yield call

        self.assertFalse(self.client(connect=record).status()['ready'])
        challenge, signed = calls
        with underlying() as exchange:
            self.assertEqual(exchange(*challenge)[0], 200)
            code, raw, _ = exchange(*signed)
            self.assertEqual((code, json.loads(raw)), (403, {'error': AUTH}))
        with underlying() as exchange:
            code, raw, _ = exchange(signed[0], signed[1], {})
            self.assertEqual((code, json.loads(raw)), (403, {'error': AUTH}))
            code, raw, _ = exchange(PREFIX + 'challenge', challenge[1], {'X-Live-Room-Key': 'fixture pass'})
            self.assertEqual((code, json.loads(raw)), (403, {'error': AUTH}))
        self.rpc.assert_not_called()

    def test_signed_binding_and_result_shape_are_verified(self):
        with self.assertRaises(OwnerIncompatible):
            self.client(origin=ORIGIN + 1).status()
        wrong_key = Credential(self.key.ident, '2' * 64)
        with self.assertRaises(OwnerUnavailable):
            self.client(key=wrong_key).status()
        self.snapshot['min_reader'] = 2
        with self.assertRaises(OwnerIncompatible):
            self.client().status()
        self.snapshot['min_reader'] = 1
        self.snapshot['records']['extra'] = 'fixture detail'
        with self.assertRaises(OwnerUnavailable):
            self.client().status()

    def test_the_status_carries_host_only_as_null_or_not_answering(self):
        for value in (None, 'not_answering'):
            with self.subTest(host=value):
                self.snapshot['host'] = value
                self.assertEqual(self.client().status()['host'], value)
        for value in ('later', '', 0, False, {'state': 'not_answering'}):
            with self.subTest(host=value), self.assertRaises(OwnerUnavailable):
                self.snapshot['host'] = value
                self.client().status()
        del self.snapshot['host']                       # today's shape: an exact-set failure, as any malformed status
        with self.assertRaises(OwnerUnavailable):
            self.client().status()

    def test_client_rejects_a_changed_signed_response(self):
        @contextmanager
        def changed():
            with request_connection(self.channel)() as exchange:
                def call(path, body, headers):
                    status, wire, output = exchange(path, body, headers)
                    if path.endswith('/status'):
                        self.assertTrue(output[HEADERS[-1]])
                        wire = wire.replace(b'2.3.4', b'2.3.9')
                    return status, wire, output
                yield call

        with self.assertRaises(OwnerUnavailable):
            self.client(connect=changed).status()

    def test_owner_rpc_allowlist_and_readiness(self):
        replies = []
        client = self.client(connect=request_connection(self.channel,
                             lambda path, status, raw: replies.append((status, json.loads(raw)))))
        for method, result in (('fixture.read', (503, {'error': NOT_READY})),
                               ('fixture.unknown', (400, {'error': INVALID}))):
            with self.subTest(method=method), self.assertRaises(OwnerUnavailable):
                client._request('rpc', {'method': method, 'params': {}})
            self.assertEqual(replies[-1], result)
        self.rpc.assert_not_called()
        self.snapshot.update(ready=True, state='ready')
        _, reply = client._request('rpc', {'method': 'fixture.read', 'params': {}})
        self.assertEqual(reply, {'done': True})
        self.rpc.assert_called_once_with({})

    def test_authority_checks_reject_one_changed_fact(self):
        for fault in ('signature', 'old_stamp', 'future_stamp', 'challenge_expired', 'wrong_start'):
            with self.subTest(fault=fault):
                self.channel.clock = lambda: 1000
                ticks = [20]
                self.channel.monotonic = lambda: ticks[0]
                replies = []
                recorded = request_connection(self.channel, lambda _, code, raw: replies.append((code, json.loads(raw))))

                @contextmanager
                def connect():
                    with recorded() as exchange:
                        def request(path, raw, headers):
                            if path.endswith('/status'):
                                if fault == 'signature':
                                    headers = dict(headers)
                                    value = headers[HEADERS[-1]]
                                    headers[HEADERS[-1]] = ('0' if value[0] != '0' else '1') + value[1:]
                                elif fault == 'challenge_expired':
                                    ticks[0] += 10
                                elif fault == 'wrong_start':
                                    self.channel.boot = str(uuid4())
                            return exchange(path, raw, headers)
                        yield request

                clock = lambda: {'old_stamp': 969, 'future_stamp': 1031}.get(fault, 1000)
                with self.assertRaises(OwnerUnavailable):
                    self.client(connect=connect, clock=clock).status()
                self.assertEqual(replies[-1], (403, {'error': AUTH}))

    def test_stamp_uses_current_wall_clock_and_replay_uses_monotonic_time(self):
        wall, ticks = [10000], [10]
        self.channel.clock = lambda: wall[0]
        self.channel.monotonic = lambda: ticks[0]
        self.assertFalse(self.client().status()['ready'])
        wall[0] = 1000
        ticks[0] += 1
        self.assertFalse(self.client().status()['ready'])
        self.assertFalse(self.client(clock=lambda: 970).status()['ready'])
        self.assertFalse(self.client(clock=lambda: 1030).status()['ready'])

        handled = []
        wire = request_connection(self.channel, after_handle=lambda request: handled.append(request.owner_challenge))
        client = self.client(connect=wire)
        nonce = 'a' * 64
        with wire() as exchange:
            client._call(exchange, nonce, 'status', {})
        self.assertIsNone(handled[-1])
        wall[0] += 400
        ticks[0] += 1
        with wire() as exchange, self.assertRaises(OwnerUnavailable):
            client._call(exchange, nonce, 'status', {})
        ticks[0] += 120
        with wire() as exchange:
            client._call(exchange, nonce, 'status', {})

    def test_owner_transport_refuses_host_origin_length_and_short_body(self):
        raw = json.dumps({'credential_id': self.key.ident, 'nonce': 'a' * 64}).encode()
        for headers, expected in (
                ({'Host': 'fictional.invalid'}, 403),
                ({'Origin': 'https://fictional.invalid'}, 403),
                ({'Content-Length': '1025'}, 413),
                ({'Content-Length': str(len(raw) + 1)}, 400)):
            with self.subTest(headers=headers):
                message = Message()
                for key, value in dict({'Host': f'127.0.0.1:{PORT}', 'Content-Length': str(len(raw))}, **headers).items():
                    message[key] = value
                send = Mock()
                self.channel.handle(SimpleNamespace(command='POST', path=PREFIX + 'challenge',
                    server=SimpleNamespace(server_address=('127.0.0.1', PORT)), headers=message,
                    connection=Mock(), rfile=BytesIO(raw), send=send))
                code, body = send.call_args.args
                self.assertEqual((code, json.loads(body)), (expected, {'error': AUTH if expected == 403 else INVALID}))

    def test_owner_rejects_extra_signed_fields_and_does_not_send_overlarge_reply(self):
        replies = []
        wire = request_connection(self.channel, lambda path, code, raw: replies.append((path, code, json.loads(raw))))
        with self.assertRaises(OwnerUnavailable):
            self.client(connect=wire)._request('status', {'extra': True})
        self.assertEqual(replies[-1], (PREFIX + 'status', 400, {'error': INVALID}))
        self.snapshot.update(ready=True, state='ready')
        self.rpc.return_value = 'x' * REPLY_LIMIT
        replies.clear()
        with self.assertRaises(OwnerUnavailable):
            self.client(connect=wire)._request('rpc', {'method': 'fixture.read', 'params': {}})
        self.assertEqual([path for path, _, _ in replies], [PREFIX + 'challenge'])

    def test_client_stops_on_changed_challenge_proof(self):
        requests = []

        @contextmanager
        def changed():
            with request_connection(self.channel)() as exchange:
                def call(path, body, headers):
                    requests.append(path)
                    status, raw, output = exchange(path, body, headers)
                    if path.endswith('/challenge'):
                        value = json.loads(raw)
                        original = value['proof']
                        value['proof'] = ('0' if original[0] != '0' else '1') + original[1:]
                        raw = json.dumps(value).encode()
                    return status, raw, output
                yield call

        with self.assertRaises(OwnerUnavailable):
            self.client(connect=changed).status()
        self.assertEqual(requests, [PREFIX + 'challenge'])
