"""Prepared service commands. A fixture supplies all manager and runtime I/O."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
from threading import Lock

from duplum import private_storage
from duplum.service_config import MissingProgram, RELEASE_VERSION, ReleaseError, SETUP_UNAVAILABLE as DORMANT
from duplum.service_managers import ManagerUnavailable


INSTALLED = 'Duplum will start when you log in. It is running now.'
MAC_NOTICE = 'macOS may show a notice that Duplum can run in the background. That is expected.'
ALREADY = 'Duplum is already set up to start when you log in. Nothing was changed.'
RESTARTED = 'Duplum was set up but not running. It is running now.'
PORT_TAKEN = "Duplum's port is in use by another program, so Duplum was not set up. Nothing was changed."
MISSING = "Duplum's program folder is missing, so Duplum was not set up. Nothing was changed."
NO_USER_MANAGER = 'This computer cannot start Duplum at login. Start it by hand with: duplum serve'
REMOVED = 'Duplum will no longer start when you log in, and has been stopped. Your records were kept.'
ABSENT = 'Duplum was not set up to start when you log in. Nothing was changed.'
MANUAL = 'A Duplum started by hand is still running.'
CONFLICT = "Something else already uses Duplum's name at login, so Duplum was not set up. Nothing was changed."
DENIED = 'This computer does not allow Duplum to start at login, so Duplum was not set up. Nothing was changed.'
NOT_READY = 'Duplum did not become ready, so it was not set up. Everything was put back as it was.'
GONE = 'Duplum is set up to start when you log in, but its program is missing, so it cannot run.'
STOP_FAILED = 'Duplum could not be stopped, so nothing was changed. It is still set up to start when you log in.'
REMOVE_FAILED = 'Duplum was stopped, but is still set up to start when you log in. Run this again to finish.'
STATUS = {
    (True, True): 'Duplum is running and starts when you log in.',
    (True, False): 'Duplum is running, but is not set up to start when you log in.',
    (False, True): 'Duplum is not running. It is set up to start when you log in.',
    (False, False): 'Duplum is not running and is not set up to start when you log in.',
}
STARTING = 'Duplum is running but not ready yet.'
FILE_LIMIT = 65536
_COMMAND_LOCK = Lock()


@dataclass(frozen=True)
class LiveStatus:
    running: bool
    ready: bool = False
    version: str = None


class FileConflict(OSError):
    pass


class ServiceFiles:
    def __init__(self, home):
        self.home = Path(home)
        self.files, self.folders = [], []

    @contextmanager
    def _parent(self, path, create=False, writable=False):
        try:
            parts = path.relative_to(self.home).parts
        except ValueError:
            raise FileConflict() from None
        if not parts or '..' in parts:
            raise FileConflict()
        with ExitStack() as stack:
            parent = stack.enter_context(private_storage.open_folder(self.home, writable=writable))
            for part in parts[:-1]:
                try:
                    child = parent.folder(part, writable=writable)
                except FileNotFoundError:
                    if not create:
                        raise
                    parent.mkdir(part)
                    self.folders.append(Path(parent.path) / part)
                    child = parent.folder(part, writable=writable)
                parent = stack.enter_context(child)
            yield parent

    def read(self, path):
        try:
            with self._parent(path) as folder:
                fd = folder.open(path.name, private=True, single_link=True)
                with os.fdopen(fd, 'rb') as stream:
                    return stream.read(FILE_LIMIT + 1)
        except FileNotFoundError:
            return None

    def add(self, path, contents, *, executable=False):
        with self._parent(path, create=True, writable=True) as folder:
            fd, name = private_storage.create_temp(folder, '.duplum-')
            try:
                with os.fdopen(fd, 'wb') as stream:
                    if executable and os.name != 'nt':
                        os.fchmod(fd, 0o700)
                    stream.write(contents)
                    stream.flush()
                    private_storage.sync_file(fd)
                private_storage.publish_no_replace(folder, name, folder, path.name)
                self.files.append((path, contents))
                folder.sync()
            finally:
                folder.remove(name, lambda candidate: True)

    def remove(self, path, contents):
        try:
            with self._parent(path, writable=True) as folder:
                if folder.remove(path.name, lambda fd: os.read(fd, FILE_LIMIT + 1) == contents) not in (
                        'removed', 'absent'):
                    raise FileConflict()
                folder.sync()
        except FileNotFoundError:
            pass

    def undo_created(self):
        for path, contents in reversed(self.files):
            self.remove(path, contents)
        for path in reversed(self.folders):
            with self._parent(path, writable=True) as folder:
                folder.rmdir(path.name)
                folder.sync()


class Service:
    def __init__(self, home, manager, launchers, resolve, probe, port, *, fixture=False, log=None):
        self.home, self.manager = Path(home), manager
        self.launchers, self.resolve, self.probe, self.port = launchers, resolve, probe, port
        self.fixture = fixture is True
        self.log = log or (lambda error: None)

    def run(self, action):
        if not self.fixture or action not in ('install', 'status', 'remove'):
            return 1, (DORMANT,)
        with _COMMAND_LOCK:
            return self._run(action)

    def _run(self, action):
        files = ServiceFiles(self.home)
        try:
            try:
                manager_state = self.manager.inspect()
            except ManagerUnavailable as error:
                if self.manager.platform != 'linux':
                    raise
                self.log(error)
                if action == 'install':
                    return 1, (NO_USER_MANAGER,)
                if files.read(self.manager.path) is not None:
                    raise
                manager_state = 'missing'
            if manager_state == 'foreign':
                return 1, (CONFLICT, 'Version: unknown') if action == 'status' else (CONFLICT,)
            if action == 'status':
                return self._status(files, manager_state == 'owned')
            if action == 'remove':
                return self._remove(files, manager_state == 'owned')
            return self._install(files, manager_state == 'owned')
        except (OSError, ReleaseError) as error:
            self.log(error)
        return 1, (DORMANT, 'Version: unknown') if action == 'status' else (DORMANT,)

    def _status(self, files, installed):
        live = self.probe.status()
        try:
            release = self.resolve()
        except ReleaseError as error:
            self.log(error)
            release = None
        if live.running:
            message = STATUS[True, installed] if live.ready else STARTING
        elif installed and (release is None or any(files.read(path) is None for path in self.launchers)):
            message = GONE
        else:
            message = STATUS[False, installed]
        version = live.version if live.running else release.version if release else None
        if not isinstance(version, str) or not RELEASE_VERSION.fullmatch(version):
            version = 'unknown'
        half_installed = (files.read(self.manager.path) is not None) != installed
        return int(half_installed), (message, 'Version: ' + version)

    def _install(self, files, installed):
        try:
            release = self.resolve()
        except MissingProgram as error:
            return 1, (MISSING, str(error.path))
        artifacts = {**self.launchers, self.manager.path: self.manager.render()}
        missing = {}
        for path, contents in artifacts.items():
            current = files.read(path)
            if current is None:
                missing[path] = contents
            elif current != contents:
                return 1, (CONFLICT,)
        live = self.probe.status()
        if installed and live.ready and not missing:
            return 0, (ALREADY,)
        if not live.running and not self.probe.port_available(self.port):
            return 1, (PORT_TAKEN, str(self.port))
        registration_attempted, start_attempted = False, False
        try:
            for path, contents in missing.items():
                files.add(path, contents, executable=path in self.launchers)
            if installed and self.manager.path in missing:
                self.manager.refresh()
            if not installed:
                registration_attempted = True
                self.manager.register()
            elif not live.running:
                start_attempted = True
                self.manager.start()
            if not self.probe.wait_ready(release):
                rolled_back = self._rollback(files, registration_attempted,
                                             not live.running and (registration_attempted or start_attempted))
                return 1, (NOT_READY,) if rolled_back else ()
        except OSError as error:
            self.log(error)
            rolled_back = self._rollback(files, registration_attempted,
                                         not live.running and (registration_attempted or start_attempted))
            return 1, (DENIED,) if rolled_back else ()
        if installed and not live.running and not missing:
            return 0, (RESTARTED,)
        return 0, (INSTALLED, MAC_NOTICE) if self.manager.platform == 'macos' else (INSTALLED,)

    def _rollback(self, files, registration_attempted, stop):
        try:
            if stop and not self.probe.stop():
                return False
            if registration_attempted:
                state = self.manager.inspect()
                if state == 'foreign':
                    return False
                if state == 'owned':
                    self.manager.unregister()
                    if self.manager.inspect() != 'missing':
                        return False
            files.undo_created()
            if registration_attempted:
                self.manager.refresh()
            return True
        except OSError as error:
            self.log(error)
            return False

    def _remove(self, files, installed):
        if not installed:
            return 0, (ABSENT, MANUAL) if self.probe.status().running else (ABSENT,)
        contents = self.manager.render()
        existing = files.read(self.manager.path)
        if existing is not None and existing != contents:
            return 1, (DORMANT,)
        try:
            if not self.probe.stop():
                return 1, (STOP_FAILED,)
        except OSError as error:
            self.log(error)
            return 1, (STOP_FAILED,)
        try:
            self.manager.unregister()
            state = self.manager.inspect()
            if state == 'owned':
                return 1, (REMOVE_FAILED,)
            if state != 'missing':
                return 1, ()
        except OSError as error:
            self.log(error)
            try:
                if self.manager.inspect() == 'owned':
                    return 1, (REMOVE_FAILED,)
            except OSError as inspection_error:
                self.log(inspection_error)
            return 1, ()
        try:
            files.remove(self.manager.path, contents)
            self.manager.refresh()
        except OSError as error:
            self.log(error)
            return 1, ()
        return 0, (REMOVED,)
