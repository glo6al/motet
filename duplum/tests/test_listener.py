"""The isolated listener uses disposable private records and spare loopback ports."""
import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from duplum import alone, peer_bridge
from duplum.listener import Listener


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.state, self.sessions = self.root / 'state', self.root / 'sessions'
        self.sessions.mkdir()
        alone.initialize(str(self.state))
        self.store = alone.AloneStore(str(self.state), str(self.sessions))
        self.credential = peer_bridge.initialize_service(self.store.db, dict(
            providers=['codex'], history_days='all', project_allow=[str(self.root)], project_deny=[]))
        self.server = Listener(('127.0.0.1', 0), self.store.shared)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        self.thread.start()
        self.clients = []

    def stop_server(self):
        if self.server is not None:
            self.server.stop_admission()
            self.server.shutdown()
            self.server.close_handlers()
            self.server.server_close()
            self.thread.join(3)
            self.assertFalse(self.thread.is_alive())

    def tearDown(self):
        for client in self.clients:
            client.close()
        try:
            self.stop_server()
        finally:
            self.store.close()
            self.temp.cleanup()

    def connection(self):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        self.clients.append(client)
        return client

    def challenge(self, client):
        nonce = os.urandom(32).hex()
        client.request('POST', '/bridge/v2/challenge', json.dumps(dict(
            credential_id=self.credential['credential_id'], nonce=nonce)))
        response = client.getresponse()
        result = json.loads(response.read())
        self.assertEqual((response.status, response.version), (200, 11))
        self.assertEqual(result['proof'], peer_bridge.mac(self.credential['secret'], 'watch-bridge-server-v2',
            self.port, self.credential['credential_id'], nonce, result['run_id']))
        return nonce, result['run_id']

    def rpc(self, client, nonce, run):
        raw = b'{"method":"list_requests","params":{}}'
        stamp = str(int(time.time()))
        headers = {'X-Watch-Bridge': self.credential['credential_id'], 'X-Watch-Time': stamp,
                   'X-Watch-Nonce': nonce, 'X-Watch-Run': run, 'X-Watch-Adapter': '1'}
        headers['X-Watch-Signature'] = peer_bridge.mac(self.credential['secret'], 'watch-bridge-request-v2', self.port,
            'POST', '/bridge/v2/rpc', stamp, nonce, run, peer_bridge.digest(raw))
        client.request('POST', '/bridge/v2/rpc', raw, headers)
        response = client.getresponse()
        body = response.read()
        return response, body

    def test_signed_rpc_uses_the_challenge_socket_and_actual_bound_port(self):
        client = self.connection()
        nonce, run = self.challenge(client)
        connection = client.sock
        response, body = self.rpc(client, nonce, run)
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(body), dict(result=dict(requests=[], next_cursor=None)))
        self.assertEqual(response.getheader('X-Watch-Signature'), peer_bridge.mac(self.credential['secret'],
            'watch-bridge-response-v2', self.port, run, nonce, 200, peer_bridge.digest(body)))
        self.assertIs(client.sock, connection)
        # A challenge authorizes only one RPC, even on this same keep-alive connection.
        response, body = self.rpc(client, nonce, run)
        self.assertEqual(response.status, 403)
        self.assertEqual(response.getheader('Connection'), 'close')
        self.assertIsNone(client.sock)

    def test_challenge_cannot_be_reused_on_another_connection(self):
        first = self.connection()
        nonce, run = self.challenge(first)
        second = self.connection()
        response, body = self.rpc(second, nonce, run)
        self.assertEqual(response.status, 403)
        self.assertEqual(response.getheader('Connection'), 'close')
        with self.store.lock:
            self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shared_bridge_nonces').fetchone()[0], 0)

    def test_only_exact_post_routes_are_served_and_every_other_route_closes(self):
        cases = [('GET', '/bridge/v2/challenge'), ('POST', '/bridge/v2/rpc?extra=1'),
                 ('POST', '/other'), ('HEAD', '/bridge/v2/rpc'), ('OPTIONS', '/bridge/v2/rpc'),
                 ('FICTIONAL', '/bridge/v2/rpc')]
        with patch.object(self.store.shared, 'rpc', side_effect=AssertionError('No unsupported route may dispatch')):
            for method, route in cases:
                with self.subTest(method=method, route=route):
                    client = self.connection()
                    client.request(method, route, b'')
                    response = client.getresponse()
                    response.read()
                    self.assertEqual(response.status, 404)
                    self.assertEqual(response.getheader('Connection'), 'close')

    def test_oversize_bodies_are_refused_without_waiting_for_body_bytes(self):
        for route, limit in (('/bridge/v2/challenge', 1024), ('/bridge/v2/rpc', peer_bridge.MAX_SHARED_RPC)):
            with self.subTest(route=route):
                client = self.connection()
                client.putrequest('POST', route)
                client.putheader('Content-Length', str(limit + 1))
                client.endheaders()
                response = client.getresponse()
                self.assertEqual(response.status, 413)
                self.assertEqual(response.getheader('Connection'), 'close')
                self.assertIn('too large', json.loads(response.read())['error'])

    def test_ambiguous_or_missing_body_framing_is_refused_and_closed(self):
        for headers in ([], [('Content-Length', '0'), ('Content-Length', '0')], [('Transfer-Encoding', 'chunked')]):
            with self.subTest(headers=headers):
                client = self.connection()
                client.putrequest('POST', '/bridge/v2/challenge')
                for key, value in headers:
                    client.putheader(key, value)
                client.endheaders()
                response = client.getresponse()
                response.read()
                self.assertEqual(response.status, 403)
                self.assertEqual(response.getheader('Connection'), 'close')

    def test_stopping_refuses_a_new_request_on_an_existing_connection(self):
        client = self.connection()
        self.challenge(client)
        self.server.stop_admission()
        client.request('POST', '/bridge/v2/challenge', b'{}')
        response = client.getresponse()
        self.assertEqual(response.status, 503)
        self.assertEqual(response.getheader('Connection'), 'close')
        self.assertEqual(json.loads(response.read()), {'error': 'Duplum is stopping.'})

    def test_connection_cap_and_handler_close_do_not_leave_threads_running(self):
        self.assertEqual(self.server.connection_limit, 64)
        self.assertFalse(self.server.daemon_threads)
        self.assertTrue(self.server.block_on_close)
        self.server.connection_limit = 1
        first = socket.create_connection(('127.0.0.1', self.port), timeout=3)
        second = None
        try:
            deadline = time.monotonic() + 3
            while True:
                with self.server._connections_lock:
                    if len(self.server._connections) == 1:
                        break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.005)
            second = socket.create_connection(('127.0.0.1', self.port), timeout=3)
            try:
                closed = second.recv(1) == b''
            except ConnectionResetError:
                closed = True
            self.assertTrue(closed)
            self.stop_server()
            with self.server._connections_lock:
                self.assertEqual(self.server._connections, set())
            self.assertEqual(first.recv(1), b'')
        finally:
            first.close()
            if second is not None:
                second.close()

    def test_binding_is_loopback_only_and_the_bound_port_cannot_be_shared(self):
        for address in (('0.0.0.0', 0), ('localhost', 0), ('::1', 0), ('127.0.0.1', True)):
            with self.subTest(address=address), self.assertRaises(ValueError):
                Listener(address, self.store.shared)
        with self.assertRaises(OSError):
            Listener(('127.0.0.1', self.port), self.store.shared)
        self.assertEqual(self.server.allow_reuse_address, os.name != 'nt')
        if os.name == 'nt':
            self.assertEqual(self.server.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE), 1)


if __name__ == '__main__':
    unittest.main()
