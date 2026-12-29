"""The owner client and listener share the signed in-process fixture wire."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import stat
import tempfile
import unittest
from unittest.mock import Mock
from uuid import uuid4

from duplum import private_storage
from duplum.service_owner import (
    AUTH, INVALID, NOT_READY, CREDENTIAL, HEADERS, PREFIX, Credential, OwnerChannel, OwnerClient,
    OwnerIncompatible, OwnerUnavailable, owner_credential,
)
ORIGIN = 4711
FIXTURES = runpy.run_path(str(Path(__file__).with_name('test_service_runtime.py')))
PORT, request_connection = FIXTURES['PORT'], FIXTURES['request_connection']


class OwnerServiceTests(unittest.TestCase):
    def setUp(self):
        self.key = Credential(str(uuid4()), '1' * 64)
        self.snapshot = dict(release='2.3.4', ready=False, state='starting', format=1, min_reader=1,
                             records=dict(state='split', origin=ORIGIN, reader=1, origin_match=None,
                                          host_reader=None, duplum_reader=1))
        self.rpc = Mock(return_value={'done': True})
        self.channel = OwnerChannel(self.key, PORT, ORIGIN, lambda: self.snapshot,
                                    lambda: self.snapshot['ready'], {'fixture.read': self.rpc})

    def client(self, *, origin=ORIGIN, connect=None, key=None):
        return OwnerClient(key or self.key, PORT, origin, connect or request_connection(self.channel),
                           format_version=1, reader=1)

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
