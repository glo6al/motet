"""Actual server routes over ephemeral HTTP, without importing the application.

Only the real handler/server classes and fixed page-rendering functions are
compiled from server.py. No observers, private state, provider or native ASR is
started. Every credential and destination in these checks is fictional.
"""
import ast
import contextlib
import gzip
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
from socketserver import TCPServer
import sys
import threading
import time
import unittest
from unittest import mock
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import dictation_proxy
import motet_faults

OWNER = 'fictional-dictation-server-owner'
SERVER_SOURCE = (ROOT / 'src/server.py').read_text(encoding='utf-8')


def actual_scope(mutate=lambda source: source):
    tree = ast.parse(mutate(SERVER_SOURCE))
    selected = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name in ('H', 'Server'):
            selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in ('page_with_nonce', 'accepts_page_gzip'):
            selected.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'UI_CSP' for target in node.targets):
            selected.append(node)
    scope = {'BaseHTTPRequestHandler': BaseHTTPRequestHandler, 'ThreadingHTTPServer': ThreadingHTTPServer,
             'TCPServer': TCPServer, 'WIN': os.name == 'nt', 'LOCK': threading.RLock(),
             'socket': socket, 'threading': threading, 'time': time, 'os': os, 'json': json, 'hmac': hmac,
             're': re, 'secrets': secrets, 'gzip': gzip, 'urllib': urllib,
             'HERE': str(ROOT / 'src'), 'KEY': OWNER, 'PORT': 0,
             'ATTACHMENTS_ENABLED': False, 'NATIVE_AGENT_ATTACHMENTS_ENABLED': False, 'MAX_BODY': 200_000,
             'DICTATION_PROXY': None, 'FAULT_CAPTURE': motet_faults.Capture(), 'sys': sys}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / 'src/server.py'), 'exec'), scope)
    return scope


@contextlib.contextmanager
def running(mutate=lambda source: source):
    scope = actual_scope(mutate)
    server = scope['Server'](('127.0.0.1', 0), scope['H'])
    scope['PORT'] = server.server_port
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
        yield scope, server.server_port
    finally:
        server.shutdown(); server.server_close(); thread.join(2)
        if thread.is_alive():
            raise AssertionError('Ephemeral test server did not stop')


def request(port, path='/', method='GET', headers=(), body=None):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        connection.putrequest(method, path)
        for key, value in headers:
            connection.putheader(key, value)
        connection.endheaders(body)
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        connection.close()


class Untouchable:
    def __getattribute__(self, name):
        raise AssertionError('An unauthorized or unsupported request consulted the helper proxy')


class RoutingSpy:
    enabled, demo = True, False

    def __init__(self):
        self.calls = []

    def request(self, action, payload=None, session=None, sequence=None, demo=False):
        self.calls.append((action, payload, session, sequence, demo))
        return 200, {'schemaVersion': 1, 'state': 'ready'}


class RefusedRequestTests(unittest.TestCase):
    def exchange(self, request, *, reader_class=io.BytesIO, messaging=None):
        reader = reader_class(request)
        connection = mock.Mock()
        connection.makefile.return_value = reader
        connection.gettimeout.return_value = 15
        writes = []
        connection.sendall.side_effect = lambda data: writes.append((reader.tell(), data))
        scope = actual_scope()
        scope['MESSAGING'] = messaging

        class Handler(scope['H']):
            def do_POST(self):
                if self.path == '/accepted':
                    self.rfile.read(int(self.headers['Content-Length']))
                    return self.send(200, b'accepted')
                if self.path == '/partially-read':
                    self.rfile.read(3)
                    return self.send(409, b'refused')
                return super().do_POST()

            def do_GET(self):
                self.send(200, b'next request')

        Handler(connection, ('127.0.0.1', 0), None)
        return writes

    def test_early_refusals_consume_the_body_before_sending_headers(self):
        cases = (
            (b'POST /claude-mod/register', b'503', True),
            (b'POST /officer/evidence', b'403', False),
            (b'POST /partially-read', b'409', False),
            (b'PUT /unknown', b'501', True),
        )
        for line, status, closes in cases:
            with self.subTest(line=line):
                request = line + b' HTTP/1.1\r\nHost: localhost:0\r\nContent-Length: 7\r\n\r\nignored'
                writes = self.exchange(request + b'GET /next HTTP/1.1\r\nHost: localhost:0\r\nConnection: close\r\n\r\n')
                self.assertEqual(writes[0][0], len(request))
                self.assertIn(b'HTTP/1.1 ' + status + b' ', writes[0][1])
                self.assertEqual(any(b'next request' in data for _, data in writes), not closes)

    def test_ambiguous_or_over_limit_refusals_close_without_reading(self):
        for framing in (b'Content-Length: 7\r\nContent-Length: 7', b'Content-Length: 262145',
                        b'Transfer-Encoding: chunked'):
            with self.subTest(framing=framing):
                head = b'POST /officer/evidence HTTP/1.1\r\nHost: localhost:0\r\n' + framing + b'\r\n\r\n'
                writes = self.exchange(head + b'ignored')
                self.assertEqual(writes[0][0], len(head))
                self.assertIn(b'HTTP/1.1 403 ', writes[0][1])
                self.assertIn(b'Connection: close\r\n', writes[0][1])

    def test_route_size_refusal_closes_without_reading(self):
        for path, length, owner, status in ((b'/ask', b'200001', OWNER, b'400'),
                                             (b'/bridge-admin/v1/inspect', b'4097', OWNER, b'413'),
                                             (b'/bridge-admin/v1/inspect', b'4097', 'wrong-key', b'403')):
            with self.subTest(path=path, status=status):
                head = (b'POST ' + path + b' HTTP/1.1\r\nHost: localhost:0\r\nX-Live-Room-Key: '
                        + owner.encode() + b'\r\nContent-Length: ' + length + b'\r\n\r\n')
                writes = self.exchange(head + b'unread', messaging=object())
                self.assertEqual(writes[0][0], len(head))
                self.assertIn(b'HTTP/1.1 ' + status + b' ', writes[0][1])
                self.assertIn(b'Connection: close\r\n', writes[0][1])

    def test_success_closes_with_unconsumed_or_ambiguous_framing(self):
        for request, framing in ((b'GET /next', b'Content-Length: 7'),
                                 (b'POST /accepted', b'Content-Length: 0\r\nContent-Length: 0'),
                                 (b'POST /accepted', b'Transfer-Encoding: chunked\r\nContent-Length: 0')):
            with self.subTest(framing=framing):
                head = request + b' HTTP/1.1\r\nHost: localhost:0\r\n' + framing + b'\r\n\r\n'
                writes = self.exchange(head + b'GET /next HTTP/1.1\r\nHost: localhost:0\r\n\r\n')
                self.assertEqual([offset for offset, _ in writes], [len(head), len(head)])
                self.assertIn(b'HTTP/1.1 200 ', writes[0][1])
                self.assertIn(b'Connection: close\r\n', writes[0][1])

    def test_drain_read_timeout_replies_and_closes(self):
        reads = []

        class StalledReader(io.BytesIO):
            def read1(self, count):
                reads.append(count)
                raise TimeoutError('Fictional body did not arrive before deadline.')

        head = b'POST /officer/evidence HTTP/1.1\r\nHost: localhost:0\r\nContent-Length: 7\r\n\r\n'
        writes = self.exchange(head + b'GET /next HTTP/1.1\r\nHost: localhost:0\r\n\r\n',
                               reader_class=StalledReader)
        self.assertEqual(reads, [7])
        self.assertEqual([offset for offset, _ in writes], [len(head), len(head)])
        self.assertIn(b'HTTP/1.1 403 ', writes[0][1])
        self.assertIn(b'Connection: close\r\n', writes[0][1])


class DictationServerTests(unittest.TestCase):
    def test_nonce_and_fixed_modules_cover_the_workspace_and_inert_demo(self):
        with running() as (scope, port):
            scope['DICTATION_PROXY'] = Untouchable()
            nonce = None
            for route in ('/', '/?demo'):
                status, body, headers = request(port, route)
                self.assertEqual(status, 200)
                self.assertEqual(body.count(b'<script nonce='), 1)
                self.assertEqual(body.count(b'</script>'), 1)
                current = re.search(rb'<script nonce="([A-Za-z0-9_-]+)"', body).group(1).decode()
                self.assertNotEqual(nonce, current)
                nonce = current
                policy = headers['Content-Security-Policy']
                self.assertIn("script-src 'nonce-%s'" % current, policy)
                self.assertIn('http://127.0.0.1:%d/dictation-worklet.js' % port, policy)
                self.assertIn('http://localhost:%d/dictation-worklet.js' % port, policy)
                self.assertIn("connect-src 'self'", policy)
                self.assertIn("frame-src 'self' about: blob: data:", policy)
                script_policy = policy.split('script-src ', 1)[1].split(';', 1)[0]
                self.assertNotIn("'self'", script_policy)
                self.assertNotIn('unsafe-eval', policy)
                positions = []
                for name in ('dictation_draft.js', 'dictation.js', 'dictation_view.js'):
                    module = (ROOT / 'src/web' / name).read_bytes()
                    self.assertEqual(body.count(module), 1, name)
                    positions.append(body.index(module))
                self.assertEqual(positions, sorted(positions))
                self.assertEqual(body.count((ROOT / 'src/web/dictation.css').read_bytes()), 1)
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(headers['X-Frame-Options'], 'DENY')
            status, classic, _ = request(port, '/?ui=classic')
            self.assertEqual(status, 200)
            for name in ('dictation_draft.js', 'dictation.js', 'dictation_view.js', 'dictation.css'):
                self.assertNotIn((ROOT / 'src/web' / name).read_bytes(), classic)
            status, zipped, headers = request(port, '/?demo', headers=[('Accept-Encoding', 'gzip')])
            self.assertEqual((status, headers.get('Content-Encoding')), (200, 'gzip'))
            self.assertEqual(gzip.decompress(zipped).count(b'<script nonce='), 1)

    def assert_fixed_routes(self, mutate=lambda source: source):
        with running(mutate) as (_, port):
            status, body, headers = request(port, '/dictation-worklet.js')
            self.assertEqual(status, 200)
            self.assertEqual(body, (ROOT / 'src/web/dictation_worklet.js').read_bytes())
            self.assertEqual(headers['Content-Type'], 'text/javascript; charset=utf-8')
            self.assertEqual(headers['Content-Security-Policy'], "default-src 'none'")
            for route in ('/dictation-worklet.js?', '/dictation-worklet.js?other=1', '/dictation-worklet.js#fragment',
                          '/dictation-help?', '/dictation-help?other=1', '/dictation-help#fragment'):
                self.assertEqual(request(port, route)[0], 404, route)
            status, body, headers = request(port, '/dictation-help')
            self.assertEqual(status, 200)
            self.assertEqual(body, (ROOT / 'docs/DICTATION.md').read_bytes())
            self.assertEqual(headers['Content-Type'], 'text/plain; charset=utf-8')
            self.assertEqual(headers['Content-Security-Policy'], "default-src 'none'; frame-ancestors 'none'")

    def test_missing_fixed_assets_return_404_instead_of_dropping_connection(self):
        real_open = open
        def unavailable(path, *args, **kwargs):
            if str(path).endswith(('dictation_worklet.js', 'DICTATION.md')):
                raise FileNotFoundError('fictional missing fixture asset')
            return real_open(path, *args, **kwargs)
        with running() as (_, port), mock.patch('builtins.open', side_effect=unavailable):
            for route in ('/dictation-worklet.js', '/dictation-help'):
                self.assertEqual(request(port, route)[0], 404)

    def test_exact_worklet_and_local_help_routes(self):
        self.assert_fixed_routes()

    def assert_all_method_auth(self, mutate=lambda source: source):
        with running(mutate) as (scope, port):
            scope['DICTATION_PROXY'] = Untouchable()
            for method in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'):
                for headers in ([], [('X-Live-Room-Key', 'wrong')],
                                [('X-Live-Room-Key', OWNER), ('X-Live-Room-Key', OWNER)],
                                [('X-Live-Room-Key', OWNER), ('Origin', 'https://fictional.invalid')]):
                    status, _, _ = request(port, '/api/dictation/status', method, headers)
                    self.assertEqual(status, 403, (method, len(headers)))
                if method not in ('GET', 'POST'):
                    self.assertEqual(request(port, '/api/dictation/status', method, [('X-Live-Room-Key', OWNER)])[0], 404)
            # Even an oversized body that is never supplied must get the auth refusal.
            status, _, _ = request(port, '/api/dictation/start', 'POST',
                                   [('X-Live-Room-Key', 'wrong'), ('Content-Length', '262145'),
                                    ('Content-Type', 'application/octet-stream')])
            self.assertEqual(status, 403)
            body = b'not JSON'
            status, _, _ = request(port, '/api/dictation/start', 'POST',
                                   [('X-Live-Room-Key', 'wrong'), ('Content-Length', str(len(body))),
                                    ('Content-Type', 'application/json')], body)
            self.assertEqual(status, 403)

    def test_proxy_owner_authentication_covers_every_routed_method(self):
        self.assert_all_method_auth()

    def test_authenticated_dispatch_uses_only_the_dictation_boundary(self):
        with running() as (scope, port):
            service = RoutingSpy(); scope['DICTATION_PROXY'] = service
            headers = [('X-Live-Room-Key', OWNER)]
            self.assertEqual(request(port, '/api/dictation/status', headers=headers)[0], 200)
            self.assertEqual(service.calls, [('status', None, None, None, False)])
            body = b'{"intervalSeconds":0.25}'
            code, _, _ = request(port, '/api/dictation/start', 'POST', headers +
                                 [('Content-Type', 'application/json'), ('Content-Length', str(len(body)))], body)
            self.assertEqual(code, 200)
            self.assertEqual(service.calls[-1], ('start', {'intervalSeconds': .25}, None, None, False))
            count = len(service.calls)
            for route in ('/api/dictation/status?', '/api/dictation/status?port=1', '/api/dictation/%73tatus'):
                self.assertEqual(request(port, route, headers=headers)[0], 400)
            self.assertEqual(len(service.calls), count)

    def test_demo_and_disabled_routes_never_read_or_contact_a_helper(self):
        with running() as (scope, port):
            for enabled, built_demo, server_demo in ((False, False, False), (True, True, False), (True, False, True)):
                with self.subTest(enabled=enabled, built_demo=built_demo, server_demo=server_demo):
                    scope['DICTATION_PROXY'] = dictation_proxy.DictationProxy('fictional-unused-home', enabled=enabled, demo=built_demo)
                    with mock.patch.dict(os.environ, {'WATCH_DEMO': '1' if server_demo else '0'}), \
                            mock.patch.object(dictation_proxy, '_read_helper_key', side_effect=AssertionError('Read helper capability')), \
                            mock.patch.object(dictation_proxy.DictationProxy, '_forward', side_effect=AssertionError('Contacted helper')):
                        headers = [('X-Live-Room-Key', OWNER)]
                        status, body, _ = request(port, '/api/dictation/status', headers=headers)
                        self.assertEqual(status, 200)
                        self.assertEqual(json.loads(body)['state'], 'disabled' if built_demo or server_demo else 'not_installed')
                        for action in ('start', 'audio', 'events', 'stop', 'cancel', 'reset'):
                            status, _, _ = request(port, '/api/dictation/' + action, 'POST',
                                                   headers + [('Content-Length', '262145'), ('Content-Type', 'application/octet-stream')])
                            self.assertEqual(status, 503, action)

    def test_router_and_exact_asset_guards_have_causal_checks(self):
        old = "        if self.path.startswith('/api/dictation/'):\n            return self.dictation_http()\n        if self.path.startswith('/api/attachments/'):\n            return self.attachments_http()\n        self.send_error(501, \"Unsupported method\")"
        self.assertIn(old, SERVER_SOURCE)
        with self.assertRaises(AssertionError):
            self.assert_all_method_auth(lambda source: source.replace(old, '        self.send_error(501, "Unsupported method")', 1))
        old = "            if self.path != '/dictation-worklet.js':\n                return self.send(404, b'not found')\n"
        self.assertIn(old, SERVER_SOURCE)
        with self.assertRaises(AssertionError):
            self.assert_fixed_routes(lambda source: source.replace(old, '', 1))


if __name__ == '__main__':
    unittest.main()
