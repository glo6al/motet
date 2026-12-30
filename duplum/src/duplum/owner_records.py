"""Dormant owner records on the caller's exact existing connection.

Schema and membership names select only finite original statements. Admission,
retention, identity validation and transaction ownership remain in their callers.
"""


class OwnerOperations:
    __slots__ = ('db',)

    _SCHEMA_SQL = (
        'CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY,data TEXT NOT NULL)',
        "CREATE TABLE IF NOT EXISTS owner_admissions (id TEXT PRIMARY KEY NOT NULL,hash TEXT NOT NULL,outcome TEXT NOT NULL CHECK(outcome IN ('accepted','refused')),at REAL NOT NULL,rev INTEGER NOT NULL)",
        'CREATE TABLE IF NOT EXISTS owner_refusals (id TEXT NOT NULL,hash TEXT NOT NULL,kind TEXT NOT NULL,status INTEGER NOT NULL,message TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(id,hash))',
        'CREATE TABLE IF NOT EXISTS owner_record_identity (id TEXT PRIMARY KEY NOT NULL,identity TEXT NOT NULL)',
        "CREATE TABLE IF NOT EXISTS owner_changes (seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL,hash TEXT NOT NULL,rev INTEGER NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('update','delete')))",
    )
    _SCHEMA_STATEMENTS = {sql: sql for sql in _SCHEMA_SQL}

    _COLUMN_QUERIES = {
        ('peer_requests', 'transport_id'): 'SELECT 1 FROM peer_requests WHERE transport_id=? LIMIT 1',
        ('shared_bridge_requests', 'transport_id'): 'SELECT 1 FROM shared_bridge_requests WHERE transport_id=? LIMIT 1',
        ('peer_execution', 'request_id'): 'SELECT 1 FROM peer_execution WHERE request_id=? LIMIT 1',
        ('peer_execution_events', 'request_id'): 'SELECT 1 FROM peer_execution_events WHERE request_id=? LIMIT 1',
        ('peer_reply_admissions', 'request_id'): 'SELECT 1 FROM peer_reply_admissions WHERE request_id=? LIMIT 1',
        ('foreign_ids', 'id'): 'SELECT 1 FROM foreign_ids WHERE id=? LIMIT 1',
    }

    def __init__(self, db):
        self.db = db

    def schema_statement(self, statement):
        return self.db.execute(self._SCHEMA_STATEMENTS[statement])

    def begin_initialization(self):
        return self.db.execute('BEGIN IMMEDIATE')

    def begin_transaction(self, write):
        return self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')

    def commit_transaction(self):
        return self.db.commit()

    def rollback_transaction(self):
        return self.db.rollback()

    def transaction_active(self):
        return self.db.in_transaction

    def binding(self, ident):
        return self.db.execute('SELECT hash,outcome,at,rev FROM owner_admissions WHERE id=?', (ident,))

    def request_exists(self, ident):
        return self.db.execute('SELECT 1 FROM requests WHERE id=?', (ident,))

    def refusal(self, ident, digest):
        return self.db.execute('SELECT kind,status,message,at FROM owner_refusals WHERE id=? AND hash=?', (ident, digest))

    def tables(self):
        return self.db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")

    def foreign_exists(self, ident):
        return self.db.execute('SELECT 1 FROM foreign_ids WHERE id=?', (ident,))

    def column_exists(self, table, column, ident):
        return self.db.execute(self._COLUMN_QUERIES[(table, column)], (ident,))

    def outstanding(self, ident):
        return self.db.execute("SELECT 1 FROM peer_execution WHERE request_id=? AND execution NOT IN ('completed','dropped','retired')", (ident,))

    def insert_refused_admission(self, ident, digest, outcome, now):
        return self.db.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,0)', (ident, digest, outcome, now))

    def insert_refusal(self, ident, digest, kind, status, message, now):
        return self.db.execute('INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)', (ident, digest, kind, status, message, now))

    def rows(self):
        return self.db.execute('SELECT id,data FROM requests')

    def delete_request(self, ident):
        return self.db.execute('DELETE FROM requests WHERE id=?', (ident,))

    def delete_identity(self, ident):
        return self.db.execute('DELETE FROM owner_record_identity WHERE id=?', (ident,))

    def insert_accepted_admission(self, ident, digest, outcome, now):
        return self.db.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,1)', (ident, digest, outcome, now))

    def insert_request(self, ident, payload):
        return self.db.execute('INSERT INTO requests VALUES (?,?)', (ident, payload))

    def insert_identity(self, ident, identity):
        return self.db.execute('INSERT INTO owner_record_identity VALUES (?,?)', (ident, identity))

    def insert_first_change(self, ident, digest):
        return self.db.execute("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,1,'update')", (ident, digest))

    def payload_blob(self, ident):
        return self.db.execute('SELECT CAST(data AS BLOB) FROM requests WHERE id=?', (ident,))

    def identity_blob(self, ident):
        return self.db.execute('SELECT CAST(identity AS BLOB) FROM owner_record_identity WHERE id=?', (ident,))

    def update_request(self, payload, ident):
        return self.db.execute('UPDATE requests SET data=? WHERE id=?', (payload, ident))

    def update_revision(self, rev, ident):
        return self.db.execute('UPDATE owner_admissions SET rev=? WHERE id=?', (rev, ident))

    def insert_update_change(self, ident, digest, rev):
        return self.db.execute("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'update')", (ident, digest, rev))

    def identity_exists(self, ident):
        return self.db.execute('SELECT 1 FROM owner_record_identity WHERE id=?', (ident,))

    def insert_delete_change(self, ident, digest, rev):
        return self.db.execute("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'delete')", (ident, digest, rev))

    def change_head(self):
        return self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'")

    def first_change(self):
        return self.db.execute('SELECT MIN(seq) FROM owner_changes')

    def change_page(self, cursor, limit):
        return self.db.execute('SELECT seq,id,hash FROM owner_changes WHERE seq>? ORDER BY seq LIMIT ?', (cursor, limit))

    def trim_changes(self, through_seq):
        return self.db.execute('DELETE FROM owner_changes WHERE seq<=?', (through_seq,))

    def request_ids(self):
        return self.db.execute('SELECT id FROM requests')

    def request_text(self, ident):
        return self.db.execute('SELECT data FROM requests WHERE id=?', (ident,))

    def historical_binding(self, ident):
        return self.db.execute('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,))

    def delete_historical_binding(self, ident):
        return self.db.execute('DELETE FROM owner_historical_bindings WHERE id=?', (ident,))

    def encoding(self):
        return self.db.execute('PRAGMA encoding')
