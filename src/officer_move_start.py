"""Dormant startup adapter for the checked records move."""
from contextlib import nullcontext
from dataclasses import dataclass
import logging
import os
import re
import sqlite3
import threading
from time import time
import traceback
from types import SimpleNamespace
from typing import Optional

from attachments_owner_guards import OwnerAttachmentGuard, OwnerGuardError, drop_shared_request_namespace_guards
from duplum import move_coordinator, move_storage, private_storage, storage
from duplum.host_form import check_split_host as _check_split_host
from duplum.move_result import MoveResult, result_for
from duplum.move_wording import move_lines, page_reason
from officer_move_preflight import move_payload_rows, read_host_facts
from officer_owner_mirror import prepare_move_mirror


_LOG = logging.getLogger(__name__)
_BACKUP_NAME = re.compile(r'[0-9]{8}T[0-9]{6}Z-(?:manual|pre-move)-[0-9a-f]{8}', re.ASCII)
_SPLIT = frozenset({'moved', 'finished_pending', 'already_moved'})
_ONE_FILE = frozenset({'waits', 'unrecognised', 'storage_unsupported', 'backup'})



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
    with private_storage.open_folder(state_dir, private=True, listing=True) as folder:
        if any(name.casefold().startswith(storage.HOST_DATABASE.casefold() + '-') for name in folder.names()):
            raise storage.StorageError('companions', storage.HOST_START_REFUSED)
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
        return MoveResult('unavailable')
    if marker is None:
        return MoveResult('waits', 'E12')
    if marker['state'] != 'split':
        return MoveResult('host_prepared', 'E38')
    try:
        action = move_storage.recover_move_records(state_dir, host_lock_fd=host_lock_fd, reader=reader).action
    except storage.StorageError as error:
        outcomes = {'reader': 'already_moved', 'locked': 'already_moved', 'origin': 'origin',
                    'partner_missing': 'partner_missing'}
        outcome = outcomes.get(error.kind, 'layout_unplaced')
    except Exception as error:
        _log_error(error)
        return MoveResult('unavailable')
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
                return MoveResult('unavailable')
            with private_storage.open_folder(directory, private=True) as folder:
                storage._host_lock_proof(folder, directory, host_lock_fd)
        except (OSError, ValueError, TypeError) as error:
            _log_error(error)
            return MoveResult('unavailable')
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

    def _choice(self):
        try:
            marker = _read_host(self._state_dir, self._reader)
            if marker is None or marker['state'] != 'split':
                return None
            choice = self._choose_backup(marker['origin'])
            if choice is not None:
                name, kind = choice
                if kind in ('pre-move', 'newer') and _BACKUP_NAME.fullmatch(name):
                    return name, kind
        except (OSError, ValueError, TypeError) as error:
            _log_error(error)
        return None

    def lines(self, result):
        choice = self._choice() if result.row in ('E14', 'E15') else None
        verified = False
        if result.row in ('E17', 'E32b') and result.backup and _BACKUP_NAME.fullmatch(result.backup):
            try:
                verified = self._backups.verify(result.backup)
            except (OSError, ValueError, TypeError) as error:
                _log_error(error)
        refusal = ()
        if result.outcome == 'backup' and result.row not in (None, 'I4'):
            refusal = self._backups.refusal_lines(result.row, self._state_dir)
        return move_lines(result, backup_root=getattr(self._backups.folder, 'path', None),
                          verified=verified, choice=choice, refusal=refusal, windows=os.name == 'nt')


def start_action(result, host_unmarked):
    if result.outcome in _SPLIT and host_unmarked is False:
        return StartAction('split')
    if result.outcome in _ONE_FILE and host_unmarked is True:
        return StartAction('one_file')
    return StartAction('off', page_reason(result) or storage.HOST_START_REFUSED)
