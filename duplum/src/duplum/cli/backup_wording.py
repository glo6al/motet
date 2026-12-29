"""Approved backup sentences (WORDING, part I); data prints separately."""
I1 = 'A backup of your records was made. It includes the files you sent to agents. It is in:'
I2 = 'A backup of your records was made before the move. It includes the files you sent to agents, and it stays until you remove it. It is in:'
I3 = "There isn't room for the backup, so nothing was changed."
I4 = "There isn't room for a backup, so Duplum's records have not moved. Agent messaging works as before."
I5 = {
    ('Motet',): 'Stop Motet first, then run this again. Nothing was changed.',
    ('Duplum',): 'Stop Duplum first, then run this again. Nothing was changed.',
    ('Motet', 'Duplum'): 'Stop Motet and Duplum first, then run this again. Nothing was changed.',
}
I6 = 'A file reply is still waiting for Motet, so no backup was made. Open Motet, let it finish, close it, then run this again.'
I7 = {
    'Motet': 'Motet did not close cleanly last time, so no backup was made. Open Motet once, close it, then run this again.',
    'Duplum': 'Duplum did not close cleanly last time, so no backup was made. Start Duplum once, stop it, then run this again.',
}
I8 = 'The backup could not be checked against your records, so it was not kept. Nothing was changed.'
I9 = 'No backup was made.'
E14 = "One of Duplum's two record files is missing. Agent messaging stays off. Restore both from the backup."
E15 = "Duplum's two record files do not belong together. Agent messaging stays off. Restore both from the backup."
E31 = 'These records were made by a newer Duplum. This version will not open them.'
I10 = 'An unfinished backup from last time was cleared.'
I11 = 'Backup stopped. Nothing was kept, and nothing was changed.'
I12 = 'An older backup was removed: {name}. Duplum keeps your three newest.'
I13 = 'Backup removed: {name}.'
I14 = 'This is your only backup, so it was not removed.'
I15 = 'This is the backup from before the last move, so it was not removed.'
I16 = {
    'not_backup': 'That folder is not a backup made by Duplum, so it was not removed.',
    'private': 'That folder is not private to you, so no backup was made.',
    'local_disk': "That folder is not on this computer's own disk, so no backup was made.",
}

I16D = 'That folder is inside the records being backed up, so no backup was made.'
I16E = 'The folder above that one does not exist, so no backup was made.'
I16F = "That path goes through a link to another folder, so no backup was made. Give the folder's own path."
I16G = 'That folder is already a backup made by Duplum, so no backup was made.'
I16H = 'That folder is inside a backup made by Duplum, so no backup was made.'
I17 = 'There is a stray file among the files you sent to agents, so no backup was made. Move it out, then run this again:'
I17_MANY = 'There are stray files among the files you sent to agents, so no backup was made. Move them out, then run this again:'
I18 = 'Another backup command is still running, so nothing was changed. Run this again when it has finished.'
I19_ONE = 'You have one backup:'
I19_MANY = 'Your backups, newest first:'
I19_LOCATION_ONE = 'It is in:'
I19_LOCATION_MANY = 'They are in:'
I19_LINE = '{when}, {kind}{damaged}: {name}'
I19_MANUAL = 'made by you'
I19_PRE_MOVE = 'made before the move'
I19_DAMAGED = ', damaged'
I19B = 'There are no backups in:'
I30 = 'A backup was made, but Duplum could not confirm it was saved. Your records were not changed. Check with:'
I31 = 'Removing that backup did not finish. To see what is left:'
I32 = 'That backup is damaged, so Duplum left it alone. You can delete its folder yourself:'
I33 = 'Make a backup of your records and the files you sent to agents.'
I33_TO = 'Put the backup in this folder instead of the usual one.'
I33_LIST = 'Show your backups.'
I33_REMOVE = 'Remove one backup, by the name --list shows.'
I33_JSON = 'Print the result for a program to read.'
I33_STATE = 'The folder where your records are kept.'
I25 = 'A restore is not finished, so nothing was changed. Run that restore again to finish it, or undo it.'
SPACE_LINE = 'It needs about {needed}. {free} is free.'
SPACE_LOW = 'It needs about {needed}. Less than 1 MB is free.'
SPACE_FILLED = 'The disk filled up while it was being made. It needs about {needed}.'

I35 = 'This backup was made by an earlier Duplum and this version cannot restore it, so nothing was restored.'
I35_SUFFIX = 'cannot be restored by this version'
I36 = "Motet's record of the files you sent to agents is incomplete, so no backup was made. Nothing was changed."

I17B = "Something that does not belong is among Motet's records of the chats it runs, so no backup was made. Move it out, then run this again:"
I37 = "Motet's records of the chats it runs hold more than a backup can carry, so no backup was made. Nothing was changed."
