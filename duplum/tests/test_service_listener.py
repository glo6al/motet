"""Compare the stand-alone route table with the handlers it delegates to."""
from email.message import Message
from functools import partial
from io import BytesIO
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from duplum import antigravity_delivery, claude_delivery, peer_bridge, peer_reply_delivery
from duplum.service_listener import ROUTES, _ProductionHandler


PORT = 9417


def response(handler, *, run=None):
    if run is None:
        run = lambda request: getattr(request, 'do_' + request.command)()
    run(handler)
    return handler.send.call_args.args[:2]


class ServiceListenerTests(unittest.TestCase):
    def setUp(self):
        shared = Mock()
        shared.challenge.side_effect = peer_bridge.PeerError(403, 'Fixture credential refused.')
        claude = Mock()
        claude.call.side_effect = claude_delivery.ModError(403, 'Fixture binding refused.')
        helper = Mock()
        helper.authenticate.side_effect = peer_bridge.PeerError(403, 'Fixture helper refused.')
        reply = Mock()
        reply.challenge.side_effect = peer_bridge.PeerError(410, 'Fixture hook retired.')
        self.claude = claude
        self.handlers = {
            'shared': partial(peer_bridge.handle_shared_http, bridge=shared),
            'claude': partial(claude_delivery.handle_http, service=claude, agents=[]),
            'antigravity': partial(antigravity_delivery.handle_http, service=helper),
            'reply': partial(peer_reply_delivery.handle_http, delivery=reply),
        }

    def handler(self, path, method='POST', *, size=2, extra=(), ready=True):
        handler = object.__new__(_ProductionHandler)
        handler.path, handler.command = path, method
        handler.request_body_rejected = handler.close_connection = False
        handler.rfile, handler.connection = BytesIO(b'{}'), Mock()
        handler.send = Mock(side_effect=lambda status, body, *args: (status, body))
        handler.headers = Message()
        handler.headers['Host'] = f'127.0.0.1:{PORT}'
        handler.headers['Content-Length'] = str(size)
        for key, value in extra:
            handler.headers[key] = value
        handler.server = SimpleNamespace(server_address=('127.0.0.1', PORT), admission_stopped=Event(),
                                         handlers=self.handlers, owner=Mock(), ready=lambda: ready)
        return handler

    def test_route_table_has_each_protocol_leaf_and_exact_dispatch(self):
        paths = {(route.method, route.path) for route in ROUTES}
        self.assertEqual((len(paths), len(ROUTES)), (43, 43))
        self.assertEqual({route.path for route in ROUTES if route.family == 'claude'}, {
            '/claude-mod/' + op for op in ('setup', 'enroll', 'register', 'connect', 'poll', 'event',
                                           'disconnect', 'decision')})
        for route in ROUTES:
            with self.subTest(route=route):
                handler = self.handler(route.path, route.method)
                if route.family in self.handlers:
                    baseline = self.handler(route.path, route.method)
                    actual = response(handler)
                    self.assertEqual(actual, response(baseline, run=self.handlers[route.family]))
                    self.assertIn(actual[0], route.refusals)
                    self.assertEqual(handler.request_body_limit, route.max_body)
                elif route.family == 'owner':
                    handler.do_POST()
                    handler.server.owner.handle.assert_called_once_with(handler)
                elif route.family == 'legacy':
                    self.assertEqual(response(handler), (410, b'{"error":"Legacy peer endpoints are disabled."}'))
                else:
                    self.assertEqual(response(handler), (404, b'{"error":"Not found."}'))

    def test_legacy_family_wrong_paths_and_limits_are_kept(self):
        prefixes = ('/bridge/v2/', '/claude-mod/', '/antigravity-messages/', '/peer-reply/v1/', '/peer/')
        underlying = [self.handlers['shared'], self.handlers['claude'], None, self.handlers['reply'],
                      partial(peer_bridge.handle_http, bridge=Mock())]
        for prefix, baseline in zip(prefixes, underlying):
            with self.subTest(prefix=prefix):
                path = prefix + 'fictional-unknown'
                actual = response(self.handler(path))
                self.assertEqual(actual[0], 403)
                self.assertEqual(actual, (403, b'forbidden') if baseline is None
                                 else response(self.handler(path), run=baseline))
        for route in ROUTES:
            if route.family in ('shared', 'reply'):
                with self.subTest(route=route):
                    handler = self.handler(route.path, size=route.max_body + 1)
                    expected = response(self.handler(route.path, size=route.max_body + 1),
                                        run=self.handlers[route.family])
                    self.assertEqual(response(handler), expected)
                    self.assertEqual(expected[0], 413)
                    self.assertTrue(handler.request_body_rejected)

    def test_claude_pairing_ignores_page_key_but_refuses_any_authorization(self):
        for name in ('setup', 'enroll'):
            path = '/claude-mod/' + name
            for additions in ((('X-Live-Room-Key', 'fictional page key'),),
                              (('Authorization', 'Bearer fictional'),)):
                with self.subTest(name=name, header=additions[0][0]):
                    self.claude.call.reset_mock()
                    actual = response(self.handler(path, extra=additions))
                    reached = self.claude.call.called
                    self.assertEqual(actual, response(self.handler(path, extra=additions), run=self.handlers['claude']))
                    self.assertEqual(reached, additions[0][0] != 'Authorization')

    def test_motet_admin_get_keeps_both_original_refusals(self):
        root = Path(__file__).resolve().parents[2]
        with patch.object(sys, 'path', [str(root / 'src'), *sys.path]):
            from peer_admin_host import handle_http
        for route in ROUTES:
            if not route.path.startswith('/bridge-admin/v1/') or route.method != 'GET':
                continue
            for key, expected in (((), 403), ((('X-Live-Room-Key', 'fixture pass'),), 400)):
                with self.subTest(route=route, expected=expected):
                    handler = self.handler(route.path, 'GET', extra=key)
                    self.assertEqual(handle_http(handler, None, 'fixture pass', PORT)[0], expected)
                    self.assertEqual(response(handler), (404, b'{"error":"Not found."}'))

    def test_stop_closes_bridge_admission_while_owner_still_answers(self):
        for ready, stop_requested in ((False, False), (True, True)):
            handler = self.handler('/claude-mod/poll', ready=ready)
            handler.server.owner.stop_requested = stop_requested
            handler.server.handlers['claude'] = Mock(side_effect=AssertionError('bridge admitted during stop'))
            self.assertEqual(response(handler)[0], 503)
            self.assertTrue(handler.request_body_rejected)
        handler = self.handler('/duplum/owner/v1/status', ready=False)
        handler.server.owner.stop_requested = True
        handler.do_POST()
        handler.server.owner.handle.assert_called_once_with(handler)
