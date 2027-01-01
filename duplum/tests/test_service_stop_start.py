"""The dormant owner commands through fixture managers and checked file locks."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from duplum import private_storage
from duplum.__main__ import main
from duplum.service_config import OnlineStatusError, Release, ReleaseError
from duplum.service_managers import ManagerError, ManagerUnavailable
from duplum.service_owner import OwnerIncompatible, OwnerUnavailable
from duplum.service_runtime import RunningStatus, StopLocks
from duplum.services import LiveStatus, Service, ServiceFiles


STOPPED = ('Duplum has been stopped. It starts again when you next log in, or with:', 'duplum service start')
IDLE = ('Duplum is not running. Nothing was changed.',)
STOP_NOT_SET_UP = ('Duplum is not set up on this computer, and is not running. Nothing was changed.',)
PENDING = ('Duplum is stopping but has not finished. Run this again in a minute.',)
NO_ANSWER = ('Duplum did not answer, so it may still be running. Run this again in a minute.',)
CHANGED = ("The entry under Duplum's name at login is not as Duplum made it, so it was left alone. "
           'Nothing was changed.',)
PARTIAL = ('Duplum is only partly set up to start when you log in. '
           'Run duplum service install to finish it, or duplum service remove to take it out. Nothing was changed.',)
UNAVAILABLE = ('This computer could not say whether Duplum is set up to start when you log in. Nothing was changed.',)
READY = ('Duplum is running.',)
ALREADY_RUNNING = ('Duplum is already running.',)
STARTING = ('Duplum is running but not ready yet. Check again with:', 'duplum service status')
START_NOT_SET_UP = ('Duplum is not set up on this computer. Set it up with:', 'duplum service install')
START_FAILED = ('Duplum is set up to start when you log in, but it could not be started now. Nothing was changed.',)
INCOMPATIBLE = ('This program and Duplum are on different versions. Nothing was changed.',)
START_NOT_KNOWN = ('This program could not tell whether Duplum is running, so nothing was started. '
                   'Try again in a minute.',)
START_FAILED_UNCONFIRMED = ('The start did not finish cleanly, so Duplum may be running. Check with:',
                            'duplum service status')
START_NO_ANSWER = ('Duplum is running but did not answer, so nothing was started. '
                   'Try again in a minute, or stop it first with:', 'duplum service stop')
START_ENDED = ('Duplum started, then stopped before it was ready. This computer may start it again by itself. '
               'Check with:', 'duplum service status')
START_UNCONFIRMED = ('Duplum was started but did not answer, so it may not be running. Check with:',
                     'duplum service status')
DORMANT = ('This command is not turned on in this version. Agent messaging still runs inside Motet. Nothing was changed.',)
NOT_RUNNING = LiveStatus(False)
NOT_READY = LiveStatus(True, False, '1.2.3')
RUNNING = LiveStatus(True, True, '1.2.3')


class StopStartTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.manager = Mock(platform='macos', path=self.home / 'registration')
        self.manager.inspect.return_value = 'missing'
        self.manager.render.return_value = b'fixture registration'
        self.launcher = self.home / 'Duplum'
        self.launchers = {self.launcher: b'fixture launcher'}
        self.client = Mock()
        self.client.status.side_effect = OwnerUnavailable()
        self.client.request_stop.return_value = True
        self.exited = Mock(return_value=True)
        self.held = Mock(return_value=False)
        self.locks = Mock()
        self.locks.free.return_value = True
        self.probe = RunningStatus(self.client, self.held, self.exited, stop_locks=self.locks)
        self.probe.wait_ready = Mock(return_value=False)
        self.release = Release(self.home / 'release', '1.2.3', ('fixture',))
        self.resolve = Mock(return_value=self.release)
        self.service = Service(self.home, self.manager, self.launchers, self.resolve, self.probe, 9417, fixture=True)

    def register(self):
        self.manager.inspect.return_value = 'owned'
        files = ServiceFiles(self.home)
        files.add(self.manager.path, self.manager.render.return_value)
        files.add(self.launcher, self.launchers[self.launcher])

    def answer(self, ready=True):
        self.client.status.side_effect = None
        self.client.status.return_value = dict(ready=ready, release='1.2.3', host=None)

    def assert_command(self, action, code, lines, *, enabled=True):
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            self.assertEqual(main(['service', action], service=self.service if enabled else None), code)
        text = ''.join(line + '\n' for line in lines)
        self.assertEqual(stdout.getvalue(), text if code == 0 else '')
        self.assertEqual(stderr.getvalue(), text if code != 0 else '')

    def assert_no_manager_changes(self):
        for name in ('start', 'stop', 'kill', 'register', 'unregister', 'refresh'):
            getattr(self.manager, name).assert_not_called()

    def check_manager_start_refusal(self, observed, code, message):
        self.manager.start.reset_mock()
        self.manager.start.side_effect = ManagerError('fixture start failure')
        with patch.object(self.probe, 'status', side_effect=(NOT_RUNNING, NOT_RUNNING, observed)) as status:
            self.assert_command('start', code, message)
        self.assertEqual(status.call_count, 3)
        self.manager.start.assert_called_once_with()
        self.probe.wait_ready.assert_not_called()

    def test_shipped_commands_are_dormant_and_do_not_touch_the_real_machine(self):
        self.service.fixture = False
        for action in ('stop', 'start'):
            with self.subTest(action=action), patch('pathlib.Path.home', side_effect=AssertionError('real home')), patch(
                    'subprocess.run', side_effect=AssertionError('real manager')):
                self.assert_command(action, 1, DORMANT, enabled=False)
                self.assert_command(action, 1, DORMANT)
                self.assertEqual(self.service.run(action), (1, DORMANT))
        self.assertEqual(self.manager.mock_calls, [])
        self.assertEqual(self.client.mock_calls, [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_stop_waits_for_exit_then_probes_locks_without_changing_registration(self):
        self.register()
        self.answer()
        before = self.manager.path.read_bytes(), self.launcher.read_bytes()
        sequence = Mock()
        for name, operation in (('ack', self.client.request_stop), ('exit', self.exited), ('locks', self.locks.free)):
            sequence.attach_mock(operation, name)
        self.assert_command('stop', 0, STOPPED)
        self.assertEqual([entry[0] for entry in sequence.mock_calls], ['ack', 'exit', 'locks'])
        self.assertEqual((self.manager.path.read_bytes(), self.launcher.read_bytes()), before)
        self.manager.inspect.assert_not_called()
        self.assert_no_manager_changes()

    def test_verified_running_copy_can_be_stopped_without_registration(self):
        self.answer(ready=False)
        self.assert_command('stop', 0, STOPPED)
        self.client.request_stop.assert_called_once_with()
        self.manager.inspect.assert_not_called()
        self.assert_no_manager_changes()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_stop_when_nothing_is_running_with_or_without_registration(self):
        self.assert_command('stop', 1, STOP_NOT_SET_UP)
        self.register()
        self.assert_command('stop', 0, IDLE)
        self.client.request_stop.assert_not_called()
        self.exited.assert_not_called()
        self.assert_no_manager_changes()

    def test_stop_on_linux_without_a_user_manager_still_stops_an_answering_copy(self):
        self.manager.platform = 'linux'
        self.manager.inspect.side_effect = ManagerUnavailable('fixture has no user manager')
        self.answer()
        self.assert_command('stop', 0, STOPPED)
        self.client.request_stop.assert_called_once_with()
        self.manager.inspect.assert_not_called()
        self.client.status.side_effect = OwnerUnavailable()
        self.assert_command('stop', 0, IDLE)
        self.manager.inspect.assert_called_once_with()
        self.assert_no_manager_changes()

    def test_stop_when_idle_reports_partial_or_changed_setup_as_stopped(self):
        self.manager.inspect.return_value = 'owned'
        self.assert_command('stop', 0, IDLE)
        ServiceFiles(self.home).add(self.manager.path, self.manager.render.return_value)
        self.manager.inspect.return_value = 'missing'
        self.assert_command('stop', 0, IDLE)
        self.manager.inspect.return_value = 'foreign'
        self.assert_command('stop', 0, IDLE)
        self.client.request_stop.assert_not_called()
        self.assert_no_manager_changes()

    def test_acknowledged_stop_requires_positive_exit_confirmation(self):
        self.answer()
        for result in (False, None, 1, OSError('fixture waiter failure')):
            with self.subTest(result=result):
                if isinstance(result, OSError):
                    self.exited.side_effect = result
                else:
                    self.exited.return_value = result
                self.assert_command('stop', 1, PENDING)
        self.probe.wait_for_exit = None
        self.assert_command('stop', 1, PENDING)
        self.locks.free.assert_not_called()
        self.assert_no_manager_changes()

    def test_lost_or_refused_stop_never_waits_or_claims_no_change(self):
        self.answer()
        for value in (None, False, 1):
            self.client.request_stop.return_value = value
            self.assert_command('stop', 1, NO_ANSWER)
        for error in (OwnerUnavailable(), ValueError('fixture incompatible')):
            self.client.request_stop.side_effect = error
            self.assert_command('stop', 1, NO_ANSWER)
        self.exited.assert_not_called()
        self.locks.free.assert_not_called()
        self.assert_no_manager_changes()

    def test_unanswered_status_with_records_held_refuses_stop_and_start(self):
        self.held.return_value = True
        self.assert_command('stop', 1, NO_ANSWER)
        self.assert_command('start', 1, START_NO_ANSWER)
        self.assertEqual(self.client.request_stop.call_count, 0)
        self.manager.inspect.assert_not_called()
        self.resolve.assert_not_called()
        self.assert_no_manager_changes()

    def test_incompatible_status_refuses_both_commands_without_manager_or_stop(self):
        self.client.status.side_effect = OwnerIncompatible('fixture incompatible')
        for action in ('start', 'stop'):
            with self.subTest(action=action):
                self.assert_command(action, 1, INCOMPATIBLE)
        self.assertEqual(self.manager.mock_calls, [])
        self.client.request_stop.assert_not_called()
        self.held.assert_not_called()

    def test_failed_records_check_distinguishes_unknown_from_a_silent_holder(self):
        self.held.side_effect = OSError('fixture records check failed')
        self.assert_command('start', 1, START_NOT_KNOWN)
        self.assert_command('stop', 1, NO_ANSWER)
        self.assertEqual(self.manager.mock_calls, [])
        self.client.request_stop.assert_not_called()

    @contextmanager
    def hold(self, path):
        fd = private_storage.open_lock_file(os.fspath(path))
        try:
            yield private_storage.try_lock(fd)
        finally:
            private_storage.close_lock(fd)

    def test_every_backup_or_restore_lock_is_independently_required(self):
        paths = {}
        for name, relative in (
                ('host', 'host.lock'), ('bridge', 'duplum.lock'), ('attachments', 'attachments/writer.lock'),
                ('managed_claude', 'managed-claude.lock'), ('registry', 'managed-claude/registry.lock'),
                ('run_1', 'managed-claude/run-1/run.lock'), ('run_2', 'managed-claude/run-2/run.lock'),
                ('new_chat', 'new-chat/writer.lock')):
            path = self.home / relative
            for parent in reversed(list(path.parents)[:len(Path(relative).parts) - 1]):
                if not parent.exists():
                    private_storage.make_private_folder(os.fspath(parent))
            paths[name] = path
            with self.hold(path) as acquired:
                self.assertTrue(acquired)

        def free(name):
            with self.hold(paths[name]) as acquired:
                return acquired

        names = ('host', 'attachments', 'managed_claude', 'registry', 'new_chat')
        probes = {name: lambda name=name: free(name) for name in names}
        self.probe.stop_locks = StopLocks(**probes, runs=lambda: all(free(name) for name in ('run_1', 'run_2')))
        self.probe.holds_records = lambda: not free('bridge')
        self.register()
        for name, path in paths.items():
            with self.subTest(lock=name), self.hold(path) as acquired:
                self.assertTrue(acquired)
                self.client.status.side_effect = OwnerUnavailable()
                self.assert_command('stop', 1, NO_ANSWER)
                self.answer()
                self.assert_command('stop', 1, PENDING)
        self.assert_command('stop', 0, STOPPED)
        for path in paths.values():
            with self.hold(path) as acquired:
                self.assertTrue(acquired)
        self.assert_no_manager_changes()

    def test_nonaffirmative_or_unavailable_lock_check_cannot_report_success(self):
        self.answer()
        for value in (False, 1, None):
            self.probe.stop_locks = StopLocks(lambda: value, *([lambda: True] * 5))
            self.assert_command('stop', 1, PENDING)
        self.probe.stop_locks = StopLocks(Mock(side_effect=OSError('fixture lock failure')), *([lambda: True] * 5))
        self.assert_command('stop', 1, PENDING)
        self.probe.stop_locks = None
        self.assert_command('stop', 1, PENDING)
        self.assert_no_manager_changes()

    def test_changed_partial_and_unavailable_registration_refuse_before_any_action(self):
        for error in (ManagerUnavailable('fixture unavailable'), ManagerError('fixture query failed')):
            self.manager.inspect.side_effect = error
            self.assert_command('start', 1, UNAVAILABLE)
        self.manager.inspect.side_effect = None
        for state in ('foreign', None):
            self.manager.inspect.return_value = state
            self.assert_command('start', 1, CHANGED)
        self.manager.inspect.return_value = 'owned'
        self.assert_command('start', 1, PARTIAL)
        ServiceFiles(self.home).add(self.manager.path, self.manager.render.return_value)
        self.manager.inspect.return_value = 'missing'
        self.assert_command('start', 1, PARTIAL)
        self.manager.path.write_bytes(b'foreign entry')
        self.assert_command('start', 1, CHANGED)
        self.assertEqual(self.manager.path.read_bytes(), b'foreign entry')
        self.assertEqual(self.client.status.call_count, 7)
        self.client.request_stop.assert_not_called()
        self.assert_no_manager_changes()

    def test_unverified_registration_file_blocks_start_but_leaves_idle_stop_alone(self):
        self.manager.inspect.return_value = 'owned'
        with patch.object(ServiceFiles, 'read', side_effect=PermissionError('fixture registration file')):
            self.assert_command('start', 1, CHANGED)
            self.manager.inspect.return_value = 'missing'
            self.assert_command('stop', 0, IDLE)
        self.client.request_stop.assert_not_called()
        self.assert_no_manager_changes()

    def test_start_requires_setup_but_never_restarts_an_answering_copy(self):
        self.assert_command('start', 1, START_NOT_SET_UP)
        self.manager.reset_mock()
        for ready, message in ((False, STARTING), (True, ALREADY_RUNNING)):
            self.answer(ready=ready)
            self.assert_command('start', 0, message)
        self.manager.inspect.assert_not_called()
        self.resolve.assert_not_called()
        self.probe.wait_ready.assert_not_called()
        self.assert_no_manager_changes()

    def test_start_waits_and_reports_the_last_signed_state(self):
        self.register()
        for live, code, text in ((RUNNING, 0, READY), (NOT_READY, 0, STARTING), (NOT_RUNNING, 1, START_ENDED)):
            with self.subTest(live=live):
                self.manager.start.reset_mock()
                self.probe.wait_ready.reset_mock()
                self.probe.wait_ready.return_value = not live.running
                with patch.object(self.probe, 'status', side_effect=(NOT_RUNNING, NOT_RUNNING, live)):
                    self.assert_command('start', code, text)
                self.manager.start.assert_called_once_with()
                self.probe.wait_ready.assert_called_once_with(self.release)
        self.client.request_stop.assert_not_called()
        self.manager.unregister.assert_not_called()

    def test_unanswered_status_after_start_reports_indeterminate_when_lock_check_fails(self):
        self.register()
        self.probe.wait_ready.side_effect = OSError('fixture wait failed')
        self.held.side_effect = OSError('fixture lock check failed')
        status = (NOT_RUNNING, NOT_RUNNING, OSError('fixture online status failed'))
        with patch.object(self.probe, 'status', side_effect=status):
            self.assert_command('start', 1, START_UNCONFIRMED)
        self.manager.start.assert_called_once_with()
        self.probe.wait_ready.assert_called_once_with(self.release)

    def test_unanswered_status_after_start_with_a_positively_free_lock_reports_end(self):
        self.register()
        self.held.return_value = False
        status = (NOT_RUNNING, NOT_RUNNING, OSError('fixture online status failed'))
        with patch.object(self.probe, 'status', side_effect=status):
            self.assert_command('start', 1, START_ENDED)
        self.manager.start.assert_called_once_with()
        self.held.assert_called_once_with()

    def test_start_submission_with_silent_holder_is_still_not_ready(self):
        self.register()

        def start():
            self.held.return_value = True

        self.manager.start.side_effect = start
        self.assert_command('start', 0, STARTING)
        self.manager.start.assert_called_once_with()
        self.probe.wait_ready.assert_called_once_with(self.release)

    def test_start_rechecks_for_a_silent_holder_before_submission(self):
        self.register()

        def resolve():
            self.held.return_value = True
            return self.release

        self.resolve.side_effect = resolve
        self.assert_command('start', 1, START_NO_ANSWER)
        self.assert_no_manager_changes()

    def test_start_rechecks_after_preflight(self):
        self.register()
        with patch.object(self.probe, 'status', side_effect=(NOT_RUNNING, NOT_READY)):
            self.assert_command('start', 0, STARTING)
        with patch.object(self.probe, 'status', side_effect=(NOT_RUNNING, OSError())):
            self.assert_command('start', 1, START_NOT_KNOWN)
        with patch.object(self.probe, 'status', side_effect=(NOT_RUNNING, OnlineStatusError(incompatible=True))):
            self.assert_command('start', 1, INCOMPATIBLE)
        self.manager.start.assert_not_called()
        self.probe.wait_ready.assert_not_called()

    def test_manager_start_refusal_can_find_an_already_running_ready_copy(self):
        self.register()
        self.check_manager_start_refusal(RUNNING, 0, ALREADY_RUNNING)
        self.locks.free.assert_not_called()

    def test_manager_start_refusal_can_find_a_running_copy_that_is_not_ready(self):
        self.register()
        self.check_manager_start_refusal(NOT_READY, 0, STARTING)
        self.locks.free.assert_not_called()

    def test_manager_start_refusal_proves_idle_only_with_all_locks_free(self):
        self.register()
        self.check_manager_start_refusal(NOT_RUNNING, 1, START_FAILED)
        self.locks.free.assert_called_once_with()
        self.held.assert_called_once_with()

    def test_manager_start_refusal_with_unconfirmed_outcome_reports_uncertainty(self):
        self.register()
        for observed in (OnlineStatusError(), OnlineStatusError(incompatible=True), OSError('fixture probe failure')):
            with self.subTest(observed=observed):
                self.check_manager_start_refusal(observed, 1, START_FAILED_UNCONFIRMED)
        self.locks.free.assert_not_called()
        for free in (False, OSError('fixture lock check failure')):
            with self.subTest(free=free):
                self.locks.free.side_effect = [free]
                self.check_manager_start_refusal(NOT_RUNNING, 1, START_FAILED_UNCONFIRMED)
        with patch.object(self.probe, 'locks_free', return_value=1):
            self.check_manager_start_refusal(NOT_RUNNING, 1, START_FAILED_UNCONFIRMED)

    def test_start_never_launches_unchecked_release_or_launcher(self):
        self.register()
        self.resolve.side_effect = ReleaseError()
        self.assert_command('start', 1, START_FAILED)
        self.resolve.side_effect = None
        self.launcher.write_bytes(b'foreign launcher')
        self.assert_command('start', 1, CHANGED)
        self.launcher.unlink()
        self.assert_command('start', 1, START_FAILED)
        self.assert_no_manager_changes()


if __name__ == '__main__':
    unittest.main()
