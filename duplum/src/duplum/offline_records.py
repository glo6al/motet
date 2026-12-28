"""Offline bridge statements and boundaries on each caller's existing connection.

Snapshot copying remains confined to the two original offline authorities. Native
file checks, locks, connection opening/closing and recovery policy stay callers'.
"""


class OfflineOperations:
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def query_only(self):
        return self.db.execute('PRAGMA query_only=ON')

    def preflight_snapshot(self, target):
        return self.db.backup(target)

    def recovery_snapshot(self, target):
        return self.db.backup(target)

    def execution_counts(self):
        return self.db.execute('SELECT execution,COUNT(*) FROM peer_execution GROUP BY execution')

    def unresolved_agent_count(self):
        return self.db.execute("SELECT COUNT(DISTINCT agent) FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired')")

    def principal_ids(self):
        return self.db.execute('SELECT id FROM peer_principals ORDER BY created')

    def credential_present(self, ident):
        return self.db.execute('SELECT 1 FROM shared_bridge_credentials WHERE id=?', (ident,))

    def revoke_credential(self, ident):
        return self.db.execute('UPDATE shared_bridge_credentials SET active=0 WHERE id=?', (ident,))

    def credential_list(self):
        return self.db.execute('SELECT id,active,created FROM shared_bridge_credentials ORDER BY created')

    def recovery_ledger(self, client_id):
        return self.db.execute('SELECT client_id,target,target_snapshot,payload_hash,transport_id,created,launched FROM shared_bridge_requests WHERE client_id=?', (client_id,))

    def retained_payload(self, transport_id):
        return self.db.execute('SELECT 1 FROM requests WHERE id=?', (transport_id,))

    def recovery_enrollment(self, enrollment_id):
        return self.db.execute('SELECT agent,project,token_hash,grant_id FROM claude_mod_enrollments WHERE id=?', (enrollment_id,))

    def settle_execution(self, tid, target, created, execution, capture, evidence):
        return self.db.execute('INSERT OR REPLACE INTO peer_execution VALUES (?,?,?,?,?,?)',
                               (tid, target, created, execution, capture, evidence))

    def recovery_inventory(self, limit):
        return self.db.execute('''SELECT s.client_id FROM shared_bridge_requests s
            LEFT JOIN requests r ON r.id=s.transport_id WHERE r.id IS NULL AND s.launched IS NOT NULL ORDER BY s.client_id LIMIT ?''', (limit,))

    def begin_apply(self):
        return self.db.execute('BEGIN IMMEDIATE')

    def commit_apply(self):
        return self.db.commit()

    def transaction_active(self):
        return self.db.in_transaction

    def rollback_cleanup(self):
        return self.db.rollback()
