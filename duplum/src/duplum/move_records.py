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

    def inbox_open_counts(self):
        return self.db.execute(
            "SELECT COUNT(p.request_id), COUNT(*) - COUNT(p.request_id) FROM peer_inbox_requests r "
            "LEFT JOIN peer_inbox_payloads p ON p.request_id=r.request_id WHERE r.state IN ('queued','claimed')")

    def put_back_inbox_entries(self):
        return self.db.execute(
            "SELECT r.request_id,p.request_id IS NULL FROM peer_inbox_requests r "
            "LEFT JOIN peer_inbox_payloads p ON p.request_id=r.request_id WHERE r.state IN ('queued','claimed')")

    def admission_conflict_ids(self):
        return self.db.execute('SELECT transport_id FROM peer_requests '
                               'INTERSECT SELECT transport_id FROM shared_bridge_requests')

    def native_claim_results(self):
        return self.db.execute('SELECT id,result FROM antigravity_message_claims')

    def notice_payloads(self):
        return self.db.execute('SELECT state,data FROM peer_reply_deliveries')

    def put_back_notices(self):
        return self.db.execute('SELECT state,data,request_id,created,pruned FROM peer_reply_deliveries')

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
        'owner_mirror_reports': 'CREATE TABLE owner_mirror_reports (id TEXT NOT NULL, hash TEXT NOT NULL, '
            'rev INTEGER NOT NULL, reason TEXT NOT NULL, first_at REAL NOT NULL, expiry REAL NOT NULL, '
            'PRIMARY KEY(id,hash,rev,reason))',
    }
    MAX_DISPLAY_COPIES = 256

    def __init__(self, db):
        self.db = db

    def mirror_schema(self):
        return self.db.execute("SELECT name,sql FROM main.sqlite_master WHERE type='table' "
                               "AND name IN ('owner_copies','owner_mirror_cursor','owner_mirror_reports')")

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

    def request_ids(self):
        return self.db.execute('SELECT id FROM main.requests')

    def request_row(self, ident):
        return self.db.execute('SELECT rowid,id,data FROM main.requests WHERE id=?', (ident,)).fetchone()

    def original_admission_row(self, ident):
        return self.db.execute('SELECT rowid,id,hash,outcome,at,rev FROM main.owner_admissions WHERE id=?',
                               (ident,)).fetchone()

    def original_identity_row(self, ident):
        return self.db.execute('SELECT rowid,id,identity FROM main.owner_record_identity WHERE id=?',
                               (ident,)).fetchone()

    def delete_moved(self, ident):
        return self.db.execute('DELETE FROM main.requests WHERE id=?', (ident,))

    def write_copy(self, values):
        return self.db.execute('INSERT INTO main.owner_copies VALUES (?,?,?,?,?,?,?,?) '
                               'ON CONFLICT(id) DO UPDATE SET hash=excluded.hash,created=excluded.created,'
                               'expiry=excluded.expiry,rev=excluded.rev,data=excluded.data,'
                               'annotations=excluded.annotations,local_unknown=excluded.local_unknown', values)

    def write_cursor(self, frontier):
        return self.db.execute('INSERT INTO main.owner_mirror_cursor VALUES (1,?) '
                               'ON CONFLICT(singleton) DO UPDATE SET cursor=excluded.cursor', (frontier,))


class MoveBridgeOperations:
    """Offline statements using the coordinator's explicitly attached partner."""
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def transaction_active(self):
        return self.db.in_transaction

    def hold_writes(self):
        return self.db.execute('SAVEPOINT duplum_move_import')

    def undo_writes(self):
        return self.db.execute('ROLLBACK TO duplum_move_import')

    def keep_writes(self):
        return self.db.execute('RELEASE duplum_move_import')

    def requests(self):
        return self.db.execute('SELECT id,data FROM duplum.requests')

    def historical(self):
        return self.db.execute('SELECT id,record FROM duplum.owner_historical_bindings')

    def admissions(self):
        return self.db.execute('SELECT id,hash,outcome,at,rev FROM duplum.owner_admissions')

    def identities(self):
        return self.db.execute('SELECT id,identity FROM duplum.owner_record_identity')

    def foreign_ids(self):
        return self.db.execute('SELECT id,class FROM duplum.foreign_ids')

    def frontier(self):
        return self.db.execute("SELECT seq FROM duplum.sqlite_sequence WHERE name='owner_changes'")

    def copy_request(self, ident):
        return self.db.execute('INSERT INTO duplum.requests(rowid,id,data) '
                               'SELECT rowid,id,data FROM main.requests WHERE id=?', (ident,))

    def write_historical(self, ident, record):
        return self.db.execute('INSERT INTO duplum.owner_historical_bindings VALUES (?,?)', (ident, record))

    def write_imported_admission(self, ident):
        return self.db.execute('INSERT INTO duplum.owner_admissions(rowid,id,hash,outcome,at,rev) '
                               'SELECT rowid,id,hash,outcome,at,rev FROM main.owner_admissions WHERE id=?', (ident,))

    def write_imported_identity(self, ident):
        return self.db.execute('INSERT INTO duplum.owner_record_identity(rowid,id,identity) '
                               'SELECT rowid,id,identity FROM main.owner_record_identity WHERE id=?', (ident,))

    def reserve_host_id(self, ident):
        return self.db.execute("INSERT INTO duplum.foreign_ids VALUES (?,'host_kept')", (ident,))

    def clear_frontier(self):
        return self.db.execute("DELETE FROM duplum.sqlite_sequence WHERE name='owner_changes'")

    def write_frontier(self, value):
        return self.db.execute("INSERT INTO duplum.sqlite_sequence(name,seq) VALUES ('owner_changes',?)", (value,))


class MoveSingleBridgeOperations(MoveBridgeOperations):
    """Named statements on D's own connection."""
    __slots__ = ()

    def requests(self):
        return self.db.execute('SELECT rowid,id,data FROM main.requests')

    def historical(self):
        return self.db.execute('SELECT id,record FROM main.owner_historical_bindings')

    def admissions(self):
        return self.db.execute('SELECT id,hash,outcome,at,rev FROM main.owner_admissions')

    def identities(self):
        return self.db.execute('SELECT id,identity FROM main.owner_record_identity')

    def foreign_ids(self):
        return self.db.execute('SELECT id,class FROM main.foreign_ids')

    def frontier(self):
        return self.db.execute("SELECT seq FROM main.sqlite_sequence WHERE name='owner_changes'")

    def insert_request_row(self, row):
        return self.db.execute('INSERT INTO main.requests(rowid,id,data) VALUES (?,?,?)', row)

    def insert_admission_row(self, row):
        return self.db.execute('INSERT INTO main.owner_admissions(rowid,id,hash,outcome,at,rev) '
                               'VALUES (?,?,?,?,?,?)', row)

    def insert_identity_row(self, row):
        return self.db.execute('INSERT INTO main.owner_record_identity(rowid,id,identity) VALUES (?,?,?)', row)

    def write_historical(self, ident, record):
        return self.db.execute('INSERT INTO main.owner_historical_bindings VALUES (?,?)', (ident, record))

    def reserve_host_id(self, ident):
        return self.db.execute("INSERT INTO main.foreign_ids VALUES (?,'host_kept')", (ident,))

    def clear_frontier(self):
        return self.db.execute("DELETE FROM main.sqlite_sequence WHERE name='owner_changes'")

    def write_frontier(self, value):
        return self.db.execute("INSERT INTO main.sqlite_sequence(name,seq) VALUES ('owner_changes',?)", (value,))
