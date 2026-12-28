"""Proof-only records on the proof store's existing connection and authority."""


class ProofOperations:
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def rows(self):
        return self.db.execute('SELECT id,data FROM requests')

    def payload(self, request_id):
        return self.db.execute('SELECT data FROM requests WHERE id=?', (request_id,))

    def payload_exists(self, request_id):
        return self.db.execute('SELECT 1 FROM requests WHERE id=?', (request_id,))

    def driver_rollback(self):
        return self.db.rollback()
