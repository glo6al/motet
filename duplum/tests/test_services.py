"""Prepared service commands with an injected runtime and manager."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from duplum import private_storage
from duplum.__main__ import main
from duplum.service_config import MissingProgram, Release, ReleaseError
from duplum.service_managers import ManagerError, ManagerUnavailable
from duplum.services import LiveStatus, Service, ServiceFiles


DORMANT = 'This command is not turned on in this version. Agent messaging still runs inside Motet. Nothing was changed.'
INSTALL_CONFLICT = "Something else already uses Duplum's name at login, so Duplum was not set up. Nothing was changed."
ENTRY_CHANGED = ("The entry under Duplum's name at login is not as Duplum made it, so it was left alone. "
                 'Nothing was changed.')
INSPECTION_FAILED = ('This computer could not say whether Duplum is set up to start when you log in. '
                     'Nothing was changed.')
INSTALL_DENIED = 'This computer does not allow Duplum to start at login, so it was not set up. Nothing was changed.'
START_FAILED = ('Duplum is set up to start when you log in, but it could not be started now. '
                'Nothing was changed.')
ROLLBACK_UNCONFIRMED = ('The set-up did not finish and could not be fully taken back. Duplum may be running, '
                        'and may start when you log in. Check with: duplum service status')
PARTIAL_INSTALL = ('Duplum is only partly set up to start when you log in. Run duplum service install to finish it, '
                   'or duplum service remove to take it out.')
REMOVE_FAILED = ('Duplum was stopped, but could not be fully removed, so it may still start when you log in. '
                 'Run this again to finish.')
REMOVED = 'Duplum will no longer start when you log in, and has been stopped. Your records were kept.'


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
        commands = (['service', 'install'], ['service', 'status'], ['service', 'remove'],
                    ['credentials', 'repoint', '--port', '9012'], ['credentials', 'repoint', '--undo'])
        for args in commands:
            with self.subTest(args=args), redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout:
                with patch('pathlib.Path.home', side_effect=AssertionError('real home')), patch(
                        'subprocess.run', side_effect=AssertionError('real manager')):
                    self.assertEqual(main(args), 1)
                self.assertEqual(stderr.getvalue(), DORMANT + '\n')
                self.assertEqual(stdout.getvalue(), '')
        staged = Service(self.home, self.manager, self.launchers, self.resolve, self.probe, 9012)
        self.assertEqual(staged.run('install'), (1, (DORMANT,)))
        self.assertFalse(self.probe.mock_calls)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_help_only_lists_enabled_commands(self):
        staged = Service(self.home, self.manager, self.launchers, self.resolve, self.probe, 9012)
        for backends, visible in (
                ({}, ('storage',)),
                ({'service': staged, 'repoint': Mock(fixture=False)}, ('storage',)),
                ({'service': self.service}, ('storage', 'service')),
                ({'repoint': Mock(fixture=True)}, ('storage', 'credentials')),
                ({'service': self.service, 'repoint': Mock(fixture=True)}, ('storage', 'service', 'credentials'))):
            for flag in ('--help', '-h'):
                with self.subTest(visible=visible, flag=flag):
                    with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr, \
                            self.assertRaises(SystemExit) as error:
                        main([flag], **backends)
                    self.assertEqual(error.exception.code, 0)
                    output = stdout.getvalue()
                    self.assertEqual(stderr.getvalue(), '')
                    for command in ('storage', 'service', 'credentials'):
                        self.assertEqual(command in output, command in visible)

    def test_registration_preflight_passes_the_native_path_to_the_checked_opener(self):
        with patch.object(private_storage, 'open_folder', wraps=private_storage.open_folder) as opener:
            self.assertIsNone(ServiceFiles(self.home).read(self.manager.path, registration=True))
        opener.assert_called_once_with(os.fspath(self.home), writable=False)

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
        self.assertEqual(self.service.run('remove'), (0, (REMOVED,)))
        self.assertEqual(self.manager.calls[-2:], ['unregister', 'refresh'])
        self.assertFalse(self.manager.path.exists())
        self.assertEqual(records.read_bytes(), b'Fictional data')
        self.assertEqual(self.service.run('remove')[0], 0)
        self.probe.stop.assert_called_once()

    def test_status_detects_and_install_repairs_either_half_install(self):
        ServiceFiles(self.home).add(self.manager.path, self.manager.render())
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            self.assertEqual(main(['service', 'status'], service=self.service), 1)
        self.assertEqual(stdout.getvalue().splitlines(), [PARTIAL_INSTALL, 'Version: 1.2.3'])
        self.assertEqual(stderr.getvalue(), '')
        self.assertEqual(self.service.run('install')[0], 0)
        self.manager.path.unlink()
        self.assertEqual(self.service.run('status'), (1, (PARTIAL_INSTALL, 'Version: 1.2.3')))
        self.launcher.unlink()
        self.assertEqual(self.service.run('status'), (1, (
            'Duplum is set up to start when you log in, but its program is missing, so it cannot run. '
            'Run duplum service install to mend it.', 'Version: 1.2.3')))
        self.assertEqual(self.service.run('install')[0], 0)
        self.assertEqual(self.manager.calls, ['register', 'refresh', 'start'])
        self.assertEqual(self.manager.path.read_bytes(), self.manager.render())
        self.assertEqual(self.launcher.read_bytes(), b'fixture launcher')

    def test_install_refusals_precede_writes_or_manager_changes(self):
        self.manager.state = 'foreign'
        self.assertEqual(self.service.run('install'), (1, (INSTALL_CONFLICT,)))
        self.assertEqual(self.service.run('status'), (1, (ENTRY_CHANGED, 'Version: unknown')))
        self.assertEqual(self.service.run('remove'), (1, (ENTRY_CHANGED,)))
        self.probe.stop.assert_not_called()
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

    def test_foreign_file_at_registration_path_is_refused_before_stopping(self):
        path = self.manager.path
        original = b'foreign registration'
        ServiceFiles(self.home).add(path, original)
        modes = (0o600,) if os.name == 'nt' else (0o600, 0o644)
        for mode in modes:
            if os.name != 'nt':
                path.chmod(mode)
            for state in ('missing', 'owned'):
                with self.subTest(mode=oct(mode), state=state):
                    self.manager.state = state
                    self.assertEqual(self.service.run('install'), (1, (INSTALL_CONFLICT,)))
                    code, lines = self.service.run('status')
                    self.assertEqual((code, lines[0]), (1, ENTRY_CHANGED))
                    self.assertEqual(self.service.run('remove'), (1, (ENTRY_CHANGED,)))
                    self.assertEqual(path.read_bytes(), original)
                    if os.name != 'nt':
                        self.assertEqual(path.stat().st_mode & 0o777, mode)
                    self.probe.stop.assert_not_called()
        self.assertEqual(self.manager.calls, [])
        self.assertFalse(self.launcher.exists())

    def test_manager_query_failure_and_unreadable_setup_get_distinct_messages(self):
        diagnosis = 'fictional manager diagnostic'
        with patch.object(self.manager, 'inspect', side_effect=ManagerError(diagnosis)):
            for action in ('install', 'status', 'remove'):
                with self.subTest(action=action):
                    code, lines = self.service.run(action)
                    self.assertEqual((code, lines[0]), (1, INSPECTION_FAILED))
                    self.assertNotIn(diagnosis, '\n'.join(lines))
        self.probe.stop.assert_not_called()
        self.resolve.side_effect = ReleaseError()
        self.assertEqual(self.service.run('install'), (1, (
            "One of Duplum's set-up files is missing or cannot be read, so nothing was changed.",)))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_install_reports_refusal_without_system_text_and_distinguishes_installed_start_failure(self):
        failure = ManagerError('fictional load error with a private file')
        with patch.object(self.manager, 'register', side_effect=failure):
            with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
                self.assertEqual(main(['service', 'install'], service=self.service), 1)
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(stderr.getvalue().splitlines(), [INSTALL_DENIED])
        self.log.assert_called_with(failure)
        self.assertFalse(self.manager.path.exists())
        self.assertEqual(self.service.run('install')[0], 0)
        original = self.manager.path.read_bytes()
        diagnosis = ManagerError('fictional start error with a private file')
        with patch.object(self.manager, 'start', side_effect=diagnosis):
            self.assertEqual(self.service.run('install'), (1, (START_FAILED,)))
        self.log.assert_called_with(diagnosis)
        self.assertEqual(self.manager.path.read_bytes(), original)
        self.assertEqual(self.manager.state, 'owned')

    def test_failed_ready_rolls_back_only_this_attempt_and_unknown_keeps_files(self):
        ServiceFiles(self.home).add(self.launcher, self.launchers[self.launcher], executable=True)
        self.probe.wait_ready.return_value = False
        self.assertEqual(self.service.run('install'), (1, (
            'Duplum did not become ready, so it was not set up. Everything was put back as it was.',)))
        self.assertEqual(self.manager.calls, ['register', 'unregister', 'refresh'])
        self.assertFalse(self.manager.path.parent.exists())
        self.assertEqual(self.launcher.read_bytes(), self.launchers[self.launcher])
        self.probe.stop.return_value = False
        self.assertEqual(self.service.run('install'), (1, (ROLLBACK_UNCONFIRMED,)))
        self.assertEqual(self.manager.calls[-1], 'register')
        self.assertTrue(self.manager.path.exists())

    def test_install_failed_step_with_unconfirmed_rollback_reports_partial_setup(self):
        original_register = self.manager.register

        def register_then_fail():
            original_register()
            raise ManagerError('fictional failure after registration')

        with patch.object(self.manager, 'register', side_effect=register_then_fail), patch.object(
                self.manager, 'unregister', side_effect=ManagerError('fictional failure taking back entry')):
            self.assertEqual(self.service.run('install'), (1, (ROLLBACK_UNCONFIRMED,)))
        self.assertEqual(self.manager.state, 'owned')
        self.assertTrue(self.manager.path.exists())

    def test_failed_stop_or_unregister_preserves_original_setup(self):
        self.assertEqual(self.service.run('install')[0], 0)
        self.probe.stop.return_value = False
        self.assertEqual(self.service.run('remove'), (1, (
            'Duplum could not be stopped, so nothing was changed. It is still set up to start when you log in.',)))
        self.assertEqual(self.manager.calls, ['register'])
        self.probe.stop.return_value = True
        with patch.object(self.manager, 'unregister', side_effect=OSError('fictional removal diagnostic')):
            self.assertEqual(self.service.run('remove'), (1, (REMOVE_FAILED,)))
        self.assertEqual(self.manager.path.read_bytes(), self.manager.render())

    def test_remove_reports_an_entry_changed_after_a_confirmed_stop(self):
        self.assertEqual(self.service.run('install')[0], 0)

        def replace_entry():
            self.manager.state = 'foreign'

        with patch.object(self.manager, 'unregister', side_effect=replace_entry):
            self.assertEqual(self.service.run('remove'), (1, (REMOVE_FAILED,)))
        self.probe.stop.assert_called_once()
        self.assertEqual(self.manager.path.read_bytes(), self.manager.render())

    def test_retry_remove_finishes_when_only_the_owned_file_is_left(self):
        for failed_step in ('unregister', 'cleanup', 'inspection'):
            with self.subTest(failed_step=failed_step):
                self.assertEqual(self.service.run('install')[0], 0)
                unregister = self.manager.unregister
                original_inspect = self.manager.inspect

                def unregister_then_fail():
                    unregister()
                    raise ManagerError('fictional failure after removing manager entry')

                def inspect():
                    if self.manager.state == 'missing':
                        raise ManagerError('fictional failure checking removed entry')
                    return original_inspect()

                if failed_step == 'unregister':
                    fault = patch.object(self.manager, 'unregister', side_effect=unregister_then_fail)
                elif failed_step == 'cleanup':
                    fault = patch.object(ServiceFiles, 'remove', side_effect=OSError('fictional unlink failure'))
                else:
                    fault = patch.object(self.manager, 'inspect', side_effect=inspect)
                with fault:
                    self.assertEqual(self.service.run('remove'), (1, (REMOVE_FAILED,)))
                self.assertEqual(self.manager.state, 'missing')
                self.assertEqual(self.manager.path.read_bytes(), self.manager.render())
                self.assertEqual(self.service.run('status'), (1, (PARTIAL_INSTALL, 'Version: 1.2.3')))
                self.probe.stop.reset_mock()
                self.assertEqual(self.service.run('remove'), (0, (REMOVED,)))
                self.assertFalse(self.manager.path.exists())
                self.probe.stop.assert_not_called()
