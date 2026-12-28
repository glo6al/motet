"""Dormant host copies of bridge records; initialization is explicit."""
from contextlib import contextmanager
import copy
import json
import math
import re

import _duplum_path
from duplum.owner_protocol import IDENTITY_FIELDS, RecordError, validate_row

MAX_RETAINED, MAX_PAGE, RETENTION = 256, 64, 86400
_MAX_INT = 9223372036854775807
_STATES = frozenset(('admitting', 'sending', 'queued', 'awaiting_reply', 'quarantined',
                     'unknown', 'expired', 'failed', 'answered'))
_DDL = {
    'owner_copies': 'CREATE TABLE owner_copies (id TEXT PRIMARY KEY, hash TEXT NOT NULL, '
        'created REAL NOT NULL, expiry REAL NOT NULL, rev INTEGER NOT NULL, data TEXT NOT NULL, '
        'annotations TEXT NOT NULL, local_unknown INTEGER NOT NULL CHECK(local_unknown IN (0,1)))',
    'owner_mirror_cursor': 'CREATE TABLE owner_mirror_cursor (singleton INTEGER PRIMARY KEY '
        'CHECK(singleton=1), cursor INTEGER NOT NULL)',
}


class MirrorError(ValueError):
    """A mirror record, binding or transaction boundary could not be verified."""


class InvalidMirrorRecord(MirrorError):
    """One bound delivery record is unusable; its contents are never reported."""
    def __init__(self, record):
        super().__init__('An owner delivery record could not be applied.')
        self._descriptor = {key: record[key] for key in ('request_id', 'hash', 'rev')}
        self._descriptor['reason'] = 'invalid_record'

    @property
    def descriptor(self):
        return copy.deepcopy(self._descriptor)


def _integer(value, minimum=0):
    return type(value) is int and minimum <= value <= _MAX_INT


def _time(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _key(ident, digest):
    if (type(ident) is not str or not ident or len(ident) > 128 or type(digest) is not str
            or re.fullmatch('[0-9a-f]{64}', digest) is None):
        raise MirrorError('Invalid owner mirror identity.')


def _json(value):
    try:
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise MirrorError('Invalid owner mirror content.') from None
    if len(encoded) > 1_000_000:
        raise MirrorError('Owner mirror content exceeds its bound.')
    return encoded


def _row(value, ident):
    try:
        return validate_row(value, ident)
    except RecordError:
        raise MirrorError('Invalid owner mirror record.') from None


def _same_identity(old, new):
    fields = (*IDENTITY_FIELDS, 'runtime', 'transport')
    return _json({field: old.get(field) for field in fields}) == _json({field: new.get(field) for field in fields})


def initialize(conn):
    """Create only the dormant fixture tables, never a daily-store schema."""
    if conn.in_transaction:
        raise MirrorError('Mirror initialization requires its own transaction.')
    try:
        conn.execute('BEGIN IMMEDIATE')
        for name, declaration in _DDL.items():
            old = conn.execute('SELECT sql FROM sqlite_schema WHERE type=\'table\' AND name=?', (name,)).fetchone()
            if old is None:
                conn.execute(declaration)
            elif old[0] != declaration:
                raise MirrorError('The owner mirror schema changed.')
        conn.execute('INSERT OR IGNORE INTO owner_mirror_cursor VALUES (1,0)')
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


class HostMirror:
    def __init__(self, conn, lock, *, writer=None):
        if writer is not None and not callable(writer):
            raise MirrorError('Invalid owner mirror writer.')
        self.conn, self.lock, self.writer = conn, lock, writer
        self._bad_records = []

    @property
    def bad_records(self):
        """Content-free diagnostics from the last successful apply or refresh."""
        with self.lock:
            return copy.deepcopy(self._bad_records)

    @contextmanager
    def _writer(self):
        with self.lock:
            if self.conn.in_transaction:
                raise MirrorError('The owner mirror requires its own transaction.')
            if self.writer is not None:
                with self.writer() as proof:
                    if not self.conn.in_transaction:
                        raise MirrorError('The owner mirror writer did not reserve its connection.')
                    yield proof
                return
            self.conn.execute('BEGIN IMMEDIATE')
            try:
                yield None
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def _execute(self, sql, parameters, proof=None):
        cursor = self.conn.execute(sql, parameters)
        if proof is not None:
            proof.record(cursor)
        return cursor

    def _raw(self, ident):
        found = self.conn.execute('SELECT id,hash,created,expiry,rev,data,annotations,local_unknown '
                                  'FROM owner_copies WHERE id=?', (ident,)).fetchone()
        if found is None:
            return None
        saved = dict(zip(('id', 'hash', 'created', 'expiry', 'rev', 'data', 'annotations', 'local_unknown'), found))
        try:
            _key(saved['id'], saved['hash'])
            saved['data'] = _row(json.loads(saved['data']), saved['id'])
            saved['annotations'] = json.loads(saved['annotations'])
        except (TypeError, ValueError, KeyError) as error:
            raise MirrorError('The owner mirror record is unavailable.') from error
        annotations = saved['annotations']
        if (not _time(saved['created']) or not _time(saved['expiry']) or saved['expiry'] < saved['created']
                or saved['data']['created'] != saved['created']
                or not _integer(saved['rev']) or type(saved['local_unknown']) is not int
                or saved['local_unknown'] not in (0, 1) or type(annotations) is not dict
                or set(annotations) != {'warnings', 'opened'} or type(annotations['warnings']) is not list
                or any(type(item) is not str for item in annotations['warnings'])
                or type(annotations['opened']) is not list):
            raise MirrorError('The owner mirror record is unavailable.')
        for item in annotations['opened']:
            if (type(item) is not dict or set(item) != {'at', 'outcome'} or not _time(item['at'])
                    or item['outcome'] not in ('attempted', 'opened')):
                raise MirrorError('The owner mirror annotations are unavailable.')
        saved['local_unknown'] = bool(saved['local_unknown'])
        return saved

    def raw(self, ident):
        with self.lock:
            return self._raw(ident)

    def copy(self, ident, digest=None):
        with self.lock:
            saved = self._raw(ident)
            if saved is None or digest is not None and saved['hash'] != digest:
                return None
            row = copy.deepcopy(saved['data'])
            warnings = []
            for text in [row.get('delivery_warning', ''), *saved['annotations']['warnings']]:
                for line in text.splitlines():
                    if line and line not in warnings:
                        warnings.append(line)
            if warnings:
                row['delivery_warning'] = '\n'.join(warnings)
            row['host_annotations'] = copy.deepcopy(saved['annotations'])
            return row

    def stage(self, identity, row, *, state='admitting', rev=0, proof=None):
        """Participate in the caller's host transaction, without committing it."""
        with self.lock:
            if not self.conn.in_transaction:
                raise MirrorError('Staging requires the caller\'s host transaction.')
            _key(identity.id, identity.digest)
            if type(state) is not str or state not in _STATES or not _integer(rev) or not _time(identity.created):
                raise MirrorError('Invalid staged owner copy.')
            value = _row(row, identity.id)
            if not _same_identity(identity.row, value) or value['created'] != identity.created:
                raise MirrorError('The staged record does not match its admission.')
            previous = self._raw(identity.id)
            if previous is not None:
                if previous['hash'] != identity.digest or previous['created'] != identity.created:
                    raise MirrorError('The owner copy belongs to another admission.')
                return False
            value['state'] = state
            expiry = identity.created + RETENTION
            self._execute('INSERT INTO owner_copies VALUES (?,?,?,?,?,?,?,?)',
                (identity.id, identity.digest, identity.created, expiry, rev, _json(value),
                 _json(dict(warnings=[], opened=[])), int(state == 'unknown')), proof)
            return True

    def remove(self, ident, digest, proof=None):
        with self.lock:
            if not self.conn.in_transaction:
                raise MirrorError('Removing requires the caller\'s host transaction.')
            _key(ident, digest)
            return self._execute('DELETE FROM owner_copies WHERE id=? AND hash=?', (ident, digest), proof).rowcount == 1

    def _prune(self, now, proof=None):
        return self._execute('DELETE FROM owner_copies WHERE expiry<=?', (now,), proof).rowcount

    def prune(self, now):
        """Apply only local retention, using the host's own writer if supplied."""
        if not _time(now):
            raise MirrorError('Invalid mirror time.')
        with self._writer() as proof:
            return self._prune(now, proof)

    def retained_keys(self, now):
        if not _time(now):
            raise MirrorError('Invalid mirror time.')
        with self.lock:
            keys = self.conn.execute('SELECT id,hash FROM owner_copies WHERE expiry>? ORDER BY id LIMIT ?',
                                     (now, MAX_RETAINED + 1)).fetchall()
            if len(keys) > MAX_RETAINED:
                raise MirrorError('Owner mirror retention exceeds its bound.')
            for ident, digest in keys:
                _key(ident, digest)
            return keys

    def _cursor(self):
        rows = self.conn.execute('SELECT singleton,cursor FROM owner_mirror_cursor').fetchall()
        if len(rows) != 1 or rows[0][0] != 1 or not _integer(rows[0][1]):
            raise MirrorError('The owner mirror cursor is unavailable.')
        return rows[0][1]

    @staticmethod
    def _record(record):
        fields = {'request_id', 'hash', 'rev', 'kind', 'row'}
        if type(record) is dict and record.get('kind') == 'invalid':
            fields |= {'reason'}
        if (type(record) is not dict or set(record) not in (fields, fields | {'seq'})
                or not _integer(record.get('rev'), 1) or record.get('kind') not in ('update', 'delete', 'invalid')):
            raise MirrorError('Invalid bridge mirror change.')
        _key(record['request_id'], record['hash'])
        if 'seq' in record and not _integer(record['seq'], 1):
            raise MirrorError('Invalid bridge mirror sequence.')
        if record['kind'] == 'invalid' and (record['row'] is not None or record['reason'] != 'invalid_record'):
            raise MirrorError('Invalid bridge mirror diagnostic.')
        return record

    def apply_record(self, incoming, now, proof=None):
        """Apply one bound record inside the caller's existing host writer."""
        if not _time(now):
            raise MirrorError('Invalid mirror time.')
        with self.lock:
            if not self.conn.in_transaction:
                raise MirrorError('Applying a record requires the caller\'s host transaction.')
            record = self._record(incoming)
            saved = self._raw(record['request_id'])
            if saved is not None and saved['hash'] != record['hash']:
                raise MirrorError('The bridge change belongs to another admission.')
            if record['kind'] == 'invalid':
                raise InvalidMirrorRecord(record)
            if record['kind'] == 'delete':
                if record['row'] is not None:
                    raise InvalidMirrorRecord(record)
            else:
                try:
                    record = dict(record, row=_row(record['row'], record['request_id']))
                except MirrorError:
                    raise InvalidMirrorRecord(record) from None
            if saved is None:
                return False  # No remote update may recreate a removed local copy.
            if saved['expiry'] <= now:
                self.remove(saved['id'], saved['hash'], proof)
                return False
            if (record['rev'] < saved['rev']
                    or record['rev'] == saved['rev'] and not saved['local_unknown']):
                return False
            if record['kind'] == 'update':
                if not _same_identity(saved['data'], record['row']):
                    raise InvalidMirrorRecord(record)
                data = _json(record['row'])
            else:
                # Bridge retention does not shorten the owner's local retention.
                data = _json(saved['data'])
            self._execute('UPDATE owner_copies SET rev=?,data=?,local_unknown=0 WHERE id=? AND hash=?',
                          (record['rev'], data, saved['id'], saved['hash']), proof)
            return True

    def _apply_records(self, records, now, proof=None):
        self._prune(now, proof)
        bad = []
        for incoming in records:
            try:
                self.apply_record(incoming, now, proof)
            except InvalidMirrorRecord as error:
                bad.append(error.descriptor)
        return bad

    def mark_unknown(self, ident, digest, reason, proof=None):
        if type(reason) is not str or not reason.strip() or len(reason) > 500:
            raise MirrorError('Invalid local uncertainty reason.')
        with self.lock:
            if not self.conn.in_transaction:
                raise MirrorError('Recording uncertainty requires the caller\'s host transaction.')
            saved = self._raw(ident)
            if saved is None or saved['hash'] != digest:
                raise MirrorError('The local uncertainty has no matching admission.')
            data = dict(saved['data'], state='unknown', error=reason)
            self._execute('UPDATE owner_copies SET data=?,local_unknown=1 WHERE id=? AND hash=?',
                          (_json(data), ident, digest), proof)

    @staticmethod
    def _batch(batch):
        if (type(batch) is not dict or set(batch) != {'changes', 'cursor', 'gap'}
                or type(batch['gap']) is not bool or not _integer(batch['cursor'])
                or type(batch['changes']) is not list or len(batch['changes']) > MAX_PAGE):
            raise MirrorError('Invalid owner mirror batch.')
        previous = 0
        for item in batch['changes']:
            HostMirror._record(item)
            if 'seq' not in item or not previous < item['seq'] <= batch['cursor']:
                raise MirrorError('Invalid owner mirror batch order.')
            previous = item['seq']
        return copy.deepcopy(batch)

    def apply(self, batch, now):
        """Commit delivery revisions and their consumed cursor together."""
        if not _time(now):
            raise MirrorError('Invalid mirror time.')
        batch = self._batch(batch)
        if batch['gap']:
            raise MirrorError('A cursor gap requires a full retained reread.')
        with self.lock:
            with self._writer() as proof:
                if batch['cursor'] < self._cursor():
                    raise MirrorError('A stale mirror cursor was refused.')
                bad = self._apply_records(batch['changes'], now, proof)
                self._execute('UPDATE owner_mirror_cursor SET cursor=? WHERE singleton=1', (batch['cursor'],), proof)
            self._bad_records = bad
        return batch['cursor']

    def refresh(self, bridge, now, page_size=MAX_PAGE):
        """Read D without an H transaction; gap recovery covers every retained copy.

        Both mutexes must be re-entrant. H is acquired before D. The captured
        frontier is committed only after all rereads, so updates arriving after
        that frontier remain visible to the next delta even if a page saw them.
        """
        if not _time(now) or type(page_size) is not int or not 1 <= page_size <= MAX_PAGE:
            raise MirrorError('Invalid owner mirror refresh bound.')
        with self.lock, bridge.lock:
            if self.conn.in_transaction:
                raise MirrorError('A mirror refresh cannot borrow a host transaction.')
            cursor = self._cursor()
            batch = self._batch(bridge.changes(cursor, page_size))
            if batch['cursor'] < cursor:
                raise MirrorError('A stale mirror cursor was refused.')
            if not batch['gap']:
                return self.apply(batch, now)
            frontier = batch['cursor']
            keys = self.retained_keys(now)
            records = []
            for start in range(0, len(keys), page_size):
                page = keys[start:start + page_size]
                returned = bridge.records(page)
                if type(returned) is not list or len(returned) != len(page):
                    raise MirrorError('The retained mirror reread is incomplete.')
                for key, record in zip(page, returned):
                    if record is None:
                        continue  # Missing bridge evidence is never a refusal.
                    self._record(record)
                    if (record['request_id'], record['hash']) != tuple(key):
                        raise MirrorError('The retained mirror reread changed identity.')
                    records.append(record)
            with self._writer() as proof:
                if self._cursor() != cursor:
                    raise MirrorError('The owner mirror changed during its reread.')
                bad = self._apply_records(records, now, proof)
                self._execute('UPDATE owner_mirror_cursor SET cursor=? WHERE singleton=1', (frontier,), proof)
            self._bad_records = bad
            return frontier

    def add_warning(self, ident, digest, text):
        if type(text) is not str or not text.strip() or len(text) > 4096:
            raise MirrorError('Invalid local delivery warning.')
        with self._writer() as proof:
            saved = self._raw(ident)
            if saved is None or saved['hash'] != digest:
                raise MirrorError('The local annotation has no matching admission.')
            warnings = saved['annotations']['warnings']
            for line in text.splitlines():
                if line and line not in warnings:
                    warnings.append(line)
            self._execute('UPDATE owner_copies SET annotations=? WHERE id=? AND hash=?',
                          (_json(saved['annotations']), ident, digest), proof)

    def record_opened(self, ident, digest, at, *, outcome='opened'):
        if not _time(at) or outcome not in ('attempted', 'opened'):
            raise MirrorError('Invalid local open receipt.')
        with self._writer() as proof:
            saved = self._raw(ident)
            if saved is None or saved['hash'] != digest:
                raise MirrorError('The local annotation has no matching admission.')
            item = dict(at=at, outcome=outcome)
            if item not in saved['annotations']['opened']:
                saved['annotations']['opened'].append(item)
            self._execute('UPDATE owner_copies SET annotations=? WHERE id=? AND hash=?',
                          (_json(saved['annotations']), ident, digest), proof)
