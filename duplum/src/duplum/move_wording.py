"""Render the records-move outcome from already checked facts."""

import ntpath
import posixpath
import shlex
import subprocess

from duplum import storage


_PAGE_ROWS = {
    'finish_later': 'A15', 'commit_unknown': 'A15',
    'layout_unplaced': 'A16', 'superjournal': 'A16', 'host_prepared': 'A16',
    'origin': 'A9', 'partner_missing': 'A9',
}


def page_reason(result):
    if result.outcome == 'unavailable':
        return storage.HOST_START_REFUSED
    return _WORDS.get(_PAGE_ROWS.get(result.outcome))


def move_lines(result, *, backup_root, verified=False, choice=None, refusal=(), windows=False):
    """Use a checked backup basename and kind, without opening or verifying files."""
    join = ntpath.join if windows else posixpath.join
    backup = result.backup
    row = result.row

    def restore_lines(name, heading, prompt):
        folder = join(backup_root, name)
        command = ['duplum', 'storage', 'restore', folder]
        return [heading, folder, prompt,
                subprocess.list2cmdline(command) if windows else shlex.join(command)]

    if result.outcome in ('already_moved', 'unavailable'):
        return []
    if result.outcome == 'backup':
        if row is None:
            return [_WORDS['E12']]
        if row == 'I4':
            return [_WORDS['I4']]
        return [*refusal, _WORDS['E45']]
    if row in ('E17', 'E32b'):
        moved = ([_WORDS['E17'], _E17_FOLDER, join(backup_root, backup)]
                 if verified and backup else [_WORDS['E17b']])
        return [_WORDS[row], *moved] if row == 'E32b' else moved
    if row in ('E14', 'E15'):
        if choice is not None:
            name, kind = choice
            return [_WORDS[row], *restore_lines(name, _E14_FOLDERS[kind], _TO_RESTORE)]
        return [_WORDS[row], _TO_SEE, _BACKUP_LIST]
    if row == 'E32' and backup:
        return [_WORDS[row], _E32_FOLDER, join(backup_root, backup)]
    if row == 'E38':
        if backup:
            return [_WORDS[row], *restore_lines(backup, _E38_FOLDER, _TO_PUT_BACK)]
        return [_WORDS[row], _E38_LIST, _BACKUP_LIST]
    if row == 'E43':
        if backup:
            return [_WORDS[row], _E43_BEFORE, *restore_lines(backup, _E43_FOLDER, _TO_RESTORE)]
        return [_WORDS[row], _E43_MISSING, _TO_SEE, _BACKUP_LIST]
    return [_WORDS.get(row, storage.HOST_START_REFUSED)]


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
