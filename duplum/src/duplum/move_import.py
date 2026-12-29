"""Dormant historical move planning for the coordinator's locked snapshot."""
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import sqlite3

from duplum import move_preflight, row_import
from duplum.move_records import MoveHostOperations


_MOVED = row_import.OWNER_KINDS | {'peer'}
_KEPT = frozenset(('attachment', 'legacy', 'unsent'))
_ADMISSION_FIELDS = ('id', 'hash', 'outcome', 'at', 'rev')


class MoveImportRefused(ValueError):
    """Only fixed codes and counts may leave the importer in a refusal."""

    def __init__(self, reason, counts=()):
        super().__init__(reason)
        self.reason = reason
        self.counts = counts


@dataclass(frozen=True)
class ImportSummary:
    kinds: tuple
    reservations: int


@dataclass(frozen=True)
class InverseMap:
    requests: tuple = field(repr=False)
    copies: tuple = field(repr=False)
    reservations: tuple = field(repr=False)
    frontier: object


@dataclass(frozen=True)
class ImportPlan:
    summary: ImportSummary
    inverse: InverseMap = field(repr=False)
    _digest: str = field(repr=False)
    _rows: tuple = field(repr=False)
    _owners: tuple = field(repr=False)
    _foreign: tuple = field(repr=False)
    _kept: tuple = field(repr=False)
    _mirror: bool = field(repr=False)
    _inputs: tuple = field(repr=False, compare=False)


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)


def _copy(saved):
    ident, digest, created, expiry, rev, data, notes, unknown = saved
    return dict(id=ident, hash=digest, created=created, expiry=expiry, rev=rev,
                data=json.loads(data), annotations=json.loads(notes), local_unknown=unknown)


def _owner(ops, source, copies, has_admissions):
    ident = source.id
    binding = ops.admission(ident).fetchone() if has_admissions else None
    identity = ops.identity(ident).fetchone() if has_admissions else None
    host_copy = _copy(copies[ident]) if ident in copies else None
    return row_import.plan_owner_import(ident, source.text, payload_state=source.verdict,
                admission=source.admission, binding=dict(zip(_ADMISSION_FIELDS, binding)) if binding else None,
                identity=identity[0] if identity else None, host_copy=host_copy)


def _plan(db, evidence, payload_sql, host_reader):
    quiet, (tables, source_rows, facts) = move_preflight.import_snapshot(
        db, evidence, payload_sql=payload_sql, host_reader=host_reader)
    refused = Counter(row.reason for row in source_rows if row.kind == 'refuse')
    if refused:
        raise MoveImportRefused('classification_refused', tuple(sorted(refused.items())))
    if not quiet.quiet:
        raise MoveImportRefused('not_quiet', quiet.reasons)
    source_rows.sort(key=lambda row: row.id)
    kinds = Counter(row.kind for row in source_rows)
    if set(kinds) - (_MOVED | _KEPT):
        raise MoveImportRefused('unsupported_row_kind')
    ops = MoveHostOperations(db)
    mirror = dict(ops.mirror_schema())
    if mirror and mirror != ops.MIRROR_SCHEMA:
        raise MoveImportRefused('host_mirror_schema')
    copies = {saved[0]: tuple(saved) for saved in ops.copies()} if mirror else {}
    cursor = tuple(map(tuple, ops.mirror_cursor())) if mirror else ()
    if cursor and (len(cursor) != 1 or cursor[0][0] != 1 or type(cursor[0][1]) is not int or cursor[0][1] < 0):
        raise MoveImportRefused('host_mirror_cursor')
    has_admissions = 'owner_admissions' in tables
    counter = tuple(map(tuple, ops.frontier())) if has_admissions else ()
    if counter and (len(counter) != 1 or type(counter[0][0]) is not int or counter[0][0] < 0):
        raise MoveImportRefused('owner_change_frontier')
    frontier = counter[0][0] if counter else None
    foreign = dict(ops.foreign_ids())
    moved = tuple((row.id, row.kind, row.text) for row in source_rows if row.kind in _MOVED)
    moved_ids = {ident for ident, _, _ in moved}
    if moved_ids & foreign.keys():
        raise MoveImportRefused('foreign_delivery_collision')
    kept_ids = ((facts.memberships.keys() | {row.id for row in source_rows if row.kind in _KEPT})
                - moved_ids)
    reservations = tuple(sorted(kept_ids - foreign.keys()))
    owners = tuple(_owner(ops, row, copies, has_admissions) for row in source_rows if row.kind in row_import.OWNER_KINDS)
    digest = hashlib.sha256()
    # Length-delimited JSON lines hash the observed text and policy facts, never a protected body.
    def add(value):
        digest.update(_encoded(value).encode('ascii'))
        digest.update(b'\n')

    for row in source_rows:
        add((row.id, row.kind, row.text, row.verdict, row.admission))
    for owner in owners:
        bridge = owner['bridge']
        add((bridge['admission'], bridge['identity']))
    add((sorted((ident, sorted(kinds)) for ident, kinds in facts.memberships.items()), facts[1:4],
         sorted(facts.protected_ids), sorted(foreign.items()), sorted(copies.items()), mirror, cursor, frontier))
    inverse = InverseMap(tuple((ident, kind) for ident, kind, _ in moved),
                         tuple((owner['request_id'], copies.get(owner['request_id'])) for owner in owners),
                         reservations, frontier)
    return ImportPlan(ImportSummary(tuple(sorted(kinds.items())), len(reservations)), inverse,
                      digest.hexdigest(), moved, owners, tuple(sorted(foreign.items())),
                      tuple(sorted(kept_ids)), bool(mirror), (db, evidence, payload_sql, host_reader))


def plan_import(db, evidence, *, payload_sql, host_reader):
    """Classify and bind one read-only import plan to the caller's live window.

    The coordinator owns the snapshot. Public reporting uses only .summary;
    the remaining plan and its fold-back map stay inside the coordinator.
    """
    try:
        return _plan(db, evidence, payload_sql, host_reader)
    except MoveImportRefused:
        raise
    except row_import.ImportRefused as error:
        raise MoveImportRefused(error.reason) from None
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        raise MoveImportRefused('could_not_read') from None
