"""Prepared service commands with an injected runtime and manager."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from duplum.__main__ import main
from duplum.service_config import MissingProgram, Release
from duplum.service_managers import ManagerUnavailable
from duplum.services import LiveStatus, Service, ServiceFiles


class FixtureManager:
    platform = 'macos'

    def __init__(self, home):
        self.path = home / 'Library' / 'LaunchAgents' / 'app.duplum.service.plist'
        self.state, self.calls = 'missing', []

    def inspect(self):
        return self.state

    def render(self):
        return b'fixture registration'

    def register(self):
        self.calls.append('register')
        self.state = 'owned'

    def start(self):
        self.calls.append('start')

    def unregister(self):
        self.calls.append('unregister')
        self.state = 'missing'

    def refresh(self):
        self.calls.append('refresh')


class ServicesTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.home = Path(fixture.name).resolve()
        self.manager = FixtureManager(self.home)
        self.launcher = self.home / 'runtime' / 'Duplum'
        self.launchers = {self.launcher: b'fixture launcher'}
        self.release = Release(self.home / 'release', '1.2.3', ('fixture program',))
        self.resolve, self.log = Mock(return_value=self.release), Mock()
        self.probe = Mock()
        self.probe.status.return_value = LiveStatus(False)
        self.probe.port_available.return_value = True
        self.probe.wait_ready.return_value = True
        self.probe.stop.return_value = True
        self.service = Service(self.home, self.manager, self.launchers, self.resolve, self.probe, 9012,
                               fixture=True, log=self.log)

    def test_shipped_commands_and_default_service_never_use_real_state(self):
        refusal = "One of Duplum's set-up files is missing or cannot be read, so nothing was changed."
        commands = (['service', 'install'], ['service', 'status'], ['service', 'remove'],
                    ['credentials', 'repoint', '--port', '9012'], ['credentials', 'repoint', '--undo'])
        for args in commands:
            with self.subTest(args=args), redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout:
                with patch('pathlib.Path.home', side_effect=AssertionError('real home')), patch(
                        'subprocess.run', side_effect=AssertionError('real manager')):
                    self.assertEqual(main(args), 1)
                self.assertEqual(stderr.getvalue(), refusal + '\n')
                self.assertEqual(stdout.getvalue(), '')
        staged = Service(self.home, self.manager, self.launchers, self.resolve, self.probe, 9012)
        self.assertEqual(staged.run('install'), (1, (refusal,)))
        self.assertFalse(self.probe.mock_calls)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_online_status_and_remove_preserve_a_manual_process(self):
        self.assertEqual(self.service.run('status'), (0, (
            'Duplum is not running and is not set up to start when you log in.', 'Version: 1.2.3')))
        self.probe.status.return_value = LiveStatus(True, True, '1.2.1')
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(['service', 'status'], service=self.service), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            'Duplum is running, but is not set up to start when you log in.', 'Version: 1.2.1'])
        self.probe.status.return_value = LiveStatus(True, True, '1\nfictional diagnostic')
        self.assertEqual(self.service.run('status')[1][1], 'Version: unknown')
        self.manager.platform = 'linux'
        with patch.object(self.manager, 'inspect', side_effect=ManagerUnavailable()):
            self.assertEqual(self.service.run('status'), (0, (
                'Duplum is running, but is not set up to start when you log in.', 'Version: unknown')))
        self.assertEqual(self.service.run('remove'), (0, (
            'Duplum was not set up to start when you log in. Nothing was changed.',
            'A Duplum started by hand is still running.')))
        self.probe.stop.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_wait_for_ready_then_install_repeat_restart_and_remove(self):
        self.assertEqual(self.service.run('install'), (0, (
            'Duplum will start when you log in. It is running now.',
            'macOS may show a notice that Duplum can run in the background. That is expected.')))
        self.probe.wait_ready.assert_called_once_with(self.release)
        issued = self.manager.path.stat().st_mtime_ns
        self.probe.status.return_value = LiveStatus(True, True, self.release.version)
        self.assertEqual(self.service.run('install'), (0, (
            'Duplum is already set up to start when you log in. Nothing was changed.',)))
        self.assertEqual(self.manager.calls, ['register'])
        self.assertEqual(self.manager.path.stat().st_mtime_ns, issued)
        self.probe.status.return_value = LiveStatus(False)
        self.assertEqual(self.service.run('install'), (0, (
            'Duplum was set up but not running. It is running now.',)))
        self.assertEqual(self.manager.calls, ['register', 'start'])
        records = self.home / 'records'
        records.write_bytes(b'Fictional data')
        self.assertEqual(self.service.run('remove'), (0, (
            'Duplum will no longer start when you log in, and has been stopped. Your records were kept.',)))
        self.assertEqual(self.manager.calls[-2:], ['unregister', 'refresh'])
        self.assertFalse(self.manager.path.exists())
        self.assertEqual(records.read_bytes(), b'Fictional data')
        self.assertEqual(self.service.run('remove')[0], 0)
        self.probe.stop.assert_called_once()

    def test_status_detects_and_install_repairs_either_half_install(self):
        ServiceFiles(self.home).add(self.manager.path, self.manager.render())
        self.assertEqual(self.service.run('status'), (1, (
            'Duplum is not running and is not set up to start when you log in.', 'Version: 1.2.3')))
        self.assertEqual(self.service.run('install')[0], 0)
        self.manager.path.unlink()
        self.launcher.unlink()
        self.assertEqual(self.service.run('status'), (1, (
            'Duplum is set up to start when you log in, but its program is missing, so it cannot run.',
            'Version: 1.2.3')))
        self.assertEqual(self.service.run('install')[0], 0)
        self.assertEqual(self.manager.calls, ['register', 'refresh', 'start'])
        self.assertEqual(self.manager.path.read_bytes(), self.manager.render())
        self.assertEqual(self.launcher.read_bytes(), b'fixture launcher')

    def test_install_refusals_precede_writes_or_manager_changes(self):
        self.manager.state = 'foreign'
        self.assertEqual(self.service.run('install'), (1, (
            "Something else already uses Duplum's name at login, so Duplum was not set up. Nothing was changed.",)))
        self.manager.state = 'missing'
        self.probe.port_available.return_value = False
        self.assertEqual(self.service.run('install'), (1, (
            "Duplum's port is in use by another program, so Duplum was not set up. Nothing was changed.", '9012')))
        self.resolve.side_effect = MissingProgram(self.release.root)
        self.assertEqual(self.service.run('install'), (1, (
            "Duplum's program folder is missing, so Duplum was not set up. Nothing was changed.", str(self.release.root))))
        self.manager.platform = 'linux'
        with patch.object(self.manager, 'inspect', side_effect=ManagerUnavailable()):
            self.assertEqual(self.service.run('install'), (1, (
                'This computer cannot start Duplum at login. Start it by hand with: duplum serve',)))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_failed_ready_rolls_back_only_this_attempt_and_unknown_keeps_files(self):
        ServiceFiles(self.home).add(self.launcher, self.launchers[self.launcher], executable=True)
        self.probe.wait_ready.return_value = False
        self.assertEqual(self.service.run('install'), (1, (
            'Duplum did not become ready, so it was not set up. Everything was put back as it was.',)))
        self.assertEqual(self.manager.calls, ['register', 'unregister', 'refresh'])
        self.assertFalse(self.manager.path.parent.exists())
        self.assertEqual(self.launcher.read_bytes(), self.launchers[self.launcher])
        self.probe.stop.return_value = False
        self.assertEqual(self.service.run('install'), (1, ()))
        self.assertEqual(self.manager.calls[-1], 'register')
        self.assertTrue(self.manager.path.exists())

    def test_failed_stop_or_unregister_preserves_original_setup(self):
        self.assertEqual(self.service.run('install')[0], 0)
        self.probe.stop.return_value = False
        self.assertEqual(self.service.run('remove'), (1, (
            'Duplum could not be stopped, so nothing was changed. It is still set up to start when you log in.',)))
        self.assertEqual(self.manager.calls, ['register'])
        self.probe.stop.return_value = True
        with patch.object(self.manager, 'unregister', side_effect=OSError('fictional removal diagnostic')):
            self.assertEqual(self.service.run('remove'), (1, (
                'Duplum was stopped, but is still set up to start when you log in. Run this again to finish.',)))
        self.assertEqual(self.manager.path.read_bytes(), self.manager.render())
