"""Read-only move inspection on the caller's existing mixed host/delivery snapshot.

The host supplies its existing safeguard expression. No ownership policy, writer,
producer exclusion or classification is introduced by these raw operations.
"""


class MoveInspectionOperations:
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def tables(self):
        return self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")

    def classified_payloads(self, payload_sql):
        query = ('SELECT id,CASE WHEN (' + payload_sql + ')=0 THEN data END,(' + payload_sql + ') FROM requests')
        return self.db.execute(query)

    def column_ids(self, table, column):
        return self.db.execute('SELECT ' + column + ' FROM ' + table)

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
