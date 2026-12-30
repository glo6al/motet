"""Read-only native attachment facts and held managed backup entries."""
import json
import os
import re
import stat

from duplum import backup_files as io, backup_layout as layout, private_storage as private


_WINDOWS_CONTROL = private.WIN


class CaptureError(OSError):
    def __init__(self, kind, **details):
        super().__init__(kind)
        self.kind, self.details = kind, details


def authority_state(fd):
    """Read only the bounded canonical state chain from its already-pinned file."""
    try:
        identity = private.file_identity(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        raw = bytearray()
        while len(raw) <= 4096:
            block = os.read(fd, 4097 - len(raw))
            if not block:
                break
            raw.extend(block)
        if private.file_identity(fd) != identity:
            raise CaptureError('changed')
        if not raw or len(raw) > 4096 or not raw.endswith(b'\n'):
            raise ValueError()
        values = [json.loads(line) for line in bytes(raw).splitlines()]
        canonical = b''.join((json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)+'\n').encode('ascii') for value in values)
        if canonical != raw or not 1 <= len(values) <= 3:
            raise ValueError()
        first = values[0]
        nonce = lambda value: isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None
        if (not isinstance(first, dict) or set(first) != {'v', 'state', 'owner'}
                or type(first['v']) is not int or first['v'] != 1
                or first['state'] != 'never_created' or not nonce(first['owner'])):
            raise ValueError()
        if len(values) > 1:
            creating = values[1]
            if (not isinstance(creating, dict) or set(creating) != {'state', 'nonce'}
                    or creating['state'] != 'creating' or not nonce(creating['nonce'])):
                raise ValueError()
        if len(values) == 3:
            ready = values[2]
            names = {layout.MANAGED, layout.REGISTRY, layout.REGISTRY_LOCK,
                     layout.REGISTRY_EXPECTED, layout.MANAGED_EXPECTED}
            if (not isinstance(ready, dict) or set(ready) != {'state', 'nonce', 'files'}
                    or ready['state'] != 'initialized' or ready['nonce'] != creating['nonce']
                    or not isinstance(ready['files'], dict) or set(ready['files']) != names
                    or any(not isinstance(value, list) or len(value) != 2
                           or any(type(part) is not int or part < 0 for part in value)
                           for value in ready['files'].values())):
                raise ValueError()
        return values[-1]['state']
    except CaptureError:
        raise
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
        raise CaptureError('attachments_incomplete') from None
    finally:
        os.lseek(fd, 0, os.SEEK_SET)


def classify(*, anchor, authority, lock, managed, expected, installed, state, complete):
    """The ruled eleven-row table; no namespace adoption or witness rewriting."""
    if anchor != authority or (anchor and not lock):
        raise CaptureError('attachments_incomplete')
    if not anchor:
        if installed:
            raise CaptureError('attachments_incomplete')
        return 'legacy' if managed or expected else 'absent'
    if state == 'never_created':
        if managed or expected:
            raise CaptureError('attachments_incomplete')
    elif state == 'initialized':
        if not complete:
            raise CaptureError('attachments_incomplete')
    elif state != 'creating':
        raise CaptureError('attachments_incomplete')
    return state


class Capture:
    """Pin fixed folders; open run folders and files one at a time."""
    def __init__(self, root, stack, pin, hold_lock):
        self.root, self.stack, self.pin, self.hold_lock = root, stack, pin, hold_lock
        self.directories, self.locks, self.databases = {}, {}, set()
        self.references, self.skipped, self._fixed = {}, [], {}
        self._absent, self._folders = [], []
        self.managed = self.new_chat = None
        self._locked, self._state = {}, None

    def _exists(self, parent, name):
        try:return parent.child_stat(name)
        except FileNotFoundError:
            self._absent.append((parent, name))
            return None

    def _folder(self, parent, name, relative):
        child = self.stack.enter_context(parent.folder(name, private=True, listing=True, writable=True))
        self.directories[relative] = child
        self._folders.append((parent, name, child))
        return child

    def _fixed_file(self, parent, name, relative, marker=False):
        info = self._exists(parent, name)
        if info is None:return None
        if (parent is self.managed or parent is self.new_chat) and not stat.S_ISREG(info.st_mode):
            raise CaptureError('managed_stray', paths=(relative,))
        try:
            borrowed = self._locked.get((parent.identity()[:2], name))
            if borrowed is None and name == layout.REGISTRY + '-journal':
                borrowed = io.open_source(parent, name, 'sqlite_companion')
                self.stack.callback(os.close, borrowed)
            fd = self.pin(parent, name, relative, borrowed=borrowed) if borrowed is not None else self.pin(parent, name, relative)
        except OSError:raise CaptureError('attachments_incomplete' if marker else 'changed') from None
        self._fixed[relative] = fd
        return fd

    def _lock(self, parent, name):
        info = self._exists(parent, name)
        if info is None:return None
        if (parent is self.managed or parent is self.new_chat) and not stat.S_ISREG(info.st_mode):
            relative = (layout.MANAGED if parent is self.managed else layout.NEW_CHAT) + '/' + name
            raise CaptureError('managed_stray', paths=(relative,))
        fd = self.hold_lock(parent, name, 'Motet')
        self._locked[(parent.identity()[:2], name)] = fd
        return fd

    @staticmethod
    def _probe(run):
        try:fd = run.open_existing_rw('run.lock')
        except FileNotFoundError:return
        try:
            if not private.try_lock(fd):raise CaptureError('running', running=('Motet',))
        finally:private.close_lock(fd)

    def _file(self, folder, name, relative, snapshot, initial, run_name=None):
        policy = 'sqlite_companion' if name.endswith('sqlite3-journal') else 'private'
        borrowed = self._locked.get((folder.identity()[:2], name))
        fd = io.open_source(folder, name, policy) if borrowed is None else borrowed
        try:
            facts = private.file_identity(fd)
            snapshot[relative] = ('file', facts, io.digest(fd))
            if private.file_identity(fd) != facts:raise CaptureError('changed')
            if initial and run_name is not None:
                self.references[relative] = io.FileRef(self.managed, (run_name, name), facts,
                    (self.managed.identity()[:2], folder.identity()[:2]), policy)
        finally:
            if borrowed is None:os.close(fd)

    @staticmethod
    def _names(folder):
        return tuple(name for name in sorted(folder.names())
                     if not (io._clutter(name) and stat.S_ISREG(folder.child_stat(name).st_mode)))

    def _scan(self, initial=False):
        snapshot, skipped = {}, []
        if self.managed is not None:
            names = self._names(self.managed)
            snapshot[layout.MANAGED] = ('directory', self.managed.identity()[:2], names)
            fixed = {layout.REGISTRY, layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED}
            companions = {layout.REGISTRY + suffix for suffix in ('-journal', '-wal', '-shm')}
            count = 1
            for name in names:
                relative = layout.MANAGED + '/' + name
                if name in companions:
                    if self._state == 'creating' and name == layout.REGISTRY + '-journal':
                        self._file(self.managed, name, relative, snapshot, initial)
                        count += 1
                        continue
                    raise CaptureError('journal', program='Motet')
                if name in fixed:
                    if not stat.S_ISREG(self.managed.child_stat(name).st_mode):
                        raise CaptureError('managed_stray', paths=(relative,))
                    self._file(self.managed, name, relative, snapshot, initial)
                    count += 1
                    continue
                if not layout.RUN_ID.fullmatch(name) or not stat.S_ISDIR(self.managed.child_stat(name).st_mode):
                    raise CaptureError('managed_stray', paths=(relative,))
                with self.managed.folder(name, private=True, listing=True, writable=True) as run:
                    leaves = self._names(run)
                    self._probe(run)
                    if 'control.sock' in leaves and 'control.json' in leaves:
                        # claude_managed_runner.serve binds control.sock on POSIX;
                        # its _record_endpoint writes CONTROL_FILE (control.json) on Windows.
                        foreign = 'control.sock' if _WINDOWS_CONTROL else 'control.json'
                        raise CaptureError('managed_stray', paths=(relative + '/' + foreign,))
                    snapshot[relative] = ('directory', run.identity()[:2], leaves)
                    if initial:self.directories[relative] = io.DirectoryRef(self.managed, name, run.identity())
                    for leaf in leaves:
                        path = relative + '/' + leaf
                        info = run.child_stat(leaf)
                        if leaf == 'control.sock' and stat.S_ISSOCK(info.st_mode):
                            snapshot[path] = ('socket', info.st_dev, info.st_ino, info.st_mode)
                            skipped.append(path)
                        elif leaf not in layout.RUN_FILES or not stat.S_ISREG(info.st_mode):
                            raise CaptureError('managed_stray', paths=(path,))
                        else:self._file(run, leaf, path, snapshot, initial, name)
                    count += 1 + len(leaves)
                if count > layout.MAX_MANAGED_INVENTORY:
                    raise CaptureError('managed_limit')
            if count > layout.MAX_MANAGED_INVENTORY:
                raise CaptureError('managed_limit')
        if self.new_chat is not None:
            names = self._names(self.new_chat)
            snapshot[layout.NEW_CHAT] = ('directory', self.new_chat.identity()[:2], names)
            allowed = {layout.NEW_CHAT_DATABASE, layout.NEW_CHAT_LOCK}
            companions = {layout.NEW_CHAT_DATABASE + suffix for suffix in ('-journal', '-wal', '-shm')}
            for name in names:
                path = layout.NEW_CHAT + '/' + name
                if name in companions:
                    journal = self._fixed.get(layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE)
                    if journal is not None and os.fstat(journal).st_size:
                        raise CaptureError('journal', program='Motet')
                    raise CaptureError('managed_stray', paths=(path,))
                if name not in allowed or not stat.S_ISREG(self.new_chat.child_stat(name).st_mode):
                    raise CaptureError('managed_stray', paths=(path,))
                self._file(self.new_chat, name, path, snapshot, initial)
        if initial:self.skipped = sorted(skipped)
        return snapshot

    def acquire(self):
        lock = self._lock(self.root, layout.MANAGED_LOCK)
        if lock is not None:self.locks[layout.MANAGED_LOCK] = lock
        if self._exists(self.root, layout.MANAGED) is not None:
            self.managed = self._folder(self.root, layout.MANAGED, layout.MANAGED)
            self._lock(self.managed, layout.REGISTRY_LOCK)
        if self._exists(self.root, layout.NEW_CHAT) is not None:
            self.new_chat = self._folder(self.root, layout.NEW_CHAT, layout.NEW_CHAT)
            self._lock(self.new_chat, layout.NEW_CHAT_LOCK)
        for name in (layout.ANCHOR, layout.AUTHORITY, layout.MANAGED_EXPECTED, layout.READINESS):
            self._fixed_file(self.root, name, name, name in (layout.ANCHOR, layout.AUTHORITY))
        self._state = authority_state(self._fixed[layout.AUTHORITY]) if layout.AUTHORITY in self._fixed else None
        if self.managed is not None:
            for name in (layout.REGISTRY, layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED):
                self._fixed_file(self.managed, name, layout.MANAGED + '/' + name)
            if self._state == 'creating':
                self._fixed_file(self.managed, layout.REGISTRY + '-journal', layout.MANAGED + '/' + layout.REGISTRY + '-journal')
        if self.new_chat is not None:
            for name in (layout.NEW_CHAT_DATABASE, layout.NEW_CHAT_LOCK):
                self._fixed_file(self.new_chat, name, layout.NEW_CHAT + '/' + name)
        self.snapshot = self._scan(initial=True)
        return self

    def classify(self, installed):
        state = authority_state(self._fixed[layout.AUTHORITY]) if layout.AUTHORITY in self._fixed else None
        names = {layout.MANAGED + '/' + name for name in
                 (layout.REGISTRY, layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED)}
        complete = self.managed is not None and names <= self._fixed.keys() and layout.MANAGED_EXPECTED in self._fixed
        self.mode = classify(anchor=layout.ANCHOR in self._fixed, authority=layout.AUTHORITY in self._fixed,
            lock=layout.MANAGED_LOCK in self.locks, managed=self.managed is not None,
            expected=layout.MANAGED_EXPECTED in self._fixed, installed=installed, state=state, complete=complete)
        if self.mode == 'initialized':self.databases.add(layout.MANAGED + '/' + layout.REGISTRY)
        journal = layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE
        if journal in self._fixed and os.fstat(self._fixed[journal]).st_size:
            self.databases.add(journal)
        return self.mode

    def verify(self):
        for parent, name in self._absent:
            try:parent.child_stat(name)
            except FileNotFoundError:continue
            raise CaptureError('changed')
        for parent, name, folder in self._folders:
            if not os.path.samestat(parent.child_stat(name), folder.stat()):raise CaptureError('changed')
        try:
            current = self._scan()
        except CaptureError as error:
            if error.kind == 'running':
                raise
            raise CaptureError('changed') from None
        if current != self.snapshot:
            raise CaptureError('changed')
