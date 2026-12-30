"""Pure version-2 downgrade archive with independent anchor and coverage checks."""
from dataclasses import dataclass
import hashlib
import json
import math
import uuid

from duplum import historical_binding

RELEASED_COMMIT = '86e51dd266cd477db656cff76f1ff9d74f27d730'
VERSION = 2
ARCHIVE_SQL = ('CREATE TABLE duplum_downgrade_archive (singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
               'body TEXT NOT NULL, seal TEXT NOT NULL)')
ROUTES = ('inserted_expiry_ids', 'preexisting_expiry_ids', 'release_held_expiry_ids', 'native_exempt_ids')
_FIELDS = frozenset(('version', 'released_commit', 'cohort', 'data', 'snapshot_digest', 'ids') + ROUTES)


class ArchiveError(ValueError):
    """The archive's identity or replay protection cannot be established."""


@dataclass(frozen=True)
class SealedArchive:
    body: str
    seal: str
    expiry_inserts: tuple


@dataclass(frozen=True)
class ForwardBindings:
    data: dict
    remove_expiry_ids: tuple


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ArchiveError('Archive content is not finite JSON.') from None


def _digest(data):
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
    try:
        return historical_binding.is_canonical(row[0], record)
    except UnicodeError:
        return False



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


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArchiveError('Repeated archive field.')
        result[key] = value
    return result


def _ids(data):
    return sorted({row[0] for rows in data.values() for row in rows})


def seal_archive(data, cohort, probe_routes, *, expiry_ids, native_ids, live_control_ids):
    """Plan exact archive bytes from completed guard probes and fresh coverage facts.

    Probes belong to the caller and must have ended before this step. A
    native route means the released guard's own refusal was witnessed.
    The caller's writer re-reads expiry, protection and control membership.
    """
    data = _data(data)
    ids = _ids(data)
    if not _text(cohort) or set(probe_routes) != set(ids):
        raise ArchiveError('The archive requires a return cohort and a route for each binding.')

    routes = {field: [] for field in ROUTES}
    inserts = []
    for ident in ids:
        route = probe_routes[ident]
        if route == 'preexisting' and ident in expiry_ids:
            routes['preexisting_expiry_ids'].append(ident)
        elif route == 'insert' and ident not in expiry_ids:
            key = 'release_held_expiry_ids' if ident in live_control_ids else 'inserted_expiry_ids'
            routes[key].append(ident)
            inserts.append(ident)
        elif route == 'native' and ident not in expiry_ids and ident in native_ids:
            routes['native_exempt_ids'].append(ident)
        else:
            raise ArchiveError('A bound ID no longer has its checked coverage route.')
    body = dict(version=VERSION, released_commit=RELEASED_COMMIT, cohort=cohort, data=data,
                snapshot_digest=_digest(data), ids=ids, **routes)
    return SealedArchive(_json(body), _digest(body), tuple(inserts))


def forward_bindings(body_text, seal, expected_anchor, cohort, *,
                     current_bindings, expiry_ids, native_ids):
    """Verify a stored archive and return exact rows and only owned expiry IDs.

    The separate H anchor and its cohort are independent inputs. The caller
    restores inside the move writer and drops the archive after verification.
    """
    if not _hash(seal) or seal != expected_anchor or type(body_text) is not str:
        raise ArchiveError('The archive does not match its independent anchor.')
    try:
        body = json.loads(body_text, object_pairs_hook=_unique)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ArchiveError('The archive cannot be read.') from None
    if (type(body) is not dict or set(body) != _FIELDS or type(body['version']) is not int
            or body['version'] != VERSION or body['released_commit'] != RELEASED_COMMIT
            or not _text(body['cohort']) or body['cohort'] != cohort
            or _json(body) != body_text or _digest(body) != seal):
        raise ArchiveError('The archive does not match its independent anchor and cohort.')
    data = _data(body['data'])
    ids = _ids(data)
    if body['ids'] != ids or body['snapshot_digest'] != _digest(data):
        raise ArchiveError('The archive lost a binding.')
    if any(_data(current_bindings).values()):
        raise ArchiveError('Bindings were written while the records were back.')

    coverage = []
    for field in ROUTES:
        selected = body[field]
        if type(selected) is not list or any(not _uuid(ident) for ident in selected) or selected != sorted(set(selected)):
            raise ArchiveError('Invalid expiry coverage ownership.')
        coverage.extend(selected)
    if sorted(coverage) != ids:
        raise ArchiveError('Every bound ID requires exactly one recorded coverage route.')
    native = set(body['native_exempt_ids'])
    expired = set(coverage) - native
    if not expired <= expiry_ids or not native <= native_ids or native & expiry_ids:
        raise ArchiveError('An archived protection route has changed.')
    return ForwardBindings(data, tuple(body['inserted_expiry_ids']))
