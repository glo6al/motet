"""Census the coordinator's file handles on real, private fixture databases."""
from contextlib import ExitStack, closing
import os
import runpy
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from duplum import move_coordinator as coordinator, move_import, move_stop, move_storage, private_storage, storage

fixture = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name('test_move_coordinator.py'))))


def _file_role(path):
    name = Path(unquote(os.fsdecode(path)).partition('?')[0]).name
    for database, role in ((storage.HOST_DATABASE, 'H'), (storage.DATABASE, 'D'),
                           (storage.PREPARING_DATABASE, 'D')):
        if name == database:
            return role, name
        if name in {database + ending for ending in ('-journal', '-wal', '-shm')} or name.startswith(database + '-mj'):
            return role, name
    return None


class DescriptorTrace:
    """Observe Python-owned data descriptors and SQLite connections separately.

    SQLite owns its VFS file handles, including its own journal descriptors.
    Windows pathname identity probes use attribute handles, not data descriptors.
    """

    def __init__(self):
        self.events = []
        self.raw = {}

    def event(self, action, file, handle):
        self.events.append((action, file, handle))

    def _opened_raw(self, fd, file, operation):
        if file is not None and fd not in self.raw:
            self.raw[fd] = file
            self.event(operation, file, fd)

    def instrument(self, stack):
        raw_open, raw_close, connect = os.open, os.close, sqlite3.connect

        def open_raw(path, *args, **kwargs):
            fd = raw_open(path, *args, **kwargs)
            self._opened_raw(fd, _file_role(path), 'raw-open')
            return fd

        def close_raw(fd):
            raw_close(fd)
            file = self.raw.pop(fd, None)
            if file is not None:
                self.event('raw-close', file, fd)

        def wrap_folder_open(method, operation):
            def opened(folder, name, *args, **kwargs):
                fd = method(folder, name, *args, **kwargs)
                self._opened_raw(fd, _file_role(name), operation)
                return fd
            return opened

        def remove(folder, name, expect):
            file = _file_role(name)
            if file is not None:
                def checked_remove(fd):
                    self._opened_raw(fd, file, 'raw-open')
                    return expect(fd)
                return remove_child(folder, name, checked_remove)
            return remove_child(folder, name, expect)

        def open_private_rw(path, *args, **kwargs):
            fd = private_rw(path, *args, **kwargs)
            self._opened_raw(fd, _file_role(path), 'raw-open')
            return fd

        class Connection(sqlite3.Connection):
            def execute(db, sql, *args):
                if sql.strip().upper() == 'BEGIN IMMEDIATE':
                    self.event('begin-writer', db.file, id(db))
                return super().execute(sql, *args)

            def close(db):
                self.event('transaction-open-at-close' if db.in_transaction else 'sqlite-close', db.file, id(db))
                super().close()

        def open_sqlite(path, *args, **kwargs):
            file = _file_role(path)
            if file is None:
                return connect(path, *args, **kwargs)
            db = connect(path, *args, **kwargs, factory=Connection)
            db.file = file
            mode = 'sqlite-read' if 'mode=ro' in os.fsdecode(path) else 'sqlite-write'
            self.event(mode, file, id(db))
            return db

        stack.enter_context(patch.object(os, 'open', open_raw))
        stack.enter_context(patch.object(os, 'close', close_raw))
        stack.enter_context(patch.object(sqlite3, 'connect', open_sqlite))
        # Windows creates these descriptors without Python's os.open.
        folder = private_storage.NoLinkFolder
        for name in ('open', 'create', 'open_existing_rw', 'open_or_create'):
            stack.enter_context(patch.object(folder, name, wrap_folder_open(getattr(folder, name), 'raw-open')))
        remove_child = folder.remove
        stack.enter_context(patch.object(folder, 'remove', remove))
        private_rw = private_storage.open_private_rw
        stack.enter_context(patch.object(private_storage, 'open_private_rw', open_private_rw))

    def mark_phase(self, stack, phase, original):
        def enter(*args, **kwargs):
            self.event('phase', phase, None)
            return original(*args, **kwargs)
        stack.enter_context(patch.object(coordinator, phase, enter))


class MoveDescriptorCensusTests(unittest.TestCase):
    def new_fixture(self):
        move = fixture.PartnerBuildTests()
        move.setUp()
        self.addCleanup(move.doCleanups)
        return move

    def run_with_census(self, move, failure=None):
        trace = DescriptorTrace()
        with ExitStack() as stack:
            trace.instrument(stack)
            for phase in ('_build_partner', '_switch_host', '_finish_partner'):
                trace.mark_phase(stack, phase, getattr(coordinator, phase))
            hook = move_stop.reached

            def note(point):
                if point == 'move_closed':
                    trace.event('phase', None, None)
                return hook(point)

            stack.enter_context(patch.object(move_stop, 'reached', note))
            if failure is not None:
                owner, method = failure
                stack.enter_context(patch.object(owner, method, side_effect=OSError('Fictional I/O refusal.')))
            outcome = move.run_move()
        self.assert_lifetimes(trace.events)
        self.assertFalse(trace.raw, trace.events)
        return outcome, trace.events

    def assert_lifetimes(self, events):
        descriptors, connections = {}, {}
        phase = None
        for action, file, handle in events:
            if action == 'phase':
                phase = file
                continue
            role, name = file
            if action == 'raw-open':
                self.assertNotIn(handle, descriptors, events)
                if phase is not None:
                    self.assertNotIn(name, {storage.HOST_DATABASE, storage.DATABASE,
                                            storage.PREPARING_DATABASE}, events)
                descriptors[handle] = file
            elif action == 'raw-close':
                self.assertEqual(descriptors.pop(handle), file, events)
                self.assertNotIn(role, connections.values(), events)
            elif action in {'sqlite-read', 'sqlite-write'}:
                self.assertNotIn(handle, connections, events)
                self.assertTrue(any(descriptor[0] == role and descriptor[1] in
                                    {storage.HOST_DATABASE, storage.DATABASE, storage.PREPARING_DATABASE}
                                    for descriptor in descriptors.values()), events)
                connections[handle] = role
            elif action == 'begin-writer':
                self.assertEqual(connections[handle], role, events)
                self.assertEqual(list(connections.values()).count(role), 1, events)
            elif action == 'sqlite-close':
                self.assertEqual(connections.pop(handle), role, events)
            else:
                self.fail(f'Unexpected descriptor event {action}: {events}')
        self.assertFalse(descriptors, events)
        self.assertFalse(connections, events)

    def test_each_move_phase_has_the_ordered_one_file_connections(self):
        outcome, events = self.run_with_census(self.new_fixture())
        self.assertEqual(outcome, 'moved')
        phases = {}
        current = None
        for action, file, _ in events:
            if action == 'phase':
                current = file
                if current is not None:
                    phases[current] = []
            elif current is not None and action.startswith('sqlite-'):
                phases[current].append((action, file[0]))
        self.assertEqual(phases, {
            '_build_partner': [('sqlite-read', 'H'), ('sqlite-write', 'D'),
                               ('sqlite-close', 'D'), ('sqlite-close', 'H')],
            '_switch_host': [('sqlite-read', 'D'), ('sqlite-write', 'H'),
                             ('sqlite-close', 'H'), ('sqlite-close', 'D')],
            '_finish_partner': [('sqlite-read', 'H'), ('sqlite-close', 'H'),
                                ('sqlite-write', 'D'), ('sqlite-close', 'D')],
        })

    def test_cold_companion_handles_close_before_their_database_sessions(self):
        move = self.new_fixture()
        self.assertEqual(move.run_move(), 'moved')
        paths = [move.h, move.d.with_name(storage.DATABASE)]
        for path in paths:
            journal = path.with_name(path.name + '-journal')
            with os.fdopen(private_storage.create_private_file(str(journal)), 'wb') as output:
                output.write(bytes(512))
        outcome, events = self.run_with_census(move)
        self.assertEqual(outcome, 'already_moved')
        for role, path in zip(('H', 'D'), paths):
            self.assertIn(('raw-open', (role, path.name + '-journal')),
                          [event[:2] for event in events])
            self.assertFalse(path.with_name(path.name + '-journal').exists())

    def test_errors_at_each_step_close_every_connection_and_keep_authoritative_host(self):
        stages = (
            (move_storage, 'qualify_move_storage', 'waits', False),
            (move_storage, 'prepare_move', 'waits', False),
            (coordinator, '_copy_whole_schema', 'waits', False),
            (move_import, 'verify_import_d', 'waits', False),
            (move_storage, 'publish_partner', 'waits', False),
            (coordinator, '_write_move_info', 'waits', False),
            (move_import, 'apply_import_h', 'waits', False),
            (coordinator, '_verify_switched_host', 'waits', False),
            (coordinator, '_flush_host', 'finish_later', True),
            (coordinator.MoveCoordinatorOperations, 'finish_partner_marker', 'finish_later', True),
        )
        for owner, method, expected, switched in stages:
            with self.subTest(method=method):
                move = self.new_fixture()
                before = move.h.read_bytes()
                outcome, _ = self.run_with_census(move, (owner, method))
                self.assertEqual(outcome, expected)
                if switched:
                    with closing(sqlite3.connect(str(move.h))) as db:
                        self.assertEqual(storage.read_host_marker(db)['state'], 'split')
                else:
                    self.assertEqual(move.h.read_bytes(), before)
