"""Read-only move inspection on the caller's existing mixed host/delivery snapshot.

The host supplies its typed protection operation. No ownership policy, writer,
producer exclusion or classification is introduced by these raw operations.
"""
from duplum.protection import HostProtectionOperation


_COLUMN_ID_QUERIES = {
    ('peer_requests', 'transport_id'): 'SELECT transport_id FROM peer_requests',
    ('shared_bridge_requests', 'transport_id'): 'SELECT transport_id FROM shared_bridge_requests',
    ('peer_execution', 'request_id'): 'SELECT request_id FROM peer_execution',
    ('peer_execution_events', 'request_id'): 'SELECT request_id FROM peer_execution_events',
    ('peer_reply_admissions', 'request_id'): 'SELECT request_id FROM peer_reply_admissions',
}


class MoveInspectionOperations:
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def tables(self):
        return self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")

    def classified_payloads(self, protection):
        if not isinstance(protection, HostProtectionOperation):
            raise TypeError('A typed host protection operation is required.')
        return protection.classified_rows(self.db)

    def column_ids(self, table, column):
        if type(table) is not str or type(column) is not str:
            raise ValueError('Unsupported move inspection column.')
        try:
            query = _COLUMN_ID_QUERIES[(table, column)]
        except KeyError:
            raise ValueError('Unsupported move inspection column.') from None
        return self.db.execute(query)

    def owner_admission_ids(self):
        return self.db.execute('SELECT id FROM owner_admissions')

    def require_foreign_ids(self):
        return self.db.execute('SELECT id,class FROM foreign_ids LIMIT 0')

    def execution_ids(self):
        return self.db.execute('SELECT request_id FROM peer_execution')

    def inbox_open_count(self):
        return self.db.execute("SELECT COUNT(*) FROM peer_inbox_requests WHERE state IN ('queued','claimed')")

    def native_claim_results(self):
        return self.db.execute('SELECT id,result FROM antigravity_message_claims')

    def notice_payloads(self):
        return self.db.execute('SELECT state,data FROM peer_reply_deliveries')

    def begin_snapshot(self):
        return self.db.execute('BEGIN')

    def rollback_snapshot(self):
        return self.db.rollback()


class MoveHostOperations:
    """Named statements for the coordinator's locked, attached host database."""
    __slots__ = ('db',)

    MIRROR_SCHEMA = {
        'owner_copies': 'CREATE TABLE owner_copies (id TEXT PRIMARY KEY, hash TEXT NOT NULL, '
            'created REAL NOT NULL, expiry REAL NOT NULL, rev INTEGER NOT NULL, data TEXT NOT NULL, '
            'annotations TEXT NOT NULL, local_unknown INTEGER NOT NULL CHECK(local_unknown IN (0,1)))',
        'owner_mirror_cursor': 'CREATE TABLE owner_mirror_cursor (singleton INTEGER PRIMARY KEY '
            'CHECK(singleton=1), cursor INTEGER NOT NULL)',
    }

    def __init__(self, db):
        self.db = db

    def mirror_schema(self):
        return self.db.execute("SELECT name,sql FROM main.sqlite_schema WHERE type='table' "
                               "AND name IN ('owner_copies','owner_mirror_cursor')")

    def copies(self):
        return self.db.execute('SELECT id,hash,created,expiry,rev,data,annotations,local_unknown '
                               'FROM main.owner_copies')

    def mirror_cursor(self):
        return self.db.execute('SELECT singleton,cursor FROM main.owner_mirror_cursor')

    def frontier(self):
        return self.db.execute("SELECT seq FROM main.sqlite_sequence WHERE name='owner_changes'")

    def foreign_ids(self):
        return self.db.execute('SELECT id,class FROM main.foreign_ids')

    def admission(self, ident):
        return self.db.execute('SELECT id,hash,outcome,at,rev FROM main.owner_admissions WHERE id=?', (ident,))

    def identity(self, ident):
        return self.db.execute('SELECT identity FROM main.owner_record_identity WHERE id=?', (ident,))
