"""Engine process transport checks using local fixtures and mocked Windows APIs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import engines
import claude_managed_windows as windows
import server
from test_engines import fake_program, TOOL


class EngineTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.provider = engines.Provider('claude', fake_program(self.tmp.name), self.tmp.name, data_folder=self.tmp.name)
        self.keys = engines.RunKeys(lambda: 1)

    def run_fake(self, prompt='normal', system='Fictional instructions.', schema=None):
        return engines.run_claude(self.provider, self.keys, 1, dict(model='fictional-orbit', effort=None),
                                  system, prompt, schema or {}, [TOOL], lambda *a: {}, port=0, timeout=5)

    def test_largest_allowed_turns_bypass_argument_limits_and_close_stdin(self):
        # Fill a realistic HTTP body up to its byte cap as well as respecting
        # turn limits. Non-BMP text expands when server serializes it to ASCII.
        turns = [{'role': 'assistant', 'content': '\U0001f30d' * 2500}
                 for _ in range(server.OFFICER_TURNS - 1)]
        turns.append({'role': 'user', 'content': '\U0001f30d' * 2000})
        body = {'turns': turns, 'context': {'scope': 'room'}}
        body_bytes = len(json.dumps(body, ensure_ascii=False).encode())
        turns[-1]['content'] += '\U0001f30d' * ((server.MAX_BODY - body_bytes) // 4)
        body_bytes = len(json.dumps(body, ensure_ascii=False).encode())
        self.assertLessEqual(body_bytes, server.MAX_BODY)
        self.assertLess(server.MAX_BODY - body_bytes, 4)
        self.assertLessEqual(len(turns[-1]['content']), server.OFFICER_TURN_CHARS)
        prompt = json.dumps(turns, ensure_ascii=True)
        system = 'Fictional context. ' * 20000
        started = time.monotonic()
        out = self.run_fake(prompt, system)
        probe = out['launch_probe']
        self.assertGreater(len(prompt.encode()), 128 * 1024)
        self.assertEqual(probe['prompt_bytes'], len(prompt.encode()))
        identity = '\nYou are running on "fictional-orbit" at "Automatic" effort.\n'
        self.assertEqual(probe['system_bytes'], len((system + identity).encode()))
        self.assertEqual(probe['system_mode'], 0o600)
        self.assertEqual(probe['stdin'], '')
        self.assertNotIn(prompt, probe['args'])
        self.assertNotIn(system, probe['args'])
        self.assertLess(len(subprocess.list2cmdline(probe['args'])), 32000)
        self.assertFalse(Path(probe['system_file']).exists())
        self.assertFalse(Path(probe['cwd']).exists())
        self.assertLess(time.monotonic() - started, 3)

    def test_oversized_user_input_refused_before_launch(self):
        with patch.object(engines, 'Process') as launch, self.assertRaises(engines.EngineFailure) as raised:
            self.run_fake('x' * engines.MAX_INPUT)
        self.assertEqual(raised.exception.code, 'input_too_long')
        launch.assert_not_called()
        self.assertEqual(self.keys.runs, {})

    def test_oversized_system_refused_before_launch(self):
        with patch.object(engines, 'Process') as launch, self.assertRaises(engines.EngineFailure) as raised:
            self.run_fake(system='x' * (engines.MAX_INPUT + 1))
        self.assertEqual(raised.exception.code, 'input_too_long')
        launch.assert_not_called()

    def test_remaining_arguments_checked_before_launch_and_files_removed(self):
        with patch.object(engines, 'Process') as launch, self.assertRaises(engines.EngineFailure) as raised:
            self.run_fake(schema={'description': 'x' * 32000})
        self.assertEqual(raised.exception.code, 'input_too_long')
        launch.assert_not_called()
        self.assertEqual(self.keys.runs, {})

    def test_init_wrong_server_or_tool_shapes_stop_cleanly(self):
        for prompt in ('bad-server', 'bad-tool'):
            with self.subTest(prompt=prompt), self.assertRaises(engines.EngineFailure) as raised:
                self.run_fake(prompt)
            self.assertEqual(raised.exception.code, 'tools_refused')
            self.assertEqual(self.keys.runs, {})

    def test_short_command_keeps_stderr_warning_out_of_auth_json(self):
        path = Path(self.tmp.name) / 'warning-auth'
        path.write_text('#!' + sys.executable + '\nimport sys, json\n'
                        'if "--version" in sys.argv: print("2.1.323")\n'
                        'else:\n print("Warning: fictional diagnostic", file=sys.stderr)\n'
                        ' print(json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))\n')
        path.chmod(0o700)
        engines.Provider('claude', str(path), self.tmp.name, data_folder=self.tmp.name).check()
        code, out, err = engines.short_command([str(path), 'auth', 'status'], {}, self.tmp.name)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['loggedIn'])
        self.assertIn('Warning:', err)

    def test_short_command_bounds_combined_streams(self):
        script = 'import sys; sys.stdout.write("a" * 4000); sys.stderr.write("b" * 4000)'
        with patch.object(engines, 'MAX_STREAM', 5000), self.assertRaises(engines.EngineFailure) as raised:
            engines.short_command([sys.executable, '-c', script], {}, self.tmp.name)
        self.assertEqual(raised.exception.code, 'provider_unavailable')

    @unittest.skipUnless(os.name == 'posix', 'POSIX process groups')
    def test_exited_leader_does_not_leave_background_sleep(self):
        for cleanup in ('kill', 'wait', 'short', 'stream'):
            with self.subTest(cleanup=cleanup):
                pidfile = Path(self.tmp.name) / ('sleep-' + cleanup)
                argv = ['/bin/sh', '-c', 'sleep 60 & echo $! > "$1"; exit 0', 'fixture', str(pidfile)]
                if cleanup == 'short':
                    self.assertEqual(engines.short_command(argv, {}, self.tmp.name, timeout=3)[0], 0)
                else:
                    if cleanup == 'stream':
                        transport = engines.Process(argv, {}, self.tmp.name, time.monotonic() + 30)
                        self.addCleanup(transport.close)
                        proc = transport.proc
                    else:
                        proc = engines.spawn_process(argv, {}, self.tmp.name, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        self.addCleanup(proc.stdout.close)
                        self.addCleanup(engines.kill_process, proc)
                    deadline = time.monotonic() + 30
                    while not engines.process_exit_observed(proc.pid):
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.01)
                    self.assertIsNone(proc.returncode, 'exit observation must not collect the leader')
                    if cleanup == 'stream':
                        self.assertIsNone(transport.receive())
                        self.assertEqual(proc.returncode, 0)
                    elif cleanup == 'wait':
                        self.assertEqual(engines.wait_process(proc, 30), 0)
                    else:
                        engines.kill_process(proc)
                        self.assertEqual(proc.returncode, 0)
                child = int(pidfile.read_text().strip())
                deadline = time.monotonic() + 30
                while True:
                    try:
                        os.kill(child, 0)
                    except ProcessLookupError:
                        break
                    # Linux init can leave an exited orphan as a zombie. A process that disappears while its stat is
                    # read is gone: the read raises FileNotFoundError, or ProcessLookupError (ESRCH) mid-read.
                    if sys.platform.startswith('linux'):
                        try:
                            if Path('/proc', str(child), 'stat').read_text().split(') ', 1)[1].startswith('Z '):
                                break
                        except (FileNotFoundError, ProcessLookupError):
                            break
                    self.assertLess(time.monotonic(), deadline, 'background sleep survived cleanup')
                    time.sleep(.01)

    @unittest.skipUnless(sys.platform == 'darwin', 'older macOS Python libc fallback')
    def test_mac_waitid_fallback_cleans_exited_leader(self):
        with patch.object(engines.os, 'waitid', None, create=True):
            self.test_exited_leader_does_not_leave_background_sleep()

    def test_wait_observes_then_signals_then_collects(self):
        order = []
        proc = Mock(spec=['pid', 'returncode', 'wait', '_engine_pgid'])
        proc.pid = proc._engine_pgid = 123
        proc.returncode = None
        def collect(**kwargs):
            order.append('collect'); proc.returncode = 0
        proc.wait.side_effect = collect
        with patch.object(engines.os, 'name', 'posix'), \
             patch.object(engines, 'process_exit_observed', side_effect=lambda *a: order.append('observe') or True), \
             patch.object(engines.os, 'killpg', side_effect=lambda *a: order.append('signal')):
            self.assertEqual(engines.wait_process(proc, 1), 0)
        self.assertEqual(order, ['observe', 'observe', 'signal', 'collect'])

    def test_collected_leader_never_signals_reused_group(self):
        proc = Mock(spec=['pid', 'returncode', 'wait', '_engine_pgid'])
        proc.pid = proc._engine_pgid = 123
        proc.returncode = None
        with patch.object(engines.os, 'name', 'posix'), \
             patch.object(engines, 'process_exit_observed', side_effect=ChildProcessError()), \
             patch.object(engines.os, 'killpg') as kill:
            engines.kill_process(proc)
        kill.assert_not_called()
        proc.wait.assert_called_once_with(timeout=2)

    def test_windows_launch_uses_existing_suspended_job_and_isolated_environment(self):
        proc, job = Mock(), Mock()
        with patch.object(engines.os, 'name', 'nt'), patch.object(windows, 'start_in_job', return_value=(proc, job)) as launch:
            result = engines.spawn_process(['fictional'], {'safe': 'value'}, 'fictional-folder',
                                           stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        launch.assert_called_once_with(['fictional'], 'fictional-folder', env={'safe': 'value'},
                                       stdin=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=-1)
        self.assertIs(result, proc)
        engines.kill_process(proc)
        job.terminate.assert_called_once()
        job.close.assert_called_once()
        proc.kill.assert_not_called()

    def test_windows_job_close_still_kills_children_if_terminate_fails(self):
        proc, job = Mock(), Mock()
        proc._engine_job = job
        job.terminate.side_effect = OSError('fictional failure')
        engines.kill_process(proc)
        job.close.assert_called_once()
        proc.wait.assert_called_once_with(timeout=2)

    def test_existing_windows_launcher_passes_optional_pipe_and_environment_settings(self):
        proc, job = Mock(), Mock()
        proc._handle = 17
        proc.pid = 29
        with patch.object(windows.subprocess, 'Popen', return_value=proc) as popen, \
             patch.object(windows, 'Job', return_value=job), patch.object(windows, '_resume_only_thread') as resume:
            actual = windows.start_in_job(['fictional'], 'folder', env={'safe': 'value'},
                                          stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, bufsize=-1)
        self.assertEqual(actual, (proc, job))
        self.assertEqual(popen.call_args.kwargs['env'], {'safe': 'value'})
        self.assertEqual(popen.call_args.kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(popen.call_args.kwargs['stderr'], subprocess.PIPE)
        job.assign.assert_called_once_with(17)
        resume.assert_called_once_with(29)


if __name__ == '__main__':
    unittest.main()
