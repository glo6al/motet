"""Release hardening: local fakes only, no listeners or provider programs."""
import copy
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import engines
import private_storage
import server
from test_engines import fake_program, rows, TOOL
from test_engines_codex import fake_codex, SCHEMA, FIXTURES


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.binary = fake_codex(self.tmp.name)
        self.provider = engines.Provider('codex', self.binary, self.tmp.name, data_folder=self.tmp.name)
        self.keys = engines.RunKeys(lambda: 1)
        self.choice = dict(model='fictional-orbit', effort='steady')
        self.roster = json.loads((FIXTURES / 'codex-roster-pass.json').read_text())

    def run_codex(self, prompt='Question', **kwargs):
        return engines.run_codex(self.provider, self.keys, 1, self.choice, 'Rules', prompt,
                                 SCHEMA, [TOOL], lambda *a: {}, port=0, **kwargs)

    def check_roster(self, raw):
        with patch.object(engines, 'short_command', return_value=(0, raw, '')):
            return self.provider.check_codex_tools('fictional-orbit', engines.CODEX_CONFIG)

    def test_roster_recorded_pass_and_exact_probe_cache_key(self):
        settings = ['approval_policy="never"', 'developer_instructions="Rules"', *engines.CODEX_CONFIG,
                    'model_reasoning_effort="steady"']
        calls = []
        def command(argv, env, cwd, **kwargs):
            self.assertEqual(argv, [self.binary, 'debug', 'prompt-input', '-c', 'model="fictional-orbit"',
                                   *[a for setting in [*settings, 'approval_policy="never"', 'sandbox_mode="read-only"'] for a in ('-c', setting)], 'hi'])
            self.assertEqual(env, engines.environment('codex', self.tmp.name))
            self.assertEqual(kwargs, {'timeout': 20})
            self.assertEqual(list(Path(cwd).iterdir()), [])
            self.assertEqual(Path(cwd).parent, self.directory / 'engine-runs')
            private_storage.check_private(cwd, directory=True)
            calls.append(cwd)
            return 0, json.dumps(self.roster), ''
        with patch.object(engines, 'short_command', side_effect=command) as probe:
            for _ in range(2):
                self.assertEqual(self.provider.check_codex_tools('fictional-orbit', settings), self.binary)
            self.assertEqual(probe.call_count, 1)
        self.assertTrue(all(not Path(p).exists() for p in calls))
        for change in ('model', 'settings', 'size', 'mtime', 'path'):
            with self.subTest(change=change), patch.object(engines, 'short_command', return_value=(0, json.dumps(self.roster), '')) as probe:
                model, configured = 'fictional-orbit', list(settings)
                if change == 'model': model = 'fictional-new'
                elif change == 'settings': configured.append('fictional=true')
                elif change == 'size': Path(self.binary).write_text(Path(self.binary).read_text() + '\n')
                elif change == 'mtime':
                    info = os.stat(self.binary)
                    os.utime(self.binary, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
                else: self.provider.binary = str(self.directory / 'other-codex')
                if change == 'path':
                    Path(self.provider.binary).write_bytes(Path(self.binary).read_bytes())
                    Path(self.provider.binary).chmod(0o700)
                self.provider.check_codex_tools(model, configured)
                probe.assert_called_once()

    def test_roster_rejects_each_unexpected_nested_tool(self):
        for extra in ('view_image', 'exec_command', 'write_stdin'):
            with self.subTest(extra=extra):
                payload = copy.deepcopy(self.roster)
                payload[0]['tools'][0]['tools'][0]['description'] += '\n### `' + extra + '`\nExtra'
                with self.assertRaises(engines.EngineFailure) as error:
                    self.check_roster(json.dumps(payload))
                self.assertEqual(error.exception.code, 'codex_tools_unchecked')
        self.assertEqual(self.provider.tool_checks, {})

    def test_roster_checks_every_additional_item_and_namespace(self):
        for extra in ({'type': 'function', 'name': 'unexpected'},
                      {'type': 'namespace', 'name': 'clock', 'tools': [{'type': 'function', 'name': 'sleep'}]},
                      {'type': 'namespace', 'name': 'extra', 'tools': [{'type': 'namespace', 'name': 'nested',
                          'tools': [{'type': 'function', 'name': 'shell'}]}]}):
            with self.subTest(extra=extra), self.assertRaises(engines.EngineFailure):
                self.check_roster(json.dumps(self.roster + [{'type': 'additional_tools', 'tools': [extra]}]))

    def test_roster_default_broken_empty_and_deep_fail_closed(self):
        for raw in ((FIXTURES / 'codex-roster-default.json').read_text(), '{broken', '[]', '{}',
                    '[{"type":"additional_tools","tools":[]}]', '[' * 3000 + '0' + ']' * 3000):
            with self.subTest(raw=raw[:30]), self.assertRaises(engines.EngineFailure) as error:
                self.check_roster(raw)
            self.assertEqual(error.exception.code, 'codex_tools_unchecked')

    def test_roster_timeout_or_failed_command_never_cached(self):
        for failure in (engines.EngineFailure('timeout'), subprocess.TimeoutExpired('fake', 20), OSError()):
            with self.subTest(failure=failure), patch.object(engines, 'short_command', side_effect=failure), \
                 self.assertRaises(engines.EngineFailure) as error:
                self.provider.check_codex_tools('fictional-orbit', engines.CODEX_CONFIG)
            self.assertEqual(error.exception.code, 'codex_tools_unchecked')
        with patch.object(engines, 'short_command', return_value=(1, json.dumps(self.roster), '')), \
             self.assertRaises(engines.EngineFailure):
            self.provider.check_codex_tools('fictional-orbit', engines.CODEX_CONFIG)
        self.assertFalse(self.provider.tool_checks)
        self.assertEqual(list((self.directory / 'engine-runs').iterdir()), [])

    def test_roster_failure_prevents_run_and_revokes_key(self):
        with patch.object(engines, 'short_command', return_value=(0, '[]', '')), \
             patch.object(engines, 'Process') as launch, self.assertRaises(engines.EngineFailure):
            self.run_codex()
        launch.assert_not_called()
        self.assertFalse(self.keys.runs)
        self.assertEqual(list((self.directory / 'engine-runs').iterdir()), [])

    def test_surrogates_in_codex_data_reach_stdin(self):
        self.run_codex('Recorded \ud800 text', context={'record': '\udfff'})
        probe = json.loads(Path(self.binary + '.probe.json').read_text())
        payload = json.loads(probe['stdin'].split('<motet_data>\n')[1].split('\n</motet_data>')[0])
        self.assertEqual(payload, {'context': {'record': '\udfff'}, 'conversation': 'Recorded \ud800 text'})

    def test_new_codex_settings_reach_preflight_and_run(self):
        expected = {'features.view_image=false', 'features.sleep_tool=false', 'project_doc_max_bytes=0'}
        with patch.object(engines, 'short_command', return_value=(0, json.dumps(self.roster), '')) as probe:
            self.run_codex()
        self.assertTrue(expected <= set(probe.call_args.args[0]))
        argv = json.loads(Path(self.binary + '.probe.json').read_text())['args']
        self.assertTrue(expected <= set(argv))
        self.assertNotIn('tools.view_image=false', argv)

    def test_deep_codex_answer_is_a_failed_answer(self):
        proc = Mock()
        proc.proc.wait.return_value = 0
        proc.receive.side_effect = [dict(type='item.completed', item=dict(type='agent_message', text='[' * 3000 + '0' + ']' * 3000)),
                                    dict(type='turn.completed'), None]
        with patch.object(engines, 'Process', return_value=proc), patch.object(engines, 'wait_process', return_value=0), self.assertRaises(engines.RunFailure) as error:
            self.run_codex()
        self.assertEqual(error.exception.code, 'broken_answer')
        proc.close.assert_called_once()
        self.assertFalse(self.keys.runs)

    def test_deep_stream_line_is_broken_without_reader_crash(self):
        reader = engines.Process.__new__(engines.Process)
        reader.stop, reader.events = threading.Event(), queue.Queue()
        reader.proc = Mock()
        reader.proc.stdout = io.BytesIO(('{"nested":' + '[' * 3000 + '0' + ']' * 3000 + '}\n').encode())
        reader._read()
        self.assertIsInstance(reader.events.get_nowait(), engines.EngineFailure)
        self.assertIsNone(reader.events.get_nowait())

    def test_group_signal_skips_collected_children_and_uses_saved_group(self):
        for collected in (True, False):
            proc = Mock(spec=['returncode', 'wait', 'pid', '_engine_pgid'])
            proc.pid, proc._engine_pgid = 999, 321
            proc.returncode = 0 if collected else None
            with patch.object(engines.os, 'name', 'posix'), patch.object(engines, 'process_exit_observed', return_value=False), patch.object(engines.os, 'killpg') as kill:
                engines.kill_process(proc)
            if collected: kill.assert_not_called()
            else: kill.assert_called_once_with(321, engines.signal.SIGKILL)

    def test_roster_all_heading_styles_and_declaration_counts(self):
        for level in range(1, 7):
            for indent in ('', '  ', '\t'):
                for quoted in (True, False):
                    payload = copy.deepcopy(self.roster)
                    runner = payload[0]['tools'][0]['tools'][0]
                    heading = indent + '#' * level + ' ' + ('`view_image`' if quoted else 'view_image')
                    runner['description'] += ('\n' + heading + '\nexec tool declaration:\n'
                                              '```ts\ndeclare const tools: { view_image(args: {}): Promise<unknown>; };\n```\n')
                    with self.subTest(heading=heading), self.assertRaises(ValueError):
                        engines.check_codex_roster(json.dumps(payload))
                    runner['description'] = runner['description'].replace('view_image', 'apply_patch')
                    with self.subTest(heading=heading.replace('view_image', 'apply_patch')):
                        if level == 3 and quoted:
                            engines.check_codex_roster(json.dumps(payload))
                        else:
                            # Only a level-3 heading naming the tool in backticks counts as a tool.
                            self.assertRaises(ValueError, engines.check_codex_roster, json.dumps(payload))
        for extra in ('\nexec tool declaration:\n', '\n### `apply_patch`\n'):
            payload = copy.deepcopy(self.roster)
            payload[0]['tools'][0]['tools'][0]['description'] += extra
            with self.assertRaises(ValueError):
                engines.check_codex_roster(json.dumps(payload))
        with self.assertRaises(ValueError):
            engines.check_codex_roster(json.dumps(self.roster + [{'type': 'other', 'tools': []}]))
        # Declarations are read in full: other shapes or extra members are refused.
        for block in ('declare const tools: {\n  apply_patch(args: {}): Promise<unknown>;\n  exec_command(args: {}): Promise<unknown>;\n};',
                      'declare const tools: { "exec_command"(args: {}): Promise<unknown>; };',
                      'declare const tools: { exec_command: (args: {}) => Promise<unknown>; };',
                      'declare const tools: { /* x */ exec_command(args: {}): Promise<unknown>; };',
                      'declare const tools: { // c\n exec_command(args: {}): Promise<unknown>; };',
                      'declare const tools = { exec_command() {} };',
                      'declare const tools: {\n  apply_patch(args: {}): Promise<unknown>\n  exec_command /* hidden */ (args: {}): Promise<unknown>;\n};',
                      'declare const tools: { exec_command /* x */ (args: {}): Promise<unknown>; };'):
            payload = copy.deepcopy(self.roster)
            payload[0]['tools'][0]['tools'][0]['description'] += '\n```ts\n' + block + '\n```\n'
            with self.subTest(block=block), self.assertRaises(ValueError):
                engines.check_codex_roster(json.dumps(payload))
        # A second method hidden inside a real declaration block is caught.
        payload = copy.deepcopy(self.roster)
        runner = payload[0]['tools'][0]['tools'][0]
        runner['description'] = runner['description'].replace(
            'clock__curr_time(args: {}): Promise<unknown>;', 'clock__curr_time(args: {}): Promise<unknown>; exec_command(args: {}): Promise<unknown>;')
        self.assertIn('exec_command', runner['description'])
        with self.assertRaises(ValueError):
            engines.check_codex_roster(json.dumps(payload))
        # A tool declared without a recognised heading (here a Setext heading) is still caught.
        payload = copy.deepcopy(self.roster)
        payload[0]['tools'][0]['tools'][0]['description'] += (
            '\n`exec_command`\n---\n```ts\ndeclare const tools: { exec_command(args: {}): Promise<unknown>; };\n```\n')
        with self.assertRaises(ValueError):
            engines.check_codex_roster(json.dumps(payload))

    def test_roster_live_codex_output_passes(self):
        # Untrimmed tool lists rendered by Codex 0.167.0 with Motet's settings (1 Dec), including "## clock".
        for name in ('codex-roster-live-luna.json', 'codex-roster-live-sol.json'):
            with self.subTest(name=name):
                raw = (FIXTURES / name).read_text()
                self.assertIn('## clock', raw)
                self.assertIn('functions.exec', engines.check_codex_roster(raw))

    def test_roster_section_headings_are_a_closed_list(self):
        live = json.loads((FIXTURES / 'codex-roster-live-luna.json').read_text())
        for heading, ok in (('## clock', True), ('## `clock`', True), ('## shell', False), ('## exec_command', False),
                            ('# clock', False), ('### clock', False), ('#### `clock__curr_time`', False)):
            payload = copy.deepcopy(live)
            payload[0]['tools'][0]['tools'][0]['description'] += '\n' + heading + '\n'
            with self.subTest(heading=heading):
                if ok:
                    engines.check_codex_roster(json.dumps(payload))
                else:
                    self.assertRaises(ValueError, engines.check_codex_roster, json.dumps(payload))

    def test_roster_cache_kept_on_unchanged_refresh_and_dropped_on_change(self):
        raw = json.dumps(self.roster)
        manager = engines.Catalog({'codex': self.provider}, lambda: [])
        with patch.object(self.provider, 'catalog', return_value=rows()):
            manager.refresh('codex', force=True)
        self.check_roster(raw)
        self.assertTrue(self.provider.tool_checks)
        with patch.object(self.provider, 'catalog', return_value=rows()):
            manager.refresh('codex', force=True)
        self.assertTrue(self.provider.tool_checks)
        changed = rows()
        changed[0] = dict(changed[0], display_name=str(changed[0].get('display_name')) + ' changed')
        with patch.object(self.provider, 'catalog', return_value=changed):
            manager.refresh('codex', force=True)
        self.assertFalse(self.provider.tool_checks)

    def test_roster_cache_expires_and_refresh_clears_it(self):
        raw = json.dumps(self.roster)
        with patch.object(engines, 'short_command', return_value=(0, raw, '')) as probe:
            with patch.object(engines.time, 'monotonic', return_value=100):
                self.check_roster(raw)
            with patch.object(engines.time, 'monotonic', return_value=100 + engines.TOOL_CHECK_TTL - 1):
                self.provider.check_codex_tools('fictional-orbit', engines.CODEX_CONFIG)
                probe.assert_not_called()
            with patch.object(engines.time, 'monotonic', return_value=100 + engines.TOOL_CHECK_TTL):
                self.provider.check_codex_tools('fictional-orbit', engines.CODEX_CONFIG)
                probe.assert_called_once()
        changed = rows()
        changed[0] = dict(changed[0], display_name=str(changed[0].get('display_name')) + ' changed')
        manager = engines.Catalog({'codex': self.provider}, lambda: [])
        with patch.object(self.provider, 'catalog', return_value=changed):
            manager.refresh('codex', force=True)
        self.assertFalse(self.provider.tool_checks)

    def test_windows_command_refuses_shell_shims(self):
        for binary in ('C:/npm/claude.CMD', 'C:/npm/claude.bat', 'C:/WindowsApps/claude.exe'):
            with self.subTest(binary=binary), patch.object(engines.os, 'name', 'nt'), \
                 patch.object(engines.shutil, 'which', return_value=binary), self.assertRaises(engines.EngineFailure) as error:
                self.provider.command()
            self.assertEqual(error.exception.code, 'binary_location')
            self.assertEqual(engines.Catalog({}, lambda: []).stop('claude', error.exception)['state'], 'cant_run')
        with patch.object(engines.os, 'name', 'nt'), patch.object(engines.shutil, 'which', return_value='C:/tools/claude.exe'):
            self.assertTrue(self.provider.command().endswith('claude.exe'))

    def test_private_folder_cleanup_on_success_and_exception(self):
        for fail in (False, True):
            try:
                with engines.private_run_folder(self.tmp.name) as cwd:
                    self.assertEqual(Path(cwd).parent, self.directory / 'engine-runs')
                    private_storage.check_private(cwd, directory=True)
                    Path(cwd, 'AGENTS.md').write_text('fictional')
                    if fail: raise ValueError('fictional')
            except ValueError:
                pass
            self.assertFalse(Path(cwd).exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX permissions')
    def test_private_folder_rejects_bad_mode_owner_and_link(self):
        root = self.directory / 'engine-runs'
        root.mkdir(mode=0o755)
        with self.assertRaises(engines.EngineFailure):
            with engines.private_run_folder(self.tmp.name): self.fail('unsafe folder used')
        root.chmod(0o700)
        with patch.object(private_storage.os, 'getuid', return_value=os.getuid() + 1), self.assertRaises(engines.EngineFailure):
            with engines.private_run_folder(self.tmp.name): self.fail('wrong owner used')
        root.rmdir()
        root.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(engines.EngineFailure):
            with engines.private_run_folder(self.tmp.name): self.fail('link used')

    def test_windows_private_folder_uses_existing_acl_checks(self):
        # Exercise the same abstraction on all platforms; native ACL tests live in private_storage's suite.
        created, checked = [], []
        with patch.object(private_storage, 'make_private_folder', side_effect=lambda p: created.append(p)), \
             patch.object(private_storage, 'check_private', side_effect=lambda p, **kw: checked.append((p, kw))), \
             patch.object(engines.shutil, 'rmtree') as cleanup:
            with engines.private_run_folder(self.tmp.name) as cwd:
                self.assertEqual(created, [str(self.directory / 'engine-runs'), cwd])
        self.assertEqual([p for p, _ in checked], [self.tmp.name, str(self.directory / 'engine-runs'), cwd])
        self.assertTrue(all(kw == {'directory': True} for _, kw in checked))
        cleanup.assert_called_once_with(cwd)

    def test_private_folder_exclusive_collision_does_not_remove_existing(self):
        root = self.directory / 'engine-runs'
        root.mkdir(mode=0o700)
        existing = root / 'run-fictional'
        existing.mkdir(mode=0o700)
        with patch.object(engines.secrets, 'token_hex', return_value='fictional'), self.assertRaises(engines.EngineFailure):
            with engines.private_run_folder(self.tmp.name): self.fail('collision used')
        self.assertTrue(existing.exists())

    def test_claude_key_absent_from_child_environment(self):
        provider = engines.Provider('claude', fake_program(self.tmp.name), self.tmp.name, data_folder=self.tmp.name)
        out = engines.run_claude(provider, self.keys, 1, self.choice, 'Rules', 'Question', SCHEMA,
                                 [TOOL], lambda *a: {}, port=0)
        probe = out['launch_probe']
        self.assertNotIn('MOTET_RUN_KEY', probe['env'])
        config = probe['mcp']['mcpServers']['motet']
        self.assertNotIn('env', config)
        self.assertEqual(len(config['args']), 2)
        self.assertFalse(Path(config['args'][1]).exists())

    def test_claude_final_rechecks_a_late_call_limit_failure(self):
        provider = engines.Provider('claude', fake_program(self.tmp.name), self.tmp.name, data_folder=self.tmp.name)
        original = self.keys.reconcile
        def reconcile(run):
            original(run)
            if run is not None:
                run['failure'] = engines.RunFailure('run_limit')
        with patch.object(self.keys, 'reconcile', side_effect=reconcile), self.assertRaises(engines.RunFailure) as error:
            engines.run_claude(provider, self.keys, 1, self.choice, 'Rules', 'Question', SCHEMA,
                               [TOOL], lambda *a: {}, port=0)
        self.assertEqual(error.exception.code, 'run_limit')
        self.assertFalse(self.keys.runs)

    def test_usage_rolls_once_and_preserves_private_files(self):
        model = self.directory / 'officer-model.json'
        manager = engines.Catalog({}, lambda: [])
        with patch.object(server, 'ENGINES', manager), patch.object(server, 'officer_model_path', return_value=str(model)), \
             patch.object(server, 'ENGINE_USAGE_MAX', 100):
            for i in range(30): server.record_engine_usage(dict(engine='codex', elapsed=i))
        path = self.directory / 'engine-usage.jsonl'
        self.assertLessEqual(path.stat().st_size, 100)
        self.assertLessEqual(Path(str(path) + '.1').stat().st_size, 100)
        self.assertEqual(len(list(self.directory.glob('engine-usage.jsonl*'))), 2)
        private_storage.check_private(str(path))
        private_storage.check_private(str(path) + '.1')
        self.assertEqual(json.loads(path.read_text().splitlines()[-1])['elapsed'], 29)

    def test_bare_binary_resolved_for_command_and_missing_refused(self):
        provider = engines.Provider('claude', 'fictional-claude', self.tmp.name, data_folder=self.tmp.name)
        resolved = fake_program(self.tmp.name)
        with patch.object(engines.shutil, 'which', return_value=resolved) as which:
            provider.check()
        which.assert_called_once_with('fictional-claude')
        with patch.object(engines.shutil, 'which', return_value=None), patch.object(engines, 'spawn_process') as launch, \
             self.assertRaises(engines.EngineFailure) as error:
            provider.check()
        self.assertEqual(error.exception.code, 'binary_missing')
        launch.assert_not_called()

    def test_large_overlapping_efforts_are_bounded_and_fast(self):
        start = time.monotonic()
        large = [[f'e{j}' for j in range(i, i + 32)] for i in range(2000)]
        with self.assertRaises(engines.EngineFailure) as error:
            engines.effort_order(large)
        self.assertEqual(error.exception.code, 'effort_vocabulary')
        bounded = [[f'e{j}' for j in range(i % 33, i % 33 + 32)] for i in range(2000)]
        self.assertEqual(engines.effort_order(bounded), [f'e{j}' for j in range(64)])
        self.assertLess(time.monotonic() - start, 1)
        provider = Mock()
        provider.catalog.return_value = [engines.model_row(f'm{i}', f'Model {i}', e) for i, e in enumerate(large)]
        manager = engines.Catalog({'claude': provider}, lambda: [])
        manager.refresh('claude')
        self.assertEqual(manager.stops['claude']['reason_code'], 'effort_vocabulary')

    def test_effort_computation_never_holds_catalog_lock(self):
        provider = Mock()
        provider.catalog.return_value = rows()
        manager = engines.Catalog({'claude': provider}, lambda: rows())
        original = engines.effort_order
        def checked(*args):
            self.assertFalse(manager.lock._is_owned())
            return original(*args)
        with patch.object(engines, 'effort_order', side_effect=checked):
            manager.select('claude', 'fictional-orbit', 'steady', lambda c: None)
            manager.choice['effort'] = 'removed'
            manager.choice['effort_order'] = ['gentle', 'removed', 'steady', 'deep']
            manager.prepare(lambda c: None)
            manager.stop('claude', engines.EngineFailure('allowance', 0))
            manager.retry('claude', automatic=True)


if __name__ == '__main__':
    unittest.main()
