"""Service artifacts and exact manager calls in throwaway homes."""
from collections import deque
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import plistlib
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from duplum import private_storage, service_config
from duplum.cli import service_launch
from duplum.service_managers import Linux, MacOS, ManagerError, ManagerUnavailable, Windows
from duplum.services import LiveStatus, Service, ServiceFiles, StopResult


class ServiceArtifacts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve() / 'Fixture Home'
        self.state = self.home / '.live-room' / 'duplum'
        for path in (self.home, self.state.parent, self.state, self.state / 'runtime'):
            private_storage.make_private_folder(str(path))
        self.launcher = str(self.state / 'runtime' / 'Duplum')
        self.commands = deque()
        self.addCleanup(lambda: self.assertFalse(self.commands, 'Expected manager calls were skipped.'))

    def expect(self, command, *, status=0, stdout=b'', stderr=b''):
        self.commands.append((command, status, stdout, stderr))

    def runner(self, command):
        self.assertTrue(self.commands, f'Unexpected manager call: {command!r}')
        expected, status, stdout, stderr = self.commands.popleft()
        self.assertEqual(tuple(command), expected)
        return CompletedProcess(command, status, stdout, stderr)

    def test_macos_login_item_names_duplum_and_uses_its_exact_agent(self):
        manager = MacOS(self.runner, self.home, self.state, (self.launcher,), account=500)
        path = self.home / 'Library' / 'LaunchAgents' / 'app.duplum.service.plist'
        self.assertEqual(manager.path, path)
        for key, value in {
            'Label': 'app.duplum.service',
            'ProgramArguments': [self.launcher],
            'AssociatedBundleIdentifiers': ['app.duplum.service'],
            'RunAtLoad': True,
            'KeepAlive': {'SuccessfulExit': False},
            'ThrottleInterval': 10,
        }.items():
            self.assertEqual(plistlib.loads(manager.render())[key], value)
        service = 'gui/500/app.duplum.service'
        owned = (f'{service} = {{\n\tpath = {path}\n\tprogram = {self.launcher}'
                 f'\n\targuments = {{\n\t\t{self.launcher}\n\t}}\n}}\n').encode()
        query = ('launchctl', 'print', service)
        self.expect(query, status=113, stderr=b'Could not find service "app.duplum.service" in domain for user gui: 500')
        self.assertEqual(manager.inspect(), 'missing')
        self.expect(query, stdout=owned)
        self.assertEqual(manager.inspect(), 'owned')
        self.expect(query, stdout=owned.replace(str(path).encode(), b'/fixture/other.plist'))
        self.assertEqual(manager.inspect(), 'foreign')
        self.expect(query, stdout=owned.replace(self.launcher.encode(), b'/fixture/Duplum'))
        self.assertEqual(manager.inspect(), 'foreign')
        self.expect(query, status=1, stderr=b'Unrelated fixture error')
        with self.assertRaises(ManagerError):
            manager.inspect()
        self.expect(('launchctl', 'bootstrap', 'gui/500', str(path)))
        self.expect(('launchctl', 'kickstart', service))
        self.expect(('launchctl', 'kill', 'SIGTERM', service))
        self.expect(('launchctl', 'bootout', service))
        manager.register()
        manager.start()
        manager.stop()
        manager.unregister()

    def test_windows_task_runs_at_login_without_a_time_or_battery_limit(self):
        launch = (r'C:\Fixture Home\pythonw.exe', '-I', r'C:\Fixture Home\Duplum.py')
        sid = 'S-1-5-21-1000'
        manager = Windows(self.runner, self.home, self.state, launch, account=sid)
        self.assertEqual(manager.path, self.state / 'service' / 'task.xml')
        rendered = manager.render()
        self.assertIn(rendered[:2], (b'\xff\xfe', b'\xfe\xff'))
        task = ET.fromstring(rendered)
        for path, value in {
            'Triggers/{*}LogonTrigger/{*}UserId': sid,
            'Principals/{*}Principal/{*}UserId': sid,
            'Principals/{*}Principal/{*}LogonType': 'InteractiveToken',
            'Principals/{*}Principal/{*}RunLevel': 'LeastPrivilege',
            'Settings/{*}ExecutionTimeLimit': 'PT0S',
            'Settings/{*}DisallowStartIfOnBatteries': 'false',
            'Settings/{*}StopIfGoingOnBatteries': 'false',
            'Settings/{*}MultipleInstancesPolicy': 'IgnoreNew',
            'Settings/{*}RestartOnFailure/{*}Interval': 'PT1M',
            'Actions/{*}Exec/{*}Command': launch[0],
            'Actions/{*}Exec/{*}Arguments': r'-I "C:\Fixture Home\Duplum.py"',
        }.items():
            with self.subTest(path=path):
                self.assertEqual(task.findtext('{*}' + path), value)
        self.assertGreater(int(task.findtext('{*}Settings/{*}RestartOnFailure/{*}Count')), 0)

    def test_windows_queries_and_changes_only_the_exact_task(self):
        launcher = (r'C:\Fixture Home\pythonw.exe', '-I', r'C:\Fixture Home\Duplum.py')
        manager = Windows(self.runner, self.home, self.state, launcher, account='S-1-5-21-1000')
        query = ('schtasks', '/Query', '/TN', 'Duplum', '/XML', '/HRESULT')
        self.expect(query, status=0x80070002)
        self.assertEqual(manager.inspect(), 'missing')
        rendered = manager.render()
        self.expect(query, stdout=rendered)
        self.assertEqual(manager.inspect(), 'owned')
        task = ET.fromstring(rendered)
        task.find('{*}Actions/{*}Exec/{*}Arguments').text = '-I Other.py'
        self.expect(query, stdout=ET.tostring(task, encoding='utf-16'))
        self.assertEqual(manager.inspect(), 'foreign')
        task = ET.fromstring(rendered)
        actions = task.find('{*}Actions')
        actions.append(ET.fromstring(ET.tostring(actions[0])))
        self.expect(query, stdout=ET.tostring(task, encoding='utf-16'))
        self.assertEqual(manager.inspect(), 'foreign')
        self.expect(query, status=0x80070005, stderr=b'Unrelated fixture error')
        with self.assertRaises(ManagerError):
            manager.inspect()
        self.expect(('schtasks', '/Create', '/TN', 'Duplum', '/XML', str(manager.path)))
        self.expect(('schtasks', '/Run', '/TN', 'Duplum'))
        manager.register()
        self.expect(('schtasks', '/Run', '/TN', 'Duplum'))
        manager.start()
        self.expect(('schtasks', '/Delete', '/TN', 'Duplum', '/F'))
        manager.unregister()

    def test_linux_unit_keeps_literal_path_and_restarts_on_failure(self):
        launcher = str(self.state / 'space % and $' / 'Duplum')
        manager = Linux(self.runner, self.home, self.state, (launcher,))
        self.assertEqual(manager.path, self.home / '.config' / 'systemd' / 'user' / 'duplum.service')
        rendered = manager.render().decode()
        escaped = launcher.replace('\\', '\\\\').replace('%', '%%')
        for line in ('[Unit]', 'Description=Duplum', '[Service]', f'ExecStart=:"{escaped}"',
                     'Restart=on-failure', 'RestartSec=10', '[Install]', 'WantedBy=default.target'):
            self.assertIn(line, rendered.splitlines())

    def test_linux_user_manager_and_exact_unit_have_separate_probes(self):
        manager = Linux(self.runner, self.home, self.state, (self.launcher,))
        query = ('systemctl', '--user', 'show', 'duplum.service',
                 '--property=LoadState,UnitFileState,FragmentPath,ExecStart,DropInPaths')
        probe = ('systemctl', '--user', 'show', '--property=Version')
        self.expect(probe, status=1, stderr=b'Failed to connect to bus: no fixture session')
        with self.assertRaises(ManagerUnavailable):
            manager.inspect()
        self.expect(probe, stdout=b'Version=255\n')
        self.expect(query, stdout=b'LoadState=not-found\nUnitFileState=\nFragmentPath=\nExecStart=\nDropInPaths=\n')
        self.assertEqual(manager.inspect(), 'missing')
        owned = (f'LoadState=loaded\nUnitFileState=enabled\nFragmentPath={manager.path}\n'
                 f'ExecStart={{ path={self.launcher} ; argv[]={self.launcher} ; ignore_errors=no }}\n'
                 'DropInPaths=\n').encode()
        for expected, reply in (
                ('owned', owned), ('missing', owned.replace(b'enabled', b'disabled')),
                ('foreign', owned.replace(self.launcher.encode(), b'/fixture/other')),
                ('foreign', owned.replace(b'DropInPaths=', b'DropInPaths=/fixture/guard.conf'))):
            with self.subTest(status=expected):
                self.expect(probe, stdout=b'Version=255\n')
                self.expect(query, stdout=reply)
                self.assertEqual(manager.inspect(), expected)
        self.expect(('systemctl', '--user', 'daemon-reload'))
        self.expect(('systemctl', '--user', 'enable', '--now', 'duplum.service'))
        self.expect(('systemctl', '--user', 'start', 'duplum.service'))
        self.expect(('systemctl', '--user', 'stop', 'duplum.service'))
        self.expect(('systemctl', '--user', 'disable', '--now', 'duplum.service'))
        self.expect(('systemctl', '--user', 'daemon-reload'))
        manager.register()
        manager.start()
        manager.stop()
        manager.unregister()
        manager.refresh()

    def test_owner_commands_only_inspect_and_start_the_existing_job(self):
        mac = MacOS(self.runner, self.home, self.state, (self.launcher,), account=500)
        windows = Windows(self.runner, self.home, self.state, (self.launcher,), account='S-1-5-21-1000')
        linux = Linux(self.runner, self.home, self.state, (self.launcher,))
        mac_owned = (f'{mac.target} = {{\n\tpath = {mac.path}\n\tprogram = {self.launcher}'
                     f'\n\targuments = {{\n\t\t{self.launcher}\n\t}}\n}}\n').encode()
        linux_owned = (f'LoadState=loaded\nUnitFileState=enabled\nFragmentPath={linux.path}\n'
                       f'ExecStart={{ path={self.launcher} ; argv[]={self.launcher} ; ignore_errors=no }}\n'
                       'DropInPaths=\n').encode()
        cases = (
            (mac, ((('launchctl', 'print', mac.target), mac_owned),), ('launchctl', 'kickstart', mac.target)),
            (windows, ((('schtasks', '/Query', '/TN', 'Duplum', '/XML', '/HRESULT'), windows.render()),),
             ('schtasks', '/Run', '/TN', 'Duplum')),
            (linux, ((('systemctl', '--user', 'show', '--property=Version'), b'Version=255\n'),
                     (('systemctl', '--user', 'show', linux.label,
                       '--property=LoadState,UnitFileState,FragmentPath,ExecStart,DropInPaths'), linux_owned)),
             ('systemctl', '--user', 'start', linux.label)),
        )
        ready = LiveStatus(True, True, '1.2.3')
        for manager, queries, command in cases:
            with self.subTest(platform=manager.platform):
                registration = manager.render()
                ServiceFiles(self.home).add(manager.path, registration)
                probe = Mock()
                probe.status.side_effect = (LiveStatus(False), LiveStatus(False), ready, ready)
                probe.stop_for_owner.return_value = StopResult.STOPPED
                service = Service(self.home, manager, {}, Mock(), probe, 9417, fixture=True)
                for query, reply in queries:
                    self.expect(query, stdout=reply)
                self.expect(command)
                self.assertEqual(service.run('start'), (0, ('Duplum is running.',)))
                for query, reply in queries:
                    self.expect(query, stdout=reply)
                self.assertEqual(service.run('stop'), (0, (
                    'Duplum has been stopped. It starts again when you next log in, or with:', 'duplum service start')))
                self.assertEqual(manager.path.read_bytes(), registration)
                probe.stop_for_owner.assert_called_once_with()
                probe.stop.assert_not_called()

    def private_bytes(self, path, payload):
        if path.exists():
            path.write_bytes(payload)
        else:
            with os.fdopen(private_storage.create_private_file(str(path)), 'wb') as output:
                output.write(payload)

    def release(self, name, version):
        root = self.home / name
        for path in (root, root / 'duplum', root / 'duplum' / 'connector', root / 'bin', root / 'Scripts'):
            private_storage.make_private_folder(str(path))
        self.private_bytes(root / 'release.json', self.manifest(version))
        self.private_bytes(root / 'duplum' / 'connector' / 'peer.mjs', b'fixture')
        for program in (root / 'bin' / 'duplum', root / 'Scripts' / 'duplum.exe'):
            self.private_bytes(program, b'fixture program')
            if os.name != 'nt':
                program.chmod(0o700)
        return root

    def manifest(self, version='1.2.3', **changes):
        return json.dumps(dict({'version': version, 'reader': 1, 'protocol': 1}, **changes)).encode()

    @property
    def pointer(self):
        return self.state / 'runtime' / 'current'

    def selected(self, root):
        self.private_bytes(self.pointer, (str(root) + '\n').encode())

    def resolve(self, *, platform=None):
        return service_config.resolve_release(self.state, min_reader=1, protocol=1, os_name=platform)

    def test_release_pointer_rejects_unsafe_path_text_and_unsupported_manifests(self):
        root = self.release('First Release', '1.2.3')
        self.selected(root)
        release = self.resolve()
        self.assertEqual((release.root, release.version), (root, '1.2.3'))
        for pointer in ('First Release\n', f'{root}\n{root}\n', str(root / '..' / root.name), 'x' * 8193):
            with self.subTest(pointer=pointer[:35]):
                self.private_bytes(self.pointer, pointer.encode())
                with self.assertRaises(service_config.ReleaseError):
                    self.resolve()
        self.selected(root)
        for encoded in (
                self.manifest(reader=0), self.manifest(protocol=2), self.manifest(version='1.0\nforged'),
                self.manifest(reader=True), self.manifest(extra=True),
                b'{"version":"1.0","version":"1.1","protocol":1,"reader":1}'):
            with self.subTest(manifest=encoded):
                self.private_bytes(root / 'release.json', encoded)
                with self.assertRaises(service_config.ReleaseError):
                    self.resolve()
        self.private_bytes(root / 'release.json', self.manifest(reader=2))
        self.assertEqual(self.resolve().version, '1.2.3')

    def test_release_reports_missing_program_and_requires_connector(self):
        root = self.release('Checked Release', '1.2.3')
        self.selected(self.home / 'Missing Release')
        with self.assertRaises(service_config.MissingProgram) as missing:
            self.resolve(platform='win32')
        self.assertEqual(missing.exception.path, self.home / 'Missing Release')
        self.selected(root)
        program = root / 'Scripts' / 'duplum.exe'
        windows = self.resolve(platform='win32')
        self.assertEqual(windows.argv, (str(program), 'serve', '--state-dir', str(self.state)))
        program.unlink()
        with self.assertRaises(service_config.MissingProgram) as missing:
            self.resolve(platform='win32')
        self.assertEqual(missing.exception.path, program)
        self.private_bytes(program, b'fixture program')
        (root / 'duplum' / 'connector' / 'peer.mjs').unlink()
        with self.assertRaises(service_config.ReleaseError):
            self.resolve(platform='win32')

    def test_release_resolves_only_the_checked_pointer_with_ambient_settings(self):
        selected = self.release('Selected Release', '1.2.3')
        ambient = self.release('Ambient Release', '9.9.9')
        self.selected(selected)
        with patch.dict(os.environ, {
                'HOME': str(ambient), 'USERPROFILE': str(ambient), 'APPDATA': str(ambient),
                'DUPLUM_HOME': str(ambient), 'DUPLUM_STATE_DIR': str(ambient),
                'DUPLUM_RELEASE': str(ambient), 'PATH': str(ambient / 'Scripts')}):
            self.assertEqual(self.resolve(platform='win32'), service_config.Release(
                selected, '1.2.3', (str(selected / 'Scripts' / 'duplum.exe'),
                                    'serve', '--state-dir', str(self.state))))
            self.pointer.unlink()
            with self.assertRaises(service_config.ReleaseError):
                self.resolve(platform='win32')

    @unittest.skipIf(os.name == 'nt', 'This fixture changes POSIX permissions and links.')
    def test_release_pointer_and_selected_artifacts_refuse_unsafe_permissions_and_links(self):
        root = self.release('Checked Release', '1.2.3')
        self.selected(root)
        self.pointer.chmod(0o644)
        with self.assertRaises(service_config.ReleaseError):
            self.resolve()
        self.pointer.chmod(0o600)
        alias = self.home / 'Another Pointer'
        os.link(self.pointer, alias)
        with self.assertRaises(service_config.ReleaseError):
            self.resolve()
        alias.unlink()
        self.pointer.rename(alias)
        self.pointer.symlink_to(alias)
        with self.assertRaises(service_config.ReleaseError):
            self.resolve()
        self.pointer.unlink()
        alias.rename(self.pointer)
        root.chmod(0o777)
        with self.assertRaises(service_config.ReleaseError):
            self.resolve()
        root.chmod(0o700)
        program = root / 'bin' / 'duplum'
        program.chmod(0o600)
        with self.assertRaises(service_config.ReleaseError):
            self.resolve()
        program.chmod(0o700)
        program.rename(root / 'bin' / 'Another Program')
        program.symlink_to(root / 'bin' / 'Another Program')
        with self.assertRaises(service_config.ReleaseError):
            self.resolve()

    def test_stable_launchers_resolve_each_pointer_and_keep_child_status(self):
        first = self.release('First Release', '1.2.3')
        second = self.release('Second Release', '2.0.0')
        pythonw = self.home / 'pythonw.exe'
        self.assertEqual(service_config.launcher_argv(self.state, pythonw, 'win32'),
                         (str(pythonw), '-I', str(self.state / 'runtime' / 'Duplum.py'),
                          '--state-dir', str(self.state)))
        windows_files = service_config.launcher_files(self.state, pythonw, 'win32')
        self.assertEqual(list(windows_files), [self.state / 'runtime' / 'Duplum.py'])
        self.assertEqual(windows_files[self.state / 'runtime' / 'Duplum.py'].split(),
                         b'from duplum.cli.service_launch import main raise SystemExit(main())'.split())
        unix_files = service_config.launcher_files(self.state, self.home / 'fixture python', 'darwin')
        self.assertEqual(list(unix_files), [Path(self.launcher)])
        self.assertIn(b'-I -m duplum.cli.service_launch --state-dir', unix_files[Path(self.launcher)])
        self.assertNotIn(str(first).encode(), unix_files[Path(self.launcher)])
        run = Mock(side_effect=(17, 23))
        for root, code in ((first, 17), (second, 23)):
            self.selected(root)
            self.assertEqual(service_launch.launch(self.state, min_reader=1, protocol=1, runner=run,
                                                   os_name='win32'), code)
            run.assert_called_with((str(root / 'Scripts' / 'duplum.exe'), 'serve', '--state-dir', str(self.state)))

    def test_shipped_launcher_refuses_without_reading_a_pointer(self):
        stderr = io.StringIO()
        with patch.object(service_launch, 'resolve_release', side_effect=AssertionError('No production resolution.')), \
                redirect_stderr(stderr):
            self.assertEqual(service_launch.main(), 1)
        self.assertEqual(stderr.getvalue(),
                         'This command is not turned on in this version. '
                         'Agent messaging still runs inside Motet. Nothing was changed.\n')
