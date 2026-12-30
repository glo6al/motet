"""Dormant historical move planning for the coordinator's locked snapshot."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import math
import sqlite3

from duplum import move_preflight, namespace, owner_protocol, row_import
from duplum.move_records import (
    MoveBridgeOperations, MoveHostOperations, MoveInspectionOperations, MoveSingleBridgeOperations,
)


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
    _host_ids: frozenset = field(repr=False)
    _inputs: tuple = field(repr=False, compare=False)
    _applied: bool = field(default=False, init=False, repr=False, compare=False)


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


def _carried_ids(db, has_admissions):
    inspection = MoveInspectionOperations(db)
    ids = {ident for table, column in namespace.BRIDGE_COLUMNS
           for ident, in inspection.column_ids(table, column)}
    if has_admissions:
        ids.update(ident for ident, in inspection.owner_admission_ids())
    return ids


def _plan(db, evidence, payload_sql, host_reader, now):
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
    if any(foreign.get(ident) != 'attachment' for ident in facts.protected_ids):
        # A retained H attachment still needs its permanent namespace protection on D.
        raise MoveImportRefused('attachment_namespace_unprepared')
    moved = tuple((row.id, row.kind, row.text) for row in source_rows if row.kind in _MOVED)
    moved_ids = {ident for ident, _, _ in moved}
    if moved_ids & foreign.keys():
        raise MoveImportRefused('foreign_delivery_collision')
    if any('expired_controls.id' in facts.memberships.get(ident, ()) for ident in moved_ids):
        # An ended control wins ahead of a retained delivery. A reservation
        # on that ID would also prevent future updates of the moved row.
        raise MoveImportRefused('ended_delivery_collision')
    carried_ids = _carried_ids(db, has_admissions)
    kept_ids = ((facts.memberships.keys() | {row.id for row in source_rows if row.kind in _KEPT})
                - moved_ids - carried_ids)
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
    add((sorted(carried_ids), sorted((ident, sorted(kinds)) for ident, kinds in facts.memberships.items()), facts[1:4],
         sorted(facts.protected_ids), sorted(foreign.items()), sorted(copies.items()), mirror, cursor, frontier))
    inverse = InverseMap(tuple((ident, kind) for ident, kind, _ in moved),
                         tuple((owner['request_id'], copies.get(owner['request_id'])) for owner in owners),
                         reservations, frontier)
    return ImportPlan(ImportSummary(tuple(sorted(kinds.items())), len(reservations)), inverse,
                      digest.hexdigest(), moved, owners, tuple(sorted(foreign.items())),
                      frozenset(row.id for row in source_rows if row.kind in _KEPT),
                      (db, evidence, payload_sql, host_reader, now))


def plan_import(db, evidence, *, payload_sql, host_reader, now):
    """Classify and bind one read-only import plan to the caller's live window.

    The coordinator owns the snapshot. Public reporting uses only .summary;
    the remaining plan and its fold-back map stay inside the coordinator.
    """
    try:
        if not owner_protocol._timestamp(now):
            raise MoveImportRefused('invalid_time')
        return _plan(db, evidence, payload_sql, host_reader, now)
    except MoveImportRefused:
        raise
    except row_import.ImportRefused as error:
        raise MoveImportRefused(error.reason) from None
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        raise MoveImportRefused('could_not_read') from None


def _display(owner, digest, rev):
    host = owner['host']
    existing = host['copy']
    ident = owner['request_id']
    row = dict(host['retained_row'])
    row.setdefault('author', 'unknown')
    owner_protocol.validate_row(row, ident)
    retention = host['retention']
    created = retention['created']
    if existing is None:
        # Historical requests survive equality. The host prunes at expiry,
        # so use the next representable instant after the inclusive boundary.
        expiry = math.nextafter(created + retention['seconds'], math.inf)
    else:
        expiry = retention['expiry']
        digest, rev = existing['hash'], existing['rev']
    owner_protocol._key((ident, digest))
    if not math.isfinite(expiry) or type(rev) is not int or not 0 <= rev <= 9223372036854775807:
        raise MoveImportRefused('invalid_host_copy')
    notes = host['annotations'] if existing is not None else dict(opened=[], warnings=[])
    return ident, digest, created, expiry, rev, _encoded(row), _encoded(notes), int(row['state'] == 'unknown')


def _binding(owner):
    bridge = owner['bridge']
    historical, admission, identity = bridge['historical_binding'], bridge['admission'], bridge['identity']
    if ((admission is None) != (identity is None)
            or (historical is None) == (admission is None)):
        raise MoveImportRefused('owner_binding_conflict')
    return historical, admission, identity


def _prepared_records(plan):
    copies, historical, original = {}, {}, {}
    for owner in plan._owners:
        ident = owner['request_id']
        binding, admission, identity = _binding(owner)
        if binding is not None:
            record = binding.dump()
            historical[ident] = _encoded(record)
            digest, rev = record['record_hash'], 0
        else:
            original[ident] = tuple(admission[field] for field in _ADMISSION_FIELDS), identity
            digest, rev = admission['hash'], admission['rev']
        copies[ident] = _display(owner, digest, rev)
    return copies, historical, original


def _original_bindings(bridge):
    return {row[0]: tuple(row) for row in bridge.admissions()}, dict(bridge.identities())


@contextmanager
def _import_writes(bridge):
    bridge.hold_writes()
    try:
        yield
        bridge.keep_writes()
    except BaseException:
        # A transaction-ending SQLite error may already have discarded the savepoint.
        if bridge.transaction_active():
            bridge.undo_writes()
            bridge.keep_writes()
        raise


def apply_import(db, plan):
    """Write only inside the caller's attached writer. The caller rolls back on failure."""
    bridge = MoveBridgeOperations(db)
    if not bridge.transaction_active():
        raise MoveImportRefused('writer_required')
    original, evidence, projection, reader, now = plan._inputs
    if db is not original or plan._applied:
        raise MoveImportRefused('plan_unavailable')
    try:
        host = MoveHostOperations(db)
        if dict(host.mirror_schema()) != host.MIRROR_SCHEMA:
            raise MoveImportRefused('host_mirror_unprepared')
        for owner in plan._owners:
            _binding(owner)
        current = plan_import(db, evidence, payload_sql=projection, host_reader=reader, now=now)
        if current._digest != plan._digest:
            raise MoveImportRefused('source_changed')
        if bridge.requests().fetchone() or bridge.historical().fetchone():
            raise MoveImportRefused('target_already_populated')
        if dict(bridge.foreign_ids()) != dict(current._foreign):
            raise MoveImportRefused('target_namespace_changed')
        copies, historical, originals = _prepared_records(current)
        admissions, identities = _original_bindings(bridge)
        missing = set()
        for ident, _, _ in current._rows:
            carried = admissions.get(ident), identities.get(ident)
            if carried == (None, None) and ident in originals:
                missing.add(ident)
            elif carried != originals.get(ident, (None, None)):
                raise MoveImportRefused('owner_binding_conflict')
        active_copies = {saved[0] for saved in host.copies() if saved[3] > now}
        active_copies.difference_update(copies)
        active_copies.update(ident for ident, saved in copies.items() if saved[3] > now)
        if len(active_copies) > host.MAX_DISPLAY_COPIES:
            raise MoveImportRefused('host_mirror_capacity')
        with _import_writes(bridge):
            for ident, _, _ in current._rows:
                if bridge.copy_request(ident).rowcount != 1:
                    raise MoveImportRefused('source_changed')
                if ident in historical:
                    bridge.write_historical(ident, historical[ident])
                if ident in missing:
                    bridge.write_imported_admission(ident)
                    bridge.write_imported_identity(ident)
                if ident in copies:
                    host.write_copy(copies[ident])
                if host.delete_moved(ident).rowcount != 1:
                    raise MoveImportRefused('source_changed')
            for ident in current.inverse.reservations:
                bridge.reserve_host_id(ident)
            bridge.clear_frontier()
            frontier = current.inverse.frontier
            if frontier is not None:
                bridge.write_frontier(frontier)
            host.write_cursor(frontier if frontier is not None else 0)
    except (sqlite3.Error, owner_protocol.ProtocolError, owner_protocol.RecordError, UnicodeError, OverflowError):
        raise MoveImportRefused('could_not_apply') from None
    object.__setattr__(plan, '_applied', True)


def verify_import(db, plan):
    """Read back both partitions before the coordinator marks the move complete."""
    if (db is not plan._inputs[0] or not plan._applied
            or not move_preflight._valid(db, plan._inputs[1])):
        raise MoveImportRefused('plan_unavailable')
    host, bridge = MoveHostOperations(db), MoveBridgeOperations(db)
    try:
        copies, historical, originals = _prepared_records(plan)
        admissions, identities = _original_bindings(bridge)
        expected_requests = {ident: text for ident, _, text in plan._rows}
        expected_foreign = dict(plan._foreign)
        expected_foreign.update((ident, 'host_kept') for ident in plan.inverse.reservations)
        frontier = plan.inverse.frontier
        cursor = frontier if frontier is not None else 0
        actual_copies = {saved[0]: tuple(saved) for saved in host.copies() if saved[0] in copies}
        if (dict(bridge.requests()) != expected_requests
                or dict(bridge.historical()) != historical
                or any((admissions.get(ident), identities.get(ident)) != originals.get(ident, (None, None))
                       for ident in expected_requests)
                or {ident for ident, in host.request_ids()} != plan._host_ids
                or actual_copies != copies
                or dict(bridge.foreign_ids()) != expected_foreign
                or list(bridge.frontier()) != ([] if frontier is None else [(frontier,)])
                or list(host.mirror_cursor()) != [(1, cursor)]):
            raise MoveImportRefused('verification_failed')
    except sqlite3.Error:
        raise MoveImportRefused('verification_failed') from None
    return plan.summary


def _require_source(db, plan):
    source, evidence, _, _, _ = plan._inputs
    if (db is not source or not MoveBridgeOperations(db).transaction_active()
            or not move_preflight._valid(db, evidence)):
        raise MoveImportRefused('plan_unavailable')


def _request_row(host, ident, text, refusal):
    row = host.request_row(ident)
    if row is None or tuple(row[1:]) != (ident, text):
        raise MoveImportRefused(refusal)
    return tuple(row)


def apply_import_d(db_d, h_read, plan):
    """Build only D from the held read snapshot on H."""
    bridge = MoveSingleBridgeOperations(db_d)
    if not bridge.transaction_active():
        raise MoveImportRefused('writer_required')
    _require_source(h_read, plan)
    if h_read is db_d or getattr(plan, '_applied_d', False):
        raise MoveImportRefused('plan_unavailable')
    _, evidence, projection, reader, now = plan._inputs
    host = MoveHostOperations(h_read)
    try:
        for owner in plan._owners:
            _binding(owner)
        current = plan_import(h_read, evidence, payload_sql=projection, host_reader=reader, now=now)
        if current._digest != plan._digest:
            raise MoveImportRefused('source_changed')
        if bridge.requests().fetchone() or bridge.historical().fetchone():
            raise MoveImportRefused('target_already_populated')
        if dict(bridge.foreign_ids()) != dict(plan._foreign):
            raise MoveImportRefused('target_namespace_changed')
        _, historical, originals = _prepared_records(plan)
        admissions, identities = _original_bindings(bridge)
        missing = set()
        for ident, _, _ in plan._rows:
            carried = admissions.get(ident), identities.get(ident)
            if carried == (None, None) and ident in originals:
                missing.add(ident)
            elif carried != originals.get(ident, (None, None)):
                raise MoveImportRefused('owner_binding_conflict')
        with _import_writes(bridge):
            for ident, _, text in plan._rows:
                bridge.insert_request_row(_request_row(host, ident, text, 'source_changed'))
                if ident in historical:
                    bridge.write_historical(ident, historical[ident])
                if ident in missing:
                    admission = host.original_admission_row(ident)
                    identity = host.original_identity_row(ident)
                    if admission is None or identity is None:
                        raise MoveImportRefused('source_changed')
                    bridge.insert_admission_row(admission)
                    bridge.insert_identity_row(identity)
            for ident in plan.inverse.reservations:
                bridge.reserve_host_id(ident)
            bridge.clear_frontier()
            if plan.inverse.frontier is not None:
                bridge.write_frontier(plan.inverse.frontier)
    except (sqlite3.Error, owner_protocol.ProtocolError, owner_protocol.RecordError, UnicodeError, OverflowError):
        raise MoveImportRefused('could_not_apply') from None
    object.__setattr__(plan, '_applied_d', True)


def verify_import_d(d_read, plan):
    """Check D against the H snapshot that issued the supplied plan."""
    h_source = plan._inputs[0]
    _require_source(h_source, plan)
    if d_read is h_source:
        raise MoveImportRefused('plan_unavailable')
    host, bridge = MoveHostOperations(h_source), MoveSingleBridgeOperations(d_read)
    try:
        _, historical, originals = _prepared_records(plan)
        admissions, identities = _original_bindings(bridge)
        expected = {_request_row(host, ident, text, 'verification_failed') for ident, _, text in plan._rows}
        foreign = dict(plan._foreign)
        foreign.update((ident, 'host_kept') for ident in plan.inverse.reservations)
        frontier = plan.inverse.frontier
        if (set(map(tuple, bridge.requests())) != expected or dict(bridge.historical()) != historical
                or any((admissions.get(ident), identities.get(ident)) != originals.get(ident, (None, None))
                       for _, ident, _ in expected)
                or dict(bridge.foreign_ids()) != foreign
                or list(bridge.frontier()) != ([] if frontier is None else [(frontier,)])):
            raise MoveImportRefused('verification_failed')
    except (sqlite3.Error, owner_protocol.ProtocolError, owner_protocol.RecordError, UnicodeError, OverflowError):
        raise MoveImportRefused('verification_failed') from None
    return plan.summary


def apply_import_h(db_h, d_read, plan, *, expected_digest):
    """Remove only H's moved requests after checking their copy on D."""
    boundary = MoveBridgeOperations(db_h)
    if not boundary.transaction_active():
        raise MoveImportRefused('writer_required')
    _require_source(db_h, plan)
    if db_h is d_read or getattr(plan, '_applied_h', False):
        raise MoveImportRefused('plan_unavailable')
    if plan._digest != expected_digest:
        raise MoveImportRefused('source_changed')
    host = MoveHostOperations(db_h)
    try:
        if dict(host.mirror_schema()) != host.MIRROR_SCHEMA:
            raise MoveImportRefused('host_mirror_unprepared')
        copies, _, _ = _prepared_records(plan)
        now = plan._inputs[4]
        active = {saved[0] for saved in host.copies() if saved[3] > now}
        active.difference_update(copies)
        active.update(ident for ident, saved in copies.items() if saved[3] > now)
        if len(active) > host.MAX_DISPLAY_COPIES:
            raise MoveImportRefused('host_mirror_capacity')
        verify_import_d(d_read, plan)
        with _import_writes(boundary):
            for ident, _, _ in plan._rows:
                if ident in copies:
                    host.write_copy(copies[ident])
                if host.delete_moved(ident).rowcount != 1:
                    raise MoveImportRefused('source_changed')
            host.write_cursor(plan.inverse.frontier or 0)
    except (sqlite3.Error, owner_protocol.ProtocolError, owner_protocol.RecordError, UnicodeError, OverflowError):
        raise MoveImportRefused('could_not_apply') from None
    object.__setattr__(plan, '_applied_h', True)


def verify_import_h(db_h, plan):
    """Check the H-only removal and mirror writes before the caller commits."""
    _require_source(db_h, plan)
    if not getattr(plan, '_applied_h', False):
        raise MoveImportRefused('plan_unavailable')
    host = MoveHostOperations(db_h)
    try:
        copies, _, _ = _prepared_records(plan)
        actual = {saved[0]: tuple(saved) for saved in host.copies() if saved[0] in copies}
        if ({ident for ident, in host.request_ids()} != plan._host_ids or actual != copies
                or list(host.mirror_cursor()) != [(1, plan.inverse.frontier or 0)]):
            raise MoveImportRefused('verification_failed')
    except (sqlite3.Error, owner_protocol.ProtocolError, owner_protocol.RecordError, UnicodeError, OverflowError):
        raise MoveImportRefused('verification_failed') from None
    return plan.summary
