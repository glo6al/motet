"""Owner pin and attachment operations supplied to the delivery adapter."""
import _duplum_path

from attachments_owner_guards import OwnerGuardError
from attachments_owner_transport import LedgerError
from attachments_types import AttachmentError
from duplum.claude_receipts import ModError
from duplum.codex_delivery import MessagingError
from duplum.host import RequestStorageError
from duplum.storage_views import _crossing_scope


class OwnerPin:
    def __init__(self, store):
        self.store = store

    def prepare(self, row):
        try:
            _, transport = self.store.directory_owner_target(
                row['agent'], row['directory_revision'], retry_deferred=True)
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None
        return (transport.get('runtime') == 'claude' and transport.get('transport') == 'claude_mod'
                and transport.get('mod_enrollment') == row.get('mod_enrollment')
                and transport.get('mod_project') == row.get('mod_project'))

    def check(self, agent, revision):
        try:
            return self.store._check_directory_owner(agent, revision)
        except (OwnerGuardError, MessagingError) as error:
            raise RequestStorageError(str(error)) from None


class Attachments:
    def __init__(self, store):
        self.store, self._mount = store, None

    def mount(self):
        return self._mount

    def bind(self, value):
        self._mount = value

    def current(self, mount):
        return self._mount is mount

    def busy(self, agent):
        mount = self._mount
        if mount is None and self.store._attachment_guard is None:
            return False
        try:
            if mount is not None:
                return mount[0].busy(agent)
            from claude_attachment_adapter import protected_busy
            return protected_busy(self.store.db, agent)
        except (LedgerError, AttachmentError):
            return True

    def event(self, mount, data, *, recheck):
        adapter, activity = mount
        try:
            with activity():
                with _crossing_scope(self.store._storage_views), self.store.lock:
                    entry = recheck(native=False)
                    if not adapter.handles(data.get('request_id')):
                        return None
                return adapter.event(entry, data, recheck=recheck)
        except (LedgerError, AttachmentError) as error:
            raise ModError(getattr(error, 'status', 409),
                           'The Claude attachment receipt could not be verified.', error.code) from None

    def poll(self, mount, entry, *, recheck):
        try:
            adapter, activity = mount
            with activity():
                if self.current(mount):
                    return adapter.poll(entry, recheck=recheck)
        except (LedgerError, AttachmentError):
            pass
        return None
