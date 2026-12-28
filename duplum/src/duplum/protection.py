"""Typed host protection and passive access to captured SQLite payload cells.

Physical type codes describe the returned cell, never its ownership or whether
it is safe to expose. Only the host supplies protection policy. These helpers
open no file, take no lock and own no transaction.
"""


class HostProtectionOperation:
    """A host-owned operation over the caller's already selected snapshot."""
    def classified_rows(self, db):
        raise NotImplementedError('The host supplies the protection operation.')


class PayloadRecords:
    """Read one captured body cell, or an ordered-by-caller bulk cursor."""
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def cell(self, ident):
        return self.db.execute("SELECT CASE typeof(data) WHEN 'null' THEN 0 WHEN 'text' THEN 1 "
                               "WHEN 'blob' THEN 2 WHEN 'integer' THEN 3 WHEN 'real' THEN 4 END,"
                               "CAST(data AS BLOB) FROM main.requests WHERE requests.id=?", (ident,)).fetchone()

    def cells(self):
        return self.db.execute("SELECT id,CASE typeof(data) WHEN 'null' THEN 0 WHEN 'text' THEN 1 "
                               "WHEN 'blob' THEN 2 WHEN 'integer' THEN 3 WHEN 'real' THEN 4 END,"
                               "CAST(data AS BLOB) FROM main.requests")

    def encoding(self):
        return self.db.execute('PRAGMA encoding').fetchone()[0]
