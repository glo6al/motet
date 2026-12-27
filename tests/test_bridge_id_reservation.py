"""Permanent bridge reservations with real disposable attachment-owner records."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import attachments_owner_transport as owner
import attachments_owner_guards as guards
import attachments_owner_runtime as runtime
from duplum import namespace
import test_attachments_owner_guards as guard_fixture
import test_attachments_owner_transport as ledger_fixture
import test_attachments_owner_startup as startup_fixture


BRIDGE_COLUMNS = (
    ('requests', 'id'),
    ('peer_requests', 'transport_id'),
    ('shared_bridge_requests', 'transport_id'),
    ('peer_execution', 'request_id'),
    ('peer_execution_events', 'request_id'),
    ('peer_reply_admissions', 'request_id'),
)


def uid():
    return str(uuid.uuid4())


class HostReservationTests(unittest.TestCase):
    def setUp(self):
        current = guard_fixture.SQLGuardTests(methodName='runTest')
        current.setUp()
        self.addCleanup(current.doCleanups)
        self.current = current
        self.db, self.lock, self.ledger = current.db, current.lock, current.ledger
        self.namespace = namespace.Namespace(self.db, self.lock)

    def admit(self, identity=None):
        value = guard_fixture.admission(self.current.agent)
        if identity is not None:
            value = replace(value, owner_request_id=identity)
        return value, self.ledger.admit(value, now_ms=int(time.time() * 1000))

    def rows(self):
        return tuple(self.db.execute('SELECT * FROM ' + table + ' ORDER BY 1').fetchall()
                     for table in (guards.LINKS, guards.OUTCOMES, 'requests'))

    def test_actual_attachment_admission_and_replay_keep_records_and_the_exact_permit(self):
        value, first = self.admit()
        self.assertTrue(first['new_admission'])
        identity = value.owner_request_id
        before = self.rows()
        selected = self.namespace.lookup((identity,))[identity]
        self.assertEqual(selected, {'class': 'attachment', 'tables': frozenset({'requests'})})
        second = self.ledger.admit(value, now_ms=int(time.time() * 1000))
        self.assertFalse(second['new_admission'])
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.db.execute('SELECT id,class FROM foreign_ids').fetchall(), [(identity, 'attachment')])
        self.assertEqual(self.db.execute('SELECT owner_request_id,verb FROM ' + guards.PERMIT).fetchall(),
                         [(guards.NEUTRAL, '-')])

    def test_each_existing_bridge_id_refuses_attachment_admission_without_reserving_it(self):
        for table, column in BRIDGE_COLUMNS:
            with self.subTest(table=table, column=column):
                identity = uid()
                columns = [row[1] for row in self.db.execute('PRAGMA table_info(' + table + ')')]
                row = list(guard_fixture.fixture_row(table, uid()))
                row[columns.index(column)] = identity
                with self.db:
                    guard_fixture.insert(self.db, table, row)
                self.ledger.rebuild_directory()
                with self.assertRaisesRegex(owner.LedgerError, 'namespace_conflict'):
                    self.admit(identity)
                self.assertIsNone(self.db.execute('SELECT class FROM foreign_ids WHERE id=?', (identity,)).fetchone())
                with self.db:
                    self.db.execute('DELETE FROM ' + table)

    def test_a_reservation_without_attachment_rows_blocks_each_bridge_insert_and_update(self):
        # Links, outcomes and payloads deliberately do not exist: the old owner
        # guard must not mask a missing new reservation trigger.
        for table, column in BRIDGE_COLUMNS:
            for operation in ('insert', 'update'):
                with self.subTest(table=table, column=column, operation=operation):
                    identity = uid()
                    self.assertTrue(self.namespace.reserve(identity, 'attachment'))
                    self.assertEqual(self.rows()[:2], ([], []))
                    columns = [row[1] for row in self.db.execute('PRAGMA table_info(' + table + ')')]
                    row = list(guard_fixture.fixture_row(table, uid()))
                    if operation == 'insert':
                        row[columns.index(column)] = identity
                        with self.assertRaises(sqlite3.IntegrityError):
                            guard_fixture.insert(self.db, table, row)
                    else:
                        with self.db:
                            rowid = guard_fixture.insert(self.db, table, row).lastrowid
                        with self.assertRaises(sqlite3.IntegrityError):
                            self.db.execute('UPDATE ' + table + ' SET ' + column + '=? WHERE rowid=?', (identity, rowid))
                    self.db.rollback()
                    self.assertEqual(self.db.execute('SELECT class FROM foreign_ids WHERE id=?', (identity,)).fetchone(),
                                     ('attachment',))
                    with self.db:
                        self.db.execute('DELETE FROM ' + table)

    def test_host_commit_failure_keeps_the_completed_reservation_and_same_class_retry(self):
        value = guard_fixture.admission(self.current.agent)
        identity = value.owner_request_id
        reserve = namespace.Namespace.reserve
        reserved = []

        def commit_then_fail_host(service, request_id, kind):
            result = reserve(service, request_id, kind)
            if service.db is self.db and request_id == identity and not reserved:
                with closing(sqlite3.connect(self.current.path)) as other:
                    self.assertEqual(other.execute('SELECT class FROM foreign_ids WHERE id=?', (identity,)).fetchone(),
                                     ('attachment',))
                    self.assertIsNone(other.execute('SELECT 1 FROM owner_attachment_links WHERE owner_request_id=?',
                                                    (identity,)).fetchone())
                reserved.append(identity)
                self.db.commit_fault = 'before'
            return result

        try:
            with patch.object(namespace.Namespace, 'reserve', new=commit_then_fail_host):
                with self.assertRaises(sqlite3.OperationalError):
                    self.ledger.admit(value, now_ms=int(time.time() * 1000))
        finally:
            self.db.commit_fault = ''
        self.assertEqual(reserved, [identity])
        self.assertEqual(self.rows(), ([], [], []))
        self.assertEqual(self.db.execute('SELECT id,class FROM foreign_ids').fetchall(), [(identity, 'attachment')])
        with self.assertRaises(sqlite3.IntegrityError):
            guard_fixture.insert(self.db, 'peer_reply_admissions', (identity, 'fictional-hash'))
        self.db.rollback()
        self.ledger.rebuild_directory()
        self.assertTrue(self.ledger.admit(value, now_ms=int(time.time() * 1000))['new_admission'])
        self.assertEqual(self.db.execute('SELECT id,class FROM foreign_ids').fetchall(), [(identity, 'attachment')])
        self.assertEqual(tuple(len(rows) for rows in self.rows()), (1, 1, 1))


    def test_a_committed_prefix_acknowledgement_error_is_published_after_the_owner_commit(self):
        value = guard_fixture.admission(self.current.agent)
        identity = value.owner_request_id
        reserve = namespace.Namespace.reserve
        failures = []

        def lose_prefix_acknowledgement(service, request_id, kind):
            self.db.commit_fault = 'after'
            try:
                return reserve(service, request_id, kind)
            except sqlite3.OperationalError as error:
                failures.append(error)
                raise
            finally:
                # Only the already committed prefix loses its acknowledgement.
                # The following owner transaction can commit normally.
                self.db.commit_fault = ''

        with patch.object(namespace.Namespace, 'reserve', new=lose_prefix_acknowledgement), \
                patch.object(self.ledger, '_admit_reserved', wraps=self.ledger._admit_reserved) as host:
            with self.assertRaises(sqlite3.OperationalError) as refused:
                self.ledger.admit(value, now_ms=int(time.time() * 1000))
        self.assertEqual(len(failures), 1)
        self.assertIs(refused.exception, failures[0])
        self.assertEqual(host.call_count, 1)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(tuple(len(rows) for rows in self.rows()), (1, 1, 1))
        self.assertEqual(self.namespace.foreign_class(identity), 'attachment')
        with closing(sqlite3.connect(self.current.path)) as other:
            for table, column in ((guards.LINKS, 'owner_request_id'), (guards.OUTCOMES, 'owner_request_id'),
                                  ('requests', 'id')):
                self.assertEqual(other.execute('SELECT ' + column + ' FROM ' + table).fetchall(), [(identity,)])
        before = self.rows()
        self.ledger.rebuild_directory()
        self.assertFalse(self.ledger.admit(value, now_ms=int(time.time() * 1000))['new_admission'])
        self.assertEqual(self.rows(), before)

    def test_a_one_shot_uncommitted_reservation_failure_never_enters_host_admission(self):
        value = guard_fixture.admission(self.current.agent)
        reserve = namespace.Namespace.reserve
        failures = []

        def fail_prefix_once(service, request_id, kind):
            self.db.commit_fault = 'before'
            try:
                return reserve(service, request_id, kind)
            except sqlite3.OperationalError as error:
                failures.append(error)
                raise
            finally:
                # A mistaken resolver continuation would let the host commit.
                self.db.commit_fault = ''

        with patch.object(namespace.Namespace, 'reserve', new=fail_prefix_once), \
                patch.object(self.ledger, '_admit_reserved', wraps=self.ledger._admit_reserved) as host:
            with self.assertRaises(sqlite3.OperationalError) as refused:
                self.ledger.admit(value, now_ms=int(time.time() * 1000))
        self.assertEqual(len(failures), 1)
        self.assertIs(refused.exception, failures[0])
        host.assert_not_called()
        self.assertEqual(self.rows(), ([], [], []))
        self.assertIsNone(self.namespace.foreign_class(value.owner_request_id))

    def test_a_reservation_error_cannot_adopt_an_existing_other_class(self):
        value = guard_fixture.admission(self.current.agent)
        with self.db:
            self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', (value.owner_request_id, 'other-class'))
        self.ledger.rebuild_directory()
        failure = sqlite3.OperationalError('Fictional reservation unavailable.')
        # Failure before validation must not make an unrelated class into an
        # attachment reservation during the lost-acknowledgement lookup.
        with patch.object(namespace.Namespace, 'reserve', side_effect=failure), \
                patch.object(self.ledger, '_admit_reserved', wraps=self.ledger._admit_reserved) as host:
            with self.assertRaises(sqlite3.OperationalError) as refused:
                self.ledger.admit(value, now_ms=int(time.time() * 1000))
        self.assertIs(refused.exception, failure)
        host.assert_not_called()
        self.assertEqual(self.rows(), ([], [], []))
        self.assertEqual(self.namespace.foreign_class(value.owner_request_id), 'other-class')

    def test_reservation_error_cleanup_rolls_back_and_abandons_an_unreadable_resolution(self):
        for scenario in ('unfinished-writer', 'unreadable-resolution'):
            with self.subTest(scenario=scenario):
                self.ledger.rebuild_directory()
                self.assertTrue(self.ledger.directory.ready)
                value = guard_fixture.admission(self.current.agent)
                failure = sqlite3.OperationalError('Fictional reservation interrupted.')
                unreadable = OSError('Fictional reservation read unavailable.')
                lookup = self.ledger.namespace.lookup

                def interrupted_prefix(service, request_id, kind):
                    if scenario == 'unfinished-writer':
                        # The service fails before it can clean up its own
                        # real, uncommitted namespace insertion.
                        self.db.execute('BEGIN IMMEDIATE')
                        self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', (request_id, kind))
                    raise failure

                try:
                    with patch.object(namespace.Namespace, 'reserve', new=interrupted_prefix), \
                            patch.object(self.ledger.namespace, 'lookup', wraps=lookup,
                                         side_effect=unreadable if scenario == 'unreadable-resolution' else None), \
                            patch.object(self.ledger, '_admit_reserved', wraps=self.ledger._admit_reserved) as host:
                        with self.assertRaises(Exception) as refused:
                            self.ledger.admit(value, now_ms=int(time.time() * 1000))
                    self.assertIs(refused.exception, failure if scenario == 'unfinished-writer' else unreadable)
                    host.assert_not_called()
                    self.assertFalse(self.db.in_transaction)
                    self.assertFalse(self.ledger.directory.ready)
                    self.assertEqual(self.rows(), ([], [], []))
                    self.assertIsNone(self.namespace.foreign_class(value.owner_request_id))
                finally:
                    self.db.rollback()

    def test_namespace_rebase_refuses_an_unaccounted_same_connection_owner_write(self):
        previous, _ = self.admit()
        value = guard_fixture.admission(self.current.agent)
        reserve = namespace.Namespace.reserve
        changed = []

        def reserve_then_write_owner(service, request_id, kind):
            result = reserve(service, request_id, kind)
            if service.db is self.db and request_id == value.owner_request_id:
                # Even a no-op record UPDATE is an owner write that the
                # namespace's single known insert does not account for.
                self.db.execute('UPDATE owner_attachment_links SET record=record WHERE owner_request_id=?',
                                (previous.owner_request_id,))
                self.db.commit()
                changed.append(request_id)
            return result

        with patch.object(namespace.Namespace, 'reserve', new=reserve_then_write_owner):
            with self.assertRaisesRegex(owner.LedgerError, 'attachment_index_unavailable'):
                self.ledger.admit(value, now_ms=int(time.time() * 1000))
        self.assertEqual(changed, [value.owner_request_id])
        self.assertFalse(self.ledger.directory.ready)
        self.assertEqual(tuple(len(rows) for rows in self.rows()), (1, 1, 1))
        self.assertEqual(self.namespace.lookup((value.owner_request_id,))[value.owner_request_id]['class'], 'attachment')

    def test_peer_rows_are_excluded_before_the_owner_history_limit(self):
        # More peers than the owner history cap must not crowd a later owner
        # out of a limited query. Their immutable IDs identify them as peers.
        for _ in range(owner.MAX_HISTORY + 3):
            identity = uid()
            guard_fixture.insert(self.db, 'peer_requests', guard_fixture.fixture_row('peer_requests', identity))
            row = guard_fixture.MessagingGuardTests.row(self.current, identity, origin='peer')
            guard_fixture.insert(self.db, 'requests', (identity, json.dumps(row)))
        ordinary = uid()
        guard_fixture.insert(self.db, 'requests',
                             (ordinary, json.dumps(guard_fixture.MessagingGuardTests.row(self.current, ordinary))))
        self.db.commit()
        self.ledger.rebuild_directory()
        value, result = self.admit()
        self.assertTrue(result['new_admission'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM requests').fetchone(), (owner.MAX_HISTORY + 5,))
        self.assertEqual(self.namespace.lookup((value.owner_request_id,))[value.owner_request_id]['class'], 'attachment')

    def test_host_only_alias_refusals_leave_the_existing_host_records_ordinary(self):
        for table, column in (('controls', 'id'), ('expired_controls', 'id'), ('asks', 'id'),
                              ('request_fulfillments', 'request_id'), ('request_fulfillments', 'control_request_id')):
            with self.subTest(table=table, column=column):
                identity = uid()
                columns = [row[1] for row in self.db.execute('PRAGMA table_info(' + table + ')')]
                row = list(guard_fixture.fixture_row(table, uid()))
                row[columns.index(column)] = identity
                with self.db:
                    guard_fixture.insert(self.db, table, row)
                self.ledger.rebuild_directory()
                before = self.db.execute('SELECT * FROM ' + table).fetchall()
                with self.assertRaisesRegex(owner.LedgerError, 'namespace_conflict'):
                    self.admit(identity)
                self.assertEqual(self.db.execute('SELECT * FROM ' + table).fetchall(), before)
                self.assertIsNone(self.db.execute('SELECT class FROM foreign_ids WHERE id=?', (identity,)).fetchone())
                with self.db:
                    self.db.execute('DELETE FROM ' + table)


class PlainReservationTests(unittest.TestCase):
    def fixture(self):
        current = ledger_fixture.LedgerTests(methodName='runTest')
        current.setUp()
        self.addCleanup(current.tearDown)
        return current

    @staticmethod
    def prune(current):
        current.claim()
        current.event('ended', turn_id=ledger_fixture.TURN)
        current.ack()
        current.prune()

    def test_offline_ledger_admission_and_same_class_replay_keep_one_payload(self):
        current = ledger_fixture.LedgerTests(methodName='runTest')
        current.setUp()
        self.addCleanup(current.tearDown)
        first = current.admit()
        before = current.rows()
        self.assertTrue(first['new_admission'])
        self.assertFalse(current.admit()['new_admission'])
        self.assertEqual(current.rows(), before)
        self.assertEqual(current.db.execute('SELECT id,class FROM foreign_ids').fetchall(),
                         [(current.a.owner_request_id, 'attachment')])

    def test_retained_attachment_reads_and_directory_quarantine_a_bridge_collision(self):
        current = ledger_fixture.LedgerTests(methodName='runTest')
        current.setUp()
        self.addCleanup(current.tearDown)
        current.admit()
        identity = current.a.owner_request_id
        # Plant an old/damaged coexistence fixture, then restore the exact
        # canonical trigger before invoking either production reader.
        name = namespace.TRIGGER_PREFIX + 'peer_reply_admissions_request_id_insert'
        statement = current.db.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()[0]
        with current.db:
            current.db.execute('DROP TRIGGER ' + name)
            guard_fixture.insert(current.db, 'peer_reply_admissions', (identity, 'fictional-hash'))
            current.db.execute(statement)
        with self.assertRaisesRegex(owner.LedgerError, 'namespace_conflict'):
            current.ledger.status(identity)
        current.ledger.rebuild_directory()
        self.assertTrue(current.ledger.directory._state.entries[identity].quarantined)

    def test_plain_pruned_attachment_requires_a_marker_when_its_payload_is_inserted(self):
        current = self.fixture()
        current.admit()
        self.prune(current)
        identity = current.a.owner_request_id
        self.assertEqual(current.db.execute('SELECT id,class FROM foreign_ids').fetchall(), [(identity, 'attachment')])
        self.assertIsNone(current.db.execute('SELECT 1 FROM requests WHERE id=?', (identity,)).fetchone())
        with self.assertRaises(sqlite3.IntegrityError):
            guard_fixture.insert(current.db, 'requests', (identity, '{}'))
        current.db.rollback()
        self.assertIsNone(current.db.execute('SELECT 1 FROM requests WHERE id=?', (identity,)).fetchone())

    def test_plain_payload_exceptions_require_both_retained_records_for_insert_and_update(self):
        for table in (guards.LINKS, guards.OUTCOMES):
            for operation in ('insert', 'update'):
                with self.subTest(table=table, operation=operation):
                    current = self.fixture()
                    current.admit()
                    if operation == 'insert':
                        self.prune(current)
                    identity = current.a.owner_request_id
                    with current.db:
                        current.db.execute('DELETE FROM ' + table + ' WHERE owner_request_id=?', (identity,))
                    before = current.db.execute('SELECT * FROM requests').fetchall()
                    with self.assertRaises(sqlite3.IntegrityError):
                        if operation == 'insert':
                            guard_fixture.insert(current.db, 'requests', (identity, '{"attachment_owner_version":1}'))
                        else:
                            current.db.execute('UPDATE requests SET data=data WHERE id=?', (identity,))
                    current.db.rollback()
                    self.assertEqual(current.db.execute('SELECT * FROM requests').fetchall(), before)

    def test_plain_payload_update_keeps_its_existing_row_and_attachment_identity(self):
        for change in ('rowid', 'id'):
            with self.subTest(change=change):
                current = self.fixture()
                current.admit()
                first = current.a.owner_request_id
                if change == 'id':
                    current.admit(current.admission())
                    self.prune(current)
                    second = current.a.owner_request_id
                    self.assertNotEqual(first, second)
                before = current.db.execute('SELECT rowid,id,data FROM requests').fetchall()
                with self.assertRaises(sqlite3.IntegrityError):
                    if change == 'rowid':
                        current.db.execute('UPDATE requests SET rowid=rowid+100 WHERE id=?', (first,))
                    else:
                        current.db.execute('UPDATE requests SET id=? WHERE id=?', (second, first))
                current.db.rollback()
                self.assertEqual(current.db.execute('SELECT rowid,id,data FROM requests').fetchall(), before)


class NamespaceDirectoryTests(unittest.TestCase):
    fixture = PlainReservationTests.fixture

    def test_namespace_rebase_requires_a_committed_writer_boundary(self):
        current = self.fixture()
        directory = current.ledger.directory
        with current.lock:
            before = directory.epoch()
            current.db.execute('BEGIN IMMEDIATE')
            try:
                with self.assertRaisesRegex(owner.LedgerError, 'commit_boundary_required'):
                    directory.rebase_namespace(before, directory.epoch(), 0)
            finally:
                current.db.rollback()

    def test_namespace_rebase_abandons_external_data_and_same_connection_schema_changes(self):
        for change in ('external-data', 'schema'):
            with self.subTest(change=change):
                current = self.fixture()
                directory = current.ledger.directory
                directory.begin_rebuild()
                with current.lock:
                    before = directory.epoch()
                    if change == 'external-data':
                        with closing(sqlite3.connect(current.path)) as other:
                            guard_fixture.insert(other, 'asks', guard_fixture.fixture_row('asks', uid()))
                            other.commit()
                    else:
                        current.db.execute('CREATE TABLE fictional_other_records (id TEXT PRIMARY KEY)')
                        current.db.commit()
                    after = directory.epoch()
                    self.assertEqual(after[1] - before[1], 0)
                    if change == 'external-data':
                        self.assertNotEqual(before[0], after[0])
                        self.assertEqual(before[2:], after[2:])
                    else:
                        self.assertEqual(before[0], after[0])
                        self.assertNotEqual(before[2:], after[2:])
                    directory.rebase_namespace(before, after, 0)
                self.assertFalse(directory.ready)
                self.assertFalse(directory.building)

    def test_namespace_rebase_does_not_revive_a_stale_ready_index(self):
        current = self.fixture()
        current.admit()
        directory = current.ledger.directory
        with current.lock:
            current.db.execute('UPDATE owner_attachment_links SET record=record')
            current.db.commit()
            before = directory.epoch()
            self.assertTrue(directory.ready)
            self.assertFalse(directory.matches(before))
            self.assertTrue(current.ledger.namespace.reserve(uid(), 'attachment'))
            after = directory.epoch()
            self.assertEqual(after[1] - before[1], 1)
            directory.rebase_namespace(before, after, 1)
        self.assertFalse(directory.ready)

    def test_namespace_commit_advances_a_valid_rebuild_and_discards_a_stale_pass(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                current = self.fixture()
                current.admit()
                directory = current.ledger.directory
                directory.begin_rebuild()
                with current.lock:
                    if stale:
                        current.db.execute('UPDATE owner_attachment_links SET record=record')
                        current.db.commit()
                    before = directory.epoch()
                    self.assertTrue(current.ledger.namespace.reserve(uid(), 'attachment'))
                    after = directory.epoch()
                    self.assertEqual(after[1] - before[1], 1)
                    directory.rebase_namespace(before, after, 1)
                if stale:
                    self.assertFalse(directory.ready)
                    self.assertFalse(directory.building)
                else:
                    self.assertTrue(directory.building)
                    self.assertEqual(directory._build_epoch, after)
                    self.assertTrue(directory.rebuild_step())
                    self.assertTrue(directory.matches(directory.epoch()))


class ExistingStoreReservationTests(unittest.TestCase):
    setUp = guard_fixture.MessagingGuardTests.setUp
    open_store = guard_fixture.MessagingGuardTests.open_store
    close_store = guard_fixture.MessagingGuardTests.close_store
    row = guard_fixture.MessagingGuardTests.row
    in_peer_recovery_modes = guard_fixture.MessagingGuardTests.in_peer_recovery_modes
    seed_peer_admission = guard_fixture.MessagingGuardTests.seed_peer_admission
    peer_result = guard_fixture.MessagingGuardTests.peer_result
    assert_no_native_schema = guard_fixture.MessagingGuardTests.assert_no_native_schema

    def test_a_rowless_permanent_reservation_refuses_an_actual_owner_send(self):
        identity = uid()
        namespace.Namespace(self.store.db, self.store.lock).reserve(identity, 'attachment')
        self.assertTrue(self.store._attachment_reserved(identity))
        self.assertTrue(self.store.bridge_host.reservation.reserved(identity))
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (identity,)).fetchone())
        with self.assertRaises(guard_fixture.messaging.MessagingError) as refused:
            guard_fixture.MessagingGuardTests.new_message(self, identity=identity)
        self.assertEqual((refused.exception.status, str(refused.exception)),
                         (409, 'That identifier is protected by owner attachment storage.'))
        other = uid()
        guard_fixture.MessagingGuardTests.new_message(self, identity=other)
        self.assertEqual(self.store.db.execute('SELECT id FROM requests').fetchall(), [(other,)])
        self.assertEqual(self.store.db.execute('SELECT id,class FROM foreign_ids').fetchall(), [(identity, 'attachment')])

    def test_existing_guard_protected_ids_are_backfilled_and_two_reopens_keep_the_schema(self):
        ledger = owner.OwnerAttachmentLedger(self.store.db, self.store.lock)
        admitted = guard_fixture.admission(self.agent)
        ledger.admit(admitted, now_ms=int(time.time() * 1000))
        link_only, outcome_only, marker, uncertain, ordinary = (uid() for _ in range(5))
        guard_fixture.held_key(self.store.db, link_only)
        guard_fixture.held_key(self.store.db, outcome_only, table=guards.OUTCOMES)
        guard_fixture.insert(self.store.db, 'requests', (marker, '{"attachment_owner_version":1}'))
        guard_fixture.insert(self.store.db, 'requests', (uncertain, '{"unfinished":'))
        guard_fixture.insert(self.store.db, 'requests',
                             (ordinary, json.dumps(guard_fixture.MessagingGuardTests.row(self, ordinary))))
        self.store.db.commit()
        guard_fixture.install(self.store.db)
        old_guard = self.store.db.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND substr(name,1,?)=? ORDER BY name",
            (len(guards.TRIGGER_PREFIX), guards.TRIGGER_PREFIX)).fetchall()
        self.close_store()
        # Reconstruct the previous format from records made by the real code.
        # The store is closed; no live state or held lock file is read or copied.
        with closing(sqlite3.connect(self.path)) as db:
            names = [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND substr(name,1,?)=?",
                (len(namespace.TRIGGER_PREFIX), namespace.TRIGGER_PREFIX))]
            for name in names:
                self.assertFalse(name.startswith(guards.TRIGGER_PREFIX))
                db.execute('DROP TRIGGER ' + name)
            db.execute('DROP TABLE foreign_ids')
            db.commit()
        protected = {admitted.owner_request_id, link_only, outcome_only, marker, uncertain}
        previous_schema = None
        for _ in range(2):
            self.store = self.open_store()
            self.assertEqual(dict(self.store.db.execute('SELECT id,class FROM foreign_ids')),
                             {identity: 'attachment' for identity in protected})
            self.assertEqual(self.store.db.execute('SELECT data FROM requests WHERE id=?', (uncertain,)).fetchone(),
                             ('{"unfinished":',))
            self.assertEqual(self.store.db.execute('SELECT data FROM requests WHERE id=?', (marker,)).fetchone(),
                             ('{"attachment_owner_version":1}',))
            self.assertEqual(self.store.db.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND substr(name,1,?)=? ORDER BY name",
                (len(guards.TRIGGER_PREFIX), guards.TRIGGER_PREFIX)).fetchall(), old_guard)
            current_schema = self.store.db.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name='foreign_ids' OR substr(name,1,?)=? ORDER BY name",
                (len(namespace.TRIGGER_PREFIX), namespace.TRIGGER_PREFIX)).fetchall()
            self.assertEqual(len(current_schema), 13)
            if previous_schema is not None:
                self.assertEqual(current_schema, previous_schema)
            previous_schema = current_schema
            self.close_store()


    def test_admitted_uncertain_payloads_stay_held_and_allow_later_lifecycle_updates(self):
        def seed(db):
            facts = []
            started = time.time() - 10
            for version in (1, 2):
                target = 'x:' + uid()
                body = b'{unfinished'
                identity, client, sender = self.seed_peer_admission(
                    db, version, target, started, started + 1, body)
                facts.append((version, identity, target, client, sender, body))
            return facts

        def exercise(facts):
            ledger = (owner.OwnerAttachmentLedger(self.store.db, self.store.lock,
                                                 guard=self.store._attachment_guard)
                      if self.store._attachment_guard is not None else None)
            for version, identity, target, client, sender, body in facts:
                with self.subTest(version=version):
                    service = namespace.Namespace(self.store.db, self.store.lock)
                    self.assertIsNone(service.foreign_class(identity))
                    self.assertEqual(self.store._peer_payload(identity), ('uncertain', None))
                    execution = guard_fixture.peer_lifecycle.get(self.store.db, identity)
                    self.assertEqual((execution['execution'], execution['capture']), ('uncertain', 'pending'))
                    self.assertEqual(self.peer_result(version, client, sender)['state'], 'unknown')
                    # The base permits this lifecycle-only change while the
                    # unreadable body remains held. It is not an attachment ID.
                    with self.store.db:
                        written = self.store.db.execute(
                            "UPDATE peer_execution SET capture='withheld' WHERE request_id=?", (identity,))
                    self.assertEqual(written.rowcount, 1)
                    self.assertEqual(guard_fixture.peer_lifecycle.get(self.store.db, identity)['capture'], 'withheld')
                    self.assertEqual([row[:2] for row in guard_fixture.peer_lifecycle.blockers(self.store.db, target)],
                                     [(identity, 'uncertain')])
                    self.assertEqual(self.store.db.execute('SELECT CAST(data AS BLOB) FROM requests WHERE id=?',
                                                            (identity,)).fetchone(), (body,))
                    self.assertEqual((self.peer_result(version, client, sender)['state'],
                                      self.peer_result(version, client, sender)['reply']), ('unknown', ''))
                    if ledger is not None:
                        value = guard_fixture.admission(self.agent, owner_request_id=identity)
                        with self.assertRaisesRegex(owner.LedgerError, 'namespace_conflict'):
                            ledger.admit(value, now_ms=int(time.time() * 1000))
                    else:
                        with self.assertRaisesRegex(namespace.NamespaceError, 'namespace_conflict'):
                            service.reserve(identity, 'attachment')
                    self.assertIsNone(service.foreign_class(identity))
        self.in_peer_recovery_modes(seed, exercise)

    def test_orphan_uncertain_payload_keeps_the_base_held_refusal_and_original_bytes(self):
        def seed(db):
            identity = uid()
            body = '{unfinished'
            guard_fixture.insert(db, 'requests', (identity, body))
            return identity, body

        def exercise(facts):
            identity, body = facts
            service = namespace.Namespace(self.store.db, self.store.lock)
            self.assertEqual(service.foreign_class(identity),
                             'attachment' if self.store._attachment_guard is not None else None)
            self.assertEqual(self.store._peer_payload(identity), ('uncertain', None))
            self.assertNotIn(identity, [row['request_id'] for row in self.store.snapshot()['requests']])
            with self.assertRaises(guard_fixture.messaging.MessagingError) as refused:
                guard_fixture.MessagingGuardTests.new_message(self, identity=identity)
            self.assertEqual((refused.exception.status, str(refused.exception)),
                             (503, 'The stored owner request could not be safely classified. Owner messaging recovery is required.'))
            self.assertEqual(self.store.db.execute('SELECT data FROM requests WHERE id=?', (identity,)).fetchone(), (body,))
            other = uid()
            if self.store._attachment_guard is not None:
                # This fixture has no bound owner-capacity service after the
                # restart; the previous format refuses this send as well.
                with self.assertRaises(guard_fixture.messaging.MessagingError) as queue_refused:
                    guard_fixture.MessagingGuardTests.new_message(self, identity=other)
                self.assertEqual((queue_refused.exception.status, str(queue_refused.exception)),
                                 (503, 'Motet could not check the message queue for Orchard, so nothing was sent.'))
                self.assertIsNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (other,)).fetchone())
            else:
                guard_fixture.MessagingGuardTests.new_message(self, identity=other)
                self.assertIn(other, [row['request_id'] for row in self.store.snapshot()['requests']])
        self.in_peer_recovery_modes(seed, exercise)

    def test_admitted_marker_and_retained_aliases_keep_the_exact_base_startup_refusal(self):
        for version in (1, 2):
            for source in ('link', 'outcome', 'marker', 'uninstalled-marker'):
                with self.subTest(version=version, source=source):
                    self.close_store()
                    self.state = Path(self.temp.name) / ('alias-' + str(version) + '-' + source)
                    self.path = self.state / 'officer-messages.sqlite3'
                    self.store = self.open_store()
                    if source != 'uninstalled-marker':
                        owner.OwnerAttachmentLedger(self.store.db, self.store.lock)
                    started = time.time() - 10
                    identity, _, _ = self.seed_peer_admission(
                        self.store.db, version, self.agent, started, started + 1, '{}')
                    if source in ('link', 'outcome'):
                        guard_fixture.held_key(self.store.db, identity,
                                               table=guards.LINKS if source == 'link' else guards.OUTCOMES)
                    else:
                        self.store.db.execute('UPDATE requests SET data=? WHERE id=?',
                                              ('{"attachment_owner_version":1}', identity))
                    self.store.db.commit()
                    if source != 'uninstalled-marker':
                        guard_fixture.install(self.store.db)
                    before = self.store.db.execute('SELECT id,CAST(data AS BLOB) FROM requests').fetchall()
                    self.close_store()
                    with patch.object(guard_fixture.peer_lifecycle, 'migrate',
                                      wraps=guard_fixture.peer_lifecycle.migrate) as migration:
                        with self.assertRaisesRegex(guards.OwnerGuardError, 'needs recovery before peer migration'):
                            self.store = self.open_store()
                    migration.assert_not_called()
                    with closing(sqlite3.connect(self.path)) as db:
                        self.assertEqual(db.execute('SELECT id,CAST(data AS BLOB) FROM requests').fetchall(), before)
                        self.assertIsNone(db.execute('SELECT class FROM foreign_ids WHERE id=?', (identity,)).fetchone())


class BackfillCollisionTests(unittest.TestCase):
    setUp = guard_fixture.MessagingGuardTests.setUp
    open_store = guard_fixture.MessagingGuardTests.open_store
    close_store = guard_fixture.MessagingGuardTests.close_store
    tables = ('peer_reply_admissions', 'peer_execution_events', 'peer_execution')

    def fresh_store(self, name):
        self.close_store()
        self.state = Path(self.temp.name) / name
        self.path = self.state / 'officer-messages.sqlite3'
        self.store = self.open_store()

    @staticmethod
    def scheduler(checkpoint, stopped):
        return startup_fixture.ManualWorker(checkpoint, stopped)

    @staticmethod
    def owner_rows(db):
        return tuple(db.execute('SELECT * FROM ' + table + ' ORDER BY 1').fetchall()
                     for table in (guards.LINKS, guards.OUTCOMES, 'requests'))

    def plant_previous_format_collision(self, table, identity):
        # The store is closed. Only its disposable SQLite records are opened;
        # no held lock file is read, copied or reopened through a private opener.
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN IMMEDIATE')
            triggers = list(db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND substr(name,1,?)=?",
                (len(namespace.TRIGGER_PREFIX), namespace.TRIGGER_PREFIX)))
            for name, in triggers:
                db.execute('DROP TRIGGER ' + name)
            db.execute('DROP TABLE foreign_ids')
            name = guards.TRIGGER_PREFIX + table + '_insert'
            statement = db.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()[0]
            db.execute('DROP TRIGGER ' + name)
            guard_fixture.insert(db, table, guard_fixture.fixture_row(table, identity))
            db.execute(statement)
            db.commit()
            return self.owner_rows(db), db.execute('SELECT * FROM ' + table).fetchall()

    def test_guarded_startup_keeps_colliding_retained_and_orphan_records_quarantined(self):
        for table in self.tables:
            for kind in ('retained', 'marker', 'uncertain'):
                with self.subTest(table=table, kind=kind):
                    self.fresh_store('startup-' + table + '-' + kind)
                    ledger = owner.OwnerAttachmentLedger(self.store.db, self.store.lock)
                    identity = uid()
                    if kind == 'retained':
                        ledger.admit(guard_fixture.admission(self.agent, owner_request_id=identity),
                                     now_ms=int(time.time() * 1000))
                    else:
                        body = '{"attachment_owner_version":1}' if kind == 'marker' else '{unfinished'
                        guard_fixture.insert(self.store.db, 'requests', (identity, body))
                        self.store.db.commit()
                    guard_fixture.install(self.store.db)
                    self.close_store()
                    before, bridge = self.plant_previous_format_collision(table, identity)
                    self.store = self.open_store()
                    self.assertIsNotNone(self.store._attachment_guard)
                    self.assertFalse(guard_fixture.peer_lifecycle.has_admission(self.store.db, identity))
                    self.assertIsNone(namespace.Namespace(self.store.db, self.store.lock).foreign_class(identity))
                    self.assertEqual(self.owner_rows(self.store.db), before)
                    self.assertEqual(self.store.db.execute('SELECT * FROM ' + table).fetchall(), bridge)
                    self.assertNotIn(identity, [row['request_id'] for row in self.store.snapshot()['requests']])
                    if kind == 'retained':
                        ledger = owner.OwnerAttachmentLedger(self.store.db, self.store.lock,
                                                             guard=self.store._attachment_guard)
                        self.assertTrue(ledger.directory._state.entries[identity].quarantined)
                        with self.assertRaisesRegex(owner.LedgerError, 'namespace_conflict'):
                            ledger.status(identity)
                    else:
                        self.assertEqual(self.store._peer_payload(identity),
                                         ('conflict' if kind == 'marker' else 'uncertain', None))

    def test_first_guard_install_and_restart_preserve_colliding_orphan_records(self):
        for table in self.tables:
            for kind in ('marker', 'uncertain'):
                with self.subTest(table=table, kind=kind):
                    self.fresh_store('install-' + table + '-' + kind)
                    identity = uid()
                    body = '{"attachment_owner_version":1}' if kind == 'marker' else '{unfinished'
                    guard_fixture.insert(self.store.db, 'requests', (identity, body))
                    guard_fixture.insert(self.store.db, table, guard_fixture.fixture_row(table, identity))
                    self.store.db.commit()
                    self.close_store()
                    self.store = self.open_store()
                    self.assertIsNone(self.store._attachment_guard)
                    bound = runtime.bind_owner_runtime(self.store, allow_install=True, scheduler=self.scheduler)
                    self.assertIsNotNone(bound)
                    self.assertIsNotNone(self.store._attachment_guard)
                    self.assertFalse(self.store.db.in_transaction)
                    bound.checkpoint()
                    self.assertTrue(bound.ledger.directory.ready)
                    self.assertIsNone(namespace.Namespace(self.store.db, self.store.lock).foreign_class(identity))
                    self.assertFalse(guard_fixture.peer_lifecycle.has_admission(self.store.db, identity))
                    self.assertEqual(self.store.db.execute('SELECT data FROM requests WHERE id=?', (identity,)).fetchone(),
                                     (body,))
                    self.close_store()
                    self.store = self.open_store()
                    self.assertIsNotNone(self.store._attachment_guard)
                    self.assertEqual(self.store._peer_payload(identity),
                                     ('conflict' if kind == 'marker' else 'uncertain', None))
                    self.assertEqual(self.store.db.execute('SELECT data FROM requests WHERE id=?', (identity,)).fetchone(),
                                     (body,))

    def test_first_guard_install_rolls_back_an_injected_namespace_error(self):
        before = self.store.db.execute('SELECT type,name,sql FROM sqlite_master ORDER BY type,name').fetchall()
        try:
            with patch.object(namespace.Namespace, 'backfill', side_effect=namespace.NamespaceError('fixture_failure')):
                bound = runtime.bind_owner_runtime(self.store, allow_install=True, scheduler=self.scheduler)
            self.assertIsNone(bound)
            self.assertFalse(self.store.db.in_transaction)
            self.assertIsNone(self.store._attachment_guard)
            self.assertEqual(self.store._native_owner_error, 'setup_unavailable')
            self.assertEqual(self.store.db.execute('SELECT type,name,sql FROM sqlite_master ORDER BY type,name').fetchall(),
                             before)
            self.assertIsNone(guards.OwnerAttachmentGuard.probe(self.store.db, lock=self.store.lock))
        finally:
            self.store.db.rollback()
        bound = runtime.bind_owner_runtime(self.store, allow_install=True, scheduler=self.scheduler)
        self.assertIsNotNone(bound)
        self.assertIsNotNone(self.store._attachment_guard)


class ConcurrentIdReservationTests(unittest.TestCase):
    setUp = guard_fixture.MessagingGuardTests.setUp
    open_store = guard_fixture.MessagingGuardTests.open_store
    close_store = guard_fixture.MessagingGuardTests.close_store
    installed = guard_fixture.MessagingGuardTests.installed

    def exercise_exact_id_overlap(self, first):
        guard_fixture.one_thread(self)
        ledger = self.installed()
        value = guard_fixture.admission(self.agent)
        identity = value.owner_request_id
        held, attempted = threading.Event(), threading.Event()
        original_lock = self.store.lock
        contender = []

        class ObservedLock:
            # The same RLock, with an actual acquisition-attempt signal.
            # No alternate mutex changes which writer wins.
            def acquire(self, *args, **kwargs):
                if contender and threading.get_ident() == contender[0]:
                    attempted.set()
                return original_lock.acquire(*args, **kwargs)
            def release(self):
                return original_lock.release()
            def _is_owned(self):
                return original_lock._is_owned()
            def __enter__(self):
                self.acquire()
                return self
            def __exit__(self, *error):
                self.release()

        observed = ObservedLock()
        self.store.lock = ledger.lock = self.store._attachment_guard.lock = ledger.namespace.lock = observed
        original_counts = ledger._counts

        def paused_counts(*args, **kwargs):
            result = original_counts(*args, **kwargs)
            if first == 'attachment':
                self.assertTrue(observed._is_owned())
                self.assertTrue(self.store.db.in_transaction)
                held.set()
                self.assertTrue(attempted.wait(5), 'The bridge writer must attempt the attachment lock')
            return result

        def attachment_call():
            if first == 'bridge':
                self.assertTrue(held.wait(5))
                contender.append(threading.get_ident())
            try:
                return ledger.admit(value, now_ms=int(time.time() * 1000))['new_admission']
            except owner.LedgerError:
                return False
            finally:
                held.set()

        def bridge_call():
            if first == 'attachment':
                self.assertTrue(held.wait(5))
                contender.append(threading.get_ident())
            try:
                with observed:
                    self.store.db.execute('BEGIN IMMEDIATE')
                    try:
                        guard_fixture.insert(self.store.db, 'peer_reply_admissions', (identity, 'fictional-hash'))
                        if first == 'bridge':
                            held.set()
                            self.assertTrue(attempted.wait(5), 'The attachment writer must attempt the bridge lock')
                        self.store.db.commit()
                    except BaseException:
                        self.store.db.rollback()
                        raise
                return True
            except sqlite3.IntegrityError:
                return False
            finally:
                held.set()

        with patch.object(ledger, '_counts', side_effect=paused_counts):
            with ThreadPoolExecutor(max_workers=2) as pool:
                attachment = pool.submit(attachment_call)
                bridge = pool.submit(bridge_call)
                results = attachment.result(timeout=10), bridge.result(timeout=10)
        self.assertTrue(attempted.is_set())
        self.assertEqual(results, (True, False) if first == 'attachment' else (False, True))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM requests WHERE id=?', (identity,)).fetchone(),
                         (1 if first == 'attachment' else 0,))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM peer_reply_admissions WHERE request_id=?',
                                               (identity,)).fetchone(), (1 if first == 'bridge' else 0,))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM foreign_ids WHERE id=?', (identity,)).fetchone(),
                         (1 if first == 'attachment' else 0,))

    def test_attachment_admission_holds_the_exact_id_while_a_bridge_writer_starts(self):
        self.exercise_exact_id_overlap('attachment')

    def test_bridge_writer_holds_the_exact_id_while_attachment_admission_starts(self):
        self.exercise_exact_id_overlap('bridge')


if __name__ == '__main__':
    unittest.main()
