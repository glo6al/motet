"""Fixture-only qualification of a checked ledger archive; not a storage mover."""
from contextlib import contextmanager
import hashlib
import json
import math
import sqlite3
import uuid


RELEASED_COMMIT = '86e51dd266cd477db656cff76f1ff9d74f27d730'
VERSION = 2
TABLE = 'duplum_downgrade_archive'
ARCHIVE_SQL = ('CREATE TABLE duplum_downgrade_archive (singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
               'body TEXT NOT NULL, seal TEXT NOT NULL)')
GUARD_MESSAGE = 'owner request storage protection conflict'
ADMISSION_COLUMNS = ('id', 'hash', 'outcome', 'at', 'rev')
REFUSAL_COLUMNS = ('id', 'hash', 'kind', 'status', 'message', 'at')
HISTORICAL_COLUMNS = ('id', 'record')
# Copied, not imported: the released child has only the released tree on its
# path. The parent suite checks these equal duplum.row_import's constants.
HISTORICAL_TABLE = 'owner_historical_bindings'
HISTORICAL_SQL = ('CREATE TABLE owner_historical_bindings '
                  '(id TEXT PRIMARY KEY NOT NULL, record TEXT NOT NULL)')
HISTORICAL_PROFILE = 'historical-owner-row-v1'
HISTORICAL_HASH_PREFIX = 'duplum-historical-owner-row-v1\0'
HISTORICAL_FIELDS = frozenset(('profile', 'request_id', 'authority', 'stored_text', 'record_hash'))
BINDING_TABLES = ('owner_admissions', 'owner_refusals', HISTORICAL_TABLE)
ROUTES = ('inserted_expiry_ids', 'preexisting_expiry_ids', 'release_held_expiry_ids', 'native_exempt_ids')
_FIELDS = frozenset(('version', 'released_commit', 'cohort', 'data', 'snapshot_digest', 'ids') + ROUTES)


class ArchiveError(ValueError):
    """The fixture cannot establish this archive's integrity, ownership or coverage."""


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ArchiveError('Archive content is not finite JSON.') from None


def digest(data):
    """A canonical corruption seal; the caller retains the expected seal independently."""
    return hashlib.sha256(_json(data).encode('ascii')).hexdigest()


def _uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _hash(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _text(value):
    if type(value) is not str or not value.strip() or '\0' in value:
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeError:
        return False


def _time(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _historical(row):
    """A past-only import record, kept as its exact stored text."""
    if type(row) is not list or len(row) != 2 or not _uuid(row[0]) or type(row[1]) is not str:
        return False
    try:
        record = json.loads(row[1], object_pairs_hook=_unique)
    except (ValueError, TypeError, UnicodeError, RecursionError, ArchiveError):
        return False
    return (type(record) is dict and set(record) == HISTORICAL_FIELDS
            and record['profile'] == HISTORICAL_PROFILE and record['request_id'] == row[0]
            and record['authority'] == 'past-only' and type(record['stored_text']) is str
            and record['record_hash'] == hashlib.sha256(
                (HISTORICAL_HASH_PREFIX + record['stored_text']).encode('utf-8')).hexdigest())


def _identity(row):
    """An admission-time identity companion, kept as its exact stored text."""
    if type(row) is not list or len(row) != 2 or not _uuid(row[0]) or type(row[1]) is not str:
        return False
    try:
        return type(json.loads(row[1], object_pairs_hook=_unique)) is dict
    except (ValueError, TypeError, UnicodeError, RecursionError, ArchiveError):
        return False


def _data(value):
    if type(value) is not dict or set(value) != {'admissions', 'refusals', 'historical', 'identities'}:
        raise ArchiveError('Invalid archive binding tables.')
    admissions, refusals, historical = value['admissions'], value['refusals'], value['historical']
    identities = value['identities']
    if any(type(rows) is not list for rows in (admissions, refusals, historical, identities)):
        raise ArchiveError('Invalid archive binding rows.')
    if (any(not _identity(row) for row in identities) or len({row[0] for row in identities}) != len(identities)
            or identities != sorted(identities, key=lambda row: row[0])):
        raise ArchiveError('Invalid archived identity companion.')
    past = set()
    for row in historical:
        if not _historical(row) or row[0] in past:
            raise ArchiveError('Invalid archived historical binding.')
        past.add(row[0])
    primary, profiles = set(), set()
    for row in admissions:
        if (type(row) is not list or len(row) != 5 or not _uuid(row[0]) or not _hash(row[1])
                or row[2] not in ('accepted', 'refused') or not _time(row[3]) or type(row[4]) is not int
                or not (1 if row[2] == 'accepted' else 0) <= row[4] <= 9223372036854775807
                or row[2] == 'refused' and row[4] != 0 or row[0] in primary):
            raise ArchiveError('Invalid archived admission.')
        primary.add(row[0])
    for row in refusals:
        if (type(row) is not list or len(row) != 6 or not _uuid(row[0]) or not _hash(row[1])
                or row[2] not in ('generic', 'not_submitted') or type(row[3]) is not int
                or not 400 <= row[3] <= 599 or not _text(row[4]) or not _time(row[5])
                or (row[0], row[1]) in profiles):
            raise ArchiveError('Invalid archived refusal.')
        profiles.add((row[0], row[1]))
    if (admissions != sorted(admissions, key=lambda row: row[0])
            or refusals != sorted(refusals, key=lambda row: (row[0], row[1]))
            or historical != sorted(historical, key=lambda row: row[0])):
        raise ArchiveError('Archived bindings are not ordered.')
    for ident, bound_hash, outcome, _, _ in admissions:
        if (outcome == 'refused') != ((ident, bound_hash) in profiles):
            raise ArchiveError('Archived outcome and refusal profile disagree.')
    _json(value)
    return json.loads(_json(value))


@contextmanager
def _transaction(conn, *, write=False):
    if conn.in_transaction:
        raise ArchiveError('Archive qualification requires its own transaction.')
    try:
        conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _has_historical(conn):
    declaration = conn.execute('SELECT type,sql FROM main.sqlite_master WHERE name=?',
                               (HISTORICAL_TABLE,)).fetchone()
    if declaration is not None and declaration != ('table', HISTORICAL_SQL):
        raise ArchiveError('The historical binding table has an unexpected declaration.')
    return declaration is not None


def _read_bindings(conn):
    return _data(dict(
        admissions=[list(row) for row in conn.execute(
            'SELECT id,hash,outcome,at,rev FROM main.owner_admissions ORDER BY id')],
        refusals=[list(row) for row in conn.execute(
            'SELECT id,hash,kind,status,message,at FROM main.owner_refusals ORDER BY id,hash')],
        historical=[list(row) for row in conn.execute(
            'SELECT id,record FROM main.owner_historical_bindings ORDER BY id')]
        if _has_historical(conn) else [],
        identities=[list(row) for row in conn.execute(
            'SELECT id,identity FROM main.owner_record_identity ORDER BY id')]))


EMPTY = dict(admissions=[], refusals=[], historical=[], identities=[])


def bound_ids(data):
    """Every ID in the three binding tables (and their identity companions): the coverage domain."""
    return sorted({row[0] for rows in _data(data).values() for row in rows})


def snapshot(conn):
    """Read both real binding tables in one own snapshot; never prune or truncate them."""
    with _transaction(conn):
        return _read_bindings(conn)


def _expiry(conn, ident):
    return conn.execute('SELECT 1 FROM main.expired_controls WHERE id=?', (ident,)).fetchone() is not None


def _protected(conn, ident, predicate):
    if not callable(predicate) or predicate(conn, ident) is not True:
        raise ArchiveError('The released native guard did not prove this exception.')


def _probe(conn, ident, predicate):
    """Ask the released guard about one ID and write nothing: the attempt is always undone.

    Each probe is its own transaction because the released guard refuses with
    RAISE(ROLLBACK), which ends any transaction around it.
    """
    if conn.in_transaction:
        raise ArchiveError('A probe requires its own transaction.')
    conn.execute('BEGIN IMMEDIATE')
    try:
        existed = _expiry(conn, ident)
        try:
            changed = conn.execute('INSERT OR IGNORE INTO main.expired_controls(id) VALUES (?)', (ident,)).rowcount
        except sqlite3.IntegrityError as error:
            if str(error) != GUARD_MESSAGE:
                raise ArchiveError('An unrelated SQL refusal cannot establish a native exception.') from error
            if conn.in_transaction:
                conn.rollback()
            with _transaction(conn):
                _protected(conn, ident, predicate)
                if _expiry(conn, ident) != existed:
                    raise ArchiveError('The expiry coverage changed during its refusal.')
            return 'preexisting' if existed else 'native'
        if changed not in (0, 1) or bool(changed) == existed:
            raise ArchiveError('The expiry insertion did not establish its ownership.')
        return 'preexisting' if existed else 'insert'
    finally:
        if conn.in_transaction:
            conn.rollback()


def release_held(conn):
    """IDs from which the released version may write an expired entry itself.

    Its only writer of expired_controls is its control retention, which expires
    rows of `controls` (86e51dd, officer_messaging.MessagingStore.submit_control).
    An entry for such an ID may be the release's own after a while, so the
    fold-back never owns it and going forward never removes it.
    """
    if not conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='controls'").fetchone():
        return frozenset()
    return frozenset(row[0] for row in conn.execute('SELECT id FROM main.controls'))


def _archive_exists(conn):
    return conn.execute('SELECT 1 FROM main.sqlite_master WHERE name=?', (TABLE,)).fetchone() is not None


def prepare(conn, data, cohort, released_guard_predicate):
    """Fold back a disposable shared-layout fixture: all of it in one transaction, or nothing.

    The guard is first asked about each ID with nothing kept. Then every entry,
    every ownership mark, the archive and the clearing of the ledger are written
    in one transaction; a stop anywhere leaves the file as it was.
    """
    data = _data(data)
    if not _text(cohort):
        raise ArchiveError('A return cohort is required.')
    if _json(snapshot(conn)) != _json(data) or _archive_exists(conn):
        raise ArchiveError('The fixture bindings changed or an archive already exists.')
    ids = bound_ids(data)
    routes = {ident: _probe(conn, ident, released_guard_predicate) for ident in ids}
    body = dict(version=VERSION, released_commit=RELEASED_COMMIT, cohort=cohort, data=data,
                snapshot_digest=digest(data), ids=ids, **{field: [] for field in ROUTES})
    try:
        with _transaction(conn, write=True):
            if _json(_read_bindings(conn)) != _json(data) or _archive_exists(conn):
                raise ArchiveError('The fixture changed before the archive could be sealed.')
            held = release_held(conn)
            for ident in ids:
                if routes[ident] == 'insert':
                    if conn.execute('INSERT INTO main.expired_controls(id) VALUES (?)', (ident,)).rowcount != 1:
                        raise ArchiveError('The expiry insertion did not establish its ownership.')
                    body['release_held_expiry_ids' if ident in held else 'inserted_expiry_ids'].append(ident)
                elif routes[ident] == 'preexisting':
                    if not _expiry(conn, ident):
                        raise ArchiveError('An earlier expiry entry has gone.')
                    body['preexisting_expiry_ids'].append(ident)
                else:
                    if _expiry(conn, ident):
                        raise ArchiveError('A native exception changed its coverage route.')
                    _protected(conn, ident, released_guard_predicate)
                    body['native_exempt_ids'].append(ident)
            anchor = digest(body)
            conn.execute(ARCHIVE_SQL)
            conn.execute('INSERT INTO main.duplum_downgrade_archive VALUES (1,?,?)', (_json(body), anchor))
            # While back, the bindings live only in the sealed archive. The release
            # never maintains these tables.
            conn.execute('DELETE FROM main.owner_record_identity')
            conn.execute('DELETE FROM main.owner_refusals')
            conn.execute('DELETE FROM main.owner_admissions')
            if _has_historical(conn):
                conn.execute('DELETE FROM main.owner_historical_bindings')
    except sqlite3.IntegrityError:
        raise ArchiveError('The released guard refused an entry during the fold-back; nothing was written.') from None
    return dict(json.loads(_json(body)), anchor=anchor)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArchiveError('Repeated archive field.')
        result[key] = value
    return result


def _read_archive(conn, expected_anchor, cohort, predicate):
    declaration = conn.execute('SELECT type,sql FROM main.sqlite_master WHERE name=?', (TABLE,)).fetchone()
    if declaration != ('table', ARCHIVE_SQL):
        raise ArchiveError('The checked fixture archive is unavailable.')
    rows = conn.execute('SELECT singleton,body,seal FROM main.duplum_downgrade_archive').fetchmany(2)
    if (len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1
            or type(rows[0][1]) is not str or not _hash(rows[0][2]) or not _hash(expected_anchor)):
        raise ArchiveError('Invalid checked fixture archive.')
    try:
        body = json.loads(rows[0][1], object_pairs_hook=_unique)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ArchiveError('Invalid checked fixture archive.') from None
    if (type(body) is not dict or set(body) != _FIELDS or type(body['version']) is not int
            or body['version'] != VERSION or body['released_commit'] != RELEASED_COMMIT
            or not _text(body['cohort']) or body['cohort'] != cohort
            or _json(body) != rows[0][1] or digest(body) != rows[0][2] or rows[0][2] != expected_anchor):
        raise ArchiveError('The fixture archive does not match its independent anchor and cohort.')
    data = _data(body['data'])
    ids = bound_ids(data)
    if body['ids'] != ids or body['snapshot_digest'] != digest(data):
        raise ArchiveError('The fixture archive lost a binding.')
    coverage = []
    for field in ROUTES:
        selected = body[field]
        if type(selected) is not list or any(not _uuid(ident) for ident in selected) or selected != sorted(set(selected)):
            raise ArchiveError('Invalid expiry coverage ownership.')
        coverage.extend(selected)
    if sorted(coverage) != ids:
        raise ArchiveError('Every bound ID requires exactly one recorded coverage route.')
    for ident in body['inserted_expiry_ids'] + body['preexisting_expiry_ids'] + body['release_held_expiry_ids']:
        if not _expiry(conn, ident):
            raise ArchiveError('An archived expiry guard is missing.')
    for ident in body['native_exempt_ids']:
        if _expiry(conn, ident):
            raise ArchiveError('A native exception changed its selected coverage route.')
        _protected(conn, ident, predicate)
    return dict(body, anchor=expected_anchor)


def check(conn, expected_anchor, cohort, *, released_guard_predicate=None):
    """Read-only verification of a folded-back file; nothing is repaired."""
    with _transaction(conn):
        manifest = _read_archive(conn, expected_anchor, cohort, released_guard_predicate)
        if _read_bindings(conn) != EMPTY:
            raise ArchiveError('While back, bindings live only in the sealed archive.')
        return manifest


def restore(conn, expected_anchor, cohort, *, released_guard_predicate=None):
    """Restore fixture binding metadata only; this does not import delivery records."""
    with _transaction(conn, write=True):
        manifest = _read_archive(conn, expected_anchor, cohort, released_guard_predicate)
        data = manifest['data']
        conn.executemany('INSERT INTO main.owner_admissions(id,hash,outcome,at,rev) VALUES (?,?,?,?,?)', data['admissions'])
        conn.executemany('INSERT INTO main.owner_refusals(id,hash,kind,status,message,at) VALUES (?,?,?,?,?,?)', data['refusals'])
        if data['historical']:
            if not _has_historical(conn):
                raise ArchiveError('The historical binding table is missing.')
            # Restored as the same past-only text into its own table, never as an admission.
            conn.executemany('INSERT INTO main.owner_historical_bindings(id,record) VALUES (?,?)', data['historical'])
        conn.executemany('INSERT INTO main.owner_record_identity(id,identity) VALUES (?,?)', data['identities'])
        # Exactly the archived rows and nothing else: a row written meanwhile refuses the move.
        if _json(_read_bindings(conn)) != _json(data):
            raise ArchiveError('Forward restoration did not preserve every binding.')
        # Only the entries this fold-back created; earlier and later ones stay.
        for ident in manifest['inserted_expiry_ids']:
            if conn.execute('DELETE FROM main.expired_controls WHERE id=?', (ident,)).rowcount != 1:
                raise ArchiveError('An owned compatibility entry could not be removed.')
        # Retired with the move, so a later fold-back can archive again.
        conn.execute('DROP TABLE main.duplum_downgrade_archive')
    return manifest
