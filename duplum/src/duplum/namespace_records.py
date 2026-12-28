"""Permanent-ID statements on the caller's existing connection.

The schema planner remains the authority for its precomputed trigger changes.
Statement methods do not recompute or generalize that policy.
Conflict lookups accept only the reservation namespace's fixed column pairs.
Boundary methods express only the caller's original begin, commit and rollback;
there is no independent transaction owner.
The conflict query deliberately spans host and delivery memberships until split.
"""


_CONFLICT_QUERIES = {
    ('requests', 'id'): 'SELECT 1 FROM main.requests WHERE id=?',
    ('peer_requests', 'transport_id'): 'SELECT 1 FROM main.peer_requests WHERE transport_id=?',
    ('shared_bridge_requests', 'transport_id'): 'SELECT 1 FROM main.shared_bridge_requests WHERE transport_id=?',
    ('peer_execution', 'request_id'): 'SELECT 1 FROM main.peer_execution WHERE request_id=?',
    ('peer_execution_events', 'request_id'): 'SELECT 1 FROM main.peer_execution_events WHERE request_id=?',
    ('peer_reply_admissions', 'request_id'): 'SELECT 1 FROM main.peer_reply_admissions WHERE request_id=?',
    ('owner_admissions', 'id'): 'SELECT 1 FROM main.owner_admissions WHERE id=?',
}


class NamespaceOperations:
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def tables(self):
        return self.db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")

    def schema_object(self, name):
        return self.db.execute("SELECT type,sql FROM main.sqlite_master WHERE name=?", (name,))

    def schema_triggers(self, prefix):
        return self.db.execute("SELECT name,sql FROM main.sqlite_master WHERE type='trigger' "
                               'AND substr(name,1,?)=?', (len(prefix), prefix))

    def foreign_triggers(self, table):
        return self.db.execute("SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
                               (table,))

    def create_foreign_table(self):
        from duplum import namespace
        return self.db.execute(namespace.FOREIGN_SQL)

    def install_trigger_change(self, statement):
        """Apply only the original schema planner's already-ordered trigger change."""
        return self.db.execute(statement)

    def existing_class(self, ident):
        return self.db.execute('SELECT class FROM main.foreign_ids WHERE id=?', (ident,))

    def conflict(self, ident, columns):
        if type(columns) not in (tuple, list) or not columns:
            raise ValueError('Unsupported namespace conflict columns.')
        queries = []
        for pair in columns:
            if type(pair) is not tuple or any(type(name) is not str for name in pair):
                raise ValueError('Unsupported namespace conflict columns.')
            try:
                queries.append(_CONFLICT_QUERIES[pair])
            except KeyError:
                raise ValueError('Unsupported namespace conflict columns.') from None
        conflict = ' UNION ALL '.join(queries)
        return self.db.execute(conflict + ' LIMIT 1', (ident,) * len(columns))

    def insert_foreign(self, ident, category):
        return self.db.execute('INSERT INTO main.foreign_ids VALUES (?,?)', (ident, category))

    def transaction_active(self):
        return self.db.in_transaction

    def begin_reservation(self):
        return self.db.execute('BEGIN IMMEDIATE')

    def commit_reservation(self):
        return self.db.commit()

    def rollback_reservation(self):
        return self.db.rollback()
