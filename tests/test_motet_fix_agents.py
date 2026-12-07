"""Fix adapters with fictional receipts, memory processes and private temp state."""
from contextlib import contextmanager
from dataclasses import replace
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_fix_agents as agents
import private_storage


def ident(): return str(uuid.uuid4())


class ManagedFake:
    def __init__(self, run):
        self.run = run; self.calls = []; self.messages = []
        self.native = ident(); self.state = 'ready'; self.stop_record = None
    def status(self, run):
        self.calls.append(('status', run))
        return dict(runId=self.run, nativeId=self.native, state=self.state,
                    messages=copy.deepcopy(self.messages), ownerStop=self.stop_record, occupied=self.state != 'exited')
    def enqueue(self, *args): self.calls.append(('enqueue', *args)); return {'state': 'queued'}
    def stop(self, *args): self.calls.append(('stop', *args)); return {'outcome': 'stopped'}
    @contextmanager
    def _registry(self):
        yield SimpleNamespace(execute=lambda sql: SimpleNamespace(fetchone=lambda: (3,)))


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.run, self.request, self.message, self.attempt = [ident() for _ in range(4)]
        self.managed = ManagedFake(self.run); self.new = Mock()
        self.adapter = agents.Agents(self.new, self.managed, None)
        self.selection = dict(folderId='fictional-folder', folderRevision='fictional-revision')
        self.raw = dict(requestId=self.request, attemptId=self.attempt, state='launched',
                        managed={'runId': self.run}, existingSession={'id': self.managed.native},
                        execution={'turnId': self.message, 'outcome': 'accepted'})

    def test_prepare_then_open_uses_frozen_work_selection(self):
        self.new.register_folder.return_value = {'folder': {'id': self.selection['folderId'], 'revision': self.selection['folderRevision']}}
        self.new.prepare.return_value = {'requestId': self.request}
        self.new.open.return_value = (200, self.raw)
        selection = self.adapter.register('fictional-folder-path')
        prepared = self.adapter.prepare(selection)
        result = self.adapter.open(prepared, 'A fictional fix brief.')
        self.new.prepare.assert_called_once_with(dict(self.selection, provider='claude_code', mode='work'))
        self.new.open.assert_called_once_with(dict(prepared, instruction='A fictional fix brief.'))
        self.assertEqual(result['run_id'], self.run)
        self.assertEqual(result['message_id'], self.message)
        self.assertEqual(result['agent'], 'c:' + self.managed.native)
        self.assertEqual(self.adapter.occupied(), 3)
        self.adapter.remove_folder(selection)
        self.new.remove_saved_folder.assert_called_once_with(selection['folderId'], {'revision': selection['folderRevision']})

    def test_start_recovery_reads_request_and_attempt_never_reopens(self):
        self.new.request_status.return_value = {'status': 'attempted', 'attempt': self.raw}
        self.new.status.return_value = self.raw
        self.assertEqual(self.adapter.attempt(self.request)['run_id'], self.run)
        self.assertEqual(self.adapter.attempt(self.request, self.attempt)['attempt_id'], self.attempt)
        self.new.open.assert_not_called()
        self.new.status.return_value = dict(self.raw, requestId=ident())
        with self.assertRaises(agents.AgentError): self.adapter.attempt(self.request, self.attempt)
        self.new.request_status.return_value = {'status': 'prepared', 'attempt': None}
        self.assertEqual(self.adapter.attempt(self.request)['state'], 'prepared')

    def test_refresh_is_first_and_failed_or_missing_is_never_dispatch_proof(self):
        for state in ('queued', 'dispatching', 'delivered', 'completed', 'failed', 'unknown'):
            with self.subTest(state=state):
                self.managed.messages = [dict(requestId=self.message, state=state, reply='')]
                result = self.adapter.status(self.run)['messages'][0]
                self.assertEqual(result['accepted'], state in ('queued', 'dispatching', 'delivered', 'completed'))
                self.assertFalse(result['never_dispatched'])
                self.assertEqual(self.managed.calls[-1], ('status', self.run))
        self.managed.messages = []
        self.assertEqual(self.adapter.status(self.run)['messages'], [])
        self.assertFalse(any(c[0] == 'enqueue' for c in self.managed.calls))

    def test_explicit_not_dispatched_proof_is_bound_to_both_identities(self):
        proof = dict(runId=self.run, requestId=self.message, neverDispatched=True)
        self.managed.messages = [dict(requestId=self.message, state='failed', reply='', dispatchProof=proof)]
        self.assertTrue(self.adapter.status(self.run)['messages'][0]['never_dispatched'])
        for key in ('runId', 'requestId'):
            proof[key] = ident()
            self.assertFalse(self.adapter.status(self.run)['messages'][0]['never_dispatched'])
            proof[key] = self.run if key == 'runId' else self.message

    def test_enqueue_author_and_stop_are_bound_to_exact_managed_run(self):
        self.adapter.enqueue(self.run, self.message, 'A fictional message.')
        self.assertEqual(self.managed.calls[-1], ('enqueue', self.run, self.message, 'motet', 'A fictional message.'))
        op = ident(); stopped = self.adapter.stop(self.run, op)
        self.assertFalse(stopped['confirmed'], 'A stop acknowledgement did not prove slot release')
        self.assertEqual(self.managed.calls[-3:], [('status', self.run), ('stop', self.run, op, 'c:' + self.managed.native), ('status', self.run)])
        with self.assertRaises(agents.AgentError): self.adapter.stop(self.run, ident(), 'c:' + ident())
        self.managed.state = 'exited'
        before = sum(c[0] == 'stop' for c in self.managed.calls)
        self.assertTrue(self.adapter.stop(self.run, ident())['confirmed'])
        self.assertEqual(sum(c[0] == 'stop' for c in self.managed.calls), before)

    def test_wrong_run_and_message_binding_are_refused(self):
        with self.assertRaises(agents.AgentError): self.adapter.status(ident())
        self.managed.messages = [dict(requestId=self.message, runId=ident(), state='completed', reply='')]
        with self.assertRaises(agents.AgentError): self.adapter.status(self.run)


class MarkerTests(unittest.TestCase):
    def test_only_bound_complete_untruncated_final_line_counts(self):
        run, message = ident(), ident()
        base = dict(id=message, run_id=run, state='completed', reply_truncated=False,
                    reply='A fictional summary.\nMOTET_FIX_READY ' + 'a' * 40 + '\n\n')
        self.assertEqual(agents.receipt_marker(base, run), {'kind': 'ready', 'S': 'a' * 40})
        self.assertEqual(agents.receipt_marker(dict(base, reply='MOTET_FIX_CANNOT A fictional reason.'), run),
                         {'kind': 'cannot', 'reason': 'A fictional reason.'})
        for changes in (dict(state='delivered'), dict(reply_truncated=True), dict(run_id=ident()),
                        dict(id='wrong'), dict(reply=base['reply'] + 'Another line.'),
                        dict(reply='MOTET_FIX_READY wrong'), dict(reply='prefix MOTET_FIX_READY ' + 'a' * 40)):
            with self.subTest(changes=changes): self.assertIsNone(agents.receipt_marker(dict(base, **changes), run))


class MemoryProcess:
    def __init__(self, events):
        self.events = list(events); self.closed = False; self.input = None
        self.proc = SimpleNamespace(returncode=0)
    def receive(self, guard):
        guard()
        return self.events.pop(0) if self.events else None
    def write_input(self, data, close=False): self.input = data; self.input_closed = close
    def close(self): self.closed = True


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'review'; private_storage.make_private_folder(str(self.root))
        (self.root / 'files').mkdir(); (self.root / 'MOTET-TREE.txt').write_text('Fictional tree data.\n')
        self.provider = SimpleNamespace(folder=str(self.root / 'fictional-profile'), command=lambda: '/fictional/reviewer', check=Mock())
        self.catalog = SimpleNamespace(providers={'codex': self.provider},
             refresh=Mock(return_value={'models': [dict(id='fictional-model', is_default=True)], 'error': None}))
        roster = json.loads((ROOT / 'tests/fixtures/engines/codex-roster-pass.json').read_text())
        description = roster[0]['tools'][0]['tools'][0]['description']
        roster[0]['tools'][0]['tools'][0]['description'] = description + '\n### `exec_command`\nexec tool declaration:\n```ts\ndeclare const tools: { exec_command(args: {cmd: string}): Promise<unknown>; };\n```\n'
        self.roster = json.dumps(roster).encode()
        self.probe = Mock(side_effect=lambda *a, **k: (0, self.roster, b''))
        self.started = []
        self.thread_id = ident()
        self.start = dict(type='thread.started', thread_id=self.thread_id)
        self.events = [self.start, dict(type='item.completed', item={'type': 'agent_message', 'text': 'A fictional review.\nVERDICT: GO'}),
                       dict(type='turn.completed', usage={})]
        def factory(*args, **kwargs):
            proc = MemoryProcess(self.events); self.started.append((args, kwargs, proc)); return proc
        def environment(source, folder):
            # The fixture supplies only this allowlist to the process seam.
            return dict(HOME=str(self.root), CODEX_HOME=folder, PATH='/usr/bin:/bin')
        self.adapter = agents.Agents(None, None, self.catalog, process_factory=factory,
                                     probe=self.probe, environment_factory=environment)
        self.prompt = agents.build_review_prompt({'what': 'A fictional fault.'}, 'a' * 40, 'b' * 40,
                                                'Fictional commit message\nFictional author metadata', 'A fictional diff.')

    def test_launch_is_read_only_non_ephemeral_no_mcp_and_uses_live_default(self):
        started = []
        result = self.adapter.review(self.root, self.prompt, on_start=started.append)
        self.assertEqual(started, [self.thread_id])
        self.assertEqual(result['thread_id'], self.thread_id)
        self.assertEqual(result['verdict'], 'GO')
        self.provider.check.assert_called_once_with(launch=True)
        self.assertEqual(result['findings'], 'A fictional review.')
        args, kwargs, proc = self.started[0]; argv, env, cwd, end = args
        self.assertNotIn('--ephemeral', argv)
        probe_argv = self.probe.call_args[0][0]
        self.assertEqual(probe_argv[:4], ['/fictional/reviewer', '--ignore-user-config', 'debug', 'prompt-input'])
        for flag in ('--ignore-user-config', '--skip-git-repo-check', '--json'): self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index('-s') + 1], 'read-only')
        self.assertEqual(argv[argv.index('-a') + 1], 'never')
        self.assertEqual(argv[argv.index('-m') + 1], 'fictional-model')
        self.assertIn('project_doc_max_bytes=0', argv); self.assertIn('features.shell_tool=true', argv)
        self.assertIn('features.apps=false', argv); self.assertIn('web_search="disabled"', argv)
        self.assertFalse(any(x.startswith('mcp_servers.') for x in argv))
        self.assertTrue(proc.closed); self.assertTrue(proc.input_closed)
        self.assertEqual(proc.input.decode(), self.prompt)
        self.assertEqual(cwd, str(self.root.resolve()))
        self.assertNotIn('GH_TOKEN', env); self.assertNotIn('GITHUB_TOKEN', env); self.assertNotIn('SSH_AUTH_SOCK', env)
        self.assertIn('Fictional commit message', self.prompt)
        self.assertNotIn('fix chat account', self.prompt)

    def test_read_command_passes_but_writes_network_project_execution_and_mcp_stop_run(self):
        self.events.insert(1, dict(type='item.completed', item={'type': 'command_execution', 'command': '/bin/sh -c "cat files/example.py | head -20"'}))
        self.assertEqual(self.adapter.review(self.root, self.prompt)['verdict'], 'GO')
        for item in (dict(type='file_change', changes=[]), dict(type='web_search', query='fictional'),
                     dict(type='mcp_tool_call', server='other'),
                     dict(type='command_execution', command='curl https://example.invalid'),
                     dict(type='command_execution', command='python files/example.py'),
                     dict(type='command_execution', command='./cat files/example.py'),
                     dict(type='command_execution', command='cat files/example.py > output'),
                     dict(type='command_execution', command='rg --pre=files/tool.sh example')):
            with self.subTest(item=item):
                self.events = [self.start, dict(type='item.started', item=item),
                    dict(type='item.completed', item=dict(type='agent_message', text='VERDICT: GO')),
                    dict(type='turn.completed')]
                self.assertEqual(self.adapter.review(self.root, self.prompt)['verdict'], 'NO-GO')
                self.assertTrue(self.started[-1][2].closed)

    def test_cancellation_missing_verdict_and_timeout_are_no_go_and_close(self):
        stop = threading.Event(); stop.set()
        self.assertEqual(self.adapter.review(self.root, self.prompt, stop)['verdict'], 'NO-GO')
        self.assertEqual(self.started, [])
        self.probe.assert_not_called()
        self.events = [self.start, dict(type='item.completed', item={'type': 'agent_message', 'text': 'No verdict.'}), dict(type='turn.completed')]
        self.assertEqual(self.adapter.review(self.root, self.prompt)['verdict'], 'NO-GO')
        self.assertTrue(self.started[-1][2].closed)
        self.assertEqual(self.adapter.review(self.root, self.prompt, timeout=0)['verdict'], 'NO-GO')

    def test_no_default_or_multiple_defaults_and_unexpected_roster_never_launch(self):
        for models in ([], [dict(id='a')], [dict(id='a', is_default=True), dict(id='b', is_default=True)]):
            self.catalog.refresh.return_value = dict(models=models, error=None)
            self.assertEqual(self.adapter.review(self.root, self.prompt)['verdict'], 'NO-GO')
        self.assertEqual(self.started, [])
        self.catalog.refresh.return_value = dict(models=[dict(id='a', is_default=True)], error=None)
        payload = json.loads(self.roster)
        payload[0]['tools'].append(dict(type='function', name='mcp__other__write'))
        self.roster = json.dumps(payload).encode()
        self.assertEqual(self.adapter.review(self.root, self.prompt)['verdict'], 'NO-GO')
        self.assertEqual(self.started, [])

    def test_review_native_identity_is_canonical_unique_and_required(self):
        for starts in ([], [dict(type='thread.started', thread_id='wrong')],
                       [self.start, self.start], [self.start, dict(type='thread.started', thread_id=ident())]):
            with self.subTest(starts=starts):
                self.events = starts + [dict(type='item.completed', item=dict(type='agent_message', text='VERDICT: GO')),
                                        dict(type='turn.completed')]
                observed = []
                result = self.adapter.review(self.root, self.prompt, on_start=observed.append)
                self.assertEqual(result['verdict'], 'NO-GO')
                self.assertLessEqual(len(observed), 1)
                self.assertTrue(all(agents._uuid(x) for x in observed))
        self.events = [self.start]
        self.assertEqual(self.adapter.review(self.root, self.prompt, on_start=lambda native: False)['verdict'], 'NO-GO')

    def test_existing_provider_pin_subscription_and_platform_checks_gate_launch(self):
        import engines
        self.provider.check.side_effect = engines.EngineFailure('binary_version')
        self.assertEqual(self.adapter.review(self.root, self.prompt)['verdict'], 'NO-GO')
        self.catalog.refresh.assert_not_called()
        self.probe.assert_not_called()
        self.assertEqual(self.started, [])

    def test_unsupported_ignore_config_probe_fails_closed_before_review(self):
        self.probe.side_effect = lambda *a, **k: (2, b'', b'Unsupported option')
        self.assertEqual(self.adapter.review(self.root, self.prompt)['verdict'], 'NO-GO')
        self.assertEqual(self.started, [])

    def test_prompt_diff_bound_and_findings_bound(self):
        with self.assertRaises(agents.AgentError):
            agents.build_review_prompt({'what': 'Example.'}, 'a' * 40, 'b' * 40, '', 'x' * (200 * 1024 + 1))
        self.events[1]['item']['text'] = 'x' * 7000 + '\nVERDICT: NO-GO'
        result = self.adapter.review(self.root, self.prompt)
        self.assertEqual(result['verdict'], 'NO-GO'); self.assertEqual(len(result['findings']), 6000)


@unittest.skipIf(os.name == 'nt', 'POSIX managed fixture; Windows lifecycle covered by native manager suites.')
class CompleteFakeLaunchTests(unittest.TestCase):
    def test_private_pinned_fake_readiness_prepare_open_and_managed_receipt(self):
        import test_claude_managed as fixture
        import claude_managed as managed
        from new_chat_service import NewChatService
        from test_new_chat_service import wait_for
        native = fixture.Fixture(methodName='runTest'); native.setUp(); self.addCleanup(native.tearDown)
        native.echo = True
        native.manager.close()
        state = native.root / '.live-room'; private_storage.make_private_folder(str(state))
        record = dict(schemaVersion=1, hostFingerprint='1' * 64, profile='normal',
                      executableVersion=managed.VERSION,
                      executableSha256=hashlib.sha256(native.binary.read_bytes()).hexdigest())
        path = state / managed.READINESS_FILENAME
        fd = private_storage.create_private_file(str(path))
        with os.fdopen(fd, 'w', encoding='utf-8') as out: json.dump(record, out)
        # This POSIX fixture models a qualified Mac. Linux deliberately has no
        # production readiness path; its gate must still refuse before a probe.
        with patch.object(sys, 'platform', 'linux'), \
                patch.object(managed, 'local_configuration_identity', side_effect=AssertionError('Unexpected identity probe')):
            self.assertFalse(managed.load_configuration_readiness(state, enabled=True))
        with patch.object(sys, 'platform', 'darwin'), \
                patch.object(managed, 'local_configuration_identity', return_value=record):
            ready = managed.load_configuration_readiness(state, enabled=True)
            self.assertTrue(ready)
        profile = native.root / 'fictional-profile'; private_storage.make_private_folder(str(profile))
        config = native.root / 'empty-git-config'
        fd = private_storage.create_private_file(str(config)); os.close(fd)
        allowed = dict(HOME=str(native.root), USERPROFILE=str(native.root), PATH='/usr/bin:/bin',
                       CLAUDE_CONFIG_DIR=str(profile), GIT_CONFIG_GLOBAL=str(config),
                       GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
        runner_env = []
        def spawn(path):
            runner_env.append(dict(os.environ))
            return native.spawn(path)
        native.manager = managed.ManagedClaude(state, home=native.root, enabled=True, configuration_ready=ready,
            _test_dependencies=replace(native.dependencies, spawn=spawn, launch_timeout=5))
        self.addCleanup(native.manager.close)
        # The synthetic server and runner receive only this environment; no
        # provider account, token, helper or SSH agent is inherited.
        with patch.dict(os.environ, allowed, clear=True):
            service = NewChatService(native.root / 'new-chat-state', {'claude_code': managed.Adapter(native.manager)},
                                     lambda: [], enabled=True, home=native.root)
            self.addCleanup(service.close)
            adapter = agents.Agents(service, native.manager, None)
            selection = adapter.register(native.project)
            prepared = adapter.prepare(selection)
            result = adapter.open(prepared, 'Fix a fictional bug, use made-up data, and do not push.')
            wait_for(lambda: result['attempt_id'] not in service.jobs)
            result = adapter.attempt(prepared['requestId'], result['attempt_id'])
            self.assertIsNotNone(result['run_id']); self.assertEqual(len(native.spawns), 1)
            snapshot = adapter.status(result['run_id'])
            self.assertEqual(snapshot['state'], 'ready')
            self.assertEqual(adapter.occupied(), 1)
            manifest = json.loads((native.manager.root / result['run_id'] / 'manifest.json').read_text())
            self.assertEqual(manifest['executable']['sha256'], record['executableSha256'])
            self.assertEqual(manifest['folder']['path'], str(native.project))
            self.assertEqual(adapter.attempt(prepared['requestId'])['run_id'], result['run_id'])
            self.assertEqual(len(native.spawns), 1)
            message = native.snapshots[result['run_id']]['messages'][0]
            message.update(state='completed', reply='MOTET_FIX_READY ' + 'a' * 40)
            refreshed = adapter.status(result['run_id'])['messages'][0]
            self.assertEqual(agents.receipt_marker(refreshed, result['run_id']), {'kind': 'ready', 'S': 'a' * 40})
            self.assertTrue(adapter.stop(result['run_id'], ident())['confirmed'])
            self.assertEqual(adapter.occupied(), 0)
            adapter.remove_folder(selection)
            self.assertEqual(service.context()['folders'], [])
            self.assertEqual(runner_env, [allowed])
            for key in ('GH_TOKEN', 'GITHUB_TOKEN', 'SSH_AUTH_SOCK'):
                self.assertNotIn(key, runner_env[0])
            self.assertEqual(config.read_text(), '')
            self.assertEqual(record['executableSha256'], hashlib.sha256(native.binary.read_bytes()).hexdigest())



if __name__ == '__main__': unittest.main()
