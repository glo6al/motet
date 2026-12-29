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
