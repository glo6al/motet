"""Prepared service commands. A fixture supplies all manager and runtime I/O."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
from enum import Enum, auto
import os
from pathlib import Path
import stat
from threading import Lock

from duplum import private_storage
from duplum.service_config import (
    COMMAND_DISABLED, MissingProgram, OnlineStatusError, RELEASE_VERSION, ReleaseError, SETUP_UNAVAILABLE,
)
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
DENIED = 'This computer does not allow Duplum to start at login, so it was not set up. Nothing was changed.'
NOT_READY = 'Duplum did not become ready, so it was not set up. Everything was put back as it was.'
GONE = ('Duplum is set up to start when you log in, but its program is missing, so it cannot run. '
        'Run duplum service install to mend it.')
STOP_FAILED = 'Duplum could not be stopped, so nothing was changed. It is still set up to start when you log in.'
REMOVE_FAILED = ('Duplum was stopped, but could not be fully removed, so it may still start when you log in. '
                 'Run this again to finish.')
MANAGER_UNAVAILABLE = 'This computer could not say whether Duplum is set up to start when you log in. Nothing was changed.'
START_FAILED = 'Duplum is set up to start when you log in, but it could not be started now. Nothing was changed.'
CHANGED_ENTRY = "The entry under Duplum's name at login is not as Duplum made it, so it was left alone. Nothing was changed."
ROLLBACK_UNKNOWN = ('The set-up did not finish and could not be fully taken back. Duplum may be running, '
                    'and may start when you log in. Check with: duplum service status')
HALF_INSTALLED = ('Duplum is only partly set up to start when you log in. '
                  'Run duplum service install to finish it, or duplum service remove to take it out.')
STATUS = {
    (True, True): 'Duplum is running and starts when you log in.',
    (True, False): 'Duplum is running, but is not set up to start when you log in.',
    (False, True): 'Duplum is not running. It is set up to start when you log in.',
    (False, False): 'Duplum is not running and is not set up to start when you log in.',
}
STARTING = 'Duplum is running but not ready yet.'
NOT_ANSWERING = 'Motet is not answering Duplum, so agent messaging is waiting.'   # WORDING.md H61
STOPPED_SERVICE = ('Duplum has been stopped. It starts again when you next log in, or with:', 'duplum service start')
ALREADY_STOPPED = 'Duplum is not running. Nothing was changed.'
STOP_NOT_SET_UP = 'Duplum is not set up on this computer, and is not running. Nothing was changed.'
STOP_PENDING = 'Duplum is stopping but has not finished. Run this again in a minute.'
STOP_NO_ANSWER = 'Duplum did not answer, so it may still be running. Run this again in a minute.'
STARTED_SERVICE = 'Duplum is running.'
ALREADY_RUNNING = 'Duplum is already running.'
CHECK_STARTING = (STARTING + ' Check again with:', 'duplum service status')
START_NOT_SET_UP = ('Duplum is not set up on this computer. Set it up with:', 'duplum service install')
START_NO_ANSWER = ('Duplum is running but did not answer, so nothing was started. '
                   'Try again in a minute, or stop it first with:', 'duplum service stop')
START_NOT_KNOWN = 'This program could not tell whether Duplum is running, so nothing was started. Try again in a minute.'
START_FAILED_UNCONFIRMED = ('The start did not finish cleanly, so Duplum may be running. Check with:',
                            'duplum service status')
START_ENDED = ('Duplum started, then stopped before it was ready. This computer may start it again by itself. '
               'Check with:', 'duplum service status')
START_UNCONFIRMED = ('Duplum was started but did not answer, so it may not be running. Check with:',
                     'duplum service status')
FILE_LIMIT = 65536
_COMMAND_LOCK = Lock()


@dataclass(frozen=True)
class LiveStatus:
    running: bool
    ready: bool = False
    version: str = None
    host: str = None


class StopResult(Enum):
    NO_ANSWER = auto()
    PENDING = auto()
    STOPPED = auto()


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
            parent = stack.enter_context(private_storage.open_folder(os.fspath(self.home), writable=writable))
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

    def read(self, path, *, registration=False):
        try:
            with self._parent(path) as folder:
                try:
                    if registration and not private_storage.WIN:
                        info = folder.child_stat(path.name)
                        private_storage.posix_verdict(info, single_link=True)
                        if stat.S_IMODE(info.st_mode) != 0o600:
                            raise FileConflict()
                    fd = folder.open(path.name, private=True, single_link=True)
                except private_storage.PrivateStorageError as error:
                    if registration and error.reason in ('link', 'not_regular', 'owner', 'access', 'links', 'changed'):
                        raise FileConflict() from error
                    raise
                except OSError as error:
                    if registration and error.errno == errno.ELOOP:
                        raise FileConflict() from error
                    raise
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
        def verified(fd):
            private_storage.check_private_fd(fd, single_link=True)
            return os.read(fd, FILE_LIMIT + 1) == contents

        try:
            with self._parent(path, writable=True) as folder:
                if folder.remove(path.name, verified) not in ('removed', 'absent'):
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
        if not self.fixture or action not in ('install', 'status', 'remove', 'stop', 'start'):
            return 1, (COMMAND_DISABLED,)
        with _COMMAND_LOCK:
            if action == 'stop':
                return self._stop_service()
            if action == 'start':
                return self._start_service()
            return self._run(action)

    def _live_for_stop_start(self):
        try:
            return self.probe.status(), None
        except OSError as error:
            self.log(error)
            return None, error

    def _stop_service(self):
        live, error = self._live_for_stop_start()
        if live is None:
            if isinstance(error, OnlineStatusError) and error.incompatible:
                return 1, (str(error),)
            return 1, (STOP_NO_ANSWER,)
        if live.running:
            result = self.probe.stop_for_owner()
            if result is StopResult.STOPPED:
                return 0, STOPPED_SERVICE
            return 1, (STOP_PENDING if result is StopResult.PENDING else STOP_NO_ANSWER,)
        if self.probe.locks_free() is not True:
            return 1, (STOP_NO_ANSWER,)
        try:
            if self.manager.inspect() == 'missing' and ServiceFiles(self.home).read(
                    self.manager.path, registration=True) is None:
                return 1, (STOP_NOT_SET_UP,)
        except OSError as error:
            self.log(error)
        return 0, (ALREADY_STOPPED,)

    @staticmethod
    def _before_start(live, error):
        if isinstance(error, OnlineStatusError):
            return (1, (str(error),)) if error.incompatible else (1, START_NO_ANSWER)
        if live is None:
            return 1, (START_NOT_KNOWN,)
        if live.running:
            return 0, (ALREADY_RUNNING,) if live.ready else CHECK_STARTING
        return None

    def _start_service(self):
        result = self._before_start(*self._live_for_stop_start())
        if result is not None:
            return result
        try:
            manager_state = self.manager.inspect()
        except OSError as error:
            self.log(error)
            return 1, (MANAGER_UNAVAILABLE,)

        if manager_state not in ('owned', 'missing'):
            return 1, (CHANGED_ENTRY,)
        files = ServiceFiles(self.home)
        try:
            existing = files.read(self.manager.path, registration=True)
        except OSError as error:
            self.log(error)
            return 1, (CHANGED_ENTRY,)
        if existing is not None and existing != self.manager.render():
            return 1, (CHANGED_ENTRY,)
        if (manager_state == 'owned') != (existing is not None):
            return 1, (HALF_INSTALLED + ' Nothing was changed.',)
        if manager_state == 'missing':
            return 1, START_NOT_SET_UP

        try:
            release = self.resolve()
            for path, contents in self.launchers.items():
                current = files.read(path)
                if current is None:
                    return 1, (START_FAILED,)
                if current != contents:
                    return 1, (CHANGED_ENTRY,)
        except (OSError, ReleaseError) as error:
            self.log(error)
            return 1, (START_FAILED,)

        result = self._before_start(*self._live_for_stop_start())
        if result is not None:
            return result
        try:
            self.manager.start()
        except OSError as error:
            self.log(error)
            live, _ = self._live_for_stop_start()
            if live is not None:
                if live.running:
                    return 0, (ALREADY_RUNNING,) if live.ready else CHECK_STARTING
                if self.probe.locks_free() is True:
                    return 1, (START_FAILED,)
            return 1, START_FAILED_UNCONFIRMED

        try:
            self.probe.wait_ready(release)
        except OSError as error:
            self.log(error)
        live, _ = self._live_for_stop_start()
        if live is not None and live.ready:
            return 0, (STARTED_SERVICE,)
        if live is not None and live.running:
            return 0, CHECK_STARTING
        try:
            held = self.probe.holds_records()
        except OSError as error:
            self.log(error)
            return 1, START_UNCONFIRMED
        if held is True:
            return 0, CHECK_STARTING
        if held is False:
            return 1, START_ENDED
        return 1, START_UNCONFIRMED

    def _run(self, action):
        files = ServiceFiles(self.home)
        try:
            try:
                manager_state = self.manager.inspect()
            except ManagerUnavailable as error:
                self.log(error)
                if self.manager.platform != 'linux':
                    return self._refuse(action, MANAGER_UNAVAILABLE)
                existing = files.read(self.manager.path, registration=True)
                if existing is not None and existing != self.manager.render():
                    raise FileConflict()
                if action == 'install':
                    return 1, (NO_USER_MANAGER,)
                if existing is not None:
                    return self._refuse(action, MANAGER_UNAVAILABLE)
                manager_state = 'missing'
            except OSError as error:
                self.log(error)
                return self._refuse(action, MANAGER_UNAVAILABLE)
            if manager_state == 'foreign':
                raise FileConflict()
            contents = self.manager.render()
            existing = files.read(self.manager.path, registration=True)
            if existing is not None and existing != contents:
                raise FileConflict()
            installed = manager_state == 'owned'
            if action == 'status':
                return self._status(files, installed, existing is not None)
            if action == 'remove':
                return self._remove(files, installed, existing is not None, contents)
            return self._install(files, installed, existing, contents)
        except FileConflict as error:
            self.log(error)
            return self._refuse(action, CONFLICT if action == 'install' else CHANGED_ENTRY)
        except OnlineStatusError as error:
            return self._refuse(action, str(error))
        except (OSError, ReleaseError) as error:
            self.log(error)
        return self._refuse(action, SETUP_UNAVAILABLE)

    @staticmethod
    def _refuse(action, message):
        return 1, (message, 'Version: unknown') if action == 'status' else (message,)

    def _status(self, files, installed, has_file):
        live = self.probe.status()
        missing_program = False
        try:
            release = self.resolve()
        except MissingProgram as error:
            self.log(error)
            missing_program, release = True, None
        except ReleaseError as error:
            self.log(error)
            release = None
        half_installed = has_file != installed
        launcher_missing = not live.running and installed and any(files.read(path) is None for path in self.launchers)
        if not live.running and installed and (missing_program or launcher_missing):
            message = GONE
        elif half_installed:
            message = HALF_INSTALLED
        elif installed and not live.running and release is None:
            return self._refuse('status', SETUP_UNAVAILABLE)
        elif live.running and not live.ready:
            message = STARTING
        else:
            message = STATUS[live.running, installed]
        version = live.version if live.running else release.version if release else None
        if not isinstance(version, str) or not RELEASE_VERSION.fullmatch(version):
            version = 'unknown'
        if live.running and live.host == 'not_answering':
            return int(half_installed), (message, 'Version: ' + version, NOT_ANSWERING)
        return int(half_installed), (message, 'Version: ' + version)

    def _install(self, files, installed, existing, registration):
        try:
            release = self.resolve()
        except MissingProgram as error:
            return 1, (MISSING, str(error.path))
        missing = {}
        for path, contents in self.launchers.items():
            current = files.read(path)
            if current is None:
                missing[path] = contents
            elif current != contents:
                return 1, (CONFLICT,)
        if existing is None:
            missing[self.manager.path] = registration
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
                failure = START_FAILED if installed else NOT_READY
                return 1, (failure if rolled_back else ROLLBACK_UNKNOWN,)
        except OSError as error:
            self.log(error)
            rolled_back = self._rollback(files, registration_attempted,
                                         not live.running and (registration_attempted or start_attempted))
            failure = START_FAILED if installed else DENIED
            return 1, (failure if rolled_back else ROLLBACK_UNKNOWN,)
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

    def _remove(self, files, installed, has_file, contents):
        if not installed:
            running = self.probe.status().running
            if not has_file:
                return 0, (ABSENT, MANUAL) if running else (ABSENT,)
        else:
            running = False
            try:
                if not self.probe.stop():
                    return 1, (STOP_FAILED,)
            except OSError as error:
                self.log(error)
                return 1, (STOP_FAILED,)
            try:
                self.manager.unregister()
                if self.manager.inspect() != 'missing':
                    return 1, (REMOVE_FAILED,)
            except OSError as error:
                self.log(error)
                return 1, (REMOVE_FAILED,)
        try:
            files.remove(self.manager.path, contents)
            self.manager.refresh()
        except OSError as error:
            self.log(error)
            return 1, (MANUAL,) if running else (REMOVE_FAILED,)
        return 0, (MANUAL,) if running else (REMOVED,)
