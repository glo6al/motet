"""Dormant lifetime exclusion without opening or repairing records."""
from contextlib import ExitStack, contextmanager
import os

from duplum import backup_layout as layout, private_storage as private
from duplum.restore_state import RestoreError
from duplum.storage import HOST_LOCK, LOCK_FILE


_ACTIVE_SCOPES=set()


class Held:
    def __init__(self, root):
        self.root, self._active = root, False
        self._identity = root.identity()[:2]
        self._folders, self._locks = [], []
        self._partner = False

    def verify(self):
        if not self._active or self not in _ACTIVE_SCOPES:
            raise RestoreError('held')
        try:
            if os.path.realpath(self.root.path) != self.root.path:
                raise RestoreError('changed')
            with private.open_folder(self.root.path, private=True) as current:
                if current.identity()[:2] != self._identity or self.root.identity()[:2] != self._identity:
                    raise RestoreError('changed')
            for name, folder in self._folders:
                with self.root.folder(name, private=True) as current:
                    if current.identity()[:2] != folder.identity()[:2]:
                        raise RestoreError('changed')
            if not self._partner:
                try: self.root.child_stat('duplum')
                except FileNotFoundError: pass
                else: raise RestoreError('changed')
            for parent, name, fd, identity in self._locks:
                checked = parent.open(name, private=True, single_link=True)
                try:
                    if private.file_identity(fd) != identity or private.file_identity(checked) != identity:
                        raise RestoreError('changed')
                finally: os.close(checked)
        except RestoreError: raise
        except OSError:
            raise RestoreError('changed') from None


@contextmanager
def hold_restore_locks(state_dir):
    """Hold existing host, optional partner, then attachment locks; create nothing."""
    with ExitStack() as stack:
        try:
            path = os.fspath(state_dir)
            if not isinstance(path, str) or not os.path.isabs(path) or os.path.abspath(path) != path or os.path.realpath(path) != path:
                raise RestoreError('private')
            root = stack.enter_context(private.open_folder(path, private=True, listing=True, writable=True, alone=True))
            held, running = Held(root), []
            def lock(parent, name, program):
                checked = parent.open(name, private=True, single_link=True)
                try:
                    identity = private.file_identity(checked)
                    fd = private.open_private_rw(os.path.join(parent.path, name))
                finally: os.close(checked)
                stack.callback(private.close_lock, fd)
                if private.file_identity(fd) != identity:
                    raise RestoreError('changed')
                if not private.try_lock(fd) and program not in running:
                    running.append(program)
                held._locks.append((parent, name, fd, identity))
            lock(root, HOST_LOCK, 'Motet')
            try: partner = stack.enter_context(root.folder('duplum', private=True))
            except FileNotFoundError: partner = None
            if partner is not None:
                held._partner = True
                held._folders.append(('duplum', partner))
                lock(partner, LOCK_FILE, 'Duplum')
            attachments = stack.enter_context(root.folder(layout.ATTACHMENT_DIRECTORY, private=True))
            held._folders.append((layout.ATTACHMENT_DIRECTORY, attachments))
            lock(attachments, layout.WRITER_LOCK, 'Motet')
            if running:
                raise RestoreError('running', running=tuple(running))
        except RestoreError: raise
        except FileNotFoundError: raise RestoreError('missing') from None
        except (OSError, TypeError, ValueError): raise RestoreError('private') from None
        held._active = True
        _ACTIVE_SCOPES.add(held)
        try:
            held.verify()
            yield held
            held.verify()
        finally:
            held._active = False
            _ACTIVE_SCOPES.discard(held)


def _require_held(held):
    if type(held) is not Held or held not in _ACTIVE_SCOPES:
        raise RestoreError('held')
    held.verify()


def validate_placed(held):
    from duplum import storage
    _require_held(held)
    with storage._check_pair_under_restore(held) as cohort:
        return cohort['report']
