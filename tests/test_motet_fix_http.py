"""Owner-only loop routes with actual pass/Host checks and a fake service."""
from email.message import Message
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_fix_http as boundary
from motet_fix_settings import SettingsError
import test_dictation_server as http_fixtures

SCOPE = http_fixtures.actual_scope()
OWNER = http_fixtures.OWNER
REPORT = '1234abcd'
OP = 'fictional-operation'
COMMIT = 'a' * 40


class Handler:
    host_ok = SCOPE['H'].host_ok
    owner_keyed = SCOPE['H'].owner_keyed
    def __init__(self, *, method='GET', path='/officer/fixes', data=None, raw=None, headers=None):
        self.command, self.path = method, path
        self.headers = Message()
        default = [('Host', 'localhost:0'), ('X-Live-Room-Key', OWNER)]
        if method == 'POST':
            raw = raw if raw is not None else json.dumps(data if data is not None else {}).encode()
            default += [('Content-Length', str(len(raw))), ('Content-Type', 'application/json')]
        self.rfile = io.BytesIO(raw or b'')
        for key, value in (default if headers is None else headers): self.headers[key] = value
        self.connection = Mock()
        self.responses = []
        self.close_connection = False
    def send(self, status, body, content_type):
        self.responses.append((status, json.loads(body), content_type))


def service():
    value = Mock()
    value.status.return_value = {'reports': [], 'schemaVersion': 8}
    value.choose_folder.return_value = {'code_folder': {'selection': None}}
    value.fix.return_value = {'state': 'starting'}
    value.merge.return_value = {'state': 'merging'}
    value.dismiss.return_value = {'state': 'dismissed'}
    return value


def call(handler, target=None, method=None):
    target = target if target is not None else service()
    boundary.handle_http(handler, target, method or handler.command)
    assert len(handler.responses) == 1
    return handler.responses[0], target


class FixHTTPTests(unittest.TestCase):
    def test_missing_hook_duplicate_keys_and_foreign_hosts_or_origins_have_no_effect(self):
        cases = (
            [('Host', 'localhost:0')],
            [('Host', 'localhost:0'), ('X-Live-Room-Key', 'fictional-hook-key')],
            [('Host', 'localhost:0'), ('X-Live-Room-Key', OWNER), ('X-Live-Room-Key', OWNER)],
            [('Host', 'foreign.invalid'), ('X-Live-Room-Key', OWNER)],
            [('Host', 'localhost:0'), ('Host', 'localhost:0'), ('X-Live-Room-Key', OWNER)],
            [('Host', 'localhost:0'), ('Origin', 'https://foreign.invalid'), ('X-Live-Room-Key', OWNER)],
            [('Host', 'localhost:0'), ('Origin', 'http://localhost:0'), ('Origin', 'http://localhost:0'), ('X-Live-Room-Key', OWNER)],
        )
        for headers in cases:
            for path in ('/officer/fixes/folder', '/officer/fixes/action'):
                with self.subTest(headers=len(headers), path=path):
                    handler = Handler(method='POST', path=path, raw=b'not JSON', headers=headers)
                    result, target = call(handler)
                    self.assertEqual(result[0], 403)
                    self.assertEqual(target.mock_calls, [])
                    self.assertEqual(handler.rfile.tell(), 0)
                    self.assertTrue(handler.close_connection)

    def test_authorized_get_calls_status_and_forces_schema_version_one(self):
        handler = Handler()
        result, target = call(handler)
        self.assertEqual(result[0], 200)
        self.assertEqual(result[1], {'reports': [], 'schemaVersion': 1})
        target.status.assert_called_once_with()
        self.assertIn('application/json', result[2])

    def test_each_owner_action_has_one_bound_call(self):
        for action in ('fix', 'merge', 'dismiss'):
            data = {'action': action, 'id': REPORT, 'op_id': OP}
            if action == 'merge': data['commit'] = COMMIT
            with self.subTest(action=action):
                result, target = call(Handler(method='POST', path='/officer/fixes/action', data=data))
                self.assertEqual(result[0], 200)
                expected = (REPORT, COMMIT, OP) if action == 'merge' else (REPORT, OP)
                getattr(target, action).assert_called_once_with(*expected)
                self.assertEqual(len(target.mock_calls), 1)

    def test_folder_choice_accepts_only_identified_folder_or_none(self):
        for data in ({'folderId': None}, {'folderId': 'a' * 64, 'folderRevision': 'b' * 64}):
            result, target = call(Handler(method='POST', path='/officer/fixes/folder', data=data))
            self.assertEqual(result[0], 200)
            target.choose_folder.assert_called_once_with(data)
        for data in ({'path': 'a private pathname'}, {'folderId': None, 'folderRevision': 'b' * 64},
                     {'folderId': 'a' * 64}, {'folderId': 'a' * 64, 'folderRevision': 'b' * 64, 'path': 'ignored'}):
            with self.subTest(keys=list(data)):
                result, target = call(Handler(method='POST', path='/officer/fixes/folder', data=data))
                self.assertEqual(result[0], 400)
                self.assertEqual(target.mock_calls, [])

    def test_action_keys_identity_and_exact_reviewed_commit_are_required(self):
        good = {'action': 'fix', 'id': REPORT, 'op_id': OP}
        cases = ({**good, 'extra': True}, {**good, 'commit': COMMIT}, {**good, 'action': 'stop'},
                 {**good, 'id': 'invalid'}, {**good, 'op_id': ''}, {**good, 'op_id': 'x\0y'},
                 {**good, 'action': 'merge'}, {**good, 'action': 'merge', 'commit': 'f' * 39},
                 {**good, 'action': 'merge', 'commit': COMMIT, 'approved': True})
        for data in cases:
            with self.subTest(action=data['action'], keys=len(data)):
                result, target = call(Handler(method='POST', path='/officer/fixes/action', data=data))
                self.assertEqual(result[0], 400)
                self.assertEqual(target.mock_calls, [])

    def test_routes_and_http_methods_are_strict_before_any_service_access(self):
        cases = (('GET', '/officer/fixes?x=1', 400), ('GET', '/officer/fixes?', 400),
                 ('GET', '/officer/fixes#x', 400), ('GET', '/officer/%66ixes', 400),
                 ('GET', 'http://localhost:0/officer/fixes', 400), ('GET', '/officer/fixes/folder', 404),
                 ('POST', '/officer/fixes', 404), ('PATCH', '/officer/fixes/action', 404),
                 ('DELETE', '/officer/fixes', 404), ('GET', '/officer/fixes/', 404))
        for method, path, status in cases:
            with self.subTest(method=method, path=path):
                result, target = call(Handler(method=method, path=path))
                self.assertEqual(result[0], status)
                self.assertEqual(target.mock_calls, [])
        result, target = call(Handler(), method='POST')
        self.assertEqual(result[0], 400); self.assertEqual(target.mock_calls, [])

    def test_framing_types_and_get_bodies_are_refused_without_service_calls(self):
        owner = [('Host', 'localhost:0'), ('X-Live-Room-Key', OWNER)]
        post_headers = (
            [], [('Content-Length', '2'), ('Content-Length', '2')], [('Transfer-Encoding', 'chunked')],
            [('Content-Length', str(boundary.MAX_BODY + 1)), ('Content-Type', 'application/json')],
            [('Content-Length', '2'), ('Content-Type', 'text/plain')],
        )
        for headers in post_headers:
            result, target = call(Handler(method='POST', path='/officer/fixes/action', raw=b'{}', headers=owner + headers))
            self.assertIn(result[0], (400, 413)); self.assertEqual(target.mock_calls, [])
        for headers in ([('Content-Length', '1')], [('Content-Length', '0'), ('Content-Length', '0')],
                        [('Transfer-Encoding', 'chunked')]):
            result, target = call(Handler(headers=owner + headers, raw=b'x'))
            self.assertEqual(result[0], 400); self.assertEqual(target.mock_calls, [])

    def test_duplicate_nonfinite_truncated_and_nonobject_json_are_refused(self):
        for raw in (b'{"action":"fix","action":"merge"}', b'{"x":NaN}', b'{"x":1e9999}', b'[]', b'null', b'{'):
            with self.subTest(raw_size=len(raw)):
                result, target = call(Handler(method='POST', path='/officer/fixes/action', raw=raw))
                self.assertEqual(result[0], 400); self.assertEqual(target.mock_calls, [])
        owner = [('Host', 'localhost:0'), ('X-Live-Room-Key', OWNER),
                 ('Content-Length', '3'), ('Content-Type', 'application/json')]
        result, target = call(Handler(method='POST', path='/officer/fixes/action', raw=b'{}', headers=owner))
        self.assertEqual(result[0], 400); self.assertEqual(target.mock_calls, [])

    def test_fixed_service_refusals_are_returned_and_raw_failures_are_hidden(self):
        target = service(); target.fix.side_effect = SettingsError('folder_changed', 'The code folder is no longer available. Choose it again.')
        result, _ = call(Handler(method='POST', path='/officer/fixes/action', data={'action': 'fix', 'id': REPORT, 'op_id': OP}), target)
        self.assertEqual(result[0], 409)
        self.assertEqual(result[1]['error']['code'], 'folder_changed')
        target = service(); target.status.side_effect = OSError('A private pathname and transport detail')
        result, _ = call(Handler(), target)
        self.assertEqual(result[0], 503)
        self.assertNotIn('private pathname', json.dumps(result))
        self.assertEqual(result[1]['error']['message'], 'Self fixes are unavailable.')

    def test_absent_service_does_not_bypass_owner_authentication(self):
        handler = Handler()
        boundary.handle_http(handler, None, 'GET')
        self.assertEqual(handler.responses[0][0], 503)
        handler = Handler(headers=[('Host', 'localhost:0')])
        boundary.handle_http(handler, None, 'GET')
        self.assertEqual(handler.responses[0][0], 403)


if __name__ == '__main__': unittest.main()
