"""Owner-selected code folder, resolved through New chat's frozen identities.

The saved selection is only an id and revision. It never grants a caller the
ability to supply a new pathname, and imports do not read owner state.
"""
import re
from pathlib import Path
import threading
import time

from new_chat_types import NewChatError

_ID = re.compile(r'[0-9a-f]{64}\Z')
_KEY = 'code_folder'
_ERRORS = {
    'not_worktree': 'This folder is not a Git work tree.',
    'no_origin': 'No origin is set for this folder.',
    'no_dev': 'No dev branch at its origin.',
    'no_server': 'No src/server.py in this folder.',
    'privacy_list': 'The code folder privacy list could not be checked.',
}
_ORIGIN_UNREACHABLE = {'code': 'origin_unreachable', 'message': "Couldn't reach its origin."}


class SettingsError(ValueError):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _selection(data):
    if type(data) is not dict:
        raise SettingsError('invalid_request', 'Choose a code folder from the folder list.', 400)
    if set(data) == {'folderId'} and data['folderId'] is None:
        return None
    if (set(data) != {'folderId', 'folderRevision'} or
            any(type(data[key]) is not str or not _ID.fullmatch(data[key])
                for key in ('folderId', 'folderRevision'))):
        raise SettingsError('invalid_request', 'Choose a code folder from the folder list.', 400)
    return dict(data)


class Config:
    def __init__(self, store, new_chat, git_backend, *, clock=time.monotonic,
                 recheck_after=60.0, retry_after=15.0):
        self.store, self.new_chat, self.git = store, new_chat, git_backend
        self.clock, self.recheck_after, self.retry_after = clock, recheck_after, retry_after
        self._cache_lock = threading.RLock()
        self._cache = {}
        self._checking = {}

    def _available(self):
        chat = self.new_chat
        return (chat is not None and getattr(chat, 'enabled', True)
                and not getattr(chat, 'demo', False) and not getattr(chat, 'closing', False))

    def _saved(self):
        data = self.store.setting(_KEY)
        if data is None:
            return None
        try:
            return _selection(data)
        except SettingsError:
            raise SettingsError('folder_changed', 'The code folder is no longer available. Choose it again.') from None

    def _resolve(self, selection):
        if not self._available():
            raise SettingsError('folders_unavailable', 'Project folders are unavailable.', 503)
        try:
            # These are the same verified identities prepare() uses. The native
            # source and saved registrations are read by New chat, never by a
            # pathname supplied in this request.
            guard = getattr(self.new_chat, '_guard', None)
            if guard is not None:
                guard()
            return self.new_chat.inventory.get(selection['folderId'], selection['folderRevision'],
                                                self.new_chat._registered_folders())
        except Exception:
            raise SettingsError('folder_changed', 'The code folder is no longer available. Choose it again.') from None

    @staticmethod
    def _public(folder):
        return {'folderId': folder.id, 'folderRevision': folder.revision,
                'label': folder.label, 'displayPath': folder.path}

    def _check(self, folder):
        try:
            self.git.validate_folder(folder.path)
        except Exception as exc:
            if getattr(exc, 'code', None) != 'no_dev':
                raise
            # validate_folder combines a missing dev with an unreadable origin.
            # Ask its read-only probe for the definite result before revoking
            # a previous success. Still check local inputs while offline.
            binding = self.git.bind(folder.path)
            unreachable = False
            try:
                dev = self.git._ls_dev(binding)
            except Exception:
                unreachable = True
            if not unreachable and dev is None:
                raise SettingsError('no_dev', _ERRORS['no_dev']) from None
            if not (Path(folder.path) / 'src' / 'server.py').is_file():
                raise SettingsError('no_server', _ERRORS['no_server']) from None
            try:
                self.git.names(folder.path)
            except Exception:
                raise SettingsError('privacy_list', _ERRORS['privacy_list']) from None
            return dict(_ORIGIN_UNREACHABLE) if unreachable else None
        try:
            self.git.names(folder.path)
        except Exception:
            raise SettingsError('privacy_list', _ERRORS['privacy_list']) from None
        return None

    def _validation(self, folder, *, force=False):
        key = (folder.id, folder.revision)
        # Never hold this lock while acquiring the store or New chat locks: the
        # store's code-folder gate calls folder() from inside its transaction.
        with self._cache_lock:
            cached = self._cache.get(key)
            if not force and (key in self._checking or
                              cached is not None and self.clock() < cached[1]):
                return cached[0] if cached is not None else None
            ticket = object()
            self._checking[key] = ticket
        error = None
        try:
            error = self._check(folder)
        except Exception as exc:
            code = getattr(exc, 'code', None)
            if code not in _ERRORS:
                code = 'folder_check_failed'
            error = {'code': code, 'message': _ERRORS.get(code, 'The code folder could not be checked.')}
        with self._cache_lock:
            # A newer explicit check or None selection supersedes this one.
            if self._checking.get(key) is not ticket:
                cached = self._cache.get(key)
                return cached[0] if cached is not None else None
            self._checking.pop(key)
            cached = self._cache.get(key)
            valid = cached[2] if cached is not None else False
            if error is None:
                valid = True
            elif error['code'] in _ERRORS:
                valid = False
            self._cache[key] = (error, self.clock() +
                                (self.retry_after if error is not None else self.recheck_after), valid)
        return error

    def choose(self, data):
        selection = _selection(data)
        if selection is None:
            self.store.save_setting(_KEY, None)
            with self._cache_lock:
                self._cache.clear()
                self._checking.clear()
            return self.status()
        folder = self._resolve(selection)
        # A bad Git check remains visible on the chosen row. It does not enable
        # reports or Fix it. The background/status check retries it later;
        # reselecting the folder also explicitly checks it again.
        self._validation(folder, force=True)
        self.store.save_setting(_KEY, selection)
        return self.status()

    def folder(self):
        try:
            selection = self._saved()
            if selection is None:
                return None
            folder = self._resolve(selection)
            key = (folder.id, folder.revision)
            # This gate runs inside report-store transactions and ordinary
            # answer capture. Only status()/choose() may do Git/network checks;
            # A last success remains usable during a check or an unreachable
            # origin. Only a definite failure revokes it; cold starts stay off.
            with self._cache_lock:
                cached = self._cache.get(key)
                if cached is None or not cached[2]:
                    return None
            return folder.path
        except Exception:
            # Reporting is optional; an unreadable setting never prevents an answer.
            return None

    def private_names(self, folder):
        if folder != self.folder() or not folder:
            raise SettingsError('folder_changed', 'The code folder is no longer available. Choose it again.')
        return self.git.names(folder)

    def label(self):
        """Read only the verified saved label; no repository or network checks."""
        try:
            selection = self._saved()
            return self._resolve(selection).label if selection is not None else 'none chosen'
        except Exception:
            return 'none chosen'

    def status(self):
        selection, error = None, None
        try:
            saved = self._saved()
            if saved is not None:
                folder = self._resolve(saved)
                selection = self._public(folder)
                error = self._validation(folder)
        except SettingsError as exc:
            error = {'code': exc.code, 'message': exc.message}
        except Exception:
            error = {'code': 'folder_check_failed', 'message': 'The code folder could not be checked.'}
        folders = []
        if self._available():
            try:
                rows = self.new_chat.context()['folders']
                # The page receives only New chat's existing public choices.
                folders = [{key: row[key] for key in ('id', 'revision', 'label', 'displayPath')}
                           for row in rows]
            except Exception:
                if error is None:
                    error = {'code': 'folders_unavailable', 'message': 'Project folders are unavailable.'}
        return {'selection': selection, 'folders': folders, 'error': error}
