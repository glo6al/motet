"""Dormant participants for the one-file records move."""
from contextlib import closing, contextmanager, nullcontext
from itertools import zip_longest
import json
import logging
import os
import re
import secrets
import sqlite3
from threading import RLock
import traceback

from duplum import (move_digest, move_import, move_journals, move_preflight, move_stop, move_storage,
                    private_storage, split_guards, storage)
from duplum.move_result import BackupRefused, MoveResult, result_for
from duplum.protection import HostProtectionOperation


_LOG = logging.getLogger(__name__)

_WHOLE_TABLES = frozenset(name for name, rule in storage.TABLE_MAP.items() if rule.transfer == 'whole')


class MoveCoordinatorOperations:
    """SQL on one of the coordinator's pinned connections, never a second file."""

    def __init__(self, db):
        self.db = db

    def columns(self, table):
        with_columns = self.db.execute('SELECT * FROM main.' + table + ' LIMIT 0')
        try:
            return [column[0] for column in with_columns.description]
        finally:
            with_columns.close()

    def rows(self, table, rowid, columns):
        projection = ', '.join((rowid, *map(move_digest._select_value, columns)))
        return self.db.execute(f'SELECT {projection} FROM main.{table} ORDER BY {rowid}')

    def install_declaration(self, sql):
        self.db.execute(sql).close()

    def insert_whole_row(self, table, rowid, columns, row):
        fields = ', '.join((rowid, *columns))
        cell_types = row[1::2]
        parameters = ', '.join(('?', *('CAST(? AS TEXT)' if kind == b'text' else '?' for kind in cell_types)))
        self.db.execute(f'INSERT INTO main.{table} ({fields}) VALUES ({parameters})',
                        (row[0], *row[2::2])).close()

    def remove_moved_table(self, name):
        self.db.execute('DROP TABLE main.' + move_digest._identifier(name)).close()

    def save_partner_digest(self, digest):
        self.db.execute('INSERT INTO duplum_partner_digest VALUES (?,?,?)', digest).close()

    def saved_partner_digest(self):
        return self.db.execute('SELECT digest,tables,rows FROM main.duplum_partner_digest').fetchmany(2)

    def write_host_marker(self, origin):
        header = storage.encode_host_marker(origin, storage.CURRENT_READER, 'split')
        for name, value in header.items():
            self.db.execute(f'PRAGMA main.{name}={value}').close()

    def finish_partner_marker(self):
        self.db.execute("UPDATE main.duplum_meta SET state='split' WHERE id=1").close()

    def commit_move(self):
        self.db.commit()


def _refuse(kind):
    raise storage.StorageError(kind, 'Duplum could not complete the records move safely.')


def _copy_whole_table(source, target, table):
    quoted_table = move_digest._identifier(table)
    names = source.columns(quoted_table)
    present = {name.casefold() for name in names}
    rowid = next((alias for alias in ('rowid', '_rowid_', 'oid') if alias not in present), None)
    if rowid is None:
        _refuse('unrecognised')
    columns = tuple(map(move_digest._identifier, names))
    with closing(source.rows(quoted_table, rowid, columns)) as rows:
        for row in rows:
            target.insert_whole_row(quoted_table, rowid, columns, row)
    with closing(source.rows(quoted_table, rowid, columns)) as expected, \
            closing(target.rows(quoted_table, rowid, columns)) as actual:
        if any(before != after for before, after in zip_longest(expected, actual)):
            _refuse('waits')


def _copy_whole_schema(h_read, db_d, host_rows):
    tables = {name: sql for kind, name, _, sql in host_rows if kind == 'table'}
    indexes = {name: (table, sql) for kind, name, table, sql in host_rows if kind == 'index'}
    source, target = MoveCoordinatorOperations(h_read), MoveCoordinatorOperations(db_d)
    for table in sorted(storage.SPLIT_BRIDGE_TABLES - storage.BORN_TABLE_SQL.keys() - {'sqlite_sequence'}):
        if not tables.get(table):
            _refuse('unrecognised')
        target.install_declaration(tables[table])
    for name, rule in sorted(storage.INDEX_MAP.items()):
        if rule.creation == 'explicit' and rule.table in storage.SPLIT_BRIDGE_TABLES:
            actual_table, sql = indexes.get(name, (None, None))
            if actual_table != rule.table or not sql:
                _refuse('unrecognised')
            target.install_declaration(sql)
    for name in sorted(_WHOLE_TABLES & tables.keys()):
        _copy_whole_table(source, target, name)


@contextmanager
def _evidence(db, stopped_producers):
    lock = RLock()
    with move_preflight._registered_store(db, lock, lambda: (db, lock)):
        with move_preflight.inspection_window(db, lock, stopped_producers) as evidence:
            yield evidence


def _plan(db, evidence, inputs):
    projection = inputs.payload_sql
    if not isinstance(projection, HostProtectionOperation):
        projection = projection(db)
    return move_import.plan_import(db, evidence, payload_sql=projection,
                                   host_reader=lambda kinds: inputs.host_reader(db, kinds), now=inputs.now)


def _build_partner(scope, backup, inputs, reader):
    with move_storage.open_partner_builder(scope, backup, reader=reader) as (db_d, h_read):
        move_stop.reached('build_started')
        with _evidence(h_read, nullcontext()) as evidence:
            host_rows = list(move_storage.MoveOperations(h_read).main_schema())
            _copy_whole_schema(h_read, db_d, host_rows)
            move_stop.reached('build_copied')
            plan = _plan(h_read, evidence, inputs)
            move_import.apply_import_d(db_d, h_read, plan)
            move_stop.reached('build_imported')
            installed = {name for kind, name, _, _ in move_storage.MoveOperations(db_d).main_schema()
                         if kind == 'trigger'}
            target = MoveCoordinatorOperations(db_d)
            for name, sql in split_guards.bridge_trigger_definitions(db_d).items():
                if name not in installed:
                    target.install_declaration(sql)
            move_import.verify_import_d(db_d, plan)
            if storage.check_split_schema(db_d, 'main', host_rows=host_rows) is not None:
                _refuse('unrecognised')
            if move_storage.MoveOperations(db_d).partner_integrity().fetchall() != [('ok',)]:
                _refuse('waits')
            digest = move_digest.digest_d(db_d)
            move_stop.reached('build_verified')
            target.commit_move()
            move_stop.reached('build_committed')
    return plan, digest


_INFO_FILE = 'duplum-move.json'
_BACKUP_NAME = re.compile(r'[0-9]{8}T[0-9]{6}Z-pre-move-[0-9a-f]{8}', re.ASCII)


class _SwitchCommitFailed(Exception):
    """Only a raised switch COMMIT calls for another recovery while locked."""


def _write_move_info(scope, origin, basename, frontier):
    move_stop.reached('info_started')
    record = dict(version=1, origin=origin, backup=basename, owner_changes_frontier=frontier)
    raw = (json.dumps(record, ensure_ascii=True, sort_keys=True) + '\n').encode('ascii')
    folder = scope.host
    temporary = '.' + _INFO_FILE + '-' + secrets.token_hex(12)
    fd = folder.create(temporary)
    identity = private_storage.file_identity(fd)[:2]
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(raw)
            output.flush()
            private_storage.full_flush(output.fileno())
        move_stop.reached('info_flushed')
        private_storage.replace_child(folder, temporary, folder, _INFO_FILE)
        move_stop.reached('info_renamed')
        private_storage.folder_barrier(folder, scope.host_database_fd)
        move_stop.reached('info_synced')
    finally:
        folder.remove(temporary, lambda other: private_storage.file_identity(other)[:2] == identity)


def _moved_catalogue(db):
    rows = list(move_storage.MoveOperations(db).main_schema())
    for kind, name, table, _ in rows:
        if table not in _WHOLE_TABLES:
            continue
        if ((kind == 'index' and (name not in storage.INDEX_MAP or storage.INDEX_MAP[name].table != table))
                or (kind == 'trigger' and (name not in storage.TRIGGER_MAP or storage.TRIGGER_MAP[name].table != table))):
            _refuse('waits')
    return {name: sql for kind, name, _, sql in rows if kind == 'table'}


def _read_saved_digest(db):
    declaration = next((sql for kind, name, _, sql in move_storage.MoveOperations(db).main_schema()
                        if kind == 'table' and name == storage.PARTNER_DIGEST_TABLE), None)
    if declaration != storage.PARTNER_DIGEST_SQL:
        _refuse('layout_unplaced')
    rows = MoveCoordinatorOperations(db).saved_partner_digest()
    if len(rows) != 1:
        _refuse('layout_unplaced')
    return rows[0]


def _verify_switched_host(db, inputs, origin, digest, reader):
    if _read_saved_digest(db) != digest:
        _refuse('waits')
    tables = _moved_catalogue(db)
    if (any(tables.get(name) != sql for name, sql in storage.TOMBSTONES.items())
            or (tables.keys() & (_WHOLE_TABLES - storage.TOMBSTONES.keys()))):
        _refuse('waits')
    if not inputs.check_host_guards(db):
        _refuse('waits')
    header = storage.encode_host_marker(origin, storage.CURRENT_READER, 'split')
    ops = storage.StorageOperations(db)
    if (storage.read_host_marker(db, reader) != storage._decode_host(
            header['application_id'], header['user_version'], reader)
            or ops.host_application_id().fetchone() != (header['application_id'],)
            or ops.host_user_version().fetchone() != (header['user_version'],)):
        _refuse('waits')


def _switch_host(scope, backup, inputs, prior_digest, digest, origin, reader):
    with move_storage.open_host_switch(scope, backup, reader=reader) as (db_h, d_read):
        move_stop.reached('switch_started')
        with _evidence(db_h, nullcontext()) as evidence:
            plan = _plan(db_h, evidence, inputs)
            if move_digest.digest_d(d_read) != digest:
                _refuse('waits')
            tables = _moved_catalogue(db_h)
            inputs.drop_host_guards(db_h)
            inputs.prepare_host_mirror(db_h)
            move_import.apply_import_h(db_h, d_read, plan, expected_digest=prior_digest)
            ops = MoveCoordinatorOperations(db_h)
            for name in sorted(_WHOLE_TABLES & tables.keys()):
                ops.remove_moved_table(name)
            for sql in storage.TOMBSTONES.values():
                ops.install_declaration(sql)
            ops.install_declaration(storage.PARTNER_DIGEST_SQL)
            ops.save_partner_digest(digest)
            ops.write_host_marker(origin)
            move_stop.reached('switch_imported')
            move_import.verify_import_h(db_h, plan)
            _verify_switched_host(db_h, inputs, origin, digest, reader)
            scope.check_partner()
            scope.check_paths()
            move_stop.reached('switch_verified')
            try:
                ops.commit_move()
            except (sqlite3.Error, OSError) as error:
                raise _SwitchCommitFailed from error
            scope.host_split = True
            scope.switch_committed = True
            move_stop.reached('switch_committed')


def _flush_host(scope):
    private_storage.full_flush(scope.host_database_fd)
    move_stop.reached('host_flushed')
    private_storage.folder_barrier(scope.host, scope.host_database_fd)
    move_stop.reached('host_synced')


def _finish_partner(scope, reader, *, pending=False):
    if any(move_journals.companion_names(scope.host, storage.HOST_DATABASE)):
        return 'layout_unplaced'
    with move_storage._host_connection(scope, readonly=True) as db:
        if move_storage._host_marker(db, reader) is None:
            scope.host_split = False
            return 'waits'
        if pending:
            _flush_host(scope)
        digest = _read_saved_digest(db)
    with move_storage.open_partner_finisher(scope) as db:
        move_stop.reached('finish_started')
        if (move_digest.digest_d(db) != digest
                or move_storage.MoveOperations(db).partner_integrity().fetchall() != [('ok',)]
                or storage.check_split_schema(db, 'main') is not None):
            return 'layout_unplaced'
        ops = MoveCoordinatorOperations(db)
        ops.finish_partner_marker()
        move_stop.reached('finish_marked')
        scope.check_partner()
        ops.commit_move()
        move_stop.reached('finish_committed')
    private_storage.full_flush(scope.partner_database_fd)
    move_stop.reached('finish_flushed')
    private_storage.folder_barrier(scope.partner, scope.partner_database_fd)
    move_stop.reached('finish_synced')
    return 'finished_pending' if pending else 'moved'


def _finish_outcome(scope, reader, *, pending=False):
    try:
        return _finish_partner(scope, reader, pending=pending)
    except storage.StorageError as error:
        return _move_refusal(error, scope)
    except (OSError, sqlite3.Error):
        return 'finish_later'
    except ValueError:
        return 'layout_unplaced'


def _recheck_switch(scope, reader):
    try:
        recovered = move_storage.recover_move_records(scope.host.path, scope=scope, reader=reader).action
    except (OSError, sqlite3.Error):
        return 'commit_unknown'
    if recovered == 'step3_pending':
        return _finish_outcome(scope, reader, pending=True)
    if recovered == 'already_moved':
        return 'already_moved'
    return 'waits' if scope.host_split is False else 'unavailable'


def move_records(host_state_dir, *, host_lock_fd, backups, inputs, reader=storage.CURRENT_READER):
    """Return a content-free result after the checked move has released its pins."""
    outcome = _move_records(host_state_dir, host_lock_fd=host_lock_fd, backups=backups, inputs=inputs, reader=reader)
    move_stop.reached('move_closed')
    if isinstance(outcome, MoveResult):
        return outcome
    return result_for(outcome, host_state_dir, reader=reader)


def _move_records(host_state_dir, *, host_lock_fd, backups, inputs, reader):
    """Move private records using only held storage and the supplied offline participants.

    The caller's producer exclusion spans both snapshots. Each H connection gets
    its own evidence without releasing or re-entering that exclusion in between.
    """
    outcome = scope = None
    try:
        with inputs.stopped_producers, move_storage.hold_move_locks(
                host_state_dir, host_lock_fd=host_lock_fd, reader=reader) as scope:
            try:
                outcome = _move_locked(scope, backups, inputs, reader)
            except (OSError, sqlite3.Error, ValueError) as error:
                outcome = _move_refusal(error, scope)
    except (OSError, sqlite3.Error, ValueError) as error:
        if outcome is None:
            outcome = _move_refusal(error, scope)
        else:
            site = traceback.extract_tb(error.__traceback__)[-1].name
            _LOG.warning('Records move cleanup failed: %s in %s', type(error).__name__, site)
    return outcome


def _move_refusal(error, scope):
    if isinstance(error, storage.StorageError) and error.kind in ('fresh', 'host_prepared', 'superjournal'):
        return error.kind
    split = scope.host_split if scope is not None else getattr(error, 'host_split', None)
    # A validated saved WAL-mode page is a definite layout fault, even
    # while the still-present H journal prevents normal state classification.
    if isinstance(error, move_journals.WalRestoringJournal) and error.on_host:
        return 'layout_unplaced' if error.raw_host_split else 'unrecognised'
    if split is None:
        if isinstance(error, move_storage.PartnerLocked) and error.split_host is False:
            return 'waits'
        return 'unavailable'
    if split:
        if isinstance(error, storage.StorageError):
            if error.kind in ('reader', 'locked'):
                return 'already_moved'
            if error.kind in ('origin', 'partner_missing'):
                return error.kind
            return 'layout_unplaced'
        if isinstance(error, ValueError):
            return 'layout_unplaced'
        return 'finish_later' if scope is not None and scope.switch_committed else 'unavailable'
    if isinstance(error, move_storage.InvalidVerifiedBackup):
        return 'backup'
    if isinstance(error, move_storage.PartnerJournalMode):
        return 'layout_unplaced'
    if isinstance(error, storage.StorageError) and error.kind == 'journal_mode':
        return 'unrecognised'
    if isinstance(error, storage.StorageError) and error.kind in {
            'origin', 'partner_missing', 'storage_unsupported', 'layout_unplaced', 'unrecognised'}:
        return error.kind
    return 'waits'


def _move_locked(scope, backups, inputs, reader):
    recovered = move_storage.recover_move_records(scope.host.path, scope=scope, reader=reader).action
    if recovered == 'already_moved':
        return recovered
    if recovered == 'step3_pending':
        return _finish_outcome(scope, reader, pending=True)
    move_storage.qualify_move_storage(scope, backups.folder)
    with scope.backup_holds():
        try:
            saved = backups.make_backup(scope)
        except BackupRefused as refusal:
            return refusal
    if not isinstance(saved, tuple) or len(saved) != 2:
        raise move_storage.InvalidVerifiedBackup()
    backup, basename = saved
    move_storage._require_verified_backup(backup)
    if not isinstance(basename, str) or _BACKUP_NAME.fullmatch(basename) is None:
        raise move_storage.InvalidVerifiedBackup()
    move_storage.prepare_move(scope, backup, reader=reader)
    try:
        plan, digest = _build_partner(scope, backup, inputs, reader)
        origin = move_storage.publish_partner(scope)
    except storage.StorageError as error:
        if error.kind in ('unrecognised', 'backup'):
            raise
        return 'waits'
    _write_move_info(scope, origin, basename, plan.inverse.frontier)
    try:
        _switch_host(scope, backup, inputs, plan._digest, digest, origin, reader)
    except _SwitchCommitFailed:
        move_stop.reached('switch_commit_raised')
        outcome = _recheck_switch(scope, reader)
        if outcome == 'commit_unknown':
            # The raw H marker can still be unmarked. The checked publication
            # in this run already supplied the origin of its move information.
            return result_for(outcome, scope.host.path, reader=reader, host_origin=origin)
        return outcome
    except (move_storage.PartnerJournalMode, move_storage.InvalidVerifiedBackup):
        raise
    except (OSError, sqlite3.Error, ValueError):
        if scope.host_split is False:
            return 'waits'
        raise
    _flush_host(scope)
    return _finish_outcome(scope, reader)
