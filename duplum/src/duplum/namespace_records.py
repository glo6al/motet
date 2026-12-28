"""Permanent-ID statements on the caller's existing connection.

The schema planner remains the authority for its precomputed trigger changes.
Statement methods do not validate, recompute or generalize that policy.
Boundary methods express only the caller's original begin, commit and rollback;
there is no independent transaction owner.
The conflict query deliberately spans host and delivery memberships until split.
"""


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
        conflict = ' UNION ALL '.join(f'SELECT 1 FROM main.{table} WHERE {column}=?'
                                      for table, column in columns)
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
