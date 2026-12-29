"""Explicit fixture layout for the dormant Claude attachment relay."""
import json


OFFERS = 'claude_attachment_offers'
ASKS = 'claude_attachment_asks'
HOLDS = 'claude_attachment_holds'
RECEIPTS = 'claude_attachment_receipts'
RETIRED = 'claude_attachment_retired_starts'

TABLES = {
    OFFERS: f'''CREATE TABLE {OFFERS} (
        request_id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, start TEXT NOT NULL,
        chat TEXT NOT NULL UNIQUE, expires_at REAL NOT NULL, retry_at REAL NOT NULL, facts TEXT NOT NULL)''',
    ASKS: f'''CREATE TABLE {ASKS} (
        call_id TEXT PRIMARY KEY NOT NULL, request_id TEXT NOT NULL, chat TEXT NOT NULL,
        cutoff REAL NOT NULL, facts TEXT NOT NULL, reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes=262144))''',
    HOLDS: f'''CREATE TABLE {HOLDS} (
        request_id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, chat TEXT NOT NULL,
        call_id TEXT NOT NULL UNIQUE, attempt_id TEXT NOT NULL, admission_digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('handed_out','released(ended)')), facts TEXT NOT NULL,
        handed_out_at REAL NOT NULL, released_at REAL, recorded_at REAL,
        host_recording TEXT NOT NULL CHECK(host_recording IN ('awaiting','recorded','refused')),
        recording_code TEXT, reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes IN (0,262144)))''',
    RECEIPTS: f'''CREATE TABLE {RECEIPTS} (
        request_id TEXT NOT NULL, receipt_key TEXT NOT NULL, chat TEXT NOT NULL, ordinal INTEGER NOT NULL,
        body BLOB, body_bytes INTEGER NOT NULL CHECK(body_bytes BETWEEN 0 AND 262144),
        verdict TEXT, PRIMARY KEY(request_id,receipt_key), UNIQUE(request_id,ordinal))''',
    RETIRED: f'''CREATE TABLE {RETIRED} (
        owner TEXT NOT NULL, start TEXT NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY(owner,start))''',
}
INDEXES = {
    'claude_attachment_one_busy': f'''CREATE UNIQUE INDEX claude_attachment_one_busy
        ON {HOLDS}(chat) WHERE state='handed_out' ''',
    'claude_attachment_asks_by_request': f'''CREATE INDEX claude_attachment_asks_by_request ON {ASKS}(request_id)''',
}


class RelayUnavailable(RuntimeError):
    def __init__(self):
        super().__init__('Claude attachment relay state is unavailable.')


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(',', ':'))


class RelayRecords:
    """All methods borrow the relay's current writer or read lock."""

    def __init__(self, db):
        self.db = db

    def schema(self, *, create=False):
        expected = {**TABLES, **INDEXES}
        names = tuple(expected)
        slots = ','.join('?' for _ in names)
        found = self.db.execute(f'''SELECT type,name,sql FROM main.sqlite_schema
            WHERE name COLLATE NOCASE IN ({slots}) OR
            (tbl_name COLLATE NOCASE IN ({slots}) AND sql IS NOT NULL)''', names * 2).fetchall()
        shadow = self.db.execute(f'''SELECT 1 FROM temp.sqlite_schema
            WHERE name COLLATE NOCASE IN ({slots}) OR tbl_name COLLATE NOCASE IN ({slots}) LIMIT 1''',
                                 names * 2).fetchone()
        if shadow:
            raise RelayUnavailable()
        if create and not found:
            for statement in expected.values():
                self.db.execute(statement.rstrip())
        elif {(kind, name, sql) for kind, name, sql in found} != {
                ('table' if name in TABLES else 'index', name, statement.rstrip())
                for name, statement in expected.items()}:
            raise RelayUnavailable()

    def offer(self, column, value):
        if column == 'chat':
            sql = f'SELECT facts,retry_at FROM main.{OFFERS} WHERE chat=?'
        else:
            sql = f'SELECT facts,retry_at FROM main.{OFFERS} WHERE request_id=?'
        row = self.db.execute(sql, (value,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else (None, 0)

    def insert_offer(self, offer, expiry):
        self.db.execute(f'INSERT INTO main.{OFFERS} VALUES (?,?,?,?,?,0,?)',
                        (offer['request_id'], offer['owner'], offer['start'], offer['chat'], expiry, encode(offer)))

    def clear_offer(self, request_id):
        self.db.execute(f'DELETE FROM main.{ASKS} WHERE request_id=?', (request_id,))
        self.db.execute(f'DELETE FROM main.{OFFERS} WHERE request_id=?', (request_id,))

    def clear(self, owner, starts, now):
        rows = self.db.execute(f'SELECT request_id,start FROM main.{OFFERS} WHERE owner=?', (owner,)).fetchall()
        targets = set(starts) if starts else {start for _, start in rows}
        for start in targets:
            self.db.execute(f'INSERT OR IGNORE INTO main.{RETIRED} VALUES (?,?,?)', (owner, start, now + 900))
        for request_id, start in rows:
            if start in targets:
                self.clear_offer(request_id)

    def retired(self, owner, start):
        return self.db.execute(f'SELECT 1 FROM main.{RETIRED} WHERE owner=? AND start=?', (owner, start)).fetchone()

    def upkeep(self, now):
        self.db.execute(f'DELETE FROM main.{ASKS} WHERE cutoff<=? OR request_id IN '
                        f'(SELECT request_id FROM main.{OFFERS} WHERE expires_at<=?)', (now, now))
        self.db.execute(f'DELETE FROM main.{OFFERS} WHERE expires_at<=?', (now,))
        self.db.execute(f'DELETE FROM main.{RETIRED} WHERE expires_at<=?', (now,))

    def pending(self, request_id):
        return self.db.execute(f'SELECT 1 FROM main.{ASKS} WHERE request_id=? LIMIT 1', (request_id,)).fetchone()

    def ask(self, call_id, request_id, chat, cutoff, facts):
        self.db.execute(f'INSERT INTO main.{ASKS} VALUES (?,?,?,?,?,262144)',
                        (call_id, request_id, chat, cutoff, encode(facts)))

    def refuse(self, call_id, request_id, retry_at=None):
        changed = self.db.execute(f'DELETE FROM main.{ASKS} WHERE call_id=? AND request_id=?', (call_id, request_id))
        if changed.rowcount and retry_at is not None:
            self.db.execute(f'UPDATE main.{OFFERS} SET retry_at=max(retry_at,?) WHERE request_id=?',
                            (retry_at, request_id))

    def live(self, call_id, request_id):
        return self.db.execute(f'SELECT cutoff,facts FROM main.{ASKS} WHERE call_id=? AND request_id=?',
                               (call_id, request_id)).fetchone()

    def hold(self, request_id):
        row = self.db.execute(f'''SELECT owner,chat,call_id,attempt_id,admission_digest,state,facts,
            handed_out_at,released_at,recorded_at,host_recording,recording_code
            FROM main.{HOLDS} WHERE request_id=?''', (request_id,)).fetchone()
        if row is None:
            return None
        keys = ('owner', 'chat', 'call_id', 'attempt_id', 'admission_digest', 'state', 'facts',
                'handed_out_at', 'released_at', 'recorded_at', 'host_recording', 'recording_code')
        return dict(zip(keys, row), request_id=request_id, facts=json.loads(row[6]))

    def handout(self, offer, call_id, attempt, facts, now):
        self.db.execute(f'''INSERT INTO main.{HOLDS} VALUES
            (?,?,?,?,?,?,'handed_out',?,?,NULL,NULL,'awaiting',NULL,262144)''',
                        (offer.request_id, offer.owner, offer.chat, call_id, attempt,
                         offer.admission_digest, encode(facts), now))
        self.clear_offer(offer.request_id)

    def recorded(self, request_id, outcome, code, now):
        self.db.execute(f'UPDATE main.{HOLDS} SET host_recording=?,recording_code=?,recorded_at=? WHERE request_id=?',
                        (outcome, code, now if outcome == 'recorded' else None, request_id))

    def file_gate(self, chat):
        row = self.db.execute(f'''SELECT state,host_recording FROM main.{HOLDS} WHERE chat=?
            AND (state='handed_out' OR host_recording='refused')
            ORDER BY host_recording='refused' DESC LIMIT 1''', (chat,)).fetchone()
        if row:
            return 'blocked' if row[1] == 'refused' else 'busy'
        if self.db.execute(f'SELECT 1 FROM main.{RECEIPTS} WHERE chat=? AND verdict IS NULL LIMIT 1', (chat,)).fetchone():
            return 'busy'
        return 'ready'

    def budgets(self, chat):
        return self.db.execute(f'''SELECT count(CASE WHEN chat=? THEN 1 END),
            coalesce(sum(CASE WHEN chat=? THEN bytes ELSE 0 END),0), coalesce(sum(bytes),0)
            FROM (SELECT chat,reserved_bytes AS bytes FROM main.{ASKS}
                  UNION ALL SELECT chat,reserved_bytes FROM main.{HOLDS} WHERE reserved_bytes>0
                  UNION ALL SELECT chat,body_bytes FROM main.{RECEIPTS} WHERE verdict IS NULL)''',
                               (chat, chat)).fetchone()

    def unrecorded(self, owner, after):
        return self.db.execute(f"""SELECT rowid,request_id FROM main.{HOLDS}
            WHERE owner=? AND rowid>? AND host_recording<>'recorded' ORDER BY rowid LIMIT 65""",
                               (owner, after)).fetchall()
