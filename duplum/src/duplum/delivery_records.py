"""Named delivery reads and terminal writes on the caller's existing connection and lock.

No opener, schema, commit or implicit snapshot lives here. Operations
borrow the caller's current serialization. Compatibility functions that only
receive a connection use a private borrowed view; they do not invent a lock.
Namespace keeps its existing lock region around its one indexed read.
"""


class DeliveryRecords:
    __slots__ = ('db', 'lock')

    def __init__(self, db, lock):
        self.db, self.lock = db, lock

    @classmethod
    def _borrowed(cls, db):
        """Preserve raw-connection helpers' caller-owned lock/transaction policy."""
        return cls(db, None)

    def admission_metadata(self, request_id=None):
        result = {}
        suffix, params = (' WHERE transport_id=?', (request_id,)) if request_id is not None else ('', ())
        for tid, target, created, launched in self.db.execute('SELECT transport_id,target,created,launched FROM shared_bridge_requests' + suffix, params):
            result[tid] = (target, created, launched, 2)
        for tid, runtime, native, created, launched in self.db.execute('''SELECT r.transport_id,p.runtime,p.session,r.created,r.launched
            FROM peer_requests r LEFT JOIN peer_principals p ON p.id=r.target''' + (' WHERE r.transport_id=?' if request_id is not None else ''), params):
            result.setdefault(tid, ((('c:' if runtime == 'claude' else 'x:') + native) if native else '', created, launched, 1))
        return result

    def other_admission(self, request_id, version):
        other = 'peer_requests' if version == 2 else 'shared_bridge_requests'
        return self.db.execute(f'SELECT 1 FROM {other} WHERE transport_id=?', (request_id,)).fetchone()

    def transport_metadata(self, *, transport_ids=None, since=None, agent_id=None, launched_since=None):
        """Union metadata without decoding payloads or scanning old tombstones.

    Callers use retained transport IDs, a recency cutoff or one native target.
    Malformed transport JSON cannot erase origin. Store callers hold its lock.
    """
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if transport_ids is not None:
            transport_ids = tuple(transport_ids)
            if not transport_ids:
                return {}
        result = {}
        for table, version in (('peer_requests', 1), ('shared_bridge_requests', 2)):
            if table not in tables:
                continue
            clauses, params = [], []
            if transport_ids is not None:
                clauses.append('r.transport_id IN (' + ','.join('?' for _ in transport_ids) + ')')
                params.extend(transport_ids)
            if since is not None:
                clauses.append('r.created > ?'); params.append(since)
            if launched_since is not None:
                clauses.append("(r.launched >= ? OR typeof(r.launched) NOT IN ('real','integer','null'))")
                params.append(launched_since)
            target_expr = "(CASE WHEN p.runtime='claude' THEN 'c:' ELSE 'x:' END)||p.session" if version == 1 else 'r.target'
            if agent_id is not None:
                if version == 1:
                    clauses.extend(('p.session=?', 'p.runtime=?'))
                    params.extend((agent_id[2:], 'claude' if agent_id.startswith('c:') else 'codex'))
                else:
                    clauses.append('r.target=?'); params.append(agent_id)
            query = 'SELECT r.transport_id,' + target_expr + ',r.created,r.launched FROM ' + table + ' r'
            if version == 1:
                query += ' LEFT JOIN peer_principals p ON p.id=r.target'
            if clauses:
                query += ' WHERE ' + ' AND '.join(clauses)
            for tid, target, created, launched in self.db.execute(query, params):
                result[tid] = dict(version=version, agent_id=target,
                                   native_id=target[2:] if isinstance(target, str) else None,
                                   created=created, launched_at=launched)
        return result

    def require_admission_reads(self):
        for table in ('peer_requests', 'shared_bridge_requests'):
            self.db.execute('SELECT transport_id FROM ' + table + ' LIMIT 0')

    def foreign_class(self, ident):
        row = self.db.execute('SELECT class FROM main.foreign_ids WHERE id=?', (ident,)).fetchone()
        return row[0] if row is not None else None

    def delivery_membership(self, ids):
        """Return delivery facts without deciding an ownership conflict.

        Host bodies, safeguards and provenance are not queried. An unavailable
        query propagates. A host ask may legitimately share a delivery ID;
        each caller retains its ownership policy.
        """
        from duplum import namespace
        tables = namespace._tables(self.db)
        columns = namespace.BRIDGE_COLUMNS + tuple(pair for pair in namespace.FUTURE_COLUMNS
                                                   if pair[0] in tables)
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

    def replace_request(self, ident, payload):
        """Run the caller-authorized plain upsert; return its exact cursor."""
        return self.db.execute('INSERT OR REPLACE INTO requests VALUES (?,?)', (ident, payload))

    def replace_changed_request(self, ident, payload):
        """Keep the ordinary proof's conditional upsert and change count."""
        return self.db.execute('''INSERT OR REPLACE INTO requests SELECT ?,?
                    WHERE NOT EXISTS (SELECT 1 FROM requests WHERE id=? AND data=?)''', (ident, payload, ident, payload))

    def replace_progress_evidence(self, updated, transport_id, agent, created, execution, capture, previous):
        """Run the exact optimistic update; the caller checks its cursor."""
        return self.db.execute('''UPDATE peer_execution SET evidence=? WHERE request_id=? AND agent=?
                           AND created=? AND execution=? AND capture=? AND evidence=?''',
                               (updated, transport_id, agent, created, execution, capture, previous))
