"""Approved quiet-check wording for the dormant put-back command."""
from dataclasses import dataclass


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


def quiet_refusal_lines(result, *, verified_backup=None):
    if result.quiet:
        return ()
    reasons = {reason for reason, _ in result.reasons}
    if reasons & {'could_not_read', 'could_not_establish'}:
        if verified_backup is not None:
            return (_UNREADABLE,
                    "To have the records with Motet's again, restore the backup made before they moved. "
                    "Anything since the move is not in it.",
                    'That backup is in:', verified_backup.folder,
                    'To restore it:', verified_backup.restore_command)
        # No move-date record exists at this step. The command can supply it
        # only after the independent record written by the move is available.
        return (_UNREADABLE,
                "To have the records with Motet's again, restore a backup made before they moved. "
                "The one made for the move is not on this computer, so use the newest you have from before it. "
                "Anything since that backup is not in it.",
                'To see your backups:', 'duplum storage backup --list')
    if reasons == {'delivery_retained'}:
        return (_RETAINED,)
    return (_UNFINISHED,)
