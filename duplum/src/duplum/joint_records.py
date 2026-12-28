"""Joint reads on the caller's existing shared connection and snapshot.

These combine host and delivery records separately from delivery-only metadata.
The host supplies its safeguard SQL. A future file split must keep one joint
snapshot here: sequential classification and body reads are not equivalent.
No lock, transaction, permit or ownership policy is created.
"""


class JointRecords:
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def reserved(self, request_id, host_check):
        """Read the host's existing joint authority through its live callback."""
        return host_check(request_id)

    def protected_payload(self, transport_id, state, *, clear=0):
        """Return the raw safeguard/body pair from the original single statement."""
        selection = self.db.execute(f'''WITH selected AS (
                SELECT candidate.id,{state} AS reservation FROM (SELECT ? AS id) AS candidate
            ) SELECT reservation, CASE WHEN reservation={clear} THEN
                (SELECT data FROM requests WHERE requests.id=selected.id) END FROM selected''', (transport_id,))
        return selection.fetchone()

    def namespace_membership(self, ids):
        """Preserve the mixed shared-file lookup and SQLite column affinities."""
        from duplum import namespace
        columns = namespace._columns(self.db)
        values, out = tuple(ids), {}
        flags = ','.join(f'EXISTS (SELECT 1 FROM main.{table} AS found '
                         f'WHERE found.{column}=wanted.key)' for table, column in columns)
        for start in range(0, len(values), namespace.LOOKUP_BATCH):
            batch = values[start:start + namespace.LOOKUP_BATCH]
            parameters = tuple(value for number, ident in enumerate(batch) for value in (number, ident))
            query = ('WITH wanted(position,key) AS (VALUES ' + ','.join('(?,?)' for _ in batch)
                     + ') SELECT position,(SELECT class FROM main.foreign_ids WHERE id=wanted.key),'
                     + flags + ' FROM wanted ORDER BY position')
            for row in self.db.execute(query, parameters):
                out[batch[row[0]]] = {'class': row[1], 'tables': frozenset(
                    table for (table, _), present in zip(columns, row[2:]) if present)}
        return out

    def lifecycle_protocol_payloads(self):
        """Keep the original downgrade preflight across host and delivery payloads."""
        return self.db.execute('SELECT data FROM requests')
