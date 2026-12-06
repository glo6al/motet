"""All HTTP method labels use the real handlers with fictional memory sockets.

No live socket, private state, observer or native program is started. Only the
existing isolated class compiler is reused; capture runs against made-up source
frames in the running checkout, and the original error printer is mocked.
"""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_faults
import test_dictation_server as http_fixtures


class FaultRouteTests(unittest.TestCase):
    def setUp(self):
        self.saved = []
        self.capture = motet_faults.Capture(self.saved.append)
        self.scope = http_fixtures.actual_scope()
        self.scope['FAULT_CAPTURE'] = self.capture
        self.namespace = {}
        exec(compile("def fail():\n    raise ValueError('A fictional fault.')\n",
                     str(ROOT / 'src/server.py'), 'exec'), self.namespace)
        try:
            self.namespace['fail']()
        except ValueError:
            self.info = sys.exc_info()

    def connection(self, request):
        connection = mock.Mock()
        connection.makefile.return_value = io.BytesIO(request)
        connection.gettimeout.return_value = 15
        return connection

    def request(self, method, path, *, close=True):
        return (method + ' ' + path + ' HTTP/1.1\r\nHost: localhost:0\r\n'
                + 'Content-Length: 0\r\n' + ('Connection: close\r\n' if close else '')
                + '\r\n').encode('ascii')

    def test_all_seven_methods_set_fixed_labels_and_clear_on_success(self):
        cases = (
            ('GET', '/api/attachments/drafts/sentinel-private-slug', 'GET /api/attachments/drafts/<id>'),
            ('POST', '/api/attachments/drafts', 'POST /api/attachments/drafts'),
            ('PUT', '/api/attachments/drafts/sentinel-private-slug/uploads/sentinel-file',
             'PUT /api/attachments/drafts/<id>/uploads/<id>'),
            ('PATCH', '/api/attachments/drafts/sentinel-private-slug', 'PATCH /api/attachments/drafts/<id>'),
            ('DELETE', '/api/attachments/drafts/sentinel-private-slug', 'DELETE /api/attachments/drafts/<id>'),
            ('HEAD', '/api/attachments/drafts/sentinel-private-slug', 'HEAD other'),
            ('OPTIONS', '/api/attachments/drafts/sentinel-private-slug', 'OPTIONS other'),
        )
        capture, info = self.capture, self.info
        class Handler(self.scope['H']):
            def attachments_http(self):
                capture.record_request(info)
                self.send(200, b'A fictional response.')
        for method, path, expected in cases:
            with self.subTest(method=method):
                before = len(self.saved)
                Handler(self.connection(self.request(method, path + '?private=sentinel-query')), ('127.0.0.1', 0), None)
                self.assertEqual(len(self.saved), before + 1)
                self.assertEqual(self.saved[-1]['label'], expected)
                capture.record_request(info)
                self.assertEqual(len(self.saved), before + 1, 'Successful request retained a label')
        encoded = json.dumps(self.saved)
        for sentinel in ('sentinel-private-slug', 'sentinel-file', 'sentinel-query'):
            self.assertNotIn(sentinel, encoded)

    def test_failing_patch_uses_its_own_label_on_new_and_keep_alive_connections(self):
        fail = self.namespace['fail']
        class Handler(self.scope['H']):
            def attachments_http(self):
                if self.command == 'PATCH':
                    fail()
                self.send(200, b'A fictional response.')
        path = '/api/attachments/drafts/sentinel-private-slug'
        listener = object.__new__(self.scope['Server'])
        for keep_alive in (False, True):
            with self.subTest(keep_alive=keep_alive):
                before = len(self.saved)
                request = self.request('PATCH', path)
                if keep_alive:
                    request = self.request('GET', path, close=False) + request
                with mock.patch.object(ThreadingHTTPServer, 'handle_error'):
                    try:
                        Handler(self.connection(request), ('127.0.0.1', 0), None)
                    except ValueError:
                        self.scope['Server'].handle_error(listener, None, ('fictional-client', 0))
                    else:
                        self.fail('Fictional PATCH did not fail')
                self.assertEqual(len(self.saved), before + 1)
                self.assertEqual(self.saved[-1]['label'], 'PATCH /api/attachments/drafts/<id>')
                self.capture.record_request(self.info)
                self.assertEqual(len(self.saved), before + 1, 'Error handler retained a label')
        self.assertNotIn('sentinel-private-slug', json.dumps(self.saved))

    def test_request_start_clears_a_stale_label_before_parsing(self):
        fail = self.namespace['fail']
        class Handler(self.scope['H']):
            def parse_request(self):
                fail()
        self.capture.set_request('GET', '/officer/self')
        listener = object.__new__(self.scope['Server'])
        with mock.patch.object(ThreadingHTTPServer, 'handle_error'):
            try:
                Handler(self.connection(self.request('PATCH', '/unclassified')), ('127.0.0.1', 0), None)
            except ValueError:
                self.scope['Server'].handle_error(listener, None, ('fictional-client', 0))
            else:
                self.fail('Fictional parser did not fail')
        self.assertEqual(self.saved, [], 'An unclassified request borrowed the previous label')

    def test_error_printer_failure_still_clears_the_request_label(self):
        self.capture.set_request('DELETE', '/api/attachments/drafts/sentinel-private-slug')
        listener = object.__new__(self.scope['Server'])
        with mock.patch.object(ThreadingHTTPServer, 'handle_error', side_effect=RuntimeError('Fictional printer failure')):
            try:
                self.namespace['fail']()
            except ValueError:
                with self.assertRaisesRegex(RuntimeError, 'Fictional printer failure'):
                    self.scope['Server'].handle_error(listener, None, ('fictional-client', 0))
        self.assertEqual(len(self.saved), 1)
        self.capture.record_request(self.info)
        self.assertEqual(len(self.saved), 1)

    def test_worker_cleanup_clears_labels_on_success_and_failure(self):
        listener = object.__new__(self.scope['Server'])
        for error in (None, ValueError('Fictional worker failure')):
            with self.subTest(failed=error is not None):
                self.scope['Server'].active = 1
                def worker(*args):
                    self.capture.set_request('GET', '/officer/self')
                    if error is not None:
                        raise error
                with mock.patch.object(ThreadingHTTPServer, 'process_request_thread', side_effect=worker):
                    if error is None:
                        listener.process_request_thread(None, None)
                    else:
                        with self.assertRaises(ValueError):
                            listener.process_request_thread(None, None)
                self.assertEqual(self.scope['Server'].active, 0)
                self.capture.record_request(self.info)
                self.assertEqual(self.saved, [])


if __name__ == '__main__':
    unittest.main()
