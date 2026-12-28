"""Dormant direct owner admission and revision records; no host callbacks."""
from contextlib import contextmanager
import copy
import hashlib
import json
import math
import time
import uuid

ACTIVE = frozenset(('admitting', 'sending', 'queued', 'awaiting_reply', 'unknown', 'expired'))
BATCH = 64
RETENTION = 86400
ROW_STATES = frozenset(('admitting', 'sending', 'queued', 'awaiting_reply', 'quarantined',
                        'unknown', 'expired', 'failed', 'answered'))
IDENTITY_FIELDS = ('request_id', 'agent', 'question', 'author', 'envelope', 'created', 'directory_revision')
_PIN_FIELDS = ('runtime', 'transport', 'path', 'device', 'inode', 'cursor', 'mod_enrollment',
               'mod_project', 'ag_identity', 'target_project', 'codex_quiet')
_BRIDGE_COLUMNS = (('peer_requests', 'transport_id'), ('shared_bridge_requests', 'transport_id'),
                   ('peer_execution', 'request_id'), ('peer_execution_events', 'request_id'),
                   ('peer_reply_admissions', 'request_id'))


class ProtocolError(ValueError):
    """Invalid protocol data or a transaction that cannot be borrowed."""


class AdmissionUnavailable(ProtocolError):
    """The records cannot prove an admission or a definitive refusal."""


class RecordError(ProtocolError):
    """An individual owner record cannot be read or mirrored safely."""


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ProtocolError('Owner protocol data must be finite JSON.') from None


def _copy(value):
    return json.loads(_json(value))


def _text(value, *, empty=False):
    if type(value) is not str or '\0' in value or not empty and not value.strip():
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeError:
        return False


def _uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _timestamp(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _key(key):
    if (type(key) not in (tuple, list) or len(key) != 2 or not _uuid(key[0])
            or type(key[1]) is not str or len(key[1]) != 64
            or any(char not in '0123456789abcdef' for char in key[1])):
        raise ProtocolError('Invalid owner admission key.')
    return tuple(key)


def validate_row(value, ident):
    """The shared bridge-write and mirror-read contract; return a defensive copy."""
    if (type(value) is not dict or any(type(key) is not str for key in value)
            or value.get('request_id') != ident or type(value.get('state')) is not str
            or value['state'] not in ROW_STATES or not _timestamp(value.get('created'))):
        raise RecordError('Invalid owner mirror record.')
    if any(type(value.get(field)) is not str for field in ('question', 'agent', 'author', 'envelope')):
        raise RecordError('Invalid owner mirror record.')
    if 'delivery_warning' in value and type(value['delivery_warning']) is not str:
        raise RecordError('Invalid owner mirror warning.')
    try:
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)
        copied = copy.deepcopy(value)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise RecordError('Invalid owner mirror content.') from None
    if len(encoded) > 1_000_000:
        raise RecordError('Owner mirror content exceeds its bound.')
    return copied


class Identity:
    """Frozen admission identity, with a separate defensive prepared row."""
    __slots__ = ('_body', '_row', '_digest')

    def __init__(self, prepared_row, *, transport_pin=None, directory_revision=None, deadline=None):
        if type(prepared_row) is not dict:
            raise ProtocolError('A prepared owner record is required.')
        row = _copy(prepared_row)
        if (not _uuid(row.get('request_id')) or not _text(row.get('agent'))
                or row['agent'][:2] not in ('x:', 'c:', 'a:') or not _uuid(row['agent'][2:])
                or not _text(row.get('question')) or row.get('author') not in ('owner', 'motet')
                or not _text(row.get('envelope')) or not _timestamp(row.get('created'))
                or row.get('origin') not in (None, 'owner')):
            raise ProtocolError('Invalid immutable owner identity.')
        revision = row.get('directory_revision') if directory_revision is None else directory_revision
        if revision is not None and not _text(revision):
            raise ProtocolError('Invalid owner directory revision.')
        limit = row['created'] + 60 if deadline is None else deadline
        if not _timestamp(limit) or limit != row['created'] + 60:
            raise ProtocolError('The admission deadline must be sixty seconds after creation.')
        derived_pin = {key: row[key] for key in _PIN_FIELDS if key in row}
        pin = derived_pin if transport_pin is None else _copy(transport_pin)
        if type(pin) is not dict or pin.get('runtime') not in ('codex', 'claude', 'antigravity'):
            raise ProtocolError('A prepared transport pin is required.')
        if row['agent'][:2] != {'codex': 'x:', 'claude': 'c:', 'antigravity': 'a:'}[pin['runtime']]:
            raise ProtocolError('The owner transport pin does not match its chat.')
        if _json(pin) != _json(derived_pin):
            raise ProtocolError('The owner transport pin does not match the prepared record.')
        body = {key: row.get(key) for key in IDENTITY_FIELDS}
        body.update(directory_revision=revision, transport_pin=pin, deadline=limit)
        if revision is not None:
            row['directory_revision'] = revision
        content = _json(body)
        object.__setattr__(self, '_body', content)
        object.__setattr__(self, '_row', _json(row))
        object.__setattr__(self, '_digest', hashlib.sha256(('duplum-owner-identity-v1\0' + content).encode('ascii')).hexdigest())

    def __setattr__(self, name, value):
        raise AttributeError('Owner admission identities are immutable.')

    @property
    def id(self):
        return json.loads(self._body)['request_id']

    @property
    def digest(self):
        return self._digest

    @property
    def created(self):
        return json.loads(self._body)['created']

    @property
    def deadline(self):
        return json.loads(self._body)['deadline']

    @property
    def content(self):
        return self._body

    @property
    def row(self):
        return json.loads(self._row)

    def dump(self):
        return dict(body=json.loads(self._body), row=self.row, hash=self.digest)

    @classmethod
    def load(cls, value):
        data = _copy(value)
        if type(data) is not dict or set(data) != {'body', 'row', 'hash'} or type(data['body']) is not dict:
            raise ProtocolError('Invalid saved owner identity.')
        body = data['body']
        if set(body) != set(IDENTITY_FIELDS) | {'transport_pin', 'deadline'}:
            raise ProtocolError('Invalid saved owner identity fields.')
        identity = cls(data['row'], transport_pin=body['transport_pin'],
                       directory_revision=body['directory_revision'], deadline=body['deadline'])
        if identity.content != _json(body) or identity.digest != data['hash']:
            raise ProtocolError('The saved owner identity does not match.')
        return identity


class Refusal:
    """Only an explicit business refusal can become a durable refusal receipt."""
    __slots__ = ('_content',)

    def __init__(self, kind, status, message):
        if (kind not in ('generic', 'not_submitted') or type(status) is not int
                or not 400 <= status <= 599 or not _text(message)):
            raise ProtocolError('Invalid confirmed refusal.')
        object.__setattr__(self, '_content', _json(dict(kind=kind, status=status, message=message)))

    def __setattr__(self, name, value):
        raise AttributeError('Confirmed refusals are immutable.')

    @property
    def profile(self):
        return json.loads(self._content)

    def dump(self):
        return self.profile


_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY,data TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS owner_admissions (id TEXT PRIMARY KEY NOT NULL,hash TEXT NOT NULL,'
    "outcome TEXT NOT NULL CHECK(outcome IN ('accepted','refused')),at REAL NOT NULL,rev INTEGER NOT NULL)",
    'CREATE TABLE IF NOT EXISTS owner_refusals (id TEXT NOT NULL,hash TEXT NOT NULL,kind TEXT NOT NULL,'
    'status INTEGER NOT NULL,message TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(id,hash))',
    'CREATE TABLE IF NOT EXISTS owner_record_identity (id TEXT PRIMARY KEY NOT NULL,identity TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS owner_changes (seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL,'
    "hash TEXT NOT NULL,rev INTEGER NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('update','delete')))",
)


def initialize(conn):
    """Create only explicitly requested fixture schemas, in one own transaction."""
    if conn.in_transaction:
        raise ProtocolError('Owner protocol initialization requires its own transaction.')
    try:
        conn.execute('BEGIN IMMEDIATE')
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


class BridgeAdmissions:
    """Own bridge transactions without a host callback; supply a re-entrant lock."""
    def __init__(self, conn, lock, limits=None):
        self.conn, self.lock = conn, lock
        self.limits = dict(max_pending=8, max_records=256) if limits is None else dict(limits)
        if (set(self.limits) != {'max_pending', 'max_records'}
                or any(type(value) is not int or value < 1 for value in self.limits.values())):
            raise ProtocolError('Invalid owner admission limits.')

    @contextmanager
    def _transaction(self, *, write=False):
        with self.lock:
            if self.conn.in_transaction:
                raise ProtocolError('Owner protocol requires its own transaction.')
            try:
                self.conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def _binding(self, ident):
        return self.conn.execute('SELECT hash,outcome,at,rev FROM owner_admissions WHERE id=?', (ident,)).fetchone()

    def _receipt(self, ident, digest):
        binding = self._binding(ident)
        if binding and binding[0] == digest and binding[1] == 'accepted':
            retained = self.conn.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone()
            return dict(request_id=ident, hash=digest, outcome='accepted' if retained else 'admitted_but_pruned',
                        at=binding[2], rev=binding[3])
        refused = self.conn.execute('SELECT kind,status,message,at FROM owner_refusals WHERE id=? AND hash=?',
                                    (ident, digest)).fetchone()
        if refused:
            return dict(request_id=ident, hash=digest, outcome='refused', rev=0, at=refused[3],
                        refusal=dict(kind=refused[0], status=refused[1], message=refused[2]))
        if binding and binding[0] == digest:
            raise AdmissionUnavailable('The recorded owner refusal is unavailable.')
        return None

    def lookup(self, ident, digest):
        ident, digest = _key((ident, digest))
        with self._transaction():
            return self._receipt(ident, digest)

    def _tables(self):
        return {row[0] for row in self.conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}

    def _other_class(self, ident):
        tables = self._tables()
        if 'foreign_ids' in tables and self.conn.execute('SELECT 1 FROM foreign_ids WHERE id=?', (ident,)).fetchone():
            return True
        return any(table in tables and self.conn.execute(f'SELECT 1 FROM {table} WHERE {column}=? LIMIT 1',
                   (ident,)).fetchone() for table, column in _BRIDGE_COLUMNS)

    def _outstanding(self, ident):
        return ('peer_execution' in self._tables() and self.conn.execute(
            "SELECT 1 FROM peer_execution WHERE request_id=? AND execution NOT IN ('completed','dropped','retired')",
            (ident,)).fetchone() is not None)

    def _proven_foreign(self, ident):
        tables = self._tables()
        return any(table in tables and self.conn.execute(f'SELECT 1 FROM {table} WHERE {column}=? LIMIT 1',
            (ident,)).fetchone() for table, column in (('foreign_ids', 'id'),) + _BRIDGE_COLUMNS[:2])

    def _refuse(self, ident, digest, refusal, now, *, foreign=False):
        binding = self._binding(ident)
        if binding is None and not foreign:
            self.conn.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,0)', (ident, digest, 'refused', now))
        profile = refusal.dump()
        self.conn.execute('INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)',
                          (ident, digest, profile['kind'], profile['status'], profile['message'], now))
        return self._receipt(ident, digest)

    def _rows(self):
        result = []
        for ident, raw in self.conn.execute('SELECT id,data FROM requests'):
            if self._proven_foreign(ident):
                continue
            try:
                row = json.loads(raw)
                if (type(row) is not dict or row.get('request_id') != ident
                        or not _timestamp(row.get('created')) or type(row.get('state')) is not str):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError, RecursionError):
                raise AdmissionUnavailable('Owner capacity records are unavailable.') from None
            if row.get('origin') != 'peer':
                result.append(row)
        return result

    def _policy_refusal(self, identity, now):
        rows = self._rows()
        for row in rows:
            if now - row['created'] > RETENTION:
                binding = self._binding(row['request_id'])
                if binding is not None and binding[1] == 'accepted':
                    self._prune_record(row['request_id'], binding[0], binding)
                else:
                    self.conn.execute('DELETE FROM requests WHERE id=?', (row['request_id'],))
                    self.conn.execute('DELETE FROM owner_record_identity WHERE id=?', (row['request_id'],))
        rows = [row for row in rows if now - row['created'] <= RETENTION]
        row = identity.row
        if any(item['state'] in ACTIVE and item.get('agent') == row['agent']
               and item.get('question') == row['question'] for item in rows):
            return Refusal('generic', 409, 'This same message is still unresolved for that agent and may still run. '
                           'Motet will not send it twice; no new message was sent.')
        pending = sum(item['state'] in ACTIVE for item in rows)
        recent = sum(item['created'] > now - 60 for item in rows)
        if pending >= self.limits['max_pending']:
            return Refusal('generic', 429, 'Too many unresolved message deliveries are being tracked. Older messages may still run; no new message was sent.')
        if len(rows) >= self.limits['max_records']:
            return Refusal('generic', 429, 'Message history is at its storage limit. No new message was sent.')
        if recent >= 10:
            return Refusal('generic', 429, 'Too many messages were submitted in the last minute. No new message was sent.')
        return None

    def admit(self, identity, *, now, refusal=None):
        if type(identity) is not Identity or not _timestamp(now) or refusal is not None and type(refusal) is not Refusal:
            raise ProtocolError('A valid identity, time and confirmed refusal are required.')
        row = validate_row(identity.row, identity.id)
        if row.get('state') != 'sending' or row.get('launched') is not False:
            raise ProtocolError('Admission requires a prepared, unlaunched owner record.')
        with self._transaction(write=True):
            existing = self._receipt(identity.id, identity.digest)
            if existing is not None:
                return existing
            binding = self._binding(identity.id)
            foreign = self._other_class(identity.id)
            if (binding is None or binding[1] != 'accepted') and not self._proven_foreign(identity.id) and (
                    self.conn.execute('SELECT 1 FROM requests WHERE id=?', (identity.id,)).fetchone()
                    or self._outstanding(identity.id)):
                raise AdmissionUnavailable('An earlier owner execution cannot be ruled out.')
            if binding is not None or foreign:
                return self._refuse(identity.id, identity.digest,
                    Refusal('generic', 409, 'That identifier is reserved for a different operation.'), now, foreign=foreign)
            if now >= identity.deadline:
                refusal = Refusal('not_submitted', 409, 'The owner admission deadline passed. Nothing was sent.')
            refusal = refusal or self._policy_refusal(identity, now)
            if refusal is not None:
                return self._refuse(identity.id, identity.digest, refusal, now)
            self.conn.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,1)',
                              (identity.id, identity.digest, 'accepted', now))
            self.conn.execute('INSERT INTO requests VALUES (?,?)', (identity.id, _json(row)))
            self.conn.execute('INSERT INTO owner_record_identity VALUES (?,?)', (identity.id, _json(identity.dump())))
            self.conn.execute("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,1,'update')",
                              (identity.id, identity.digest))
            return self._receipt(identity.id, identity.digest)

    def refuse_missing(self, key, refusal, *, now=None):
        ident, digest = _key(key)
        now = time.time() if now is None else now
        if type(refusal) is not Refusal or not _timestamp(now):
            raise ProtocolError('A confirmed refusal and valid time are required.')
        with self._transaction(write=True):
            existing = self._receipt(ident, digest)
            if existing is not None:
                return existing
            binding = self._binding(ident)
            if self._outstanding(ident) or ((binding is None or binding[1] != 'accepted') and
                    self.conn.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone()):
                raise AdmissionUnavailable('An earlier owner execution cannot be ruled out.')
            return self._refuse(ident, digest, refusal, now, foreign=self._other_class(ident))

    def _record(self, ident, digest):
        binding = self._binding(ident)
        if binding is not None:
            try:
                _key((ident, binding[0]))
            except ProtocolError:
                raise AdmissionUnavailable('The owner admission binding is unavailable.') from None
            if (binding[1] not in ('accepted', 'refused') or not _timestamp(binding[2]) or type(binding[3]) is not int
                    or not (1 if binding[1] == 'accepted' else 0) <= binding[3] <= 9223372036854775807
                    or binding[1] == 'refused' and binding[3] != 0):
                raise AdmissionUnavailable('The owner admission binding is unavailable.')
        if not binding or binding[0] != digest or binding[1] != 'accepted':
            return None
        saved = self.conn.execute('SELECT CAST(data AS BLOB) FROM requests WHERE id=?', (ident,)).fetchone()
        row = None
        if saved:
            try:
                row = json.loads(saved[0])
            except (ValueError, TypeError, UnicodeError, RecursionError):
                return dict(request_id=ident, hash=digest, rev=binding[3], kind='invalid',
                            row=None, reason='invalid_record')
            try:
                self._validate_row(ident, digest, row)
            except RecordError:
                return dict(request_id=ident, hash=digest, rev=binding[3], kind='invalid',
                            row=None, reason='invalid_record')
        return dict(request_id=ident, hash=digest, rev=binding[3], kind='update' if saved else 'delete', row=row)

    def record(self, ident, digest):
        ident, digest = _key((ident, digest))
        with self._transaction():
            return self._record(ident, digest)

    def _validate_row(self, ident, digest, row):
        saved = self.conn.execute('SELECT CAST(identity AS BLOB) FROM owner_record_identity WHERE id=?', (ident,)).fetchone()
        if saved is None:
            raise RecordError('The immutable owner identity is unavailable.')
        validate_row(row, ident)
        try:
            identity = Identity.load(json.loads(saved[0]))
        except (ProtocolError, ValueError, TypeError, UnicodeError, RecursionError):
            raise RecordError('The immutable owner identity is unavailable.') from None
        keys = IDENTITY_FIELDS + ('runtime', 'transport')
        if (identity.id != ident or identity.digest != digest or row.get('origin') not in (None, 'owner')
                or _json({key: row.get(key) for key in keys}) != _json({key: identity.row.get(key) for key in keys})):
            raise RecordError('Delivery updates cannot change the immutable owner identity.')

    def save(self, ident, digest, row):
        ident, digest = _key((ident, digest))
        value = _copy(row)
        with self._transaction(write=True):
            binding = self._binding(ident)
            if not binding or binding[:2] != (digest, 'accepted'):
                raise ProtocolError('Only the original accepted owner admission can be saved.')
            if self.conn.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone() is None:
                raise ProtocolError('A pruned owner record cannot be recreated.')
            self._validate_row(ident, digest, value)
            rev = binding[3] + 1
            self.conn.execute('UPDATE requests SET data=? WHERE id=?', (_json(value), ident))
            self.conn.execute('UPDATE owner_admissions SET rev=? WHERE id=?', (rev, ident))
            self.conn.execute("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'update')", (ident, digest, rev))
            return self._record(ident, digest)

    def prune(self, ident, digest):
        ident, digest = _key((ident, digest))
        with self._transaction(write=True):
            binding = self._binding(ident)
            if not binding or binding[:2] != (digest, 'accepted'):
                raise ProtocolError('Only the original accepted owner admission can be pruned.')
            return self._prune_record(ident, digest, binding)

    def _prune_record(self, ident, digest, binding):
        body = self.conn.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone()
        companion = self.conn.execute('SELECT 1 FROM owner_record_identity WHERE id=?', (ident,)).fetchone()
        if body or companion:
            rev = binding[3] + 1
            self.conn.execute('DELETE FROM requests WHERE id=?', (ident,))
            self.conn.execute('DELETE FROM owner_record_identity WHERE id=?', (ident,))
            self.conn.execute('UPDATE owner_admissions SET rev=? WHERE id=?', (rev, ident))
            self.conn.execute("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'delete')", (ident, digest, rev))
        return self._record(ident, digest)

    def records(self, keys):
        if type(keys) not in (tuple, list) or len(keys) > BATCH:
            raise ProtocolError('Read owner records in bounded pages.')
        keys = [_key(key) for key in keys]
        with self._transaction():
            return [self._record(*key) for key in keys]

    def _head(self):
        row = self.conn.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone()
        return row[0] if row else 0

    def changes(self, cursor, limit=BATCH):
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= BATCH:
            raise ProtocolError('Invalid owner change page.')
        with self._transaction():
            head = self._head()
            if cursor > head:
                raise ProtocolError('The owner change cursor is ahead of this ledger.')
            first = self.conn.execute('SELECT MIN(seq) FROM owner_changes').fetchone()[0]
            if cursor < (head if first is None else first - 1):
                return dict(changes=[], cursor=head, gap=True)
            events = self.conn.execute('SELECT seq,id,hash FROM owner_changes WHERE seq>? ORDER BY seq LIMIT ?',
                                       (cursor, limit)).fetchall()
            changes = []
            for seq, ident, digest in events:
                record = self._record(ident, digest)
                if record is None:
                    raise AdmissionUnavailable('A changed owner record has no authoritative binding.')
                changes.append(dict(record, seq=seq))
            return dict(changes=changes, cursor=events[-1][0] if events else head, gap=False)

    def trim_changes(self, through_seq):
        if type(through_seq) is not int or through_seq < 0:
            raise ProtocolError('Invalid owner change trim position.')
        with self._transaction(write=True):
            if through_seq > self._head():
                raise ProtocolError('Cannot trim changes that have not been recorded.')
            self.conn.execute('DELETE FROM owner_changes WHERE seq<=?', (through_seq,))

    def dispatchable(self):
        with self._transaction():
            rows = []
            for row in self._rows():
                binding = self._binding(row['request_id'])
                if (binding and binding[1] == 'accepted' and row['state'] == 'sending'
                        and row.get('launched') is False):
                    self._validate_row(row['request_id'], binding[0], row)
                    rows.append(row)
            return rows
