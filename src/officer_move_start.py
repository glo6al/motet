"""Dormant startup adapter for the checked records move."""
from contextlib import nullcontext
from dataclasses import dataclass
import logging
import os
import re
import shlex
import sqlite3
import subprocess
import threading
from time import time
import traceback
from types import SimpleNamespace
from typing import Optional

from attachments_owner_guards import OwnerAttachmentGuard, OwnerGuardError, drop_shared_request_namespace_guards
from duplum import move_coordinator, move_storage, private_storage, storage
from duplum.host_form import check_split_host as _check_split_host
from duplum.move_result import MoveResult, result_for
from officer_move_preflight import move_payload_rows, read_host_facts
from officer_owner_mirror import prepare_move_mirror


_LOG = logging.getLogger(__name__)
_BACKUP_NAME = re.compile(r'[0-9]{8}T[0-9]{6}Z-(?:manual|pre-move)-[0-9a-f]{8}', re.ASCII)
_SPLIT = frozenset({'moved', 'finished_pending', 'already_moved'})
_ONE_FILE = frozenset({'waits', 'unrecognised', 'storage_unsupported', 'backup'})
_PAGE_ROWS = {
    'finish_later': 'A15', 'commit_unknown': 'A15',
    'layout_unplaced': 'A16', 'superjournal': 'A16', 'host_prepared': 'A16',
    'origin': 'A9', 'partner_missing': 'A9',
}


@dataclass(frozen=True)
class StartAction:
    kind: str
    page_reason: Optional[str] = None


def _check_host_guards(db):
    guard = OwnerAttachmentGuard.probe_split(db)
    if guard is not None:
        guard.require_unshadowed()
    return True


def check_split_host(db, reader):
    reason = _check_split_host(db, reader)
    if reason is not None:
        return reason
    try:
        _check_host_guards(db)
    except (OwnerGuardError, sqlite3.Error):
        return 'schema_triggers'
    return None


def _log_error(error):
    site = traceback.extract_tb(error.__traceback__)[-1].name
    _LOG.warning('Records move operation refused: %s in %s', type(error).__name__, site)


def _read_host(state_dir, reader):
    with private_storage.open_folder(state_dir, private=True) as folder:
        fd = folder.open(storage.HOST_DATABASE, private=True, single_link=True)
        try:
            header = os.read(fd, 100)
            if header and (len(header) < 100 or not header.startswith(b'SQLite format 3\0')):
                raise storage.StorageError('host_header', storage.HOST_START_REFUSED)
            return storage.read_host_header(fd, reader)
        finally:
            os.close(fd)


def _recover_after_error(state_dir, host_lock_fd, reader):
    try:
        marker = _read_host(state_dir, reader)
    except (OSError, ValueError, TypeError) as error:
        _log_error(error)
        return MoveResult('storage_refused')
    if marker is None:
        return MoveResult('waits', 'E12')
    if marker['state'] != 'split':
        return MoveResult('host_prepared', 'E38')
    try:
        action = move_storage.recover_move_records(state_dir, host_lock_fd=host_lock_fd, reader=reader).action
    except storage.StorageError as error:
        outcomes = {'reader': 'already_moved', 'locked': 'already_moved', 'origin': 'origin',
                    'partner_missing': 'partner_missing', 'superjournal': 'superjournal',
                    'storage_unsupported': 'storage_unsupported', 'host_prepared': 'host_prepared'}
        outcome = outcomes.get(error.kind, 'layout_unplaced')
    except Exception as error:
        _log_error(error)
        return MoveResult('storage_refused')
    else:
        outcome = {'step3_pending': 'finish_later', 'already_moved': 'already_moved',
                   'prepare': 'waits', 'reuse': 'waits', 'stale': 'waits'}.get(action, 'layout_unplaced')
    return result_for(outcome, state_dir, reader=reader)


class MoveStart:
    def __init__(self, state_dir, *, reader, backups, choose_backup):
        self._state_dir = state_dir
        self._reader = reader
        self._backups = backups
        self._choose_backup = choose_backup

    def run(self, host_lock_fd):
        """Run before Motet starts producers, using its already held H lock."""
        try:
            directory = storage._canonical(self._state_dir)
            if threading.active_count() != 1:
                return MoveResult('storage_refused')
            with private_storage.open_folder(directory, private=True) as folder:
                storage._host_lock_proof(folder, directory, host_lock_fd)
        except (OSError, ValueError, TypeError) as error:
            _log_error(error)
            return MoveResult('storage_refused')
        try:
            inputs = SimpleNamespace(payload_sql=move_payload_rows, host_reader=read_host_facts,
                                     now=time(), stopped_producers=nullcontext(),
                                     drop_host_guards=drop_shared_request_namespace_guards,
                                     prepare_host_mirror=prepare_move_mirror,
                                     check_host_guards=_check_host_guards)
            result = move_coordinator.move_records(directory, host_lock_fd=host_lock_fd, backups=self._backups,
                                                   inputs=inputs, reader=self._reader)
        except Exception as error:
            _log_error(error)
            return _recover_after_error(directory, host_lock_fd, self._reader)
        if result.outcome == 'backup' and result.row is None:
            _LOG.warning('Records move backup refusal has no mapped row.')
        return result

    def _folder(self, name):
        return os.path.join(self._backups.folder.path, name)

    def _restore_lines(self, name, heading, prompt):
        folder = self._folder(name)
        command = ['duplum', 'storage', 'restore', folder]
        return [heading, folder, prompt,
                subprocess.list2cmdline(command) if os.name == 'nt' else shlex.join(command)]

    def _choice(self):
        try:
            marker = _read_host(self._state_dir, self._reader)
            if marker is None or marker['state'] != 'split':
                return None
            choice = self._choose_backup(marker['origin'])
            if choice is not None:
                name, kind = choice
                if kind in _E14_FOLDERS and _BACKUP_NAME.fullmatch(name):
                    return name, kind
        except (OSError, ValueError, TypeError) as error:
            _log_error(error)
        return None

    def _moved_lines(self, backup):
        try:
            if backup and _BACKUP_NAME.fullmatch(backup) and self._backups.verify(backup):
                return [_WORDS['E17'], _E17_FOLDER, self._folder(backup)]
        except (OSError, ValueError, TypeError) as error:
            _log_error(error)
        return [_WORDS['E17b']]

    def lines(self, result):
        if result.outcome == 'backup':
            if result.row is None:
                return [_WORDS['E12']]
            if result.row == 'I4':
                return [_WORDS['I4']]
            return self._backups.refusal_lines(result.row, self._state_dir) + [_WORDS['E45']]
        if result.outcome == 'already_moved':
            return []
        if result.outcome == 'moved':
            return self._moved_lines(result.backup)
        if result.row in ('E14', 'E15'):
            choice = self._choice()
            if choice:
                name, kind = choice
                return [_WORDS[result.row], *self._restore_lines(name, _E14_FOLDERS[kind], _TO_RESTORE)]
            return [_WORDS[result.row], _TO_SEE, _BACKUP_LIST]
        if result.row == 'E32b':
            return [_WORDS['E32b'], *self._moved_lines(result.backup)]
        if result.row == 'E32' and result.backup:
            return [_WORDS['E32'], _E32_FOLDER, self._folder(result.backup)]
        if result.row == 'E38':
            if result.backup:
                return [_WORDS['E38'], *self._restore_lines(result.backup, _E38_FOLDER, _TO_PUT_BACK)]
            return [_WORDS['E38'], _E38_LIST, _BACKUP_LIST]
        if result.row == 'E43':
            if result.backup:
                return [_WORDS['E43'], _E43_BEFORE, *self._restore_lines(result.backup, _E43_FOLDER, _TO_RESTORE)]
            return [_WORDS['E43'], _E43_MISSING, _TO_SEE, _BACKUP_LIST]
        if result.outcome in _ONE_FILE | _PAGE_ROWS.keys() and result.row in _WORDS:
            return [_WORDS[result.row]]
        return [storage.HOST_START_REFUSED]


def page_reason(result):
    row = _PAGE_ROWS.get(result.outcome)
    if result.outcome == 'storage_refused':
        return storage.HOST_START_REFUSED
    return _WORDS[row] if row else None


def start_action(result, host_unmarked):
    if result.outcome in _SPLIT and host_unmarked is False:
        return StartAction('split')
    if result.outcome in _ONE_FILE and host_unmarked is True:
        return StartAction('one_file')
    return StartAction('off', page_reason(result) or storage.HOST_START_REFUSED)


# Owner-approved terminal and page wording, by WORDING.md row ID.
_WORDS = {
    'A9': "Agent messaging is off: Duplum's records are incomplete.",
    'A15': "Agent messaging is off: the move of Duplum's records must be checked. Restart Motet.",
    'A16': "Agent messaging is off: an earlier move of Duplum's records could not be checked.",
    'E12': "Duplum's records have not moved yet. They move at a later start, when no message is in progress.",
    'E14': "One of Duplum's two record files is missing. Agent messaging stays off. Restore both from the backup.",
    'E15': "Duplum's two record files do not belong together. Agent messaging stays off. Restore both from the backup.",
    'E17': 'Duplum keeps its own records.',
    'E17b': 'Duplum keeps its own records.',
    'E32': "The move of Duplum's records did not finish cleanly. They are checked when Motet next starts, and agent messaging is off until then.",
    'E32b': "The earlier move of Duplum's records was checked.",
    'E35': "Duplum's records hold something this version does not recognise, so they have not moved and this version will not move them. Agent messaging works as before.",
    'E37': "This computer's Python cannot make the checks the move needs, so Duplum's records have not moved. Agent messaging works as before.",
    'E38': "An earlier move of Duplum's records could not be checked, so agent messaging is off. Nothing was changed.",
    'E43': "Can't put the records back: part of Duplum's records can't be read or checked. Nothing was changed, and trying again later will not help.",
    'E45': "Duplum's records have not moved, and agent messaging works as before. They move at a later start once a backup can be made.",
    'I4': "There isn't room for a backup, so Duplum's records have not moved. Agent messaging works as before.",
}

_E14_FOLDERS = {
    'pre-move': 'The backup made before the move is in:',
    'newer': 'Your newest good backup of these records is in:',
}
_E17_FOLDER = 'The backup from before the move is in:'
_E32_FOLDER = 'The backup made before the move is kept in:'
_E38_FOLDER = 'Your records from before the move are in the backup made before it:'
_E38_LIST = 'Your records from before the move are in the backup made before it. To see your backups:'
_E43_FOLDER = 'That backup is in:'
_E43_BEFORE = ("To have the records with Motet's again, restore the backup made before they moved. "
               'Anything since the move is not in it.')
_E43_MISSING = ("To have the records with Motet's again, restore the newest backup you have from before they moved. "
                'Anything since that backup is not in it.')
_TO_SEE = 'To see your backups:'
_TO_RESTORE = 'To restore it:'
_TO_PUT_BACK = 'To put them back:'
_BACKUP_LIST = 'duplum storage backup --list'
