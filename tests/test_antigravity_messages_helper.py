"""The receive pipe against fictional claims and a fake executable only."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
spec = importlib.util.spec_from_file_location('fictional_messages_helper', ROOT / 'integrations/antigravity-messages/helper.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.claim = dict(request_id=str(uuid.uuid4()), chat_id=str(uuid.uuid4()),
                          envelope='Fictional envelope; $(never a shell).', token='a' * 64)

    def echo(self, **changes):
        value = dict(recipientId=self.claim['chat_id'], content=self.claim['envelope'])
        value.update(changes)
        return json.dumps(dict(response=dict(sendMessage=value))).encode()

    def test_only_zero_with_same_uuid_json_echo_is_accepted(self):
        for code, stdout, expected in ((0, self.echo(), 'accepted'),
                (1, self.echo(), 'unknown'), (0, self.echo(recipientId=str(uuid.uuid4())), 'unknown'),
                (0, b'not JSON', 'unknown'), (0, b'[' * 1200 + b']' * 1200, 'unknown'), (0, b'{}', 'unknown'),
                (0, b'{"response":{"sendMessage":{"recipientId":"wrong","recipientId":"' + self.claim['chat_id'].encode() + b'"}}}', 'unknown')):
            with self.subTest(code=code, stdout=stdout):
                process = Mock(returncode=code); process.communicate.return_value = (stdout, None)
                with patch.object(helper.subprocess, 'Popen', return_value=process) as start:
                    self.assertEqual(helper.deliver(self.claim), expected)
                self.assertEqual(start.call_count, 1)
                self.assertEqual(start.call_args.args[0], ['agentapi', 'send-message', self.claim['chat_id'], self.claim['envelope']])
                self.assertNotIn('shell', start.call_args.kwargs)

    def test_exec_failure_only_is_failed_and_a_started_timeout_is_unknown(self):
        with patch.object(helper.subprocess, 'Popen', side_effect=FileNotFoundError('fictional missing executable')) as start:
            self.assertEqual(helper.deliver(self.claim), 'failed'); self.assertEqual(start.call_count, 1)
        process = Mock(); process.communicate.side_effect = [subprocess.TimeoutExpired('fictional', 10), (b'', None)]
        with patch.object(helper.subprocess, 'Popen', return_value=process) as start:
            self.assertEqual(helper.deliver(self.claim), 'unknown'); self.assertEqual(start.call_count, 1)
        process.kill.assert_called_once()

    def test_invalid_targets_and_arguments_never_execute(self):
        for changes in (dict(chat_id='a:' + self.claim['chat_id']), dict(request_id='invalid'),
                        dict(token=''), dict(envelope='bad\x00argument'), dict(envelope='x' * (helper.ENVELOPE_LIMIT + 1))):
            with patch.object(helper.subprocess, 'Popen', side_effect=AssertionError('Invalid claim executed')):
                self.assertEqual(helper.deliver(dict(self.claim, **changes)), 'unknown')

    def test_existing_unicode_bridge_limit_fits_the_claim_and_json_budgets(self):
        claim = dict(self.claim, envelope='Fictional attribution.\n' + '😀' * 16000)
        self.assertTrue(helper.valid_claim(claim))
        self.assertLess(len(json.dumps({'claim': claim}).encode()), helper.LIMIT)

    def test_one_consumed_claim_has_one_result_and_a_lost_report_never_repeats_delivery(self):
        config = dict(version=1, port=12345, key='b' * 64)
        calls = []
        def request(configuration, route, body):
            self.assertEqual(configuration, config); calls.append((route, body))
            if route == 'poll': return {'claim': self.claim} if len(calls) == 1 else {'claim': None}
            raise OSError('Fictional lost report')
        with patch.object(helper, 'configuration', return_value=config), patch.object(helper, 'request', side_effect=request), \
                patch.object(helper, 'deliver', return_value='unknown') as deliver:
            with self.assertRaises(OSError): helper.poll_once('/fictional/home')
            helper.poll_once('/fictional/home')
            deliver.assert_called_once_with(self.claim)
        self.assertEqual(calls[1], ('report', dict(request_id=self.claim['request_id'], token=self.claim['token'], result='unknown')))

    def test_http_uses_fixed_loopback_and_only_scoped_bearer_auth(self):
        config = dict(version=1, port=12345, key='c' * 64)
        response = Mock(status=200); response.read.return_value = b'{"claim":null}'
        client = Mock(); client.getresponse.return_value = response
        with patch.object(helper.http.client, 'HTTPConnection', return_value=client) as connect:
            self.assertEqual(helper.request(config, 'poll', {}), {'claim': None})
        connect.assert_called_once_with('127.0.0.1', 12345, timeout=10)
        self.assertEqual(client.request.call_args.args[:2], ('POST', '/antigravity-messages/poll'))
        self.assertEqual(client.request.call_args.args[3]['Authorization'], 'Bearer ' + config['key'])
        client.close.assert_called_once()

    @unittest.skipIf(os.name == 'nt', 'The executable fixture uses a POSIX shebang; mapping above runs everywhere')
    def test_fake_agentapi_on_path_receives_exact_id_and_literal_text_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary); executable = folder / 'agentapi'; count = folder / 'count'
            executable.write_text('#!' + sys.executable + '\nimport json,os,sys\n'
                'with open(os.environ["FICTIONAL_COUNT"],"a") as out: out.write("1")\n'
                'assert sys.argv[1]=="send-message" and len(sys.argv)==4\n'
                'print(json.dumps({"response":{"sendMessage":{"recipientId":sys.argv[2],"content":sys.argv[3]}}}))\n')
            executable.chmod(0o700)
            with patch.dict(os.environ, PATH=str(folder) + os.pathsep + os.environ.get('PATH', ''), FICTIONAL_COUNT=str(count)):
                self.assertEqual(helper.deliver(self.claim), 'accepted')
            self.assertEqual(count.read_text(), '1')


if __name__ == '__main__':
    unittest.main()
