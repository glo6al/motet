"""Check connection and pin lifetimes through each one-file opener and publication."""

from contextlib import ExitStack
import os
from pathlib import Path
import runpy
import sqlite3
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from duplum import move_journals, move_storage as move, private_storage as private, storage


_fixture = runpy.run_path(str(Path(__file__).with_name('test_move_storage.py')))
_DATA = {storage.HOST_DATABASE: 'H', storage.DATABASE: 'D', storage.PREPARING_DATABASE: 'D'}


def _role(path):
    name = Path(unquote(os.fsdecode(path)).partition('?')[0]).name
    for database, role in _DATA.items():
        if name == database or name in {database + suffix for suffix in ('-journal', '-wal', '-shm')}:
            return role
        if name.startswith(database + '-mj'):
            return role
    return None


class OpenerFault(OSError):
    """The one selected boundary raised before starting its operation."""


class OpenerRecorder:
    """Observe Python-owned data handles and SQLite sessions separately."""

    def __init__(self, fault_at):
        self.fault_at = fault_at
        self.active = False
        self.boundaries = []
        self.events = []
        self.raw = {}

    def reach(self, name):
        if self.active:
            self.boundaries.append(name)
            if len(self.boundaries) - 1 == self.fault_at:
                raise OpenerFault(name)

    def record_raw(self, fd, path):
        role = _role(path)
        if role is not None and fd not in self.raw:
            self.raw[fd] = role
            self.events.append(('raw open', role, fd))
        return fd

    def instrument(self, stack):
        open_raw, close_raw, connect = os.open, os.close, sqlite3.connect
        checked_folder = private.NoLinkFolder

        def opened(path, *args, **kwargs):
            return self.record_raw(open_raw(path, *args, **kwargs), path)

        def closed(fd):
            close_raw(fd)
            role = self.raw.pop(fd, None)
            if role is not None:
                self.events.append(('raw close', role, fd))

        def folder_opener(method):
            def checked(folder, name, *args, **kwargs):
                return self.record_raw(method(folder, name, *args, **kwargs), name)
            return checked

        class TracedConnection(sqlite3.Connection):
            def execute(db, sql, *args):
                if sql.strip().upper() == 'BEGIN IMMEDIATE':
                    self.events.append(('writer begins', db.role, id(db)))
                return super().execute(sql, *args)

            def close(db):
                super().close()
                self.events.append(('sqlite close', db.role, id(db)))

        def connected(path, *args, **kwargs):
            role = _role(path)
            if role is None:
                return connect(path, *args, **kwargs)
            db = connect(path, *args, **kwargs, factory=TracedConnection)
            db.role = role
            self.events.append(('sqlite open', role, id(db)))
            return db

        stack.enter_context(patch.object(os, 'open', opened))
        stack.enter_context(patch.object(os, 'close', closed))
        stack.enter_context(patch.object(sqlite3, 'connect', connected))
        for name in ('open', 'create', 'open_existing_rw', 'open_or_create'):
            original = getattr(checked_folder, name)
            stack.enter_context(patch.object(checked_folder, name, folder_opener(original)))

        for owner, names in (
            (move, ('_require_scope', '_opener_layout', '_verify_backup', '_origin', '_bind_marker',
                    '_partner_marker', '_host_marker', '_prepared_schema', '_require_empty',
                    '_host_connection', '_partner_connection', '_check_partner_header', '_check_paths')),
            (move._MoveScope, ('_use', 'check_paths', 'check_partner')),
            (move_journals, ('companion_names',)),
            (checked_folder, ('names', 'open')),
            (storage, ('_connect', '_private_creation_mask', '_delete_mode', '_full_sync', '_fullfsync')),
            (move.MoveOperations, ('encoding', 'secure_delete', 'begin_move', 'touch_schema',
                                   'transaction_active', 'abort_move')),
            (storage.StorageOperations, ('secure_delete_on',)),
            (private, ('file_identity', 'path_identity', 'full_flush', 'folder_barrier', 'publish_no_replace')),
        ):
            for name in names:
                self.patch_boundary(stack, owner, name)

    def patch_boundary(self, stack, owner, name):
        original = getattr(owner, name)

        def at_boundary(*args, **kwargs):
            self.reach(name)
            return original(*args, **kwargs)

        stack.enter_context(patch.object(owner, name, at_boundary))


class MoveOpenerCensusTests(unittest.TestCase):
    def assert_lifetimes(self, trace):
        raw, sessions = {}, {}
        for action, role, handle in trace.events:
            if action == 'raw open':
                self.assertNotIn(handle, raw, trace.events)
                raw[handle] = role
            elif action == 'raw close':
                self.assertEqual(raw.pop(handle), role, trace.events)
                self.assertNotIn(role, sessions.values(), trace.events)
            elif action == 'sqlite open':
                self.assertIn(role, raw.values(), trace.events)
                self.assertNotIn(handle, sessions, trace.events)
                sessions[handle] = role
            elif action == 'writer begins':
                self.assertEqual(sessions[handle], role, trace.events)
                self.assertEqual(list(sessions.values()).count(role), 1, trace.events)
            elif action == 'sqlite close':
                self.assertEqual(sessions.pop(handle), role, trace.events)
            else:
                self.fail('Unexpected descriptor event %r' % ((action, role, handle),))
        self.assertFalse(raw, trace.events)
        self.assertFalse(sessions, trace.events)
        self.assertFalse(trace.raw, trace.events)

    def exercise(self, phase, fault_at=None, expected=None):
        files = _fixture['MoveStorageTests']()
        try:
            files.setUp()
            backup = _fixture['backup_for'](files.h)
            trace = OpenerRecorder(fault_at)
            with ExitStack() as stack:
                trace.instrument(stack)
                held = stack.enter_context(files.scope())
                self.assertEqual(move.prepare_move(held, backup).action, 'prepared')
                self.assertTrue(held.partner_created)
                if phase in ('switch', 'finish'):
                    move.publish_partner(held)
                locks = files.held_locks()
                self.assertEqual({private.path_identity(str(files.host / path)) for path in locks},
                                 {private.file_identity(fd)[:2]
                                  for fd in (held.host_lock_fd, held.partner_lock_fd)})
                before = _fixture['snapshot'](files.host, locks)
                trace.active = True
                try:
                    self.operation(phase, held, backup, trace)
                except (OpenerFault, storage.StorageError) as refusal:
                    injected = refusal
                    while injected is not None and not isinstance(injected, OpenerFault):
                        injected = injected.__cause__ or injected.__context__
                    if expected is None or injected is None:
                        raise
                    self.assertEqual(str(injected), expected)
                else:
                    self.assertIsNone(expected, trace.boundaries)
                finally:
                    trace.active = False
                self.assertIsNone(held._phase)
                self.assertFalse(held._open_files)
            self.assert_lifetimes(trace)
            after = _fixture['snapshot'](files.host, locks)
            if phase == 'publish':
                self.assertEqual(len(before), len(after))
                self.assertEqual(self.publication_contents(before), self.publication_contents(after))
            else:
                self.assertEqual(before, after)
            return trace.boundaries
        finally:
            files.doCleanups()

    @staticmethod
    def publication_contents(snapshot):
        published = {storage.ORIGIN_FILE: storage.PREPARING_ORIGIN,
                     storage.DATABASE: storage.PREPARING_DATABASE}
        return {name.with_name(published.get(name.name, name.name)): raw for name, raw in snapshot.items()}

    def operation(self, phase, held, backup, trace):
        if phase == 'publish':
            move.publish_partner(held)
            return
        if phase == 'build':
            with move.open_partner_builder(held, backup) as (db, snapshot):
                self.assertTrue(snapshot.in_transaction)
                self.exercise_writer(db, held, trace)
        elif phase == 'switch':
            with move.open_host_switch(held, backup) as (db, snapshot):
                self.assertTrue(snapshot.in_transaction)
                self.exercise_writer(db, held, trace)
        else:
            with move.open_partner_finisher(held) as db:
                self.exercise_writer(db, held, trace)

    def exercise_writer(self, db, held, trace):
        # Use the same explicit check as the move coordinator before commit.
        self.assertTrue(db.in_transaction)
        held.check_partner()
        db.execute('CREATE TABLE fictional_tentative_state(value TEXT)')
        trace.reach('caller after tentative write')

    def test_one_file_openers_close_sqlite_before_their_raw_data_handles(self):
        for phase in ('build', 'switch', 'finish'):
            with self.subTest(phase=phase):
                order = self.exercise(phase)
                self.assertIn('caller after tentative write', order)
                self.assertIn('abort_move', order)

    def test_each_opener_and_publish_boundary_can_fail_without_leaking_handles(self):
        required = {
            'build': {'_bind_marker', '_require_empty', '_host_marker', '_verify_backup',
                      '_prepared_schema', '_partner_marker', '_host_connection', '_partner_connection'},
            'switch': {'_bind_marker', '_verify_backup', '_host_marker', '_partner_marker',
                       '_host_connection', '_partner_connection'},
            'finish': {'_partner_connection', 'begin_move'},
            'publish': {'_opener_layout', '_origin', 'full_flush', 'folder_barrier',
                        'publish_no_replace', 'check_partner'},
        }
        connection_steps = {'_connect', '_private_creation_mask', '_delete_mode', '_full_sync',
                            '_fullfsync', 'encoding', 'secure_delete_on', 'secure_delete',
                            'transaction_active', 'abort_move', '_check_partner_header', 'companion_names',
                            'caller after tentative write'}
        for phase, phase_steps in required.items():
            order = self.exercise(phase)
            self.assertTrue(phase_steps <= set(order), order)
            if phase != 'publish':
                self.assertTrue(connection_steps <= set(order), order)
            for index, name in enumerate(order):
                with self.subTest(phase=phase, index=index, boundary=name):
                    self.exercise(phase, fault_at=index, expected=name)


if __name__ == '__main__':
    unittest.main()
