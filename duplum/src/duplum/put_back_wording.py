"""Approved quiet-check wording for the dormant put-back command."""
from dataclasses import dataclass

from duplum.fold_back import FoldBackFrontierRefused


_TIME = frozenset(('delivery_retained', 'owner_copy_admitting'))
_OPEN = frozenset(('delivery_open', 'candidate_pending', 'lifecycle_open', 'receipt_owed',
                   'inbox_open', 'antigravity_open', 'owner_intent_pending', 'retry_reserved'))
_NEVER = frozenset(('could_not_read', 'could_not_establish', 'intent_unreadable', 'retry_stranded',
                    'inbox_orphaned', 'damaged', 'admission_conflict'))


_UNFINISHED = ("Can't put the records back yet: something is still unfinished. "
               "Open Motet, let it finish, then try again.")
_RETAINED = ("Can't put the records back yet: a recent message has no final result. "
             "It is kept for up to a day. After that, open Motet for a minute, close it, then try again.")
_UNREADABLE = ("Can't put the records back: part of Duplum's records can't be read or checked. "
               "Nothing was changed, and trying again later will not help.")


@dataclass(frozen=True)
class VerifiedBackup:
    folder: str
    restore_command: str


def quiet_wait_class(result):
    """Take the strictest wait across work that is still outstanding."""
    if isinstance(result, FoldBackFrontierRefused):
        return 'N'
    if result.quiet:
        return None
    reasons = {reason for reason, count in result.reasons if count}
    if 'check_failed' in reasons:
        return 'check_failed'
    known = _TIME | _OPEN | _NEVER | {'plugin_open'}
    if not reasons or reasons & _NEVER or reasons - known:
        return 'N'
    # A launched plugin delivery contributes either delivery_retained or
    # delivery_open for the same row. The latter already makes the wait O.
    if reasons & _OPEN or ('plugin_open' in reasons and 'delivery_retained' not in reasons):
        return 'O'
    return 'T'


def quiet_refusal_lines(result, *, verified_backup=None):
    wait = quiet_wait_class(result)
    if wait is None:
        return ()
    if wait == 'check_failed':
        return ("Can't put the records back yet: Duplum's records could not be checked just now. "
                "Nothing was changed. Run this again.",
                "If it keeps happening, running it again will not fix it. The way back is then to restore "
                "a backup made before the records moved. To see your backups:",
                'duplum storage backup --list')
    if wait == 'N':
        if verified_backup is not None:
            return (_UNREADABLE,
                    "To have the records with Motet's again, restore the backup made before they moved. "
                    "Anything since the move is not in it.",
                    'That backup is in:', verified_backup.folder,
                    'To restore it:', verified_backup.restore_command)
        # The move date is available only after an independent move record exists.
        return (_UNREADABLE,
                "To have the records with Motet's again, restore the newest backup you have from before they moved. "
                "Anything since that backup is not in it.",
                'To see your backups:', 'duplum storage backup --list')
    return (_RETAINED,) if wait == 'T' else (_UNFINISHED,)
