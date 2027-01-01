"""Content-free outcomes for the offline records move."""
from dataclasses import dataclass
from datetime import datetime, timezone
import os

from duplum import private_storage, storage


_ROWS = {
    'moved': 'E17',
    'finished_pending': 'E32b',
    'waits': 'E12',
    'commit_unknown': 'E32',
    'finish_later': 'E32',
    'unrecognised': 'E35',
    'layout_unplaced': 'E38',
    'superjournal': 'E38',
    'origin': 'E15',
    'partner_missing': 'E14',
    'storage_unsupported': 'E37',
    'fresh': None,
    'already_moved': None,
    'host_prepared': 'E38',
    'backup': None,
    'unavailable': None,
}
_INFO_ROWS = frozenset({'E17', 'E32', 'E32b', 'E38', 'E43'})
_SETTINGS_ROWS = {
    'E14': 'B8', 'E15': 'B8', 'E32': 'B10', 'E38': 'B12', 'I4': 'I4',
    **dict.fromkeys(('E33', 'E34', 'E35', 'E36', 'E37'), 'B11'),
}
_BACKUP_ROWS_BEFORE_E45 = frozenset({'I8', 'I17', 'I17b', 'I30', 'I36', 'I37'})


class BackupRefused(Exception):
    """The backup participant refused with its own approved wording row."""

    def __init__(self, row):
        super().__init__()
        self.row = row


@dataclass(frozen=True)
class MoveResult:
    outcome: str
    row: str = None
    backup: str = None
    moved_at: datetime = None
    follow_up_row: str = None

    @property
    def settings_row(self):
        if self.row in _BACKUP_ROWS_BEFORE_E45:
            return 'B17'
        return _SETTINGS_ROWS.get(self.row)



def split_origin(fd, reader=storage.CURRENT_READER):
    """Read only the split marker from an already held H descriptor."""
    try:
        marker = storage.read_host_header(fd, reader)
    except (OSError, ValueError, TypeError):
        return None
    return marker['origin'] if marker and marker['state'] == 'split' else None


def _backup_details(row, host_state_dir, host_origin):
    if row not in _INFO_ROWS or type(host_origin) is not int or host_origin <= 0:
        return None, None
    try:
        directory = storage._canonical(host_state_dir)
        backup = storage._status_move_backup(directory, host_origin)
        if backup is not None:
            stamp = datetime.strptime(backup[:16], '%Y%m%dT%H%M%SZ')
            return backup, stamp.replace(tzinfo=timezone.utc)
    except (OSError, ValueError, TypeError, OverflowError):
        pass
    return None, None


def result_for(outcome, host_state_dir, *, reader=storage.CURRENT_READER, host_origin=None):
    """Wrap a known outcome, using move information only for the permitted rows.

    The caller may pass the split origin from its existing descriptor. Otherwise
    metadata-bearing rows read the raw marker without opening a database.
    """
    if isinstance(outcome, BackupRefused):
        row = outcome.row
        if type(row) is str:
            if row in _BACKUP_ROWS_BEFORE_E45:
                return MoveResult('backup', row, follow_up_row='E45')
            if row == 'I4':
                return MoveResult('backup', row)
        return MoveResult('backup')
    if outcome not in _ROWS:
        raise ValueError('Unknown records move outcome.')
    row = _ROWS[outcome]
    if outcome == 'host_prepared':
        return MoveResult(outcome, row)
    if row in _INFO_ROWS and host_origin is None:
        try:
            directory = storage._canonical(host_state_dir)
            with private_storage.open_folder(directory, private=True) as folder:
                fd = folder.open(storage.HOST_DATABASE, private=True, single_link=True)
                try:
                    host_origin = split_origin(fd, reader)
                finally:
                    os.close(fd)
        except (OSError, ValueError, TypeError):
            pass
    backup, moved_at = _backup_details(row, host_state_dir, host_origin)
    return MoveResult(outcome, row, backup, moved_at)
