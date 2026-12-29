"""Service-manager commands and artifacts, with no default command runner."""
from pathlib import Path, PureWindowsPath
import plistlib
import re
import subprocess
from xml.etree import ElementTree


class ManagerError(OSError):
    pass


class ManagerUnavailable(ManagerError):
    pass


_OUTPUT_LIMIT = 65536


def _output(data):
    if not isinstance(data, (str, bytes)) or len(data) > _OUTPUT_LIMIT:
        raise ManagerError('Invalid service manager output')
    return data


def _text(data):
    data = _output(data)
    try:
        return data.decode('utf-8') if isinstance(data, bytes) else data
    except UnicodeError as error:
        raise ManagerError('Invalid service manager text') from error


class _Manager:
    def __init__(self, runner, home, state, launch, *, account=None):
        self.runner, self.home, self.state = runner, Path(home), Path(state)
        self.launch = tuple(launch)
        if (not self.home.is_absolute() or not self.state.is_absolute() or not self.launch or not self.launch[0] or
                any(type(arg) is not str or any(c in arg for c in '\x00\r\n') for arg in self.launch)):
            raise ValueError('Invalid service launch command')

    def _run(self, *argv, check=True):
        result = self.runner(argv)
        if check and result.returncode:
            raise ManagerError(f'{argv[0]} exited {result.returncode}')
        return result

    def refresh(self):
        """Refresh registration discovery after an owned artifact is removed."""


class MacOS(_Manager):
    platform = 'macos'
    label = 'app.duplum.service'

    def __init__(self, runner, home, state, launch, *, account=None):
        super().__init__(runner, home, state, launch, account=account)
        program = Path(self.launch[0])
        if not program.is_absolute() or program.name != 'Duplum' or not re.fullmatch(r'[0-9]+', str(account)):
            raise ValueError('Invalid launchd program or user domain')
        self.domain = 'gui/' + str(account)
        self.target = self.domain + '/' + self.label
        self.path = self.home / 'Library' / 'LaunchAgents' / (self.label + '.plist')

    def render(self):
        return plistlib.dumps({
            'Label': self.label,
            'ProgramArguments': list(self.launch),
            'AssociatedBundleIdentifiers': [self.label],
            'RunAtLoad': True,
            'KeepAlive': {'SuccessfulExit': False},
            'ThrottleInterval': 10,
        })

    def inspect(self):
        result = self._run('launchctl', 'print', self.target, check=False)
        if result.returncode:
            if f'Could not find service "{self.label}"' in _text(result.stderr):
                return 'missing'
            raise ManagerError(f'launchctl print exited {result.returncode}')
        data = _text(result.stdout)
        if not data.startswith(self.target + ' = {'):
            return 'foreign'
        path = re.search(r'^\tpath = (.+)$', data, re.MULTILINE)
        program = re.search(r'^\tprogram = (.+)$', data, re.MULTILINE)
        args = re.search(r'^\targuments = \{\n((?:\t\t[^\n]*\n)+)\t\}$', data, re.MULTILINE)
        if (path and path[1] == str(self.path) and program and program[1] == self.launch[0]
                and args and tuple(line[2:] for line in args[1].splitlines()) == self.launch):
            return 'owned'
        return 'foreign'

    def register(self):
        self._run('launchctl', 'bootstrap', self.domain, str(self.path))

    def start(self):
        self._run('launchctl', 'kickstart', self.target)

    def stop(self):
        self._run('launchctl', 'kill', 'SIGTERM', self.target)

    def unregister(self):
        self._run('launchctl', 'bootout', self.target)


_TASK_NAMESPACE = 'http://schemas.microsoft.com/windows/2004/02/mit/task'


class Windows(_Manager):
    platform = 'windows'
    label = 'Duplum'

    def __init__(self, runner, home, state, launch, *, account=None):
        super().__init__(runner, home, state, launch, account=account)
        if (type(account) is not str or not re.fullmatch(r'S-1-[0-9]+(?:-[0-9]+)+', account)
                or not any(path(self.launch[0]).is_absolute() for path in (Path, PureWindowsPath))):
            raise ValueError('Invalid Task Scheduler account or program')
        self.account = account
        self.path = self.state / 'service' / 'task.xml'
        self.args = subprocess.list2cmdline(self.launch[1:])

    def render(self):
        task = ElementTree.Element('Task', {'version': '1.2', 'xmlns': _TASK_NAMESPACE})
        info = ElementTree.SubElement(task, 'RegistrationInfo')
        ElementTree.SubElement(info, 'URI').text = '\\Duplum'
        trigger = ElementTree.SubElement(ElementTree.SubElement(task, 'Triggers'), 'LogonTrigger')
        ElementTree.SubElement(trigger, 'Enabled').text = 'true'
        ElementTree.SubElement(trigger, 'UserId').text = self.account
        principal = ElementTree.SubElement(ElementTree.SubElement(task, 'Principals'), 'Principal', id='Duplum')
        ElementTree.SubElement(principal, 'UserId').text = self.account
        ElementTree.SubElement(principal, 'LogonType').text = 'InteractiveToken'
        ElementTree.SubElement(principal, 'RunLevel').text = 'LeastPrivilege'
        settings = ElementTree.SubElement(task, 'Settings')
        for key, value in (
                ('MultipleInstancesPolicy', 'IgnoreNew'), ('DisallowStartIfOnBatteries', 'false'),
                ('StopIfGoingOnBatteries', 'false'), ('Enabled', 'true'), ('ExecutionTimeLimit', 'PT0S')):
            ElementTree.SubElement(settings, key).text = value
        restart = ElementTree.SubElement(settings, 'RestartOnFailure')
        ElementTree.SubElement(restart, 'Interval').text = 'PT1M'
        ElementTree.SubElement(restart, 'Count').text = '3'
        actions = ElementTree.SubElement(task, 'Actions', Context='Duplum')
        execute = ElementTree.SubElement(actions, 'Exec')
        ElementTree.SubElement(execute, 'Command').text = self.launch[0]
        if self.args:
            ElementTree.SubElement(execute, 'Arguments').text = self.args
        return ElementTree.tostring(task, encoding='utf-16', xml_declaration=True)

    def inspect(self):
        result = self._run('schtasks', '/Query', '/TN', self.label, '/XML', '/HRESULT', check=False)
        if result.returncode & 0xffffffff == 0x80070002:
            return 'missing'
        if result.returncode:
            raise ManagerError(f'schtasks query exited {result.returncode}')
        try:
            task = ElementTree.fromstring(_output(result.stdout))
        except (ElementTree.ParseError, ValueError) as error:
            raise ManagerError('Invalid Task Scheduler registration') from error
        namespace = {'': _TASK_NAMESPACE}
        actions = task.find('Actions', namespace)
        principals = task.find('Principals', namespace)
        triggers = task.find('Triggers', namespace)
        if (actions is None or len(actions) != 1 or principals is None or len(principals) != 1
                or triggers is None or len(triggers) != 1):
            return 'foreign'
        principal = principals[0]
        if (actions.get('Context') == principal.get('id') == 'Duplum'
                and principal.tag == f'{{{_TASK_NAMESPACE}}}Principal'
                and principal.findtext('UserId', namespaces=namespace) == self.account
                and principal.findtext('LogonType', namespaces=namespace) == 'InteractiveToken'
                and principal.findtext('RunLevel', namespaces=namespace) == 'LeastPrivilege'
                and triggers.findtext('LogonTrigger/UserId', namespaces=namespace) == self.account
                and triggers.findtext('LogonTrigger/Enabled', default='true', namespaces=namespace) == 'true'
                and task.findtext('Settings/Enabled', default='true', namespaces=namespace) == 'true'
                and actions.findtext('Exec/Command', namespaces=namespace) == self.launch[0]
                and actions.findtext('Exec/Arguments', default='', namespaces=namespace) == self.args):
            return 'owned'
        return 'foreign'

    def register(self):
        self._run('schtasks', '/Create', '/TN', self.label, '/XML', str(self.path))
        self.start()

    def start(self):
        self._run('schtasks', '/Run', '/TN', self.label)

    def unregister(self):
        self._run('schtasks', '/Delete', '/TN', self.label, '/F')


class Linux(_Manager):
    platform = 'linux'
    label = 'duplum.service'

    def __init__(self, runner, home, state, launch, *, account=None):
        super().__init__(runner, home, state, launch, account=account)
        if len(self.launch) != 1 or not Path(self.launch[0]).is_absolute():
            raise ValueError('Invalid systemd launcher')
        self.path = self.home / '.config' / 'systemd' / 'user' / self.label

    def render(self):
        # systemd expands specifiers even in quotes. The colon switches off
        # environment substitution and the quotes preserve a single path.
        launcher = self.launch[0].replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
        return ('[Unit]\nDescription=Duplum\n\n'
                f'[Service]\nExecStart=:"{launcher}"\nRestart=on-failure\nRestartSec=10\n\n'
                '[Install]\nWantedBy=default.target\n').encode('utf-8')

    def _systemctl(self, *args, check=True):
        return self._run('systemctl', '--user', *args, check=check)

    def inspect(self):
        try:
            available = self._systemctl('show', '--property=Version', check=False)
        except (FileNotFoundError, PermissionError) as error:
            raise ManagerUnavailable('No systemd user manager') from error
        if available.returncode:
            raise ManagerUnavailable('No systemd user manager')
        result = self._systemctl('show', self.label,
                                 '--property=LoadState,UnitFileState,FragmentPath,ExecStart,DropInPaths', check=False)
        lines = _text(result.stdout).splitlines()
        properties = dict(line.split('=', 1) for line in lines if '=' in line)
        if len(properties) != len(lines) or 'LoadState' not in properties:
            raise ManagerError('Invalid systemd unit status')
        if (properties['LoadState'] == 'not-found'
                and not any(properties.get(key) for key in ('FragmentPath', 'ExecStart', 'DropInPaths'))):
            return 'missing'
        if result.returncode:
            raise ManagerError(f'systemd show exited {result.returncode}')
        program = self.launch[0]
        unit = properties.get('ExecStart', '')
        expected = f'{{ path={program} ; argv[]={program} ;'
        if (properties['LoadState'] == 'loaded' and properties.get('FragmentPath') == str(self.path)
                and not properties.get('DropInPaths') and unit.startswith(expected) and unit.count('{ path=') == 1):
            if properties.get('UnitFileState') == 'enabled':
                return 'owned'
            if properties.get('UnitFileState') in ('disabled', 'enabled-runtime'):
                return 'missing'
        return 'foreign'

    def register(self):
        self.refresh()
        self._systemctl('enable', '--now', self.label)

    def start(self):
        self._systemctl('start', self.label)

    def stop(self):
        self._systemctl('stop', self.label)

    def unregister(self):
        self._systemctl('disable', '--now', self.label)

    def refresh(self):
        self._systemctl('daemon-reload')
