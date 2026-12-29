"""Explicit fixture layout for the dormant Claude attachment relay."""
from hashlib import sha256
import json


OFFERS = 'claude_attachment_offers'
ASKS = 'claude_attachment_asks'
HOLDS = 'claude_attachment_holds'
RECEIPTS = 'claude_attachment_receipts'
RETIRED = 'claude_attachment_retired_starts'

REFUSED_PER_CHAT = 2
REFUSED_BYTES = 8388608
COMPACT_AFTER = 86400

TABLES = {
    OFFERS: f'''CREATE TABLE {OFFERS} (
        request_id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, start TEXT NOT NULL,
        chat TEXT NOT NULL UNIQUE, expires_ms INTEGER NOT NULL, retry_at REAL NOT NULL, facts TEXT NOT NULL)''',
    ASKS: f'''CREATE TABLE {ASKS} (
        call_id TEXT PRIMARY KEY NOT NULL, request_id TEXT NOT NULL UNIQUE, chat TEXT NOT NULL,
        cutoff REAL NOT NULL, facts TEXT NOT NULL, reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes=262144))''',
    HOLDS: f'''CREATE TABLE {HOLDS} (
        ordinal INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE, owner TEXT NOT NULL, chat TEXT NOT NULL,
        call_id TEXT NOT NULL UNIQUE, attempt_id TEXT NOT NULL, admission_digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('handed_out','released(ended)')), facts TEXT NOT NULL,
        handed_out_at REAL NOT NULL, released_at REAL, recorded_at REAL,
        host_recording TEXT NOT NULL CHECK(host_recording IN ('awaiting','recorded','refused')),
        recording_code TEXT, reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes IN (0,262144)),
        enrollment TEXT NOT NULL, compact_at REAL)''',
    RECEIPTS: f'''CREATE TABLE {RECEIPTS} (
        ordinal INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
        receipt_key TEXT NOT NULL CHECK(length(receipt_key)=64), chat TEXT NOT NULL,
        body BLOB, body_bytes INTEGER NOT NULL CHECK(body_bytes BETWEEN 0 AND 262144
            AND body_bytes=coalesce(length(body),0)), received_at REAL NOT NULL,
        verdict TEXT CHECK(verdict IN ('first','collision','refused')), verdict_at REAL,
        witness TEXT, refused_at REAL, refusal TEXT, UNIQUE(request_id,receipt_key))''',
    RETIRED: f'''CREATE TABLE {RETIRED} (
        owner TEXT NOT NULL, start TEXT NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY(owner,start))''',
}
INDEXES = {
    'claude_attachment_one_busy': f'''CREATE UNIQUE INDEX claude_attachment_one_busy
        ON {HOLDS}(chat) WHERE state='handed_out' ''',
    'claude_attachment_one_accepted_place': f'''CREATE UNIQUE INDEX claude_attachment_one_accepted_place
        ON {RECEIPTS}(request_id,verdict) WHERE verdict IN ('first','collision')''',
}


class RelayUnavailable(RuntimeError):
    def __init__(self):
        super().__init__('Claude attachment relay state is unavailable.')


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(',', ':'))


def clock_ms(seconds):
    whole = int(seconds * 1000)
    # A seconds float can round to either side when multiplied back to ms.
    if seconds < whole / 1000:
        return whole - 1
    if seconds >= (whole + 1) / 1000:
        return whole + 1
    return whole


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

    def insert_offer(self, offer, expires_ms):
        self.db.execute(f'INSERT INTO main.{OFFERS} VALUES (?,?,?,?,?,0,?)',
                        (offer['request_id'], offer['owner'], offer['start'], offer['chat'], expires_ms, encode(offer)))

    def clear_offer(self, request_id):
        self.db.execute(f'DELETE FROM main.{ASKS} WHERE request_id=?', (request_id,))
        self.db.execute(f'DELETE FROM main.{OFFERS} WHERE request_id=?', (request_id,))

    def clear(self, owner, starts, now):
        offers = asks = retired = 0
        for start in starts:
            retired += self.db.execute(f'INSERT OR IGNORE INTO main.{RETIRED} VALUES (?,?,?)',
                                       (owner, start, now + 900)).rowcount
            asks += self.db.execute(f'DELETE FROM main.{ASKS} WHERE request_id IN ('
                                    f'SELECT request_id FROM main.{OFFERS} WHERE owner=? AND start=?)',
                                    (owner, start)).rowcount
            offers += self.db.execute(f'DELETE FROM main.{OFFERS} WHERE owner=? AND start=?',
                                      (owner, start)).rowcount
        return offers, asks, retired

    def retired(self, owner, start):
        return self.db.execute(f'SELECT 1 FROM main.{RETIRED} WHERE owner=? AND start=?', (owner, start)).fetchone()

    def upkeep(self, now):
        now_ms = clock_ms(now)
        self.db.execute(f'DELETE FROM main.{ASKS} WHERE cutoff<=? OR request_id IN '
                        f'(SELECT request_id FROM main.{OFFERS} WHERE expires_ms<=?)', (now, now_ms))
        self.db.execute(f'DELETE FROM main.{OFFERS} WHERE expires_ms<=?', (now_ms,))
        self.db.execute(f'DELETE FROM main.{RETIRED} WHERE expires_at<=?', (now,))

    def pending(self, request_id, call_id=None, *, owner=None):
        return self.db.execute(f'''SELECT 1 FROM main.{ASKS} AS a LEFT JOIN main.{OFFERS} AS o USING(request_id)
            WHERE a.request_id=? AND (? IS NULL OR a.call_id=?) AND (? IS NULL OR o.owner=?)''',
                               (request_id, call_id, call_id, owner, owner)).fetchone() is not None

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
            handed_out_at,released_at,recorded_at,host_recording,recording_code,reserved_bytes,enrollment,compact_at
            FROM main.{HOLDS} WHERE request_id=?''', (request_id,)).fetchone()
        if row is None:
            return None
        keys = ('owner', 'chat', 'call_id', 'attempt_id', 'admission_digest', 'state', 'facts',
                'handed_out_at', 'released_at', 'recorded_at', 'host_recording', 'recording_code',
                'reserved_bytes', 'enrollment', 'compact_at')
        return dict(zip(keys, row), request_id=request_id, facts=json.loads(row[6]))

    def handout(self, offer, call_id, attempt, facts, now):
        self.db.execute(f'''INSERT INTO main.{HOLDS}
            (request_id,owner,chat,call_id,attempt_id,admission_digest,state,facts,handed_out_at,released_at,
             recorded_at,host_recording,recording_code,reserved_bytes,enrollment,compact_at) VALUES
            (?,?,?,?,?,?,'handed_out',?,?,NULL,NULL,'awaiting',NULL,262144,?,NULL)''',
                        (offer.request_id, offer.owner, offer.chat, call_id, attempt,
                         offer.admission_digest, encode(facts), now, offer.enrollment))
        self.clear_offer(offer.request_id)

    def recorded(self, request_id, outcome, code, now):
        self.db.execute(f'UPDATE main.{HOLDS} SET host_recording=?,recording_code=?,recorded_at=? WHERE request_id=?',
                        (outcome, code, now if outcome == 'recorded' else None, request_id))

    def ordinary_busy(self, chat):
        return self.db.execute(f'''SELECT 1 FROM main.{HOLDS}
            WHERE chat=? AND state='handed_out' LIMIT 1''', (chat,)).fetchone() is not None

    def unchecked(self, chat):
        return self.db.execute(f'''SELECT 1 FROM main.{RECEIPTS}
            WHERE chat=? AND verdict IS NULL LIMIT 1''', (chat,)).fetchone() is not None

    def file_gate(self, chat):
        row = self.db.execute(f'''SELECT
            EXISTS(SELECT 1 FROM main.{HOLDS} WHERE chat=? AND host_recording='refused'),
            EXISTS(SELECT 1 FROM main.{RECEIPTS} WHERE request_id=h.request_id AND verdict='refused'),
            EXISTS(SELECT 1 FROM main.{RECEIPTS} WHERE request_id=h.request_id AND verdict IN ('first','collision'))
            FROM main.{HOLDS} AS h WHERE chat=? ORDER BY h.ordinal DESC LIMIT 1''', (chat, chat)).fetchone()
        if row and (row[0] or (row[1] and not row[2])):
            return 'blocked'
        return 'busy' if self.ordinary_busy(chat) or self.unchecked(chat) else 'ready'

    def move_blocked(self, chat):
        return self.db.execute(f'''SELECT 1 FROM main.{HOLDS} AS h WHERE chat=? AND (
            state='handed_out' OR host_recording<>'recorded' OR NOT EXISTS (
                SELECT 1 FROM main.{RECEIPTS} WHERE request_id=h.request_id AND verdict='first'))
            LIMIT 1''', (chat,)).fetchone() is not None

    def budgets(self, chat):
        return self.db.execute(f'''SELECT count(CASE WHEN chat=? THEN 1 END),
            coalesce(sum(CASE WHEN chat=? THEN bytes ELSE 0 END),0), coalesce(sum(bytes),0)
            FROM (SELECT chat,reserved_bytes AS bytes FROM main.{ASKS}
                  UNION ALL SELECT chat,reserved_bytes FROM main.{HOLDS} WHERE reserved_bytes>0
                  UNION ALL SELECT chat,body_bytes FROM main.{RECEIPTS} WHERE verdict IS NULL)''',
                               (chat, chat)).fetchone()

    def unrecorded(self, owner, after, limit):
        return self.db.execute(f"""SELECT ordinal,request_id FROM main.{HOLDS}
            WHERE owner=? AND ordinal>? AND host_recording<>'recorded' ORDER BY ordinal LIMIT ?""",
                               (owner, after, limit + 1)).fetchall()

    def replay(self, request_id, key):
        row = self.db.execute(f'''SELECT ordinal,verdict,verdict_at,witness,refused_at,refusal,body_bytes>0
            FROM main.{RECEIPTS} WHERE request_id=? AND receipt_key=?''', (request_id, key)).fetchone()
        fields = ('ordinal', 'verdict', 'verdict_at', 'witness', 'refused_at', 'refusal', 'body_kept')
        return dict(zip(fields, row), body_kept=bool(row[-1])) if row else None

    def tally(self, request_id):
        accepted, pending, refused, first = self.db.execute(f'''SELECT
            count(CASE WHEN verdict IN ('first','collision') THEN 1 END),
            count(CASE WHEN verdict IS NULL THEN 1 END), count(refused_at),
            count(CASE WHEN verdict='first' THEN 1 END) FROM main.{RECEIPTS} WHERE request_id=?''',
            (request_id,)).fetchone()
        return accepted, pending, refused, bool(first)

    def earlier_pending(self, request_id, ordinal):
        return self.db.execute(f'''SELECT 1 FROM main.{RECEIPTS}
            WHERE request_id=? AND ordinal<? AND verdict IS NULL LIMIT 1''',
            (request_id, ordinal)).fetchone() is not None

    def store_receipt(self, hold, key, body, now):
        request_id = hold['request_id']
        self.db.execute(f'''INSERT INTO main.{RECEIPTS}
            (request_id,receipt_key,chat,body,body_bytes,received_at) VALUES (?,?,?,?,?,?)''',
            (request_id, key, hold['chat'], body, len(body), now))
        self.db.execute(f'''UPDATE main.{HOLDS} SET state='released(ended)', reserved_bytes=0,
            released_at=coalesce(released_at,?), compact_at=NULL WHERE request_id=?''', (now, request_id))

    def receipt_page(self, owner, after, refused, enrollment=None):
        # Choose the ordinal before reading its body.
        row = self.db.execute(f'''WITH eligible AS (
            SELECT r.ordinal FROM main.{RECEIPTS} AS r JOIN main.{HOLDS} AS h USING(request_id)
            WHERE h.owner=? AND h.host_recording='recorded' AND (? IS NULL OR h.enrollment=?)
            AND r.ordinal>? AND r.verdict IS ? AND r.body_bytes>0 ORDER BY r.ordinal LIMIT 1
        )
        SELECT r.ordinal,r.request_id,h.attempt_id,r.receipt_key,r.body,r.received_at,r.refused_at,r.refusal,
            r.chat,h.enrollment FROM main.{RECEIPTS} AS r JOIN main.{HOLDS} AS h USING(request_id)
            WHERE r.ordinal=(SELECT ordinal FROM eligible)''',
            (owner, enrollment, enrollment, after, 'refused' if refused else None)).fetchone()
        if row is None:
            return None, None
        fields = ('ordinal', 'request_id', 'attempt_id', 'receipt_key', 'body', 'received_at', 'refused_at', 'refusal',
                  'chat', 'enrollment')
        return dict(zip(fields, row)), row[0]

    def decide_receipt(self, request_id, key, outcome, witness, now):
        if outcome == 'refused':
            changed = self.db.execute(f'''UPDATE main.{RECEIPTS} SET verdict='refused',verdict_at=?,
                refused_at=?,refusal=? WHERE request_id=? AND receipt_key=? AND verdict IS NULL''',
                (now, now, witness, request_id, key))
        else:
            changed = self.db.execute(f'''UPDATE main.{RECEIPTS} SET verdict=?,verdict_at=?,witness=?,body=NULL,
                body_bytes=0 WHERE request_id=? AND receipt_key=?
                AND (verdict IS NULL OR (verdict='refused' AND body_bytes>0))''',
                (outcome, now, witness, request_id, key))
        if changed.rowcount != 1:
            raise RelayUnavailable()
        self.db.execute(f'UPDATE main.{HOLDS} SET compact_at=NULL WHERE request_id=?', (request_id,))
        if outcome == 'refused':
            self.trim_refused()

    def trim_refused(self):
        self.db.execute(f'''WITH per_chat AS (
            SELECT ordinal,body_bytes,row_number() OVER (PARTITION BY chat ORDER BY ordinal DESC) AS place
            FROM main.{RECEIPTS} WHERE verdict='refused' AND body_bytes>0
        ), overall AS (
            SELECT ordinal,sum(body_bytes) OVER (ORDER BY ordinal DESC) AS total
            FROM per_chat WHERE place<=?
        )
        UPDATE main.{RECEIPTS} SET body=NULL,body_bytes=0 WHERE ordinal IN (
            SELECT ordinal FROM per_chat WHERE place>? UNION ALL SELECT ordinal FROM overall WHERE total>?
        )''', (REFUSED_PER_CHAT, REFUSED_PER_CHAT, REFUSED_BYTES))

    def compact(self, now):
        rows = self.db.execute(f'''SELECT request_id,facts FROM main.{HOLDS} AS h
            WHERE state='released(ended)' AND host_recording='recorded' AND compact_at IS NULL
            AND recorded_at<=? AND NOT EXISTS (SELECT 1 FROM main.{RECEIPTS}
                WHERE request_id=h.request_id AND (verdict IS NULL OR verdict_at>?))''',
            (now - COMPACT_AFTER, now - COMPACT_AFTER)).fetchall()
        for request_id, saved in rows:
            facts = json.loads(saved)
            if 'offer' in facts:
                entry = {key: facts['entry'][key] for key in ('agent', 'id', 'grant_id', 'project')}
                facts = {'entry': entry, 'offer_fingerprint': sha256(encode(facts['offer']).encode()).hexdigest()}
            self.db.execute(f'UPDATE main.{HOLDS} SET compact_at=?,facts=? WHERE request_id=?',
                            (now, encode(facts), request_id))

    def prune(self, owner, request_id):
        changed = self.db.execute(f'''DELETE FROM main.{HOLDS}
            WHERE owner=? AND request_id=? AND compact_at IS NOT NULL''', (owner, request_id))
        if changed.rowcount:
            self.db.execute(f'DELETE FROM main.{RECEIPTS} WHERE request_id=?', (request_id,))
        return changed.rowcount > 0

    def remove_refused(self, owner, enrollment):
        changed = self.db.execute(f'''UPDATE main.{RECEIPTS} SET body=NULL,body_bytes=0
            WHERE verdict='refused' AND body_bytes>0 AND request_id IN (
                SELECT request_id FROM main.{HOLDS} WHERE owner=? AND enrollment=?)''', (owner, enrollment))
        return changed.rowcount

    def disk_copy_allowed(self):
        return self.db.execute(f'SELECT 1 FROM main.{RECEIPTS} WHERE body_bytes>0 LIMIT 1').fetchone() is None
