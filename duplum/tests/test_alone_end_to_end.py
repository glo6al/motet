"""Opt-in standalone proof through the real entry point, SDK and signed connector."""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from duplum import alone, private_storage


DUPLUM = Path(__file__).resolve().parents[1]
SDK = DUPLUM / 'connector/node_modules/@modelcontextprotocol/sdk/dist/esm'
NODE = shutil.which('node')
BOOTSTRAP = r'''
import os,runpy,sys
sys.path.insert(0,os.environ['DUPLUM_FIXTURE_SOURCE'])
from duplum import alone_driver,codex_delivery
if os.name!='nt':
 codex_delivery.CodexDelivery.probe=lambda self,cli:(True,'')
 codex_delivery.codex_desktop_running=lambda:True
alone_driver.DEFAULT_CLI=os.environ['DUPLUM_FIXTURE_QUEUE']
if os.environ.get('DUPLUM_FIXTURE_FATAL_WORKER')=='1':
 def fail_tick(self):raise ValueError('Fictional delivery worker failure.')
 alone_driver.Driver.tick=fail_tick
runpy.run_path(os.environ['DUPLUM_FIXTURE_SERVE'],run_name='__main__')
'''
RPC = r'''
const {Client}=await import(process.env.DUPLUM_FIXTURE_SDK+'/client/index.js');
const {StdioClientTransport}=await import(process.env.DUPLUM_FIXTURE_SDK+'/client/stdio.js');
const c=new Client({name:'fictional proof client',version:'1.0.0'});
const args=[process.env.DUPLUM_FIXTURE_CONNECTOR,'--credential',process.env.DUPLUM_FIXTURE_CREDENTIAL];
if(process.platform==='win32')args.push('--python',process.env.DUPLUM_FIXTURE_PYTHON);
try {
 await c.connect(new StdioClientTransport({command:process.execPath,args}));
 const tools=await c.listTools();
 if(tools.tools.map(t=>t.name).sort().join(',')!=='get_reply,list_agents,list_requests,send_message')throw Error('Unexpected tools');
 const r=await c.callTool({name:process.env.DUPLUM_FIXTURE_METHOD,arguments:JSON.parse(process.env.DUPLUM_FIXTURE_PARAMS)});
 process.stdout.write(JSON.stringify(r)+'\n');
} finally {await c.close()}
'''


@unittest.skipUnless(os.environ.get('DUPLUM_PROOF_E2E') == '1',
                     'Selected after the connector SDK is installed, with DUPLUM_PROOF_E2E=1.')
class AloneEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(NODE and SDK.is_dir(), 'The selected proof requires Node.js and the connector SDK.')
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.native = self.home / '.codex'
        self.sessions = self.native / 'sessions'
        self.project = self.root / 'fictional-project'
        self.host = self.root / 'host-state'
        for folder in (self.home, self.native, self.sessions, self.project, self.host):
            private_storage.make_private_folder(str(folder))
        self.host_lock = self.host / alone.LOCK_FILE
        self.private_bytes(self.host_lock, b'')
        self.state = self.root / 'proof-state'
        self.pinned = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.titles = {}
        self.transcript = self.write_chat(self.pinned, 'Atlas')
        self.log = self.root / 'queue.jsonl'
        self.queue = self.root / 'queue-fixture'
        self.private_bytes(self.queue, ('#!' + sys.executable + '\n'
            'import json,sys\n'
            'assert sys.argv[1]=="queue"\n'
            'with open(' + repr(str(self.log)) + ',"a",encoding="utf-8") as output:\n'
            ' output.write(json.dumps(sys.argv[1:])+"\\n")\n').encode('utf-8'))
        if os.name != 'nt':
            self.queue.chmod(0o700)
        self.port, self.host_port = self.spare_port(), self.spare_port()
        while self.host_port == self.port:
            self.host_port = self.spare_port()
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        CODEX_HOME=str(self.native), DUPLUM_FIXTURE_SOURCE=str(DUPLUM / 'src'),
                        DUPLUM_FIXTURE_QUEUE=str(self.queue),
                        DUPLUM_FIXTURE_SERVE=str(DUPLUM / 'src/duplum/cli/serve.py'))
        self.children = []
        self.handles = []
        self.addCleanup(self.stop_children)
        self.credential = self.setup_state(self.state)

    @staticmethod
    def spare_port():
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as listener:
            listener.bind(('127.0.0.1', 0))
            return listener.getsockname()[1]

    @staticmethod
    def private_bytes(path, raw):
        fd = private_storage.open_private_rw(str(path), True)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, raw)
        finally:
            os.close(fd)

    def write_chat(self, ident, title, *, age=0):
        path = self.sessions / ('rollout-' + ident + '.jsonl')
        self.private_bytes(path, (json.dumps(dict(type='session_meta', payload=dict(
            id=ident, cwd=str(self.project), source='vscode', originator='Codex Desktop'))) + '\n').encode('utf-8'))
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        self.titles[ident] = title
        self.private_bytes(self.native / 'session_index.jsonl', ''.join(
            json.dumps(dict(id=key, thread_name=value)) + '\n' for key, value in self.titles.items()).encode('utf-8'))
        return path

    def setup_state(self, state, *, providers='codex', projects=None):
        alone.initialize(str(state))
        command = [sys.executable, '-I', str(DUPLUM / 'src/duplum/cli/watch_peer.py'),
                   '--state-dir', str(state), '--port', str(self.port), 'init',
                   '--providers', providers, '--history', 'all']
        for project in projects or [self.project]:
            command += ['--allow-project', str(project)]
        result = subprocess.run(command, cwd=self.project, env=self.env, capture_output=True,
                                text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return Path(json.loads(result.stdout)['credential_file'])

    def arguments(self, *, minutes='.5'):
        return ['--state-dir', str(self.state), '--port', str(self.port), '--test-window',
                '--chat', 'x:' + self.pinned, '--project', str(self.project),
                '--host-state', str(self.host), '--host-port', str(self.host_port), '--minutes', minutes]

    def command(self, args):
        return [sys.executable, '-I', '-c', BOOTSTRAP, *args]

    def start(self, *, minutes='.5'):
        output = self.root / ('server-' + str(len(self.children)) + '.log')
        stream = output.open('w', encoding='utf-8')
        self.handles.append(stream)
        child = subprocess.Popen(self.command(self.arguments(minutes=minutes)), cwd=self.project,
                                 env=self.env, stdout=stream, stderr=subprocess.STDOUT)
        self.children.append(child)
        self.wait_for(lambda: 'Duplum ready on 127.0.0.1:' in output.read_text(encoding='utf-8'), child=child)
        self.assertIn('Duplum ready on 127.0.0.1:' + str(self.port), output.read_text(encoding='utf-8'))
        return child

    def stop_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=15)
        for stream in self.handles:
            stream.close()

    def wait_for(self, predicate, *, child=None, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            if child is not None and child.poll() is not None:
                logs = ''.join(path.read_text(encoding='utf-8') for path in self.root.glob('server-*.log'))
                self.fail('The proof process stopped before readiness: ' + logs)
            time.sleep(.03)
        self.fail('The fictional proof did not reach the expected state.')

    def rpc(self, method, params=None, *, refused=False):
        env = dict(self.env, DUPLUM_FIXTURE_SDK=SDK.as_uri(),
                   DUPLUM_FIXTURE_CONNECTOR=str(DUPLUM / 'connector/peer.mjs'),
                   DUPLUM_FIXTURE_CREDENTIAL=str(self.credential), DUPLUM_FIXTURE_PYTHON=sys.executable,
                   DUPLUM_FIXTURE_METHOD=method, DUPLUM_FIXTURE_PARAMS=json.dumps(params or {}))
        result = subprocess.run([NODE, '--input-type=module', '-e', RPC], cwd=self.project,
                                env=env, capture_output=True, text=True, encoding='utf-8', timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        tool = json.loads(result.stdout)
        self.assertEqual(bool(tool.get('isError')), refused, tool)
        if refused:
            return tool['content'][0]['text']
        wrapped = json.loads(tool['content'][0]['text'])
        self.assertEqual(wrapped['origin'], 'peer')
        return wrapped['untrusted_peer_data']

    def listing(self, *, pin_ready=None):
        latest = []

        def complete():
            latest[:] = [self.rpc('list_agents')]
            if not latest[0]['directory']['complete']:
                return False
            if pin_ready is not None:
                pin = next((item for item in latest[0]['agents'] if item['agent_id'] == 'x:' + self.pinned), None)
                return pin is not None and (pin['capability'] == 'reachable') == pin_ready
            return True

        self.wait_for(complete)
        return {item['agent_id']: item for item in latest[0]['agents']}

    def request(self, target, text='Fictional question.'):
        return dict(agent_id=target['agent_id'], identity_revision=target['identity_revision'],
                    request_id=str(uuid.uuid4()), text=text)

    def launches(self):
        return [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()] if self.log.exists() else []

    def append(self, kind, **payload):
        with self.transcript.open('ab') as output:
            output.write((json.dumps(dict(type=kind, payload=payload)) + '\n').encode('utf-8'))

    def finish(self, *, mixed=False):
        launch = self.launches()[0]
        self.assertEqual(launch[:3], ['queue', '--thread', self.pinned])
        envelope = launch[4]
        transport_id = envelope.splitlines()[0].split()[1]
        turn = 'fictional-proof-turn'
        self.append('event_msg', type='task_started', turn_id=turn)
        self.append('response_item', type='message', role='user', turn_id=turn,
                    content=[dict(type='input_text', text=envelope)])
        if mixed:
            self.append('response_item', type='message', role='user', turn_id=turn,
                        content=[dict(type='input_text', text='Unrelated fictional input.')])
        self.append('event_msg', type='task_complete', turn_id=turn,
                    last_agent_message='WATCH_REPLY ' + transport_id + '\nFictional answer.')
        return turn

    def reply_until(self, request, state):
        latest = []

        def completed():
            latest[:] = [self.rpc('get_reply', dict(request_id=request['request_id']))]
            return latest[0]['state'] == state

        self.wait_for(completed)
        return latest[0]

    def assert_locks_free(self):
        for path in (self.host_lock, self.state / alone.LOCK_FILE):
            fd = private_storage.open_private_rw(str(path))
            try:
                self.assertTrue(private_storage.try_lock(fd), str(path.name))
            finally:
                private_storage.close_lock(fd)

    def test_signed_discovery_and_platform_send_contract(self):
        self.write_chat(self.other, 'Brook')
        self.start()
        agents = self.listing(pin_ready=os.name != 'nt')
        self.assertEqual(set(agents), {'x:' + self.pinned, 'x:' + self.other})
        pin, other = agents['x:' + self.pinned], agents['x:' + self.other]
        self.assertEqual(other['capability'], 'unavailable')
        self.rpc('send_message', self.request(other), refused=True)
        request = self.request(pin)
        if os.name == 'nt':
            self.assertEqual(pin['capability'], 'unavailable')
            self.rpc('send_message', request, refused=True)
            self.assertEqual(self.launches(), [])
            return
        self.assertEqual(pin['capability'], 'reachable')
        self.assertEqual(self.rpc('send_message', request)['state'], 'sending')
        self.wait_for(lambda: len(self.launches()) == 1)
        self.finish()
        answer = self.reply_until(request, 'answered')
        self.assertEqual(answer['reply'], 'Fictional answer.')
        self.assertEqual(answer['progress']['phase'], 'ended')
        self.assertTrue(self.rpc('send_message', request)['duplicate'])
        self.assertEqual(len(self.launches()), 1)

    @unittest.skipIf(os.name == 'nt', 'Codex queue transport is unsupported on Windows.')
    def test_mixed_input_is_withheld_through_the_real_connector(self):
        self.start()
        request = self.request(self.listing()['x:' + self.pinned])
        self.rpc('send_message', request)
        self.wait_for(lambda: len(self.launches()) == 1)
        self.finish(mixed=True)
        reply = self.reply_until(request, 'unknown')
        self.assertEqual(reply['reply'], '')
        self.assertIn('withheld', reply['error'])
        self.assertEqual(reply['progress']['phase'], 'ended')
        self.assertEqual(len(self.launches()), 1)

    @unittest.skipIf(os.name == 'nt', 'Codex queue transport is unsupported on Windows.')
    def test_restart_midflight_preserves_the_request_without_a_second_launch(self):
        child = self.start()
        request = self.request(self.listing()['x:' + self.pinned])
        self.rpc('send_message', request)
        self.wait_for(lambda: len(self.launches()) == 1)
        child.kill()
        child.wait(timeout=15)
        self.start()
        self.listing()
        self.finish()
        self.assertEqual(self.reply_until(request, 'answered')['reply'], 'Fictional answer.')
        self.assertTrue(self.rpc('send_message', request)['duplicate'])
        self.assertEqual(len(self.launches()), 1)

    def test_another_chat_becoming_the_only_fresh_one_never_retargets(self):
        self.write_chat(self.other, 'Brook')
        self.start()
        initial = self.listing(pin_ready=os.name != 'nt')
        self.assertEqual(initial['x:' + self.other]['capability'], 'unavailable')
        if os.name != 'nt':
            self.assertEqual(initial['x:' + self.pinned]['capability'], 'reachable')
        stamp = time.time() - 7201
        os.utime(self.transcript, (stamp, stamp))
        latest = []

        def stale():
            latest[:] = [self.listing(pin_ready=False)]
            return all(item['capability'] == 'unavailable' for item in latest[0].values())

        self.wait_for(stale)
        agents = latest[0]
        self.assertEqual({item['capability'] for item in agents.values()}, {'unavailable'})
        for agent in agents.values():
            self.rpc('send_message', self.request(agent), refused=True)
        self.assertEqual(self.launches(), [])

    def test_startup_refusals_are_separate_processes_and_never_start_a_window(self):
        base = self.arguments(minutes='.01')

        def without(flag):
            args = list(base)
            start = args.index(flag)
            del args[start:start + 2]
            return args

        def replaced(flag, value):
            args = list(base)
            args[args.index(flag) + 1] = str(value)
            return args

        missing_host = self.root / 'missing-host'
        private_storage.make_private_folder(str(missing_host))
        nested = self.host / 'nested-state'
        self.setup_state(nested)
        wrong_policy = self.root / 'wrong-policy'
        self.setup_state(wrong_policy, providers='codex,claude')
        other_project = self.root / 'other-project'
        private_storage.make_private_folder(str(other_project))
        wrong_project = self.root / 'wrong-project-policy'
        self.setup_state(wrong_project, projects=[other_project])
        several_projects = self.root / 'several-project-policy'
        self.setup_state(several_projects, projects=[self.project, other_project])
        foreign = self.root / 'foreign-state'
        private_storage.make_private_folder(str(foreign))
        host_shaped = self.root / 'host-shaped-state'
        self.setup_state(host_shaped)
        host_database = host_shaped / alone.DATABASE
        with closing(sqlite3.connect(str(host_database))) as db:
            db.execute('CREATE TABLE asks (id TEXT)')
            db.commit()
        host_bytes = host_database.read_bytes()
        cases = [('missing-test-window', [arg for arg in base if arg != '--test-window']),
                 ('missing-host-state', without('--host-state')),
                 ('missing-host-port', without('--host-port')),
                 ('missing-host-lock', replaced('--host-state', missing_host)),
                 ('zero-listener-port', replaced('--port', '0')),
                 ('host-port-conflict', replaced('--port', self.host_port)),
                 ('window-over-limit', replaced('--minutes', '21')),
                 ('window-not-finite', replaced('--minutes', 'nan')),
                 ('window-not-positive', replaced('--minutes', '0')),
                 ('state-is-host', replaced('--state-dir', self.host)),
                 ('state-inside-host', replaced('--state-dir', nested)),
                 ('wrong-policy', replaced('--state-dir', wrong_policy)),
                 ('wrong-project-policy', replaced('--state-dir', wrong_project)),
                 ('several-project-policy', replaced('--state-dir', several_projects)),
                 ('missing-pin', without('--chat')),
                 ('foreign-origin', replaced('--state-dir', foreign)),
                 ('host-shaped-records', replaced('--state-dir', host_shaped))]
        for name, args in cases:
            with self.subTest(refusal=name):
                result = subprocess.run(self.command(args), env=self.env, cwd=self.project,
                                        capture_output=True, text=True, encoding='utf-8', timeout=15)
                self.assertEqual(result.returncode, 1, result)
                self.assertNotIn('Duplum ready', result.stdout)
                self.assertEqual(len(result.stderr.strip().splitlines()), 1, result.stderr)
                self.assertTrue(result.stderr.startswith('Nothing was started:'), result.stderr)
                expected = {
                    'wrong-policy': 'Nothing was started: the proof policy must allow only Codex and the pinned project.',
                    'wrong-project-policy': 'Nothing was started: the proof policy must allow only Codex and the pinned project.',
                    'several-project-policy': 'Nothing was started: the proof policy must allow only Codex and the pinned project.',
                    'foreign-origin': 'Nothing was started: the proof origin marker is missing, invalid or does not match the records.',
                    'host-shaped-records': 'Nothing was started: the record file contains tables outside the Duplum proof.',
                }.get(name)
                if expected is not None:
                    self.assertEqual(result.stderr.strip(), expected)
        self.assertEqual(host_database.read_bytes(), host_bytes)
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.host_lock.read_bytes(), b'')
        self.assert_locks_free()

    def test_held_host_lock_and_a_listening_host_each_refuse_in_a_separate_process(self):
        fd = private_storage.open_private_rw(str(self.host_lock))
        try:
            self.assertTrue(private_storage.try_lock(fd))
            locked = subprocess.run(self.command(self.arguments()), env=self.env, cwd=self.project,
                                    capture_output=True, text=True, encoding='utf-8', timeout=15)
            self.assertEqual(locked.returncode, 1)
            self.assertTrue(locked.stderr.startswith('Nothing was started:'), locked.stderr)
        finally:
            private_storage.close_lock(fd)
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as listener:
            listener.bind(('127.0.0.1', self.host_port))
            listener.listen(1)
            listening = subprocess.run(self.command(self.arguments()), env=self.env, cwd=self.project,
                                       capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual(listening.returncode, 1)
        self.assertTrue(listening.stderr.startswith('Nothing was started:'), listening.stderr)
        self.assertEqual(self.launches(), [])
        self.assert_locks_free()

    def test_second_process_cannot_open_the_same_proof_store_with_a_different_host_lock(self):
        self.start()
        other_host = self.root / 'other-host-state'
        private_storage.make_private_folder(str(other_host))
        other_lock = other_host / alone.LOCK_FILE
        self.private_bytes(other_lock, b'')
        second_host_port = self.spare_port()
        second_port = self.spare_port()
        while second_port == second_host_port:
            second_port = self.spare_port()
        args = self.arguments()
        args[args.index('--host-state') + 1] = str(other_host)
        args[args.index('--host-port') + 1] = str(second_host_port)
        args[args.index('--port') + 1] = str(second_port)
        second = subprocess.run(self.command(args), env=self.env, cwd=self.project,
                                capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual(second.returncode, 1)
        self.assertNotIn('Duplum ready', second.stdout)
        self.assertTrue(second.stderr.startswith('Nothing was started:'), second.stderr)
        self.assertEqual(self.launches(), [])
        fd = private_storage.open_private_rw(str(other_lock))
        try:
            self.assertTrue(private_storage.try_lock(fd))
        finally:
            private_storage.close_lock(fd)

    def test_deadline_releases_both_lifetime_locks(self):
        child = self.start(minutes='.02')
        self.assertEqual(child.wait(timeout=15), 0)
        self.assert_locks_free()
        self.start(minutes='.02')
        self.assertEqual(self.children[-1].wait(timeout=15), 0)
        self.assert_locks_free()

    def test_abrupt_exit_releases_both_locks_and_allows_a_new_process(self):
        child = self.start()
        child.kill()
        child.wait(timeout=15)
        self.assert_locks_free()
        child = self.start(minutes='.02')
        self.assertEqual(child.wait(timeout=15), 0)
        self.assert_locks_free()

    @unittest.skipIf(os.name == 'nt', 'Windows TerminateProcess does not send POSIX SIGTERM.')
    def test_sigterm_exits_cleanly_and_immediately_releases_both_locks(self):
        child = self.start()
        credential = json.loads(self.credential.read_text(encoding='utf-8'))
        with closing(HTTPConnection('127.0.0.1', self.port, timeout=2)) as idle:
            idle.request('POST', '/bridge/v2/challenge', json.dumps(dict(
                credential_id=credential['credential_id'], nonce=uuid.uuid4().hex * 2)),
                {'Content-Type': 'application/json'})
            response = idle.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            self.assertFalse(response.will_close)
            child.terminate()
            self.assertEqual(child.wait(timeout=5), 0)
        self.assert_locks_free()
        self.assertEqual(self.launches(), [])

    @unittest.skipIf(os.name == 'nt', 'Windows refuses native Codex sends before the worker readiness check.')
    def test_fatal_worker_is_reported_once_and_authenticated_sends_are_refused(self):
        self.env['DUPLUM_FIXTURE_FATAL_WORKER'] = '1'
        child = self.start()
        message = 'Duplum delivery worker stopped; new sends are refused.'

        def reported():
            return message in ''.join(path.read_text(encoding='utf-8') for path in self.root.glob('server-*.log'))

        self.wait_for(reported, child=child)
        pin = self.listing(pin_ready=False)['x:' + self.pinned]
        reason = self.rpc('send_message', self.request(pin), refused=True)
        self.assertIn('The Duplum delivery worker stopped. Nothing was sent.', reason)
        self.assertIsNone(child.poll())
        logs = ''.join(path.read_text(encoding='utf-8') for path in self.root.glob('server-*.log'))
        self.assertEqual(logs.count(message), 1)
        self.assertEqual(self.launches(), [])


if __name__ == '__main__':
    unittest.main()
