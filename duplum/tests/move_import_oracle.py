"""Test-only copy of the attached importer reviewed at c38a195.

Keep the old two-file statements and their checks fixed so the one-file move
can be compared with the prior writes. The two paths share the plan and its
inspection evidence; they apply and verify it independently.
"""
from contextlib import contextmanager
import json
import math
import sqlite3

from duplum import move_preflight, owner_protocol
from duplum.move_import import MoveImportRefused, plan_import


_ADMISSION_FIELDS = ('id', 'hash', 'outcome', 'at', 'rev')


class MoveHostOperations:
    __slots__ = ('db',)

    MIRROR_SCHEMA = {
        'owner_copies': 'CREATE TABLE owner_copies (id TEXT PRIMARY KEY, hash TEXT NOT NULL, '
            'created REAL NOT NULL, expiry REAL NOT NULL, rev INTEGER NOT NULL, data TEXT NOT NULL, '
            'annotations TEXT NOT NULL, local_unknown INTEGER NOT NULL CHECK(local_unknown IN (0,1)))',
        'owner_mirror_cursor': 'CREATE TABLE owner_mirror_cursor (singleton INTEGER PRIMARY KEY '
            'CHECK(singleton=1), cursor INTEGER NOT NULL)',
        'owner_mirror_reports': 'CREATE TABLE owner_mirror_reports (id TEXT NOT NULL, hash TEXT NOT NULL, '
            'rev INTEGER NOT NULL, reason TEXT NOT NULL, first_at REAL NOT NULL, expiry REAL NOT NULL, '
            'PRIMARY KEY(id,hash,rev,reason))',
    }

    MAX_DISPLAY_COPIES = 256

    def __init__(self, db):
        self.db = db

    def mirror_schema(self):
        return self.db.execute("SELECT name,sql FROM main.sqlite_master WHERE type='table' "
                               "AND name IN ('owner_copies','owner_mirror_cursor','owner_mirror_reports')")

    def copies(self):
        return self.db.execute('SELECT id,hash,created,expiry,rev,data,annotations,local_unknown '
                               'FROM main.owner_copies')

    def mirror_cursor(self):
        return self.db.execute('SELECT singleton,cursor FROM main.owner_mirror_cursor')

    def request_ids(self):
        return self.db.execute('SELECT id FROM main.requests')

    def delete_moved(self, ident):
        return self.db.execute('DELETE FROM main.requests WHERE id=?', (ident,))

    def write_copy(self, values):
        return self.db.execute('INSERT INTO main.owner_copies VALUES (?,?,?,?,?,?,?,?) '
                               'ON CONFLICT(id) DO UPDATE SET hash=excluded.hash,created=excluded.created,'
                               'expiry=excluded.expiry,rev=excluded.rev,data=excluded.data,'
                               'annotations=excluded.annotations,local_unknown=excluded.local_unknown', values)

    def write_cursor(self, frontier):
        return self.db.execute('INSERT INTO main.owner_mirror_cursor VALUES (1,?) '
                               'ON CONFLICT(singleton) DO UPDATE SET cursor=excluded.cursor', (frontier,))


class MoveBridgeOperations:
    """Offline statements using the coordinator's explicitly attached partner."""
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def transaction_active(self):
        return self.db.in_transaction

    def hold_writes(self):
        return self.db.execute('SAVEPOINT duplum_move_import')

    def undo_writes(self):
        return self.db.execute('ROLLBACK TO duplum_move_import')

    def keep_writes(self):
        return self.db.execute('RELEASE duplum_move_import')

    def requests(self):
        return self.db.execute('SELECT id,data FROM duplum.requests')

    def historical(self):
        return self.db.execute('SELECT id,record FROM duplum.owner_historical_bindings')

    def admissions(self):
        return self.db.execute('SELECT id,hash,outcome,at,rev FROM duplum.owner_admissions')

    def identities(self):
        return self.db.execute('SELECT id,identity FROM duplum.owner_record_identity')

    def foreign_ids(self):
        return self.db.execute('SELECT id,class FROM duplum.foreign_ids')

    def frontier(self):
        return self.db.execute("SELECT seq FROM duplum.sqlite_sequence WHERE name='owner_changes'")

    def copy_request(self, ident):
        return self.db.execute('INSERT INTO duplum.requests(rowid,id,data) '
                               'SELECT rowid,id,data FROM main.requests WHERE id=?', (ident,))

    def write_historical(self, ident, record):
        return self.db.execute('INSERT INTO duplum.owner_historical_bindings VALUES (?,?)', (ident, record))

    def write_imported_admission(self, ident):
        return self.db.execute('INSERT INTO duplum.owner_admissions(rowid,id,hash,outcome,at,rev) '
                               'SELECT rowid,id,hash,outcome,at,rev FROM main.owner_admissions WHERE id=?', (ident,))

    def write_imported_identity(self, ident):
        return self.db.execute('INSERT INTO duplum.owner_record_identity(rowid,id,identity) '
                               'SELECT rowid,id,identity FROM main.owner_record_identity WHERE id=?', (ident,))

    def reserve_host_id(self, ident):
        return self.db.execute("INSERT INTO duplum.foreign_ids VALUES (?,'host_kept')", (ident,))

    def clear_frontier(self):
        return self.db.execute("DELETE FROM duplum.sqlite_sequence WHERE name='owner_changes'")

    def write_frontier(self, value):
        return self.db.execute("INSERT INTO duplum.sqlite_sequence(name,seq) VALUES ('owner_changes',?)", (value,))


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)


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
