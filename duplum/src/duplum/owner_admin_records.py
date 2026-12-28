"""Owner administration statements on the caller's exact shared connection.

Locks, preparation, callbacks and transaction ownership remain with owner_api.
Only fixed current admission sources can choose an identifier-bearing query.
"""


class OwnerAdminOperations:
    __slots__ = ('db',)
    _TRANSPORT_COUNT_SQL = {
        'shared_bridge_requests': 'SELECT COUNT(*) FROM shared_bridge_requests WHERE transport_id=?',
        'peer_requests': 'SELECT COUNT(*) FROM peer_requests WHERE transport_id=?',
    }
    _HELD_ANCHOR_SQL = {
        ('peer_execution', 'request_id', 'request_id'): 'SELECT request_id,request_id,created FROM peer_execution WHERE rowid=?',
        ('peer_requests', 'transport_id', 'transport_id'): 'SELECT transport_id,transport_id,created FROM peer_requests WHERE rowid=?',
        ('shared_bridge_requests', 'client_id', 'transport_id'): 'SELECT client_id,transport_id,created FROM shared_bridge_requests WHERE rowid=?',
    }
    _WAITING_SQL = {
        False: "SELECT request_id,created FROM peer_execution WHERE execution IN ('submitted','uncertain') AND agent GLOB 'x:*' ORDER BY created,request_id",
        True: "SELECT request_id,created FROM peer_execution WHERE execution IN ('submitted','uncertain') AND agent GLOB 'x:*' AND (created>? OR created=? AND request_id>?) ORDER BY created,request_id",
    }

    def __init__(self, db):
        self.db = db

    def shared_admission(self, request_id):
        return self.db.execute('SELECT transport_id,target,created,launched,target_snapshot\n                        FROM shared_bridge_requests WHERE client_id=?', (request_id,))

    def transport_count(self, table, transport_id):
        if type(table) is not str:
            raise ValueError('Unsupported owner administration source.')
        try:
            query = self._TRANSPORT_COUNT_SQL[table]
        except KeyError:
            raise ValueError('Unsupported owner administration source.') from None
        return self.db.execute(query, (transport_id,))

    def held_anchor(self, table, key, transport, rowid):
        if any(type(part) is not str for part in (table, key, transport)):
            raise ValueError('Unsupported owner administration source.')
        try:
            query = self._HELD_ANCHOR_SQL[(table, key, transport)]
        except KeyError:
            raise ValueError('Unsupported owner administration source.') from None
        return self.db.execute(query, (rowid,))

    def held_candidates(self, max_time, after):
        return self.db.execute('''WITH native AS (
        SELECT 2 AS version, r.rowid AS row_number, r.client_id AS identifier, r.transport_id AS transport,
               r.target AS agent, r.created, r.launched, r.target_snapshot AS shared_snapshot, NULL AS legacy_label
        FROM shared_bridge_requests AS r
        WHERE NOT EXISTS (SELECT 1 FROM peer_inbox_requests AS i WHERE i.request_id=r.client_id)
        UNION ALL
        SELECT 1, r.rowid, r.transport_id, r.transport_id,
               CASE p.runtime WHEN 'codex' THEN 'x:'||p.session WHEN 'claude' THEN 'c:'||p.session END,
               r.created, r.launched, NULL, p.label
        FROM peer_requests AS r LEFT JOIN peer_principals AS p ON p.id=r.target
        UNION ALL
        SELECT 0, e.rowid, e.request_id, e.request_id, e.agent, e.created, NULL, NULL, NULL
        FROM peer_execution AS e
        WHERE e.execution NOT IN ('completed','dropped','retired')
          AND NOT EXISTS (SELECT 1 FROM shared_bridge_requests AS r WHERE r.transport_id=e.request_id)
          AND NOT EXISTS (SELECT 1 FROM peer_requests AS r WHERE r.transport_id=e.request_id)
          AND NOT EXISTS (SELECT 1 FROM peer_inbox_requests AS i WHERE i.request_id=e.request_id)
        ), candidates AS (
        SELECT a.*, CASE WHEN typeof(a.created) IN ('integer','real') AND a.created > 0 AND a.created <= ?
                        THEN a.created ELSE 0 END AS sort_time
        FROM native AS a LEFT JOIN peer_execution AS e ON e.request_id=a.transport
        WHERE (a.version=0 OR a.launched IS NOT NULL OR e.execution IN ('uncertain','submitted','running'))
          AND NOT CASE WHEN e.execution IN ('completed','dropped','retired') AND e.agent=a.agent
                           AND e.created=a.created AND json_valid(e.evidence)
                       THEN json_type(e.evidence)='object' ELSE 0 END
        ) SELECT version,row_number,identifier,transport,agent,created,launched,shared_snapshot,legacy_label
          FROM candidates WHERE (sort_time,version,row_number) < (?,?,?)
          ORDER BY sort_time DESC,version DESC,row_number DESC''', (max_time, *after))

    def target_snapshot(self, transport_id):
        return self.db.execute('SELECT target_snapshot FROM shared_bridge_requests WHERE transport_id=?', (transport_id,))

    def legacy_label(self, transport_id):
        return self.db.execute('SELECT p.label FROM peer_requests AS r LEFT JOIN peer_principals AS p\n                                       ON p.id=r.target WHERE r.transport_id=?', (transport_id,))

    def waiting_candidates(self, anchored, params):
        return self.db.execute(self._WAITING_SQL[bool(anchored)], params)

    def release_candidates(self):
        return self.db.execute("SELECT request_id,execution,evidence FROM peer_execution WHERE execution IN ('submitted','running','uncertain') ORDER BY created")

    def update_release_evidence(self, evidence, transport_id):
        return self.db.execute('UPDATE peer_execution SET evidence=? WHERE request_id=?', (evidence, transport_id))
